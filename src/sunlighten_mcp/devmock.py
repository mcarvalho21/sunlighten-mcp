"""MOCK Sunlighten cloud for tests and local dev. Never talks to the real Sunlighten.

Serves, on one port:
  POST /auth/login                 email+password login
  GET  /auth/google?email=...      fake Google sign-in, shows the sunlighten:// link to paste
  POST /api/users/v2/getDetails    account details (purchases = saunas)
  POST /gql/v1/graphql             customprograms / scheduleprograms
  WS   /mqtt                       MQTT 3.1.1 broker (subprotocol "mqtt") with per-account ACLs,
                                   plus a simulated sauna tablet per sauna id
Tokens are HMAC-signed JWT-shaped strings, so tampering with claims is rejected like a real API.

Run:  python -m sunlighten_mcp.devmock --port 9900
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import struct
import time
from dataclasses import dataclass, field

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from .sunlighten import protocol as P

MOCK_SECRET = b"dev-only-mock-secret-not-real-000"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


@dataclass
class Account:
    email: str
    user_id: str
    password: str | None            # None = Google-only account
    saunas: dict[str, str]          # itemId -> saunaName
    custom_programs: list[dict] = field(default_factory=list)


@dataclass
class SimSauna:
    item_id: str
    online: bool = True
    state: dict = field(default_factory=dict)


class MockSunlighten:
    def __init__(self, secret: bytes | None = None):
        self.secret = secret or os.urandom(32)
        self.accounts: dict[str, Account] = {}
        self.saunas: dict[str, SimSauna] = {}           # normalized id -> sim
        self.revoked_before: dict[str, float] = {}      # email -> tokens issued before this are invalid
        self.commands: list[dict] = []                  # every command a tablet received
        self.acl_violations: list[dict] = []
        self.connections: dict[int, dict] = {}          # live MQTT connections
        self.connect_count = 0
        self.details_calls: list[str] = []
        self.idor_vulnerable = False                    # simulate an upstream that trusts emailId in the body
        self._subs: dict[str, set[int]] = {}
        self._ws: dict[int, WebSocket] = {}
        self._next = 1

    # ---- fixtures
    def add_account(self, email, user_id, password, saunas: dict[str, str], custom_programs=None):
        acct = Account(email.lower(), user_id, password, saunas, custom_programs or [])
        self.accounts[acct.email] = acct
        for item in saunas:
            sid = P.normalize_sauna_id(item)
            self.saunas[sid] = SimSauna(item, True, P.default_wire_state(sid, acct.email))
        return acct

    def mint(self, email: str, ttl: int = 3600) -> str:
        a = self.accounts[email.lower()]
        hdr = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
        body = _b64(json.dumps({"emailId": a.email, "userId": a.user_id, "iat": time.time(), "exp": time.time() + ttl}).encode())
        sig = _b64(hmac.new(self.secret, f"{hdr}.{body}".encode(), hashlib.sha256).digest())
        return f"{hdr}.{body}.{sig}"

    def google_redirect(self, email: str) -> str:
        a = self.accounts[email.lower()]
        return f"sunlighten://login?token={self.mint(email)}&emailId={a.email}&uuid={a.user_id}"

    def expire_tokens(self, email: str) -> None:
        self.revoked_before[email.lower()] = time.time() + 0.001

    def verify(self, token: str) -> Account | None:
        try:
            hdr, body, sig = token.split(".")
        except (ValueError, AttributeError):
            return None
        want = _b64(hmac.new(self.secret, f"{hdr}.{body}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(want, sig):
            return None
        claims = P.decode_jwt_claims(token)
        a = self.accounts.get(str(claims.get("emailId", "")).lower())
        if not a or claims.get("exp", 0) < time.time() or claims.get("iat", 0) < self.revoked_before.get(a.email, 0):
            return None
        return a

    def owns(self, acct: Account, sid: str) -> bool:
        return any(P.normalize_sauna_id(i) == sid for i in acct.saunas)

    # ---- HTTP
    def _bearer(self, req: Request) -> Account | None:
        h = req.headers.get("authorization", "")
        return self.verify(h[7:]) if h.lower().startswith("bearer ") else None

    async def login(self, req: Request):
        b = await req.json()
        a = self.accounts.get(str(b.get("emailId", "")).lower())
        if not a:
            return JSONResponse({"result": False, "value": "User not found"})
        if a.password is None:
            return JSONResponse({"result": False, "value": "No password is linked to the user"})
        if not hmac.compare_digest(str(b.get("password", "")), a.password):
            return JSONResponse({"result": False, "value": "Invalid email or password"})
        return JSONResponse({"result": True, "token": self.mint(a.email), "userId": a.user_id})

    async def google(self, req: Request):
        email = req.query_params.get("email", "")
        if email.lower() not in self.accounts:
            return HTMLResponse("<p>MOCK Google sign-in. Add ?email=you@example.com (a mock account).</p>")
        link = self.google_redirect(email)
        return HTMLResponse(f"<p>MOCK Google sign-in done. Copy this link:</p><textarea cols=100 rows=4>{link}</textarea>")

    async def details(self, req: Request):
        a = self._bearer(req)
        if not a:
            return JSONResponse({"message": "Unauthorized"}, 401)
        b = await req.json()
        if self.idor_vulnerable and str(b.get("emailId", "")).lower() in self.accounts:
            a = self.accounts[str(b["emailId"]).lower()]
        self.details_calls.append(a.email)
        return JSONResponse({"result": True, "value": {
            "emailId": a.email, "userId": a.user_id, "firstName": "Mock", "lastName": a.email.split("@")[0],
            "temperatureUnits": "F", "LIGHTS_LOGIC": [],
            "purchases": [{"itemId": i, "saunaName": n, "modelName": "MOCK mPulse"} for i, n in a.saunas.items()]}})

    async def graphql(self, req: Request):
        a = self._bearer(req)
        if not a:
            return JSONResponse({"errors": [{"message": "unauthorized"}]}, 401)
        q = (await req.json()).get("query", "")
        if "customprograms" in q:
            return JSONResponse({"data": {"customprograms": a.custom_programs}})
        if "scheduleprograms" in q:
            return JSONResponse({"data": {"scheduleprograms": []}})
        return JSONResponse({"errors": [{"message": "unknown query"}]}, 400)

    # ---- MQTT broker
    async def _send(self, cid: int, pkt: bytes) -> None:
        ws = self._ws.get(cid)
        if ws:
            try:
                await ws.send_bytes(pkt)
            except Exception:
                pass

    async def _deliver(self, topic: str, payload: dict) -> None:
        pkt = P.build_publish(topic, json.dumps(payload).encode())
        for cid in list(self._subs.get(topic, ())):
            await self._send(cid, pkt)

    async def _tablet(self, sid: str, msg: dict, acct: Account) -> None:
        sim = self.saunas.get(sid)
        if not sim or not sim.online:
            return
        cmd = msg.get("cmd")
        raw_st = msg.get("state")
        st: dict = raw_st if isinstance(raw_st, dict) else {}
        if cmd == "set_initialState":
            await self._deliver(f"acp/{sid}/out", {"cmd": "set_initialState", "state": sim.state,
                                                   "deviceInfo": {"appVersion": "mock-1.0", "localIp": "10.0.0.9"}})
            return
        self.commands.append({"sauna_id": sid, "cmd": cmd, "by": acct.email, "state": st, "ts": time.time()})
        if cmd == "set_stopProgram":
            sim.state["Program"] = P.default_wire_state(sid, acct.email)["Program"]
        elif cmd == "set_internalExternalLight":
            sim.state["lights"] = P.norm_lights(st.get("lights"), sim.state.get("lights"))
        elif cmd in ("set_startProgram", "set_updateTemperature", "set_startProgramImmediately"):
            sim.state = P.clone_wire_state(st, sid, acct.email)
            sim.state["CabinTemperature"] = 38
        await self._deliver(f"acp/{sid}/out", {"cmd": cmd, "state": sim.state})

    async def mqtt(self, ws: WebSocket):
        await ws.accept(subprotocol="mqtt" if "mqtt" in ws.scope.get("subprotocols", []) else None)
        cid, self._next = self._next, self._next + 1
        acct: Account | None = None
        buf = bytearray()
        try:
            while True:
                data = await ws.receive_bytes()
                buf.extend(data)
                for ptype, flags, body in P.split_packets(buf):
                    if ptype == 1:      # CONNECT
                        pos = 2 + struct.unpack("!H", body[:2])[0] + 4
                        fields = []
                        while pos < len(body):
                            n = struct.unpack("!H", body[pos:pos + 2])[0]
                            fields.append(body[pos + 2: pos + 2 + n].decode())
                            pos += 2 + n
                        acct = self.verify(fields[-1] if fields else "")
                        if not acct:
                            await ws.send_bytes(bytes([0x20, 2, 0, 5]))
                            await ws.close()
                            return
                        self._ws[cid] = ws
                        self.connect_count += 1
                        self.connections[cid] = {"email": acct.email, "client_id": fields[0] if fields else ""}
                        await ws.send_bytes(bytes([0x20, 2, 0, 0]))
                    elif acct is None:
                        await ws.close()
                        return
                    elif ptype == 8:    # SUBSCRIBE
                        pid = struct.unpack("!H", body[:2])[0]
                        tlen = struct.unpack("!H", body[2:4])[0]
                        topic = body[4:4 + tlen].decode()
                        parts = topic.split("/")
                        allowed = len(parts) == 3 and parts[0] == "acp" and self.owns(acct, parts[1])
                        if allowed:
                            self._subs.setdefault(topic, set()).add(cid)
                        else:
                            self.acl_violations.append({"by": acct.email, "op": "subscribe", "topic": topic})
                        await ws.send_bytes(bytes([0x90, 3]) + struct.pack("!H", pid) + bytes([0 if allowed else 0x80]))
                    elif ptype == 3:    # PUBLISH
                        parsed = P.parse_publish(flags, body)
                        if not parsed:
                            continue
                        topic, _pid, payload = parsed
                        parts = topic.split("/")
                        if len(parts) != 3 or parts[0] != "acp" or not self.owns(acct, parts[1]) or parts[2] != "in":
                            self.acl_violations.append({"by": acct.email, "op": "publish", "topic": topic})
                            continue
                        try:
                            msg = json.loads(payload)
                        except ValueError:
                            continue
                        await self._tablet(parts[1], msg, acct)
                    elif ptype == 12:   # PINGREQ
                        await ws.send_bytes(P.PINGRESP)
                    elif ptype == 14:   # DISCONNECT
                        await ws.close()
                        return
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            self._ws.pop(cid, None)
            self.connections.pop(cid, None)
            for subs in self._subs.values():
                subs.discard(cid)

    async def debug(self, req: Request):
        """Test-only introspection (the mock is never deployed)."""
        return JSONResponse({"commands": self.commands, "acl_violations": self.acl_violations,
                             "connections": list(self.connections.values()), "connect_count": self.connect_count})

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/_mock/state", self.debug),
            Route("/auth/login", self.login, methods=["POST"]), Route("/auth/google", self.google),
            Route("/api/users/v2/getDetails", self.details, methods=["POST"]),
            Route("/gql/v1/graphql", self.graphql, methods=["POST"]),
            WebSocketRoute("/mqtt", self.mqtt),
        ])


def demo_mock() -> MockSunlighten:
    m = MockSunlighten(secret=MOCK_SECRET)
    m.add_account("alice@example.com", "user-alice", None, {"SL-ALICE-0001": "Alice Garage Sauna"},
                  [{"id": "cp1", "name": "Evening Wind-down", "duration_in_min": 35, "temp": 57, "segments": {}}])
    m.add_account("bob@example.com", "user-bob", "bob-dev-password", {"SL-BOB-0002": "Bob Sauna"})
    return m


def main() -> None:
    import uvicorn
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9900)
    a = ap.parse_args()
    print(f"MOCK Sunlighten on http://{a.host}:{a.port}  (accounts: alice@example.com [Google], bob@example.com [password: bob-dev-password])")
    uvicorn.run(demo_mock().app(), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
