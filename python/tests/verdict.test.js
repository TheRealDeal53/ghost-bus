// The words a rider sees for one bus: node python/tests/verdict.test.js
const assert = require("node:assert");
const { verdict, pickBus, advice, walkMinutes } = require("../../deploy/vercel/public/verdict.js");
const now = 1_800_000_000, bus = (x) => ({ status: "tracked", report_ts: now - 20, delay_min: 0, ours: now + 600, early: now + 540, official: now + 590, ...x });
const title = (x) => verdict(bus(x), now).title, tone = (x) => verdict(bus(x), now).tone;
let n = 0; const is = (a, b) => { assert.deepStrictEqual(a, b); n++; };

is(title({}), "Yes, it's coming"); is(tone({}), "ok");
is(title({ delay_min: 4 }), "Yes, it's coming"); is(title({ delay_min: 5 }), "Yes, but 5 min late"); is(tone({ delay_min: 5 }), "late");
is(title({ delay_min: -1 }), "Yes, it's coming"); is(title({ delay_min: -2 }), "Yes, and 2 min early");
is(title({ waiting: true, delay_min: 0 }), "Yes, it's ready to go");
// "yes" needs a recent GPS report: this is the promise the whole site rests on
is(title({ report_ts: now - 300 }), "Yes, it's coming"); is(title({ report_ts: now - 301 }), "We can't tell yet"); is(title({ report_ts: null }), "We can't tell yet");
for (const status of ["likely_ghost", "canceled", "no_gps", "late_start", "upcoming", "something_new"]) { assert(!title({ status }).startsWith("Yes"), status); n++; }
is(tone({ status: "likely_ghost" }), "ghost"); is(tone({ status: "canceled" }), "bad"); is(title({ status: "upcoming" }), "It hasn't left yet");

const g = bus({ status: "likely_ghost" }), c = bus({ status: "canceled" }), a = bus({}), b = bus({});
is(pickBus([g, c, a, b]), { bus: a, skip: [g, c] }); is(pickBus([a, g]), { bus: a, skip: [] }); is(pickBus([g]), { bus: null, skip: [g] }); is(pickBus([]), { bus: null, skip: [] });

is(advice(bus({}), now, null), { leave: now + 540, text: "Be at the stop by" });   // the early end of the range, so the bus is not missed
is(advice(bus({ early: now + 30 }), now, null), { leave: null, text: "Be at the stop now." });
is(advice(bus({}), now, 4), { leave: now + 300, text: "Leave by" }); is(advice(bus({}), now, 9), { leave: null, text: "Leave now." });
is(advice(bus({}), now, 20).text, "You may not make this one on foot.");
is(advice(bus({ ours: null, early: null }), now, null).leave, now + 590);          // no prediction: the official time
is(walkMinutes(0), 0); is(walkMinutes(400), 7);
console.log(`OK ${n} checks`);
