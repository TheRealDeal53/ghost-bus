/* Alerts: the buses someone takes every week, how today's are doing, and alerts when one has a problem.
   Commutes live on this device. Turning alerts on also gives the server what it needs to check one bus and reach this browser. */
const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"], WEEK = [1, 2, 3, 4, 5];
const local = (k, none) => ({ get() { try { return JSON.parse(localStorage.getItem(k)) ?? none; } catch { return none; } }, set(v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* private mode */ } } });
const commutes = local("commutes", []), pushKey = local("push", null);  // [{route, stop, name, at: "08:32", days: [1..5], id: server's name for the alert or null}]
const twelve = (at) => { const h = +at.slice(0, 2); return `${h % 12 || 12}:${at.slice(3)} ${h < 12 ? "AM" : "PM"}`; };
const dayNames = (d) => { const s = [...d].sort((a, b) => a - b).join(""); return s === "12345" ? "Weekdays" : s === "06" ? "Weekends" : s.length === 7 ? "Every day" : [...d].sort((a, b) => a - b).map((x) => DAYS[x]).join(", "); };
const sameTrip = (c, x) => c.route === x.route && c.stop === x.stop && c.at === x.at;
const canPush = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
const iPhone = () => /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
const alertsOn = (c) => Boolean(c.id) && canPush() && Notification.permission === "granted";

// ------------------------------------------------------------ alerts: this browser's address for notifications, and its own signing key
const toB64 = (b) => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const fromB64 = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
async function subscription() {
  if (await Notification.requestPermission() !== "granted") throw new Error("Notifications are turned off for this site. Allow them in your browser's settings, then try again.");
  await navigator.serviceWorker.register("/sw.js"); const reg = await navigator.serviceWorker.ready;
  let key = pushKey.get(), sub = await reg.pushManager.getSubscription();
  if (sub && !key) { await sub.unsubscribe(); sub = null; }
  if (!key) {
    const k = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
    key = { d: (await crypto.subtle.exportKey("jwk", k.privateKey)).d, pub: toB64(await crypto.subtle.exportKey("raw", k.publicKey)) }; pushKey.set(key);
  }
  if (!sub) try { sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: fromB64(key.pub) }); } catch { throw new Error("This browser could not turn on notifications. Your bus is saved without alerts."); }
  const j = sub.toJSON(); return { endpoint: j.endpoint, p256dh: j.keys.p256dh, auth: j.keys.auth, vapid: key.d };
}
const postJSON = (url, body) => getJSON(url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
async function turnOn(c) {
  const id = (await postJSON("/api/commute/watch", { stop_id: c.stop, route: c.route, at: c.at, days: c.days, subscription: await subscription() })).id;
  commutes.set(commutes.get().map((x) => (sameTrip(x, c) ? { ...x, id } : x)));
}
async function turnOff(c) {
  if (c.id) await postJSON("/api/commute/unwatch", { id: c.id });
  commutes.set(commutes.get().map((x) => (sameTrip(x, c) ? { ...x, id: null } : x)));
}

// ------------------------------------------------------------ how today's bus is doing
function commuteLine(c, d) {  // [short text on the right, sentence, tone]
  const wd = DAYS.indexOf(new Date(d.sched * 1000).toLocaleDateString("en-US", { weekday: "short", timeZone: "America/Los_Angeles" }));
  if (!c.days.includes(wd)) return ["", "Not today", ""];
  const late = d.eta ? Math.round((d.eta - d.sched) / 60) : 0, when = d.eta && (mins(d.eta) < 60 ? inMin(d.eta) : clock(d.eta)), next = d.next ? ` Next confirmed bus about ${clock(d.next.eta)}.` : "";
  return { no_service: ["", "No such bus today", ""], passed: ["", "Today's bus has passed", ""], waiting: [clock(d.sched), `${day(d.sched) || "Today, "}hasn't left yet`, ""],
    on_time: [when, "On its way, on time", "ok"], late: [when, `Coming, ${late} min late`, "late"], early: [when, `Coming, ${-late} min early. Be there by ${clock(Math.min(d.early, d.eta))}`, "late"],
    not_left: ["", `Starting late, about ${clock(d.official || 0)}.${next}`, "late"], missing: ["", `Probably not coming.${next}`, "ghost"], canceled: ["", `Canceled.${next}`, "bad"] }[d.state] || ["", "", ""];
}
const commuteRow = (c) => link({ route: c.route, stop: c.stop }, `<b class="tag">${esc(short(c.route))}</b><span>${esc(c.name)}<small>${esc(twelve(c.at))}, ${esc(dayNames(c.days).toLowerCase())}${alertsOn(c) ? " · alerts on" : ""}</small><small class="v" data-commute="${esc(JSON.stringify([c.route, c.stop, c.at]))}"></small></span><span class="eta"></span>`);
function commuteStates() {
  $("view").querySelectorAll("[data-commute]").forEach(async (el) => {
    const [route, stop, at] = JSON.parse(el.dataset.commute), c = commutes.get().find((x) => sameTrip(x, { route, stop, at })); if (!c) return;
    try { const d = await getJSON(`/api/commute/check?${new URLSearchParams({ stop_id: stop, route, at })}`), [right, text, tone] = commuteLine(c, d); el.textContent = text; el.className = `v ${tone}`; el.closest(".item").querySelector(".eta").textContent = right || ""; } catch { el.textContent = "Can't check right now"; }
  });
}
// ------------------------------------------------------------ the page: alerts for one bus at one stop
async function commuteView() {
  if (!S.route || !S.stop) {
    showMap(false); put(`<h1>Get an alert when your bus has a problem</h1><p class="lead">Search for your bus and stop, then tap <b>Alert me</b>.</p>`, commutes.get().map(commuteRow).join("")); commuteStates(); return;
  }
  const n = nav, route = S.route, stop = S.stop; showMap(false); put(loading);
  let net, t; try { [net, t] = await Promise.all([loadNet(), getJSON(`/api/commute/times?${new URLSearchParams({ stop_id: stop, route })}`)]); } catch (e) { if (n === nav) failed(e); return; }
  if (n !== nav) return; const s = net.stops[net.byId.get(stop)];
  let days = [...WEEK], at = null, busy = false, said = "";
  const times = () => t.times[days.some((d) => WEEK.includes(d)) ? "weekday" : days.includes(6) ? "saturday" : "sunday"] || [];
  const hm = new Date().toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: "America/Los_Angeles" });
  function draw() {
    if (n !== nav) return;
    const mine = commutes.get().filter((c) => c.route === route && c.stop === stop), l = times(); if (!l.includes(at)) at = l.find((x) => x >= hm) || l[0];
    const home = iPhone() && !canPush(), had = document.activeElement?.id;
    put.was = ""; put(`<h1>Know before you walk out the door</h1><p class="lead">We check your bus from 20 minutes before it's due. If it's missing, canceled, 5+ min late or 2+ min early, your phone tells you. If it's fine, we stay quiet.</p>
      ${l.length ? `<form id="cform"><h2><b class="tag">${esc(short(route))}</b> ${esc(s[1])}</h2><label class="lab" for="cat">Which one do you take?</label><select id="cat">${l.map((x) => `<option value="${x}" ${x === at ? "selected" : ""}>${twelve(x)}</option>`).join("")}</select>
      <p class="lab" id="dl">On which days?</p><div class="days" role="group" aria-labelledby="dl">${[1, 2, 3, 4, 5, 6, 0].map((d) => `<button type="button" id="d${d}" data-day="${d}" aria-pressed="${days.includes(d)}" aria-label="${DAYS[d]}">${DAYS[d][0]}</button>`).join("")}</div>
      <button class="btn primary wide" type="submit" id="csave" ${busy ? "disabled" : ""}>${busy ? "Saving…" : canPush() ? "Turn on alerts" : "Save to my buses"}</button></form>` : '<p class="empty">This bus has no departures from this stop on those days.</p>'}
      <p class="err" id="cerr" role="status">${esc(said)}</p>
      <p class="foot">${home ? "<b>For alerts on iPhone:</b> tap Share, then Add to Home Screen, and open Ghost Bus from there." : canPush() ? "We keep this bus, stop, time and your browser's notification address, and nothing else. Turning alerts off deletes them." : "This browser can't show notifications, so we'll show this bus on the first page instead."}</p>`,
      mine.length ? `<h2>Already set up</h2>${mine.map((c, i) => `<div class="watched">${commuteRow(c)}<div class="acts"><button class="btn" type="button" id="al${i}" data-i="${i}" data-do="alert" ${busy ? "disabled" : ""}>${alertsOn(c) ? "Turn alerts off" : "Turn alerts on"}</button><button class="btn" type="button" id="rm${i}" data-i="${i}" data-do="remove" ${busy ? "disabled" : ""}>Remove</button></div></div>`).join("")}` : "");
    commuteStates(); if (had && $(had)) $(had).focus({ preventScroll: true });
    const f = $("cform"); if (!f) return;
    $("cat").onchange = (e) => { at = e.target.value; };
    f.querySelectorAll("[data-day]").forEach((b) => (b.onclick = () => { const d = +b.dataset.day, next = days.includes(d) ? days.filter((x) => x !== d) : [...days, d]; if (next.length) { days = next; draw(); } }));
    f.onsubmit = (e) => { e.preventDefault(); save(canPush()); };
  }
  async function work(f, done) {
    busy = true; said = ""; draw();
    try { await f(); $("say").textContent = done; } catch (e) { said = e.message; }
    busy = false; draw();
  }
  function save(alert) {
    const c = { route, stop, name: s[1], at, days: [...days].sort(), id: null }, l = commutes.get(), old = l.find((x) => sameTrip(x, c));
    work(async () => { if (old) await turnOff(old); commutes.set([...commutes.get().filter((x) => !sameTrip(x, c)), c].slice(-10)); if (alert) await turnOn(c); }, alert ? "Alerts are on." : "Saved.");
  }
  $("more").onclick = (e) => {
    const b = e.target.closest("[data-do]"); if (!b || n !== nav || busy) return;
    const c = commutes.get().filter((x) => x.route === route && x.stop === stop)[+b.dataset.i]; if (!c) return;
    if (b.dataset.do === "remove") work(async () => { await turnOff(c); commutes.set(commutes.get().filter((x) => !sameTrip(x, c))); }, "Removed.");
    else work(() => (alertsOn(c) ? turnOff(c) : turnOn(c)), "Alerts changed.");
  };
  draw();
}
