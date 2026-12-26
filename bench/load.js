// Open-loop load test: requests start on a fixed schedule whether or not earlier ones have
// finished, so a stall shows up in the percentiles instead of quietly slowing the test down
// (coordinated omission). Every stop is random, so no cache helps.
//   k6 run -e BASE=http://127.0.0.1:8791 -e RATES=25,50,100,200 -e SECS=12 -e OUT=raw.json bench/load.js
import http from "k6/http";
import { check } from "k6";

const stops = JSON.parse(open("../deploy/vercel/public/stops.json"));
const ids = (Array.isArray(stops) ? stops : stops.stops).map((s) => (Array.isArray(s) ? s[0] : s.id));
const rates = (__ENV.RATES || "25,50,100,200").split(",").map(Number), secs = Number(__ENV.SECS || 12);
const scenarios = {}, thresholds = {};
rates.forEach((r, i) => {
  const n = `r${r}`;
  scenarios[n] = { executor: "constant-arrival-rate", rate: r, timeUnit: "1s", duration: `${secs}s`, startTime: `${i * (secs + 2)}s`, preAllocatedVUs: Math.min(400, r * 2), maxVUs: 600, gracefulStop: "2s" };
  for (const m of ["http_req_duration", "http_reqs", "http_req_failed", "checks", "dropped_iterations"]) thresholds[`${m}{scenario:${n}}`] = [m === "http_req_duration" ? "max>=0" : m === "http_reqs" || m === "dropped_iterations" ? "count>=0" : "rate>=0"];
});
export const options = { scenarios, thresholds, summaryTrendStats: ["p(50)", "p(95)", "p(99)", "max"], discardResponseBodies: false };
export function setup() { http.get(`${__ENV.BASE}/api/summary`); }
export default function () {
  const id = ids[Math.floor(Math.random() * ids.length)];
  const r = http.get(`${__ENV.BASE}/api/arrivals?stop_id=${encodeURIComponent(id)}`, { tags: { name: "arrivals" }, timeout: "10s" });
  check(r, { ok: (x) => x.status === 200 && x.body.includes('"arrivals"') });
}
export function handleSummary(d) { return { [__ENV.OUT || "/dev/stdout"]: JSON.stringify({ secs, rates, metrics: d.metrics }) }; }
