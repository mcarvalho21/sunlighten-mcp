"""End-to-end: the official MCP Python SDK client runs the full OAuth 2.1 flow (discovery, DCR,
PKCE, consent + link page, token exchange) against this server, which talks to the MOCK
Sunlighten REST, GraphQL and MQTT. Two users; checks they are fully isolated."""
import json
from urllib.parse import parse_qs, urlparse

import httpx2
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

from conftest import ALICE, BOB, BOB_PW


class MemStorage:
    def __init__(self):
        self.tokens, self.client = None, None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, info: OAuthClientInformationFull):
        self.client = info


class Human:
    """Plays the person at the browser: opens the consent page and links their account."""

    def __init__(self, env, **fields):
        self.env, self.fields, self.result = env, fields, None
        self.saw_consent = ""

    async def redirect(self, url: str):
        async with self.env.http() as c:
            page = await c.get(url)
            assert page.status_code == 200 and "Connect" in page.text
            self.saw_consent = page.text
            r = await c.post("/authorize", data=self.env.form_fields(page.text) | {"decision": "approve"} | self.fields)
            assert r.status_code == 303, r.text
            q = parse_qs(urlparse(r.headers["location"]).query)
            self.result = AuthorizationCodeResult(code=q["code"][0], state=q.get("state", [None])[0], iss=q.get("iss", [None])[0])

    async def callback(self):
        return self.result


def sdk_client(env, human: Human, storage: MemStorage):
    provider = OAuthClientProvider(
        server_url=f"{env.base}/mcp",
        client_metadata=OAuthClientMetadata(client_name="SDK E2E", redirect_uris=["http://127.0.0.1:7777/cb"],
                                            grant_types=["authorization_code", "refresh_token"], response_types=["code"],
                                            token_endpoint_auth_method="none"),
        storage=storage, redirect_handler=human.redirect, callback_handler=human.callback)
    return httpx2.AsyncClient(auth=provider, timeout=30)


async def call(session, name, **args):
    r = await session.call_tool(name, args)
    text = r.content[0].text
    return (json.loads(text) if not r.is_error else text), r.is_error


async def test_two_users_full_flow_and_isolation(env):
    alice_h = Human(env, method="google", pasted=env.mock.google_redirect(ALICE))
    bob_h = Human(env, method="password", email=BOB, password=BOB_PW)
    a_store, b_store = MemStorage(), MemStorage()

    async with sdk_client(env, alice_h, a_store) as ah, sdk_client(env, bob_h, b_store) as bh:
        async with streamable_http_client(f"{env.base}/mcp", http_client=ah) as (ar, aw), \
                   streamable_http_client(f"{env.base}/mcp", http_client=bh) as (br, bw):
            async with ClientSession(ar, aw) as alice, ClientSession(br, bw) as bob:
                ia = await alice.initialize()
                await bob.initialize()
                assert ia.server_info.name == "sunlighten-hosted"
                assert "Alice" not in bob_h.saw_consent and "Test" not in alice_h.saw_consent
                assert a_store.tokens and b_store.tokens and a_store.tokens.access_token != b_store.tokens.access_token

                tools = {t.name for t in (await alice.list_tools()).tools}
                assert {"list_saunas", "start_session", "confirm_action", "stop_session"} <= tools

                # isolation: each sees only their own sauna
                a_list, err = await call(alice, "list_saunas")
                assert not err and [s["name"] for s in a_list["saunas"]] == ["Alice Sauna"]
                assert a_list["saunas"][0]["status"] == "online"
                b_list, err = await call(bob, "list_saunas")
                assert not err and [s["name"] for s in b_list["saunas"]] == ["Bob Sauna"]

                # Bob cannot address Alice's sauna by name or id
                for ref in ("Alice Sauna", "slalice0001", "SL-ALICE-0001"):
                    msg, err = await call(bob, "start_session", sauna=ref, minutes=20, temp_f=130)
                    assert err and "not on your account" in msg
                    msg, err = await call(bob, "stop_session", sauna=ref)
                    assert err and "not on your account" in msg

                # starting requires confirmation; nothing reaches the tablet before confirm
                pend, err = await call(alice, "start_session", sauna="Alice Sauna", minutes=25, temp_f=135)
                assert not err and pend["status"] == "confirmation_required"
                assert "25 min" in pend["summary"] and "135°F" in pend["summary"]
                assert env.mock.commands == []

                # Bob cannot use Alice's confirmation id
                msg, err = await call(bob, "confirm_action", confirmation_id=pend["confirmation_id"])
                assert err and "Unknown confirmation_id" in msg
                assert env.mock.commands == []

                done, err = await call(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
                assert not err and done["ok"] and done["sauna"]["session"] == "running"
                assert [(c["sauna_id"], c["cmd"], c["by"]) for c in env.mock.commands] == [("slalice0001", "set_startProgram", ALICE)]
                st = env.mock.commands[0]["state"]
                assert st["SetTemperature"] == 57 and st["Program"]["ProgramId"] == 7 and str(st["Program"]["duration"]["minutes"]) == "25"

                # single use
                msg, err = await call(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
                assert err and "already used" in msg

                status, err = await call(alice, "get_status", sauna="alice")
                assert not err and status["sauna"]["session"] == "running" and status["sauna"]["target_temp_f"] == 135

                # caps enforced (default 150F / 60 min)
                msg, err = await call(alice, "start_session", sauna="Alice Sauna", minutes=20, temp_f=160)
                assert err and "cap" in msg.lower()
                msg, err = await call(alice, "start_session", sauna="Alice Sauna", minutes=90, temp_f=120)
                assert err
                msg, err = await call(alice, "start_session", sauna="Alice Sauna", program="Too Hot")
                assert err and "safety cap" in msg

                # custom program, preset with preheat
                pend, err = await call(alice, "start_session", sauna="Alice Sauna", program="Alice Evening", preheat_min=10)
                assert not err and "10 min preheat" in pend["summary"]
                done, err = await call(alice, "confirm_action", confirmation_id=pend["confirmation_id"])
                assert not err and env.mock.commands[-1]["state"]["Program"]["isCustomProgramActive"] is True
                assert env.mock.commands[-1]["state"]["Program"]["heaters"] == {"h": 1}

                # set temperature also needs confirmation
                pend, err = await call(alice, "set_temperature", sauna="Alice Sauna", temp_f=120)
                assert not err and pend["status"] == "confirmation_required"

                # stop and lights need no confirmation
                n = len(env.mock.commands)
                out, err = await call(alice, "stop_session", sauna="Alice Sauna")
                assert not err and out["sauna"]["session"] == "idle"
                out, err = await call(bob, "set_lights", sauna="Bob Sauna", interior=7, exterior=True)
                assert not err and out["sauna"]["interior_light"] == 7 and out["sauna"]["exterior_light"] is True
                assert [(c["sauna_id"], c["by"]) for c in env.mock.commands[n:]] == [("slalice0001", ALICE), ("slbob0002", BOB)]

                # every command a tablet got came from its owner, and the broker saw no ACL attempts
                owner = {"slalice0001": ALICE, "slbob0002": BOB}
                assert all(owner[c["sauna_id"]] == c["by"] for c in env.mock.commands)
                assert env.mock.acl_violations == []
                # one MQTT connection per user
                emails = sorted(c["email"] for c in env.mock.connections.values())
                assert emails == [ALICE, BOB]

    # nothing secret in the audit log or DB in plaintext
    raw = open(env.store_path if hasattr(env, "store_path") else env.app.cfg.db_path, "rb").read()
    for secret in (BOB_PW, a_store.tokens.access_token, b_store.tokens.refresh_token):
        assert secret.encode() not in raw
    events = {r["event"] for r in env.store.audit_rows(500)}
    assert {"account_linked", "token_issued", "tool_call", "confirmation_created", "command_sent", "mqtt_connected"} <= events


async def test_sdk_recovers_after_server_side_token_expiry(env):
    human = Human(env, method="google", pasted=env.mock.google_redirect(ALICE))
    storage = MemStorage()
    async with sdk_client(env, human, storage) as hc:
        async with streamable_http_client(f"{env.base}/mcp", http_client=hc) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                first = storage.tokens.access_token
                env.store._x("UPDATE tokens SET expires_at=0 WHERE kind='access'")
                human.result = None
                out, err = await call(s, "account_status")
                assert not err and out["linked_account"] == ALICE
                assert storage.tokens.access_token != first
    ev = [r["event"] for r in env.store.audit_rows(200)]
    assert ev.count("token_issued") + ev.count("token_refreshed") >= 2
