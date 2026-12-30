"""The site's tools over stdio, for AI assistants that start a local program instead of opening a web address.

  python -m ghostbus.mcp_server            # GHOSTBUS_URL picks another copy of the site

Assistants that take an address need none of this: https://ghost-bus-one.vercel.app/mcp. Both offer the same three tools (helper.py).
"""
from __future__ import annotations

import asyncio

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .agent import URL


def bridge(site: ClientSession, about: str | None) -> Server:
    """A server that passes every question on to the site."""
    server = Server("ghost-bus", instructions=about)

    @server.list_tools()
    async def tools():
        return (await site.list_tools()).tools

    @server.call_tool(validate_input=False)  # the site checks, and says in words what to change
    async def call(name: str, arguments: dict):
        return await site.call_tool(name, arguments)
    return server


async def serve() -> None:
    async with streamable_http_client(URL.rstrip("/") + "/mcp") as (r, w, _), ClientSession(r, w) as site:
        server = bridge(site, (await site.initialize()).instructions)
        async with stdio_server() as (a, b):
            await server.run(a, b, server.create_initialization_options())


def main() -> None:
    asyncio.run(serve())


if __name__ == "__main__":
    main()
