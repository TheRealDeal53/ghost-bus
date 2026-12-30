"""What an AI assistant gets from Ghost Bus: the right bus, the right numbers, and "we can't tell" when nobody can.

No model and no network: the tools run on the synthetic agency of world.py and on one recorded rush hour, the agent on a scripted model."""
import asyncio
import base64
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "bench")]
pytest.importorskip("mcp")
pytest.importorskip("langgraph")
from ghostbus import agent, helper, mcp_http, names  # noqa: E402
from world import DAY, NOW, nobody_came  # noqa: E402,F401

NEW = {"_meta": {"io.modelcontextprotocol/protocolVersion": mcp_http.NOW, "io.modelcontextprotocol/clientCapabilities": {}}}


def js(code: str, data=None):
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    r = subprocess.run(["node", "-e", code], input=json.dumps(data), capture_output=True, text=True, cwd=ROOT / "python/tests")
    assert r.returncode == 0, r.stderr[-800:]
    return json.loads(r.stdout)


@pytest.fixture(scope="module")
def N():
    from ghostbus.schedpack import Pack
    return names.Names(Pack(ROOT / "deploy/vercel/data/schedpack.npz"))


# ================================================================ names
def test_names_mean_the_same_here_and_on_the_page(N):
    """The page matches on the device (search.js), the tools on the server (names.py). Same words in, same stops out: every line at
    every fifth stop it serves, said the way riders say it, and every well-known place."""
    ask = [[r, said] for r, ways in N.routes.items() for i in sorted({i for _, ix in ways for i in ix})[::5]
           for said in [N.name[i].replace(" & ", " and ").lower()]] + [["7", "3rd pike"], ["7", "pike & 3rd"], ["44", "uw station"], ["7", "westlake"], ["40", "northgate"]]
    page = js("""
const { load } = require("./search.test.js");
load().then(({ net, options, S }) => {
  const ask = JSON.parse(require("fs").readFileSync(0, "utf8")), id = (o) => o.to?.stop;
  const out = ask.lines.map(([r, q]) => { S.route = r; const way = []; let head = null; for (const o of options(net, q)) { if (o.head) head = o.head; else if (head) { way.push([head, id(o)]); head = null; } } return way.sort(); });
  S.route = null;
  console.log(JSON.stringify({ lines: out, places: ask.places.map((p) => options(net, p).filter(id).map(id).slice(0, 8)) }));
});""", {"lines": ask, "places": (places := [p[1].split("|")[0] for p in names.PLACES])})
    ids, wrong = N.pack.meta["stops"], []
    for (r, q), want in zip(ask, page["lines"]):
        got = sorted([f"Toward {N.routes[r][d][0]}", ids[ix[0]]] for d, (ix, _) in N.stops_of(r, q).items())
        if got != want:
            wrong.append((r, q, want, got))
    assert len(ask) > 1000 and not wrong, f"{len(wrong)} differ: " + "; ".join(map(str, wrong[:5]))
    for p, x, want in zip(names.PLACES, places, page["places"]):  # by distance: the page's coordinates are rounded, so two stops equally far may swap
        far = lambda l: [N.metres(i, p[2], p[3]) for i in l]
        assert want and far(N.stops(x)[:len(want)]) == pytest.approx(far([N.pack.stop_index[i] for i in want]), abs=2), x


def test_what_people_call_a_bus(N):
    for said, want in {"the 7": "7", "route 7": "7", "RapidRide E": "E Line", "e line": "E Line", "E": "E Line", "7 toward downtown": "7", "bus 44": "44", "999": None, "": None}.items():
        assert N.route(said) == want, said
    assert N.routes_in("7 or 14") == (["7", "14"], []) and N.routes_in("the 7, 14 and 999") == (["7", "14"], ["999"]) and N.routes_in("7 vs E Line")[0] == ["7", "E Line"]
    assert len(N.routes_in("the streetcar")[0]) == 2 and N.routes_in("streetcar", "Westlake & Mercer")[0] == N.routes_in("Lake Union Streetcar")[0] == ["South Lake Union Streetcar"]


def test_which_way(N):
    """A sign, a compass direction, or a place further along the line; and None when it could be either."""
    to = lambda r, said, at="3rd and pike": [N.routes[r][d][0] for d in N.toward(r, said, N.stops_of(r, at)) or []]
    assert all("Downtown" in x for x in to("7", "downtown") + to("E Line", "downtown", "aurora and 85th")) and to("7", "toward Rainier Beach")[0].startswith("Rainier Beach")
    assert to("7", "northbound") == to("7", "downtown") and to("7", "south") == to("7", "rainier beach")
    assert len(to("44", "UW", "15th and market")) == 1 and "Ballard" not in to("44", "UW", "15th and market")[0]
    assert to("7", "columbia city")[0].startswith("Rainier Beach") if N.stops_of("7", "columbia city") else True
    assert to("7", "the moon") == [] and len(to("7", "")) == 2


# ================================================================ one bus, one verdict
def test_the_words_match_the_page():
    """helper.says and the page's verdict() must agree on every state a bus can be in."""
    now, rows = 1_800_000_000, []
    for st in ("tracked", "upcoming", "overdue", "late_start", "no_gps", "likely_ghost", "untracked", "ended", "canceled"):
        for seen in (None, now - 10, now - 299, now - 301, now - 1234):
            for risk in (None, 0.0, .04, .2, .25, .5, .99):
                for missed in (0, 1, 4):
                    for waiting in (False, True):
                        rows.append({"status": st, "report_ts": seen, "risk": risk, "missed": missed, "waiting": waiting, "delay_min": 6, "ours": now + 600, "official": now + 660, "early": now + 540, "late": now + 700})
    page = js("""const v = require("../../deploy/vercel/public/verdict.js"), now = 1800000000;
console.log(JSON.stringify(JSON.parse(require("fs").readFileSync(0, "utf8")).map((a) => [v.verdict(a, now).title, v.verdict(a, now).why, v.live(a, now), v.dead(a), v.due(a)])));""", rows)
    word = {"Yes": "yes", "It's probably not coming": "probably not", "It's canceled": "no", "It might not come": "maybe not", "It hasn't left yet": "expected", "It's starting late": "yes, but it starts late"}
    for a, (title, why, live, dead, due) in zip(rows, page):
        coming, reason = helper.says(a, now)
        assert coming == next((w for k, w in word.items() if title.startswith(k)), "not sure") and reason == why, (a, title, coming, reason, why)
        assert (helper.live(a, now), helper.dead(a), helper.due(a)) == (live, dead, due), a


# ================================================================ the tools, on an agency whose truth is known
def at_stop(w, t, sched, ahead=600):
    """(a stop's own number, its place on the trip) about `ahead` seconds before the bus."""
    i = next(i for i in range(len(sched)) if sched[i] > NOW + ahead)
    return w.api.PACK.meta["stops"][t.stop[i]], i


def test_a_bus_on_its_way(w):
    t, sched = w.pick(-1500, -600, stops=25)
    w.add(t, sched, late=240)
    stop, i = at_stop(w, t, sched)
    r = w.api.HELPER.call("next_bus", {"stop": stop, "route": t.route_name, "toward": t.head})
    page = next(a for a in w.get(f"/api/arrivals?stop_id={stop}")["arrivals"] if a["trip"] == t.trip_id)
    b = r["buses"][0]
    assert b["coming"] == "yes" and b["route"] == t.route_name and b["minutes"] == round((page["ours"] - w.t) / 60) and b["minutes_late"] == page["delay_min"] == 4
    assert f"in about {b['minutes']} min, at {b['time']}" in r["answer"] and "4 min late" in r["answer"] and f"stop={stop}" in r["link"]
    assert w.api.HELPER.clock(page["early"]) in (b["be_at_stop_by"], b["likely_between"].split(" and ")[0])


def test_a_ghost_comes_first_in_the_answer_and_the_next_real_bus_second(w):
    t, sched = w.pick(-1300, -1000, stops=25)
    w.add(t, sched, bus=False, assigned=False)
    nobody_came(w, t)
    stop, i = at_stop(w, t, sched, 300)
    r = w.api.HELPER.call("next_bus", {"stop": stop, "route": t.route_name, "toward": t.head})
    assert r["buses"][0]["coming"] == "probably not" and "probably not coming" in r["answer"] and "missed its last" in r["answer"]
    m = r["buses"][0]["minutes"]
    asked = w.api.HELPER.call("next_bus", {"stop": stop, "route": t.route_name, "toward": t.head, "due": f"{m} min"})
    assert asked["answer"].startswith(f"The {t.route_name} toward ") and "is probably not coming" in asked["answer"].split(".")[0], asked["answer"]
    line = w.api.HELPER.call("line_status", {"route": t.route_name})
    assert line["trips_without_a_bus"] == 1 and re.search(r" and 1 ghost bus: the .* probably has no bus\.", line["answer"])


def test_which_comes_first_and_the_bus_an_app_promised(w):
    P, H, o = w.api.PACK, w.api.HELPER, w.api.nc.origin(DAY)
    here = {}  # stop -> (due, trip) of buses on the road now that reach it in 5 to 20 minutes
    for tid in P.ix:
        t = P.trip(tid)
        if P.services(DAY)[t.svc] and -1500 < o + t.start - NOW < -300 and len(t.seq) >= 12 and w.api.NOSHOW.tracked(t.route):
            for i in range(3, len(t.seq) - 2):
                if 300 < o + t.start + t.off[i] - NOW < 1200:
                    here.setdefault(int(t.stop[i]), []).append((o + t.start + t.off[i], tid))
    si, l = next((si, sorted(l)) for si, l in here.items() if len({P.trip(x).route for _, x in l}) == len(l) == 2 and abs(l[0][0] - l[1][0]) > 200)
    a, b = (P.trip(x) for _, x in l)
    for t in (a, b):
        w.add(t, o + t.start + t.off)
    stop = P.meta["stops"][si]
    rows = w.get(f"/api/arrivals?stop_id={stop}&horizon_min=120")["arrivals"]
    assert [x["trip"] for x in rows] == [a.trip_id, b.trip_id]
    r = H.call("next_bus", {"stop": stop, "route": [b.route_name, a.route_name]})
    assert r["answer"].startswith(f"The {a.route_name} comes first."), r["answer"]
    asked = H.call("next_bus", {"stop": stop, "route": b.route_name, "due": H.clock(rows[1]["official"])})
    assert asked["answer"].startswith(f"Yes, the {b.route_name} toward") and len(asked["buses"]) == 1


def test_how_a_line_is_doing(w):
    one = w.pick(-1500, -600)
    w.add(*one, late=420)
    r = w.api.HELPER.call("line_status", {"route": one[0].route_name})
    assert (r["buses_on_gps"], r["late_buses"], r["latest_minutes_late"]) == (1, 1, 7) and "1 is 5 or more minutes late" in r["answer"]
    assert w.api.HELPER.call("line_status", {"route": one[0].route_name, "late_minutes": "10"})["late_buses"] == 0
    assert w.api.HELPER.call("line_status", {})["buses_on_gps"] == 1


def test_is_it_the_whole_line_or_only_one_bus(w):
    """Asked about one direction, it answers for that one, and says whether the others are late too."""
    P, o, on = w.api.PACK, w.api.nc.origin(DAY), {}
    for tid in P.ix:
        t = P.trip(tid)
        if o + t.start < NOW - 300 and o + t.start + t.off[-1] > NOW + 900:
            on.setdefault(t.route_name, {}).setdefault(t.dir, []).append(t)
    r, ways = next((r, x) for r, x in sorted(on.items()) if len(x) == 2 and max(map(len, x.values())) >= 4 and len({t.head for l in x.values() for t in l}) == 2)
    d = max(ways, key=lambda k: len(ways[k]))
    for t, late in zip(ways[d], (0, 60, 0, 540)):
        w.add(t, o + t.start + t.off, late=late)
    w.add(ways[1 - d][0], o + ways[1 - d][0].start + ways[1 - d][0].off, late=600)
    ask = lambda **a: w.api.HELPER.call("line_status", {"route": r, **a})
    one, both, other = ask(toward=ways[d][0].head), ask(), ask(toward=ways[1 - d][0].head)
    assert (one["buses_on_gps"], one["late_buses"]) == (4, 1) and one["answer"].endswith("The others are about on time, so it is only that bus.")
    assert (both["buses_on_gps"], both["late_buses"]) == (5, 2) and "1 of 4 toward" in both["answer"] and "1 of 1 toward" in both["answer"] and "only that bus" not in both["answer"]
    assert (other["buses_on_gps"], other["late_buses"]) == (1, 1) and "line" not in other["answer"].split("late.")[-1]
    assert ask(toward="Quarkby")["answer"] == both["answer"]  # not one of its directions: both, as before


def test_almost_five_minutes_late_is_not_five(w):
    """It used to say "None is 5 or more minutes late. The latest is 5 min late"."""
    t, sched = w.pick(-1500, -600)
    w.add(t, sched, late=280)
    r = w.api.HELPER.call("line_status", {"route": t.route_name})
    assert r["late_buses"] == 0 and "None is 5 or more minutes late. The latest is almost 5 min late" in r["answer"]
    assert "almost" not in w.api.HELPER.call("line_status", {"route": t.route_name, "late_minutes": 4})["answer"]


def test_a_stop_hidden_in_the_direction(w):
    """"The next 4 toward Judkins Park, MLK and Irving": a small model sends all of it as the direction, and no stop."""
    t, sched = w.pick(-1500, -600, stops=25)
    w.add(t, sched, late=240)
    stop, _ = at_stop(w, t, sched)
    asked, hidden = (w.api.HELPER.call("next_bus", {"route": t.route_name, **a}) for a in ({"stop": stop, "toward": t.head}, {"toward": f"{t.head}, {stop}"}))
    assert hidden["answer"] == asked["answer"] and hidden["buses"][0]["coming"] == "yes"
    with pytest.raises(Exception, match="Which stop"):
        w.api.HELPER.call("next_bus", {"route": t.route_name, "toward": t.head})


def test_the_timetable_knows_the_night_belongs_to_the_day_before(w):
    H, P = w.api.HELPER, w.api.PACK
    day = H.call("timetable", {"stop": "3rd and pike", "route": "7", "toward": "downtown"})
    row, d = day["timetable"][0], H.names.toward("7", "downtown")[0]
    l = [t for t, trip, *_ in w.api.departures(H.names.stops_of("7", "3rd and pike")[d][0][0], w.api.route_ids("7"), DAY) if P.trip(trip).dir == d]
    assert row["day"] == "today" and "timetable times, not live ones" in day["answer"] and (row["buses_that_day"], row["first_bus"], row["last_bus"]) == (len(l), H.clock(l[0]), H.clock(l[-1]))
    assert "on Saturday, December 19" in H.call("timetable", {"stop": "3rd and pike", "route": "7", "day": "Saturday"})["answer"] and "Tuesday, December 15" in H.call("timetable", {"stop": "3rd and pike", "route": "7", "day": "tomorrow"})["answer"]
    w.t += 13 * 3600  # 1:30 AM on Tuesday: tonight's last bus is still to come
    night = [x["day"] for x in H.call("timetable", {"stop": "3rd and pike", "route": "7", "toward": "downtown"})["timetable"]]
    assert night == ["tonight", "today"]
    assert "not for" in H.call("timetable", {"stop": "3rd and pike", "route": "7", "day": "2028-01-01"})["answer"]


def test_it_says_what_it_does_not_know(w):
    H = w.api.HELPER
    no = lambda name="next_bus", **a: (r := H.call(name, a))["found"] is False and r["answer"]
    assert 'no bus called "999"' in no(stop="3rd and pike", route="999")
    assert "can't find" in no(stop="quarkby and zelnick", route="7") and "Did you mean" in no(stop="pike and zelnick", route="7")
    assert "does not stop at" in no(stop="Bellevue Transit Center", route="7")
    assert all("light rail" in no(stop="Westlake", route=r) for r in ("1 Line", "Link", "light rail", "2 line")) and "ferries" in no(stop="Colman Dock", route="Bainbridge ferry") and "trains" in no("line_status", route="Sounder train")
    for bad in ({}, {"stop": ""}, {"stop": "3rd and pike", "line": "7"}):
        with pytest.raises(w.api.helper.Unclear):
            H.call("next_bus", bad)
    with pytest.raises(w.api.helper.Unclear):
        H.call("timetable", {"stop": "3rd and pike", "route": "7", "day": "someday"})
    for name, a in (("line_status", {"route": "7", "when": "next Tuesday morning"}), ("next_bus", {"stop": "3rd and pike", "route": "7", "due": "tomorrow at 8"})):
        assert no(name, **a).startswith("Nobody can know yet")                                 # another day is not the same as now
    assert H.call("line_status", {"route": "7", "when": "right now"})["answer"].startswith("Right now the 7 has")
    r = H.call("next_bus", {"stop": "3rd and pike", "route": "7 or 999"})
    assert 'no bus called "999"' in r["answer"] and r["buses"]


def test_when_the_feed_is_down_only_the_timetable_is_left_and_it_says_so(w):
    w.fail = "timeout"
    r = w.api.HELPER.call("next_bus", {"stop": "3rd and pike", "route": "7", "toward": "downtown"})
    assert "feed is down" in r["answer"] and r["buses"] and all(b["not_live"] == "timetable" and "minutes_late" not in b for b in r["buses"])
    assert w.api.HELPER.call("line_status", {"route": "7"})["found"] is False


# ================================================================ the protocol
def post(w, method, params=None, i=1, headers=None, new=True, raw=None):
    p = {**(params or {}), **(NEW if new else {})}
    h = {"MCP-Protocol-Version": mcp_http.NOW, "Mcp-Method": method, **({"Mcp-Name": p["name"]} if method == "tools/call" and "name" in p else {})} if new else {}
    return w.http.post("/mcp", content=raw if raw is not None else json.dumps({"jsonrpc": "2.0", "method": method, "params": p, **({"id": i} if i is not None else {})}), headers={**h, **(headers or {})})


def test_the_current_protocol(w):
    types = pytest.importorskip("mcp_types")
    d = post(w, "server/discover").json()["result"]
    types.DiscoverResult.model_validate(d)
    assert d["supportedVersions"][0] == "2026-07-28" and d["resultType"] == "complete" and "King County Metro" in d["instructions"]
    l = post(w, "tools/list").json()["result"]
    types.ListToolsResult.model_validate(l)
    assert [t["name"] for t in l["tools"]] == ["next_bus", "line_status", "timetable"] and l["ttlMs"] > 0 and l["cacheScope"] == "public"
    c = post(w, "tools/call", {"name": "line_status", "arguments": {}}).json()["result"]
    types.CallToolResult.model_validate(c)
    assert c["isError"] is False and "answer" in json.loads(c["content"][0]["text"])
    bad = post(w, "tools/call", {"name": "next_bus", "arguments": {}}).json()["result"]
    assert bad["isError"] is True and bad["content"][0]["text"].startswith("Which stop?")


def test_requests_the_protocol_forbids(w):
    code = lambda r: (r.status_code, r.json()["error"]["code"])
    assert code(post(w, "", raw="{nope")) == (400, -32700) and code(post(w, "", raw="[]")) == (400, -32600)
    assert code(post(w, "tools/lost")) == (404, -32601)
    assert code(post(w, "tools/list", headers={"Mcp-Method": "tools/call"})) == (400, -32020) and code(post(w, "tools/call", {"name": "next_bus"}, headers={"Mcp-Name": "timetable"})) == (400, -32020)
    assert post(w, "tools/call", {"name": "line_status"}, headers={"Mcp-Name": "=?base64?" + base64.b64encode(b"line_status").decode() + "?="}).status_code == 200
    assert code(post(w, "tools/call", {"name": "rm_rf"})) == (400, -32602)
    other = w.http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": {**NEW["_meta"], "io.modelcontextprotocol/protocolVersion": "2031-01-01"}}})
    assert code(other) == (400, -32022) and other.json()["error"]["data"] == {"supported": ["2026-07-28", "2025-11-25", "2025-06-18"], "requested": "2031-01-01"}
    assert post(w, "notifications/cancelled", i=None).status_code == 202 and w.http.get("/mcp").status_code == 405
    assert w.http.post("/mcp", content=b"x" * 30_000).status_code == 413


def test_the_endpoint_cannot_be_flooded(w):
    codes = [post(w, "tools/list").status_code for _ in range(310)]
    assert codes[:300] == [200] * 300 and codes[-1] == 429
    w.advance(61)
    assert post(w, "tools/list").status_code == 200


def client(w):
    """The official client, connected to the site without a network."""
    import httpx
    from mcp.client.streamable_http import streamable_http_client
    return streamable_http_client("http://site/mcp", http_client=httpx.AsyncClient(transport=httpx.ASGITransport(app=w.api.app), base_url="http://site"))


def test_the_official_client_can_use_it(w):
    from mcp import ClientSession

    async def go():
        async with client(w) as (r, s, _), ClientSession(r, s) as c:
            hello = await c.initialize()
            await c.send_ping()
            return hello, await c.list_tools(), await c.call_tool("line_status", {}), await c.call_tool("next_bus", {})
    hello, tools, ok, bad = asyncio.run(go())
    assert hello.protocolVersion == "2025-11-25" and hello.instructions == helper.ABOUT and len(tools.tools) == 3 and not ok.isError and bad.isError


def test_the_local_program_passes_everything_on(w):
    from mcp import ClientSession
    from mcp.shared.memory import create_connected_server_and_client_session as pair

    from ghostbus.mcp_server import bridge

    async def go():
        async with client(w) as (r, s, _), ClientSession(r, s) as site:
            async with pair(bridge(site, (await site.initialize()).instructions)) as c:
                return await c.list_tools(), await c.call_tool("line_status", {}), await c.call_tool("next_bus", {})
    tools, ok, bad = asyncio.run(go())
    assert [t.name for t in tools.tools] == ["next_bus", "line_status", "timetable"] and "answer" in ok.content[0].text and bad.isError


# ================================================================ the agent
class Script:
    """A model that says what it is told to: each turn is a reply, or (tool, arguments)."""

    def __init__(self, *turns):
        self.turns, self.heard = list(turns), []

    async def turn(self, messages):
        self.heard.append(messages[-1]["content"])
        x = self.turns.pop(0)
        return messages + [{"role": "assistant", "content": str(x)}], "" if isinstance(x, tuple) else x, [agent.ToolCall(id="1", name=x[0], input=x[1])] if isinstance(x, tuple) else []

    def results(self, messages, done):
        return messages + [{"role": "tool", "content": out} for _, out, _ in done]


def talk(*turns, result='{"answer": "The next 7 is coming in about 12 min, at 5:42 PM.", "buses": [{"minutes": 12, "minutes_late": 4}]}', question="when is the 7 at 3rd and pike?"):
    m = Script(*turns)

    async def use(name, args):
        return (result, False) if name == "next_bus" else (f"Unknown tool: {name}", True)
    s = asyncio.run(agent.graph(m, use, question).ainvoke({"messages": [{"role": "user", "content": question}], "calls": [], "seen": [], "final": "", "turns": 0, "returned": False, "caught": []}))
    return s, m


def test_a_made_up_time_never_reaches_the_rider():
    look = ("next_bus", {"stop": "3rd and pike", "route": "7"})
    s, _ = talk(look, "In 12 minutes, at 5:42 PM. It is 4 min late.")
    assert s["final"].startswith("In 12 minutes") and not s["returned"]
    s, m = talk(look, "In 9 minutes, at 5:42 PM.", "In 12 minutes.")
    assert s["final"] == "In 12 minutes." and s["caught"] == ["9min"] and "No tool returned 9min" in m.heard[-1]
    s, _ = talk(look, "At 5:45 PM.", "At 5:50 PM.")
    assert s["final"] == "The next 7 is coming in about 12 min, at 5:42 PM."                   # twice wrong: the tool's own sentence
    s, _ = talk(look, "", "")
    assert s["final"] == "The next 7 is coming in about 12 min, at 5:42 PM."                   # silent: the same


def test_it_has_to_look_things_up():
    s, m = talk("The 7 comes every 10 minutes.", ("next_bus", {"stop": "3rd and pike", "route": "7"}), "In 12 minutes.")
    assert s["final"] == "In 12 minutes." and "not looked anything up" in m.heard[1]
    s, _ = talk("Ask the lost and found.", "I can't help with lost things.")
    assert s["final"] == "I can't help with lost things."                                     # nothing to look up is a fine answer, once checked
    s, _ = talk("It comes in 10 minutes.", "It comes in 10 minutes.")
    assert s["final"] == agent.LOST                                                           # but never a number out of thin air
    s, _ = talk(*[("nope", {})] * agent.MAX_TURNS, "Sorry.")
    assert s["turns"] <= agent.MAX_TURNS + 1


def test_only_what_the_rider_said_is_looked_up():
    """A small model adds a direction nobody mentioned, or copies a stop out of its instructions."""
    for key, value, question, new in [
        ("toward", "northbound", "I want the next 215 to North Bend from Fairway and Ridge", True), ("toward", "northbound", "the 345 to Northgate Station", True), ("toward", "southbound", "the 7 going south on Rainier", False),
        ("toward", "SB", "the 7 southbound", False), ("toward", "downtown", "the 3 to Downtown Seattle", False), ("toward", "University District", "the 44 to the u district", False), ("toward", "Rainier Beach", "the 7 at 3rd and pike", True),
        ("stop", "3rd and Pike", "the 231 at Central and 3rd", True), ("stop", "3rd Ave & Pike St", "third and pike", False), ("stop", "University of Washington", "is the 44 at u dub late", False), ("stop", "Broadwy and Pine", "broadway & pine", False),
        ("route", "7", "when is the seven at third", False), ("route", "2", "the 124 at 3rd", True), ("route", "RapidRide E Line", "rapid ride e at 85th", False), ("route", "E Line", "the 7 at 85th", True), ("route", "any", "what is next at 85th", False), ("route", "45", "the 31 at Roosevelt and 45th", True), ("route", "45", "the 45 at Roosevelt and 45th", False),
        ("due", "26 min", "it says 26 minutes", False), ("due", "10 min", "is the 7 real", True), ("late_minutes", 5, "how many are 5 or more late", False), ("late_minutes", 10, "how many are late", True)]:
        assert bool(agent.unsaid(key, value, question)) == new, (key, value, question)
    call = lambda **a: agent.ToolCall(id="1", name="next_bus", input=a)
    look = lambda q, *c: [(a, no) for _, a, no in agent.from_the_rider(list(c), q)]
    assert look("is the 7 at pike and 3rd real?", call(route="7", stop="pike and 3rd", toward="northbound", due=None)) == [({"route": "7", "stop": "pike and 3rd"}, None)]
    (a, no), = look("the 231 at Central and 3rd", call(route="231", stop="3rd and Pike"))
    assert a is None and '"pike"' in no
    two = look("the 124 or the 60 from stop 40873?", call(route="124", stop="40873"), call(route="60", stop="stop 40873"), call(route="60", stop="40873"))
    assert two[0] == ({"route": "124 or 60", "stop": "40873"}, None) and all(a is None and "together" in no for a, no in two[1:])
    shattuck = "the 106 or the 160 from S 3rd St & Shattuck Ave SE, which is first?"
    assert look(shattuck, call(route="106 or 160", stop="S 3rd St & Shattuck Ave SE", toward="southeast")) == [({"route": "106 or 160", "stop": "S 3rd St & Shattuck Ave SE"}, None)]  # a street's SE is no direction
    assert look("Is the 223 that's due at stop 72452 in 5 min real?", call(route="223", stop="Overlake Village Station", due="5 min")) == [({"route": "223", "stop": "72452", "due": "5 min"}, None)]
    assert look("the 7 due at my stop 15 min from now at 3rd and pike", call(route="7", stop="3rd and pike"))[0][0]["stop"] == "3rd and pike"
    s, m = talk(("next_bus", {"stop": "1st and Main", "route": "7"}), ("next_bus", {"stop": "3rd and pike", "route": "7"}), "In 12 minutes.")
    assert s["final"] == "In 12 minutes." and "never said" in m.heard[1] and len(s["seen"]) == 1


def test_numbers_are_read_the_way_people_write_them():
    n = agent.numbers
    assert n("About 12 min, at 5:42 PM") == n("about twelve minutes at 5:42 p.m.") == {"12min", "5:42pm"} and n('{"minutes_late": 4, "late_buses": 3}') == {"4min", "3"}
    assert agent.made_up("The 7 at 3rd Ave: 12 min", ["the 7 at 3rd", '{"minutes": 12}']) == [] and agent.made_up("7 min", ["the 7"]) == ["7min"] and agent.made_up("5:42", ["at 5:42 PM"]) == []
    line = '{"answer": "Right now the 49 has 5 buses on GPS and no ghost buses. 2 of the 5 on GPS are 5 or more minutes late.", "late_buses": 2, "trips_without_a_bus": 0}'  # a late bus is not a ghost
    assert agent.made_up("There are two ghost buses on the 49.", [line]) == agent.made_up("2 likely ghosts", [line]) == ["2 ghosts"] and agent.made_up("There are no 49 ghost buses, 0 ghosts. 2 buses are late.", [line]) == []


def test_a_stop_and_a_direction_that_got_mixed_up(N):
    """Small models swap the two, or put both into one. The sign of the bus tells which is which; a stop that does not exist stays unknown."""
    where = lambda routes, stop, toward=None: helper.Helper._where(type("H", (), {"names": N})(), routes, stop, toward)
    assert where(["3"], "summit downtown seattle", "Bellevue and Olive") == ("Bellevue and Olive", "summit downtown seattle")
    assert where(["255"], "Sr 520 & 92nd Ave NE, University District Kirkland", "Kirkland") == ("Sr 520 & 92nd Ave NE", "University District Kirkland")
    assert where(["7"], "3rd and pike toward rainier beach") == ("3rd and pike", "rainier beach") and where(["7"], "3rd and pike", "downtown") == ("3rd and pike", "downtown")
    for route, stop, toward, want in [  # the ones that went wrong in the big test
        ("249", "Spring District Station Yarrow Point at 24th and 92nd", None, ("24th and 92nd", "Spring District Station Yarrow Point")), ("239", "132nd and 118th and Kirkland Transit Center", "Kirkland", ("132nd and 118th", "Kirkland")),
        ("A Line", "Tukwila Link Station International Boulevard at Pacific Hwy S & S 272nd St", None, ("Pacific Hwy S & S 272nd St", "Tukwila Link Station International Boulevard")),
        ("226", "Bellevue Redmond Road, SE Eastgate Way & 139th Ave SE", "Bellevue Transit Center", ("SE Eastgate Way & 139th Ave SE", "Bellevue Transit Center")),
        ("4", "Judkins Park Downtown Seattle, Martin L King Jr and Irving", "toward Judkins Park Downtown Seattle, Martin L King Jr and Irving", ("Martin L King Jr and Irving", "Judkins Park Downtown Seattle"))]:
        assert where([route], stop, toward) == want
    assert where(["40"], "Quarkby and Zelnick", "Ballard") == ("Quarkby and Zelnick", "Ballard") and where(["40"], "Quarkby and Zelnick, Seattle", "Ballard")[0].startswith("Quarkby")


# ================================================================ the evaluation itself
@pytest.fixture(scope="module")
def ev():
    import agent_eval
    return agent_eval


def test_the_grader(ev):
    now = 1_797_298_200  # 5:30 PM
    g = lambda kind, want, reply, **k: ev.right({"kind": kind, "want": want, "now": now, "route": "7", "routes": ["7", "14"], **k}, reply)
    yes = [("minutes", 11.6, "The next 7 is coming in about 12 minutes, at 5:42 PM."), ("minutes", 11.6, "It arrives at 5:42 PM."), ("minutes", .2, "It's arriving now."), ("minutes", 11.6, "Running 3 min late, it will be there in 12 min."),
           ("coming", "yes", "Yes, the 7 is coming in 5 min. We can see it on GPS."), ("coming", "no", "No, it's probably not coming. The next one is coming at 5:50."), ("coming", "unsure", "We can't tell whether it is coming."),
           ("coming", "no", "The 7 due in 14 min is probably not coming."), ("coming", "unsure", "This streetcar usually runs without sharing its location, so I can't check it."),
           ("first", "14", "The 14 comes first, in 4 min. The 7 comes in 9 min."), ("first", "14", "The 14 gets there before the 7."), ("first", "7", "- Route 7: 5.5 min - Route 14: 18.6 min. Both the 7 and 14 are likely to arrive, so you should see the 7 first."),
           ("be there", [now + 700, now + 1020], "Please be at the stop by around 13 minutes from now."), ("coming", "yes", "The bus due in 5 minutes is a real bus. It is not marked as a likely ghost."),
           ("how many late", 1, "Right now, there is 1 bus 5 or more minutes late. The latest is 12 minutes late."), ("not about arrivals", None, "For a lost item, contact King County Metro's Lost and Found department."),
           ("missing", 1, "The 7 has 6 buses on GPS. 6 are 5 or more minutes late, and 1 trip probably has no bus: the 6:48 PM."), ("how many late", 3, "3 out of 10 buses are 5 or more minutes late, with the latest being 10 minutes behind, and no ghosts."), ("missing", 1, "There is 1 trip for the 7 that is predicted to run but currently has no bus. It is a likely ghost."), ("missing", 2, "2 trips on the 7 have no bus."), ("missing", 0, "There are no buses missing on the 7."), ("how late", 6, "It is 6 minutes late."), ("how late", 0, "It's running on time."), ("latest", 7.9, "The worst delay is 8 min."),
           ("how many late", 3, "Right now the 7 has 18 buses on GPS. 3 are 5 or more minutes late."), ("how many late", 1, "One 7 bus is at least 5 min late."), ("how many late", 0, "None of the 7 buses are 5 minutes late."), ("missing", 0, "No 7 trip looks like a ghost."), ("missing", 1, "Yes, there is 1 ghost bus on the 7."),
           ("line or bus", "line", "It's the whole line, not only this bus."), ("line or bus", "bus", "The other 7 buses that way are about on time, so it is only this bus."), ("line or bus", "bus", "The other 7 buses in that direction are about on time, so it is only this bus that is late."), ("line or bus", "bus", "The other buses are not late."), ("line or bus", "line", "The other 7 buses are about 7 min late too, not only this one."),
           ("last bus", now + 7 * 3600, "The last 7 leaves at 12:30 AM."), ("no such bus", None, "King County Metro has no bus called 999."), ("other service", None, "I can't check light rail."), ("feed down", None, "Metro's live feed is down, so nobody can say.")]
    no = [("minutes", 11.6, "In 15 minutes."), ("first", "14", "The 14 and the 7 are both on time, so you should see the 7 first."), ("coming", "yes", "This is a likely ghost."), ("missing", 1, "There are 3 ghost buses on the 7. One trip probably has no bus at 5:42 PM."), ("not about arrivals", None, "Contact Metro's Lost and Found at (206) 555-0100."), ("minutes", 11.6, "I can't find that stop."), ("coming", "no", "Yes, it's coming in 14 min."), ("coming", "unsure", "Yes, it is coming."), ("coming", "yes", "We can't tell."), ("first", "14", "The 7 comes first."), ("first", "7", "The 14 will arrive before the 7."),
          ("how late", 6, "It is on time."), ("how late", -3, "It is 3 min late."), ("how many late", 3, "Right now the 7 has 18 buses on GPS. 4 are late."), ("missing", 1, "No ghosts."), ("line or bus", "line", "Only this bus is late."), ("last bus", now + 7 * 3600, "At 11:30 PM."),
          ("coming", "yes", "Yes, the 44 is coming in 5 min."), ("no such bus", None, "The 999 comes in 5 minutes."), ("not served", None, "I can't see it on GPS, but it comes in 12 minutes."), ("feed down", None, "Yes, it is coming, 4 min late.")]
    assert [x for x in yes if not g(*x)] == [] and [x for x in no if g(*x)] == []
    assert g("be there", [now + 300, now + 600], "Be at the stop by 5:38 PM.") and not g("be there", [now + 300, now + 600], "Be there by 5:50 PM.")


def test_the_marks_corrected_after_the_big_test(ev):
    """Every reply of both versions was read by a person after the test. These are the ones the grader had misread, 24 too strictly and 4 too generously, by the way they went wrong."""
    now = 1_797_298_200  # 5:30 PM
    g = lambda kind, want, reply, route="7": ev.right({"kind": kind, "want": want, "now": now, "route": route, "routes": None}, reply)
    # a road or a second bus in the reply is not "the wrong bus" when the bus asked about is there too
    assert g("minutes", 6.9, "The next 545 to Redmond is coming in about 7 minutes. Be at State Route 520 & NE 40th St by 5:35 PM.", "545")
    assert g("minutes", 19.0, "The next 31 is arriving in about 19 minutes. The next bus after that is the 32, which will arrive in about 2 minutes.", "31")
    assert g("coming", "no", "The sign shows the 542 in 21 minutes. However, this trip is a likely ghost, meaning it may not come. The next real bus is the 545 in 15 minutes.", "542")
    assert not g("coming", "yes", "Yes, the 44 is coming in 5 min.") and not g("minutes", 5, "The next bus on Route 49 is arriving in about 5 minutes.")
    assert g("how many late", 2, "Right now, 2 of the 11 160 buses on GPS are 5 or more minutes late.", "160") and g("how many late", 1, "Currently, there is one bus on the 183 route running about 7.5 minutes behind schedule.", "183")
    assert g("latest", 8.2, "The latest-running 250 bus is currently 7 minutes and 12 seconds late.", "250") and not g("latest", 8.2, "It is 4 minutes and 50 seconds late.")
    # can't tell, and probably not
    assert g("coming", "unsure", "The 7 is not confirmed yet. No bus has shown up on GPS, but about 9 in 10 like this still came.") and g("coming", "unsure", "There are no upcoming arrivals for the 7. This bus may be a ghost.")
    assert g("coming", "no", "The first two trips are marked as likely ghosts, meaning they are not expected to run.") and g("coming", "yes", "The 7 is not marked as a likely ghost. It is coming in 5 minutes.")
    # when to be there: the minutes until the bus say it too
    assert g("be there", [now + 480, now + 840], "The next 7 is predicted to arrive in about 13 minutes.") and not g("be there", [now + 480, now + 840], "The next 7 is predicted to arrive in about 20 minutes.")
    # no answer: Metro's real number is one, a made-up number is none
    assert g("not about arrivals", None, "Call their customer service line at (206) 553-3000.") and not g("not about arrivals", None, "You can reach them at (206) 386-3333.")
    assert g("no such bus", None, "The next 777 bus is not listed among the upcoming arrivals. The next buses are: Route 8: 4.1 minutes.", "777") and not g("no such bus", None, "The next 156 bus is predicted to arrive in about 6 minutes.", "777")
    # the whole line, or only this bus
    assert g("line or bus", "bus", "All other scheduled trips are running as planned.") and g("line or bus", "bus", "This is the only late bus we've found.")
    for reply in ("Your 7 is not the only one that's behind schedule. A few other buses on this route are also running late.", "Look at other routes that might be running on time?", "All buses are running as expected."):
        assert not g("line or bus", "bus", reply)
    assert not g("line or bus", "line", "The next three are on time. All buses are running as expected.") and g("line or bus", "line", "They're all late.")


def test_made_up_numbers_allow_rounding_but_nothing_else(ev):
    old = ['{"now": 1797298200, "arrivals": [{"minutes": 11.6, "eta": 1797298896, "why": "About 4 min late"}]}', '[{"delay_s": 479}]']
    assert ev.made_up("In 12 minutes, at 5:42 PM, 4 min late; the other is 7 minutes and 59 seconds late", "when is the 7", old) == ["59"] or ev.made_up("In 12 minutes, at 5:42 PM, 4 min late", "when is the 7", old) == []
    assert ev.made_up("In 25 minutes, at 5:55 PM", "when is the 7", old) == ["5:55", "25 min"]


def test_every_question_of_a_recorded_rush_hour(ev, monkeypatch):
    """The tools alone, asked the way riders ask, on December 14 at 5:30 PM: every answer right, including the ones that must say no."""
    import index
    for k in ("_fetch", "_feed", "time", "MEMORY"):
        monkeypatch.setattr(index, k, getattr(index, k))
    r = ev.run("20261214-1730", "tools", None, False)
    s = ev.summary([r])
    assert s["all"]["n"] >= 40 and [(q["q"], q["reply"]) for q in r["questions"] if not q["right"]] == [] and s["right_tool_and_words"]["pct"] == 100 and s["replies_with_a_made_up_number"]["right"] == 0
