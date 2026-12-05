"""MQTT on demand / idle close, upstream token expiry, re-link, remembered-password renewal,
confirmation expiry, and offline saunas."""
import asyncio

from conftest import ALICE, BOB, BOB_PW
from helpers import Mcp


async def _mcp(env, c, **fields):
    t = await env.oauth_tokens(c, **fields)
    m = Mcp(c, t["access_token"])
    await m.init()
    return m


def _uid(env, email):
    return env.store.user_by_email(email)["id"]


async def test_mqtt_opens_on_demand_and_closes_when_idle(env):
    async with env.http() as c:
        m = await _mcp(env, c, method="google", pasted=env.mock.google_redirect(ALICE))
        out, _ = await m.tool("account_status")
        assert out["cloud_connection"] == "disconnected" and env.mock.connections == {}     # no MQTT until needed
        out, err = await m.tool("list_saunas")
        assert not err and out["cloud_connection"] == "connected" and len(env.mock.connections) == 1
        await m.tool("get_status", sauna="Alice Sauna")
        assert env.mock.connect_count == 1                                                   # reused while active
        env.app.sessions.mqtt_idle_sec = 0
        await env.app.sessions.reap_once()
        await asyncio.sleep(0.2)
        assert env.mock.connections == {} and env.app.sessions.active_mqtt_count() == 0
        env.app.sessions.mqtt_idle_sec = 120
        out, _ = await m.tool("list_saunas")
        assert out["saunas"][0]["status"] == "online" and env.mock.connect_count == 2       # reopened on demand
        env.app.sessions.session_idle_sec = 0
        await env.app.sessions.reap_once()
        assert env.app.sessions._sessions == {}                                              # plaintext creds dropped


async def test_upstream_expiry_requires_relink_then_relink_works(env):
    async with env.http() as c:
        m = await _mcp(env, c, method="google", pasted=env.mock.google_redirect(ALICE))
        await m.tool("list_saunas")
        env.mock.expire_tokens(ALICE)
        await env.app.sessions.invalidate(_uid(env, ALICE))
        await asyncio.sleep(0.01)
        msg, err = await m.tool("list_saunas")
        assert err and "/link" in msg and "expired" in msg
        assert env.store.link(_uid(env, ALICE))["status"] == "needs_relink"
        msg, err = await m.tool("list_saunas")
        assert err and "/link" in msg
        # re-link on the standalone page with a fresh Google redirect
        page = await c.get("/link")
        assert page.status_code == 200 and "sunlighten://" in page.text
        r = await c.post("/link", data={"method": "google", "pasted": env.mock.google_redirect(ALICE)})
        assert r.status_code == 200 and "is linked" in r.text
        out, err = await m.tool("list_saunas")                 # same MCP token keeps working
        assert not err and out["saunas"][0]["name"] == "Alice Sauna"
        # /link can't create brand-new users (must come through OAuth) and respects invites
        r = await c.post("/link", data={"method": "password", "email": BOB, "password": BOB_PW})
        assert r.status_code == 400 and "Connect from your AI app first" in r.text


async def test_remembered_password_renews_upstream_token(env):
    async with env.http() as c:
        m = await _mcp(env, c, method="password", email=BOB, password=BOB_PW, remember="1")
        await m.tool("list_saunas")
        blob_before = env.store.link(_uid(env, BOB))["blob"]
        env.mock.expire_tokens(BOB)
        await env.app.sessions.invalidate(_uid(env, BOB))
        await asyncio.sleep(0.01)
        out, err = await m.tool("list_saunas")
        assert not err and out["saunas"][0]["name"] == "Bob Sauna"
        assert env.store.link(_uid(env, BOB))["blob"] != blob_before
        assert "upstream_token_refreshed" in {r["event"] for r in env.store.audit_rows(200)}


async def test_password_not_stored_unless_opted_in(env):
    from sunlighten_hosted.kms import link_aad, open_sealed
    async with env.http() as c:
        await _mcp(env, c, method="password", email=BOB, password=BOB_PW)
        creds = open_sealed(env.app.kms, env.store.link(_uid(env, BOB))["blob"], link_aad(_uid(env, BOB)))
        assert "password" not in creds and creds["token"]


async def test_confirmation_expiry_and_offline_sauna(env):
    async with env.http() as c:
        m = await _mcp(env, c, method="google", pasted=env.mock.google_redirect(ALICE))
        pend, err = await m.tool("start_session", sauna="Alice Sauna", minutes=10, temp_f=120)
        env.store._x("UPDATE confirmations SET expires_at=0")
        msg, err = await m.tool("confirm_action", confirmation_id=pend["confirmation_id"])
        assert err and "expired" in msg and env.mock.commands == []
        # sauna goes offline: tablet stops answering
        env.mock.saunas["slalice0001"].online = False
        await env.app.sessions.invalidate(_uid(env, ALICE))
        env.app.sessions.probe_wait = 0.3
        out, _ = await m.tool("list_saunas")
        assert out["saunas"][0]["status"] == "offline"
        pend, err = await m.tool("start_session", sauna="Alice Sauna", minutes=10, temp_f=120)
        msg, err = await m.tool("confirm_action", confirmation_id=pend["confirmation_id"])
        assert err and "offline" in msg and env.mock.commands == []


async def test_caps_retightened_between_request_and_confirm(env):
    async with env.http() as c:
        m = await _mcp(env, c, method="google", pasted=env.mock.google_redirect(ALICE))
        pend, err = await m.tool("start_session", sauna="Alice Sauna", minutes=40, temp_f=140)
        assert not err
        env.app.cfg.max_duration_min = 30
        msg, err = await m.tool("confirm_action", confirmation_id=pend["confirmation_id"])
        assert err and "cap" in msg and env.mock.commands == []


async def test_exact_cap_rounds_down_not_up(env):
    async with env.http() as c:
        m = await _mcp(env, c, method="google", pasted=env.mock.google_redirect(ALICE))
        pend, err = await m.tool("start_session", sauna="Alice Sauna", minutes=60, temp_f=150)
        assert not err and "149°F" in pend["summary"] and "60 min" in pend["summary"]
        done, err = await m.tool("confirm_action", confirmation_id=pend["confirmation_id"])
        assert not err and env.mock.commands[-1]["state"]["SetTemperature"] == 65
