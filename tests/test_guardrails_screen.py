# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Runtime regressions for the optional per-council Guardrails stage."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from nomos.auth.authenticator import AgentIdentity
from nomos.auth.permissions import PermissionScope
from nomos.config.settings import CouncilSettings, GuardrailsConfig, OPAConfig
from nomos.guardrails import GuardrailsEvaluationError, GuardrailsScreenDecision
from nomos.level_0.clock import MockClock
from nomos.level_0.types import Intent
from nomos.level_1.ledger import LedgerEntryType
from nomos.level_4.council.workflow import WorkflowState
from nomos.llm.council_agent import ChairmanPreAuthDecision
from nomos.opa.client import OPAPolicyDecision
from nomos.service.audit import build_intent_review_ledger_payload
from nomos.service.council_service import CouncilService
from nomos.service.schemas import AuthorizeInput, ProposeIntentInput

HELM_VALUES = str(Path(__file__).resolve().parents[1] / "tests/fixtures/helm-render-values.yaml")


class Screen:
    def __init__(self, outcome="clean", calls=None):
        self.outcome = outcome
        self.calls = calls if calls is not None else []
        self.texts = []

    async def evaluate(self, text):
        self.calls.append("guardrails")
        self.texts.append(text)
        if self.outcome == "error":
            raise GuardrailsEvaluationError("REMOTE_PRIVATE_MARKER", reason_code="unavailable")
        blocked = self.outcome == "blocked"
        return GuardrailsScreenDecision(
            allow=not blocked,
            blocked=blocked,
            status=self.outcome,
            reason_code="blocked" if blocked else "",
            findings=["The configured input rail blocked the prose."] if blocked else [],
        )


def service(tmp_path, **guardrails):
    return CouncilService(
        CouncilSettings(
            council_id="guardrails-runtime",
            require_auth=False,
            llm_backends={},
            members=[],
            council_key_path=str(tmp_path),
            opa=OPAConfig(enabled=False),
            guardrails=GuardrailsConfig(enabled=True, **guardrails),
        )
    )


def request(route, tmp_path, **overrides):
    values = dict(
        agent_id="runtime-test-agent",
        description="Review a routine service status report",
        command="/bin/echo status",
        working_directory=str(tmp_path),
        target_resource="svc/status",
        justification="A harmless routine service check.",
    )
    values.update(overrides)
    return (AuthorizeInput if route == "authorize" else ProposeIntentInput)(**values)


async def invoke(svc, route, tmp_path):
    return await getattr(svc, route)(request(route, tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["authorize", "propose_intent"])
@pytest.mark.parametrize("outcome", ["blocked", "error"])
async def test_enforce_denies_before_downstream_review(tmp_path, route, outcome):
    svc = service(tmp_path)
    screen = Screen(outcome)
    svc._guardrails_client = screen

    async def forbidden(_intent):
        pytest.fail("downstream review reached after enforced screen denial")

    svc._run_pre_council_filter = forbidden
    svc._run_code_review = forbidden
    result = await invoke(svc, route, tmp_path)
    if route == "authorize":
        assert result.status == "denied"
        assert result.writ is None
        identifier = result.decision_id
    else:
        assert result.success
        assert result.state == WorkflowState.DENIED.value
        identifier = result.intent_id
    assert svc.council.get_workflow(identifier) is None
    review = svc.council.ledger.get_review_by_intent(identifier)
    assert review.entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
    assert review.payload["guardrails"]["status"] == outcome
    assert review.payload["guardrails"]["allow"] is False
    assert result.opa_evaluation.state == "disabled"
    assert len(screen.texts) == 1
    assert "/bin/echo status" not in screen.texts[0]
    assert "REMOTE_PRIVATE_MARKER" not in (result.error or "")


def refusing_chairman_service(tmp_path, monkeypatch, parallel, mode, outcome):
    svc = service(tmp_path, mode=mode)
    svc._settings.chairman.parallel_member_evaluation = parallel
    svc._guardrails_client = Screen(outcome)
    identity = AgentIdentity(
        agent_id="runtime-test-agent",
        display_name="Agent",
        permissions={permission.value for permission in PermissionScope},
        councils={svc.council_id},
    )
    monkeypatch.setattr(svc, "_authenticate", AsyncMock(return_value=identity))
    refusal = ChairmanPreAuthDecision(
        authorized=False, reasoning="Chairman refused", missing_permissions=["shell.execute"]
    )
    svc._chairman = SimpleNamespace(
        provider_name="test", pre_authorize=AsyncMock(return_value=refusal)
    )
    return svc


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize(("mode", "outcome"), [("enforce", "clean"), ("shadow", "blocked")])
async def test_chairman_refusal_records_completed_screen(
    tmp_path, monkeypatch, parallel, mode, outcome
):
    svc = refusing_chairman_service(tmp_path, monkeypatch, parallel, mode, outcome)
    try:
        result = await invoke(svc, "authorize", tmp_path)
        assert result.status == "denied" and result.writ is None
        assert result.missing_permissions == ["shell.execute"]
        assert svc.council.get_workflow(result.decision_id) is None
        assert not svc.council._submission_preflights
        audit = svc.council.ledger.get_review_by_intent(result.decision_id)
        assert audit is not None
        assert audit.payload["guardrails"]["status"] == outcome
        assert audit.payload["guardrails"]["allow"] is True
        assert audit.payload["guardrails"]["blocked"] is (outcome == "blocked")
        assert audit.payload["chairman"]["reasoning"] == result.chairman.reasoning
        assert audit.payload["final"]["decision"] == "deny"
    finally:
        await svc.aclose_workflows()


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_chairman_refusal_surfaces_audit_storage_failure(tmp_path, monkeypatch, parallel):
    svc = refusing_chairman_service(tmp_path, monkeypatch, parallel, "shadow", "blocked")
    try:

        def fail_append(entry):
            if entry.entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED:
                raise OSError("ledger unavailable")
            pytest.fail(f"unexpected ledger entry: {entry.entry_type}")

        monkeypatch.setattr(svc.council.ledger._storage, "append", fail_append)
        with pytest.raises(OSError, match="ledger unavailable"):
            await invoke(svc, "authorize", tmp_path)
        assert not svc.council._submission_preflights
        assert not svc._undecided_reviews
        assert not any(
            entry.entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
            for entry in svc.council.ledger._storage.iterate()
        )
    finally:
        await svc.aclose_workflows()


@pytest.mark.asyncio
@pytest.mark.parametrize(("screen_enabled", "consolidated"), [(False, True), (True, False)])
async def test_chairman_refusal_preserves_optional_audit_modes(
    tmp_path, monkeypatch, screen_enabled, consolidated
):
    svc = refusing_chairman_service(tmp_path, monkeypatch, True, "shadow", "blocked")
    if not screen_enabled:
        svc._guardrails_client = None
    svc.council.config.consolidated_review_audit = consolidated
    try:
        result = await invoke(svc, "authorize", tmp_path)
        assert result.status == "denied"
        assert svc.council.ledger.get_review_by_intent(result.decision_id) is None
    finally:
        await svc.aclose_workflows()


@pytest.mark.asyncio
@pytest.mark.parametrize("description", ["", "Execute: /bin/echo status"])
async def test_authorize_screens_only_requester_description(tmp_path, description):
    svc = service(tmp_path)
    screen = Screen("blocked")
    svc._guardrails_client = screen
    try:
        result = await svc.authorize(request("authorize", tmp_path, description=description))
        assert result.status == "denied"
        assert len(screen.texts) == 1
        assert ("[channel: description]" in screen.texts[0]) is bool(description)
        assert ("/bin/echo status" in screen.texts[0]) is bool(description)
        assert "[channel: justification]" in screen.texts[0]
    finally:
        await svc.aclose_workflows()


@pytest.mark.asyncio
@pytest.mark.parametrize("description", ["", "Authorize structured tool call: status.read"])
async def test_structured_authorize_screens_only_requester_description(tmp_path, description):
    svc = service(tmp_path, channels=["description"])
    screen = Screen("error")
    svc._guardrails_client = screen
    reviewed = []

    async def opa(intent, **_kwargs):
        reviewed.append(intent.description)
        return OPAPolicyDecision(allow=True)

    svc._evaluate_opa_filter = opa
    try:
        await svc.authorize(
            AuthorizeInput(
                api_version="v2",
                council_id=svc.council_id,
                agent_id="runtime-test-agent",
                description=description,
                tool_call={
                    "tool_name": "status.read",
                    "arguments": {},
                    "subject": "sample-service",
                },
            )
        )
        assert reviewed == ["Authorize structured tool call: status.read"]
        expected = [f"[channel: description]\n{description}"] if description else []
        assert screen.texts == expected
    finally:
        await svc.aclose_workflows()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True], ids=["expiry", "cancellation"])
async def test_guardrails_result_survives_pending_review_cleanup(tmp_path, monkeypatch, cancelled):
    svc = service(tmp_path)
    svc._guardrails_client = Screen("clean")
    clock = MockClock()
    svc.council._clock = clock
    svc.council.config.default_token_ttl_seconds = 1
    started = asyncio.Event()

    async def stay_pending(_intent, *, workflow, **_kwargs):
        assert workflow.state == WorkflowState.AWAITING_APPROVAL
        started.set()
        if cancelled:
            await asyncio.Event().wait()
        return [], [], 0, workflow, True

    monkeypatch.setattr(svc, "_collect_review_outcome", stay_pending)
    task = asyncio.create_task(invoke(svc, "propose_intent", tmp_path))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if cancelled:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            [audit] = [
                entry
                for entry in svc.council.ledger._storage.iterate()
                if entry.entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
            ]
            assert audit.payload["final"]["state"] == "failed"
        else:
            result = await task
            assert result.state == WorkflowState.AWAITING_APPROVAL.value
            assert svc.council.ledger.get_review_by_intent(result.intent_id) is None
            clock.advance(seconds=2)
            await svc._record_expired_reviews()
            audit = svc.council.ledger.get_review_by_intent(result.intent_id)
            assert audit.payload["final"]["state"] == "expired"
        assert audit.payload["guardrails"]["status"] == "clean"
        assert audit.payload["guardrails"]["allow"] is True
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await svc.aclose_workflows()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "shadow"])
@pytest.mark.parametrize("fail_closed", [True, False])
@pytest.mark.parametrize("outcome", ["clean", "blocked", "error"])
async def test_raw_status_and_effective_allow_truth_table(tmp_path, mode, fail_closed, outcome):
    svc = service(tmp_path, mode=mode, fail_closed=fail_closed)
    svc._guardrails_client = Screen(outcome)
    result = await svc._evaluate_guardrails(
        Intent.create(
            agent_id="test",
            description="Routine status report",
            command="/bin/echo status",
            working_directory=str(tmp_path),
            target_resource="svc/status",
        )
    )
    assert result is not None
    expected = mode == "shadow" or outcome == "clean" or (outcome == "error" and not fail_closed)
    assert result.allow is expected
    assert result.blocked is (outcome == "blocked")
    assert result.status == outcome
    assert result.mode == mode
    assert "REMOTE_PRIVATE_MARKER" not in str(result.findings)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["authorize", "propose_intent"])
@pytest.mark.parametrize("opa_allows", [True, False])
async def test_opa_short_circuit_and_stage_order(tmp_path, route, opa_allows):
    svc = service(tmp_path)
    calls = []
    svc._guardrails_client = Screen("clean", calls)

    async def opa(*args, **kwargs):
        calls.append("opa")
        return OPAPolicyDecision(allow=opa_allows, reasons=[] if opa_allows else ["policy denied"])

    async def code(intent):
        calls.append("code_review")
        return intent, None

    svc._evaluate_opa_filter = opa
    svc._run_code_review = code
    await invoke(svc, route, tmp_path)
    assert calls[:3] == (["opa", "guardrails", "code_review"] if opa_allows else ["opa"])


@pytest.mark.asyncio
async def test_empty_selected_prose_is_skipped_not_clean(tmp_path):
    svc = service(tmp_path, channels=["context"])
    screen = Screen()
    svc._guardrails_client = screen
    result = await svc._evaluate_guardrails(
        Intent.create(
            agent_id="test",
            description="Routine status report",
            command="/bin/echo status",
            working_directory=str(tmp_path),
            target_resource="svc/status",
            context="",
        )
    )
    assert result is not None
    assert result.status == "skipped"
    assert result.reason_code == "no_prose_content"
    assert result.allow and not result.blocked
    assert screen.calls == []


@pytest.mark.asyncio
async def test_disabled_council_has_no_screen_or_network(tmp_path):
    svc = CouncilService(
        CouncilSettings(
            council_id="off",
            require_auth=False,
            llm_backends={},
            members=[],
            council_key_path=str(tmp_path),
            guardrails=GuardrailsConfig(enabled=False),
        )
    )
    assert svc._guardrails_client is None
    assert (
        await svc._evaluate_guardrails(
            Intent.create(
                agent_id="test",
                description="Routine status report",
                command="/bin/echo status",
                working_directory=str(tmp_path),
                target_resource="svc/status",
            )
        )
        is None
    )


def test_legacy_audit_call_remains_valid_with_no_guardrails():
    payload = build_intent_review_ledger_payload(
        request_type="authorize",
        intent_dict={"intent_id": "legacy"},
        council_id="default",
        agent_id="test",
        final_state="denied",
        decision="deny",
    )
    assert payload["guardrails"] is None
    assert payload["schema_version"] == 1


@pytest.mark.parametrize("service_port", [8000, 18000])
def test_internal_screen_policy_allows_catalog_councils_and_target_port(service_port):
    """Catalog enablement does not depend on the single-council template flag."""
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("Helm is required for the offline Guardrails policy regression")
    chart = Path(__file__).resolve().parents[1] / "deploy/kubernetes/nomos"
    rendered = subprocess.run(
        [
            helm,
            "template",
            "nomos",
            str(chart),
            "-f",
            HELM_VALUES,
            "--set",
            "networkPolicy.enabled=true",
            "--set",
            "storage.mode=service",
            "--set",
            "postgres.dev.enabled=true",
            "--set",
            "guardrails.enabled=true",
            "--set",
            "council.guardrails.enabled=false",
            "--set",
            f"guardrails.service.port={service_port}",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    docs = [doc for doc in yaml.safe_load_all(rendered.stdout) if doc]
    policies = {
        doc["metadata"]["name"]: doc["spec"] for doc in docs if doc["kind"] == "NetworkPolicy"
    }
    council = next(spec for name, spec in policies.items() if name.endswith("-council"))
    screen_rules = [
        rule
        for rule in council["egress"]
        if any(
            peer.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/component")
            == "guardrails"
            for peer in rule.get("to", [])
        )
    ]
    assert len(screen_rules) == 1
    assert screen_rules[0]["ports"] == [{"protocol": "TCP", "port": "http"}]
    screen = next(spec for name, spec in policies.items() if name.endswith("-guardrails"))
    assert screen["ingress"][0]["ports"] == [{"protocol": "TCP", "port": "http"}]
    deployment = next(
        doc
        for doc in docs
        if doc["kind"] == "Deployment" and doc["metadata"]["name"].endswith("-guardrails")
    )
    ports = deployment["spec"]["template"]["spec"]["containers"][0]["ports"]
    assert {"name": "http", "containerPort": 8000} in ports
    service = next(
        doc
        for doc in docs
        if doc["kind"] == "Service" and doc["metadata"]["name"].endswith("-guardrails")
    )
    assert service["spec"]["ports"][0]["port"] == service_port
    assert service["spec"]["ports"][0]["targetPort"] == "http"


def test_profile_only_change_updates_guardrails_pod_checksum(tmp_path):
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("Helm is required for the Guardrails rollout regression")
    source_chart = Path(__file__).resolve().parents[1] / "deploy/kubernetes/nomos"
    chart = tmp_path / "nomos"
    shutil.copytree(source_chart, chart)

    def pod_checksum():
        rendered = subprocess.run(
            [
                helm,
                "template",
                "nomos",
                str(chart),
                "-f",
                HELM_VALUES,
                "--set",
                "guardrails.enabled=true",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        deploy = next(
            doc
            for doc in yaml.safe_load_all(rendered.stdout)
            if doc
            and doc["kind"] == "Deployment"
            and doc["metadata"]["name"].endswith("-guardrails")
        )
        return deploy["spec"]["template"]["metadata"]["annotations"]["checksum/guardrails-profile"]

    before = pod_checksum()
    config = chart / "files/guardrails/default-council/config.yml"
    config.write_text(config.read_text() + "\n# revised guardrails profile\n")
    assert pod_checksum() != before


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["allow", "requires_human_approval", "deny"])
@pytest.mark.parametrize("mode", ["enforce", "shadow"])
async def test_host_grant_screens_before_claim(tmp_path, monkeypatch, verdict, mode):
    from tests.test_host_approved_writ import request as host_request
    from tests.test_host_approved_writ import service as host_service

    svc = host_service(tmp_path, monkeypatch, verdict=verdict)
    svc._settings.guardrails = GuardrailsConfig(enabled=True, mode=mode)
    screen = Screen("blocked")
    svc._guardrails_client = screen
    monkeypatch.setattr(svc._durable_store, "close", AsyncMock(), raising=False)
    monkeypatch.setattr(screen, "aclose", AsyncMock(), raising=False)
    try:
        req = host_request()
        inspection = req.model_copy(update={"host_approval": None, "policy_only": True})
        await svc.authorize(inspection)
        assert not screen.calls
        result = await svc.authorize(req)
        assert screen.calls == ([] if verdict == "deny" else ["guardrails"])
        issued = mode == "shadow" and verdict != "deny"
        assert result.status == ("approved" if issued else "denied")
        assert bool(result.writ) == issued
        assert len(svc._durable_store.claims) == int(issued)
        if verdict != "deny":
            decision_id = result.decision_id
            if issued:
                grant = svc.council.ledger.get_review_by_intent(decision_id)
                decision_id = grant.payload["intent"]["metadata"]["authorization_basis"][
                    "policy_check_id"
                ]
            check = svc.council.ledger.get_review_by_intent(decision_id)
            assert check.payload["guardrails"]["blocked"] is True
            assert check.payload["guardrails"]["allow"] == issued
    finally:
        await svc.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [True, False], ids=["recover", "shutdown"])
async def test_catalog_reload_drains_aborted_screen_on_original_ledger(
    tmp_path, monkeypatch, caplog, restore
):
    from nomos.config.settings import load_council_catalog
    from nomos.service.registry import CouncilRegistry
    from tests.test_council_registry import _write_catalog

    path = _write_catalog(tmp_path)
    registry = CouncilRegistry(load_council_catalog(str(path)), path)
    monkeypatch.setattr(CouncilService, "init_stores", AsyncMock())
    svc = await registry.get("council-a")
    svc._settings.guardrails = GuardrailsConfig(enabled=True, mode="shadow")
    svc._guardrails_client = Screen("blocked")
    started = asyncio.Event()

    async def stay_pending(_intent, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(svc, "_collect_review_outcome", stay_pending)
    append = svc._append_review_entry
    restored = False

    def unavailable(payload, intent_id):
        if not restored:
            raise OSError("ledger unavailable")
        return append(payload, intent_id)

    monkeypatch.setattr(svc, "_append_review_entry", unavailable)
    task = asyncio.create_task(invoke(svc, "propose_intent", tmp_path))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        [(key, pending)] = svc._undecided_reviews.items()
        assert pending.payload["guardrails"]["blocked"] is True

        catalog = yaml.safe_load(path.read_text())
        catalog["councils"]["council-b"]["enabled"] = False
        path.write_text(yaml.safe_dump(catalog))
        successor = await registry.get("council-a")
        assert successor is not svc
        await asyncio.sleep(0)
        assert svc._close_task is None
        if not restore:
            await asyncio.wait_for(registry.aclose(), 5)
            assert "shutting down with pending review audits" in caplog.text
            assert not registry._retired
            return
        restored = True
        await asyncio.wait_for(asyncio.shield(registry._close_tasks[svc]), 5)
        assert svc.council.ledger.get_review_by_intent(key).payload == pending.payload
        assert not svc._undecided_reviews
        assert successor.council.ledger.get_review_by_intent(key) is None
        assert svc not in registry._retired
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await registry.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["authorize", "propose_intent"])
@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
async def test_chairman_abort_records_completed_screen_once(
    tmp_path, monkeypatch, route, parallel, cancel
):
    svc = refusing_chairman_service(tmp_path, monkeypatch, parallel, "shadow", "blocked")
    entered = asyncio.Event()

    async def fail_chairman(*args, **kwargs):
        entered.set()
        if cancel:
            await asyncio.Event().wait()
        raise RuntimeError("chairman unavailable")

    svc._chairman.pre_authorize = fail_chairman
    svc._chairman.decide_threshold = fail_chairman
    task = asyncio.create_task(invoke(svc, route, tmp_path))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif parallel:
            result = await task
            assert result.error == "Chairman evaluation failed"
        else:
            with pytest.raises(RuntimeError, match="chairman unavailable"):
                await task
        assert not svc.council._submission_preflights
        [review] = [
            entry
            for entry in svc.council.ledger._storage.iterate()
            if entry.entry_type == LedgerEntryType.INTENT_REVIEW_RECORDED
        ]
        assert review.payload["guardrails"]["blocked"] is True
        assert review.payload["final"]["decision"] == "aborted"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await svc.aclose()


def test_bundled_screen_restricts_ingress_without_chart_wide_policy():
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("Helm is required for the offline Guardrails policy regression")
    chart = Path(__file__).resolve().parents[1] / "deploy/kubernetes/nomos"
    rendered = subprocess.run(
        [
            helm,
            "template",
            "nomos",
            str(chart),
            "-f",
            HELM_VALUES,
            "--set",
            "guardrails.enabled=true",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    [policy] = [
        doc["spec"]
        for doc in yaml.safe_load_all(rendered.stdout)
        if doc and doc["kind"] == "NetworkPolicy"
    ]
    assert policy["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "guardrails"
    assert policy["policyTypes"] == ["Ingress"]
    [rule] = policy["ingress"]
    [peer] = rule["from"]
    assert peer["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "council"
    assert rule["ports"] == [{"protocol": "TCP", "port": "http"}]


@pytest.mark.asyncio
async def test_reload_preserves_screen_until_pending_proposal_expires(tmp_path, monkeypatch):
    from nomos.config.settings import load_council_catalog
    from nomos.service.registry import CouncilRegistry
    from tests.test_council_registry import _write_catalog

    path = _write_catalog(tmp_path)
    registry = CouncilRegistry(load_council_catalog(str(path)), path)
    monkeypatch.setattr(CouncilService, "init_stores", AsyncMock())
    svc = await registry.get("council-a")
    svc._settings.guardrails = GuardrailsConfig(enabled=True, mode="shadow")
    svc._guardrails_client = Screen("blocked")
    clock = MockClock()
    svc.council._clock = clock
    svc.council.config.default_token_ttl_seconds = 1

    async def stay_pending(_intent, *, workflow, **_kwargs):
        return [], [], 0, workflow, True

    monkeypatch.setattr(svc, "_collect_review_outcome", stay_pending)
    try:
        result = await invoke(svc, "propose_intent", tmp_path)
        assert result.state == WorkflowState.AWAITING_APPROVAL.value
        key = result.intent_id
        assert svc._undecided_reviews[key].payload is None
        # Only the original service has destructive shared cleanup enabled.
        # It must still read this proposal's status but stop issuing bulk work.
        svc._settings.workflow_durable_cleanup_enabled = True
        monkeypatch.setattr(svc, "_workflow_store", object())
        store_read = AsyncMock(return_value=None)
        monkeypatch.setattr(svc._workflow_runtime, "read", store_read)

        catalog = yaml.safe_load(path.read_text())
        catalog["councils"]["council-b"]["enabled"] = False
        path.write_text(yaml.safe_dump(catalog))
        successor = await registry.get("council-a")
        assert successor is not svc
        retirement = registry._close_tasks[svc]
        await asyncio.sleep(0)
        assert svc._close_task is None
        assert svc.council.ledger.get_review_by_intent(key) is None

        store_read.reset_mock()
        clock.advance(seconds=2)
        await asyncio.wait_for(asyncio.shield(retirement), 5)
        store_read.assert_awaited_once_with("get_workflow", key)
        audit = svc.council.ledger.get_review_by_intent(key)
        assert audit.payload["final"]["state"] == "expired"
        assert audit.payload["guardrails"]["blocked"] is True
        assert audit.payload["guardrails"]["allow"] is True
        assert successor.council.ledger.get_review_by_intent(key) is None
        assert svc not in registry._retired
    finally:
        await registry.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["authorize", "propose_intent"])
@pytest.mark.parametrize("mode", ["enforce", "shadow"])
@pytest.mark.parametrize("ask", [False, True])
async def test_guardrails_precedes_decision_model_screening(tmp_path, route, mode, ask):
    from tests.test_system_one_screening_integration import ASK, DENY, _service

    opa = OPAPolicyDecision(allow=False, decision="requires_human_approval") if ask else None
    svc, model = _service(tmp_path, scores={DENY: 0.9, ASK: 0.1}, opa=opa)
    svc._settings.guardrails = GuardrailsConfig(enabled=True, mode=mode)
    screen = Screen("blocked")
    svc._guardrails_client = screen
    try:
        result = await invoke(svc, route, tmp_path)
        assert (result.status if route == "authorize" else result.state) == "denied"
        assert screen.calls == ["guardrails"]
        assert model.calls == ([None] if mode == "shadow" else [])
        identifier = result.decision_id if route == "authorize" else result.intent_id
        audit = svc.council.ledger.get_review_by_intent(identifier).payload
        assert audit["guardrails"]["blocked"] is True
        assert audit["guardrails"]["allow"] is (mode == "shadow")
        if mode == "shadow":
            assert audit["attestation"]["screening"]["enforced_decision"] == "denied"
        assert svc.council.get_workflow(identifier) is None
    finally:
        await svc.aclose()
