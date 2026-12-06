"""Localhost Streamable HTTP transport, driven by the official MCP SDK client."""
import json

import httpx
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from conftest import ALICE, free_port, serve
from sunlighten_mcp.cli import do_sign_in
from sunlighten_mcp.server import http_app


async def test_http_transport_with_sdk_client_and_guards(env):
    port = free_port()
    cfg = env.cfg(http_port=port)
    await do_sign_in(cfg, google_text=env.mock.google_redirect(ALICE))
    async with serve(http_app(cfg, token="local-test-token"), port):
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient() as c:
            assert (await c.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})).status_code == 401
            h = {"Authorization": "Bearer local-test-token"}
            assert (await c.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=h | {"Origin": "https://evil.example"})).status_code == 403
            assert (await c.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=h)).json()["result"] == {}
            assert (await c.get(f"http://127.0.0.1:{port}/health")).json()["ok"] is True
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer local-test-token"}, timeout=30) as hc:
            async with streamable_http_client(url, http_client=hc) as (r, w), ClientSession(r, w) as s:
                await s.initialize()
                res = await s.call_tool("list_saunas", {})
                assert not res.is_error and len(json.loads(res.content[0].text)["saunas"]) == 2
                res = await s.call_tool("start_session", {"sauna": "Alice Sauna", "minutes": 10, "temp_f": 200})
                assert res.is_error
