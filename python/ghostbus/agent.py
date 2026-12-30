"""Ask about a bus in plain words. A language model picks the tool, the site answers, and a check stands on both sides of the model.

  python -m ghostbus.agent "Is the 7 really coming at 3rd and Pike?"      # the live site; Claude or a free model on this machine
  python -m ghostbus.agent -v --backend local "How many E Line buses are late?"

    model --(tool call)--> check --> tools --> model --(reply)--> check --> rider
                                                 ^------(once)------'

The tools live on the site (helper.py, served at /mcp), so nothing else has to run here. A small model puts words in people's mouths, in both
directions, and both are compared with what was really said:

  on the way in    a stop, a bus or a direction the rider never named is not looked up. Two buses at one stop are looked up together, so that
                   the site does the comparing.
  on the way out   every number and time in the reply has to be in what the tools returned. A reply with one that is not goes back to the model
                   once; if that does not help, the rider gets the tool's own sentence. So a made-up time cannot get through, whatever the model does.

Two models fit behind the same graph: `claude` (needs ANTHROPIC_API_KEY) and `local`, any tool-calling model in Ollama (qwen2.5:7b unless
told otherwise: free, no account). `auto` takes Claude when there is a key. bench/agent_eval.py measures the local one.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from typing import TypedDict

from .names import COMPASS, FILLER, near1, says_place, tokens

URL = os.environ.get("GHOSTBUS_URL", "https://ghost-bus-one.vercel.app")
MODEL = os.environ.get("GHOSTBUS_CLAUDE_MODEL", "claude-opus-5-6")
LOCAL_MODEL = os.environ.get("GHOSTBUS_LOCAL_MODEL", "qwen2.5:7b")
OLLAMA_URL = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
if not OLLAMA_URL.startswith("http"):
    OLLAMA_URL = "http://" + OLLAMA_URL
MAX_TURNS = 6
LOST = "I can't tell that from Metro's live data."
SYSTEM = """You help people in Seattle who are waiting for a bus. {about}

- Look it up with a tool before you say anything about a bus. Give the tool the rider's own words, and never a stop, a direction or a time they did not say.
- Start with exactly what was asked: yes or no, the minutes, the time, the count or the route. Then at most one or two short sentences more.
- If the tool says it can't tell, or can't find something, say so. Never fill the gap yourself.
- What the tools don't cover (light rail, trains, ferries, fares, lost things, how late a bus will be on another day) you don't know: say that in one sentence."""


class ToolCall(TypedDict):
    id: str
    name: str
    input: dict


class State(TypedDict):
    messages: list      # what the model sees, in its own format
    calls: list         # ToolCall, asked for by the last reply
    seen: list          # everything the tools returned
    final: str
    turns: int
    returned: bool      # the check has already sent a reply back
    caught: list        # the made-up numbers it found


# ---------------------------------------------------------------- the checks
WORDS = {w: str(i) for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve".split())}


def numbers(text: str) -> set[str]:
    """What a text says in numbers, by kind: "The 7 at 3rd Ave comes in 12 min, at 5:42 PM" -> {7, 3rd, 12min, 5:42pm}. A tool's result is read the same way:
    "minutes_late": 4 is 4min. "2 ghost buses" is a kind of its own, so that two late buses can never become two ghosts."""
    t, out = re.sub(r"\b(" + "|".join(WORDS) + r")(?=[ -](?:minutes?|min|buses|trips|(?:\w+ )?ghosts?)\b)", lambda m: WORDS[m[1]], text.lower()), set()
    for pattern, kind in ((r"\b(\d{1,2}:\d{2})\s*(am|pm|a\.m|p\.m)\b", None), (r"\b(\d+)(?:st|nd|rd|th)\b", "th"), (r"\b(\d+)[ -]*(?:mins?|minutes?)\b", "min"), (r'"[a-z_]*minutes[a-z_]*": (\d+)', "min"),
                          (r"(?<!\bno )(?<!\bany )\b(\d+)(?: \w+)? ghosts?\b", " ghosts"), (r'"trips_without_a_bus": (\d+)', " ghosts"), (r"\b(\d+(?::\d+)?)\b", "")):
        out |= {(m[1].lstrip("0") or "0") + (m[2].replace(".", "") if kind is None else kind) for m in re.finditer(pattern, t)}
        t = re.sub(pattern, " ", t)
    return out


def made_up(reply: str, sources: list[str]) -> list[str]:
    """The numbers and times in a reply that are in none of its sources."""
    have = set().union(*map(numbers, sources))
    have |= {x[:-2] for x in have if x.endswith(("am", "pm"))}  # "5:42" is still that time
    return sorted(numbers(reply) - have)


# Words an assistant may add to a rider's: they change nothing about which bus or which stop is meant.
FREE = {"route": set("the bus line route rapidride or vs and any all every".split()),
        "stop": FILLER | set("ave st rd blvd dr pl hwy pkwy ct ln sq n s e w ne nw se sw sta ctr tc transit bay to toward towards heading".split())}


def unsaid(key: str, value, question: str) -> list[str]:
    """The words of a tool's argument that are nowhere in the question. "3rd Ave & Pike St" for "third and pike" is fine, "northbound" for nothing is not."""
    if key != "route" and says_place(question, str(value)):
        return []
    plain = lambda t: tokens(re.sub(r"[a-z]+", lambda m: WORDS.get(m[0], m[0]), t.lower()))
    said, number = plain(question), lambda w: w if key == "route" else re.sub(r"(?<=\d)(st|nd|rd|th)$", "", w)  # 45th is a street, not the 45
    going = {COMPASS[m[1][0]] for m in re.finditer(r"\b((?:north|south|east|west)(?:bound|(?= *(?:on|from|at|to|toward|along)\b| *[,.?!]| *$))|[nsew]b)\b", question.lower())}  # "going north on Aurora", not "to North Bend"
    if key == "toward" and all(w in COMPASS for w in plain(str(value))):  # a bare direction has to be one the rider gave: the "SE" of an address is none
        return [w for w in plain(str(value)) if COMPASS[w] not in going]
    same = lambda w, x: number(w) == number(x) or (min(len(w), len(x)) > 2 and not (w + x).isdigit() and (w.startswith(x) or x.startswith(w) or (len(w) > 4 and near1(w, x))))
    return [w for w in plain(str(value)) if w not in FREE.get(key, FREE["stop"]) and not (COMPASS[w] in going if re.fullmatch(r"\w+bound|[nsew]b", w) and w in COMPASS else any(same(w, x) for x in said))]


def from_the_rider(calls: list, question: str) -> list[tuple]:
    """[(call, the arguments to look up, or None, what to tell the model instead)]: only what the rider said, and one look for two buses at one stop."""
    out, first = [], {}
    sign = set(re.findall(r"\bstop (?:no\.? |number |# ?)?(\d{3,5})\b(?! ?(?:min|and\b|&))", question.lower()))
    for c in calls:
        args, no = {k: v for k, v in c["input"].items() if v not in (None, "", [])}, None
        if len(sign) == 1 and "stop" in args and not sign & set(re.findall(r"\d+", str(args["stop"]))):
            args["stop"] = min(sign)  # the number on the stop's sign beats any name
        for k in [k for k in args if k not in ("stop", "route", "day")]:
            if unsaid(k, args[k], question):
                del args[k]  # it can do without: the tool then tells about both directions, or about right now
        for k in ("stop", "route"):
            if k in args and (new := unsaid(k, args[k], question)):
                no = f'The rider never said "{" ".join(new)}". Call again with the {k} they named, in their own words.' + (" If they named no stop, use line_status." if k == "stop" else "")
        key = c["name"], " ".join(tokens(str(args.get("stop", ""))))
        if not no and c["name"] == "next_bus" and key in first:
            a = first[key]
            if str(args.get("route")) not in str(a.get("route")).split(" or "):
                a["route"] = f"{a.get('route')} or {args.get('route')}"
            if a.get("toward") != args.get("toward"):
                a.pop("toward", None)
            no = "Looked up together with the other bus: see that answer."
        elif not no:
            first[key] = args
        out.append((c, None if no else args, no))
    return out


# ---------------------------------------------------------------- the models
def ollama_up() -> bool:
    import httpx
    try:
        return httpx.get(f"{OLLAMA_URL}/api/version", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def pick_backend(asked: str) -> str:
    if asked != "auto":
        return asked
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return "claude"
    if ollama_up():
        return "local"
    raise SystemExit("No model to ask: set ANTHROPIC_API_KEY, or start Ollama (`ollama serve`, then `ollama pull qwen2.5:7b`).")


class ClaudeBackend:
    def __init__(self, tools: list[dict], system: str):
        import anthropic
        self.client, self.system, self.name = anthropic.AsyncAnthropic(), system, MODEL
        self.tools = [{"name": t["name"], "description": t["description"], "input_schema": t["schema"]} for t in tools]

    def start(self, question: str) -> list:
        return [{"role": "user", "content": question}]

    async def turn(self, messages: list) -> tuple[list, str, list[ToolCall]]:
        r = await self.client.messages.create(model=MODEL, max_tokens=4000, system=self.system, tools=self.tools, messages=messages, thinking={"type": "adaptive"})
        text = "".join(b.text for b in r.content if b.type == "text")
        calls = [ToolCall(id=b.id, name=b.name, input=b.input) for b in r.content if b.type == "tool_use"] if r.stop_reason == "tool_use" else []
        return messages + [{"role": "assistant", "content": r.content}], text, calls  # content goes back unchanged, thinking included

    def results(self, messages: list, done: list[tuple[ToolCall, str, bool]]) -> list:
        return messages + [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": c["id"], "content": out, "is_error": bad} for c, out, bad in done]}]


class LocalBackend:
    """Ollama's own tool calling. Free, and nothing leaves this machine but the tool calls."""

    def __init__(self, tools: list[dict], system: str, model: str | None = None):
        import httpx
        self.http, self.system, self.name = httpx.AsyncClient(base_url=OLLAMA_URL, timeout=900), system, model or LOCAL_MODEL
        self.tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["schema"]}} for t in tools]

    def start(self, question: str) -> list:
        return [{"role": "system", "content": self.system}, {"role": "user", "content": question}]

    async def turn(self, messages: list) -> tuple[list, str, list[ToolCall]]:
        r = await self.http.post("/api/chat", json={"model": self.name, "messages": messages, "tools": self.tools, "stream": False, "options": {"temperature": 0, "num_ctx": 8192}})
        if r.status_code == 404:
            raise SystemExit(f"Ollama has no model {self.name!r}: run `ollama pull {self.name}`")
        r.raise_for_status()
        m = r.json()["message"]
        calls = []
        for i, c in enumerate(m.get("tool_calls") or []):
            args = c["function"].get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            calls.append(ToolCall(id=c.get("id") or f"call_{i}", name=c["function"].get("name", ""), input=args))
        said = {"role": "assistant", "content": m.get("content") or "", **({"tool_calls": m["tool_calls"]} if calls else {})}
        return messages + [said], (m.get("content") or "").strip(), calls

    def results(self, messages: list, done: list[tuple[ToolCall, str, bool]]) -> list:
        return messages + [{"role": "tool", "tool_name": c["name"], "content": ("ERROR: " if bad else "") + out} for c, out, bad in done]


# ---------------------------------------------------------------- the graph
def graph(llm, use, question: str):
    """use(name, arguments) -> (text, is it an error). Returns the compiled LangGraph graph."""
    from langgraph.graph import END, StateGraph

    async def model(s: State) -> dict:
        messages, text, calls = await llm.turn(s["messages"])
        return {"messages": messages, "final": text, "calls": calls, "turns": s["turns"] + 1}

    async def tools(s: State) -> dict:
        done, seen = [], []
        for c, args, no in from_the_rider(s["calls"], question):
            out, bad = (no, not no.startswith("Looked")) if args is None else await use(c["name"], args)
            done.append((c, out, bad))
            seen += [out] * (args is not None)
        return {"messages": llm.results(s["messages"], done), "seen": s["seen"] + seen, "calls": []}

    async def check(s: State) -> dict:
        wrong = made_up(s["final"], [question, *s["seen"]])
        if not s["seen"] and not s["returned"]:  # it answered from memory
            say = "You have not looked anything up. If this is about a King County Metro bus, call a tool now. If not, say in one sentence that you can't help with it."
        elif wrong and not s["returned"]:
            say = f"No tool returned {', '.join(wrong)}. Answer again, using only what the tools returned."
        else:
            told = [a for x in s["seen"] if (a := answer_in(x))]
            return {"final": s["final"] if s["final"] and not wrong else told[-1] if told else LOST, "caught": s["caught"] + wrong, "calls": []}
        return {"messages": s["messages"] + [{"role": "user", "content": say}], "returned": True, "caught": wrong, "final": ""}

    g = StateGraph(State)
    for name, f in (("model", model), ("tools", tools), ("check", check)):
        g.add_node(name, f)
    g.set_entry_point("model")
    g.add_conditional_edges("model", lambda s: "tools" if s["calls"] and s["turns"] < MAX_TURNS else "check", {"tools": "tools", "check": "check"})
    g.add_edge("tools", "model")
    g.add_conditional_edges("check", lambda s: END if s["final"] else "model", {"model": "model", END: END})
    return g.compile()


def answer_in(result: str) -> str:
    """The finished sentence of a tool's result."""
    try:
        return json.loads(result).get("answer", "")
    except (ValueError, AttributeError):
        return ""


async def ask(question: str, url: str = URL, backend: str = "auto", model: str | None = None, seen=None) -> dict:
    """{reply, calls: [(tool, arguments, result, seconds)], returned: did the check send a reply back, caught: made-up numbers it stopped, seconds}."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    seen, kind, t0, log = seen or (lambda line: None), pick_backend(backend), time.perf_counter(), []
    async with streamable_http_client(url.rstrip("/") + "/mcp") as (r, w, _), ClientSession(r, w) as session:
        hello = await session.initialize()
        tools = [{"name": t.name, "description": t.description or "", "schema": t.inputSchema} for t in (await session.list_tools()).tools]
        system = SYSTEM.format(about=hello.instructions or "")
        llm = ClaudeBackend(tools, system) if kind == "claude" else LocalBackend(tools, system, model)
        seen(f"[{llm.name}, {url}]")

        async def use(name: str, args: dict) -> tuple[str, bool]:
            t = time.perf_counter()
            try:
                res = await session.call_tool(name, args)
                out, bad = "".join(getattr(c, "text", "") for c in res.content), bool(res.isError)
            except Exception as e:  # an unknown tool, or a site that cannot be reached: the model is told, the rider is not left without an answer
                out, bad = f"{type(e).__name__}: {e}", True
            log.append((name, args, out, round(time.perf_counter() - t, 3)))
            seen(f"  {name}({json.dumps(args)}) -> {answer_in(out) or out[:200]}")
            return out, bad
        s = await graph(llm, use, question).ainvoke({"messages": llm.start(question), "calls": [], "seen": [], "final": "", "turns": 0, "returned": False, "caught": []}, {"recursion_limit": 4 * MAX_TURNS})
    return {"reply": s["final"], "calls": log, "returned": s["returned"], "caught": s["caught"], "seconds": round(time.perf_counter() - t0, 2)}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question", nargs="+")
    ap.add_argument("--backend", choices=["auto", "claude", "local"], default="auto")
    ap.add_argument("--model", help=f"the Ollama model for --backend local ({LOCAL_MODEL})")
    ap.add_argument("--url", default=URL, help="another copy of the site")
    ap.add_argument("-v", "--verbose", action="store_true", help="show each tool call")
    a = ap.parse_args(argv)
    print(asyncio.run(ask(" ".join(a.question), a.url, a.backend, a.model, (lambda x: print(x, file=sys.stderr)) if a.verbose else None))["reply"])


if __name__ == "__main__":
    main()
