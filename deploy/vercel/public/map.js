/* The map: your bus, your stop and nothing else, unless someone asks for every bus. Downloaded only when a page first needs it. */
let map, marker, dot, selBus = null, loadingMap = null;
const dark = matchMedia("(prefers-color-scheme: dark)"), wide = matchMedia("(min-width: 900px)"), calm = matchMedia("(prefers-reduced-motion: reduce)"), touch = matchMedia("(pointer: coarse)");
const empty = { type: "FeatureCollection", features: [] };
const styleURL = () => `https://tiles.openfreemap.org/styles/${dark.matches ? "dark" : "positron"}`;
const lines = (ps) => ({ type: "FeatureCollection", features: ps.map((c) => ({ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: c } })) });
const points = (rows) => ({ type: "FeatureCollection", features: rows.map(([lon, lat, properties]) => ({ type: "Feature", geometry: { type: "Point", coordinates: [lon, lat] }, properties })) });
const DATA = { path: empty, stops: empty, veh: empty };
const setData = (k, d) => { DATA[k] = d; map?.getSource(k)?.setData(d); };
const setPath = (d) => setData("path", d), setStops = (l) => setData("stops", points(l.map((s) => [s[3], s[2], { id: s[0] }])));
const busColor = (v) => css(v[6] || v[5] == null ? "--faint" : v[5] >= 300 ? "--warn" : "--ok");
function drawVeh() {
  const all = S.view === "map", shown = VEH.filter((v) => all || v[0] === selBus || (S.route && !S.stop && !S.view && v[3] === S.route));
  setData("veh", points(shown.map((v) => [v[2], v[1], { id: v[0], label: short(v[3]), color: busColor(v), trip: v[8] || "", big: !all, top: v[0] === selBus ? 1 : 0 }])));
}
// The free dark style is nearly black on black. Lift its streets, water, parks and names so people can find their way.
const NIGHT = [[/^background$/, "background-color", "#1d2129"], [/^water$/, "fill-color", "#0f1a2c"], [/^waterway$/, "line-color", "#0f1a2c"], [/wood|park/, "fill-color", "#1c2a26"], [/residential/, "fill-color", "#20242d"], [/^building$/, "fill-color", "#262b35"],
  [/highway_(path|minor)/, "line-color", "#343b48"], [/highway_major_(inner|subtle)/, "line-color", "#434c5c"], [/highway_motorway_(inner|subtle)/, "line-color", "#5a6579"], [/casing/, "line-color", "#1a1e26"], [/^(highway_name|place)/, "text-color", "#b3bbc9"], [/^(highway_name|place)/, "text-halo-color", "#1d2129"],
  [/^water_name/, "text-color", "#7f9cc4"], [/^water_name/, "text-halo-color", "#0f1a2c"]];
function addLayers() {
  if (map.getSource("veh")) return;
  if (dark.matches) for (const l of map.getStyle().layers) for (const [id, prop, color] of NIGHT) if (id.test(l.id)) map.setPaintProperty(l.id, prop, color);
  for (const k of Object.keys(DATA)) map.addSource(k, { type: "geojson", data: DATA[k] });
  const surface = css("--surface"), route = css("--ghost");
  map.addLayer({ id: "path", type: "line", source: "path", layout: { "line-join": "round", "line-cap": "round" }, paint: { "line-color": route, "line-width": ["interpolate", ["linear"], ["zoom"], 10, 3, 15, 6], "line-opacity": .75 } });
  map.addLayer({ id: "stops", type: "circle", source: "stops", minzoom: 11, paint: { "circle-color": surface, "circle-stroke-color": route, "circle-stroke-width": 2, "circle-radius": ["interpolate", ["linear"], ["zoom"], 11, 2, 16, 7] } });
  map.addLayer({ id: "veh", type: "circle", source: "veh", layout: { "circle-sort-key": ["get", "top"] }, paint: { "circle-color": ["get", "color"], "circle-stroke-color": surface, "circle-stroke-width": 2,
    "circle-radius": ["interpolate", ["linear"], ["zoom"], 9, ["case", ["get", "big"], 13, 3.5], 12, ["case", ["get", "big"], 16, 6], 13.5, ["case", ["get", "big"], 17, 13]] } });
  for (const [id, big, minzoom] of [["lab", true, 0], ["lab2", false, 13]]) map.addLayer({ id, type: "symbol", source: "veh", minzoom, filter: ["==", ["get", "big"], big], layout: { "text-field": ["get", "label"], "text-size": big ? 13 : 11.5, "text-font": ["Noto Sans Bold"], "text-allow-overlap": true, "text-ignore-placement": true }, paint: { "text-color": surface } });
}
const file = (tag, props) => new Promise((ok, no) => { const e = Object.assign(document.createElement(tag), props); e.onload = ok; e.onerror = no; document.head.append(e); });
async function startMap() {
  await Promise.all([file("link", { rel: "stylesheet", href: "/vendor/maplibre-gl.css" }), file("script", { src: "/vendor/maplibre-gl.js" })]);
  map = new maplibregl.Map({ container: "map", style: styleURL(), center: [-122.33, 47.61], zoom: 11.3, minZoom: 8, maxZoom: 18, attributionControl: false, pitchWithRotate: false, dragRotate: false, cooperativeGestures: touch.matches,
    locale: { "CooperativeGesturesHandler.MobileHelpText": "Use two fingers to move the map" } });
  map.touchZoomRotate.disableRotation(); map.addControl(new maplibregl.AttributionControl({ compact: true }), "bottom-right");
  if (wide.matches) map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "bottom-right");
  setTimeout(() => document.querySelector(".maplibregl-ctrl-attrib")?.classList.remove("maplibregl-compact-show"), 5000);  // the (i) button reopens it
  map.on("style.load", addLayers); dark.addEventListener("change", () => map.setStyle(styleURL()));
  const under = (p, r) => { const layers = ["veh", "stops"].filter((l) => map.getLayer(l)), h = layers.length ? map.queryRenderedFeatures([[p.x - r, p.y - r], [p.x + r, p.y + r]], { layers }) : []; return h.find((f) => f.layer.id === "veh") || h[0]; };
  map.on("click", (e) => { const f = under(e.point, touch.matches ? 14 : 6), p = f?.properties; if (!f) return; if (f.layer.id === "stops") go({ stop: p.id, ...(S.route ? { route: S.route } : {}) }); else if (p.trip) go({ trip: p.trip }); });
  map.on("mousemove", (e) => (map.getCanvas().style.cursor = under(e.point, 6) ? "pointer" : ""));
}
async function showMap(on) {  // true once a map can be drawn on
  const n = nav; $("mapbox").hidden = !on; document.body.classList.toggle("mapped", on); if (!on) return false;
  try { await (loadingMap ??= startMap()); } catch { loadingMap = null; map = undefined; if (n === nav) { $("mapbox").hidden = true; document.body.classList.remove("mapped"); } return false; }  // everything else works without it
  if (n !== nav) return false; map.resize(); if (touch.matches) map.cooperativeGestures[S.view === "map" ? "disable" : "enable"](); return true;
}
function look(ps, maxZoom) {
  if (!map || !ps.length) return; const b = new maplibregl.LngLatBounds(); ps.forEach((p) => b.extend(p));
  const s = map.getContainer(), pad = Math.min(70, s.clientHeight / 5, s.clientWidth / 5); map.fitBounds(b, { padding: { top: pad, left: pad, right: pad, bottom: Math.max(pad, 56) }, maxZoom, duration: calm.matches || !map.loaded() ? 0 : 600 });
}
function pin(s) { marker?.remove(); marker = null; if (map && s) marker = new maplibregl.Marker({ color: css("--ghost") }).setLngLat([s[3], s[2]]).addTo(map); }
function drawMe() { if (!map || !here) return; const el = document.createElement("div"); el.className = "me"; dot?.remove(); dot = new maplibregl.Marker({ element: el }).setLngLat([here[1], here[0]]).addTo(map); }
