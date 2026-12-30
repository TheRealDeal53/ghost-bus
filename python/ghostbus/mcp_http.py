"""The Model Context Protocol over plain HTTP, so that any AI assistant can use the site's tools.

One POST in, one JSON answer out, nothing kept between requests: it runs on serverless functions as it is. It speaks the current
revision, 2026-07-28, in which every request says which version it speaks, and the two before it, which begin with a handshake.
Written out here because the official package would triple what the function loads. test_helper.py talks to it with the official
client and checks every answer against the official types.

  https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http
"""
from __future__ import annotations

import base64
import json

NOW, OLD = "2026-07-28", ("2025-11-25", "2025-06-18")
META = "io.modelcontextprotocol/"
BAD_JSON, BAD_REQUEST, NO_METHOD, BAD_PARAMS, HEADERS_DIFFER, BAD_VERSION = -32700, -32600, -32601, -32602, -32020, -32022
MAX_BYTES = 20_000


def plain(v: str | None) -> str | None:
    """A header's value; names outside plain ASCII come base64-encoded."""
    if v and v.startswith("=?base64?") and v.endswith("?="):
        try:
            return base64.b64decode(v[9:-2], validate=True).decode()
        except ValueError:
            return None
    return v


def answer(raw: bytes, headers, tools: list[dict], call, server: dict, about: str) -> tuple[int, dict | None]:
    """(HTTP status, body) for one POST. headers: anything with .get, names in lower case.
    call(name, arguments) -> (text for the model, whether it says what the model should put right)."""
    fail = lambda http, code, text, i=None, **data: (http, {"jsonrpc": "2.0", "id": i, "error": {"code": code, "message": text, **({"data": data} if data else {})}})
    try:
        m = json.loads(raw)
    except ValueError:
        return fail(400, BAD_JSON, "The body is not JSON.")
    if not isinstance(m, dict) or m.get("jsonrpc") != "2.0" or not isinstance(m.get("method"), str):
        return fail(400, BAD_REQUEST, "Send one JSON-RPC 2.0 request.")
    i, method, params = m.get("id"), m["method"], m.get("params")
    params = {} if params is None else params
    if not isinstance(params, dict) or not isinstance(params.get("_meta", {}), dict):
        return fail(400, BAD_PARAMS, "params is an object.", i)
    if "id" not in m:
        return 202, None  # a notification
    if not isinstance(i, (str, int)) or isinstance(i, bool):
        return fail(400, BAD_REQUEST, "id is a string or a whole number.")
    meta, said = params.get("_meta", {}), headers.get("mcp-protocol-version")
    version = meta.get(META + "protocolVersion")
    new = version is not None or said == NOW or method == "server/discover"
    if new:
        if version is None or not isinstance(meta.get(META + "clientCapabilities"), dict):
            return fail(400, BAD_PARAMS, f"_meta must carry {META}protocolVersion and {META}clientCapabilities.", i)
        if version != NOW:
            return fail(400, BAD_VERSION, "Unsupported protocol version", i, supported=[NOW, *OLD], requested=version)
        for name, sent, body in (("MCP-Protocol-Version", said, version), ("Mcp-Method", headers.get("mcp-method"), method),
                                 *((("Mcp-Name", plain(headers.get("mcp-name")), params.get("name")),) if method == "tools/call" else ())):
            if sent != body:
                return fail(400, HEADERS_DIFFER, f"Header mismatch: {name} is {sent!r}, the body says {body!r}", i)
    elif said is not None and said not in OLD and method != "initialize":
        return fail(400, BAD_VERSION, "Unsupported protocol version", i, supported=[NOW, *OLD], requested=said)

    def ok(result: dict, keep_ms: int | None = None):
        if new:
            result = {"resultType": "complete", **result, "_meta": {META + "serverInfo": server}, **({"ttlMs": keep_ms, "cacheScope": "public"} if keep_ms is not None else {})}
        return 200, {"jsonrpc": "2.0", "id": i, "result": result}
    if method == "server/discover":
        return ok({"supportedVersions": [NOW, *OLD], "capabilities": {"tools": {}}, "instructions": about}, 3_600_000)
    if method == "initialize" and not new:
        want = params.get("protocolVersion")
        return ok({"protocolVersion": want if want in OLD else OLD[0], "capabilities": {"tools": {}}, "serverInfo": server, "instructions": about})
    if method == "ping" and not new:
        return ok({})
    if method == "tools/list":
        return ok({"tools": tools}, 3_600_000)
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments")
        if not isinstance(name, str) or not isinstance(args if args is not None else {}, dict):
            return fail(200 if not new else 400, BAD_PARAMS, "tools/call takes a name and an object of arguments.", i)
        if name not in {t["name"] for t in tools}:
            return fail(200 if not new else 400, BAD_PARAMS, f"Unknown tool: {name}", i)
        text, bad = call(name, args or {})
        return ok({"content": [{"type": "text", "text": text}], "isError": bad})
    return fail(404 if new else 200, NO_METHOD, f"Method not found: {method}", i)
