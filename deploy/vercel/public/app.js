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

const store = (k) => ({ get() { try { return JSON.parse(localStorage.getItem(k)) || []; } catch { return []; } }, set(v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* private mode */ } } });
const saved = store("stops"), recent = store("recent");  // [stop id, stop name, route or ""]
const wide = matchMedia("(min-width: 761px)"), calm = matchMedia("(prefers-reduced-motion: reduce)");
const lateText = (t) => { if (t.waiting) return t.departs ? `waiting, leaves ${clock(t.departs)}` : "waiting to depart"; const m = t.delay_min; return m == null ? "" : m > 1 ? `${m} min late` : m < -1 ? `${-m} min early` : "on time"; };

// What is open: {route, stop, trip, view}. It is always the page's address, so back, reload and sharing work.
let S = {}, nav = 0, last = null, NET = null, VEH = [], here = null, ready;

// ------------------------------------------------------------ routes and stops, matched on the device
const loadNet = () => (NET ??= Promise.all([getJSON("/stops.json"), getJSON("/routes.json")]).then(([stops, routes]) => {
  const at = stops.map(() => []);  // stop -> [route, toward]
  for (const [r, dirs] of Object.entries(routes)) for (const [head, ix] of dirs) for (const i of ix) at[i].push([r, head]);
  return { stops, routes, at, byId: new Map(stops.map((s, i) => [s[0], i])), words: stops.map((s) => tokens(s[1])), names: Object.keys(routes).sort(byName) };
}).catch((e) => { NET = null; throw e; }));
const byName = (x, y) => x.localeCompare(y, "en", { numeric: true });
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
const short = (r) => { r = String(r || ""); return /^[A-H] Line$/.test(r) ? r[0] : r.length <= 4 ? r : r.split(/[ -]/).map((w) => w[0]).join(""); };
const routeKey = (t) => t.toLowerCase().replace(/\b(bus|route|rapidride|rapid ride|metro|line|the)\b/g, " ").replace(/[^a-z0-9]+/g, "").replace(/^([a-h])line$/, "$1");
const exactRoute = (net, t) => { const k = routeKey(t); return k ? net.names.find((n) => routeKey(n) === k) || null : null; };
// "7 3rd and pike" typed into one box: the longest beginning that is a route, and the rest
function splitBoth(net, t) {
  const w = t.trim().split(/\s+/);
  for (let n = w.length - 1; n > 0; n--) { const r = exactRoute(net, w.slice(0, n).join(" ")); if (r && !(n === 1 && /^line?$/i.test(w[1]))) return [r, w.slice(n).join(" ").replace(/^(at|on|from|@)\s*/i, "")]; }
  return null;
}
const metres = (s) => Math.round(111132 * Math.hypot(s[2] - here[0], (s[3] - here[1]) * Math.cos(here[0] * Math.PI / 180)));
const away = (m) => (m < 305 ? `${Math.round(m * 3.281 / 50) * 50 || 50} ft` : `${(m / 1609.3).toFixed(1)} mi`);

const busOption = (net, r) => [{ kind: "bus", route: r, html: `<b class="rt">${esc(r)}</b> <small>${net.routes[r].map((d) => esc(d[0])).join(" ↔ ")}</small>` }];
const NEAR_M = 5000, listed = (a, n) => `${a.slice(0, n).join(", ")}${a.length > n ? ` +${a.length - n}` : ""}`;
const routesAt = (net, i) => [...new Set(net.at[i].map((x) => x[0]))].sort(byName);
const servedBy = (net, i) => esc(`${listed(routesAt(net, i), 6)}${net.at[i][0] ? ` toward ${net.at[i][0][1]}` : ""}`);
function stopOption(net, i, route, extra) {
  const s = net.stops[i], sub = [`#${esc(s[0])}`, here && away(metres(s)), extra].filter(Boolean).join(" · ");
  return { to: { stop: s[0], ...(route ? { route } : {}) }, html: `<i class="pin"></i><span>${route ? `<b class="rt">${esc(route)}</b> ` : ""}${esc(s[1])}<small>${sub}</small></span>` };
}
function busOptions(net, t) {
  const k = routeKey(t), q = tokens(t), raw = t.trim().toLowerCase(), exact = exactRoute(net, t);
  const l = exact && /[a-z]/i.test(k) ? [{ r: exact, c: 0 }]  // a lettered line: nothing longer to type
    : net.names.map((r) => { const x = routeKey(r), to = net.routes[r].map((d) => d[0]).join(" "); return { r, c: x === k ? 0 : (k && x.startsWith(k)) || r.toLowerCase().startsWith(raw) ? 1 : q.length && /[a-z]{3}/i.test(t) && misfit(q, tokens(`${r} ${to}`)) < 9 ? 2 : 9 }; });
  return l.filter((o) => o.c < 9).sort((a, b) => a.c - b.c).slice(0, 5).map(({ r }) => ({ to: { route: r }, html: `<b class="tag">${esc(short(r))}</b><span>${esc(/^\d/.test(r) ? `Route ${r}` : r)}<small>${net.routes[r].map((d) => esc(d[0])).join(" ↔ ")}</small></span>` }));
}
function stopOptions(net, t, bus) {
  const q = tokens(t), id = t.replace(/^#/, "").trim(), far = (i) => (here ? metres(net.stops[i]) : 0);
  const order = (ix) => ix.map((i) => [i, net.stops[i][0] === id ? -1 : q.length ? misfit(q, net.words[i]) : Infinity]).filter((x) => x[1] < Infinity).sort((a, b) => a[1] - b[1] || far(a[0]) - far(b[0])).map((x) => x[0]);
  const all = (n) => order(net.stops.map((_, i) => i)).slice(0, n).map((i) => stopOption(net, i, null, servedBy(net, i)));
  if (!bus) return all(10);
  const out = [], dirs = net.routes[bus], hits = dirs.map(([, ix]) => order(ix).slice(0, 5)), found = hits.find((h) => h.length)?.[0];
  dirs.forEach(([head, ix], d) => {
    let hit = hits[d], extra;
    if (!hit.length && found != null) {  // the other way often stops a block over, under another name
      const [, , la, lo] = net.stops[found], gap = (i) => 111132 * Math.hypot(net.stops[i][2] - la, (net.stops[i][3] - lo) * .674), n = ix.reduce((a, b) => (gap(b) < gap(a) ? b : a));
      if (gap(n) < 400) { hit = [n]; extra = "closest stop this way"; }
    }
    if (hit.length) out.push({ head: `Toward ${head}` }, ...hit.map((i) => stopOption(net, i, bus, extra)));
  });
  if (!out.length) { const l = all(6); if (l.length) out.push({ head: `The ${bus} does not stop there. These buses do:` }, ...l); }
  return out;
}
function options(net, t) {
  if (S.route) return stopOptions(net, t, S.route);
  const both = splitBoth(net, t), buses = busOptions(net, t), stops = stopOptions(net, t), out = both ? stopOptions(net, both[1], both[0]) : [];
  if (buses.length) out.push({ head: "Buses" }, ...buses);
  if (stops.length && (!both || !out.length)) out.push({ head: "Stops" }, ...stops);
  return out;
}

// ------------------------------------------------------------ search box
let opts = [], active = -1, typed = 0;
function show(list) {
  opts = list; active = list.findIndex((o) => !o.head);
  const open = list.length > 0;
  $("results").hidden = !open; $("view").hidden = open; $("note").textContent = "";
  $("results").innerHTML = list.map((o, i) => (o.head ? `<div class="head" role="presentation">${esc(o.head)}</div>` : `<div class="opt" role="option" id="o${i}" data-i="${i}">${o.html}</div>`)).join("");
  $("q").setAttribute("aria-expanded", String(open)); mark();
}
function mark(scroll) {
  document.querySelectorAll(".opt").forEach((e) => { const on = +e.dataset.i === active; e.setAttribute("aria-selected", String(on)); if (on && scroll) e.scrollIntoView({ block: "nearest" }); });
  if (active >= 0) $("q").setAttribute("aria-activedescendant", `o${active}`); else $("q").removeAttribute("aria-activedescendant");
}
async function suggest() {
  const n = ++typed, t = $("q").value.trim(); let net;
  $("clear").hidden = !t && !S.route && !S.stop && !S.trip && !S.view;
  if (!t) { show([]); return; }
  try { net = await loadNet(); } catch { show([]); $("note").textContent = "Could not load the stop list. Check your connection."; return; }
  if (n !== typed) return;
  const l = options(net, t); show(l); $("scroll").scrollTop = 0;
  if (!l.length) $("note").textContent = `Nothing matches "${t}". Try a route number, a street like "Pike", or the number on the stop's sign.`;
}
$("q").addEventListener("input", suggest);
$("q").addEventListener("focus", () => { $("q").select(); sheet.to("full"); });
$("q").addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault(); const d = e.key === "ArrowDown" ? 1 : -1, n = opts.length; if (active < 0) return;
    do active = (active + d + n) % n; while (opts[active].head); mark(true);
  } else if (e.key === "Escape") { show([]); $("q").blur(); title(); }
  else if (e.key === "Backspace" && !$("q").value && S.route) { go(S.stop ? { stop: S.stop } : {}); $("q").focus(); }
});
$("find").addEventListener("submit", (e) => { e.preventDefault(); if (opts[active]) go(opts[active].to); });
$("results").addEventListener("click", (e) => { const o = e.target.closest(".opt"); if (o) go(opts[+o.dataset.i].to); });
$("clear").addEventListener("click", () => { $("q").value = ""; if (S.route || S.stop || S.trip || S.view) go({}); else suggest(); $("q").focus(); });
$("chip").addEventListener("click", () => { go(S.stop ? { stop: S.stop } : {}); });
$("back").addEventListener("click", () => { if (!Object.keys(S).length) { show([]); sheet.to("half"); } else if (history.state?.n) history.back(); else go({}); });
$("chips").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) go(S.view === b.dataset.view ? {} : { view: b.dataset.view }); });

// ------------------------------------------------------------ navigation
const KEYS = ["route", "stop", "trip", "view"], q0 = (p) => { const s = new URLSearchParams(KEYS.filter((k) => p[k]).map((k) => [k, p[k]])).toString(); return s ? `?${s}` : "/"; };
function go(p) { history.pushState({ n: (history.state?.n || 0) + 1 }, "", q0(p)); open(); }
// data-go='{"stop":"575"}' on any element in the panel opens it
const link = (p, html, cls = "item") => `<button type="button" class="${cls}" data-go="${esc(JSON.stringify(p))}">${html}</button>`;
$("view").addEventListener("click", (e) => { const b = e.target.closest("[data-go]"); if (b) go(JSON.parse(b.dataset.go)); });
addEventListener("popstate", () => open());
async function title() {  // the search box always says what is open
  const n = nav; $("chip").hidden = !S.route; $("chip").innerHTML = S.route ? `${esc(short(S.route))}<span aria-hidden="true">×</span>` : ""; $("chip").setAttribute("aria-label", `Remove bus ${S.route || ""}`);
  document.body.classList.toggle("deep", Object.keys(S).length > 0); $("back").setAttribute("aria-label", Object.keys(S).length ? "Back" : "Ghost Bus home");
  $("clear").hidden = !Object.keys(S).length; $("q").placeholder = S.route ? "Which stop?" : "Bus and stop, like 7 3rd & Pike"; $("q").value = "";
  $("chips").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === S.view)));
  if (S.stop) { const net = await loadNet().catch(() => null), s = net?.stops[net.byId.get(S.stop)]; if (s && n === nav && document.activeElement !== $("q")) $("q").value = s[1]; }
}
const VIEWS = { near: nearView, ghosts: ghostsView, late: lateView, accuracy: accuracyView, database: databaseView };
function open() {
  const u = new URLSearchParams(location.search), inPanel = $("scroll").contains(document.activeElement), was = S;
  S = Object.fromEntries(KEYS.filter((k) => u.get(k)).map((k) => [k, u.get(k)])); nav++; typed++; last = null; selBus = null; drawArrivals.was = "";
  if (document.activeElement === $("q")) $("q").blur();  // closes the phone keyboard over the answer
  show([]); title(); $("scroll").scrollTop = 0;
  const v = S.trip ? tripView : S.stop ? stopView : S.route ? routeView : VIEWS[S.view] || homeView;
  sheet.to(S.view === "database" || S.view === "accuracy" ? "full" : "half");
  if (!S.trip && !S.route) setPath(empty);
  if (!S.stop) { marker?.remove(); marker = null; }
  drawVeh(); drawRouteStops(was.route !== S.route); v();
  if (inPanel) $("scroll").focus({ preventScroll: true });
}
const put = (html) => { $("view").innerHTML = html; };
const loading = '<p class="empty">Checking the buses…</p>', failed = (e) => put(`<p class="err">${esc(e.message)}</p>`);

// ------------------------------------------------------------ home
const favRow = (s) => link({ stop: s[0], ...(s[2] ? { route: s[2] } : {}) }, `${s[2] ? `<b class="tag">${esc(short(s[2]))}</b>` : '<i class="pin"></i>'}<span>${esc(s[1])}<small>#${esc(s[0])}</small></span><span class="eta" data-eta="${esc(s[0])}|${esc(s[2])}"></span>`);
function homeView() {
  const fav = saved.get(), rec = recent.get().filter((r) => !fav.some((f) => same(f, r[0], r[2]))).slice(0, 4);
  put(`${fav.length || rec.length ? "" : `<h1>Is your bus <em>actually</em> coming?</h1><p class="lead">Search for your bus and stop. Ghost Bus checks it against live GPS, so you know when it will really arrive.</p>
    <div class="tries"><span>Try</span>${link({ route: "7", stop: "575" }, "7 at 3rd &amp; Pike", "btn")}${link({ route: "E Line" }, "E Line", "btn")}${link({ view: "near" }, "Stops near me", "btn")}</div>`}
    ${fav.length ? `<h2>Saved</h2>${fav.map(favRow).join("")}` : ""}${rec.length ? `<h2>Recent</h2>${rec.map(favRow).join("")}` : ""}
    <h2>Right now</h2><div class="stats"></div>
    <p class="keyrow"><span><i style="background:var(--ok)"></i>on time</span><span><i style="background:var(--warn)"></i>5–10 min late</span><span><i style="background:var(--accent)"></i>10+ min late</span><span><i style="background:var(--faint)"></i>waiting</span></p>
    <p class="fine">Tap any bus or stop on the map. Times are estimates: the range holds about 8 times in 10.</p>
    <p class="fine"><a href="/health">System health</a> · <a href="https://github.com/TheRealDeal53/ghost-bus">Source code</a><br>Independent project by Pravanram Vijayabarath, not affiliated with King County Metro. Live data: King County Metro. A bus with a broken GPS unit looks the same as a ghost.</p>`);
  drawStats(); etas();
}
let SUM = null;
function drawStats() {
  const el = $("view").querySelector(".stats"); if (!el || !SUM) return;
  const st = (n, l, v) => (v ? link({ view: v }, `<b>${fmt(n)}</b><small>${l}</small>`, `stat ${v}`) : `<div class="stat"><b>${fmt(n)}</b><small>${l}</small></div>`);
  el.innerHTML = st(SUM.likely_ghosts, "likely ghosts", "ghosts") + st(SUM.late_10min, "running 10+ min late", "late") + st(SUM.buses_reporting, "buses on GPS") + st(SUM.trips_predicted, "trips shown to riders");
}
function etas() {  // minutes until the next real bus, next to each saved or recent stop
  $("view").querySelectorAll("[data-eta]").forEach(async (el) => {
    const [id, route] = el.dataset.eta.split("|");
    try { const d = await arrivalsFor(id, route), a = d.arrivals.find((x) => real(x) && (x.ours ?? x.official) > now() - 30); el.innerHTML = a ? esc(inMin(a.ours ?? a.official)) : "<small>none soon</small>"; } catch { el.textContent = ""; }
  });
}

// ------------------------------------------------------------ one stop
const arrivalsFor = (id, route) => getJSON(`/api/arrivals?${new URLSearchParams(route ? { stop_id: id, route, horizon_min: 120 } : { stop_id: id })}`);
const same = (s, id, route) => s[0] === id && (s[2] || "") === (route || "");
async function stopView() {
  put(loading); const n = nav, id = S.stop, route = S.route; loadArrivals(true);
  if (route) loadPath();
  const net = await loadNet().catch(() => null), s = net?.stops[net.byId.get(id)]; if (n !== nav || !s) return;
  recent.set([[id, s[1], route || ""], ...recent.get().filter((r) => !same(r, id, route))].slice(0, 8));
  pin(s); if (!route) look([[s[3], s[2]]], 15.5);
}
async function loadArrivals(first) {
  if (!S.stop || document.hidden) return; const n = nav;
  try {
    const [d, net] = await Promise.all([arrivalsFor(S.stop, S.route), loadNet()]); if (n !== nav) return;
    last = { ...d, routes: routesAt(net, net.byId.get(d.stop_id)), at: net.stops[net.byId.get(d.stop_id)] }; drawArrivals();
    if (first) {
      $("say").textContent = $("view").querySelector(".answer")?.textContent || `${d.arrivals.length} buses at ${d.stop}`;  // announced once, not on every refresh
      await ready; if (n !== nav) return;
      const a = d.route && d.arrivals.find((x) => x.status === "tracked"), b = a && VEH.find((v) => v[8] === a.trip), p = [last.at[3], last.at[2]];
      selBus = b?.[0] || null; drawVeh(); if (d.route) look(b ? [p, [b[2], b[1]]] : [p], 15.5);  // the stop and the bus coming to it
    }
  } catch (e) { if (n === nav && !last) failed(e.message === "unknown stop" ? { message: "There is no King County Metro stop with that number." } : e); }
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
function arrivalRow(a, one) {
  let eta, sub, badge;
  if (a.status === "tracked" && a.ours) { eta = `<div class="eta">${inMin(a.ours)}</div>`; sub = `likely ${range(a.early, a.late)}<br>official ${inMin(a.official)}`; }
  else if (a.status === "likely_ghost" || a.status === "canceled") { eta = `<div class="eta gone">${mins(a.official)} min</div>`; sub = "official time"; }
  else { eta = `<div class="eta un">${inMin(a.official)}</div>`; sub = "official time"; }
  if (a.status === "tracked") { const quiet = now() - a.report_ts > 300; badge = quiet ? `<span class="badge b-late">GPS quiet for ${Math.round((now() - a.report_ts) / 60)} min</span>` : `<span class="badge b-ok">bus on GPS</span> <small>${lateText(a)} · seen ${ago(a.report_ts)}</small>`; }
  else badge = { likely_ghost: '<span class="badge b-ghost">likely ghost</span> <small>no bus on this trip</small>', canceled: '<span class="badge b-bad">canceled</span>', late_start: '<span class="badge b-late">starting late</span> <small>its bus is on an earlier trip</small>' }[a.status] || '<span class="badge">not started yet</span>';
  return `<button type="button" class="arr" data-go="${esc(JSON.stringify({ trip: a.trip }))}"><div>${one ? "" : `<span class="rt">${esc(a.route)}</span> `}<span class="hs">${esc(towards(a.headsign))}</span></div>${eta}<div>${badge}</div><small class="rng">${sub}</small></button>`;
}
function drawArrivals() {
  const d = last; if (!d || !S.stop || !d.at) return;
  const isSaved = saved.get().some((s) => same(s, d.stop_id, d.route)), list = d.arrivals.filter((a) => (a.ours ?? a.official) > now() - 45);
  const first = d.route ? list.find(real) : null, rest = d.route ? list.filter((a) => a !== first && real(a)) : list, later = (d.scheduled || []).filter((x) => x.time > now()).slice(list.some(real) ? 0 : 1);
  const html = `<h1 class="name">${esc(d.stop)}</h1><p class="fine">Stop #${esc(d.stop_id)}${here ? ` · ${away(metres(d.at))} away` : ""}</p>
    ${d.stale ? `<p class="err">The agency's feed is ${Math.round((now() - d.feed_time) / 60)} min old, so times may be off.</p>` : ""}${d.route ? answer(d, list) : ""}
    ${d.routes.length > 1 ? `<div class="picks" role="group" aria-label="Buses at this stop">${link({ stop: d.stop_id }, "All", `pick${d.route ? "" : " on"}`)}${d.routes.map((r) => link({ stop: d.stop_id, route: r }, esc(short(r)), `pick${r === d.route ? " on" : ""}`)).join("")}</div>` : ""}
    <div class="acts"><button class="btn" id="save" type="button" aria-pressed="${isSaved}">${isSaved ? "★ Saved" : "☆ Save"}</button><button class="btn" id="share" type="button">Share</button><a class="btn" target="_blank" rel="noopener" href="https://www.google.com/maps/dir/?api=1&amp;travelmode=walking&amp;destination=${d.at[2]},${d.at[3]}">Walk there</a></div>${
    rest.length ? `${d.route ? "<h2>After that</h2>" : ""}${rest.slice(0, d.route ? 4 : 15).map((a) => arrivalRow(a, d.route)).join("")}` : d.route ? "" : '<p class="empty">No buses in the next hour.</p>'}${
    d.route && later.length && rest.length < 2 ? `<p class="fine">Later on the timetable: ${later.map((x) => day(x.time) + clock(x.time)).join(", ")}</p>` : ""}`;
  if (html === drawArrivals.was) return;  // unchanged: keep focus and selection
  const had = document.activeElement?.id, x = $("view").querySelector(".picks")?.scrollLeft; drawArrivals.was = html; put(html);
  const p = $("view").querySelector(".picks"), on = p?.querySelector(".on"); if (p) p.scrollLeft = x ?? Math.max(0, on.offsetLeft - 120);
  if (had === "save" || had === "share") $(had)?.focus();
  $("save").onclick = () => { const l = saved.get(); saved.set(isSaved ? l.filter((s) => !same(s, d.stop_id, d.route)) : [[d.stop_id, d.stop, d.route || ""], ...l].slice(0, 8)); drawArrivals(); };
  $("share").onclick = async () => { try { if (navigator.share) await navigator.share({ title: document.title, url: location.href }); else { await navigator.clipboard.writeText(location.href); $("share").textContent = "Link copied"; } } catch { /* cancelled */ } };
}

// ------------------------------------------------------------ one route
let dir = 0;
async function routeView() {
  const n = nav; dir = 0; put(loading); loadPath(true);
  let net; try { net = await loadNet(); } catch { return failed({ message: "Could not load the stop list. Check your connection." }); }
  if (n !== nav) return;
  const r = net.names.find((x) => x.toLowerCase() === S.route.toLowerCase()); if (!r) return failed({ message: `There is no King County Metro bus "${S.route}".` });
  S.route = r; title(); drawRoute(net);
}
function drawRoute(net) {
  const dirs = net.routes[S.route], [, ix] = dirs[dir], live = VEH.filter((v) => v[3] === S.route).length, near = here && ix.reduce((a, b) => (metres(net.stops[b]) < metres(net.stops[a]) ? b : a)), item = (i) => link({ route: S.route, stop: net.stops[i][0] }, `<i class="pin"></i><span>${esc(net.stops[i][1])}${i === near ? `<small>${away(metres(net.stops[i]))} from you</small>` : ""}</span>`);
  put(`<h1 class="name"><b class="tag big">${esc(short(S.route))}</b>${esc(/^\d/.test(S.route) ? `Route ${S.route}` : S.route)}</h1><p class="fine">${live ? `${live} ${live === 1 ? "bus" : "buses"} on GPS now.` : "No bus on GPS right now."} Pick your stop to see when the next one comes.</p>
    <div class="seg" role="group" aria-label="Direction">${dirs.map((d, i) => `<button type="button" data-dir="${i}" aria-pressed="${i === dir}">To ${esc(d[0])}</button>`).join("")}</div>
    ${here && metres(net.stops[near]) < NEAR_M ? `<h2>Closest to you</h2>${item(near)}<h2>All stops</h2>` : ""}<div class="line">${ix.map(item).join("")}</div>`);
  $("view").querySelectorAll("[data-dir]").forEach((b) => (b.onclick = () => { dir = +b.dataset.dir; drawRoute(net); $("view").querySelector(`[data-dir="${dir}"]`).focus(); drawRouteStops(true); }));
}
async function loadPath(zoom) {
  const n = nav; try { const r = await getJSON(`/api/route?route=${encodeURIComponent(S.route)}`); if (n !== nav) return; setPath(lines(r.paths)); if (zoom) look(r.paths.flat(), 14); } catch { if (n === nav) setPath(empty); }
}

// ------------------------------------------------------------ one bus
async function tripView() { put(loading); await loadTrip(true); }
async function loadTrip(first) {
  const n = nav; let t; if (document.hidden) return;
  try { t = await getJSON(`/api/trip?trip=${encodeURIComponent(S.trip)}`); } catch (e) { if (n === nav && first) failed(e.message.includes("live feed") ? { message: "That trip has ended." } : e); return; }
  if (n !== nav) return;
  if (first) { await ready; if (n !== nav) return; }
  const v = VEH.find((x) => x[8] === S.trip); selBus = v?.[0] || null; drawVeh(); if (first) { setPath(lines([t.path])); if (v) look([[v[2], v[1]]], 14.5); }
  const state = { likely_ghost: '<span class="badge b-ghost">likely ghost</span> No bus is reporting from this trip.', canceled: '<span class="badge b-bad">canceled</span>' }[t.status] || (t.report_ts ? `<span class="badge b-ok">bus on GPS</span> ${lateText(t)} · seen ${ago(t.report_ts)}` : "Not on GPS yet.");
  put(`<h1 class="name"><b class="tag big">${esc(short(t.route))}</b>${esc(towards(t.headsign))}</h1><p class="fine">${state}${v ? ` · bus ${esc(v[0])}` : ""}</p>
    <div class="acts">${link({ route: t.route }, `All stops of the ${esc(t.route)}`, "btn")}</div>${t.stops.length ? `<h2>Next stops</h2><div class="line">${t.stops.map((s) => link({ route: t.route, stop: s.stop_id }, `<i class="pin"></i><span>${esc(s.name)}<small>official ${inMin(s.official)}</small></span><span class="eta">${inMin(s.ours ?? s.official)}</span>`)).join("")}</div>` : '<p class="empty">No more stops on this trip.</p>'}`);
}

// ------------------------------------------------------------ near me, ghosts, late
let dot;
function locate() {
  return new Promise((ok, no) => {
    if (!navigator.geolocation) return no(new Error("This browser cannot share a location. Search for your stop instead."));
    navigator.geolocation.getCurrentPosition(({ coords: c }) => {
      here = [c.latitude, c.longitude];
      if (map) { const el = document.createElement("div"); el.className = "me"; dot?.remove(); dot = new maplibregl.Marker({ element: el }).setLngLat([here[1], here[0]]).addTo(map); }
      ok();
    }, () => no(new Error("Your location was not shared. Search for your stop instead.")), { timeout: 10000, maximumAge: 60000 });
  });
}
async function nearView() {
  const n = nav; put('<p class="empty">Finding you…</p>');
  try {
    const [net] = await Promise.all([loadNet(), locate()]); if (n !== nav) return;
    const l = net.stops.map((s, i) => [i, metres(s)]).sort((a, b) => a[1] - b[1]);
    if (l[0][1] > NEAR_M) { here = null; dot?.remove(); throw new Error("There is no King County Metro stop within 3 miles of you."); }
    const top = l.slice(0, 12); look([[here[1], here[0]], ...top.slice(0, 5).map(([i]) => [net.stops[i][3], net.stops[i][2]])], 16);
    put(`<h1 class="name">Stops near you</h1><p class="fine">Your location stays on this device.</p>${top.map(([i, m]) => link({ stop: net.stops[i][0] }, `<i class="pin"></i><span>${esc(net.stops[i][1])}<small>${away(m)} · ${servedBy(net, i)}</small></span>`)).join("")}`);
  } catch (e) { if (n === nav) failed(e); }
}
async function feedList(url, name, sub, none, rows) {
  const n = nav; if (!$("view").querySelector(".name")) put(loading);
  try { const d = await getJSON(url); if (n !== nav) return; const l = rows(d); put(`<h1 class="name">${name}</h1><p class="fine">${sub}</p>${l.join("") || `<p class="empty">${none}</p>`}`); } catch (e) { if (n === nav) failed(e); }
}
const tripRow = (x, right) => link({ trip: x.trip }, `<b class="tag">${esc(short(x.route))}</b><span>${esc(towards(x.headsign))}${right[1] ? `<small>${right[1]}</small>` : ""}</span><span class="eta">${right[0]}</span>`);
function ghostsView() { return feedList("/api/ghosts", "Likely ghosts", "Apps still show these trips 10+ minutes after they should have left, but no bus is reporting from them.", "None right now.", (d) => d.ghosts.map((x) => tripRow(x, [clock(x.sched_start), `should have left ${x.minutes_overdue} min ago`]))); }
function lateView() { return feedList("/api/late?min_minutes=10", "Running latest", "Buses on the road, by how late they are now.", "No bus is 10+ minutes late.", (d) => d.late.map((x) => tripRow(x, [`${x.delay_min} min`, `bus ${esc(x.vehicle)}`]))); }

// ------------------------------------------------------------ accuracy and database
function accuracyView() {
  put(`<h1 class="name">How accurate is it?</h1><p class="fine">Every number reproduces from a script in the <a href="https://github.com/TheRealDeal53/ghost-bus">repository</a>. Live accuracy, speed and failure tests are on <a href="/health">System health</a>.</p><div class="findings" id="findings">${loading}</div>`); findings();
}
function databaseView() {
  put(`<h1 class="name">Query the archive</h1><p class="fine">Positions live in <b>GhostDB</b>, a columnar time-series database written from scratch in C++20. It runs inside this site's serverless function over <span id="arch">archived real positions</span>.</p>
    <textarea id="sql" spellcheck="false" aria-label="GhostQL query">${EXAMPLES[0][1]}</textarea><div class="examples" id="examples">${EXAMPLES.map((e, i) => `<button class="btn" type="button" data-i="${i}">${esc(e[0])}</button>`).join("")}</div><button class="btn primary" id="run" type="button">Run query</button><div id="qout"></div>`);
  $("examples").onclick = (e) => { const b = e.target.closest("button"); if (b) { $("sql").value = EXAMPLES[b.dataset.i][1]; runQuery(); } };
  $("run").onclick = runQuery; $("sql").onkeydown = (e) => { if ((e.metaKey || e.ctrlKey) && e.key === "Enter") runQuery(); };
  getJSON("/api/archive").then((a) => { ROUTES = a.routes; if ($("arch")) $("arch").textContent = `${fmt(a.rows)} archived real positions`; }).catch(() => {});
}
const EXAMPLES = [["Most delayed routes", "SELECT route, count(*), avg(delay) FROM positions WHERE delay > 5m GROUP BY route ORDER BY avg(delay) DESC LIMIT 10"],
  ["Delay by 30 min", "SELECT bucket(ts, 30m) AS t, count(*), avg(delay) FROM positions GROUP BY t ORDER BY t"],
  ["Buses per route", "SELECT route, count_distinct(vehicle) FROM positions GROUP BY route ORDER BY count_distinct(vehicle) DESC LIMIT 10"],
  ["Downtown box", "SELECT count(*), avg(speed) FROM positions WHERE lat BETWEEN 47.600 AND 47.615 AND lon BETWEEN -122.345 AND -122.325"],
  ["Query plan", "EXPLAIN SELECT count(*) FROM positions WHERE delay > 10m AND route = '100001'"]];
let ROUTES = {};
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
  try {
    const r = await getJSON("/results.json"), b = r.benchmark, f = r.forecast.at_10_min, g = r.ghost_study, v = r.forecast.rider_view;
    $("findings").innerHTML = [
      [`−${f.improvement_pct}%`, `arrival error vs the official feed 10 min out (${f.official_mae_min} → ${f.ours_mae_min} min) on ${fmt(f.trips)} trips of a day the model never saw. 95% interval: ${f.improvement_ci.join("–")}%.`],
      [`${r.forecast.range_coverage_pct}%`, "of buses arrived inside the predicted range on that day. The target is 80%."],
      [`${v.official.bus_came_2min_before_eta_pct} → ${v.ours.bus_came_2min_before_eta_pct}%`, "chance that the bus comes 2+ min before the time shown, the error that makes you miss it."],
      [`${b.geomean_p95_speedup}×`, `faster than indexed PostgreSQL at p95: geometric mean of ${b.queries.length} queries over ${b.rows / 1e6}M positions, identical results.${b.geomean_ci ? ` 95% interval: ${b.geomean_ci.join("–")}×.` : ""}${b.geomean_p95_without_block_sums ? ` It is ${b.geomean_p95_without_block_sums}× without the one query answered from stored totals, and ${b.geomean_p95_vs_duckdb}× against DuckDB.` : ""}`],
      [`${b.postgres_gb} → ${b.ghostdb_gb} GB`, `for the same ${b.rows / 1e6}M positions in PostgreSQL with its indexes and in GhostDB.`],
      [`${g.ghosts} ghosts`, `in the batch study: ${g.rate_pct}% of ${fmt(g.observable_trips)} trips watched from start to finish.`],
    ].map(([n, p]) => `<div class="finding"><div class="n">${esc(n)}</div><p>${esc(p)}</p></div>`).join("");
  } catch (e) { $("findings").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
}


// ------------------------------------------------------------ map
let map, marker, selBus = null;
const dark = matchMedia("(prefers-color-scheme: dark)"), empty = { type: "FeatureCollection", features: [] };
const styleURL = () => `https://tiles.openfreemap.org/styles/${dark.matches ? "dark" : "positron"}`;
const lines = (ps) => ({ type: "FeatureCollection", features: ps.map((c) => ({ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: c } })) });
const points = (rows) => ({ type: "FeatureCollection", features: rows.map(([lon, lat, properties]) => ({ type: "Feature", geometry: { type: "Point", coordinates: [lon, lat] }, properties })) });
const tone = (d, waiting) => (waiting || d == null ? "--faint" : d >= 600 ? "--accent" : d >= 300 ? "--warn" : "--ok");
const vehData = () => points(VEH.filter((v) => !S.route || v[3] === S.route || v[0] === selBus).map((v) => [v[2], v[1], { id: v[0], label: short(v[3]), color: css(tone(v[5], v[6])), late: v[0] === selBus ? 1e6 : v[6] ? -1 : v[5] ?? -2, trip: v[8] || "", sel: v[0] === selBus }]));
const DATA = { path: empty, stops: empty, rstops: empty, veh: empty };
function setData(k, d) { DATA[k] = d; map?.getSource(k)?.setData(d); }
const setPath = (d) => setData("path", d), drawVeh = () => setData("veh", vehData());
async function drawRouteStops(changed) {
  if (!S.route) return setData("rstops", empty); if (!changed && DATA.rstops !== empty) return;
  const n = nav, net = await loadNet().catch(() => null), dirs = net?.routes[S.route]; if (n !== nav || !dirs) return;
  const ix = S.stop ? dirs.flatMap((d) => d[1]) : dirs[dir]?.[1] || dirs[0][1]; setData("rstops", points(ix.map((i) => [net.stops[i][3], net.stops[i][2], { id: net.stops[i][0] }])));
}
// The free dark style is nearly black on black. Lift its streets, water, parks and names so people can find their way.
const NIGHT = [[/^background$/, "background-color", "#1d2129"], [/^water$/, "fill-color", "#0f1a2c"], [/^waterway$/, "line-color", "#0f1a2c"], [/wood|park/, "fill-color", "#1c2a26"], [/residential/, "fill-color", "#20242d"], [/^building$/, "fill-color", "#262b35"],
  [/highway_(path|minor)/, "line-color", "#343b48"], [/highway_major_(inner|subtle)/, "line-color", "#434c5c"], [/highway_motorway_(inner|subtle)/, "line-color", "#5a6579"], [/casing/, "line-color", "#1a1e26"], [/^(highway_name|place)/, "text-color", "#b3bbc9"], [/^(highway_name|place)/, "text-halo-color", "#1d2129"],
  [/^water_name/, "text-color", "#7f9cc4"], [/^water_name/, "text-halo-color", "#0f1a2c"]];
function addLayers() {
  if (map.getSource("veh")) return;
  if (dark.matches) for (const l of map.getStyle().layers) for (const [id, prop, color] of NIGHT) if (id.test(l.id)) map.setPaintProperty(l.id, prop, color);
  for (const k of Object.keys(DATA)) map.addSource(k, { type: "geojson", data: DATA[k] });
  const ink = css("--ink"), surface = css("--surface"), dots = (id, minzoom, r) => map.addLayer({ id, type: "circle", source: id, minzoom, paint: { "circle-color": surface, "circle-stroke-color": id === "rstops" ? css("--ghost") : css("--muted"), "circle-stroke-width": 1.8, "circle-radius": ["interpolate", ["linear"], ["zoom"], minzoom, r, 17, 7] } });
  map.addLayer({ id: "path", type: "line", source: "path", layout: { "line-join": "round", "line-cap": "round" }, paint: { "line-color": css("--ghost"), "line-width": ["interpolate", ["linear"], ["zoom"], 10, 3, 15, 6], "line-opacity": .8 } });
  dots("stops", 14, 3); dots("rstops", 11, 2);
  map.addLayer({ id: "veh", type: "circle", source: "veh", layout: { "circle-sort-key": ["get", "late"] }, paint: { "circle-color": ["get", "color"], "circle-stroke-color": ["case", ["get", "sel"], ink, surface], "circle-stroke-width": ["case", ["get", "sel"], 3, 1.5],
    "circle-radius": ["interpolate", ["linear"], ["zoom"], 9, ["case", ["get", "sel"], 9, 4], 12, ["case", ["get", "sel"], 13, 7], 13.5, 13] } });
  map.addLayer({ id: "lab", type: "symbol", source: "veh", minzoom: 13, layout: { "text-field": ["get", "label"], "text-size": 11.5, "text-font": ["Noto Sans Bold"], "text-allow-overlap": true, "text-ignore-placement": true, "symbol-sort-key": ["get", "late"] }, paint: { "text-color": surface } });
}
function pad() { return wide.matches ? { top: 90, bottom: 60, left: 460, right: 60 } : { top: 140, bottom: Math.min(sheet.shown(), innerHeight * .5) + 40, left: 40, right: 40 }; }
function look(ps, maxZoom) {  // bring points into the part of the map the panel does not cover
  if (!map || !ps.length) return; const b = new maplibregl.LngLatBounds(); ps.forEach((p) => b.extend(p));
  map.fitBounds(b, { padding: pad(), maxZoom, duration: calm.matches ? 0 : 700 });
}
function pin(s) { if (!map) return; marker?.remove(); marker = new maplibregl.Marker({ color: css("--ghost") }).setLngLat([s[3], s[2]]).addTo(map); }
function initMap() {
  try { map = new maplibregl.Map({ container: "map", style: styleURL(), center: [-122.33, 47.61], zoom: 11.3, minZoom: 8, maxZoom: 18, attributionControl: false, pitchWithRotate: false, dragRotate: false }); }
  catch { $("map").innerHTML = '<p class="empty nomap">This browser cannot show the map. Search still works.</p>'; return; }
  map.touchZoomRotate.disableRotation();
  map.addControl(new maplibregl.AttributionControl({ compact: true }), "bottom-right");
  if (wide.matches) map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "bottom-right");
  map.addControl({ onAdd() { const d = document.createElement("div"); d.className = "maplibregl-ctrl maplibregl-ctrl-group"; d.innerHTML = '<button type="button" aria-label="Stops near me" class="locate"><svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="6.5"/><circle cx="12" cy="12" r="2" fill="currentColor"/><path d="M12 2.5v3M12 18.5v3M2.5 12h3M18.5 12h3"/></svg></button>'; d.firstChild.onclick = () => go({ view: "near" }); return d; }, onRemove() {} }, "bottom-right");
  if (!wide.matches) setTimeout(() => document.querySelector(".maplibregl-ctrl-attrib")?.classList.remove("maplibregl-compact-show"), 6000);  // the (i) button reopens it
  map.on("style.load", addLayers); dark.addEventListener("change", () => map.setStyle(styleURL()));
  loadNet().then((net) => setData("stops", points(net.stops.map((s) => [s[3], s[2], { id: s[0] }])))).catch(() => {});
  const under = (p, r) => { const layers = ["veh", "rstops", "stops"].filter((l) => map.getLayer(l)); const h = layers.length ? map.queryRenderedFeatures([[p.x - r, p.y - r], [p.x + r, p.y + r]], { layers }) : []; return h.find((f) => f.layer.id === "veh") || h[0]; };
  map.on("click", (e) => {  // generous hit area: the dots are small on a phone
    const f = under(e.point, matchMedia("(pointer: coarse)").matches ? 14 : 6), p = f?.properties;
    if (f?.layer.id === "veh") { if (p.trip) go({ trip: p.trip }); else { $("say").textContent = "This bus is not on a trip."; } }
    else if (f) go({ stop: p.id, ...(S.route && f.layer.id === "rstops" ? { route: S.route } : {}) });
    else { show([]); $("q").blur(); title(); sheet.to("peek"); }
  });
  map.on("mousemove", (e) => (map.getCanvas().style.cursor = under(e.point, 6) ? "pointer" : ""));
}

// ------------------------------------------------------------ phone sheet: follows the finger, keeps its speed, can be caught mid-flight
const sheet = (() => {
  const el = $("panel"), body = $("scroll"); let y = 0, v = 0, target = "half", raf = 0, grab = null, H = 0;
  const at = (n) => (n === "full" ? 0 : n === "half" ? Math.max(0, H - innerHeight * .46) : H - 118);
  const shown = () => H - y;
  function draw() { el.style.transform = `translate3d(0,${y}px,0)`; const c = document.querySelector(".maplibregl-ctrl-bottom-right"); if (c) c.style.transform = `translateY(${-Math.min(shown(), H - at("half"))}px)`; }
  function settle(n, flick) {
    target = n; el.dataset.at = n; cancelAnimationFrame(raf); const end = at(n);
    if (calm.matches || document.hidden) { y = end; v = 0; draw(); return; }
    const w = 2 * Math.PI / .34, z = flick ? .84 : 1; let t0 = performance.now();
    const step = (t) => {
      let dt = Math.min(.05, (t - t0) / 1000); t0 = t;
      for (; dt > 0; dt -= .004) { const h = Math.min(.004, dt); v += (-w * w * (y - end) - 2 * z * w * v) * h; y += v * h; }
      if (Math.abs(y - end) < .4 && Math.abs(v) < 8) { y = end; v = 0; draw(); return; }
      draw(); raf = requestAnimationFrame(step);
    }; raf = requestAnimationFrame(step);
  }
  function measure() { if (wide.matches) { cancelAnimationFrame(raf); el.style.transform = ""; const c = document.querySelector(".maplibregl-ctrl-bottom-right"); if (c) c.style.transform = ""; return; } H = el.offsetHeight; y = at(target); v = 0; el.dataset.at = target; draw(); }
  const down = (cy) => { cancelAnimationFrame(raf); grab = { y0: y, c0: cy, on: false, hist: [[performance.now(), cy]], top: body.scrollTop }; };
  function move(cy, force) {  // true when the sheet, not its content, takes the movement
    if (!grab) return false; const d = cy - grab.c0;
    if (!grab.on) { if (Math.abs(d) < 6) return false; if (!force && target === "full" && !(d > 0 && body.scrollTop <= 0)) { grab = null; return false; } grab.on = true; grab.c0 = cy; }
    let to = grab.y0 + cy - grab.c0; if (to < 0) to = (to * H * .55) / (H + .55 * -to); y = Math.min(to, H - 60);
    grab.hist.push([performance.now(), cy]); if (grab.hist.length > 6) grab.hist.shift(); draw(); return true;
  }
  function up() {
    if (!grab) return false; const { on, hist } = grab; grab = null; if (!on) { if (y !== at(target)) settle(target); return false; }
    const now_ = performance.now(), r = hist.filter((h) => now_ - h[0] < 100); v = r.length > 1 ? ((r.at(-1)[1] - r[0][1]) / Math.max(8, r.at(-1)[0] - r[0][0])) * 1000 : 0;
    const land = y + (v / 1000) * .99 / .01; settle(["full", "half", "peek"].reduce((a, b) => (Math.abs(at(b) - land) < Math.abs(at(a) - land) ? b : a)), Math.abs(v) > 300); return true;
  }
  const side = (e) => { const s = e.target.closest?.(".picks, .scroll, textarea"); return s && (s.tagName === "TEXTAREA" || s.scrollWidth > s.clientWidth) ? s : null; };
  let sx = 0, sy = 0;
  el.addEventListener("touchstart", (e) => { if (wide.matches || e.touches.length > 1) return; sx = e.touches[0].clientX; sy = e.touches[0].clientY; if (e.target.closest("textarea")) return; down(sy); }, { passive: true });
  el.addEventListener("touchmove", (e) => { if (!grab) return; const t = e.touches[0]; if (!grab.on && side(e) && Math.abs(t.clientX - sx) > Math.abs(t.clientY - sy)) { grab = null; settle(target); return; } if (move(t.clientY, !!e.target.closest("#grab")) && e.cancelable) e.preventDefault(); }, { passive: false });
  for (const k of ["touchend", "touchcancel"]) el.addEventListener(k, up);
  let dragged = false; const g = $("grab");
  g.addEventListener("pointerdown", (e) => { if (e.pointerType === "touch" || wide.matches) return; g.setPointerCapture(e.pointerId); down(e.clientY); });
  g.addEventListener("pointermove", (e) => { if (e.pointerType !== "touch" && grab) move(e.clientY, true); });
  g.addEventListener("pointerup", (e) => { if (e.pointerType !== "touch") dragged = up(); });
  g.addEventListener("click", () => { if (dragged) { dragged = false; return; } settle(target === "full" ? "half" : target === "half" ? "full" : "half"); });
  body.addEventListener("focusin", (e) => { if (!wide.matches && target !== "full" && e.target !== body && e.target.matches(":focus-visible")) settle("full"); });
  addEventListener("resize", measure); wide.addEventListener("change", measure);
  return { to: (n) => { if (!wide.matches && !grab) settle(n); }, shown, measure };
})();

// ------------------------------------------------------------ live updates
async function refresh() {
  if (document.hidden) return;
  const [s, v] = await Promise.allSettled([getJSON("/api/summary"), getJSON("/api/vehicles")]);
  if (s.status === "fulfilled") { SUM = s.value; $("n-ghosts").textContent = fmt(SUM.likely_ghosts); $("n-late").textContent = fmt(SUM.late_10min); drawStats(); }
  const age = SUM ? now() - SUM.feed_time : Infinity; document.body.classList.toggle("old", age > 180); $("chips").dataset.feed = SUM ? `Live feed is ${Math.round(age / 60)} min old` : "Live feed unavailable";
  if (v.status === "fulfilled") { VEH = v.value.vehicles; drawVeh(); }
}
async function tick() { await refresh(); if (S.stop) loadArrivals(); else if (S.trip) loadTrip(); else if (S.view === "ghosts") ghostsView(); else if (S.view === "late") lateView(); else if (!Object.keys(S).length) etas(); }

initMap(); sheet.measure(); ready = refresh(); open();
setInterval(tick, 20000); setInterval(drawArrivals, 5000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) tick(); });
if (wide.matches && !location.search) $("q").focus({ preventScroll: true });
