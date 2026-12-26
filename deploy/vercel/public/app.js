const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const fmt = (n) => (n == null ? "–" : n.toLocaleString());
const now = () => Date.now() / 1000;
const mins = (t) => Math.max(0, Math.round((t - now()) / 60));
const inMin = (t) => (mins(t) ? `${mins(t)} min` : "now");
const clock = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", timeZone: "America/Los_Angeles" });
const ago = (t) => { const s = Math.max(0, Math.round(now() - t)); return s < 90 ? `${s}s ago` : `${Math.round(s / 60)} min ago`; };
const range = (a, b) => { const x = mins(a), y = mins(b); return x === y ? (x ? `${x} min` : "now") : `${x}–${y} min`; };
async function getJSON(url, opts) {
  const r = await fetch(url, opts); const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Something went wrong. Try again in a moment.");
  return d;
}

// ------------------------------------------------------------ map
let map, VEH = [], routeFilter = "", popup, openTrip = null, routeReq = 0;
const dark = matchMedia("(prefers-color-scheme: dark)");
const styleURL = () => `https://tiles.openfreemap.org/styles/${dark.matches ? "dark" : "positron"}`;
const empty = { type: "FeatureCollection", features: [] };
const lines = (ps) => ({ type: "FeatureCollection", features: ps.map((c) => ({ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: c } })) });
function tone(d, waiting) { return waiting || d == null ? "--faint" : d >= 600 ? "--accent" : d >= 300 ? "--warn" : "--ok"; }
function vehData() {
  const f = VEH.filter((v) => !routeFilter || v[3].toLowerCase() === routeFilter);
  return { type: "FeatureCollection", features: f.map((v) => ({ type: "Feature", geometry: { type: "Point", coordinates: [v[2], v[1]] },
    properties: { id: v[0], route: v[3], head: v[4], color: css(tone(v[5], v[6])), late: v[6] ? -1 : v[5] ?? -1, ts: v[7], trip: v[8] || "" } })) };
}
let pathData = empty;
function addLayers() {
  if (map.getSource("veh")) return;
  map.addSource("path", { type: "geojson", data: pathData });
  map.addLayer({ id: "path", type: "line", source: "path", layout: { "line-join": "round", "line-cap": "round" }, paint: { "line-color": css("--ghost"), "line-width": 4, "line-opacity": .75 } });
  map.addSource("veh", { type: "geojson", data: vehData() });
  map.addLayer({ id: "veh", type: "circle", source: "veh", layout: { "circle-sort-key": ["get", "late"] }, paint: { "circle-color": ["get", "color"], "circle-stroke-color": css("--surface"),
    "circle-stroke-width": 1.5, "circle-radius": ["interpolate", ["linear"], ["zoom"], 9, 4, 12, 6, 15, 12] } });
  map.addLayer({ id: "lab", type: "symbol", source: "veh", minzoom: 12.5, layout: { "text-field": ["get", "route"], "text-size": 12, "text-font": ["Noto Sans Regular"], "text-offset": [0, 1.3], "text-optional": true },
    paint: { "text-color": css("--ink"), "text-halo-color": css("--surface"), "text-halo-width": 1.5 } });
}
function setPath(d) { pathData = d; map?.getSource("path")?.setData(d); }
function initMap() {
  try {
    map = new maplibregl.Map({ container: "map", style: styleURL(), center: [-122.3, 47.6], zoom: 10.6, minZoom: 8, maxZoom: 17, attributionControl: { compact: true }, cooperativeGestures: matchMedia("(pointer: coarse)").matches });
  } catch { $("map").innerHTML = '<p class="empty" style="padding:16px">This browser cannot show the map. Everything else on the page still works.</p>'; return; }
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
  map.on("style.load", addLayers);
  dark.addEventListener("change", () => map.setStyle(styleURL()));
  map.on("click", (e) => {  // generous 10 px hit area: the dots are small on a phone
    const p = e.point, hit = map.getLayer("veh") && map.queryRenderedFeatures([[p.x - 10, p.y - 10], [p.x + 10, p.y + 10]], { layers: ["veh"] });
    if (hit?.length) showBus(hit[0].properties, hit[0].geometry.coordinates);
  });
  map.on("mousemove", "veh", () => (map.getCanvas().style.cursor = "pointer")); map.on("mouseleave", "veh", () => (map.getCanvas().style.cursor = ""));
}
async function showBus(p, at) {
  popup?.remove(); openTrip = p.trip || null;
  const mine = openTrip;
  popup = new maplibregl.Popup({ maxWidth: "310px" }).setLngLat(at).setHTML(`<div class="pop"><b>${esc(p.route || "Not on a route")}</b> ${esc(p.head)}<br><small>Bus ${esc(p.id)} · GPS ${ago(p.ts)}</small></div>`).addTo(map);
  popup.on("close", () => { if (openTrip === mine) { openTrip = null; if (!routeFilter) setPath(empty); else loadRoute(); } });
  if (!p.trip) return;
  try {
    const t = await getJSON(`/api/trip?trip=${encodeURIComponent(p.trip)}`);
    if (openTrip !== mine) return;
    setPath(lines([t.path]));
    popup.setHTML(`<div class="pop"><b>${esc(t.route)}</b> ${esc(t.headsign)}<br><small>Bus ${esc(p.id)} · GPS ${t.report_ts ? ago(t.report_ts) : "–"} · ${lateText(t)}</small>${
      t.stops.length ? `<table><thead><tr><th>Next stops</th><th class="num">Ours</th><th class="num">Official</th></tr></thead><tbody>${t.stops.slice(0, 5).map((s) =>
        `<tr><td>${esc(s.name)}</td><td class="num"><b>${s.ours ? inMin(s.ours) : "–"}</b></td><td class="num">${inMin(s.official)}</td></tr>`).join("")}</tbody></table>` : ""}</div>`);
  } catch { /* the trip just ended: the basic popup is still right */ }
}
function lateText(t) {
  if (t.waiting) return t.departs ? `waiting, leaves ${clock(t.departs)}` : "waiting to depart";
  const m = t.delay_min; return m == null ? "" : m > 1 ? `${m} min late` : m < -1 ? `${-m} min early` : "on time";
}
async function loadRoute() {
  const n = ++routeReq; openTrip = null; popup?.remove(); routeFilter = $("route").value.trim().toLowerCase(); $("clear").hidden = !routeFilter;
  map?.getSource("veh")?.setData(vehData());
  if (!routeFilter) { setPath(empty); return; }
  try {
    const r = await getJSON(`/api/route?route=${encodeURIComponent(routeFilter)}`);
    if (n !== routeReq) return;
    setPath(lines(r.paths));
    const b = new maplibregl.LngLatBounds(); r.paths.flat().forEach((c) => b.extend(c)); map?.fitBounds(b, { padding: 40, duration: 600 });
  } catch { if (n === routeReq) setPath(empty); }
}
let rt; $("route").addEventListener("input", () => { clearTimeout(rt); rt = setTimeout(loadRoute, 300); });
$("clear").addEventListener("click", () => { $("route").value = ""; loadRoute(); });

// ------------------------------------------------------------ live panels
async function refresh() {
  if (document.hidden) return;
  const [s, v, g, l] = await Promise.allSettled(["summary", "vehicles", "ghosts", "late?min_minutes=10"].map((u) => getJSON("/api/" + u)));
  const f = $("feed");
  if (s.status === "fulfilled") {
    const d = s.value, age = Math.round(now() - d.feed_time);
    f.innerHTML = `<span class="dot ${age > 90 ? "stale" : "live"}"></span><span>${age > 90 ? `Feed is ${Math.round(age / 60)} min old` : "Live"}</span>`;
    $("s-buses").textContent = fmt(d.buses_reporting); $("s-trips").textContent = fmt(d.trips_predicted); $("s-ghosts").textContent = fmt(d.likely_ghosts); $("s-late").textContent = fmt(d.late_10min);
  } else f.innerHTML = `<span class="dot stale"></span><span>Live feed unavailable</span>`;
  if (v.status === "fulfilled") {
    VEH = v.value.vehicles; map?.getSource("veh")?.setData(vehData());
    const names = [...new Set(VEH.map((x) => x[3]).filter(Boolean))].sort((a, b) => a.localeCompare(b, "en", { numeric: true }));
    $("routes").innerHTML = names.map((n) => `<option value="${esc(n)}">`).join("");
  }
  const table = (el, r, rows, head, none) => { $(el).innerHTML = r.status === "rejected" ? `<p class="err">${esc(r.reason.message)}</p>` : rows(r.value).length ? `<table><thead><tr>${head}</tr></thead><tbody>${rows(r.value).join("")}</tbody></table>` : `<p class="empty">${none}</p>`; };
  table("ghosts", g, (d) => d.ghosts.map((x) => `<tr><td class="route">${esc(x.route)}</td><td class="muted">${esc(x.headsign)}</td><td class="num">${clock(x.sched_start)}</td></tr>`), "<th>Route</th><th>Toward</th><th>Due to leave</th>", "None right now.");
  table("late", l, (d) => d.late.slice(0, 15).map((x) => `<tr><td class="route">${esc(x.route)}</td><td class="muted">${esc(x.headsign)}</td><td class="num">${x.delay_min} min</td></tr>`), "<th>Route</th><th>Toward</th><th>Late by</th>", "No bus is 10+ minutes late.");
}

// ------------------------------------------------------------ my stop
let stop = null, last = null, STOPS = null;
const store = { get() { try { return JSON.parse(localStorage.getItem("stops")) || []; } catch { return []; } }, set(v) { try { localStorage.setItem("stops", JSON.stringify(v)); } catch { /* private mode */ } } };
const loadStops = async () => (STOPS ??= await getJSON("/stops.json"));
const stopButtons = (rows) => { $("results").innerHTML = rows.map((s) => `<button data-id="${esc(s[0])}">${esc(s[1])} <small>#${esc(s[0])}${s[4] != null ? ` · ${s[4]} m` : ""}</small></button>`).join("") || '<p class="empty">No matching stop.</p>'; };
let qt; $("q").addEventListener("input", (e) => {
  clearTimeout(qt); const q = e.target.value.trim().toLowerCase().replace(/ and /g, " & ");
  if (q.length < 2) { $("results").innerHTML = ""; return; }
  qt = setTimeout(async () => {
    try { const w = q.split(/\s+/); stopButtons((await loadStops()).filter((s) => s[0] === q || w.every((x) => s[1].toLowerCase().includes(x))).slice(0, 8)); }
    catch { $("results").innerHTML = '<p class="err">Could not load the stop list. Check your connection.</p>'; }
  }, 120);
});
$("near").addEventListener("click", () => {
  if (!navigator.geolocation) { $("results").innerHTML = '<p class="err">This browser cannot share a location. Search by name instead.</p>'; return; }
  $("results").innerHTML = '<p class="empty">Finding you…</p>';
  navigator.geolocation.getCurrentPosition(async ({ coords: c }) => {
    try {
      const k = Math.cos(c.latitude * Math.PI / 180), rows = (await loadStops()).map((s) => [...s, Math.round(111132 * Math.hypot(s[2] - c.latitude, (s[3] - c.longitude) * k))]).sort((a, b) => a[4] - b[4]);
      if (rows[0][4] > 5000) $("results").innerHTML = '<p class="empty">No King County Metro stops within 5 km of you.</p>'; else stopButtons(rows.slice(0, 6));
    } catch { $("results").innerHTML = '<p class="err">Could not load the stop list. Check your connection.</p>'; }
  }, () => { $("results").innerHTML = '<p class="err">Location was not shared. Search by name instead.</p>'; }, { timeout: 10000, maximumAge: 60000 });
});
function pick(id) { stop = id; last = null; $("results").innerHTML = ""; $("q").value = ""; history.replaceState(null, "", `?stop=${encodeURIComponent(id)}`); $("arrivals").innerHTML = '<p class="empty">Loading…</p>'; loadArrivals(); }
$("results").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) pick(b.dataset.id); });
$("saved").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) pick(b.dataset.id); });
function drawSaved() { $("saved").innerHTML = store.get().map((s) => `<button class="btn" data-id="${esc(s[0])}">★ ${esc(s[1])}</button>`).join(""); }
function drawArrivals() {
  const d = last; if (!d) return;
  const isSaved = store.get().some((s) => s[0] === d.stop_id);
  const rows = d.arrivals.filter((a) => (a.ours ?? a.official) > now() - 45).slice(0, 10).map((a) => {
    let eta, sub, badge;
    if (a.status === "tracked" && a.ours) { eta = `<div class="eta">${inMin(a.ours)}</div>`; sub = `likely ${range(a.early, a.late)}<br>official ${inMin(a.official)}`; }
    else if (a.status === "likely_ghost" || a.status === "canceled") { eta = `<div class="eta gone">${mins(a.official)} min</div>`; sub = "official time"; }
    else { eta = `<div class="eta un">${inMin(a.official)}</div>`; sub = "official time"; }
    if (a.status === "tracked") { const quiet = now() - a.report_ts > 300; badge = quiet ? `<span class="badge b-late">GPS quiet for ${Math.round((now() - a.report_ts) / 60)} min</span>` : `<span class="badge b-ok">bus on GPS</span> <small>${lateText(a)} · seen ${ago(a.report_ts)}</small>`; }
    else badge = { likely_ghost: '<span class="badge b-ghost">likely ghost</span> <small>no bus on this trip</small>', canceled: '<span class="badge b-bad">canceled</span>', late_start: '<span class="badge b-late">starting late</span> <small>its bus is on an earlier trip</small>' }[a.status] || '<span class="badge">not started yet</span>';
    return `<div class="arr"><div><span class="rt">${esc(a.route)}</span> <span class="hs">${esc(a.headsign)}</span></div>${eta}<div>${badge}</div><small class="rng">${sub}</small></div>`;
  }).join("");
  $("arrivals").innerHTML = `<div class="row" style="justify-content:space-between"><b>${esc(d.stop)} <small>#${esc(d.stop_id)}</small></b><button class="btn" id="save" aria-pressed="${isSaved}">${isSaved ? "★ Saved" : "☆ Save"}</button></div>${d.stale ? `<p class="err">The agency's feed is ${Math.round((now() - d.feed_time) / 60)} min old, so times may be off.</p>` : ""}${rows || '<p class="empty">No buses in the next hour.</p>'}`;
  $("save").onclick = () => { const l = store.get(); store.set(isSaved ? l.filter((s) => s[0] !== d.stop_id) : [[d.stop_id, d.stop], ...l].slice(0, 5)); drawSaved(); drawArrivals(); };
}
async function loadArrivals() {
  if (!stop || document.hidden) return; const id = stop;
  try { const d = await getJSON(`/api/arrivals?stop_id=${encodeURIComponent(id)}`); if (id === stop) { last = d; drawArrivals(); } }
  catch (e) { if (id === stop && !last) $("arrivals").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
}

// ------------------------------------------------------------ GhostQL
const EXAMPLES = [["Most delayed routes", "SELECT route, count(*), avg(delay) FROM positions WHERE delay > 5m GROUP BY route ORDER BY avg(delay) DESC LIMIT 10"],
  ["Delay by 30 min", "SELECT bucket(ts, 30m) AS t, count(*), avg(delay) FROM positions GROUP BY t ORDER BY t"],
  ["Buses per route", "SELECT route, count_distinct(vehicle) FROM positions GROUP BY route ORDER BY count_distinct(vehicle) DESC LIMIT 10"],
  ["Downtown box", "SELECT count(*), avg(speed) FROM positions WHERE lat BETWEEN 47.600 AND 47.615 AND lon BETWEEN -122.345 AND -122.325"],
  ["Query plan", "EXPLAIN SELECT count(*) FROM positions WHERE delay > 10m AND route = '100001'"]];
let ROUTES = {};
$("examples").innerHTML = EXAMPLES.map((e, i) => `<button class="btn" data-i="${i}">${esc(e[0])}</button>`).join("");
$("examples").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) { $("sql").value = EXAMPLES[b.dataset.i][1]; runQuery(); } });
$("run").addEventListener("click", runQuery);
$("sql").addEventListener("keydown", (e) => { if ((e.metaKey || e.ctrlKey) && e.key === "Enter") runQuery(); });
const cell = (c, v) => v == null ? "" : c === "route" && ROUTES[v] ? `${esc(ROUTES[v])} <small>${esc(v)}</small>` : c === "t" || c === "ts" ? esc(new Date(v).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })) : typeof v === "number" ? (Number.isInteger(v) ? v.toLocaleString() : v.toFixed(2)) : esc(v);
async function runQuery() {
  $("qout").innerHTML = '<p class="qstats">running…</p>';
  try {
    const d = await getJSON("/api/query", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ sql: $("sql").value }) });
    if (d.plan) { $("qout").innerHTML = `<pre class="plan">${esc(d.plan)}</pre>`; return; }
    const s = d.stats;
    $("qout").innerHTML = `<p class="qstats">scanned <b>${fmt(s.rows_scanned)}</b> rows · skipped <b>${s.blocks_skipped}/${s.blocks_total}</b> blocks · engine time <b>${s.exec_ms.toFixed(2)} ms</b> · ${d.row_count} result rows</p><div class="scroll"><table><thead><tr>${d.columns.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead><tbody>${d.rows.map((r) => `<tr>${r.map((v, i) => `<td class="num">${cell(d.columns[i], v)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  } catch (e) { $("qout").innerHTML = `<p class="err" style="margin-top:12px">${esc(e.message)}</p>`; }
}
async function findings() {
  getJSON("/api/archive").then((a) => { ROUTES = a.routes; $("arch").textContent = `${fmt(a.rows)} archived real positions`; }).catch(() => {});
  try {
    const r = await getJSON("/results.json"), b = r.benchmark, f = r.forecast.at_10_min, g = r.ghost_study, v = r.forecast.rider_view;
    $("findings").innerHTML = [
      [`−${f.improvement_pct}%`, `arrival error vs the official feed 10 min out (${f.official_mae_min} → ${f.ours_mae_min} min) on ${fmt(f.trips)} trips of a day the model never saw. 95% interval: ${f.improvement_ci.join("–")}%.`],
      [`${r.forecast.range_coverage_pct}%`, "of buses arrived inside the predicted range on that day. The target is 80%."],
      [`${v.official.bus_came_2min_before_eta_pct} → ${v.ours.bus_came_2min_before_eta_pct}%`, "chance that the bus comes 2+ min before the time shown, the error that makes you miss it."],
      [`${b.geomean_p95_speedup}×`, `faster than indexed PostgreSQL at p95: geometric mean of ${b.queries.length} queries over ${b.rows / 1e6}M positions, identical results.${b.geomean_ci ? ` 95% interval: ${b.geomean_ci.join("–")}×.` : ""}`],
      [`${b.postgres_gb} → ${b.ghostdb_gb} GB`, `for the same ${b.rows / 1e6}M positions in PostgreSQL with its indexes and in GhostDB.`],
      [`${g.ghosts} ghosts`, `in the batch study: ${g.rate_pct}% of ${fmt(g.observable_trips)} trips watched from start to finish.`],
    ].map(([n, p]) => `<div class="finding"><div class="n">${esc(n)}</div><p>${esc(p)}</p></div>`).join("");
  } catch (e) { $("findings").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
}

initMap(); drawSaved(); refresh(); findings();
const s0 = new URLSearchParams(location.search).get("stop"); if (s0) pick(s0);
setInterval(refresh, 20000); setInterval(loadArrivals, 20000); setInterval(drawArrivals, 5000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) { refresh(); loadArrivals(); } });
