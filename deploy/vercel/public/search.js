/* Matching what people type to buses, stops and places. Runs on the device; uses S, here, esc and getJSON from app.js. Tested by python/tests/search.test.js. */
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
  if (q.length === words.length && q.every((t, i) => t === words[i])) return -5;  // the whole name, in order
  let cost = 0, prev = -1;
  for (const t of q) {
    let best = Infinity, at = -1;
    words.forEach((w, i) => {
      const c = w === t ? 0 : /^\d+$/.test(t) && w.replace(/(st|nd|rd|th)$/, "") === t ? 2 : w.startsWith(t) ? 10 : t.length > 4 && /^[a-z]+$/.test(t) && (near1(t, w) || near1(t, w.slice(0, t.length))) ? 30 : Infinity;
      if (c < best || (c === best && at <= prev && i > prev)) { best = c; at = i; }
    });
    if (best === Infinity) return Infinity;
    cost += best + (at < prev ? 5 : 0); prev = at;
  }
  return cost;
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
// Names people use that the agency does not print on its stops: [name, other names, latitude, longitude, reach in metres].
const PLACES = [
  ["UW Seattle campus", "uw|u dub|udub|university of washington|uw seattle|uw campus|red square|suzzallo|odegaard|kane hall|the hub|husky union building|drumheller fountain", 47.6556, -122.3085, 650],
  ["UW Station and Husky Stadium", "uw station|university of washington station|uw link|uw light rail|husky stadium|alaska airlines arena|hec ed", 47.6498, -122.3038, 380],
  ["UW Medical Center", "uw medical center|uwmc|uw hospital|uw health sciences|magnuson health sciences", 47.6499, -122.3079, 380],
  ["UW computer science (Allen and Gates centers)", "allen center|gates center|bill and melinda gates center|paul allen center|cse building|uw cse|uw engineering", 47.6532, -122.3055, 380],
  ["UW west campus dorms", "west campus|uw west campus|lander hall|alder hall|maple hall|terry hall|poplar hall|elm hall|local point", 47.6556, -122.3150, 380],
  ["UW north campus dorms", "north campus|uw north campus|mccarty hall|hansee hall|denny field|willow hall|oak hall|madrona hall|burke museum", 47.6602, -122.3065, 480],
  ["UW IMA gym", "ima|uw ima|intramural activities", 47.6536, -122.3012, 420],
  ["The Ave", "the ave|university way|u district ave", 47.6605, -122.3131, 380],
  ["U District Station", "u district station|u district link|udistrict|u district|university district", 47.6605, -122.3143, 380],
  ["University Village", "u village|uvillage|u vil|university village", 47.6627, -122.2985, 480],
  ["Seattle Children's Hospital", "childrens hospital|seattle childrens", 47.6627, -122.2817, 420],
  ["UW Bothell and Cascadia College", "uw bothell|uwb|cascadia college", 47.7600, -122.1911, 520],
  ["Seattle University", "seattle u|seattle university|seattleu", 47.6101, -122.3180, 420],
  ["Seattle Pacific University", "spu|seattle pacific university", 47.6500, -122.3617, 420],
  ["Seattle Central College", "seattle central|seattle central college", 47.6163, -122.3215, 320],
  ["Westlake Station", "westlake|westlake station|westlake center|pacific place", 47.6114, -122.3372, 260],
  ["Pike Place Market", "pike place|pike place market|the market", 47.6093, -122.3416, 330],
  ["Seattle Center and Space Needle", "space needle|seattle center|climate pledge|climate pledge arena|mopop", 47.6205, -122.3510, 480],
  ["Capitol Hill Station", "capitol hill station|cap hill|capitol hill link|cal anderson", 47.6191, -122.3203, 330],
  ["Lumen Field and T-Mobile Park", "lumen field|t mobile park|the stadiums|seahawks|mariners", 47.5937, -122.3305, 520],
  ["King Street Station and Chinatown", "king street station|international district station|chinatown station|amtrak|id station", 47.5984, -122.3290, 330],
  ["Sea-Tac Airport", "airport|seatac|sea tac|seatac airport", 47.4446, -122.2968, 750],
  ["Amazon Spheres", "amazon|the spheres|amazon hq|denny triangle", 47.6157, -122.3394, 330],
  ["Harborview Medical Center", "harborview|harborview medical center", 47.6040, -122.3235, 330],
].map(([name, also, lat, lon, reach]) => ({ name, lat, lon, reach, keys: also.split("|").concat(name).map((x) => tokens(x).join(" ")) }));
function placeFor(t) {  // an exact name first, then a name being typed
  const k = tokens(t).join(" "); if (k.length < 2) return null;
  return PLACES.find((p) => p.keys.includes(k)) || (k.length > 3 && PLACES.find((p) => p.keys.some((x) => x.startsWith(k)))) || null;
}
const metresFrom = (s, lat, lon) => Math.round(111132 * Math.hypot(s[2] - lat, (s[3] - lon) * Math.cos(lat * Math.PI / 180)));
const around = (net, p, ix = net.stops.map((_, i) => i)) => ix.map((i) => [i, metresFrom(net.stops[i], p.lat, p.lon)]).filter((x) => x[1] <= p.reach).sort((a, b) => a[1] - b[1]);
function placeOptions(net, t, bus) {
  const p = placeFor(t); if (!p) return [];
  if (!bus) { const l = around(net, p).slice(0, 8); return l.length ? [{ head: `Stops near ${p.name}` }, ...l.map(([i]) => stopOption(net, i, null, servedBy(net, i)))] : []; }
  const out = net.routes[bus].flatMap(([head, ix]) => { const l = around(net, p, ix).slice(0, 3); return l.length ? [{ head: `Toward ${head}` }, ...l.map(([i]) => stopOption(net, i, bus))] : []; });
  return out.length ? out : [{ head: `The ${bus} does not stop near ${p.name}. These buses do:` }, ...placeOptions(net, t).slice(1, 7)];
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
    : net.names.map((r) => { const x = routeKey(r), to = net.routes[r].map((d) => d[0]).join(" "); return { r, c: x === k ? 0 : (k && x.startsWith(k)) || r.toLowerCase().startsWith(raw) ? 1 : q.length && /[a-z]{3}/i.test(t) && misfit(q, tokens(`${r} ${to}`)) < Infinity ? 2 : 9 }; });
  return l.filter((o) => o.c < 9).sort((a, b) => a.c - b.c).slice(0, 5).map(({ r }) => ({ to: { route: r }, html: `<b class="tag">${esc(short(r))}</b><span>${esc(/^\d/.test(r) ? `Route ${r}` : r)}<small>${net.routes[r].map((d) => esc(d[0])).join(" ↔ ")}</small></span>` }));
}
function stopOptions(net, t, bus) {
  const q = tokens(t), id = t.replace(/^#/, "").trim(), far = (i) => (here ? metres(net.stops[i]) : 0);
  const order = (ix) => ix.map((i) => [i, net.stops[i][0] === id ? -10 : q.length ? misfit(q, net.words[i]) : Infinity]).filter((x) => x[1] < Infinity).sort((a, b) => a[1] - b[1] || far(a[0]) - far(b[0]) || net.stops[b[0]][4] - net.stops[a[0]][4]).map((x) => x[0]);  // of equal matches the closest, or else the busiest
  const all = (n) => order(net.stops.map((_, i) => i)).slice(0, n).map((i) => stopOption(net, i, null, servedBy(net, i)));
  if (!bus) return all(10);
  const dirs = net.routes[bus], fit = (i) => (net.stops[i][0] === id ? -10 : misfit(q, net.words[i])), hits = dirs.map(([, ix]) => order(ix).slice(0, 5)), rank = (h) => (h.length ? fit(h[0]) : Infinity), groups = [];
  const best = Math.min(...hits.map(rank)), found = hits.filter((h) => h.length && rank(h) === best).map((h) => h[0]).sort((a, b) => net.stops[b][4] - net.stops[a][4])[0];
  const gap = (i) => metresFrom(net.stops[i], net.stops[found][2], net.stops[found][3]);
  if (found != null) dirs.forEach(([head, ix], d) => {
    let hit = hits[d], extra;
    if (rank(hit) > best + 5 && !(hit.length && gap(hit[0]) < 400)) {  // the other way often stops a block over, under another name; the same corner in another town is not what was typed
      const n = ix.reduce((a, b) => (gap(b) < gap(a) ? b : a));
      hit = gap(n) < 400 ? [n] : []; extra = "closest stop this way";
    }
    if (hit.length) groups.push({ rank: extra ? Infinity : rank(hit), list: [{ head: `Toward ${head}` }, ...hit.map((i) => stopOption(net, i, bus, extra))] });
  });
  const out = groups.sort((a, b) => a.rank - b.rank).flatMap((g) => g.list);  // what was typed comes before what is merely close
  if (!out.length) { const l = all(6); if (l.length) out.push({ head: `The ${bus} does not stop there. These buses do:` }, ...l); }
  return out;
}
function matches(net, t) {
  const at = (x, bus) => { const p = placeOptions(net, x, bus); return p.length && p[0].head.includes("does not stop") ? { p: [], s: stopOptions(net, x, bus), none: p } : { p, s: stopOptions(net, x, bus), none: [] }; };
  const pick = ({ p, s, none }) => (p.length ? p : s.length && !/does not stop/.test(s[0].head || "") ? s : none.length ? none : s);
  if (S.route) return pick(at(t, S.route));
  const both = splitBoth(net, t), buses = busOptions(net, t), near = placeOptions(net, t), seen = new Set(near.map((o) => o.to?.stop)), stops = stopOptions(net, t).filter((o) => !seen.has(o.to.stop)), out = both ? pick(at(both[1], both[0])) : [];
  if (near.length && !both) out.push(...near);
  if (buses.length) out.push({ head: "Buses" }, ...buses);
  if (stops.length && (!both || !out.length)) out.push({ head: "Stops" }, ...stops.slice(0, near.length ? 5 : 10));
  return out;
}
// A whole question, typed or dictated, when the words as they are find nothing: "when is the next 7 at third and pike", "7 from 3rd and pike to rainier beach"
const ASKING = /\b(when|where|what|which|how|is|are|does|do|will|can|the|a|my|me|i|s|next|coming|come|comes|get|gets|here|there|arrive|arrives|arriving|leave|leaves|leaving|due|late|now|today|tonight|please|hey|show|tell|long|far|until|till|for|bus|buses|route|stop|time|times|real|really|actually|running|from|at|on|of|in|by|near)\b/gi;
function options(net, t) {
  const l = matches(net, t); if (l.length) return l;
  const [, ask, way = ""] = t.replace(/[^\w&/ -]+/g, " ").trim().match(/^(.*?)(?:\s(?:to|towards?)\s+(.+))?$/i), plain = ask.replace(ASKING, " ").replace(/^\W+|\W+$/g, "").replace(/\s+/g, " ");
  const out = plain && plain !== t.trim() ? matches(net, plain) : [], w = tokens(way.replace(ASKING, " "));
  if (!w.length || !/^Toward /.test(out[0]?.head)) return out;
  // the way they are going comes first: its sign, or a stop further along; the way that comes from there goes last
  const p = placeFor(way), on = (ix) => ix.some((i) => misfit(w, net.words[i]) < Infinity) || (p && around(net, p, ix).length > 0);
  const order = ([{ head }, { to }]) => Math.min(...(net.routes[to?.route] || []).filter(([h]) => `Toward ${h}` === head).map(([h, ix]) => { const k = ix.indexOf(net.byId.get(to.stop)); return misfit(w, tokens(h)) < Infinity || on(ix.slice(k + 1)) ? 0 : on(ix.slice(0, k)) ? 2 : 1; }));
  return out.reduce((g, o) => (o.head ? [...g, [o]] : (g.at(-1).push(o), g)), []).sort((a, b) => order(a) - order(b)).flat();
}
const notOurs = (t) => /\b(link|light ?rail|[12t] line|sounder|monorail|ferry|ferries|train|amtrak)\b/i.test(t);
