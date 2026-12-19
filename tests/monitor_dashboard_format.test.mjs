// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// What the dashboard says about a response. Run by tests/test_monitor_dashboard_format.py.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { runInNewContext, runInContext } from 'node:vm';

const F = createRequire(import.meta.url)('../monitor/static/format.js');
const now = 1_000_000_000;
const chain = (fields) => ({ chain_id: 'c1', head_sequence: 9, is_valid: true, broken_at: null, ...fields });

test('a fast ledger read is never called valid', () => {
  const fast = {
    validation_mode: 'fast',
    chains: [chain({ fully_validated: false, head_signed: true })],
    summary: { entry_count: 10, validated_entry_count: 1, signed_entry_count: null },
  };
  const verdict = F.ledgerIntegrity(fast);
  assert.equal(verdict.text, 'head entry ok');
  assert.equal(verdict.cls, '');
  assert.match(verdict.detail, /only the newest entry/);
  assert.deepEqual(F.ledgerSigned(fast), { text: 'head entry signed', detail: 'other entries not counted' });
});

test('a full check says valid, or where the chain breaks', () => {
  const summary = { entry_count: 10, validated_entry_count: 10, signed_entry_count: 7 };
  const valid = { validation_mode: 'full', chains: [chain({ fully_validated: true })], summary };
  assert.deepEqual(F.ledgerIntegrity(valid), {
    text: 'valid', cls: 'ok', detail: 'all 10 entries checked: hashes and links',
  });
  const broken = { ...valid, chains: [chain({ is_valid: false, broken_at: 6 })] };
  assert.equal(F.ledgerIntegrity(broken).text, 'broken at #6 · c1');
  assert.equal(F.ledgerIntegrity(broken).cls, 'bad');
  assert.equal(F.ledgerSigned(valid).text, '7/10');
  assert.match(F.ledgerSigned(valid).detail, /not verified/);
  const verified = { ...valid, summary: { ...summary, signed_entry_count: 10, signatures_verified: true } };
  assert.equal(F.ledgerSigned(verified).detail, 'all signatures verified');
  assert.equal(F.ledgerIntegrity({ ...broken, validation_mode: 'fast' }).text, 'broken at #6 · c1');
});

test('a check that stopped early, and no ledger at all, give no verdict', () => {
  const partial = {
    validation_mode: 'partial',
    chains: [chain({ fully_validated: false })],
    summary: { entry_count: 50, validated_entry_count: 20 },
  };
  assert.equal(F.ledgerIntegrity(partial).text, 'no break found');
  assert.equal(F.ledgerIntegrity(partial).detail, '20 of 50 entries checked');
  assert.equal(F.ledgerIntegrity({ chains: [], summary: {} }).text, '—');
  assert.equal(F.ledgerSigned({ chains: [], summary: {} }).text, '—');
});

test('the newest record ages; the server clock does not keep it fresh', () => {
  const base = { window_seconds: 60 };
  assert.deepEqual(F.recordAge({ ...base, last_record_ms: now - 500 }, now), { text: 'just now', stale: false });
  assert.deepEqual(F.recordAge({ ...base, last_record_ms: now - 30_000 }, now), { text: '30s ago', stale: false });
  assert.deepEqual(
    F.recordAge({ ...base, last_record_ms: now - 75_000 }, now),
    { text: '1m ago · none in window', stale: true },
  );
  assert.deepEqual(F.recordAge(base, now), { text: 'no records received', stale: true });
});

test('an unreachable source is named, with the time of the last good read', () => {
  assert.equal(F.sourceStatus({ source_status: { source: 'inline', ok: true } }, now).bad, false);
  assert.equal(F.sourceStatus({ source_status: { source: 'redis', ok: true } }, now).text, 'source: council telemetry');
  const down = F.sourceStatus(
    { source_status: { source: 'redis', ok: false, error: 'refused', last_success_ms: now - 12_000 } }, now,
  );
  const partial = F.sourceStatus({ source_status: { source: "redis", ok: false, partial: true } }, now);
  assert.match(partial.text, /refusals unavailable/);
  assert.equal(partial.bad, true);
  assert.deepEqual(down, { text: 'source: Redis unreachable · last read 12s ago', bad: true, detail: 'refused' });
  assert.match(F.sourceStatus({ source_status: { source: 'redis', ok: false } }, now).text, /never read/);
});

test('errors are split into council errors and transport failures', () => {
  assert.deepEqual(
    F.errorSummary({ error_count: 3, council_error_count: 2, transport_error_count: 1 }),
    { count: 3, sub: '2 council errors · 1 transport failure' },
  );
  assert.equal(
    F.errorSummary({ error_count: 1, council_error_count: 1, transport_error_count: null }).sub,
    '1 council error · transport not observed',
  );
});

test('no samples is a dash, not zero', () => {
  assert.equal(F.windowLatency({ completed_in_window: 0, latency_ms: { p50: 0, p95: 0, p99: 0 } }), null);
  assert.deepEqual(F.windowLatency({ completed_in_window: 2, latency_ms: { p50: 5 } }), { p50: 5 });
  assert.equal(F.formatDuration(null), '—');
  assert.equal(F.formatDuration(574), '574ms');
  assert.equal(F.formatDuration(12_600), '12.6s');
});

test('latency is coloured only against a configured target', () => {
  assert.equal(F.latencyTone(12_000, undefined), '');
  assert.equal(F.latencyTone(12_000, 15_000), '');
  assert.equal(F.latencyTone(16_000, 15_000), 'warn');
  assert.equal(F.latencyTone(31_000, 15_000), 'bad');
});

test('votes distinguish human approval, a recorded zero, and missing counts', () => {
  assert.equal(F.voteText(null), '—');
  assert.equal(F.voteText({ facts_recorded: false }), 'not recorded');
  assert.equal(
    F.voteText({ approval_votes: 1, denial_votes: 0, requires_human_approval_votes: 2, abstain_votes: 0 }),
    'Approve 1 · Deny 0 · Require human approval 2 · Abstain 0',
  );
  assert.equal(
    F.voteText({ approval_votes: 2, denial_votes: 1, requires_human_approval_votes: 0, abstain_votes: 0 }),
    'Approve 2 · Deny 1 · Require human approval 0 · Abstain 0',
  );
  assert.equal(
    F.voteText({ approval_votes: 0, denial_votes: 0, requires_human_approval_votes: 0, abstain_votes: 0 }),
    'no vote',
  );
  assert.equal(
    F.voteText({ approval_votes: 0, denial_votes: 0, abstain_votes: 2 }),
    'Approve 0 · Deny 0 · Require human approval not recorded · Abstain (legacy tally) 2',
  );
});

test('an empty decision panel says whether nothing happened or nothing was reported', () => {
  assert.equal(F.decisionGapText({ decisions_total: 5, decisions_without_facts_total: 0 }, 'none'), 'none');
  assert.equal(
    F.decisionGapText({ decisions_total: 5, decisions_without_facts_total: 5 }, 'none'),
    'not reported by this council build',
  );
  assert.equal(
    F.decisionGapText({ decisions_total: 5, decisions_without_facts_total: 2 }, 'none'),
    'not reported for 2 of 5 records',
  );
});

test('a stage lists only the actors that run in it', () => {
  const rows = [
    { role: 'chairman' }, { role: 'code_review' },
    { role: 'council_member', member_id: 'm1' }, { role: 'council_member_debate_1', member_id: 'm1' },
  ];
  assert.deepEqual(F.actorsForStage('chairman', rows), [rows[0]]);
  assert.deepEqual(F.actorsForStage('code_review', rows), [rows[1]]);
  assert.deepEqual(F.actorsForStage('review_collect', rows), [rows[2], rows[3]]);
  assert.deepEqual(F.actorsForStage('opa', rows), []);
});

test('an old limiter gauge is labelled with its age', () => {
  assert.equal(F.limiterAge({ asof_ms: now - 2_000 }, now), '');
  assert.equal(F.limiterAge({ asof_ms: now - 26_000 }, now), 'as of 26s ago');
  assert.equal(F.limiterAge(undefined, now), '');
});

test('a model that answered in place of the configured one is shown', () => {
  assert.equal(F.modelText({ configured_model: 'a', returned_model: 'a' }), 'a');
  assert.equal(F.modelText({ configured_model: 'a', returned_model: 'b' }), 'a → b');
  assert.equal(F.modelText({}), '—');
  assert.equal(F.failedAttempts({ attempt_outcomes: { success: 9, timeout: 2, rate_limit: 1 } }), '2 timeout, 1 rate_limit');
  assert.equal(F.failedAttempts({}), '');
});

const dashboardScript = readFileSync(new URL('../monitor/static/app.js', import.meta.url), 'utf8');

function dashboard() {
  const elements = new Map();
  const requests = new Map();
  const element = (id) => {
    if (!elements.has(id)) {
      elements.set(id, {
        value: 'all',
        options: [{ value: 'all' }],
        classList: { add() {}, remove() {}, toggle() {} },
        listeners: new Map(),
        addEventListener(event, callback) { this.listeners.set(event, callback); },
        click() { this.listeners.get('click')?.(); },
      });
    }
    return elements.get(id);
  };
  const ledgerTab = element('ledger-tab-button');
  ledgerTab.dataset = { tabTarget: 'ledger' };
  const sandbox = {
    nomosFormat: F,
    document: {
      getElementById: element,
      querySelector(selector) {
        if (selector === '[data-tab-target="ledger"]') return ledgerTab;
        const stat = /^\[data-stat="([^"]+)"\]$/.exec(selector);
        return stat ? element('stat-card-' + stat[1]) : null;
      },
      querySelectorAll(selector) {
        if (selector === '[data-tab-target]') return [ledgerTab];
        if (selector === '.scope-total') return [element('scope-total')];
        return [];
      },
    },
    fetch: (path) => new Promise((resolve) => requests.set(path, resolve)),
    URLSearchParams,
    AbortSignal,
    performance,
    console: { error() {} },
  };
  runInNewContext(dashboardScript, sandbox);
  return {
    element,
    run: (source) => runInContext(source, sandbox),
    reply(path, body, status = 200) {
      const request = [...requests.keys()].find(path);
      assert.ok(request, 'the expected request should start');
      requests.get(request)({ ok: status < 400, status, json: async () => body });
      requests.delete(request);
    },
  };
}

test('the recent row labels human approval votes separately from the outcome', () => {
  const page = dashboard();
  const current = page.run(`renderRecentRow({
    state: 'completed', ok: true,
    decision: { outcome: 'requires_human_approval', requires_human_approval_votes: 2, abstain_votes: 0 },
  })`);
  assert.match(current, /<td><span class="outcome-chip warn"[^>]*>requires_human_approval<\/span><\/td>/);
  assert.match(current, /<td>Approve 0 · Deny 0 · Require human approval 2 · Abstain 0<\/td>/);

  const legacy = page.run(`renderRecentRow({
    state: 'completed', ok: true,
    decision: { outcome: 'requires_human_approval', requires_human_approval_votes: null, abstain_votes: 2 },
  })`);
  assert.match(legacy, /Require human approval not recorded · Abstain \(legacy tally\) 2/);
});

test('the CSV link follows the selected council and resets for all councils', () => {
  const page = dashboard();
  const selector = page.element('council-filter');
  selector.value = 'council-b';
  selector.listeners.get('input')();
  assert.equal(page.element('export-csv').href, '/api/export.csv?council_id=council-b');
  selector.value = 'all';
  selector.listeners.get('input')();
  assert.equal(page.element('export-csv').href, '/api/export.csv');
});

test('a refusal-only window has no latency sample in live or seeded charts', async () => {
  const page = dashboard();
  page.run('pushHistory({ completed_in_window: 2, latency_ms: null })');
  const seeded = page.run('loadHistory()');
  page.reply((url) => url === '/api/history', {
    points: [{ ts_ms: 1, p50_ms: null, p95_ms: null }],
  });
  await seeded;
  for (const key of ['p50', 'p95']) {
    assert.equal(page.run(`history.${key}.length`), 2);
    assert.equal(page.run(`history.${key}.every(point => point.value === null)`), true);
  }
});

test('the ledger starts a new council request and ignores the previous reply', async () => {
  const page = dashboard();
  page.run('activeTab = "ledger"; ledgerSource = "api"; selectedCouncil = "council-a"');
  const chain = page.element('ledger-chain-filter');
  chain.value = 'chain-a';
  const old = page.run('resetAndLoadLedger()');
  const selector = page.element('council-filter');
  selector.value = 'council-b';
  selector.listeners.get('input')();
  assert.equal(chain.value, 'all');
  page.reply((url) => {
    const { pathname, searchParams } = new URL(url, 'https://monitor.test');
    return pathname === '/api/ledger' && searchParams.get('council_id') === 'council-b'
      && searchParams.get('chain_id') === '';
  }, {});
  await new Promise(setImmediate);
  page.reply((url) => url.startsWith('/api/ledger?') && url.endsWith('council_id=council-a'), {
    error: 'old response',
  });
  await old;
  assert.match(page.element('ledger-sub').textContent, /^council-b · no ledger found/);
});

test('changing councils hides prior metrics and requests through failure and recovery', async () => {
  const page = dashboard();
  page.element('request-filter').value = '';
  page.run(`
    activeTab = 'requests';
    selectedCouncil = 'council-a';
    renderRecent([{ state: 'completed', tool: 'old-council-tool', ok: true }]);
  `);
  page.element('stat-completed').textContent = '98';
  page.element('sample-value').title = 'old council record';
  assert.match(page.element('recent-body').innerHTML, /old-council-tool/);
  const old = page.run('pollRecent()');

  const selector = page.element('council-filter');
  selector.value = 'council-b';
  selector.listeners.get('input')();

  assert.equal(page.element('metrics-panels').hidden, true);
  assert.equal(page.element('metrics-status').textContent, 'Loading metrics…');
  assert.equal(page.element('sample-value').title, '');
  assert.match(page.element('recent-body').innerHTML, /Loading requests/);
  page.element('request-filter').listeners.get('input')();
  assert.match(page.element('recent-body').innerHTML, /Loading requests/);

  const destination = (path) => (url) => url.startsWith(path) && url.endsWith('council_id=council-b');
  page.reply(destination('/api/metrics?'), {}, 503);
  page.reply(destination('/api/recent?'), {}, 503);
  page.reply((url) => url.startsWith('/api/recent?') && url.endsWith('council_id=council-a'), {
    rows: [{ state: 'completed', tool: 'late-council-a-tool', ok: true }],
  });
  await old;
  await new Promise(setImmediate);

  assert.equal(page.element('metrics-panels').hidden, true);
  assert.equal(page.element('metrics-status').textContent, 'Telemetry unavailable');
  assert.match(page.element('recent-body').innerHTML, /Requests unavailable/);
  assert.equal(page.run('latestRows'), null);

  const recovered = page.run('tick()');
  page.reply(destination('/api/metrics?'), {
    council_id: 'council-b',
    stats_source: 'inline',
    completed_in_window: 7,
  });
  page.reply(destination('/api/recent?'), {
    rows: [{ state: 'completed', tool: 'new-council-tool', ok: true }],
  });
  await recovered;

  assert.equal(page.element('metrics-panels').hidden, false);
  assert.equal(page.element('metrics-status').hidden, true);
  assert.equal(page.element('stat-completed').textContent, 7);
  assert.match(page.element('recent-body').innerHTML, /new-council-tool/);
  assert.equal(page.element('scope-total').textContent, 'retained requests');
  page.run('renderScopeLabels({ stats_source: "inline" })');
  assert.equal(page.element('scope-total').textContent, 'since monitor start');

  const unavailable = page.run('pollRecent()');
  page.reply(destination('/api/recent?'), {}, 503);
  await unavailable;
  assert.equal(page.run('latestRows'), null);
  assert.match(page.element('recent-body').innerHTML, /Requests unavailable/);
});

test('a request link opens its reported non-default council from All councils', async () => {
  const page = dashboard();
  page.run('activeTab = "requests"; ledgerSource = "api"; drawCharts = () => {}');
  const link = page.run(`
    renderRecentRow({
      state: 'completed',
      request: { council_id: 'council-claimed' },
      decision: { decision_id: 'intent-1', council_id: 'council-b' },
    })
  `);
  const [, intent, councilId] = link.match(/data-intent="([^"]+)" data-council-id="([^"]+)"/);
  page.element('recent-body').listeners.get('click')({
    target: { closest: () => ({ dataset: { intent, councilId } }) },
  });

  assert.equal(page.run('activeTab'), 'ledger');
  assert.equal(page.element('council-filter').value, 'council-b');
  page.reply((url) => {
    const { pathname, searchParams } = new URL(url, 'https://monitor.test');
    return pathname === '/api/ledger' && searchParams.get('council_id') === 'council-b'
      && searchParams.get('query') === 'intent-1';
  }, {});
  await new Promise(setImmediate);
  assert.match(page.element('ledger-sub').textContent, /^council-b · no ledger found/);
});

test('a request link supersedes a pending ledger load in the same council', async () => {
  const page = dashboard();
  page.run('activeTab = "requests"; ledgerSource = "api"; selectedCouncil = "council-b"; drawCharts = () => {}');
  page.element('ledger-filter').value = 'intent-old';
  const old = page.run('resetAndLoadLedger()');

  page.run('openLedgerFor("intent-new", "council-b")');
  page.reply((url) => url.startsWith('/api/ledger?') && url.includes('query=intent-new'), {});
  await new Promise(setImmediate);
  page.reply((url) => url.startsWith('/api/ledger?') && url.includes('query=intent-old'), {
    error: 'old response',
  });
  await old;

  assert.equal(page.element('ledger-filter').value, 'intent-new');
  assert.match(page.element('ledger-sub').textContent, /^council-b · no ledger found/);
});

test('seeded chart history precedes a live sample already received', async () => {
  const page = dashboard();
  const seed = page.run('loadHistory()');
  page.run(`
    Date.now = () => ${now};
    pushHistory({
      council_throughput_per_min: 6,
      latency_ms: { p50: 30, p95: 50 },
      council_stage_latency_window: { total: { p95_ms: 60 } },
      council_actor_latency_window: { chairman: { p95_ms: 70 } },
    });
  `);
  page.reply((url) => url === '/api/history', {
    points: [{
      ts_ms: now - 5000,
      council_throughput_per_min: 4,
      p50_ms: 20,
      p95_ms: 40,
      stages: { total: { p95_ms: 50 } },
      actors: { chairman: { p95_ms: 60 } },
    }],
  });
  await seed;

  const series = JSON.parse(page.run(`
    JSON.stringify([
      history.throughput,
      history.p50,
      history.p95,
      history.stageLatency.total,
      history.actorLatency.chairman,
    ])
  `));
  const expectedValues = [[4, 6], [20, 30], [40, 50], [50, 60], [60, 70]];
  for (const [i, points] of series.entries()) {
    assert.deepEqual(points.map(({ ts }) => ts), [now - 5000, now]);
    assert.deepEqual(points.map(({ value }) => value), expectedValues[i]);
  }
});

test('refresh invalidates a pending ledger verification', async () => {
  const page = dashboard();
  const old = page.run('verifyLedger()');
  page.element('ledger-refresh').listeners.get('click')();
  page.reply((url) => url.includes('validate=true'), { error: 'old response' });
  await old;
  assert.equal(page.run('ledgerVerification'), null);
  assert.equal(page.element('ledger-verify').disabled, false);
});

test('a ledger verification error response shows that the check failed', async () => {
  const page = dashboard();
  const verifying = page.run('verifyLedger()');
  page.reply((url) => url.includes('validate=true'), { error: 'upstream unavailable' });
  await verifying;
  assert.equal(page.element('ledger-integrity').textContent, 'check failed');
});

test('a partial walk still reports a detected break', async () => {
  const page = dashboard();
  const verifying = page.run('verifyLedger()');
  page.reply((url) => url.includes('validate=true'), {
    error: 'ledger validation incomplete with a detected break',
    validation_mode: 'partial',
    chains: [chain({ is_valid: false, broken_at: 3 })],
    summary: { invalid_chain_count: 1, entry_count: 10, validated_entry_count: 4 },
  });
  await verifying;
  assert.equal(page.element('ledger-integrity').textContent, 'broken at #3 · c1');
});
