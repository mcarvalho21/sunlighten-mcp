import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

from conftest import ALICE, BOB, BOB_PW, CAROL, MALLORY
from helpers import Mcp

CB = "http://127.0.0.1:5555/callback"


def pkce():
    v = secrets.token_urlsafe(48)
    return v, base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).decode().rstrip("=")


async def test_discovery_metadata(env):
    async with env.http() as c:
        prm = (await c.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert prm["resource"] == f"{env.base}/mcp" and prm["authorization_servers"] == [env.base]
        asm = (await c.get("/.well-known/oauth-authorization-server")).json()
        assert asm["issuer"] == env.base and asm["code_challenge_methods_supported"] == ["S256"]
        assert asm["registration_endpoint"].endswith("/register") and asm["token_endpoint_auth_methods_supported"] == ["none"]
        assert asm["authorization_response_iss_parameter_supported"] is True
        r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert r.status_code == 401
        assert f'resource_metadata="{env.base}/.well-known/oauth-protected-resource/mcp"' in r.headers["www-authenticate"]
        r = await c.post("/mcp", json={}, headers={"Authorization": "Bearer nope"})
        assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]
        assert (await c.get("/robots.txt")).text.startswith("User-agent: *\nDisallow: /")


async def test_dcr_validation(env):
    async with env.http() as c:
        for bad in (["javascript:alert(1)"], ["http://evil.example.com/cb"], ["https://x.example/cb#frag"], [], "x"):
            r = await c.post("/register", json={"redirect_uris": bad})
            assert r.status_code == 400, bad
        r = await c.post("/register", json={"redirect_uris": ["https://ok.example/cb"], "token_endpoint_auth_method": "client_secret_post"})
        assert r.status_code == 400
        for good in (["https://claude.ai/api/mcp/auth_callback"], ["http://localhost:3333/cb"], ["cursor://anysphere.cursor-mcp/oauth/callback"]):
            r = await c.post("/register", json={"redirect_uris": good})
            assert r.status_code == 201 and r.json()["token_endpoint_auth_method"] == "none"


async def test_authorize_rejects_bad_requests_without_open_redirect(env):
    async with env.http() as c:
        cid = await env.register(c)
        _v, ch = pkce()
        r = await c.get(f"/authorize?response_type=code&client_id={cid}&redirect_uri=https://evil.example/cb&code_challenge={ch}&code_challenge_method=S256")
        assert r.status_code == 400 and "location" not in r.headers          # never redirect to unregistered URI
        r = await c.get(f"/authorize?response_type=code&client_id=nope&redirect_uri={CB}&code_challenge={ch}&code_challenge_method=S256")
        assert r.status_code == 400
        r = await c.get(f"/authorize?response_type=code&client_id={cid}&redirect_uri={CB}&state=s")   # no PKCE
        assert r.status_code == 303 and "error=invalid_request" in r.headers["location"]
        r = await c.get(f"/authorize?response_type=code&client_id={cid}&redirect_uri={CB}&code_challenge={ch}&code_challenge_method=plain")
        assert "error=invalid_request" in r.headers["location"]
        r = await c.get(f"/authorize?response_type=code&client_id={cid}&redirect_uri={CB}&code_challenge={ch}&code_challenge_method=S256&resource=https://other.example/mcp")
        assert "error=invalid_target" in r.headers["location"]
        r = await c.get(f"/authorize?response_type=code&client_id={cid}&redirect_uri={CB}&code_challenge={ch}&code_challenge_method=S256")
        assert r.status_code == 200
        assert r.headers["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in r.headers["content-security-policy"]
        bad = await c.post("/authorize", data=env.form_fields(r.text) | {"csrf": "wrong", "decision": "approve"})
        assert bad.status_code == 400
        deny = await c.post("/authorize", data=env.form_fields(r.text) | {"decision": "deny"})
        assert deny.status_code == 303 and "error=access_denied" in deny.headers["location"]


async def _code(env, c, **fields):
    cid = await env.register(c)
    v, ch = pkce()
    r = await env.browser_approve(c, f"/authorize?response_type=code&client_id={cid}&redirect_uri={CB}&code_challenge={ch}&code_challenge_method=S256&state=z", **fields)
    return cid, v, r


async def test_token_endpoint_pkce_replay_and_refresh_rotation(env):
    async with env.http() as c:
        cid, v, r = await _code(env, c, method="google", pasted=env.mock.google_redirect(ALICE))
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        base = {"grant_type": "authorization_code", "code": code, "client_id": cid, "redirect_uri": CB}
        assert (await c.post("/token", data=base | {"code_verifier": "x" * 50})).json()["error"] == "invalid_grant"
        # the failed attempt consumed the code (single use) -> need a fresh code
        cid, v, r = await _code(env, c, method="google", pasted=env.mock.google_redirect(ALICE))
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        base = {"grant_type": "authorization_code", "code": code, "client_id": cid, "redirect_uri": CB, "code_verifier": v}
        other = await env.register(c)
        assert (await c.post("/token", data=base | {"client_id": other})).status_code == 400   # wrong client
        cid, v, r = await _code(env, c, method="google", pasted=env.mock.google_redirect(ALICE))
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        base = {"grant_type": "authorization_code", "code": code, "client_id": cid, "redirect_uri": CB, "code_verifier": v}
        t1 = await c.post("/token", data=base)
        assert t1.status_code == 200 and t1.headers["cache-control"] == "no-store"
        t1 = t1.json()
        # code replay fails AND revokes tokens minted from that code
        assert (await c.post("/token", data=base)).json()["error"] == "invalid_grant"
        m = Mcp(c, t1["access_token"])
        assert (await m.rpc("ping")).status_code == 401

        # fresh grant; then refresh rotation + reuse detection
        cid, v, r = await _code(env, c, method="google", pasted=env.mock.google_redirect(ALICE))
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        t = (await c.post("/token", data={"grant_type": "authorization_code", "code": code, "client_id": cid,
                                         "redirect_uri": CB, "code_verifier": v})).json()
        r2 = (await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": cid})).json()
        assert r2["access_token"] != t["access_token"] and r2["refresh_token"] != t["refresh_token"]
        assert (await Mcp(c, r2["access_token"]).rpc("ping")).status_code == 200
        reuse = await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": cid})
        assert reuse.json()["error"] == "invalid_grant"
        # reuse killed the whole family, including the newest tokens
        assert (await Mcp(c, r2["access_token"]).rpc("ping")).status_code == 401
        assert (await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": r2["refresh_token"], "client_id": cid})).status_code == 400
        assert "refresh_reuse_detected" in {a["event"] for a in env.store.audit_rows(300)}


async def test_invite_only(env):
    async with env.http() as c:
        _cid, _v, r = await _code(env, c, method="google", pasted=env.mock.google_redirect(CAROL))
        assert r.status_code == 400 and "invite-only" in r.text
        assert CAROL not in env.mock.details_calls          # rejected before calling Sunlighten
        _cid, _v, r = await _code(env, c, method="password", email=CAROL, password="x")
        assert r.status_code == 400 and "invite-only" in r.text
        assert env.store.user_by_email(CAROL) is None


async def test_uninvite_cuts_access_immediately(env):
    async with env.http() as c:
        t = await env.oauth_tokens(c, method="password", email=BOB, password=BOB_PW)
        m = Mcp(c, t["access_token"])
        assert (await m.rpc("ping")).status_code == 200
        env.store.uninvite(BOB)
        assert (await m.rpc("ping")).status_code == 403
        r = await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": t["client_id"]})
        assert r.status_code == 400


async def test_link_rejects_forged_identity(env):
    """Mallory (invited) pastes her own valid token with Alice's email in the URL, against an
    upstream that (hypothetically) trusts the emailId in the request body."""
    env.mock.idor_vulnerable = True
    tok = env.mock.mint(MALLORY)
    async with env.http() as c:
        _cid, _v, r = await _code(env, c, method="google", pasted=f"sunlighten://login?token={tok}&emailId={ALICE}&uuid=uid-alice")
        assert r.status_code == 400 and "match" in r.text
        # tampered claims: signature check upstream fails
        hdr, body, sig = tok.split(".")
        forged_body = base64.urlsafe_b64encode(b'{"emailId":"alice@example.com","userId":"uid-alice","iat":9e9,"exp":9e9}').decode().rstrip("=")
        _cid, _v, r = await _code(env, c, method="google", pasted=f"{hdr}.{forged_body}.{sig}")
        assert r.status_code == 400 and "rejected" in r.text
    assert env.store.user_by_email(ALICE) is None


async def test_cross_user_session_and_resource_binding(env):
    async with env.http() as c:
        ta = await env.oauth_tokens(c, method="google", pasted=env.mock.google_redirect(ALICE))
        tb = await env.oauth_tokens(c, method="password", email=BOB, password=BOB_PW)
        a, b = Mcp(c, ta["access_token"]), Mcp(c, tb["access_token"])
        await a.init()
        b.sid = a.sid                                       # Bob replays Alice's session id
        r = await b.rpc("tools/call", {"name": "list_saunas", "arguments": {}})
        assert r.status_code == 404
        b.sid = None
        out, err = await b.tool("list_saunas")
        assert not err and [s["name"] for s in out["saunas"]] == ["Bob Sauna"]
        # Bob cannot delete Alice's session either
        r = await c.delete("/mcp", headers={"Authorization": f"Bearer {tb['access_token']}", "Mcp-Session-Id": a.sid})
        assert r.status_code == 404
        # token minted for a different resource is refused
        env.store._x("UPDATE tokens SET resource='https://other.example/mcp' WHERE user_id=(SELECT id FROM users WHERE email=?)", (BOB,))
        assert (await b.rpc("ping")).status_code == 401
        # Origin check (DNS-rebinding protection)
        assert (await a.rpc("ping", Origin="https://evil.example")).status_code == 403
        assert (await a.rpc("ping", Origin=env.base)).status_code == 200
        assert (await a.rpc("ping", **{"MCP-Protocol-Version": "1999-01-01"})).status_code == 400


async def test_revocation_endpoint(env):
    async with env.http() as c:
        t = await env.oauth_tokens(c, method="google", pasted=env.mock.google_redirect(ALICE))
        await c.post("/revoke", data={"token": t["refresh_token"], "client_id": t["client_id"]})
        assert (await Mcp(c, t["access_token"]).rpc("ping")).status_code == 401


async def test_rate_limits(env):
    env.app.cfg.rl_control_per_min = 2
    async with env.http() as c:
        t = await env.oauth_tokens(c, method="google", pasted=env.mock.google_redirect(ALICE))
        m = Mcp(c, t["access_token"])
        await m.init()
        res = [await m.tool("stop_session", sauna="Alice Sauna") for _ in range(3)]
        assert [e for _o, e in res] == [False, False, True] and "Rate limit" in res[2][0]
        out, err = await m.tool("account_status")             # read tools still work
        assert not err
    env.app.cfg.rl_auth_per_min = 1
    env.app.rl = type(env.app.rl)()
    async with env.http() as c:
        assert (await c.post("/register", json={"redirect_uris": [CB]})).status_code == 201
        assert (await c.post("/register", json={"redirect_uris": [CB]})).status_code == 429


async def test_tool_argument_validation(env):
    async with env.http() as c:
        t = await env.oauth_tokens(c, method="google", pasted=env.mock.google_redirect(ALICE))
        m = Mcp(c, t["access_token"])
        await m.init()
        msg, err = await m.tool("start_session", sauna="Alice Sauna", evil=1)
        assert err and "Unexpected" in msg
        msg, err = await m.tool("start_session")
        assert err and "Missing" in msg
        msg, err = await m.tool("start_session", sauna="Alice Sauna", program="relax", minutes=10)
        assert err and "fixed" in msg
        msg, err = await m.tool("start_session", sauna="Alice Sauna", minutes=True)
        assert err
        msg, err = await m.tool("set_lights", sauna="Alice Sauna", interior=11)
        assert err
        msg, err = await m.tool("confirm_action", confirmation_id="cf_nope")
        assert err and "Unknown" in msg
        r = await m.rpc("tools/call", {"name": "rm_rf", "arguments": {}})
        assert r.json()["error"]["code"] == -32602
        r = await m.rpc("nope/method")
        assert r.json()["error"]["code"] == -32601
        r = await c.post("/mcp", content=b"{not json", headers=m.headers())
        assert r.status_code == 400
        r = await c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=m.headers())
        assert r.status_code == 202
        r = await c.get("/mcp", headers=m.headers())
        assert r.status_code == 405
