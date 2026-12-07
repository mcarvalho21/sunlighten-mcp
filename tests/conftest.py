import asyncio
import os
import socket
from contextlib import asynccontextmanager

import pytest
import uvicorn

from sunlighten_mcp.config import Settings
from sunlighten_mcp.devmock import MockSunlighten

ALICE, BOB, CAROL = "alice@example.com", "bob@example.com", "carol@example.com"
BOB_PW = "bob-test-pw"


@pytest.fixture(autouse=True)
def _never_real_sunlighten(monkeypatch):
    """Belt and braces: any code path that reads the environment gets an unroutable upstream."""
    for k, v in {"SUNLIGHTEN_AUTH_URL": "http://127.0.0.1:9/auth", "SUNLIGHTEN_API_URL": "http://127.0.0.1:9/api",
                 "SUNLIGHTEN_GQL_URL": "http://127.0.0.1:9/gql", "SUNLIGHTEN_MQTT_URL": "ws://127.0.0.1:9/mqtt"}.items():
        monkeypatch.setenv(k, v)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@asynccontextmanager
async def serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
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
    m.add_account(ALICE, "uid-alice", None, {"SL-ALICE-0001": "Alice Sauna", "SL-ALICE-0002": "Alice Cabin"},
                  [{"id": "cp-a", "name": "Alice Evening", "duration_in_min": 35, "temp": 57, "segments": {"h": 1}},
                   {"id": "cp-hot", "name": "Too Hot", "duration_in_min": 30, "temp": 75},
                   {"id": "cp-max", "name": "Max @ 240min", "duration_in_min": 240, "temp": 75}])
    m.add_account(BOB, "uid-bob", BOB_PW, {"SL-BOB-0002": "Bob Sauna"})
    m.add_account(CAROL, "uid-carol", "carol-pw", {"SL-CAROL-0003": "Carol Sauna"})
    return m


def mock_settings(mock_base: str, home: str, **kw) -> Settings:
    port = mock_base.rsplit(":", 1)[1]
    return Settings(home=home, auth_url=f"{mock_base}/auth", api_url=f"{mock_base}/api", gql_url=f"{mock_base}/gql/v1/graphql",
                    mqtt_url=f"ws://127.0.0.1:{port}/mqtt", mqtt_probe_wait_sec=2.0, rl_tool_per_min=500,
                    rl_control_per_min=500, **kw)


def mock_env(mock_base: str, home: str) -> dict:
    port = mock_base.rsplit(":", 1)[1]
    return {"SUNLIGHTEN_MCP_HOME": home, "SUNLIGHTEN_AUTH_URL": f"{mock_base}/auth", "SUNLIGHTEN_API_URL": f"{mock_base}/api",
            "SUNLIGHTEN_GQL_URL": f"{mock_base}/gql/v1/graphql", "SUNLIGHTEN_MQTT_URL": f"ws://127.0.0.1:{port}/mqtt"}


class Env:
    def __init__(self, mock, base, home):
        self.mock, self.base, self.home = mock, base, home

    def cfg(self, **kw) -> Settings:
        return mock_settings(self.base, self.home, **kw)


@pytest.fixture
async def env(tmp_path):
    mock = make_mock()
    port = free_port()
    home = str(tmp_path / "state")
    async with serve(mock.app(), port):
        yield Env(mock, f"http://127.0.0.1:{port}", home)
    os.environ.pop("SUNLIGHTEN_MCP_HOME", None)
