import asyncio
import re
import socket
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import uvicorn

from sunlighten_hosted.app import App
from sunlighten_hosted.config import Settings
from sunlighten_hosted.devmock import MockSunlighten
from sunlighten_hosted.kms import LocalKms
from sunlighten_hosted.store import Store

ALICE, BOB, CAROL, MALLORY = "alice@example.com", "bob@example.com", "carol@example.com", "mallory@example.com"
BOB_PW = "bob-test-pw"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@asynccontextmanager
async def serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on", ws="websockets-sansio"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
        if task.done():
            task.result()
    try:
        yield
    finally:
        server.should_exit = True
        await task


def make_mock() -> MockSunlighten:
    m = MockSunlighten()
    m.add_account(ALICE, "uid-alice", None, {"SL-ALICE-0001": "Alice Sauna"},
                  [{"id": "cp-a", "name": "Alice Evening", "duration_in_min": 35, "temp": 57, "segments": {"h": 1}},
                   {"id": "cp-hot", "name": "Too Hot", "duration_in_min": 30, "temp": 75}])
    m.add_account(BOB, "uid-bob", BOB_PW, {"SL-BOB-0002": "Bob Sauna"})
    m.add_account(CAROL, "uid-carol", None, {"SL-CAROL-0003": "Carol Sauna"})      # real Sunlighten user, NOT invited
    m.add_account(MALLORY, "uid-mallory", "mallory-pw", {"SL-MAL-0004": "Mallory Sauna"})  # invited attacker
    return m


class Env:
    def __init__(self, mock, app: App, base: str, mock_base: str, tmp_path):
        self.mock, self.app, self.base, self.mock_base, self.tmp_path = mock, app, base, mock_base, tmp_path
        self.store = app.store

    def http(self, **kw) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.base, follow_redirects=False, timeout=20, **kw)

    async def register(self, c: httpx.AsyncClient, redirect="http://127.0.0.1:5555/callback") -> str:
        r = await c.post("/register", json={"redirect_uris": [redirect], "client_name": "Test Client",
                                            "token_endpoint_auth_method": "none"})
        assert r.status_code == 201, r.text
        return r.json()["client_id"]

    @staticmethod
    def form_fields(html: str) -> dict:
        return {"request_id": re.search(r"name='request_id' value='([^']+)'", html).group(1),
                "csrf": re.search(r"name='csrf' value='([^']+)'", html).group(1)}

    async def browser_approve(self, c: httpx.AsyncClient, authorize_url: str, **fields) -> httpx.Response:
        """Act as the human in a browser: open the consent page and submit the link form."""
        r = await c.get(authorize_url)
        assert r.status_code == 200, r.text
        return await c.post("/authorize", data=self.form_fields(r.text) | {"decision": "approve"} | fields)

    async def oauth_tokens(self, c: httpx.AsyncClient, **fields) -> dict:
        """Full manual auth-code + PKCE flow. Returns the token response."""
        import base64
        import hashlib
        import secrets
        cid = await self.register(c)
        verifier = secrets.token_urlsafe(48)
        chal = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        url = (f"/authorize?response_type=code&client_id={cid}&redirect_uri=http://127.0.0.1:5555/callback"
               f"&code_challenge={chal}&code_challenge_method=S256&state=st1&resource={self.base}/mcp&scope=sauna")
        r = await self.browser_approve(c, url, **fields)
        assert r.status_code == 303, r.text
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert q["state"] == ["st1"] and q["iss"] == [self.base]
        t = await c.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0], "client_id": cid,
                                         "redirect_uri": "http://127.0.0.1:5555/callback", "code_verifier": verifier,
                                         "resource": f"{self.base}/mcp"})
        assert t.status_code == 200, t.text
        return t.json() | {"client_id": cid}


@pytest.fixture
async def env(tmp_path):
    mock = make_mock()
    mport, aport = free_port(), free_port()
    mb, base = f"http://127.0.0.1:{mport}", f"http://127.0.0.1:{aport}"
    cfg = Settings(base_url=base, sunlighten_auth_url=f"{mb}/auth", sunlighten_api_url=f"{mb}/api",
                   sunlighten_gql_url=f"{mb}/gql/v1/graphql", sunlighten_mqtt_url=f"ws://127.0.0.1:{mport}/mqtt",
                   data_dir=str(tmp_path), mqtt_probe_wait_sec=2.0, rl_tool_per_min=200, rl_control_per_min=100,
                   rl_auth_per_min=200)
    kms = LocalKms({"k1": b"\x01" * 32}, "k1")
    app = App(cfg, kms=kms, store=Store(cfg.db_path))
    for e in (ALICE, BOB, MALLORY):
        app.store.invite(e)
    async with serve(mock.app(), mport), serve(app.starlette(), aport):
        yield Env(mock, app, base, mb, tmp_path)
