// How many riders can one server process keep up to date? Every virtual rider does what an open stop page does
// (deploy/vercel/public/app.js): every 20 seconds it asks for the summary and the buses together, then for the arrivals
// at its stop. Riders arrive evenly over the first ARRIVE seconds. Response times count from then on, failures from the start.
//   k6 run -e BASE=http://127.0.0.1:8791 -e RIDERS=2000 -e SECS=60 -e OUT=raw.json bench/riders.js      (before_after.py runs it)
import http from "k6/http";
import { check, sleep } from "k6";
import { SharedArray } from "k6/data";
import { Trend, Counter, Rate } from "k6/metrics";

const EVERY = 20, RIDERS = Number(__ENV.RIDERS || 1000), SECS = Number(__ENV.SECS || 60), ARRIVE = Number(__ENV.ARRIVE || 30);
const ids = new SharedArray("stops", () => {
  const stops = JSON.parse(open("../deploy/vercel/public/stops.json"));
  return (Array.isArray(stops) ? stops : stops.stops).map((s) => (Array.isArray(s) ? s[0] : s.id));
});
const wait = new Trend("wait_ms", true), refresh = new Trend("refresh_ms", true), asked = new Counter("asked"), all = new Counter("asked_in_all"), failed = new Counter("failed_in_all");
export const options = {
  scenarios: { riders: { executor: "per-vu-iterations", vus: RIDERS, iterations: 1, maxDuration: `${SECS + ARRIVE + 30}s` } },
  summaryTrendStats: ["p(50)", "p(95)", "p(99)", "max"], batch: 6, batchPerHost: 6, discardResponseBodies: true,
};
export function setup() { http.get(`${__ENV.BASE}/api/summary`); return { start: Date.now() }; }
export default function (d) {
  const base = __ENV.BASE, stop = ids[(__VU * 7919) % ids.length], end = d.start + (ARRIVE + SECS) * 1000;
  let next = d.start + (__VU / RIDERS) * ARRIVE * 1000;
  while (next < end) {
    sleep(Math.max(0, (next - Date.now()) / 1000));
    const t = Date.now(), scored = t >= d.start + ARRIVE * 1000;
    const rs = http.batch(["summary", "vehicles"].map((x) => ["GET", `${base}/api/${x}`, null, { timeout: "15s" }]));
    rs.push(http.get(`${base}/api/arrivals?stop_id=${encodeURIComponent(stop)}`, { timeout: "15s" }));
    if (scored) refresh.add(Date.now() - t);
    rs.forEach((r) => { all.add(1); failed.add(check(r, { ok: (x) => x.status === 200 }) ? 0 : 1); if (scored) { wait.add(r.timings.duration); asked.add(1); } });
    next += EVERY * 1000;
  }
}
export function handleSummary(d) { return { [__ENV.OUT || "/dev/stdout"]: JSON.stringify({ riders: RIDERS, arrive_s: ARRIVE, seconds: SECS, every_s: EVERY, metrics: d.metrics }) }; }
