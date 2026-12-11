// k6 load test for the LLM gateway. Run it through loadtest/run.py, which prepares limits,
// injects the outage and checks the results against the gateway's own metrics.
//
//   SCENARIO=baseline  1 client, sequential: pure gateway overhead with no contention
//   SCENARIO=steady    100 req/s for 60 s, mixed teams; run.py injects a provider outage mid-run
//   SCENARIO=spike     5,000 requests from 500 concurrent clients as fast as possible
//
// All traffic uses tier-mock (mock/primary -> mock/backup), so no paid API is called.
import http from 'k6/http';
import { check } from 'k6';
import { Counter, Trend } from 'k6/metrics';

const BASE = __ENV.GATEWAY_URL || 'http://gateway:8000';
const SCENARIO = __ENV.SCENARIO || 'steady';
const ITERATIONS = parseInt(__ENV.LT_ITERATIONS || '5000');
const VUS = parseInt(__ENV.LT_VUS || '500');
const RATE = parseInt(__ENV.LT_RATE || '100');
const DURATION = __ENV.LT_DURATION || '60s';

// share of traffic, and share of that team's requests that stream
const TEAMS = [
  { id: 'search-team', key: __ENV.DEV_KEY_SEARCH_TEAM, weight: 0.40, stream: 0.25 },
  { id: 'batch-jobs', key: __ENV.DEV_KEY_BATCH_JOBS, weight: 0.35, stream: 0.0 },
  { id: 'chat-app', key: __ENV.DEV_KEY_CHAT_APP, weight: 0.25, stream: 0.30 },
];
const STATUSES = ['200', '402', '429', '503', 'other'];   // 503 = shed (overloaded)

// One counter per team x HTTP status so run.py can compare exact counts with /metrics.
const responses = {};
for (const t of TEAMS) {
  for (const s of STATUSES) {
    responses[`${t.id}|${s}`] = new Counter(`resp_${t.id.replace('-', '_')}_${s}`);
  }
}
const overheadMs = new Trend('gateway_overhead_ms');          // from X-Gateway-Overhead-Ms
const servedByBackup = new Counter('served_by_backup');        // fallback happened
const streamsOk = new Counter('streams_ok');
const streamsCorrupt = new Counter('streams_corrupt');         // text differs from what was sent
const bodiesCorrupt = new Counter('bodies_corrupt');
const unexpected = new Counter('unexpected_responses');        // 5xx / 4xx other than 402/429

const scenarios = {
  baseline: { executor: 'per-vu-iterations', vus: 1, iterations: 500, maxDuration: '3m' },
  steady: {
    executor: 'constant-arrival-rate', rate: RATE, timeUnit: '1s', duration: DURATION,
    preAllocatedVUs: 100, maxVUs: 400,
  },
  spike: { executor: 'shared-iterations', vus: VUS, iterations: ITERATIONS, maxDuration: '5m' },
};

export const options = {
  scenarios: { [SCENARIO]: scenarios[SCENARIO] },
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
  // 402/429/503-overloaded are correct answers from the gateway, not failures
  thresholds: { unexpected_responses: ['count==0'], streams_corrupt: ['count==0'], bodies_corrupt: ['count==0'] },
};
http.setResponseCallback(http.expectedStatuses(200, 402, 429, 503));

function pickTeam() {
  if (SCENARIO === 'baseline') return TEAMS[0];
  let r = Math.random();
  for (const t of TEAMS) {
    if ((r -= t.weight) < 0) return t;
  }
  return TEAMS[TEAMS.length - 1];
}

function parseSse(body) {
  return body.split('\n').filter((l) => l.startsWith('data: ')).map((l) => JSON.parse(l.slice(6)));
}

export default function () {
  const team = pickTeam();
  const stream = SCENARIO !== 'baseline' && Math.random() < team.stream;
  // unique text per request: a mixed-up or truncated response cannot pass the check
  const text = `load ${SCENARIO} vu${__VU} it${__ITER} ${Math.random().toString(36).slice(2, 10)}`;
  const res = http.post(`${BASE}/v1/chat`, JSON.stringify({
    model: 'tier-mock', max_tokens: 64, stream,
    messages: [{ role: 'user', content: text }],
  }), {
    headers: { Authorization: `Bearer ${team.key}`, 'Content-Type': 'application/json' },
    tags: { team: team.id, stream: String(stream) },
    timeout: '60s',
  });

  let status = ['200', '402', '429'].includes(String(res.status)) ? String(res.status) : 'other';
  // 503 is fine only when the gateway is shedding load on purpose (not a provider failure)
  if (res.status === 503 && String(res.body).includes('"overloaded"')) status = '503';
  responses[`${team.id}|${status}`].add(1);
  if (status === 'other') {
    unexpected.add(1);
    console.warn(`unexpected ${res.status} for ${team.id}: ${String(res.body).slice(0, 200)}`);
    return;
  }
  if (res.status !== 200) return;

  const served = res.headers['X-Gateway-Model'];
  if (served === 'backup') servedByBackup.add(1);

  if (stream) {
    const events = parseSse(res.body);
    const done = events[events.length - 1] || {};
    const got = events.filter((e) => e.type === 'delta').map((e) => e.content).join('');
    const ok = check(null, {
      'stream ends with done': () => done.type === 'done',
      'stream text intact': () => got === `[mock:${done.model_served}] You said: ${text}`,
    });
    (ok ? streamsOk : streamsCorrupt).add(1);
  } else {
    const body = res.json();
    const ok = check(body, { 'body intact': (b) => b.content === `[mock:${b.model_served}] You said: ${text}` });
    if (!ok) bodiesCorrupt.add(1);
    const oh = parseFloat(res.headers['X-Gateway-Overhead-Ms']);
    if (!isNaN(oh)) overheadMs.add(oh);
  }
}

export function handleSummary(data) {
  const m = data.metrics;
  const v = (name, field = 'count') => (m[name] ? m[name].values[field] : 0);
  const lines = [`scenario=${SCENARIO} requests=${v('http_reqs')} rps=${v('http_reqs', 'rate').toFixed(0)}`];
  for (const t of TEAMS) {
    lines.push(`  ${t.id.padEnd(12)} ` + STATUSES.map((s) => `${s}:${v(`resp_${t.id.replace('-', '_')}_${s}`)}`).join(' '));
  }
  if (m.gateway_overhead_ms) {
    const o = m.gateway_overhead_ms.values;
    lines.push(`  overhead ms  p50=${o.med.toFixed(2)} p95=${o['p(95)'].toFixed(2)} p99=${o['p(99)'].toFixed(2)} avg=${o.avg.toFixed(2)}`);
  }
  lines.push(`  latency ms   p50=${v('http_req_duration', 'med').toFixed(1)} p95=${v('http_req_duration', 'p(95)').toFixed(1)} p99=${v('http_req_duration', 'p(99)').toFixed(1)}`);
  lines.push(`  fallbacks=${v('served_by_backup')} streams_ok=${v('streams_ok')} streams_corrupt=${v('streams_corrupt')} bodies_corrupt=${v('bodies_corrupt')} unexpected=${v('unexpected_responses')}`);
  return {
    [`/results/k6-${SCENARIO}.json`]: JSON.stringify(data, null, 1),
    stdout: lines.join('\n') + '\n',
  };
}
