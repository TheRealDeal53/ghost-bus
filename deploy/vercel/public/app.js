/* The rider's page. One question: is my bus actually coming? Search, then one answer, then what comes after it.
   The words are in verdict.js, matching what people type in search.js, saved buses and alerts in commute.js, the map in map.js. */
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const now = () => Date.now() / 1000;
const mins = (t) => Math.max(0, Math.round((t - now()) / 60));
const inMin = (t) => (mins(t) ? `${mins(t)} min` : "now"), when = (a) => (live(a, now()) ? inMin(due(a)) : clock(due(a)));  // minutes count down only for a bus we can see
const clock = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", timeZone: "America/Los_Angeles" });
const day = (t) => { const f = (x) => new Date(x * 1000).toLocaleDateString("en-US", { weekday: "long", timeZone: "America/Los_Angeles" }); return f(t) === f(now()) ? "" : f(t) + " "; };
const ago = (t) => { const s = Math.max(0, Math.round(now() - t)); return s < 90 ? `${s} seconds ago` : `${Math.round(s / 60)} minutes ago`; };
const towards = (h) => h.replace(/ (Via|Of|And|The) /g, (w) => w.toLowerCase()), busName = (r) => (/^\d/.test(r) ? `Route ${r}` : r);
async function getJSON(url, opts) {
  let r; try { r = await fetch(url, opts); } catch { throw new Error("You seem to be offline. We'll keep trying."); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Something went wrong. Try again in a moment.");
  return d;
}
const store = (k) => ({ get() { try { return JSON.parse(localStorage.getItem(k)) || []; } catch { return []; } }, set(v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* private mode */ } } });
const saved = store("stops"), recent = store("recent");  // [stop id, stop name, route or ""]
const same = (s, id, route) => s[0] === id && (s[2] || "") === (route || "");
const ICON = { ok: "M5 12.5l4.5 4.5L19 7.5", late: "M12 7v5l3.2 2M12 3.5a8.5 8.5 0 1 0 0 17 8.5 8.5 0 0 0 0-17z", idle: "M12 7v5l3.2 2M12 3.5a8.5 8.5 0 1 0 0 17 8.5 8.5 0 0 0 0-17z", ghost: "M6 20V11a6 6 0 0 1 12 0v9l-2-1.7L14 20l-2-1.7L10 20l-2-1.7zM10 11v.01M14 11v.01", bad: "M6 6l12 12M18 6L6 18" };
const icon = (k) => `<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="${ICON[k]}"/></svg>`;

// What is open: {route, stop, trip, view}. It is always the page's address, so back, reload and sharing work.
let S = {}, nav = 0, last = null, NET = null, NET_NOW = null, VEH = [], SUM = null, here = null, whyOpen = false;

// ------------------------------------------------------------ search box
let opts = [], active = -1, typed = 0, typing = false;
function show(list) {
  opts = list; active = list.findIndex((o) => !o.head);
  const open = list.length > 0; $("results").hidden = !open; $("note").textContent = "";
  $("results").innerHTML = list.map((o, i) => (o.head ? `<div class="head" role="presentation">${esc(o.head)}</div>` : `<div class="opt" role="option" id="o${i}" data-i="${i}">${o.html}</div>`)).join("");
  $("q").setAttribute("aria-expanded", String(open)); document.body.classList.toggle("searching", typing); mark();
}
function mark(scroll) {
  document.querySelectorAll(".opt").forEach((e) => { const on = +e.dataset.i === active; e.setAttribute("aria-selected", String(on)); if (on && scroll) e.scrollIntoView({ block: "nearest" }); });
  if (active >= 0) $("q").setAttribute("aria-activedescendant", `o${active}`); else $("q").removeAttribute("aria-activedescendant");
}
async function suggest() {
  const n = ++typed, t = $("q").value.trim(); let net; typing = Boolean(t);
  $("clear").hidden = !t && !Object.keys(S).length;
  if (!t) { show([]); return; }
  try { net = await loadNet(); } catch { show([]); $("note").textContent = "Could not load the list of stops. Check your connection."; return; }
  if (n !== typed) return;
  const l = options(net, t); show(l);
  if (notOurs(t)) $("note").textContent = "Link light rail, trains and ferries are not Metro's, so Ghost Bus can't check them.";
  else if (!l.length) $("note").textContent = `Nothing matches "${t}". Try a route number, a street like "Pike", or the number on the bus stop sign.`;
}
$("q").addEventListener("input", suggest);
$("q").addEventListener("focus", () => { $("q").select(); if (touch.matches) $("find").scrollIntoView({ block: "start", behavior: calm.matches ? "auto" : "smooth" }); });
$("q").addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault(); const d = e.key === "ArrowDown" ? 1 : -1, n = opts.length; if (active < 0) return;
    do active = (active + d + n) % n; while (opts[active].head); mark(true);
  } else if (e.key === "Escape") { typing = false; $("q").blur(); show([]); title(); }
  else if (e.key === "Backspace" && !$("q").value && S.route) { go(S.stop ? { stop: S.stop } : {}); $("q").focus(); }
});
$("find").addEventListener("submit", (e) => { e.preventDefault(); if (opts[active]) go(opts[active].to); });
$("results").addEventListener("click", (e) => { const o = e.target.closest(".opt"); if (o) go(opts[+o.dataset.i].to); });
$("clear").addEventListener("click", () => { $("q").value = ""; if (Object.keys(S).length) go({}); else suggest(); $("q").focus(); });
$("chip").addEventListener("click", () => go(S.stop ? { stop: S.stop } : {}));
$("back").addEventListener("click", () => { if (history.state?.n) history.back(); else go({}); });
$("home").addEventListener("click", (e) => { if (e.metaKey || e.ctrlKey || e.shiftKey) return; e.preventDefault(); go({}); });

// ------------------------------------------------------------ navigation
const KEYS = ["route", "stop", "trip", "view"], q0 = (p) => { const s = new URLSearchParams(KEYS.filter((k) => p[k]).map((k) => [k, p[k]])).toString(); return s ? `?${s}` : "/"; };
function go(p) { history.pushState({ n: (history.state?.n || 0) + 1 }, "", q0(p)); open(); }
// data-go='{"stop":"575"}' on any element opens it
const link = (p, html, cls = "item") => `<button type="button" class="${cls}" data-go="${esc(JSON.stringify(p))}">${html}</button>`;
$("main").addEventListener("click", (e) => { const b = e.target.closest("[data-go]"); if (b) go(JSON.parse(b.dataset.go)); });
addEventListener("popstate", () => open());
async function title() {  // the search box always says what is open
  const n = nav, deep = Object.keys(S).length > 0; $("chip").hidden = !S.route; $("chip").innerHTML = S.route ? `${esc(short(S.route))}<span aria-hidden="true">×</span>` : ""; $("chip").setAttribute("aria-label", `Remove bus ${S.route || ""}`);
  document.body.classList.toggle("home", !deep); $("clear").hidden = !deep; $("q").placeholder = S.route ? "Which stop?" : deep ? "Bus and stop" : "Your bus and stop, like 44 UW"; $("q").value = "";
  if (S.stop) { const net = await loadNet().catch(() => null), s = net?.stops[net.byId.get(S.stop)]; if (s && n === nav && document.activeElement !== $("q")) $("q").value = s[1]; }
}
const VIEWS = { commute: commuteView, near: nearView, ghosts: ghostsView, map: mapView };
function open() {
  const u = new URLSearchParams(location.search);
  if (u.get("view") === "accuracy" || u.get("view") === "database") return location.replace(`/about${u.get("route") ? `?route=${encodeURIComponent(u.get("route"))}` : ""}#${u.get("view")}`);  // addresses shared before these moved
  S = Object.fromEntries(KEYS.filter((k) => u.get(k)).map((k) => [k, u.get(k)])); nav++; typed++; last = null; selBus = null; whyOpen = false; typing = false; put.was = "";
  const focus = $("main").contains(document.activeElement) && document.activeElement !== $("q"); if (document.activeElement === $("q")) $("q").blur();  // closes the phone keyboard over the answer
  show([]); title(); $("more").onclick = null; scrollTo(0, 0); document.body.classList.toggle("full", S.view === "map");
  setPath(empty); setStops([]); pin(null); drawVeh(); document.title = "Ghost Bus: is your bus actually coming?";
  (S.trip ? tripView : S.view === "commute" ? commuteView : S.stop ? stopView : S.route ? routeView : VIEWS[S.view] || homeView)();
  if (Object.keys(S).length && now() - busesAt > 20) loadBuses();
  if (focus) $("main").focus({ preventScroll: true });
}
function put(html, more = "") {  // unchanged pages are left alone, so focus, selection and an open "How we know" survive updates
  if (put.was === html + more) return; const had = document.activeElement?.id; put.was = html + more; $("view").innerHTML = html; $("more").innerHTML = more; if (had && had !== "q" && $(had)) $(had).focus({ preventScroll: true });
}
const loading = '<p class="empty">Checking…</p>', failed = (e) => { showMap(false); put(`<p class="err">${esc(e.message)}</p>${link({}, "Start over", "btn")}`); };

// ------------------------------------------------------------ home
const line = (tag, name, attr, sub = "") => `<b class="tag">${esc(short(tag))}</b><span>${esc(name)}${sub}<small class="v" ${attr}></small></span><span class="eta"></span>`;
const favRow = (s) => link({ stop: s[0], ...(s[2] ? { route: s[2] } : {}) }, s[2] ? line(s[2], s[1], `data-eta="${esc(s[0])}|${esc(s[2])}"`) : `<i class="pin"></i><span>${esc(s[1])}<small>All buses at this stop</small></span>`);
async function homeView() {
  const n = nav, mine = commutes.get(), fav = saved.get().filter((f) => !mine.some((c) => c.stop === f[0] && c.route === f[2])), known = (r) => fav.some((f) => same(f, r[0], r[2])) || mine.some((c) => c.stop === r[0] && c.route === r[2]), rec = recent.get().filter((r) => !known(r)).slice(0, 3); showMap(false);
  let tries = ""; if (!fav.length && !mine.length && !rec.length) { const net = await loadNet().catch(() => null); if (n !== nav) return; tries = net ? examples(net).map(favRow).join("") : ""; }
  put(`${link({ view: "near" }, `<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 21s-6.5-6-6.5-11a6.5 6.5 0 0 1 13 0c0 5-6.5 11-6.5 11z"/><circle cx="12" cy="10" r="2.2"/></svg>Show buses near me`, "btn wide")}${ask()}
    ${mine.length || fav.length ? `<h2>Your buses</h2>${mine.map(commuteRow).join("")}${fav.map(favRow).join("")}` : ""}${rec.length ? `<h2>Recent</h2>${rec.map(favRow).join("")}` : ""}${tries ? `<h2>See how it works</h2>${tries}` : ""}`,
  `<p class="pulse" id="pulse"></p><p class="foot">${link({ view: "map" }, "See every bus on a map", "inline")}<br>Seattle and King County only. Not affiliated with King County Metro. A bus with broken GPS can look like one that isn't coming.</p>`);
  pulse(); etas(); commuteStates();
}
const examples = (net) => [["7", "575"], ["44", null, 47.6605, -122.3131], ["E Line", null, 47.6114, -122.3372]].flatMap(([r, id, lat, lon]) => {  // three busy buses at stops that exist in today's schedule
  if (!net.routes[r]) return []; const ix = net.routes[r].flatMap((d) => d[1]), i = id && net.byId.has(id) ? net.byId.get(id) : ix.reduce((a, b) => (metresFrom(net.stops[b], lat ?? 47.61, lon ?? -122.33) < metresFrom(net.stops[a], lat ?? 47.61, lon ?? -122.33) ? b : a));
  return [[net.stops[i][0], net.stops[i][1], r]];
});
function pulse() {
  const el = $("pulse"); if (!el || !SUM) return; const g = SUM.likely_ghosts;
  el.innerHTML = `<i></i>Watching ${SUM.buses_reporting.toLocaleString()} ${SUM.buses_reporting === 1 ? "bus" : "buses"} right now. ${g ? link({ view: "ghosts" }, `${g} ${g === 1 ? "trip looks" : "trips look"} like a ghost`, "inline") + "." : "No ghosts right now."}`;
}
const arrivalsFor = (id, route) => getJSON(`/api/arrivals?${new URLSearchParams(route ? { stop_id: id, route, horizon_min: 120 } : { stop_id: id })}`);
const coming = (l) => l.filter((a) => due(a) > now() - 45);
function etas() {  // the answer in brief, next to each saved or recent bus
  $("view").querySelectorAll("[data-eta]").forEach(async (el) => {
    const [id, route] = el.dataset.eta.split("|"), eta = el.closest(".item").querySelector(".eta");
    try {
      const d = await arrivalsFor(id, route), { bus } = pickBus(coming(d.arrivals)), n = d.scheduled?.[0];
      if (bus) { const v = verdict(bus, now()); el.textContent = v.brief; el.className = `v ${v.tone}`; eta.textContent = when(bus); } else { el.textContent = n ? `Next one ${day(n.time)}${clock(n.time)}` : "Not running"; el.className = "v"; eta.textContent = ""; }
    } catch { el.textContent = "Can't check right now"; }
  });
}

// ------------------------------------------------------------ one stop
async function stopView() {
  put(loading); const n = nav, id = S.stop, route = S.route, answer = loadArrivals(true);
  const net = await loadNet().catch(() => null), s = net?.stops[net.byId.get(id)]; if (n !== nav || !s) return;
  if (route) document.title = `${route} at ${s[1]} · Ghost Bus`;
  recent.set([[id, s[1], route || ""], ...recent.get().filter((r) => !same(r, id, route))].slice(0, 8));
  if (!wide.matches) { await answer; if (n !== nav || !last) return; }  // on a phone the map sits under the answer: drawn first, the answer would push it down
  if (!await showMap(Boolean(route) || wide.matches)) return;
  if (route) loadPath(); pin(s); drawMe(); look([[s[3], s[2]]], 15.5); frame();
}
async function loadArrivals(first) {
  if (!S.stop || S.view || document.hidden) return; const n = nav;
  try {
    const [d, net] = await Promise.all([arrivalsFor(S.stop, S.route), loadNet()]); if (n !== nav) return; NET_NOW = net;
    last = { ...d, routes: routesAt(net, net.byId.get(d.stop_id)), at: net.stops[net.byId.get(d.stop_id)] }; drawArrivals(); frame();
    if (first) $("say").textContent = $("view").querySelector(".sign")?.textContent.replace(/\s+/g, " ") || `Buses at ${d.stop}`;  // announced once, not on every refresh
  } catch (e) { if (n === nav && !last) failed(e.message === "unknown stop" ? { message: "There is no King County Metro stop with that number." } : e); }
}
let framed = "";
function frame() {  // the stop, and the bus that is coming to it
  if (!map || !last?.route || !last.at) return; const { bus } = pickBus(coming(last.arrivals)), v = bus && VEH.find((x) => x[8] === bus.trip), key = `${nav}${v?.[0]}`; selBus = v?.[0] || null; drawVeh();
  if (framed !== key) { framed = key; const p = [last.at[3], last.at[2]]; look(v ? [p, [v[2], v[1]]] : [p], 15.5); }
}
function sign(d, bus, skip) {  // the one thing a rider wants to know
  const gone = skip.map((x) => clock(x.official)).join(" and "), many = skip.length > 1, off = skip.every((x) => x.status === "canceled");
  const warn = !skip.length ? "" : `<div class="skip ${off ? "bad" : ""}">${icon(off ? "bad" : "ghost")}<p><b>${off ? `The ${gone} ${many ? "buses are" : "bus is"} canceled.` : `Don't wait for the ${gone}.`}</b>${off ? "" : ` ${many ? "No bus has shown up on GPS for these trips." : noShow(skip[0])} Other apps may still show ${many ? "them" : "it"}.`}</p></div>`;
  if (!bus) { const n = d.scheduled?.[0]; return `${warn}<section class="sign idle"><p class="verdict">${icon("idle")}${n ? "Nothing on the road yet" : "Not running"}</p>${n ? `<p class="big">${clock(n.time)}</p><p class="to">${day(n.time) ? `${day(n.time).trim()}, on` : "Next on"} the schedule</p>` : `<p class="to">No more ${esc(d.route)} trips from this stop in the next few days.</p>`}</section>`; }
  const v = verdict(bus, now()), t = due(bus), full = crowd(bus), m = here ? metres(d.at) : Infinity, walk = m < 3000 ? walkMinutes(m) : null, a = advice(bus, now(), walk);
  const seen = live(bus, now()), big = !seen ? clock(t) : mins(t) ? `${mins(t)}<span> min</span>` : "Now", plan = seen ? "" : bus.status === "upcoming" || bus.status === "untracked" || bus.status === "overdue" ? "Scheduled · " : "Metro's estimate · ";
  return `${warn}<section class="sign ${v.tone} ${seen ? "" : "plan"}"><p class="verdict">${icon(v.tone)}${warn && (seen || v.tone === "idle") ? `Take the ${clock(t)} instead` : v.title}</p><p class="big">${big}</p>
    <p class="to">${plan}${esc(d.route)} to ${esc(towards(bus.headsign))}${full ? ` · <b>${full}</b>` : ""}</p>${v.tone === "late" && !(bus.delay_min >= LATE_MIN) ? `<p class="because">${v.why}</p>` : ""}${seen || walk ? `<p class="do">${a.text}${a.leave ? ` <b>${clock(a.leave)}</b>` : ""}${walk && walk >= 1 ? ` <span>About ${walk} min on foot.</span>` : ""}</p>` : ""}</section>`;
}
function why(bus) {
  const v = verdict(bus, now()), exact = bus.ours && bus.status === "tracked", rows = [[bus.report_ts ? "Last seen" : "", bus.report_ts ? `${ago(bus.report_ts)}, by GPS` : ""], ["Metro's own time", clock(bus.official)], exact ? ["Our time", `${clock(bus.ours)}, likely ${clock(bus.early)} to ${clock(bus.late)}`] : ["Our time", "Same as Metro's until we can see the bus move"], [crowd(bus) ? "How full" : "", `${crowd(bus)}, says Metro`]].filter((r) => r[0]);
  return `<details id="why" ${whyOpen ? "open" : ""}><summary id="whys">How do we know?</summary><p>${v.why}</p><dl>${rows.map(([a, b]) => `<dt>${a}</dt><dd>${b}</dd>`).join("")}</dl>${exact ? '<p>The bus comes inside that range about 8 times in 10. <a href="/about">See how we check</a></p>' : ""}</details>`;
}
function busRow(a, to, name) {
  const v = verdict(a, now()), no = dead(a);
  return link(to, `${name ? `<b class="tag">${esc(short(a.route))}</b>` : ""}<span>${esc(towards(a.headsign))}<small class="v ${v.tone}">${v.brief}${a.also || ""}</small></span><span class="eta ${no ? "gone" : live(a, now()) ? "" : "soft"}">${no ? clock(a.official) : when(a)}</span>`);
}
function drawArrivals() {
  const d = last; if (!d || !S.stop || S.view || !d.at) return; const list = coming(d.arrivals), old = now() - d.feed_time > 180; $("feed").hidden = !old; if (old) $("feed").textContent = `Metro's live data is ${Math.round((now() - d.feed_time) / 60)} min old, so times may be off.`;
  if (!d.route) {  // every bus at this stop, each once
    const seen = new Map(); for (const a of list) { const k = `${a.route}|${a.headsign}`, x = seen.get(k); if (!x || (dead(x) && !dead(a))) seen.set(k, x ? { ...a, also: ` · skip the ${clock(x.official)}` } : a); }
    const rows = [...seen.values()].sort((a, b) => due(a) - due(b)), quiet = d.routes.filter((r) => !rows.some((a) => a.route === r));
    return put(`<h1>Which bus?</h1><p class="lead">${esc(d.stop)}</p>`, `${rows.map((a) => busRow(a, { stop: d.stop_id, route: a.route }, true)).join("") || '<p class="empty">No buses here in the next hour.</p>'}${quiet.length ? `<p class="foot">Not coming in the next hour: ${quiet.map((r) => link({ stop: d.stop_id, route: r }, esc(r), "inline")).join(", ")}</p>` : ""}`);
  }
  const { bus, skip } = pickBus(list); [...skip, ...(bus ? [bus] : [])].forEach((a) => watch(d, a)); const next = list.filter((a) => a !== bus && !skip.includes(a)).slice(0, 3), later = (d.scheduled || []).filter((x) => x.time > (bus ? due(bus) : now())).slice(bus ? 0 : 1, 3), kept = saved.get().some((s) => same(s, d.stop_id, d.route)), alert = commutes.get().some((c) => c.route === d.route && c.stop === d.stop_id && alertsOn(c));
  put(`${ask(d)}${sign(d, bus, skip)}<div class="acts">${link({ route: d.route, stop: d.stop_id, view: "commute" }, `<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 16V11a6 6 0 0 1 12 0v5l1.5 2h-15zM10 20.5h4"/></svg>${alert ? "Alerts are on" : "Alert me"}`, "btn primary")}<button class="btn" id="save" type="button" aria-pressed="${kept}">${kept ? "★ Saved" : "☆ Save"}</button></div>${otherWay(d)}${bus ? why(bus) : ""}`,
    `${next.length ? `<h2>After that</h2>${next.map((a) => busRow(a, { trip: a.trip })).join("")}` : later.length ? `<h2>Later</h2><p class="lead">${later.map((x) => day(x.time) + clock(x.time)).join(", ")}</p>` : ""}
    <p class="foot">${d.routes.length > 1 ? `${link({ stop: d.stop_id }, "Other buses at this stop", "inline")} · ` : ""}${link({ route: d.route }, "Pick another stop", "inline")} · <a target="_blank" rel="noopener" href="https://www.google.com/maps/dir/?api=1&amp;travelmode=walking&amp;destination=${d.at[2]},${d.at[3]}">Walking directions</a></p>`);
}
function otherWay(d) {  // most wrong answers are the right bus in the wrong direction
  const dirs = NET_NOW?.routes[d.route], i = NET_NOW?.byId.get(d.stop_id); if (!dirs) return ""; const other = dirs.find(([, ix]) => !ix.includes(i)); if (!other) return "";
  const s = other[1].slice(0, -1).map((k) => NET_NOW.stops[k]).reduce((a, b) => (metresFrom(b, d.at[2], d.at[3]) < metresFrom(a, d.at[2], d.at[3]) ? b : a));
  return metresFrom(s, d.at[2], d.at[3]) < 500 ? `<p class="turn">${link({ route: d.route, stop: s[0] }, `Going to ${esc(towards(other[0]))} instead?`, "inline")}</p>` : "";
}

// ------------------------------------------------------------ did it come? GPS can't say whether a silent bus came. Someone at the stop can
const watched = store("watched");  // buses someone looked at shortly before they were due: [{id, trip, day, stop, route, due, said, done}]
function watch(d, a) {
  if (!a.day || !d.route || Math.abs(due(a) - now()) > 900) return;
  const l = watched.get().filter((x) => now() - x.due < 3600), old = l.find((x) => x.trip === a.trip && x.day === a.day && x.stop === d.stop_id);
  const x = { id: old?.id || toHex(crypto.getRandomValues(new Uint8Array(8))), trip: a.trip, day: a.day, stop: d.stop_id, route: d.route, due: Math.round(due(a)), said: a.status, done: old?.done || 0 };
  watched.set([...l.filter((y) => y !== old), x].slice(-6));
}
const toHex = (b) => [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
function ask(d) {  // one short question, once, about the last bus they waited for. d: the page's stop and bus, or nothing on the first page
  const x = watched.get().filter((y) => !y.done && now() - y.due > 90 && now() - y.due < 3600 && (!d || (y.stop === d.stop_id && y.route === d.route))).sort((a, b) => b.due - a.due)[0];
  return x ? `<section class="ask" aria-label="Did your bus come?"><p><b>Did your ${esc(x.route)} come?</b> It was due at ${clock(x.due)}.</p><div class="acts">${[["yes", "Yes"], ["no", "No"], ["", "Not sure"]].map(([v, t]) => `<button class="btn" type="button" data-came="${v}" data-id="${x.id}">${t}</button>`).join("")}</div></section>` : "";
}
$("view").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-came]"); if (!b) return; const l = watched.get(), x = l.find((y) => y.id === b.dataset.id); if (!x) return;
  x.done = 1; watched.set(l); b.closest(".ask").remove(); put.was = ""; if (!b.dataset.came) return;
  try { const r = await fetch("/api/report", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ id: x.id, stop_id: x.stop, trip: x.trip, day: x.day, came: b.dataset.came === "yes", said: x.said, due: x.due }) }); if (!r.ok) throw 0; $("say").textContent = "Thanks. That helps us check ourselves."; } catch { $("say").textContent = "Thanks, but we couldn't save that."; }
});

$("view").addEventListener("click", (e) => {
  if (e.target.id !== "save" || !last) return; const d = last, l = saved.get(), kept = l.some((s) => same(s, d.stop_id, d.route));
  saved.set(kept ? l.filter((s) => !same(s, d.stop_id, d.route)) : [[d.stop_id, d.stop, d.route || ""], ...l].slice(0, 8)); $("say").textContent = kept ? "Removed from your buses." : "Saved. It's on the first page now."; drawArrivals();
});
$("view").addEventListener("toggle", (e) => { if (e.target.id !== "why") return; whyOpen = e.target.open; }, true);

// ------------------------------------------------------------ one route: where do you get on?
let dir = 0;
async function routeView() {
  const n = nav; dir = 0; put(loading);
  let net; try { net = await loadNet(); } catch { return failed({ message: "Could not load the list of stops. Check your connection." }); }
  if (n !== nav) return;
  const r = net.names.find((x) => x.toLowerCase() === S.route.toLowerCase()); if (!r) return failed({ message: `There is no King County Metro bus "${S.route}".` });
  S.route = r; title(); drawRoute(net); if (await showMap(wide.matches)) { loadPath(true); drawVeh(); setStops(net.routes[r][dir][1].map((i) => net.stops[i])); }
}
function drawRoute(net) {
  const dirs = net.routes[S.route], [, ix] = dirs[dir], near = here && ix.reduce((a, b) => (metres(net.stops[b]) < metres(net.stops[a]) ? b : a)), item = (i) => link({ route: S.route, stop: net.stops[i][0] }, `<i class="pin"></i><span>${esc(net.stops[i][1])}${i === near ? `<small>${away(metres(net.stops[i]))} from you</small>` : ""}</span>`);
  put(`<h1>Where do you get on?</h1><p class="lead">${esc(busName(S.route))}. Pick a direction, then your stop.</p>
    <div class="seg" role="group" aria-label="Direction">${dirs.map((d, i) => `<button type="button" id="dir${i}" data-dir="${i}" aria-pressed="${i === dir}"><span>To ${esc(towards(d[0]))}</span></button>`).join("")}</div>`,
  `${here && metres(net.stops[near]) < NEAR_M ? `<h2>Closest to you</h2>${item(near)}<h2>All stops</h2>` : ""}<div class="line">${ix.map(item).join("")}</div>`);
  $("view").querySelectorAll("[data-dir]").forEach((b) => (b.onclick = () => { dir = +b.dataset.dir; drawRoute(net); setStops(net.routes[S.route][dir][1].map((i) => net.stops[i])); }));
}
async function loadPath(zoom) {
  const n = nav; try { const r = await getJSON(`/api/route?route=${encodeURIComponent(S.route)}`); if (n !== nav) return; setPath(lines(r.paths)); if (zoom) look(r.paths.flat(), 14); } catch { if (n === nav) setPath(empty); }
}

// ------------------------------------------------------------ follow one bus
async function tripView() { put(loading); await loadTrip(true); }
async function loadTrip(first) {
  const n = nav; let t; if (document.hidden) return;
  try { t = await getJSON(`/api/trip?trip=${encodeURIComponent(S.trip)}`); } catch (e) { if (n === nav && first) failed(e.message.includes("live feed") ? { message: "That bus has finished its trip." } : e); return; }
  if (n !== nav) return; const a = { ...t, official: t.stops[0]?.official, ours: t.stops[0]?.ours }, v = verdict(a, now());
  put(`<h1><b class="tag">${esc(short(t.route))}</b> to ${esc(towards(t.headsign))}</h1><p class="v lead ${v.tone}">${v.brief}</p><p class="lead">${v.why}</p>`,
    t.stops.length ? `<h2>Next stops</h2><div class="line">${t.stops.map((s) => link({ route: t.route, stop: s.stop_id }, `<i class="pin"></i><span>${esc(s.name)}</span><span class="eta">${live(a, now()) ? inMin(s.ours ?? s.official) : clock(s.official)}</span>`)).join("")}</div>` : '<p class="empty">No more stops on this trip.</p>');
  if (first && !await showMap(true)) return; if (n !== nav) return;
  const b = VEH.find((x) => x[8] === S.trip); selBus = b?.[0] || null; drawVeh(); if (first) { setPath(lines([t.path])); look(b ? [[b[2], b[1]]] : t.path, 14.5); }
}

// ------------------------------------------------------------ near me, ghosts, every bus
function locate() {
  return new Promise((ok, no) => {
    if (!navigator.geolocation) return no(new Error("This browser can't share a location. Search for your stop instead."));
    navigator.geolocation.getCurrentPosition(({ coords: c }) => { here = [c.latitude, c.longitude]; ok(); }, () => no(new Error("We couldn't get your location. Search for your stop instead.")), { timeout: 10000, maximumAge: 60000 });
  });
}
const WALK_M = 650;
async function busesNear(net) {  // each bus once, at the closest stop that has it, soonest first
  const l = net.stops.map((s, i) => [i, metres(s)]).filter((x) => x[1] <= WALK_M).sort((a, b) => a[1] - b[1]).slice(0, 8), found = new Map();
  const got = await Promise.all(l.map(([i, m]) => arrivalsFor(net.stops[i][0]).then((d) => [i, m, coming(d.arrivals)]).catch(() => [i, m, []])));
  for (const [i, m, as] of got) for (const a of as) { const k = `${a.route}|${a.headsign}`, x = found.get(k); if (!x || (x.i === i && dead(x.a) && !dead(a))) found.set(k, { i, m, a }); }
  return [...found.values()].filter((x) => (due(x.a) - now()) / 60 >= walkMinutes(x.m) - 1).sort((x, y) => due(x.a) - due(y.a)).slice(0, 10);
}
async function nearView() {
  const n = nav; put('<p class="empty">Finding you…</p>');
  try {
    const [net] = await Promise.all([loadNet(), locate()]); if (n !== nav) return;
    const l = net.stops.map((s, i) => [i, metres(s)]).sort((a, b) => a[1] - b[1]);
    if (l[0][1] > NEAR_M) { here = null; throw new Error("There is no King County Metro stop within 3 miles of you."); }
    const top = l.slice(0, 12), near = await busesNear(net); if (n !== nav) return;
    put((near.length ? '<h1>Buses near you</h1><p class="lead">The ones you can still walk to. Tap yours.</p>' : '<h1>Which stop?</h1><p class="lead">No bus within a short walk in the next hour. These stops are closest.</p>') + near.map(({ i, m, a }) => { const v = verdict(a, now()), no = dead(a);
      return link({ stop: net.stops[i][0], route: a.route }, `<b class="tag">${esc(short(a.route))}</b><span>${esc(towards(a.headsign))}<small>${esc(net.stops[i][1])} · ${Math.max(1, walkMinutes(m))} min walk</small><small class="v ${v.tone}">${v.brief}</small></span><span class="eta ${no ? "gone" : live(a, now()) ? "" : "soft"}">${no ? clock(a.official) : when(a)}</span>`); }).join(""), (near.length ? "<h2>Stops near you</h2>" : "") + top.map(([i, m]) => link({ stop: net.stops[i][0] }, `<i class="pin"></i><span>${esc(net.stops[i][1])}<small>${servedBy(net, i)}</small></span><span class="eta soft">${away(m)}</span>`)).join("") + '<p class="foot">Your location stays on this device.</p>');
    if (await showMap(true)) { drawMe(); setStops(top.map(([i]) => net.stops[i])); look([[here[1], here[0]], ...top.slice(0, 6).map(([i]) => [net.stops[i][3], net.stops[i][2]])], 16); }
  } catch (e) { if (n === nav) failed(e); }
}
async function ghostsView() {
  const n = nav; if (!put.was) put(loading);
  try {
    const d = await getJSON("/api/ghosts"); if (n !== nav) return; showMap(false);
    put('<h1>Buses that probably aren\'t coming</h1><p class="lead">Apps still show these trips. Either the bus that runs them has missed its earlier trips today, or they should have left and no bus is on GPS. <a href="/about">How often is this right?</a></p>',
      d.ghosts.map((x) => link({ trip: x.trip }, `<b class="tag">${esc(short(x.route))}</b><span>${esc(towards(x.headsign))}<small>${x.minutes_overdue < 1 ? `Due to leave ${x.minutes_overdue ? `in ${-x.minutes_overdue} min` : "now"}` : `Should have left ${x.minutes_overdue} min ago`}${x.trips_missed_before ? ` · its bus missed ${x.trips_missed_before} before it` : ""}</small></span><span class="eta gone">${clock(x.sched_start)}</span>`)).join("") || '<p class="empty">None right now.</p>');
  } catch (e) { if (n === nav) failed(e); }
}
async function mapView() {
  put('<h1>Every bus right now</h1><p class="keyrow"><span><i style="background:var(--ok)"></i>On time</span><span><i style="background:var(--warn)"></i>Late</span><span><i style="background:var(--faint)"></i>Waiting to leave</span></p>');
  if (await showMap(true)) { drawVeh(); map.jumpTo({ center: [-122.33, 47.615], zoom: 11.4 }); }
}

// ------------------------------------------------------------ live updates
let busesAt = 0;
async function loadBuses() {  // only for pages with a map
  try { busesAt = now(); VEH = (await getJSON("/api/vehicles")).vehicles; } catch { return; }
  if (S.trip) selBus = VEH.find((x) => x[8] === S.trip)?.[0] || null; drawVeh(); frame();
}
async function refresh() {
  if (document.hidden) return; const wantBuses = Object.keys(S).length > 0 && now() - busesAt > 10;
  const [s] = await Promise.allSettled([getJSON("/api/summary"), wantBuses ? loadBuses() : null]);
  if (s.status === "fulfilled") { SUM = s.value; pulse(); }
  if (!S.stop) { const age = SUM ? now() - SUM.feed_time : 0; $("feed").hidden = s.status === "fulfilled" && age < 180; if (!$("feed").hidden) $("feed").textContent = s.status === "fulfilled" ? `Metro's live data is ${Math.round(age / 60)} min old, so times may be off.` : s.reason.message; }
}
async function tick() { await refresh(); if (S.stop && !S.view) loadArrivals(); else if (S.trip) loadTrip(); else if (S.view === "ghosts") ghostsView(); else if (S.view === "commute") commuteStates(); else if (!Object.keys(S).length) { etas(); commuteStates(); } }

// Errors on riders' devices reach the server's log: the message and where in our code, never what they searched for.
let told = 0;
function report(message, where) { if (told++ < 3) navigator.sendBeacon?.("/api/client-error", new Blob([JSON.stringify({ message: String(message).slice(0, 300), where: String(where || "").split("/").pop().split("?")[0].slice(0, 80) })], { type: "application/json" })); }
addEventListener("error", (e) => report(e.message, `${e.filename}:${e.lineno}`)); addEventListener("unhandledrejection", (e) => report(e.reason?.message || e.reason, "promise"));

open(); refresh(); if (!touch.matches && !Object.keys(S).length) $("q").focus({ preventScroll: true });
navigator.permissions?.query({ name: "geolocation" }).then((p) => { if (p.state === "granted") locate().then(() => { drawArrivals(); drawMe(); }).catch(() => {}); }).catch(() => {});  // only if already allowed: never asks
setInterval(tick, 20000); setInterval(drawArrivals, 5000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) tick(); });
