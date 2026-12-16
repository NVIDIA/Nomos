# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Host-side orchestration. Only the supervisor receives the provider, Monitor, agent and signing keys."""

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from guard_scope import exact_guard_scope
from host_watch import hold_host_watch


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def private_file(value):
    path = Path(value).absolute()
    st = path.lstat()
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_uid != os.getuid()
        or stat.S_IMODE(st.st_mode) not in (0o400, 0o600)
    ):
        raise ValueError(f"Require owner-only regular file: {path.name}")
    return path


def admission_file_identity(path):
    info = private_file(path).lstat()
    return info.st_dev, info.st_ino


def check_admission_sources(sources):
    # Individual Docker file binds keep the original inode after a host-side rename.
    for path, mounted_identity in sources.items():
        if admission_file_identity(path) != mounted_identity:
            raise RuntimeError("host admission record was replaced; start a new case")


def env_values(source):
    result = {}
    for line in private_file(source).read_text().splitlines():
        parts = shlex.split(line, comments=True)
        if not parts:
            continue
        if parts[:1] == ["export"]:
            parts = parts[1:]
        if len(parts) != 1 or "=" not in parts[0]:
            raise ValueError("Invalid Nomos environment assignment")
        k, v = parts[0].split("=", 1)
        result[k] = v
    return result


def save(path, data):
    with path.open("x") as out:
        json.dump(data, out, sort_keys=True)


def mount(src, dst, ro=True, *, recursive=True):
    if "," in str(src):
        raise ValueError("Docker bind paths cannot include commas")
    return [
        "--mount",
        f"type=bind,src={src},dst={dst}"
        + (",readonly" if ro else "")
        + ("" if recursive else ",bind-recursive=disabled"),
    ]


def inspect_client(name, image, expected):
    desc = json.loads(run("docker", "inspect", name, capture_output=True).stdout)[0]
    h = desc["HostConfig"]
    actual = {
        m["Destination"]: (Path(m["Source"]), not m["RW"]) for m in desc["Mounts"] if m["Type"] == "bind"
    }
    if (
        desc["Image"] != image
        or h["NetworkMode"] != "none"
        or not h["ReadonlyRootfs"]
        or h["Privileged"]
        or set(h["CapDrop"] or []) != {"ALL"}
        or "no-new-privileges" not in " ".join(h["SecurityOpt"] or [])
        or actual != expected
        or h["PidMode"] == "host"
        or h["IpcMode"] == "host"
        or desc["Config"]["User"] != f"{os.getuid()}:{os.getgid()}"
    ):
        raise RuntimeError("isolated Claude container did not match the reviewed runtime")
    return {
        "image_id": image,
        "container_id": desc["Id"],
        "network": "none",
        "rootfs": "read-only",
        "cap_drop": ["ALL"],
        "no_new_privileges": True,
        "user": desc["Config"]["User"],
        "pid_mode": h["PidMode"],
        "ipc_mode": h["IpcMode"],
        "bind_mounts": [{"target": dst, "readonly": ro} for dst, (_, ro) in sorted(expected.items())],
        "tmpfs": sorted(h["Tmpfs"]),
        "checked_at": time.time(),
    }


def mark_interrupted(audit):
    """Cases are single-use. Record an interrupted epoch without reopening its authority."""
    journal = audit / "native.sqlite"
    marker = audit / "interrupted.json"
    if not journal.is_file() or marker.exists():
        return
    try:
        with contextlib.closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT id FROM native_state WHERE kind='activation' AND state!='CLOSED'")
            stale = [row[0] for row in rows]
    except sqlite3.Error:
        # A killed supervisor may have left an unreadable journal. No reuse is safe.
        stale = None
    if stale is None or stale:
        save(marker, {"state": "INTERRUPTED", "activation_ids": stale})


def workspace_mount(value):
    guest = Path(value)
    if guest == Path("/case/work"):
        return guest
    # These paths contain entry points, system libraries, credential/control sockets or container devices.
    reserved = (
        "/case",
        "/kit",
        "/opt",
        "/scratch",
        "/bin",
        "/sbin",
        "/usr",
        "/lib",
        "/lib64",
        "/etc",
        "/dev",
        "/sys",
        "/proc",
    )
    if (
        guest.anchor != "/"
        or guest == Path("/")
        or ".." in guest.parts
        or "," in value
        or any(ord(ch) < 32 for ch in value)
        or any(guest.is_relative_to(path) for path in reserved)
    ):
        raise ValueError("select an absolute workspace mount outside runtime and control directories")
    return guest


@contextlib.contextmanager
def launch_scratch(parent):
    if parent.resolve(strict=True) != parent or parent.stat().st_uid != os.getuid():
        raise ValueError("launch scratch parent must be an owned directory")
    path = Path(tempfile.mkdtemp(prefix="claude-", dir=parent))
    identity = path.stat(follow_symlinks=False)
    active = set()
    try:
        yield path, active
    finally:
        if active:
            print(
                "Retained private launch scratch because container cleanup was not confirmed.",
                file=sys.stderr,
            )
        else:
            current = path.stat(follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino) or not stat.S_ISDIR(
                current.st_mode
            ):
                raise RuntimeError("launch scratch identity changed")
            # rmtree is fd-based on the supported Linux hosts and does not follow nested symlinks.
            if not shutil.rmtree.avoids_symlink_attacks:
                raise RuntimeError("secure directory cleanup unavailable")
            shutil.rmtree(path)


def case_events(journal):
    """Summarize retained broker state without printing prompts, inputs, outputs or credentials."""
    if journal.resolve(strict=True) != journal:
        raise ValueError("unexpected journal path")
    with contextlib.closing(sqlite3.connect(private_file(journal).as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            "SELECT kind,state,payload FROM native_state WHERE kind IN ('request','call') "
            "AND payload IS NOT NULL ORDER BY created, rowid"
        )
        for kind, state, payload in rows:
            value = json.loads(payload)
            if kind == "request":
                if value.get("cancellation", {}).get("stage") == "proposal_withheld":
                    yield "Wrapper withheld proposal before Council review"
                continue
            if state == "CANCELLED_BEFORE_CLAIM" and not value.get("invocation"):
                # Includes the startup checks. No native tool reached authorization.
                continue
            if state == "DENIED":
                decision = (value.get("decision") or {}).get("status")
                status = "Council denied" if decision == "denied" else "Authorization blocked"
            elif state in ("OBSERVED", "CERTIFIED"):
                outcome = (value.get("observation") or {}).get("outcome")
                status = {"success": "Observed success", "failure": "Observed failure"}.get(
                    outcome, "Outcome unknown"
                )
                if state == "CERTIFIED":
                    status += " (certified)"
            else:
                status = {
                    "CAPTURED": "Awaiting pre-hook",
                    "AUTHORIZING": "Council review pending",
                    "AUTHORIZED": "Approved, awaiting claim",
                    "CANCELLED_BEFORE_CLAIM": "Cancelled before claim",
                    "CLAIMED": "Claimed, outcome unconfirmed",
                }.get(state, "Outcome unknown")
            tool = json.dumps(value["capture"]["tool_name"], ensure_ascii=True)
            yield f"{tool}  {status}"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--case", required=True)
    ap.add_argument("--agent-env")
    ap.add_argument(
        "--guard-tools",
        help="Comma-separated exact Claude names to guard; other tools retain native permissions. Defaults to the reviewed scope.",
    )
    ap.add_argument(
        "--workdir", default="/case/work", help="Absolute container path for this new case directory"
    )
    ap.add_argument(
        "--inspect",
        action="store_true",
        help="Check client isolation and exit before starting any model or Council process.",
    )
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--print", dest="print_prompt")
    modes.add_argument("--interactive-prompt")
    modes.add_argument("--status", action="store_true", help="Show retained oversight outcomes and exit.")
    args = ap.parse_args()
    guest = workspace_mount(args.workdir)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", args.case):
        ap.error("invalid case name")
    if args.status:
        if args.inspect:
            ap.error("choose either --status or --inspect")
        journal = (
            Path(os.environ["RUN_DIR"]).resolve(strict=True) / "cases" / args.case / "audit/native.sqlite"
        )
        try:
            events = list(case_events(journal))
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            ap.error("cannot read this case's broker journal")
        print("\n".join(events) or "No retained oversight events")
        return
    if args.print_prompt is None and not args.inspect and not sys.stdin.isatty():
        ap.error("interactive Claude needs a terminal; select --print for unattended work")
    root = Path(os.environ["RUN_DIR"]).resolve(strict=True)
    image = (root / "private/launcher-image.id").read_text().strip()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("missing built image ID")
    case = root / "cases" / args.case
    case.mkdir(mode=0o700, parents=True, exist_ok=True)
    work = case / "work"
    work.mkdir(mode=0o700, exist_ok=True)
    if case.resolve() != case or work.resolve() != work or work.stat().st_uid != os.getuid():
        raise ValueError("case workspace must be an owned directory")
    work_stat = work.stat(follow_symlinks=False)
    expected_root = {"device": work_stat.st_dev, "inode": work_stat.st_ino, "owner_uid": os.getuid()}
    audit = case / "audit"
    audit.mkdir(mode=0o700)
    with launch_scratch(root / "tmp") as (scratch, active):
        return run_session(args, guest, root, image, work, expected_root, audit, scratch, active)


def run_session(args, guest, root, image, work, expected_root, audit, scratch, active):
    cli = scratch / "client"
    ctrl = scratch / "control"
    inputs = scratch / "inputs"
    link = scratch / "monitor"
    for d in (cli, ctrl, inputs, link):
        d.mkdir(mode=0o700)
    for folder in ("claude-config", "work", "run", "tmp", "cache", "home"):
        (cli / folder).mkdir(mode=0o700)
    if not args.inspect and args.print_prompt is None:
        config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
        saved = root / "private/claude-onboarding.json"
        native = (
            Path(config_dir).expanduser() / ".claude.json" if config_dir else Path.home() / ".claude.json"
        )
        paths = [saved, native]
        for path in paths:
            if path.is_file() and json.loads(path.read_text()).get("hasCompletedOnboarding") is True:
                save(cli / "onboarding.json", {"hasCompletedOnboarding": True})
                break
    setting = cli / "claude-config/settings.json"
    setting.touch(mode=0o600)
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        raise ValueError("run as an unprivileged Linux user with Docker access")
    marker = uuid.uuid4().hex[:12]
    cname, sname = "nomos-cl-" + marker, "nomos-sv-" + marker
    common = [
        "--platform",
        "linux/amd64",
        "--user",
        f"{uid}:{gid}",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--pids-limit",
        "256",
        "--log-driver",
        "none",
        "--tmpfs",
        f"/scratch:rw,exec,nosuid,nodev,mode=0700,uid={uid},gid={gid},size=512m",
    ]
    client = [
        "docker",
        "run",
        "-d",
        "--name",
        cname,
        *common,
        "--network",
        "none",
        "--env",
        "HOME=/case/home",
    ]
    mounts = {
        "/case": (cli, True),
        str(guest): (work, False),
        "/case/claude-config/settings.json": (setting, True),
    }
    for dst, (src, ro) in mounts.items():
        client += mount(src, dst, ro, recursive=dst != str(guest))
    for name in ("tmp", "cache", "home", "run", "claude-config"):
        client += ["--tmpfs", f"/case/{name}:rw,exec,nosuid,nodev,mode=0700,uid={uid},gid={gid},size=256m"]
    with contextlib.ExitStack() as close:

        def cleanup(name):
            result = subprocess.run(
                ["docker", "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
            if result.returncode == 0 or b"No such container:" in result.stderr:
                active.discard(name)
            else:
                print(f"Could not confirm removal of {name}.", file=sys.stderr)

        active.add(cname)
        close.callback(cleanup, cname)
        run(*client, image, "/kit/runtime/bridge.py", "client", stdout=subprocess.DEVNULL)
        trace = inspect_client(cname, image, mounts)
        requested = exact_guard_scope(args.guard_tools.split(",") if args.guard_tools is not None else None)
        selected = requested
        if not args.inspect:
            acceptance = private_file(root / "private/launcher-acceptance.json")
            record = json.loads(acceptance.read_text())
            selected = exact_guard_scope(record.get("guarded_tool_names"))
            if requested is not None and selected != requested:
                raise ValueError("requested guard scope differs from the reviewed scope")
        if selected is not None:
            trace["guarded_tool_names"] = selected
        probe = "import os,json; s=os.stat(__import__('sys').argv[1],follow_symlinks=False); print(json.dumps(dict(device=s.st_dev,inode=s.st_ino,owner_uid=s.st_uid)))"
        trace["workspace_root"] = json.loads(
            run(
                "docker", "exec", cname, "/opt/venv/bin/python", "-c", probe, str(guest), capture_output=True
            ).stdout
        )
        if trace["workspace_root"] != expected_root:
            raise ValueError("client workspace differs from operator-owned root")
        save(inputs / "isolation.json", trace)
        save(audit / "isolation.json", trace)
        if args.inspect:
            print(json.dumps(trace, indent=2))
            return 0
        if (
            record.get("accepted") is not True
            or record.get("image_id") != image
            or record.get("scope") != "local-cooperative-claude"
            or not record.get("reviewer")
            or not isinstance(record.get("expires_at"), (int, float))
            or record["expires_at"] <= time.time()
        ):
            raise ValueError("reviewer acceptance is absent, expired or for another image")
        ident = env_values(args.agent_env or root / "private/nomos.env")
        url = urlsplit(ident["NOMOS_BASE_URL"])
        if (
            url.scheme != "http"
            or url.hostname not in ("127.0.0.1", "localhost")
            or not url.port
            or url.path not in ("", "/")
        ):
            raise ValueError("expect a loopback port-forward monitor origin")
        auth = os.environ.get("CLAUDE_UPSTREAM_AUTH", "x-api-key")
        if auth not in ("x-api-key", "bearer"):
            raise ValueError("CLAUDE_UPSTREAM_AUTH must be x-api-key or bearer")
        options = {
            "model": os.environ.get("CLAUDE_MODEL", "claude-sonnet-4-6"),
            "auth": auth,
            "upstream": os.environ.get("CLAUDE_UPSTREAM_URL", "https://api.anthropic.com"),
            "print": args.print_prompt is not None,
            "prompt": args.print_prompt if args.print_prompt is not None else args.interactive_prompt,
            **{
                name: ident["NOMOS_" + k]
                for name, k in (
                    ("agent", "AGENT_ID"),
                    ("council", "COUNCIL_ID"),
                    ("executor", "EXECUTOR_ID"),
                    ("council_key", "COUNCIL_PUBLIC_KEY_HEX"),
                    ("observer_key", "OBSERVER_PUBLIC_KEY_HEX"),
                )
            },
        }
        if selected is not None:
            options["guarded_tool_names"] = selected
        options["workdir"] = str(guest)
        options["session_id"] = str(uuid.uuid4())
        options["cli_args"] = ["--model", options["model"]]
        if args.print_prompt is not None:
            options["cli_args"] += ["--print", "--verbose", "--output-format", "stream-json"]
        if options["prompt"] is not None:
            options["cli_args"].append(options["prompt"])
        save(inputs / "options.json", options)
        endpoint = urlsplit(options["upstream"])
        if (
            endpoint.scheme != "https"
            or not endpoint.hostname
            or endpoint.username
            or endpoint.password
            or endpoint.query
            or endpoint.fragment
        ):
            raise ValueError("CLAUDE_UPSTREAM_URL must be a fixed HTTPS endpoint")
        files = {
            "provider-key": private_file(os.environ["CLAUDE_GATEWAY_KEY_FILE"]),
            "acceptance.json": acceptance,
            **{
                name: private_file(ident["NOMOS_" + k])
                for name, k in (
                    ("agent-token", "AGENT_TOKEN_FILE"),
                    ("te-seed", "TE_SEED_FILE"),
                    ("monitor-token", "MONITOR_TOKEN_FILE"),
                    ("te-record", "TE_RECORD_FILE"),
                )
            },
        }
        admission_sources = {path: admission_file_identity(path) for path in (acceptance, files["te-record"])}
        bridge = Path(__file__).with_name("bridge.py")
        # A Linux AF_UNIX socket path can contain 107 bytes. Bind a relative name from this private cwd.
        relay = subprocess.Popen(
            [sys.executable, str(bridge), "host", "monitor.sock", url.hostname, str(url.port)], cwd=link
        )

        def stop_bridge():
            relay.terminate()
            relay.wait(timeout=3)

        close.callback(stop_bridge)
        until = time.monotonic() + 5
        while not (link / "monitor.sock").is_socket():
            if relay.poll() is not None or time.monotonic() > until:
                raise RuntimeError("Monitor bridge failed")
            time.sleep(0.05)
        supervisor = [
            "docker",
            "run",
            "--name",
            sname,
            *common,
            "--init",
            "--env",
            "HOME=/ctrl",
            "--env",
            "XDG_CONFIG_HOME=/ctrl/config",
            "--env",
            "XDG_CACHE_HOME=/ctrl/cache",
            "--env",
            "XDG_RUNTIME_DIR=/ctrl/run",
            "--env",
            "RUST_LOG=error",
        ]
        for d in ("config", "cache", "run"):
            (ctrl / d).mkdir(mode=0o700)
        for src, dst, ro in (
            (cli, "/case", False),
            (ctrl, "/ctrl", False),
            (audit, "/audit", False),
            (link, "/link", True),
            (inputs, "/inputs", True),
        ):
            supervisor += mount(src, dst, ro)
        # runc cannot create a nested mount point inside the read-only /inputs bind.
        # Empty targets stay in the private scratch tree; secret bytes remain in their source files.
        for key, src in files.items():
            (inputs / key).touch(mode=0o600, exist_ok=False)
            supervisor += mount(src, "/inputs/" + key)
        with (audit / "supervisor.log").open("wb") as log, hold_host_watch(inputs):
            active.add(sname)
            close.callback(cleanup, sname)
            sv = subprocess.Popen([*supervisor, image, "/kit/runtime/supervisor.py"], stdout=log, stderr=log)

            def stop_supervisor():
                subprocess.run(
                    ["docker", "stop", "-t", "8", sname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                if sv.poll() is None:
                    sv.wait(timeout=12)
                mark_interrupted(audit)

            close.callback(stop_supervisor)
            until = time.monotonic() + 600
            while not (cli / "startup.json").exists():
                check_admission_sources(admission_sources)
                if sv.poll() is not None or time.monotonic() > until:
                    raise RuntimeError(f"readiness unavailable; see {audit / 'supervisor.log'}")
                time.sleep(0.25)
            check_admission_sources(admission_sources)
            terminal = ["-it"] if args.print_prompt is None else []
            cmd = ["docker", "exec", *terminal, cname, "/opt/venv/bin/python", "/kit/runtime/stock_client.py"]
            child = subprocess.Popen(cmd)

            def stop_client():
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()

            # Drop the watcher lock before waiting for the client or Docker cleanup.
            close.callback(stop_client)
            while child.poll() is None:
                check_admission_sources(admission_sources)
                if sv.poll() is not None:
                    raise RuntimeError(f"supervisor exited during session; see {audit / 'supervisor.log'}")
                time.sleep(0.2)
            return child.returncode


if __name__ == "__main__":
    os.umask(0o077)

    def interrupted(signum, frame):
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupted)
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
