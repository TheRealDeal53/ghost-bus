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

// ------------------------------------------------------------ find my bus
// The route and stop lists live on the page, so matching is instant and typing never leaves the device.
let bus = null, stop = null, last = null, NET = null, opts = [], active = -1, field = "bus", here = null;
const store = { get() { try { return JSON.parse(localStorage.getItem("stops")) || []; } catch { return []; } }, set(v) { try { localStorage.setItem("stops", JSON.stringify(v)); } catch { /* private mode */ } } };
const loadNet = () => (NET ??= Promise.all([getJSON("/stops.json"), getJSON("/routes.json")]).then(([stops, routes]) => {
  const at = stops.map(() => []);  // stop -> [route, toward]
  for (const [r, dirs] of Object.entries(routes)) for (const [head, ix] of dirs) for (const i of ix) at[i].push([r, head]);
  return { stops, routes, at, byId: new Map(stops.map((s, i) => [s[0], i])), words: stops.map((s) => tokens(s[1])),
    names: Object.keys(routes).sort((x, y) => x.localeCompare(y, "en", { numeric: true })) };
}).catch((e) => { NET = null; throw e; }));

const SAME = { street: "st", avenue: "ave", av: "ave", road: "rd", boulevard: "blvd", drive: "dr", place: "pl", highway: "hwy", parkway: "pkwy", court: "ct", lane: "ln", square: "sq",
  north: "n", south: "s", east: "e", west: "w", northeast: "ne", northwest: "nw", southeast: "se", southwest: "sw", first: "1st", second: "2nd", third: "3rd", fourth: "4th", fifth: "5th",
  sixth: "6th", seventh: "7th", eighth: "8th", ninth: "9th", tenth: "10th", saint: "st", mount: "mt", international: "intl", center: "ctr", centre: "ctr", station: "sta", stn: "sta", university: "univ" };
const tokens = (t) => t.toLowerCase().replace(/['’.]/g, "").split(/[^a-z0-9]+/).filter((w) => w && !["and", "at", "the", "near", "stop"].includes(w)).map((w) => SAME[w] || w);
function near1(a, b) {  // at most one letter wrong, missing or extra
  if (Math.abs(a.length - b.length) > 1) return false;
  let i = 0, x = a.length, y = b.length;
  while (i < x && i < y && a[i] === b[i]) i++;
  while (x > i && y > i && a[x - 1] === b[y - 1]) { x--; y--; }
  return x - i <= 1 && y - i <= 1;
}
// How badly the typed words fit a name: 0 is exact, Infinity is no match. Every typed word must match.
function misfit(q, words) {
  let cost = 0, prev = -1;
  for (const t of q) {
    let best = Infinity, at = -1;
    words.forEach((w, i) => {
      const c = w === t ? 0 : /^\d+$/.test(t) && w.replace(/(st|nd|rd|th)$/, "") === t ? .2 : w.startsWith(t) ? 1 : t.length > 4 && /^[a-z]+$/.test(t) && (near1(t, w) || near1(t, w.slice(0, t.length))) ? 3 : Infinity;
      if (c < best) { best = c; at = i; }
    });
    if (best === Infinity) return Infinity;
    cost += best + (at < prev ? .5 : 0); prev = at;
  }
  return cost + words.length * .01;
}
const routeKey = (t) => t.toLowerCase().replace(/\b(bus|route|rapidride|rapid ride|metro|line|the)\b/g, " ").replace(/[^a-z0-9]+/g, "").replace(/^([a-h])line$/, "$1");
const exactRoute = (net, t) => { const k = routeKey(t); return k ? net.names.find((n) => routeKey(n) === k) || null : null; };
// "7 3rd and pike" typed into one box: the longest beginning that is a route, and the rest
function splitBoth(net, t) {
  const w = t.trim().split(/\s+/);
  for (let n = w.length - 1; n > 0; n--) { const r = exactRoute(net, w.slice(0, n).join(" ")); if (r && !(n === 1 && /^line?$/i.test(w[1]))) return [r, w.slice(n).join(" ").replace(/^(at|on|from|@)\s*/i, "")]; }
  return null;
}
const metres = (s) => Math.round(111132 * Math.hypot(s[2] - here[0], (s[3] - here[1]) * Math.cos(here[0] * Math.PI / 180)));
const away = (m) => (m < 950 ? `${Math.round(m / 10) * 10} m` : `${(m / 1000).toFixed(1)} km`);

const busOption = (net, r) => [{ kind: "bus", route: r, html: `<b class="rt">${esc(r)}</b> <small>${net.routes[r].map((d) => esc(d[0])).join(" ↔ ")}</small>` }];
function busOptions(net, t) {
  const k = routeKey(t), q = tokens(t), raw = t.trim().toLowerCase(), exact = exactRoute(net, t);
  if (exact && /[a-z]/i.test(k)) return busOption(net, exact);  // a lettered line: nothing longer to type
  return net.names.map((n) => { const x = routeKey(n), to = net.routes[n].map((d) => d[0]); return { r: n, to, c: !k ? 1 : x === k ? 0 : x.startsWith(k) || n.toLowerCase().startsWith(raw) ? 1 : q.length && /[a-z]{3}/i.test(t) && misfit(q, tokens(`${n} ${to.join(" ")}`)) < 9 ? 2 : 9 }; })
    .filter((o) => o.c < 9).sort((a, b) => a.c - b.c).flatMap((o) => busOption(net, o.r));
}
const stopOption = (net, i, route, extra) => ({ kind: "stop", id: net.stops[i][0], route, html: `${esc(net.stops[i][1])} <small>#${esc(net.stops[i][0])}${here ? ` · ${away(metres(net.stops[i]))}` : ""}${extra ? ` · ${extra}` : ""}</small>` });
const servedBy = (net, i) => { const r = [...new Set(net.at[i].map((x) => x[0]))], to = net.at[i][0]?.[1]; return esc(`${r.slice(0, 6).join(", ")}${r.length > 6 ? ` +${r.length - 6}` : ""}${to ? ` toward ${to}` : ""}`); };
function stopOptions(net, t) {
  const q = tokens(t), id = t.replace(/^#/, "").trim(), rank = (i) => (net.stops[i][0] === id ? -1 : misfit(q, net.words[i]));
  const order = (ix) => { const l = ix.map((i, n) => [i, q.length || id ? rank(i) : here ? metres(net.stops[i]) : n, n]).filter((x) => x[1] < Infinity); return l.sort((a, b) => a[1] - b[1] || (here ? metres(net.stops[a[0]]) - metres(net.stops[b[0]]) : a[2] - b[2])).map((x) => x[0]); };
  const all = () => order(net.stops.map((_, i) => i)).slice(0, 12);
  if (!bus) return q.length ? all().map((i) => stopOption(net, i, null, servedBy(net, i))) : here ? all().slice(0, 8).map((i) => stopOption(net, i, null, servedBy(net, i))) : [];
  const out = [], dirs = net.routes[bus], hits = dirs.map(([, ix]) => order(ix).slice(0, q.length ? 6 : here ? 4 : 200)), found = hits.find((h) => h.length)?.[0];
  dirs.forEach(([head, ix], d) => {
    let hit = hits[d], extra;
    if (!hit.length && found != null) {  // the other way often stops a block over, under another name
      const [, , la, lo] = net.stops[found], gap = (i) => 111132 * Math.hypot(net.stops[i][2] - la, (net.stops[i][3] - lo) * .674), n = ix.reduce((a, b) => (gap(b) < gap(a) ? b : a));
      if (gap(n) < 400) { hit = [n]; extra = "closest stop this way"; }
    }
    if (hit.length) out.push({ head: `Toward ${head}` }, ...hit.map((i) => stopOption(net, i, bus, extra)));
  });
  if (!out.length && q.length) { const l = all().slice(0, 6); if (l.length) out.push({ head: `The ${bus} does not stop there. These buses do:` }, ...l.map((i) => stopOption(net, i, null, servedBy(net, i)))); }
  return out;
}
function show(list, none = "") {
  opts = list; active = list.findIndex((o) => !o.head);
  const el = $("results"); el.hidden = !list.length; el.scrollTop = 0;
  el.innerHTML = list.map((o, i) => (o.head ? `<div class="head" role="presentation">${esc(o.head)}</div>` : `<div class="opt" role="option" id="o${i}" data-i="${i}">${o.html}</div>`)).join("");
  $("note").textContent = list.length ? "" : none;
  for (const f of ["bus", "q"]) $(f).setAttribute("aria-expanded", String(!!list.length && f === field));
  mark();
}
function mark() {
  document.querySelectorAll(".opt").forEach((e) => { const on = +e.dataset.i === active; e.setAttribute("aria-selected", String(on)); if (on) e.scrollIntoView({ block: "nearest" }); });
  for (const f of ["bus", "q"]) if (f === field && active >= 0) $(f).setAttribute("aria-activedescendant", `o${active}`); else $(f).removeAttribute("aria-activedescendant");
}
const hide = () => show([]);
let typed = 0;
async function suggest() {
  const n = ++typed; let net;
  try { net = await loadNet(); } catch { show([], "Could not load the stop list. Check your connection."); return; }
  if (n !== typed) return;
  if (field === "bus") {
    const t = $("bus").value; bus = exactRoute(net, t);
    const l = busOptions(net, t);
    if (!t.trim()) { hide(); return; }
    const both = !bus && !l.length && splitBoth(net, t);
    if (both) { setBus(both[0]); $("q").value = both[1]; $("q").focus(); $("q").setSelectionRange(both[1].length, both[1].length); return; }  // focusing opens the stop list
    show(l.slice(0, 8), `There is no King County Metro bus "${t.trim()}". Check the number on the sign.`);
  } else {
    if (!bus && $("bus").value.trim()) { const l = busOptions(net, $("bus").value); if (l.length === 1) setBus(l[0].route); }
    const t = $("q").value.trim();
    show(stopOptions(net, t), t ? `No stop matches "${t}". Try one street, like "Pike", or the number on the sign.` : "");
  }
}
function setBus(r) { bus = r; $("bus").value = r || ""; }
function choose(o) {
  if (!o || o.head) return;
  if (o.kind === "bus") { setBus(o.route); $("q").value = ""; $("q").focus(); suggest(); } else pick(o.id, o.route);
}
async function pick(id, route = null) {
  setBus(route); stop = id; last = null; typed++; field = ""; hide(); $("arrivals").innerHTML = '<p class="empty">Checking the buses…</p>';
  if (document.activeElement?.matches("#bus, #q")) document.activeElement.blur();  // closes the phone keyboard over the answer
  history.replaceState(null, "", `?${new URLSearchParams(route ? { route, stop: id } : { stop: id })}`);
  loadArrivals();
  if ($("route").value !== (route || "")) { $("route").value = route || ""; loadRoute(); }
  const net = await loadNet().catch(() => null), s = net?.stops[net.byId.get(id)];
  if (s && stop === id) { $("q").value = s[1]; pin(s, !route); }
}
let marker; function pin(s, zoom) { if (!map) return; marker?.remove(); marker = new maplibregl.Marker({ color: css("--ink") }).setLngLat([s[3], s[2]]).addTo(map); if (zoom) map.easeTo({ center: [s[3], s[2]], zoom: 14.5, duration: 600 }); }

for (const f of ["bus", "q"]) {
  $(f).addEventListener("input", () => { field = f; suggest(); });
  $(f).addEventListener("focus", () => { field = f; $(f).select(); if (f === "q" && stop && last) { show([]); return; } suggest(); });
  $(f).addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault(); const d = e.key === "ArrowDown" ? 1 : -1, n = opts.length; if (!n || active < 0) return;
      do active = (active + d + n) % n; while (opts[active].head); mark();
    } else if (e.key === "Escape") hide();
    else if (e.key === "Enter") { e.preventDefault(); choose(opts[active]); }
  });
  $(f).addEventListener("blur", () => setTimeout(() => { if (!document.activeElement?.matches("#bus, #q")) hide(); }, 150));
}
$("find").addEventListener("submit", (e) => e.preventDefault());
$("results").addEventListener("pointerdown", (e) => { if (e.pointerType === "mouse" && e.target.closest(".opt")) e.preventDefault(); });
$("results").addEventListener("click", (e) => { const b = e.target.closest(".opt"); if (b) choose(opts[+b.dataset.i]); });
$("near").addEventListener("click", () => {
  const say = (t) => { hide(); $("note").textContent = t; };
  if (!navigator.geolocation) return say("This browser cannot share a location. Type your stop instead.");
  say("Finding you…");
  navigator.geolocation.getCurrentPosition(async ({ coords: c }) => {
    here = [c.latitude, c.longitude];
    try {
      const net = await loadNet();
      if (Math.min(...net.stops.map(metres)) > 5000) { here = null; return say("There is no King County Metro stop within 5 km of you."); }
      field = "q"; $("q").value = ""; stop = null; $("arrivals").innerHTML = ""; $("q").focus(); suggest();
    } catch { say("Could not load the stop list. Check your connection."); }
  }, () => say("Your location was not shared. Type your stop instead."), { timeout: 10000, maximumAge: 60000 });
});
$("saved").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) pick(b.dataset.id, b.dataset.route || null); });
const sameFav = (s, id, route) => s[0] === id && (s[2] || "") === (route || "");
function drawSaved() { $("saved").innerHTML = store.get().map((s) => `<button class="btn" type="button" data-id="${esc(s[0])}" data-route="${esc(s[2])}">★ ${s[2] ? `<b>${esc(s[2])}</b> ` : ""}${esc(s[1])}</button>`).join(""); }

function arrivalRow(a, one) {
  let eta, sub, badge;
  if (a.status === "tracked" && a.ours) { eta = `<div class="eta">${inMin(a.ours)}</div>`; sub = `likely ${range(a.early, a.late)}<br>official ${inMin(a.official)}`; }
  else if (a.status === "likely_ghost" || a.status === "canceled") { eta = `<div class="eta gone">${mins(a.official)} min</div>`; sub = "official time"; }
  else { eta = `<div class="eta un">${inMin(a.official)}</div>`; sub = "official time"; }
  if (a.status === "tracked") { const quiet = now() - a.report_ts > 300; badge = quiet ? `<span class="badge b-late">GPS quiet for ${Math.round((now() - a.report_ts) / 60)} min</span>` : `<span class="badge b-ok">bus on GPS</span> <small>${lateText(a)} · seen ${ago(a.report_ts)}</small>`; }
  else badge = { likely_ghost: '<span class="badge b-ghost">likely ghost</span> <small>no bus on this trip</small>', canceled: '<span class="badge b-bad">canceled</span>', late_start: '<span class="badge b-late">starting late</span> <small>its bus is on an earlier trip</small>' }[a.status] || '<span class="badge">not started yet</span>';
  return `<div class="arr"><div>${one ? "" : `<span class="rt">${esc(a.route)}</span> `}<span class="hs">${esc(towards(a.headsign))}</span></div>${eta}<div>${badge}</div><small class="rng">${sub}</small></div>`;
}
const towards = (h) => h.replace(" Via ", " via ");
const real = (a) => a.status !== "likely_ghost" && a.status !== "canceled";
const day = (t) => { const f = (x) => new Date(x * 1000).toLocaleDateString("en-US", { weekday: "long", timeZone: "America/Los_Angeles" }); return f(t) === f(now()) ? "" : f(t) + " "; };
function answer(d, list) {  // the one thing a rider wants to know, for one bus at one stop
  const a = list.find(real), skipped = a ? list.slice(0, list.indexOf(a)) : list, when = skipped.map((x) => clock(x.official)).join(" and "), many = skipped.length > 1,
    warn = !skipped.length ? "" : skipped.every((x) => x.status === "canceled") ? `<p class="warnline"><b>The ${when} ${many ? "buses are" : "bus is"} canceled.</b></p>` : `<p class="warnline"><b>Do not count on the ${when} ${many ? "buses" : "bus"}.</b> Other apps may still show ${many ? "them" : "it"}, but no bus is reporting from ${many ? "those trips" : "that trip"}.</p>`;
  if (!a) { const n = d.scheduled?.[0]; return `<div class="answer"><p class="big">${n ? `${day(n.time)}${clock(n.time)}` : "Not running"}</p><p>${n ? "is the next one on the timetable. None is on the road for this stop yet." : `The ${esc(d.route)} has no more trips from this stop in the next few days.`}</p>${warn}</div>`; }
  const t = a.ours ?? a.official, live = a.status === "tracked" && a.ours;
  return `<div class="answer ${live ? "live" : ""}"><p class="big">${mins(t) ? `${mins(t)} <span>min</span>` : "Now"}</p><p class="to">${esc(d.route)} to ${esc(towards(a.headsign))}, about ${clock(t)}</p>${
    live ? `<p>It is on GPS${lateText(a) ? `, ${lateText(a)}` : ""}. It will likely take ${range(a.early, a.late)}.${mins(a.early) > 1 ? ` Be at the stop by <b>${clock(a.early)}</b> to be safe.` : " Be at the stop now."}</p>`
         : `<p>${a.status === "tracked" ? "It is on the road, but this is the agency's time." : a.status === "late_start" ? "Its bus is still finishing an earlier trip, so it may leave late." : "It has not left yet, so this is the agency's time. We check again when it starts."}</p>`}${warn}</div>`;
}
function drawArrivals() {
  const d = last; if (!d) return;
  const isSaved = store.get().some((s) => sameFav(s, d.stop_id, d.route)), list = d.arrivals.filter((a) => (a.ours ?? a.official) > now() - 45);
  const first = d.route ? list.find(real) : null, rest = d.route ? list.filter((a) => a !== first && real(a)) : list, later = (d.scheduled || []).filter((x) => x.time > now()).slice(list.some(real) ? 0 : 1);
  const html = `<div class="row at"><b>${esc(d.stop)} <small>#${esc(d.stop_id)}</small></b><button class="btn" id="save" type="button" aria-pressed="${isSaved}">${isSaved ? "★ Saved" : "☆ Save"}</button></div>${
    d.stale ? `<p class="err">The agency's feed is ${Math.round((now() - d.feed_time) / 60)} min old, so times may be off.</p>` : ""}${d.route ? answer(d, list) : ""}${
    rest.length ? `${d.route ? '<h3>After that</h3>' : ""}${rest.slice(0, d.route ? 4 : 10).map((a) => arrivalRow(a, d.route)).join("")}` : d.route ? "" : '<p class="empty">No buses in the next hour.</p>'}${
    d.route && later.length && rest.length < 2 ? `<p class="small">Later on the timetable: ${later.map((x) => day(x.time) + clock(x.time)).join(", ")}</p>` : ""}${
    d.route ? '<button class="btn" id="every" type="button">All buses at this stop</button>' : ""}`;
  if (html === drawArrivals.was && $("save")) return;  // unchanged: keep focus and selection
  const had = document.activeElement?.id; drawArrivals.was = html; $("arrivals").innerHTML = html;
  if (had === "save" || had === "every") $(had)?.focus();
  $("save").onclick = () => { const l = store.get(); store.set(isSaved ? l.filter((s) => !sameFav(s, d.stop_id, d.route)) : [[d.stop_id, d.stop, d.route || ""], ...l].slice(0, 6)); drawSaved(); drawArrivals(); };
  if ($("every")) $("every").onclick = () => pick(d.stop_id);
}
async function loadArrivals() {
  if (!stop || document.hidden) return; const id = stop, route = bus;
  try {
    const d = await getJSON(`/api/arrivals?${new URLSearchParams(route ? { stop_id: id, route, horizon_min: 120 } : { stop_id: id })}`);
    if (id !== stop) return;
    const fresh = !last; last = d; drawArrivals();
    if (fresh) $("say").textContent = $("arrivals").querySelector(".answer")?.textContent || `${d.arrivals.length} buses at ${d.stop}`;  // announced once, not on every refresh
  } catch (e) { if (id === stop && !last) $("arrivals").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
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
const u0 = new URLSearchParams(location.search);
if (u0.get("stop")) pick(u0.get("stop"), u0.get("route")); else { loadNet().catch(() => {}); if (matchMedia("(pointer: fine)").matches) $("bus").focus({ preventScroll: true }); }
setInterval(refresh, 20000); setInterval(loadArrivals, 20000); setInterval(drawArrivals, 5000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) { refresh(); loadArrivals(); } });
