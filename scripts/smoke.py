"""Smoke test against a RUNNING dev stack (scripts/dev.sh): the official MCP SDK client does
OAuth (DCR + PKCE + consent/link) as alice@example.com via the MOCK Google redirect, then
lists saunas and runs a confirm-gated start + stop on the MOCK sauna.

  python scripts/smoke.py http://localhost:8080 http://127.0.0.1:9900
"""
import asyncio
import json
import re
import sys
from urllib.parse import parse_qs, urlparse

import httpx
import httpx2
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

BASE, MOCK = (sys.argv[1:3] + ["http://localhost:8080", "http://127.0.0.1:9900"][len(sys.argv[1:3]):])


class Mem:
    t = c = None
    async def get_tokens(self): return self.t
    async def set_tokens(self, t): self.t = t
    async def get_client_info(self): return self.c
    async def set_client_info(self, c): self.c = c


async def main():
    res = {}
    async with httpx.AsyncClient() as h:
        page = (await h.get(f"{MOCK}/auth/google?email=alice@example.com")).text
        link = re.search(r"(sunlighten://[^<]+)", page).group(1)

    async def redirect(url):
        async with httpx.AsyncClient(follow_redirects=False) as b:
            p = (await b.get(url)).text
            f = {k: re.search(rf"name='{k}' value='([^']+)'", p).group(1) for k in ("request_id", "csrf")}
            r = await b.post(f"{BASE}/authorize", data=f | {"method": "google", "pasted": link, "decision": "approve"})
            q = parse_qs(urlparse(r.headers["location"]).query)
            res["r"] = AuthorizationCodeResult(code=q["code"][0], state=q["state"][0], iss=q["iss"][0])

    async def callback():
        return res["r"]

    auth = OAuthClientProvider(f"{BASE}/mcp", OAuthClientMetadata(client_name="smoke", redirect_uris=["http://127.0.0.1:7/cb"],
                               token_endpoint_auth_method="none"), Mem(), redirect, callback)
    async with httpx2.AsyncClient(auth=auth, timeout=30) as hc, streamable_http_client(f"{BASE}/mcp", http_client=hc) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        out = lambda x: json.loads(x.content[0].text) if not x.is_error else x.content[0].text
        print("list_saunas:", out(await s.call_tool("list_saunas", {}))["saunas"][0]["name"])
        p = out(await s.call_tool("start_session", {"sauna": "Alice Garage Sauna", "minutes": 15, "temp_f": 125}))
        print("pending:", p["summary"])
        print("confirm:", out(await s.call_tool("confirm_action", {"confirmation_id": p["confirmation_id"]}))["sauna"]["session"])
        print("stop:", out(await s.call_tool("stop_session", {"sauna": "Alice Garage Sauna"}))["sauna"]["session"])
    print("SMOKE OK")


asyncio.run(main())
