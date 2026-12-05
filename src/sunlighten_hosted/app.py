"""Starlette app: OAuth 2.1 authorization server + MCP Streamable HTTP resource server."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import re
import time
from urllib.parse import urlencode, urlparse

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from . import __version__
from .config import Settings
from .kms import Kms, build_kms, link_aad, seal
from .linking import LinkError, VerifiedAccount, claimed_email_from_paste, verify_google_paste, verify_password
from .pages import link_forms, message
from .ratelimit import RateLimiter
from .sessions import RelinkRequired, SessionManager
from .store import Store
from .sunlighten.api import SunlightenApi
from .tools import CONTROL_TOOLS, ToolError, Tools, tool_defs

log = logging.getLogger("sunlighten_hosted")

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SCOPE = "sauna"
MAX_BODY = 1_000_000
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*$")
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
HTML_HEADERS = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'; base-uri 'none'",
                "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", **NO_STORE}


def _valid_redirect(uri: str) -> bool:
    try:
        p = urlparse(uri)
    except ValueError:
        return False
    if p.fragment or not p.scheme or len(uri) > 2000:
        return False
    if p.scheme == "https":
        return bool(p.hostname)
    if p.scheme == "http":
        return p.hostname in _LOOPBACK
    # private-use URI schemes for native apps (RFC 8252 7.1)
    return bool(_SCHEME_RE.match(p.scheme)) and p.scheme not in ("javascript", "data", "file", "vbscript", "about", "blob")


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


class App:
    def __init__(self, cfg: Settings, *, kms: Kms | None = None, store: Store | None = None,
                 upstream_transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        self.kms = kms or build_kms(cfg)
        self.store = store or Store(cfg.db_path)
        self.api = SunlightenApi(cfg.sunlighten_auth_url, cfg.sunlighten_api_url, cfg.sunlighten_gql_url, transport=upstream_transport)
        self.sessions = SessionManager(self.store, self.kms, self.api, cfg.sunlighten_mqtt_url, cfg.base_url,
                                       cfg.mqtt_idle_sec, cfg.session_idle_sec, cfg.mqtt_probe_wait_sec)
        self.tools = Tools(cfg, self.store)
        self.rl = RateLimiter()
        self.tool_list = tool_defs(cfg)
        self.tool_names = {t["name"] for t in self.tool_list}

    # ------------------------------------------------------------ helpers
    def ip(self, req: Request) -> str:
        if self.cfg.trust_proxy:
            for hname in ("fly-client-ip", "x-forwarded-for"):
                if v := req.headers.get(hname):
                    return v.split(",")[0].strip()[:64]
        return req.client.host if req.client else "?"

    def _limited(self, key: str, per_min: int) -> Response | None:
        wait = self.rl.hit(key, per_min)
        if wait:
            return JSONResponse({"error": "rate_limited", "error_description": f"Too many requests; retry in {int(wait) + 1}s"},
                                status_code=429, headers={"Retry-After": str(int(wait) + 1), **NO_STORE})
        return None

    def html(self, body: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(body, status_code=status, headers=HTML_HEADERS)

    @property
    def prm_url(self) -> str:
        return f"{self.cfg.base_url}/.well-known/oauth-protected-resource/mcp"

    def caps_text(self) -> str:
        c = self.cfg
        return f"Safety caps: up to {c.max_temp_f}°F, {c.max_duration_min} min sessions, {c.max_preheat_min} min preheat."

    # ------------------------------------------------------------ discovery
    async def protected_resource(self, req: Request):
        return JSONResponse({"resource": self.cfg.mcp_url, "authorization_servers": [self.cfg.issuer],
                             "scopes_supported": [SCOPE], "bearer_methods_supported": ["header"],
                             "resource_name": "Sunlighten sauna (private beta)"})

    async def as_metadata(self, req: Request):
        b = self.cfg.base_url
        return JSONResponse({
            "issuer": self.cfg.issuer, "authorization_endpoint": f"{b}/authorize", "token_endpoint": f"{b}/token",
            "registration_endpoint": f"{b}/register", "revocation_endpoint": f"{b}/revoke",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"], "scopes_supported": [SCOPE],
            "authorization_response_iss_parameter_supported": True, "client_id_metadata_document_supported": False,
        })

    # ------------------------------------------------------------ DCR (RFC 7591)
    async def register(self, req: Request):
        if r := self._limited(f"reg:{self.ip(req)}", self.cfg.rl_auth_per_min):
            return r
        try:
            body = await req.json()
            assert isinstance(body, dict)
        except Exception:
            return JSONResponse({"error": "invalid_client_metadata", "error_description": "JSON object required"}, 400)
        uris = body.get("redirect_uris")
        if not isinstance(uris, list) or not 1 <= len(uris) <= 5 or not all(isinstance(u, str) and _valid_redirect(u) for u in uris):
            return JSONResponse({"error": "invalid_redirect_uri", "error_description": "1-5 https, loopback http, or private-scheme redirect URIs"}, 400)
        method = body.get("token_endpoint_auth_method") or "none"
        if method != "none":
            return JSONResponse({"error": "invalid_client_metadata", "error_description": "only public clients (token_endpoint_auth_method=none) are supported"}, 400)
        grants = body.get("grant_types") or ["authorization_code", "refresh_token"]
        if not isinstance(grants, list) or not set(grants) <= {"authorization_code", "refresh_token"} or "authorization_code" not in grants:
            return JSONResponse({"error": "invalid_client_metadata", "error_description": "grant_types must be authorization_code[, refresh_token]"}, 400)
        rtypes = body.get("response_types") or ["code"]
        if rtypes != ["code"]:
            return JSONResponse({"error": "invalid_client_metadata", "error_description": "response_types must be [\"code\"]"}, 400)
        if self.store.client_count() >= self.cfg.max_clients:
            return JSONResponse({"error": "temporarily_unavailable"}, 503)
        name = str(body.get("client_name") or "An MCP client")[:80]
        meta = {"redirect_uris": uris, "client_name": name, "grant_types": grants, "response_types": ["code"],
                "token_endpoint_auth_method": "none", "scope": SCOPE}
        cid = self.store.add_client(meta)
        self.store.audit("client_registered", None, self.ip(req), client_id=cid, client_name=name, redirect_uris=uris)
        return JSONResponse({"client_id": cid, "client_id_issued_at": int(time.time()), **meta}, 201, headers=NO_STORE)

    # ------------------------------------------------------------ authorize
    def _redirect_err(self, redirect_uri: str, state: str | None, err: str, desc: str) -> Response:
        q = {"error": err, "error_description": desc, "iss": self.cfg.issuer} | ({"state": state} if state else {})
        sep = "&" if "?" in redirect_uri else "?"
        return RedirectResponse(f"{redirect_uri}{sep}{urlencode(q)}", status_code=303, headers=NO_STORE)

    def _consent_page(self, ar: dict, error: str = "", email: str = "", status: int = 200) -> HTMLResponse:
        client = self.store.client(ar["client_id"]) or {}
        return self.html(link_forms(
            action="/authorize", hidden={"request_id": ar["id"], "csrf": ar["csrf"]},
            google_url=f"{self.cfg.sunlighten_auth_url.rstrip('/')}/google", error=error, email=email,
            consent={"client_name": client.get("client_name", "An MCP client"), "redirect_host": urlparse(ar["redirect_uri"]).netloc or ar["redirect_uri"].split(":")[0]},
            caps=self.caps_text()), status)

    async def authorize_get(self, req: Request):
        q = req.query_params
        client_id, redirect_uri, state = q.get("client_id", ""), q.get("redirect_uri", ""), q.get("state")
        client = self.store.client(client_id)
        if not client:
            return self.html(message("Unknown app", "This app isn't registered with this server."), 400)
        if not redirect_uri and len(client["redirect_uris"]) == 1:
            redirect_uri = client["redirect_uris"][0]
        if redirect_uri not in client["redirect_uris"]:
            return self.html(message("Invalid redirect", "The redirect address doesn't match this app's registration."), 400)
        if q.get("response_type") != "code":
            return self._redirect_err(redirect_uri, state, "unsupported_response_type", "response_type must be code")
        if not q.get("code_challenge") or q.get("code_challenge_method") != "S256":
            return self._redirect_err(redirect_uri, state, "invalid_request", "PKCE with S256 is required")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", q["code_challenge"]):
            return self._redirect_err(redirect_uri, state, "invalid_request", "malformed code_challenge")
        resource = q.get("resource") or self.cfg.mcp_url
        if resource.rstrip("/") != self.cfg.mcp_url:
            return self._redirect_err(redirect_uri, state, "invalid_target", "unknown resource")
        scopes = set((q.get("scope") or SCOPE).split())
        if not scopes <= {SCOPE}:
            return self._redirect_err(redirect_uri, state, "invalid_scope", f"only '{SCOPE}' is supported")
        rid, _csrf = self.store.add_auth_request(client_id=client_id, redirect_uri=redirect_uri, state=state,
                                                 code_challenge=q["code_challenge"], scope=SCOPE, resource=self.cfg.mcp_url)
        return self._consent_page(self.store.auth_request(rid))

    async def _verify_form(self, form) -> VerifiedAccount:
        """Shared by /authorize and /link. Raises LinkError."""
        method = form.get("method")
        if method == "google":
            pasted = str(form.get("pasted") or "")
            claimed = claimed_email_from_paste(pasted)
            if claimed and not self.store.is_invited(claimed):     # cheap reject before calling upstream
                raise LinkError("This private beta is invite-only, and that Sunlighten account isn't on the invite list.")
            acct = await verify_google_paste(self.api, pasted)
        elif method == "password":
            email = str(form.get("email") or "").strip().lower()
            if not self.store.is_invited(email):
                raise LinkError("This private beta is invite-only, and that Sunlighten account isn't on the invite list.")
            acct = await verify_password(self.api, email, str(form.get("password") or ""), form.get("remember") == "1")
        else:
            raise LinkError("Choose a sign-in method.")
        if not self.store.is_invited(acct.email):
            raise LinkError("This private beta is invite-only, and that Sunlighten account isn't on the invite list.")
        return acct

    async def _save_link(self, acct: VerifiedAccount, ip: str) -> str:
        user_id = self.store.upsert_user(acct.email, acct.sunlighten_user_id)
        user = self.store.user(user_id)
        if user["disabled"]:
            raise LinkError("This account is disabled on this server.")
        creds = {"token": acct.token} | ({"password": acct.password} if acct.password else {})
        self.store.save_link(user_id, seal(self.kms, creds, link_aad(user_id)), acct.method)
        await self.sessions.invalidate(user_id)
        self.store.audit("account_linked", user_id, ip, method=acct.method, remembered_password=bool(acct.password))
        return user_id

    async def authorize_post(self, req: Request):
        if r := self._limited(f"authz:{self.ip(req)}", self.cfg.rl_auth_per_min):
            return r
        form = await req.form()
        ar = self.store.auth_request(str(form.get("request_id") or ""))
        if not ar or not hmac.compare_digest(str(form.get("csrf") or ""), ar["csrf"]):
            return self.html(message("Request expired", "This sign-in request expired. Start again from your app."), 400)
        if form.get("decision") == "deny":
            self.store.drop_auth_request(ar["id"])
            return self._redirect_err(ar["redirect_uri"], ar["state"], "access_denied", "user denied")
        try:
            acct = await self._verify_form(form)
            user_id = await self._save_link(acct, self.ip(req))
        except LinkError as exc:
            self.store.audit("link_failed", None, self.ip(req), method=form.get("method"), reason=str(exc))
            return self._consent_page(ar, error=str(exc), email=str(form.get("email") or ""), status=400)
        self.store.drop_auth_request(ar["id"])
        code = self.store.add_code(client_id=ar["client_id"], user_id=user_id, redirect_uri=ar["redirect_uri"],
                                   code_challenge=ar["code_challenge"], scope=ar["scope"], resource=ar["resource"])
        self.store.audit("authorization_granted", user_id, self.ip(req), client_id=ar["client_id"])
        q = {"code": code, "iss": self.cfg.issuer} | ({"state": ar["state"]} if ar["state"] else {})
        sep = "&" if "?" in ar["redirect_uri"] else "?"
        return RedirectResponse(f"{ar['redirect_uri']}{sep}{urlencode(q)}", status_code=303, headers=NO_STORE)

    # ------------------------------------------------------------ standalone re-link
    async def link_get(self, req: Request):
        return self.html(link_forms(action="/link", hidden={}, google_url=f"{self.cfg.sunlighten_auth_url.rstrip('/')}/google"))

    async def link_post(self, req: Request):
        if r := self._limited(f"link:{self.ip(req)}", self.cfg.rl_auth_per_min):
            return r
        form = await req.form()
        try:
            acct = await self._verify_form(form)
            if not self.store.user_by_email(acct.email):
                raise LinkError("No connector account yet. Connect from your AI app first; this page only re-links.")
            await self._save_link(acct, self.ip(req))
        except LinkError as exc:
            self.store.audit("link_failed", None, self.ip(req), method=form.get("method"), reason=str(exc))
            return self.html(link_forms(action="/link", hidden={}, google_url=f"{self.cfg.sunlighten_auth_url.rstrip('/')}/google",
                                        error=str(exc), email=str(form.get("email") or "")), 400)
        return self.html(message("Linked", f"Sunlighten account {acct.email} is linked. Go back to your AI app and try again.", ok=True))

    # ------------------------------------------------------------ token
    def _tok_err(self, err: str, desc: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"error": err, "error_description": desc}, status, headers=NO_STORE)

    async def token(self, req: Request):
        if r := self._limited(f"tok:{self.ip(req)}", self.cfg.rl_auth_per_min * 3):
            return r
        form = await req.form()
        gt, client_id = form.get("grant_type"), str(form.get("client_id") or "")
        client = self.store.client(client_id)
        if not client:
            return self._tok_err("invalid_client", "unknown client", 401)
        if form.get("resource") and str(form["resource"]).rstrip("/") != self.cfg.mcp_url:
            return self._tok_err("invalid_target", "unknown resource")
        if gt == "authorization_code":
            row, replayed = self.store.consume_code(str(form.get("code") or ""))
            if replayed:
                self.store.audit("code_replay", None, self.ip(req), client_id=client_id)
            if not row or row["client_id"] != client_id:
                return self._tok_err("invalid_grant", "invalid or expired code")
            if str(form.get("redirect_uri") or row["redirect_uri"]) != row["redirect_uri"]:
                return self._tok_err("invalid_grant", "redirect_uri mismatch")
            if not hmac.compare_digest(_s256(str(form.get("code_verifier") or "")), row["code_challenge"]):
                return self._tok_err("invalid_grant", "PKCE verification failed")
            if not self._user_ok(row["user_id"]):
                return self._tok_err("invalid_grant", "account not allowed")
            t = self.store.issue_tokens(user_id=row["user_id"], client_id=client_id, scope=row["scope"], resource=row["resource"],
                                        access_ttl=self.cfg.access_ttl_sec, refresh_ttl=self.cfg.refresh_ttl_sec)
            self.store.mark_code_family(row["code_hash"], t["family_id"])
            self.store.audit("token_issued", row["user_id"], self.ip(req), client_id=client_id, grant="authorization_code")
        elif gt == "refresh_token":
            old = self.store.token(str(form.get("refresh_token") or ""), "refresh")
            if not old or old["client_id"] != client_id:
                return self._tok_err("invalid_grant", "invalid refresh token")
            if old["revoked"]:
                self.store.revoke_family(old["family_id"])      # reuse => assume theft, kill the whole chain
                self.store.audit("refresh_reuse_detected", old["user_id"], self.ip(req), client_id=client_id)
                return self._tok_err("invalid_grant", "refresh token reuse")
            if old["expires_at"] < time.time() or not self._user_ok(old["user_id"]):
                return self._tok_err("invalid_grant", "refresh token expired or account not allowed")
            self.store.revoke_token(str(form["refresh_token"]))
            t = self.store.issue_tokens(user_id=old["user_id"], client_id=client_id, scope=old["scope"], resource=old["resource"],
                                        access_ttl=self.cfg.access_ttl_sec, refresh_ttl=self.cfg.refresh_ttl_sec, family_id=old["family_id"])
            self.store.audit("token_refreshed", old["user_id"], self.ip(req), client_id=client_id)
        else:
            return self._tok_err("unsupported_grant_type", "use authorization_code or refresh_token")
        return JSONResponse({"access_token": t["access_token"], "token_type": "Bearer", "expires_in": t["expires_in"],
                             "refresh_token": t["refresh_token"], "scope": SCOPE}, headers=NO_STORE)

    async def revoke(self, req: Request):
        form = await req.form()
        tok = str(form.get("token") or "")
        for kind in ("refresh", "access"):
            row = self.store.token(tok, kind)
            if row and row["client_id"] == str(form.get("client_id") or row["client_id"]):
                self.store.revoke_family(row["family_id"])
                self.store.audit("token_revoked", row["user_id"], self.ip(req), client_id=row["client_id"])
        return Response(status_code=200, headers=NO_STORE)

    def _user_ok(self, user_id: str) -> bool:
        u = self.store.user(user_id)
        return bool(u) and not u["disabled"] and self.store.is_invited(u["email"])

    # ------------------------------------------------------------ MCP endpoint
    def _unauth(self, desc: str, invalid: bool) -> Response:
        hdr = f'Bearer resource_metadata="{self.prm_url}", scope="{SCOPE}"' + (f', error="invalid_token", error_description="{desc}"' if invalid else "")
        return JSONResponse({"error": "invalid_token" if invalid else "unauthorized", "error_description": desc}, 401,
                            headers={"WWW-Authenticate": hdr})

    def _authenticate(self, req: Request) -> tuple[dict | None, Response | None]:
        auth = req.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return None, self._unauth("bearer token required", False)
        row = self.store.token(auth[7:].strip(), "access")
        if not row or row["revoked"] or row["expires_at"] < time.time():
            return None, self._unauth("token invalid or expired", True)
        if row["resource"] != self.cfg.mcp_url:
            return None, self._unauth("token not issued for this resource", True)
        if not self._user_ok(row["user_id"]):
            return None, Response(status_code=403)
        return row, None

    def _origin_ok(self, req: Request) -> bool:
        origin = req.headers.get("origin")
        if not origin:
            return True
        allowed = {self.cfg.base_url, *self.cfg.allowed_origins}
        return origin.rstrip("/") in allowed

    async def mcp_delete(self, req: Request):
        tok, err = self._authenticate(req)
        if err:
            return err
        sid = req.headers.get("mcp-session-id", "")
        s = self.store.mcp_session(sid)
        if not s or s["user_id"] != tok["user_id"]:
            return Response(status_code=404)
        self.store.drop_mcp_session(sid)
        return Response(status_code=204)

    async def mcp_get(self, req: Request):
        tok, err = self._authenticate(req)
        if err:
            return err
        return Response(status_code=405, headers={"Allow": "POST, DELETE"})

    async def mcp_post(self, req: Request):
        if not self._origin_ok(req):
            return JSONResponse({"error": "origin not allowed"}, 403)
        tok, err = self._authenticate(req)
        if err:
            return err
        user_id = tok["user_id"]
        pv = req.headers.get("mcp-protocol-version")
        if pv and pv not in SUPPORTED_VERSIONS:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": f"Unsupported protocol version {pv}"}}, 400)
        sid = req.headers.get("mcp-session-id")
        if sid:
            s = self.store.mcp_session(sid)
            if not s or s["user_id"] != user_id:       # a session id never crosses users
                return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Session not found"}}, 404)
        raw = await req.body()
        if len(raw) > MAX_BODY:
            return Response(status_code=413)
        try:
            msg = json.loads(raw or b"null")
        except ValueError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, 400)
        batch = msg if isinstance(msg, list) else [msg]
        headers: dict[str, str] = {}
        outs = []
        for m in batch:
            if not isinstance(m, dict):
                outs.append({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                continue
            if "method" not in m:
                continue                                    # a response from the client; ignore
            if "id" not in m:
                continue                                    # notification
            out = await self._dispatch(m, tok, req, headers)
            outs.append(out)
        if not outs:
            return Response(status_code=202)
        return JSONResponse(outs if isinstance(msg, list) else outs[0], headers=headers)

    async def _dispatch(self, m: dict, tok: dict, req: Request, headers: dict) -> dict:
        mid, method, params = m.get("id"), m.get("method"), m.get("params") or {}

        def ok(result):
            return {"jsonrpc": "2.0", "id": mid, "result": result}

        def err(code, text):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

        if method == "initialize":
            want = params.get("protocolVersion")
            ver = want if want in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
            headers["Mcp-Session-Id"] = self.store.add_mcp_session(tok["user_id"], tok["client_id"])
            return ok({"protocolVersion": ver, "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": "sunlighten-hosted", "title": "Sunlighten sauna (private beta)", "version": __version__},
                       "instructions": "Controls the saunas on the caller's linked Sunlighten account. Starting or heating "
                                       "returns a confirmation_id: always show the summary to the human and call confirm_action "
                                       "only after they explicitly approve. " + self.caps_text()})
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": self.tool_list})
        if method in ("resources/list", "prompts/list"):
            return ok({method.split("/")[0]: []})
        if method != "tools/call":
            return err(-32601, f"Method not found: {method}")
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in self.tool_names:
            return err(-32602, f"Unknown tool: {name}")
        if not isinstance(args, dict):
            return err(-32602, "arguments must be an object")
        tdef = next(t for t in self.tool_list if t["name"] == name)

        def tool_err(text):
            return ok({"content": [{"type": "text", "text": text}], "isError": True})

        unknown = set(args) - set(tdef["inputSchema"]["properties"])
        if unknown:
            return tool_err(f"Unexpected argument(s): {', '.join(sorted(unknown))}")
        missing = [r for r in tdef["inputSchema"]["required"] if args.get(r) is None]
        if missing:
            return tool_err(f"Missing required argument(s): {', '.join(missing)}")
        uid = tok["user_id"]
        wait = self.rl.hit(f"tool:{uid}", self.cfg.rl_tool_per_min)
        if not wait and name in CONTROL_TOOLS:
            wait = self.rl.hit(f"ctl:{uid}", self.cfg.rl_control_per_min)
        if wait:
            self.store.audit("rate_limited", uid, self.ip(req), tool=name)
            return tool_err(f"Rate limit reached; try again in {int(wait) + 1}s.")
        started = time.monotonic()
        try:
            us = await self.sessions.get(uid)
            async with us.lock:
                us.touch()
                out = await self.tools.call(us, name, args)
                us.touch()
            self.store.audit("tool_call", uid, self.ip(req), tool=name, args=args, ok=True, ms=int((time.monotonic() - started) * 1000))
            return ok({"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out, "isError": False})
        except (ToolError, RelinkRequired) as exc:
            self.store.audit("tool_call", uid, self.ip(req), tool=name, args=args, ok=False, error=str(exc)[:200])
            return tool_err(str(exc))
        except Exception as exc:               # never leak internals or secrets
            log.exception("tool %s failed", name)
            self.store.audit("tool_call", uid, self.ip(req), tool=name, args=args, ok=False, error=exc.__class__.__name__)
            return tool_err(f"Internal error ({exc.__class__.__name__}). Try again.")

    # ------------------------------------------------------------ misc
    async def health(self, req: Request):
        return JSONResponse({"ok": True, "version": __version__})

    async def index(self, req: Request):
        return self.html(message("Sunlighten sauna connector", "Private, invite-only beta. Add this server to your AI app as a remote MCP server: "
                                 f"{self.cfg.mcp_url}", ok=True))

    async def robots(self, req: Request):
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    def starlette(self) -> Starlette:
        @contextlib.asynccontextmanager
        async def lifespan(_app):
            self.sessions.start()
            try:
                yield
            finally:
                await self.sessions.stop()
                await self.api.aclose()

        routes = [
            Route("/", self.index), Route("/health", self.health), Route("/robots.txt", self.robots),
            Route("/.well-known/oauth-protected-resource", self.protected_resource),
            Route("/.well-known/oauth-protected-resource/mcp", self.protected_resource),
            Route("/.well-known/oauth-authorization-server", self.as_metadata),
            Route("/register", self.register, methods=["POST"]),
            Route("/authorize", self.authorize_get, methods=["GET"]),
            Route("/authorize", self.authorize_post, methods=["POST"]),
            Route("/link", self.link_get, methods=["GET"]), Route("/link", self.link_post, methods=["POST"]),
            Route("/token", self.token, methods=["POST"]), Route("/revoke", self.revoke, methods=["POST"]),
            Route("/mcp", self.mcp_post, methods=["POST"]), Route("/mcp", self.mcp_get, methods=["GET"]),
            Route("/mcp", self.mcp_delete, methods=["DELETE"]),
        ]
        return Starlette(routes=routes, lifespan=lifespan)


def create_app(cfg: Settings | None = None, **kw) -> Starlette:
    return App(cfg or Settings.from_env(), **kw).starlette()
