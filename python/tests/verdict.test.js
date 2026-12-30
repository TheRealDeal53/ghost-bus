// The words a rider sees for one bus: node python/tests/verdict.test.js
const assert = require("node:assert");
const { verdict, pickBus, advice, walkMinutes, crowd, live } = require("../../deploy/vercel/public/verdict.js");
const now = 1_800_000_000, bus = (x) => ({ status: "tracked", report_ts: now - 20, delay_min: 0, ours: now + 600, early: now + 540, official: now + 590, ...x });
const title = (x) => verdict(bus(x), now).title, tone = (x) => verdict(bus(x), now).tone;
let n = 0; const is = (a, b) => { assert.deepStrictEqual(a, b); n++; };

is(title({}), "Yes, it's coming"); is(tone({}), "ok");
is(title({ delay_min: 4 }), "Yes, it's coming"); is(title({ delay_min: 5 }), "Yes, but 5 min late"); is(tone({ delay_min: 5 }), "late");
is(title({ delay_min: -1 }), "Yes, it's coming"); is(title({ delay_min: -2 }), "Yes, and 2 min early");
is(title({ waiting: true, delay_min: 0 }), "Yes, it's ready to go");
// "yes" needs a recent GPS report: this is the promise the whole site rests on
is(title({ report_ts: now - 300 }), "Yes, it's coming"); is(title({ report_ts: now - 301 }), "We can't tell yet"); is(title({ report_ts: null }), "We can't tell yet");
for (const status of ["likely_ghost", "canceled", "no_gps", "late_start", "upcoming", "overdue", "untracked", "something_new"]) { assert(!title({ status }).startsWith("Yes"), status); n++; }
is([live(bus({}), now), live(bus({ report_ts: now - 301 }), now), live(bus({ report_ts: null }), now), live(bus({ status: "upcoming" }), now), live(bus({ status: "no_gps" }), now)], [true, false, false, false, false]);  // a countdown only for a bus we can see
is(tone({ status: "likely_ghost" }), "ghost"); is(tone({ status: "canceled" }), "bad"); is(title({ status: "upcoming" }), "It hasn't left yet");

const why = (x) => verdict(bus(x), now).why;
is(why({ status: "likely_ghost", missed: 3 }), "The bus that runs this trip also missed its last 3 trips.");           // known before it is due, so it must not say "should have left"
is(why({ status: "likely_ghost", missed: 1 }), "The bus that runs this trip didn't show up for the one before it."); assert(why({ status: "likely_ghost", missed: 0 }).includes("should have left")); n++;
is(title({ status: "overdue", risk: .4 }), "It's overdue"); assert(why({ status: "overdue", risk: .4 }).includes("about 6 in 10 like this still came")); n++;
assert(why({ status: "overdue", risk: .01 }).includes("9 in 10") && why({ status: "overdue", risk: null }).includes("may still be coming")); n++;  // never "10 in 10"
is(title({ status: "upcoming", risk: .5, missed: 1 }), "It might not come"); is(title({ status: "upcoming", risk: .05 }), "It hasn't left yet"); is(title({ status: "upcoming", risk: null }), "It hasn't left yet");
is(title({ status: "untracked" }), "Go by the timetable"); is(tone({ status: "untracked" }), "idle");
is([crowd({ full: 0 }), crowd({ full: 1 }), crowd({ full: 2 }), crowd({ full: 3 }), crowd({ full: null })], ["", "", "Few seats left", "Standing room only", ""]);
const g = bus({ status: "likely_ghost" }), c = bus({ status: "canceled" }), a = bus({}), b = bus({});
is(pickBus([g, c, a, b]), { bus: a, skip: [g, c] }); is(pickBus([a, g]), { bus: a, skip: [] }); is(pickBus([g]), { bus: null, skip: [g] }); is(pickBus([]), { bus: null, skip: [] });

is(advice(bus({}), now, null), { leave: now + 540, text: "Be at the stop by" });   // the early end of the range, so the bus is not missed
is(advice(bus({ early: now + 30 }), now, null), { leave: null, text: "Be at the stop now." });
is(advice(bus({}), now, 4), { leave: now + 300, text: "Leave by" }); is(advice(bus({}), now, 9), { leave: null, text: "Leave now." });
is(advice(bus({}), now, 20).text, "You may not make this one on foot.");
is(advice(bus({ ours: null, early: null }), now, null).leave, now + 590);          // no prediction: the official time
is(walkMinutes(0), 0); is(walkMinutes(400), 7);
console.log(`OK ${n} checks`);
