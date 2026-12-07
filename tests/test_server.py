"""In-process tests of the single-user server against the MOCK Sunlighten (REST, GraphQL, MQTT)."""
import asyncio
import json
import os
import stat

import pytest

from conftest import ALICE, BOB, BOB_PW, CAROL
from sunlighten_mcp.cli import do_sign_in, list_saunas_readonly
from sunlighten_mcp.linking import LinkError
from sunlighten_mcp.server import Dispatcher
from sunlighten_mcp.state import Credentials


async def tool(d, name, **args):
    r = await d.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    res = r["result"]
    txt = res["content"][0]["text"]
    return (txt if res["isError"] else json.loads(txt)), res["isError"]


async def wait_cmds(mock, n, timeout=3.0):
    for _ in range(int(timeout / 0.02)):
        if len(mock.commands) >= n:
            return mock.commands
        await asyncio.sleep(0.02)
    raise AssertionError(f"mock received {len(mock.commands)} commands, wanted {n}")


@pytest.fixture
async def alice(env):
    cfg = env.cfg()
    await do_sign_in(cfg, google_text=env.mock.google_redirect(ALICE))
    d = Dispatcher(cfg)
    yield d
    await d.close()


async def test_sign_in_google_writes_private_creds_outside_repo(env):
    cfg = env.cfg()
    r = await do_sign_in(cfg, google_text=env.mock.google_redirect(ALICE))
    assert r == {"signed_in": True, "email": ALICE, "method": "google", "remembers_password": False}
    st = os.stat(cfg.creds_path)
    assert stat.S_IMODE(st.st_mode) == 0o600 and stat.S_IMODE(os.stat(cfg.home).st_mode) == 0o700
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert not os.path.abspath(cfg.creds_path).startswith(repo)
    assert Credentials(cfg.creds_path).load()["token"]


async def test_sign_in_rejects_bad_input(env):
    cfg = env.cfg()
    for bad in ("", "hello", "sunlighten://login?registered=false"):
        with pytest.raises(LinkError):
            await do_sign_in(cfg, google_text=bad)
    tok = env.mock.mint(ALICE)
    with pytest.raises(LinkError):                              # tampered signature
        await do_sign_in(cfg, google_text=tok[:-4] + "AAAA")
    # URL email is untrusted; identity comes from the API (token), like the daemon
    r = await do_sign_in(cfg, google_text=f"sunlighten://login?token={tok}&emailId={BOB}")
    assert r["email"] == ALICE
    Credentials(cfg.creds_path).clear()
    with pytest.raises(LinkError):
        await do_sign_in(cfg, email=BOB, password="wrong")
    assert Credentials(cfg.creds_path).load() is None
    # identity comes from the signed token, never from editable URL params
    r = await do_sign_in(cfg, google_text=f"sunlighten://login?token={env.mock.mint(CAROL)}&uuid=uid-alice")
    assert r["email"] == CAROL and Credentials(cfg.creds_path).load()["user_id"] == "uid-carol"
    Credentials(cfg.creds_path).clear()
    with pytest.raises(LinkError):                              # Google-only account via password
        await do_sign_in(cfg, email=ALICE, password="x")
    assert Credentials(cfg.creds_path).load() is None


async def test_not_signed_in_gives_actionable_message(env):
    d = Dispatcher(env.cfg())
    msg, err = await tool(d, "list_saunas")
    assert err and "sunlighten-mcp sign-in" in msg
    out, err = await tool(d, "account_status")
    assert not err and out["account"] == {"signed_in": False}
    await d.close()


async def test_list_status_and_programs(alice, env):
    out, err = await tool(alice, "list_saunas")
    assert not err and [s["name"] for s in out["saunas"]] == ["Alice Sauna", "Alice Cabin"]
    assert all(s["status"] == "online" and s["session"] == "idle" for s in out["saunas"])
    out, err = await tool(alice, "get_status", sauna="alice c")
    assert not err and out["sauna"]["name"] == "Alice Cabin"
    msg, err = await tool(alice, "get_status", sauna="Bob Sauna")
    assert err and "not on your account" in msg
    progs, err = await tool(alice, "list_programs")
    assert not err and {p["key"] for p in progs["presets"]} >= {"quick", "relax"}
    customs = {c["name"]: c for c in progs["custom_programs"]}
    assert customs["Too Hot"]["allowed_by_caps"] is True and customs["Too Hot"]["temp_f"] == 167
    mx = customs["Max @ 240min"]
    assert mx["allowed_by_caps"] is True and mx["temp_f"] == 167 and mx["minutes"] == 240
    assert env.mock.commands == []                               # reads never control


async def test_confirmation_required_and_executes(alice, env):
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", minutes=25, temp_f=135)
    assert not err and pend["status"] == "confirmation_required" and "25 min at 135°F" in pend["summary"]
    assert env.mock.commands == []
    done, err = await tool(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
    assert not err and done["sauna"]["session"] == "running"
    c = (await wait_cmds(env.mock, 1))[-1]
    assert (c["sauna_id"], c["cmd"], c["state"]["SetTemperature"]) == ("slalice0001", "set_startProgram", 57)
    msg, err = await tool(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
    assert err and "already used" in msg
    for name, kw in (("set_temperature", {"temp_f": 120}), ("skip_preheat", {})):
        n = len(env.mock.commands)
        pend, err = await tool(alice, name, sauna="Alice Sauna", **kw)
        assert not err and pend["status"] == "confirmation_required" and len(env.mock.commands) == n
    out, err = await tool(alice, "stop_session", sauna="Alice Sauna")         # no confirmation
    assert not err and out["sauna"]["session"] == "idle"
    assert (await wait_cmds(env.mock, 2))[-1]["cmd"] == "set_stopProgram"
    out, err = await tool(alice, "set_lights", sauna="Alice Cabin", interior=4, exterior=True)
    assert not err and out["sauna"]["interior_light"] == 4


async def test_safety_caps(alice, env):
    for kw in ({"minutes": 20, "temp_f": 168}, {"minutes": 20, "temp_f": 170},
               {"minutes": 361, "temp_f": 120}, {"program": "relax", "preheat_min": 61}):
        msg, err = await tool(alice, "start_session", sauna="Alice Sauna", **kw)
        assert err and "cap" in msg, (kw, msg)
        assert env.mock.commands == []
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", minutes=360, temp_f=167)
    assert not err and "167°F" in pend["summary"] and "360 min" in pend["summary"]
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", program="relax", preheat_min=60)
    assert not err and "60 min preheat" in pend["summary"]
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", program="Max @ 240min")
    assert not err and "167°F" in pend["summary"] and "240 min" in pend["summary"]
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", minutes=60, temp_f=150)
    assert not err
    alice.cfg.max_duration_min = 30                              # tightened before confirm
    msg, err = await tool(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
    assert err and "cap" in msg and env.mock.commands == []


async def test_confirmation_expiry_and_offline(alice, env):
    pend, _ = await tool(alice, "start_session", sauna="Alice Sauna", minutes=10, temp_f=120)
    alice.db._x("UPDATE confirmations SET expires_at=0")
    msg, err = await tool(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
    assert err and "expired" in msg
    env.mock.saunas["slalice0002"].online = False
    await alice.session._drop_mqtt()
    alice.cfg.mqtt_probe_wait_sec = 0.3
    out, _ = await tool(alice, "list_saunas")
    assert {s["name"]: s["status"] for s in out["saunas"]} == {"Alice Sauna": "online", "Alice Cabin": "offline"}
    pend, _ = await tool(alice, "start_session", sauna="Alice Cabin", minutes=10, temp_f=120)
    msg, err = await tool(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
    assert err and "offline" in msg and env.mock.commands == []


async def test_mqtt_on_demand_and_idle_close(alice, env):
    out, _ = await tool(alice, "account_status")
    assert out["cloud_connection"] == "disconnected" and env.mock.connections == {}
    await tool(alice, "list_saunas")
    await tool(alice, "get_status")
    assert len(env.mock.connections) == 1 and env.mock.connect_count == 1
    alice.cfg.mqtt_idle_sec = 0
    await alice.session.reap_once()
    await asyncio.sleep(0.2)
    assert env.mock.connections == {}
    await tool(alice, "list_saunas")
    assert env.mock.connect_count == 2


async def test_upstream_expiry_relink_and_hot_reload(alice, env):
    await tool(alice, "list_saunas")
    env.mock.expire_tokens(ALICE)
    alice.session.account_loaded = 0
    await alice.session._drop_mqtt()
    await asyncio.sleep(0.01)
    msg, err = await tool(alice, "list_saunas")
    assert err and "sunlighten-mcp sign-in" in msg and "expired" in msg
    assert Credentials(alice.cfg.creds_path).load()["status"] == "needs_relink"
    out, _ = await tool(alice, "account_status")
    assert out["account"]["status"] == "needs_relink"
    # the user re-signs in from the CLI; the running server picks it up without a restart
    await do_sign_in(alice.cfg, google_text=env.mock.google_redirect(ALICE))
    out, err = await tool(alice, "list_saunas")
    assert not err and len(out["saunas"]) == 2
    # switching accounts on the same box also takes effect live
    await do_sign_in(alice.cfg, email=BOB, password=BOB_PW)
    out, err = await tool(alice, "list_saunas")
    assert not err and [s["name"] for s in out["saunas"]] == ["Bob Sauna"]


async def test_remembered_password_renews_and_is_opt_in(env):
    cfg = env.cfg()
    await do_sign_in(cfg, email=BOB, password=BOB_PW)
    assert "password" not in Credentials(cfg.creds_path).load()
    await do_sign_in(cfg, email=BOB, password=BOB_PW, remember=True)
    first = Credentials(cfg.creds_path).load()["token"]
    d = Dispatcher(cfg)
    await tool(d, "list_saunas")
    env.mock.expire_tokens(BOB)
    d.session.account_loaded = 0
    await d.session._drop_mqtt()
    await asyncio.sleep(0.01)
    out, err = await tool(d, "list_saunas")
    assert not err and out["saunas"][0]["name"] == "Bob Sauna"
    assert Credentials(cfg.creds_path).load()["token"] != first
    assert "upstream_token_refreshed" in {r["event"] for r in d.db.audit_rows(100)}
    await d.close()


async def test_rate_limits_are_shared_across_processes(env):
    cfg = env.cfg()
    cfg.rl_control_per_min = 2
    await do_sign_in(cfg, google_text=env.mock.google_redirect(ALICE))
    d1, d2 = Dispatcher(cfg), Dispatcher(cfg)                  # e.g. two agents each spawned a server
    r = [await tool(d1, "stop_session", sauna="Alice Sauna"), await tool(d2, "stop_session", sauna="Alice Sauna"),
         await tool(d1, "stop_session", sauna="Alice Sauna")]
    assert [e for _m, e in r] == [False, False, True] and "Rate limit" in r[2][0]
    _out, err = await tool(d2, "account_status")
    assert not err
    await d1.close()
    await d2.close()


async def test_argument_validation_and_protocol(alice):
    for name, kw, frag in (("start_session", {"sauna": "Alice Sauna", "evil": 1}, "Unexpected"),
                           ("start_session", {}, "Missing"),
                           ("start_session", {"sauna": "Alice Sauna", "program": "relax", "minutes": 9}, "fixed"),
                           ("start_session", {"sauna": "Alice Sauna", "program": "quick", "preheat_min": 5}, "preheat"),
                           ("set_lights", {"sauna": "Alice Sauna"}, "interior"),
                           ("confirm_action", {"confirmation_id": "cf_nope"}, "Unknown")):
        msg, err = await tool(alice, name, **kw)
        assert err and frag in msg, (name, kw, msg)
    r = await alice.handle({"jsonrpc": "2.0", "id": 9, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert r["result"]["protocolVersion"] == "2025-06-18" and "confirm_action" in r["result"]["instructions"]
    assert (await alice.handle({"jsonrpc": "2.0", "id": 2, "method": "nope"}))["error"]["code"] == -32601
    assert (await alice.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})) is None
    assert (await alice.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "rm"}}))["error"]["code"] == -32602


async def test_audit_and_files_hold_no_secrets_in_logs(env):
    cfg = env.cfg()
    await do_sign_in(cfg, email=BOB, password=BOB_PW)
    tok = Credentials(cfg.creds_path).load()["token"]
    d = Dispatcher(cfg)
    await tool(d, "list_saunas")
    await d.close()
    raw = open(cfg.db_path, "rb").read() + (open(cfg.db_path + "-wal", "rb").read() if os.path.exists(cfg.db_path + "-wal") else b"")
    assert tok.encode() not in raw and BOB_PW.encode() not in raw
    assert {"signed_in", "tool_call", "mqtt_connected"} <= {r["event"] for r in __import__("sunlighten_mcp.state", fromlist=["x"]).StateDb(cfg.db_path).audit_rows(50)}


async def test_cli_readonly_saunas(env):
    cfg = env.cfg()
    await do_sign_in(cfg, google_text=env.mock.google_redirect(ALICE))
    r = await list_saunas_readonly(cfg)
    assert r["ok"] and len(r["result"]["saunas"]) == 2 and env.mock.commands == []
