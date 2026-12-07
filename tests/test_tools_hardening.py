"""Every MCP tool, safety caps (at / just below / just above), offline/unknown saunas,
MQTT drop/reconnect and malformed payloads. All against the local mock."""
import asyncio
import json

import pytest

from conftest import ALICE, mock_env
from sunlighten_mcp.cli import do_sign_in
from sunlighten_mcp.config import HARD_MAX_TEMP_F, Settings
from sunlighten_mcp.server import Dispatcher
from sunlighten_mcp.state import Credentials
from sunlighten_mcp.sunlighten import protocol as P
from sunlighten_mcp.tools import Tools
from test_server import tool, wait_cmds


@pytest.fixture
async def alice(env):
    cfg = env.cfg()
    await do_sign_in(cfg, google_text=env.mock.google_redirect(ALICE))
    d = Dispatcher(cfg)
    yield d
    await d.close()


def snap(env):
    return (len(env.mock.commands), env.mock.connect_count, len(env.mock.details_calls),
            tuple(env.mock.details_calls))


async def test_caps_at_below_and_above_never_touch_the_network(alice, env):
    """Explicit over-cap values and known presets are rejected locally, before REST or MQTT."""
    before = snap(env)
    # at Sunlighten's default caps: accepted, no MQTT yet
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", minutes=360, temp_f=167, preheat_min=0)
    assert not err and pend["status"] == "confirmation_required"
    assert "167°F" in pend["summary"] and "360 min" in pend["summary"]
    assert env.mock.connect_count == before[1] and env.mock.commands == []   # confirmation does not open MQTT
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", program="relax", preheat_min=60)
    assert not err and "60 min preheat" in pend["summary"]
    # just below
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", minutes=359, temp_f=165, preheat_min=30)
    # preheat on Quick Mode is illegal (local)
    assert err and "preheat" in pend.lower()
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", minutes=359, temp_f=165)
    assert not err and "165°F" in pend["summary"] and "359 min" in pend["summary"]
    # just above default caps, plus invalid types: no MQTT commands or connects
    mid = snap(env)
    for kw, frag in (({"minutes": 20, "temp_f": 168}, "cap"),
                     ({"minutes": 20, "temp_f": 170}, "cap"),
                     ({"minutes": 361, "temp_f": 120}, "cap"),
                     ({"program": "relax", "preheat_min": 61}, "cap"),
                     ({"minutes": 360, "temp_f": 167.1}, "cap"),
                     ({"minutes": 0, "temp_f": 120}, "between"),
                     ({"minutes": -5, "temp_f": 120}, "between"),
                     ({"minutes": 20, "temp_f": 79}, "at least 80"),
                     ({"minutes": 20, "temp_f": "hot"}, "number"),
                     ({"minutes": 20, "temp_f": True}, "number"),
                     ({"minutes": 20.5, "temp_f": 120}, "integer")):
        msg, err = await tool(alice, "start_session", sauna="Alice Sauna", **kw)
        assert err and frag in msg, (kw, msg)
        assert snap(env)[0] == mid[0] and snap(env)[1] == mid[1], kw   # no MQTT commands or connects
    # set_temperature cap is local too (170 is over 167; 160 is now allowed by default)
    msg, err = await tool(alice, "set_temperature", sauna="Alice Sauna", temp_f=170)
    assert err and "cap" in msg
    assert env.mock.connect_count == before[1] and env.mock.commands == []


async def test_default_caps_allow_167f_360min_and_preheat_60(alice, env):
    before = snap(env)
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", minutes=360, temp_f=167)
    assert not err and pend["status"] == "confirmation_required"
    assert "167°F" in pend["summary"] and "360 min" in pend["summary"]
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", program="relax", preheat_min=60)
    assert not err and "Relaxation" in pend["summary"] and "60 min preheat" in pend["summary"]
    assert snap(env)[1] == before[1] and env.mock.commands == []


async def test_168_and_170f_361min_61_preheat_rejected_before_network(alice, env):
    before = snap(env)
    for kw in ({"minutes": 20, "temp_f": 168}, {"minutes": 20, "temp_f": 170},
               {"minutes": 361, "temp_f": 120}, {"program": "relax", "preheat_min": 61}):
        msg, err = await tool(alice, "start_session", sauna="Alice Sauna", **kw)
        assert err and "cap" in msg, (kw, msg)
        assert snap(env)[0] == before[0] and snap(env)[1] == before[1], kw


async def test_custom_167f_240min_allowed_by_default(alice, env):
    before = snap(env)
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", program="Max @ 240min")
    assert not err and pend["status"] == "confirmation_required"
    assert "Max @ 240min" in pend["summary"] and "167°F" in pend["summary"] and "240 min" in pend["summary"]
    # known custom still may consult account (REST) but must not open MQTT or send a command
    assert env.mock.commands == [] and env.mock.connect_count == before[1]


async def test_env_override_blocks_160f_before_network(env):
    cfg = Settings.from_env({**mock_env(env.base, env.home), "SUNLIGHTEN_MAX_TEMP_F": "150"})
    assert cfg.max_temp_f == 150
    cfg.mqtt_probe_wait_sec = 2.0
    cfg.rl_tool_per_min = cfg.rl_control_per_min = 500
    await do_sign_in(cfg, google_text=env.mock.google_redirect(ALICE))
    d = Dispatcher(cfg)
    try:
        before = snap(env)
        msg, err = await tool(d, "start_session", sauna="Alice Sauna", minutes=20, temp_f=160)
        assert err and "cap" in msg and "150" in msg
        assert env.mock.commands == [] and env.mock.connect_count == before[1]
        # at the overridden cap, the usual whole-°C rounding-down still applies
        pend, err = await tool(d, "start_session", sauna="Alice Sauna", minutes=20, temp_f=150)
        assert not err and "149°F" in pend["summary"]
    finally:
        await d.close()


async def test_c_f_round_trip_never_exceeds_cap():
    for cap in (150, HARD_MAX_TEMP_F):
        for f in range(80, cap + 1):
            c = P.f_to_c(f)
            while P.c_to_f(c) > cap:
                c -= 1
            assert P.c_to_f(c) <= cap
    assert P.c_to_f(P.f_to_c(150)) == 151 or P.c_to_f(65) == 149  # documents why we round down
    # the tool's rounding-down loop is what makes a request at a lower cap legal
    t150 = Tools(Settings(max_temp_f=150), None)  # type: ignore[arg-type]
    assert P.c_to_f(t150._temp_c(150)) <= 150
    assert P.c_to_f(t150._temp_c(149)) <= 149
    tdef = Tools(Settings(), None)  # type: ignore[arg-type]
    assert tdef.cfg.max_temp_f == HARD_MAX_TEMP_F
    assert P.c_to_f(tdef._temp_c(167)) <= HARD_MAX_TEMP_F
    assert P.c_to_f(tdef._temp_c(167)) == 167


async def test_every_tool_unknown_and_offline_sauna(alice, env):
    # unknown
    for name, kw in (("get_status", {"sauna": "Serenity"}),
                     ("start_session", {"sauna": "Solaris", "minutes": 10, "temp_f": 100}),
                     ("set_temperature", {"sauna": "nope", "temp_f": 100}),
                     ("skip_preheat", {"sauna": "missing"}),
                     ("stop_session", {"sauna": "Bob Sauna"}),
                     ("set_lights", {"sauna": "ghost", "interior": 1})):
        msg, err = await tool(alice, name, **kw)
        assert err and "not on your account" in msg, (name, msg)

    # list / programs / account succeed
    out, err = await tool(alice, "account_status")
    assert not err and out["safety_caps"]["max_temp_f"] == 167 and out["safety_caps"]["max_duration_min"] == 360 and out["safety_caps"]["max_preheat_min"] == 60
    out, err = await tool(alice, "list_saunas")
    names = [s["name"] for s in out["saunas"]]
    assert not err and names == ["Alice Sauna", "Alice Cabin"]
    out, err = await tool(alice, "list_programs")
    assert not err and any(p["key"] == "relax" for p in out["presets"])
    out, err = await tool(alice, "get_status")  # all
    assert not err and len(out["saunas"]) == 2
    out, err = await tool(alice, "get_status", sauna="Alice Cabin")
    assert not err and out["sauna"]["name"] == "Alice Cabin"

    # offline: confirmation is allowed (start doesn't need the tablet) but confirm/stop/lights fail
    env.mock.saunas["slalice0002"].online = False
    await alice.session._drop_mqtt()
    alice.cfg.mqtt_probe_wait_sec = 0.3
    pend, err = await tool(alice, "start_session", sauna="Alice Cabin", minutes=10, temp_f=100)
    assert not err and pend["status"] == "confirmation_required"
    n = len(env.mock.commands)
    msg, err = await tool(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
    assert err and "offline" in msg
    assert len(env.mock.commands) == n
    msg, err = await tool(alice, "stop_session", sauna="Alice Cabin")
    assert err and "offline" in msg
    msg, err = await tool(alice, "set_lights", sauna="Alice Cabin", exterior=True)
    assert err and "offline" in msg
    # reused / unknown confirmation
    msg, err = await tool(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
    assert err and "already used" in msg
    msg, err = await tool(alice, "confirm_action", confirmation_id="cf_nope")
    assert err and "Unknown" in msg


async def test_start_confirm_stop_temp_lights_happy_path(alice, env):
    pend, err = await tool(alice, "start_session", sauna="Alice Sauna", minutes=5, temp_f=100)
    assert not err and "100°F" in pend["summary"] and "5 min" in pend["summary"]
    done, err = await tool(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
    assert not err and done["sauna"]["session"] == "running"
    await wait_cmds(env.mock, 1)
    # set temp (confirm gated)
    n = len(env.mock.commands)
    pend, err = await tool(alice, "set_temperature", sauna="Alice Sauna", temp_f=110)
    assert not err and pend["status"] == "confirmation_required" and len(env.mock.commands) == n
    done, err = await tool(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
    assert not err
    await wait_cmds(env.mock, n + 1)
    # lights and stop act immediately
    out, err = await tool(alice, "set_lights", sauna="Alice Sauna", interior=3, exterior=False)
    assert not err and out["sauna"]["interior_light"] == 3
    out, err = await tool(alice, "stop_session", sauna="Alice Sauna")
    assert not err and out["sauna"]["session"] == "idle"
    await wait_cmds(env.mock, n + 3)
    assert env.mock.commands[-1]["cmd"] == "set_stopProgram"


async def test_wrong_sauna_confirmation_and_skip_preheat_without_session(alice, env):
    pend, _ = await tool(alice, "start_session", sauna="Alice Sauna", minutes=10, temp_f=100)
    # mutate the pending action to a sauna that isn't theirs
    alice.db._x("UPDATE confirmations SET action=? WHERE id=?",
                (json.dumps({"op": "start", "sauna_id": "notyours", "program_id": 7, "minutes": 10,
                             "temp_c": 38, "preheat": 0, "kind": "preset", "name": "Quick Mode"}),
                 pend["confirmation_id"]))
    msg, err = await tool(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
    assert err and ("not on" in msg or "no longer" in msg or "Unknown" in msg or "available" in msg)
    assert env.mock.commands == []
    msg, err = await tool(alice, "skip_preheat", sauna="Alice Sauna")
    assert err and "no session" in msg.lower()


async def test_mqtt_reconnects_after_drop_and_ignores_malformed(alice, env):
    await tool(alice, "list_saunas")
    first = env.mock.connect_count
    assert first >= 1
    # drop the live connection as a box/network blip would
    await alice.session._drop_mqtt()
    await asyncio.sleep(0.05)
    out, err = await tool(alice, "list_saunas")
    assert not err and env.mock.connect_count == first + 1
    # malformed / unexpected MQTT payloads must not crash the session
    rec = next(iter(alice.session.saunas.values()))
    await alice.session._on_message("ignore/me", b"{}")
    await alice.session._on_message(f"acp/{rec.id}/out", b"not-json")
    await alice.session._on_message(f"acp/{rec.id}/out", b"[1,2,3]")
    await alice.session._on_message(f"acp/{rec.id}/status", b"{}")
    out, err = await tool(alice, "get_status", sauna=rec.name)
    assert not err


async def test_sign_out_and_relink_via_new_credentials(env):
    cfg = env.cfg()
    await do_sign_in(cfg, google_text=env.mock.google_redirect(ALICE))
    assert Credentials(cfg.creds_path).clear() is True
    d = Dispatcher(cfg)
    msg, err = await tool(d, "list_saunas")
    assert err and "sign-in" in msg
    # re-link: new creds, running dispatcher picks them up
    await do_sign_in(cfg, google_text=env.mock.google_redirect(ALICE))
    out, err = await tool(d, "list_saunas")
    assert not err and out["saunas"][0]["name"] == "Alice Sauna"
    await d.close()
