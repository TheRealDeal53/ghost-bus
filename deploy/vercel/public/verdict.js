/* What Ghost Bus tells a rider about one bus. All of the wording for "is it coming?" is here, and nothing here touches the page.
   Tested by python/tests/verdict.test.js. */
const LATE_MIN = 5, QUIET_S = 300;  // from 5 min we say "late", as the alerts do; after 5 min without GPS we stop saying "yes"
const dead = (a) => a.status === "likely_ghost" || a.status === "canceled";
const due = (a) => a.ours ?? a.official;

/* tone: ok | late | idle | ghost | bad.  title: the answer on the big card.  brief: the same in a list.  why: the evidence, as one sentence. */
function verdict(a, now) {
  const seen = a.report_ts ? now - a.report_ts : Infinity, d = a.delay_min;
  switch (a.status) {
    case "canceled": return { tone: "bad", title: "It's canceled", brief: "Canceled", why: "King County Metro canceled this trip." };
    case "likely_ghost": return { tone: "ghost", title: "It's probably not coming", brief: "Probably not coming", why: "It should have left by now, but no bus has shown up on GPS." };
    case "late_start": return { tone: "late", title: "It's starting late", brief: "Starting late", why: "Its bus is still finishing another trip, or Metro expects a late start." };
    case "no_gps": return { tone: "late", title: "We can't tell yet", brief: "Can't tell yet", why: "This bus has stopped sending its location. It may still be coming." };
    case "tracked": break;
    default: return { tone: "idle", title: "It hasn't left yet", brief: "Hasn't left yet", why: "This is the scheduled plan. We'll know more once the bus starts moving." };
  }
  if (seen > QUIET_S) return { tone: "late", title: "We can't tell yet", brief: "Can't tell yet", why: `This bus last sent its location ${Math.round(seen / 60)} min ago. It may still be coming.` };
  if (a.waiting) return { tone: "ok", title: "Yes, it's ready to go", brief: "At its first stop", why: "The bus is at its first stop, waiting to leave." };
  if (d >= LATE_MIN) return { tone: "late", title: `Yes, but ${d} min late`, brief: `Coming, ${d} min late`, why: "We can see it on GPS." };
  if (d <= -2) return { tone: "ok", title: `Yes, and ${-d} min early`, brief: `Coming, ${-d} min early`, why: "We can see it on GPS." };
  return { tone: "ok", title: "Yes, it's coming", brief: "On its way", why: "We can see it on GPS." };
}

/* The bus to count on, and the ones before it that a rider should not wait for. */
function pickBus(list) {
  const i = list.findIndex((a) => !dead(a));
  return { bus: i < 0 ? null : list[i], skip: i < 0 ? list : list.slice(0, i) };
}

/* When to be at the stop, and when to start walking if we know where the rider is.  walk: minutes on foot, or null. */
function advice(a, now, walk) {
  const by = Math.min(a.early ?? due(a), due(a)), left = (by - now) / 60;
  if (walk != null && walk >= 1) {
    if (left - walk > 1) return { leave: by - walk * 60, text: "Leave by" };
    return { leave: null, text: left - walk < -3 ? "You may not make this one on foot." : "Leave now." };
  }
  return left > 1 ? { leave: by, text: "Be at the stop by" } : { leave: null, text: "Be at the stop now." };
}
const walkMinutes = (metres) => Math.ceil((metres * 1.3) / 80);  // streets are not straight lines; 80 m a minute on foot

if (typeof module !== "undefined") module.exports = { verdict, pickBus, advice, walkMinutes, due, dead };
