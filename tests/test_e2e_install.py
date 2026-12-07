"""End to end, the way a Grok Bot would do it on a fresh box:

clean checkout -> ./install.sh -> sign in by pasting the (mock) Google link -> register the stdio
server (spawned here by the official MCP SDK client) -> list saunas -> caps block an over-limit
start -> start needs confirmation -> confirm -> reinstall/refresh is idempotent.

Only ever talks to the local MOCK Sunlighten subprocess.
"""
import asyncio
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time

import httpx
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from conftest import free_port, mock_env

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def clean_checkout(dst: str) -> None:
    """Exactly the files a `git clone` of this tree would have (tracked + new, minus ignored)."""
    files = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=REPO, check=True,
                           capture_output=True).stdout.decode().split("\0")
    for f in filter(None, files):
        if not os.path.exists(os.path.join(REPO, f)):
            continue                                              # deleted in the working tree
        os.makedirs(os.path.dirname(os.path.join(dst, f)), exist_ok=True)
        shutil.copy2(os.path.join(REPO, f), os.path.join(dst, f))


@pytest.fixture(scope="module")
def box(tmp_path_factory):
    root = tmp_path_factory.mktemp("box")
    checkout, home = str(root / "checkout"), str(root / "state")
    clean_checkout(checkout)
    assert not os.path.exists(os.path.join(checkout, ".venv"))
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SUNLIGHTEN_", "VIRTUAL_ENV", "PYTHONPATH"))}
    env |= mock_env(base, home) | {"SUNLIGHTEN_RL_CONTROL_PER_MIN": "20", "PYTHON": sys.executable if sys.version_info >= (3, 11) else "python3"}
    r = subprocess.run([os.path.join(checkout, "install.sh")], env=env, capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr
    assert "sunlighten-mcp" in r.stdout and 'args=["stdio"]' in r.stdout
    py = os.path.join(home, "venv", "bin", "python")
    mock = subprocess.Popen([py, "-m", "sunlighten_mcp.devmock", "--port", str(port)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(200):
        try:
            httpx.get(f"{base}/_mock/state", timeout=1)
            break
        except httpx.HTTPError:
            time.sleep(0.05)
    yield {"checkout": checkout, "home": home, "env": env, "base": base,
           "bin": os.path.join(home, "bin", "sunlighten-mcp")}
    subprocess.run([os.path.join(home, "bin", "sunlighten-mcp"), "stop"], env=env, capture_output=True)
    mock.terminate()
    mock.wait(10)


def run(box, *args, stdin=None, env=None):
    return subprocess.run([box["bin"], *args], input=stdin, env=env or box["env"], capture_output=True, text=True, timeout=600)


def mock_commands(box):
    return httpx.get(f"{box['base']}/_mock/state").json()["commands"]


def test_1_sign_in_by_pasting_google_link(box):
    assert json.loads(run(box, "status", "--json").stdout)["account"]["signed_in"] is False
    page = httpx.get(f"{box['base']}/auth/google", params={"email": "alice@example.com"}).text
    link = re.search(r"sunlighten://[^<\s]+", page).group(0)
    r = run(box, "sign-in", "--google", stdin=link + "\n")
    assert r.returncode == 0, r.stderr
    token = re.search(r"token=([^&]+)", link).group(1)
    assert token not in r.stdout + r.stderr and "alice@example.com" in r.stdout
    creds = os.path.join(box["home"], "credentials.json")
    assert stat.S_IMODE(os.stat(creds).st_mode) == 0o600
    assert not os.path.abspath(creds).startswith(box["checkout"])
    assert not [p for p, _d, fs in os.walk(box["checkout"]) if "credentials.json" in fs]
    st = json.loads(run(box, "status", "--json").stdout)
    assert st["account"]["signed_in"] and st["account"]["email"] == "alice@example.com"
    assert st["credentials_file_mode"] == "0o600" and token not in json.dumps(st)
    bad = run(box, "sign-in", "--google", stdin="sunlighten://login?registered=false\n")
    assert bad.returncode != 0 and json.loads(run(box, "status", "--json").stdout)["account"]["signed_in"]


def test_1b_sign_in_via_env_var(box):
    """Preferred path: the pasted link arrives in SUNLIGHTEN_REDIRECT_URL, not on stdin or argv."""
    assert run(box, "sign-out").returncode == 0
    assert json.loads(run(box, "status", "--json").stdout)["account"]["signed_in"] is False
    page = httpx.get(f"{box['base']}/auth/google", params={"email": "alice@example.com"}).text
    link = re.search(r"sunlighten://[^<\s]+", page).group(0)
    token = re.search(r"token=([^&]+)", link).group(1)
    env = dict(box["env"]) | {"SUNLIGHTEN_REDIRECT_URL": link}
    r = run(box, "sign-in", "--google", stdin="", env=env)
    assert r.returncode == 0, r.stderr
    assert "signed in as alice@example.com (google)" in r.stdout
    assert token not in r.stdout + r.stderr and link not in r.stdout + r.stderr
    st = json.loads(run(box, "status", "--json").stdout)
    assert st["account"]["signed_in"] and st["account"]["email"] == "alice@example.com"
    # a leftover env var on a later command must not leak into status output either
    stxt = run(box, "status", env=env).stdout + run(box, "status", env=env).stderr
    assert token not in stxt and link not in stxt


def test_2_read_only_cli_listing(box):
    r = run(box, "saunas")
    assert r.returncode == 0 and "Alice Garage Sauna" in r.stdout
    assert mock_commands(box) == []



async def test_3_stdio_connector_caps_and_confirmation(box):
    params = StdioServerParameters(command=box["bin"], args=["stdio"], env=box["env"])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        init = await s.initialize()
        assert init.server_info.name == "sunlighten-mcp"
        names = {t.name for t in (await s.list_tools()).tools}
        assert {"account_status", "list_saunas", "start_session", "confirm_action", "stop_session"} <= names

        res = await s.call_tool("account_status", {})
        acct = json.loads(res.content[0].text)
        assert acct["account"]["email"] == "alice@example.com" and acct["safety_caps"] == {"max_temp_f": 167, "max_duration_min": 360, "max_preheat_min": 60, "start_and_heat_need_confirmation": True}
        saunas = json.loads((await s.call_tool("list_saunas", {})).content[0].text)["saunas"]
        assert [x["name"] for x in saunas] == ["Alice Garage Sauna"] and saunas[0]["status"] == "online"

        for args in ({"temp_f": 168, "minutes": 20}, {"temp_f": 170, "minutes": 20},
                     {"temp_f": 120, "minutes": 361}, {"program": "relax", "preheat_min": 61}):
            res = await s.call_tool("start_session", {"sauna": "Alice Garage Sauna", **args})
            assert res.is_error and "cap" in res.content[0].text, args
        assert mock_commands(box) == []

        res = await s.call_tool("start_session", {"sauna": "Alice Garage Sauna", "minutes": 20, "temp_f": 130})
        pend = json.loads(res.content[0].text)
        assert not res.is_error and pend["status"] == "confirmation_required"
        await asyncio.sleep(0.3)
        assert mock_commands(box) == []                            # nothing reached the sauna yet

        res = await s.call_tool("confirm_action", {"confirmation_id": pend["confirmation_id"]})
        assert not res.is_error and json.loads(res.content[0].text)["sauna"]["session"] == "running"
        for _ in range(100):
            if mock_commands(box):
                break
            await asyncio.sleep(0.05)
        assert [c["cmd"] for c in mock_commands(box)] == ["set_startProgram"]
        res = await s.call_tool("confirm_action", {"confirmation_id": pend["confirmation_id"]})
        assert res.is_error
        assert not (await s.call_tool("stop_session", {"sauna": "Alice Garage Sauna"})).is_error


def test_4_reinstall_is_idempotent_and_keeps_sign_in(box):
    creds = os.path.join(box["home"], "credentials.json")
    before = (open(creds).read(), os.stat(creds).st_mtime_ns)
    r = subprocess.run([os.path.join(box["checkout"], "install.sh")], env=box["env"], capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr
    assert (open(creds).read(), os.stat(creds).st_mtime_ns) == before
    assert json.loads(run(box, "status", "--json").stdout)["account"]["signed_in"]
    d = run(box, "doctor")
    assert d.returncode == 0 and "signed in" in d.stdout.lower(), d.stdout + d.stderr
    a = run(box, "audit", "--limit", "100")
    tok = json.load(open(creds))["token"]
    assert a.returncode == 0 and "signed_in" in a.stdout and tok not in a.stdout


def test_5_launcher_self_heals_after_venv_wiped(box):
    shutil.rmtree(os.path.join(box["home"], "venv"))
    r = run(box, "saunas")
    assert r.returncode == 0 and "Alice Garage Sauna" in r.stdout, r.stderr


def test_6_http_start_restart_stop_idempotent(box):
    env = box["env"] | {"SUNLIGHTEN_MCP_PORT": str(free_port())}
    a = run(box, "start", env=env)
    assert a.returncode == 0 and "started" in a.stdout, a.stdout + a.stderr
    b = run(box, "start", env=env)
    assert b.returncode == 0 and "already running" in b.stdout
    c = run(box, "restart", env=env)
    assert c.returncode == 0 and "started" in c.stdout
    port = env["SUNLIGHTEN_MCP_PORT"]
    j = httpx.post(f"http://127.0.0.1:{port}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                         "params": {"name": "list_saunas", "arguments": {}}}).json()
    assert "Alice Garage Sauna" in j["result"]["content"][0]["text"]
    assert run(box, "stop", env=env).returncode == 0
    assert "not running" in run(box, "stop", env=env).stdout
