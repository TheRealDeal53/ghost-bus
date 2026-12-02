"""Rider Q&A agent: LangGraph orchestrates, an LLM reasons, MCP supplies the tools.

    graph:  model --(tool call)--> tools --> model --(answer)--> END

Two interchangeable model backends behind the same graph and MCP tools:

  claude  Claude through the official Anthropic SDK (effort, server-side refusal
          fallback). Assistant content is appended back unchanged so thinking
          blocks round-trip correctly. Needs ANTHROPIC_API_KEY.
  local   Any tool-calling model served by Ollama on this machine (default
          qwen2.5:7b). Free, no account, runs offline.

The tools node runs the calls against the Ghost Bus MCP server (stdio), which
queries the rider service / GhostDB.

  python -m ghostbus.agent "Why is my 7 late at 3rd & Pike?"           # auto backend
  python -m ghostbus.agent --backend local "any ghost trips on the 7?"
  python -m ghostbus.agent --offline "ghost trips today"                # no LLM at all

--backend auto (default) uses Claude when ANTHROPIC_API_KEY is set, otherwise
the local Ollama model. Needs the rider service running (ghostbus serve).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from typing import TypedDict

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

MODEL = "claude-opus-5-5"
LOCAL_MODEL = os.environ.get("GHOSTBUS_LOCAL_MODEL", "qwen2.5:7b")
OLLAMA_URL = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
if not OLLAMA_URL.startswith("http"):
    OLLAMA_URL = "http://" + OLLAMA_URL
LOCAL_TOOL_CHARS = 6000   # small context window: trim long tool results
MAX_TURNS = 12
SYSTEM = """You help Seattle-area bus riders understand whether their King County Metro bus is really coming and why it is late.
Use the tools to look things up; never guess arrival times. Route ids in the data are numeric GTFS ids; tool results
include human route names (like "7" or "E Line") - use those names with riders.
When a trip is flagged as a likely ghost, say clearly that the bus may not come and suggest the next real option.
When explaining a delay, name the most likely cause from the explanation tool (crash/blocked lane, congestion,
bunching, late start, missing trip) and the evidence in plain words. Keep answers short: a rider is standing at a stop."""


def _tool_text(result) -> str:
    return "".join(getattr(c, "text", "") for c in result.content)


class ToolCall(TypedDict):
    id: str
    name: str
    input: dict


class AgentState(TypedDict):
    messages: list
    final: str
    turns: int
    calls: list   # ToolCall requested by the last model turn


def _ollama_up() -> bool:
    import httpx
    try:
        return httpx.get(f"{OLLAMA_URL}/api/version", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def pick_backend(requested: str) -> str:
    if requested != "auto":
        return requested
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return "claude"
    if _ollama_up():
        return "local"
    raise SystemExit("No model available: set ANTHROPIC_API_KEY, or start Ollama "
                     "(`ollama serve` and `ollama pull qwen2.5:7b`), or use --offline.")


class ClaudeBackend:
    def __init__(self, tools: list[dict]):
        import anthropic
        self.client = anthropic.AsyncAnthropic()
        self.tools = [{"name": t["name"], "description": t["description"], "input_schema": t["schema"]} for t in tools]

    def start(self, question: str) -> list:
        return [{"role": "user", "content": question}]

    async def turn(self, messages: list) -> tuple[list, str, list[ToolCall]]:
        resp = await self.client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM,
            tools=self.tools,
            messages=messages,
            output_config={"effort": "medium"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        text = "".join(b.text for b in resp.content if b.type == "text")
        if resp.stop_reason == "refusal":
            text = text or "Sorry, I can't help with that request."
        calls = [ToolCall(id=b.id, name=b.name, input=b.input) for b in resp.content
                 if b.type == "tool_use"] if resp.stop_reason == "tool_use" else []
        return messages + [{"role": "assistant", "content": resp.content}], text, calls

    def results(self, messages: list, done: list[tuple[ToolCall, str, bool]]) -> list:
        # all results for one assistant turn go back in a single user message
        return messages + [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": c["id"], "content": out, "is_error": err} for c, out, err in done]}]


class LocalBackend:
    """Ollama /api/chat with native tool calling. Free and fully local."""

    def __init__(self, tools: list[dict], model: str = LOCAL_MODEL):
        import httpx
        self.http = httpx.AsyncClient(base_url=OLLAMA_URL, timeout=600)
        self.model = model
        self.tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                        "parameters": t["schema"]}} for t in tools]

    def start(self, question: str) -> list:
        return [{"role": "system", "content": SYSTEM + LOCAL_HINT}, {"role": "user", "content": question}]

    async def turn(self, messages: list) -> tuple[list, str, list[ToolCall]]:
        r = await self.http.post("/api/chat", json={
            "model": self.model, "messages": messages, "tools": self.tools, "stream": False,
            "options": {"temperature": 0, "num_ctx": 16384}})
        if r.status_code == 404:
            raise SystemExit(f"Ollama has no model {self.model!r}: run `ollama pull {self.model}`")
        r.raise_for_status()
        msg = r.json()["message"]
        calls = []
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function", {})
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            calls.append(ToolCall(id=tc.get("id") or f"call_{i}", name=fn.get("name", ""), input=args))
        out = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("tool_calls"):
            out["tool_calls"] = msg["tool_calls"]
        return messages + [out], (msg.get("content") or "").strip(), calls

    def results(self, messages: list, done: list[tuple[ToolCall, str, bool]]) -> list:
        trimmed = lambda s: s if len(s) <= LOCAL_TOOL_CHARS else s[:LOCAL_TOOL_CHARS] + " ...[truncated]"
        return messages + [{"role": "tool", "tool_name": c["name"], "content": ("ERROR: " if err else "") + trimmed(out)}
                           for c, out, err in done]


LOCAL_HINT = """
Call a tool whenever the question needs live data. To find a stop, call find_stop with the street names, then arrivals
with the stop_id it returns (if several stops share the name, use the first). Answer from tool results only. For arrivals, list the next three buses as
"route - N min - reason"; say if any is a likely ghost. For lists (ghost trips, late buses) include every item the tool
returned, grouped by route. Do not add facts that are not in the tool results."""


async def run_agent(question: str, verbose: bool = False, backend: str = "auto", model: str | None = None) -> str:
    from langgraph.graph import END, StateGraph

    backend = pick_backend(backend)
    params = StdioServerParameters(command=sys.executable, args=["-m", "ghostbus.mcp_server"], env=dict(os.environ))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            tools = [{"name": t.name, "description": t.description or "", "schema": t.inputSchema}
                     for t in (await session.list_tools()).tools]
            llm = ClaudeBackend(tools) if backend == "claude" else LocalBackend(tools, model or LOCAL_MODEL)
            if verbose:
                print(f"[backend: {backend}{'' if backend == 'claude' else ' / ' + llm.model}]", file=sys.stderr)

            async def model_node(state: AgentState) -> dict:
                msgs, text, calls = await llm.turn(state["messages"])
                return {"messages": msgs, "final": text, "turns": state["turns"] + 1, "calls": calls}

            async def tools_node(state: AgentState) -> dict:
                done = []
                for c in state["calls"]:
                    if verbose:
                        print(f"  -> {c['name']}({json.dumps(c['input'])})", file=sys.stderr)
                    try:
                        res = await session.call_tool(c["name"], c["input"])
                        done.append((c, _tool_text(res), bool(res.isError)))
                    except Exception as e:
                        done.append((c, f"error: {e}", True))
                return {"messages": llm.results(state["messages"], done), "calls": []}

            def route(state: AgentState) -> str:
                return "tools" if state["calls"] and state["turns"] < MAX_TURNS else END

            g = StateGraph(AgentState)
            g.add_node("model", model_node)
            g.add_node("tools", tools_node)
            g.set_entry_point("model")
            g.add_conditional_edges("model", route, {"tools": "tools", END: END})
            g.add_edge("tools", "model")
            out = await g.compile().ainvoke(
                {"messages": llm.start(question), "final": "", "turns": 0, "calls": []},
                {"recursion_limit": 2 * MAX_TURNS + 2})
            return out["final"]


async def run_offline(question: str) -> str:
    """Deterministic router over the same MCP tools (no LLM) for testing without credentials."""
    params = StdioServerParameters(command=sys.executable, args=["-m", "ghostbus.mcp_server"], env=dict(os.environ))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            q = question.lower()
            call = lambda name, **kw: s.call_tool(name, kw)
            if "ghost" in q:
                d = json.loads(_tool_text(await call("ghost_trips")))
                sm = d["summary"]
                lines = [f"{sm['ghosts']} ghost trips so far today across {sm['ghost_routes']} routes "
                         f"({sm['confirmed_ghosts']} confirmed, {sm['announced_cancellations']} announced cancellations)."]
                lines += [f"  route {g['route']}: trip {g['trip_id']}" for g in d["ghosts"][:10]]
                return "\n".join(lines)
            if "late" in q and not re.search(r"\b\d{6,}\b", q):
                rows = json.loads(_tool_text(await call("late_buses", min_delay_minutes=5)))
                return "\n".join(f"route {x['route']} bus {x['vehicle']}: {round(x['delay_s'] / 60)} min late" for x in rows[:10]) or "No buses over 5 min late."
            m = re.search(r"\b(\d{6,})\b", q)
            if m:
                d = json.loads(_tool_text(await call("explain_trip", trip_id=m.group(1))))
                return d.get("summary", json.dumps(d))
            stops = json.loads(_tool_text(await call("find_stop", query=question)))
            if not stops:
                return "No matching stop."
            d = json.loads(_tool_text(await call("arrivals", stop_id=stops[0]["stop_id"])))
            lines = [f"Arrivals at {d['stop']}:"]
            for a in d["arrivals"][:8]:
                tag = " (likely ghost)" if a["likely_ghost"] else ""
                lines.append(f"  {a['route']} to {a['headsign']}: {max(0, round(a['minutes']))} min{tag}"
                             + (f" - {a['why']}" if a.get("why") else ""))
            return "\n".join(lines)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question", nargs="+")
    ap.add_argument("--backend", choices=["auto", "claude", "local"], default="auto",
                    help="claude (needs ANTHROPIC_API_KEY) or local (free, Ollama); auto picks")
    ap.add_argument("--model", help=f"Ollama model for --backend local (default {LOCAL_MODEL})")
    ap.add_argument("--offline", action="store_true", help="no LLM: deterministic router over the MCP tools")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    q = " ".join(a.question)
    print(asyncio.run(run_offline(q) if a.offline else run_agent(q, a.verbose, a.backend, a.model)))


if __name__ == "__main__":
    main()
