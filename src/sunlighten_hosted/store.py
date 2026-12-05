"""SQLite persistence. Secrets are stored only as SHA-256 hashes (OAuth tokens/codes) or
envelope-encrypted blobs (Sunlighten credentials)."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS invites (email TEXT PRIMARY KEY, note TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, sunlighten_user_id TEXT NOT NULL,
  created_at REAL NOT NULL, disabled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS links (
  user_id TEXT PRIMARY KEY REFERENCES users(id), blob TEXT NOT NULL, status TEXT NOT NULL,
  method TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS clients (client_id TEXT PRIMARY KEY, metadata TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS auth_requests (
  id TEXT PRIMARY KEY, csrf TEXT NOT NULL, client_id TEXT NOT NULL, redirect_uri TEXT NOT NULL, state TEXT,
  code_challenge TEXT NOT NULL, scope TEXT NOT NULL, resource TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS auth_codes (
  code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, user_id TEXT NOT NULL, redirect_uri TEXT NOT NULL,
  code_challenge TEXT NOT NULL, scope TEXT NOT NULL, resource TEXT NOT NULL, expires_at REAL NOT NULL,
  used INTEGER NOT NULL DEFAULT 0, family_id TEXT);
CREATE TABLE IF NOT EXISTS tokens (
  token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL, user_id TEXT NOT NULL, client_id TEXT NOT NULL,
  scope TEXT NOT NULL, resource TEXT NOT NULL, family_id TEXT NOT NULL, expires_at REAL NOT NULL,
  revoked INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS tokens_family ON tokens(family_id);
CREATE INDEX IF NOT EXISTS tokens_user ON tokens(user_id);
CREATE TABLE IF NOT EXISTS confirmations (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, action TEXT NOT NULL, summary TEXT NOT NULL,
  expires_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS mcp_sessions (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, client_id TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, user_id TEXT, event TEXT NOT NULL,
  ip TEXT, detail TEXT NOT NULL);
"""

_SECRET_KEYS = ("token", "password", "secret", "code", "verifier", "pasted", "authorization", "cookie")


def h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_id(prefix: str, nbytes: int = 18) -> str:
    return f"{prefix}_{secrets.token_urlsafe(nbytes)}"


def scrub(obj):
    """Drop anything that looks secret before it reaches the audit log."""
    if isinstance(obj, dict):
        return {k: ("[redacted]" if any(s in k.lower() for s in _SECRET_KEYS) else scrub(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v) for v in obj[:50]]
    if isinstance(obj, str):
        return obj[:300]
    return obj


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            if path != ":memory:":
                self._db.execute("PRAGMA journal_mode=WAL")
                os.chmod(path, 0o600)
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript(SCHEMA)

    def _q(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _x(self, sql: str, args=()) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def close(self):
        with self._lock:
            self._db.close()

    # ---- invites
    def invite(self, email: str, note: str = "") -> None:
        self._x("INSERT OR REPLACE INTO invites VALUES (?,?,?)", (email.strip().lower(), note, time.time()))

    def uninvite(self, email: str) -> bool:
        return self._x("DELETE FROM invites WHERE email=?", (email.strip().lower(),)) > 0

    def is_invited(self, email: str | None) -> bool:
        return bool(email) and bool(self._q("SELECT 1 FROM invites WHERE email=?", (email.strip().lower(),)))

    def invites(self) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM invites ORDER BY email")]

    # ---- users & links
    def upsert_user(self, email: str, sunlighten_user_id: str) -> str:
        email = email.strip().lower()
        with self._lock:
            row = self._q("SELECT id FROM users WHERE email=?", (email,))
            if row:
                self._x("UPDATE users SET sunlighten_user_id=? WHERE id=?", (sunlighten_user_id, row[0]["id"]))
                return row[0]["id"]
            uid = new_id("u", 12)
            self._x("INSERT INTO users (id,email,sunlighten_user_id,created_at) VALUES (?,?,?,?)",
                    (uid, email, sunlighten_user_id, time.time()))
            return uid

    def user(self, user_id: str) -> dict | None:
        r = self._q("SELECT * FROM users WHERE id=?", (user_id,))
        return dict(r[0]) if r else None

    def user_by_email(self, email: str) -> dict | None:
        r = self._q("SELECT * FROM users WHERE email=?", (email.strip().lower(),))
        return dict(r[0]) if r else None

    def users(self) -> list[dict]:
        return [dict(r) for r in self._q(
            "SELECT u.id,u.email,u.disabled,u.created_at,l.status,l.method,l.updated_at FROM users u LEFT JOIN links l ON l.user_id=u.id ORDER BY u.email")]

    def set_disabled(self, user_id: str, disabled: bool) -> None:
        self._x("UPDATE users SET disabled=? WHERE id=?", (1 if disabled else 0, user_id))

    def save_link(self, user_id: str, blob: str, method: str, status: str = "active") -> None:
        self._x("INSERT OR REPLACE INTO links VALUES (?,?,?,?,?)", (user_id, blob, status, method, time.time()))

    def link(self, user_id: str) -> dict | None:
        r = self._q("SELECT * FROM links WHERE user_id=?", (user_id,))
        return dict(r[0]) if r else None

    def set_link_status(self, user_id: str, status: str) -> None:
        self._x("UPDATE links SET status=?, updated_at=? WHERE user_id=?", (status, time.time(), user_id))

    # ---- OAuth clients
    def add_client(self, metadata: dict) -> str:
        cid = new_id("c", 16)
        self._x("INSERT INTO clients VALUES (?,?,?)", (cid, json.dumps(metadata), time.time()))
        return cid

    def client(self, client_id: str) -> dict | None:
        r = self._q("SELECT metadata FROM clients WHERE client_id=?", (client_id or "",))
        return json.loads(r[0]["metadata"]) if r else None

    def client_count(self) -> int:
        return self._q("SELECT COUNT(*) n FROM clients")[0]["n"]

    # ---- pending authorization requests
    def add_auth_request(self, **kw) -> tuple[str, str]:
        rid, csrf = new_id("ar", 18), secrets.token_urlsafe(18)
        self._x("INSERT INTO auth_requests VALUES (?,?,?,?,?,?,?,?,?)",
                (rid, csrf, kw["client_id"], kw["redirect_uri"], kw.get("state"), kw["code_challenge"],
                 kw["scope"], kw["resource"], time.time() + 600))
        return rid, csrf

    def auth_request(self, rid: str) -> dict | None:
        r = self._q("SELECT * FROM auth_requests WHERE id=? AND expires_at>?", (rid or "", time.time()))
        return dict(r[0]) if r else None

    def drop_auth_request(self, rid: str) -> None:
        self._x("DELETE FROM auth_requests WHERE id=?", (rid,))

    # ---- auth codes
    def add_code(self, *, client_id, user_id, redirect_uri, code_challenge, scope, resource, ttl=60) -> str:
        code = secrets.token_urlsafe(32)
        self._x("INSERT INTO auth_codes VALUES (?,?,?,?,?,?,?,?,0,NULL)",
                (h(code), client_id, user_id, redirect_uri, code_challenge, scope, resource, time.time() + ttl))
        return code

    def consume_code(self, code: str) -> tuple[dict | None, bool]:
        """Return (row, replayed). A replayed code revokes tokens it minted (RFC 6749 4.1.2)."""
        with self._lock:
            r = self._q("SELECT * FROM auth_codes WHERE code_hash=?", (h(code or ""),))
            if not r:
                return None, False
            row = dict(r[0])
            if row["used"]:
                if row["family_id"]:
                    self.revoke_family(row["family_id"])
                return None, True
            self._x("UPDATE auth_codes SET used=1 WHERE code_hash=?", (row["code_hash"],))
            return (row if row["expires_at"] > time.time() else None), False

    def mark_code_family(self, code_hash: str, family_id: str) -> None:
        self._x("UPDATE auth_codes SET family_id=? WHERE code_hash=?", (family_id, code_hash))

    # ---- tokens
    def issue_tokens(self, *, user_id, client_id, scope, resource, access_ttl, refresh_ttl, family_id=None) -> dict:
        fam = family_id or new_id("f", 12)
        access, refresh, now = secrets.token_urlsafe(32), secrets.token_urlsafe(40), time.time()
        with self._lock:
            self._x("INSERT INTO tokens VALUES (?,?,?,?,?,?,?,?,0,?)",
                    (h(access), "access", user_id, client_id, scope, resource, fam, now + access_ttl, now))
            self._x("INSERT INTO tokens VALUES (?,?,?,?,?,?,?,?,0,?)",
                    (h(refresh), "refresh", user_id, client_id, scope, resource, fam, now + refresh_ttl, now))
        return {"access_token": access, "refresh_token": refresh, "expires_in": access_ttl, "family_id": fam}

    def token(self, value: str, kind: str) -> dict | None:
        r = self._q("SELECT * FROM tokens WHERE token_hash=? AND kind=?", (h(value or ""), kind))
        return dict(r[0]) if r else None

    def revoke_token(self, value: str) -> None:
        self._x("UPDATE tokens SET revoked=1 WHERE token_hash=?", (h(value or ""),))

    def revoke_family(self, family_id: str) -> None:
        self._x("UPDATE tokens SET revoked=1 WHERE family_id=?", (family_id,))

    def revoke_user(self, user_id: str) -> int:
        self._x("DELETE FROM mcp_sessions WHERE user_id=?", (user_id,))
        return self._x("UPDATE tokens SET revoked=1 WHERE user_id=? AND revoked=0", (user_id,))

    # ---- confirmations
    def add_confirmation(self, user_id: str, action: dict, summary: str, ttl: int) -> str:
        cid = new_id("cf", 9)
        self._x("INSERT INTO confirmations VALUES (?,?,?,?,?,0)", (cid, user_id, json.dumps(action), summary, time.time() + ttl))
        return cid

    def take_confirmation(self, cid: str, user_id: str) -> tuple[dict | None, str]:
        with self._lock:
            r = self._q("SELECT * FROM confirmations WHERE id=? AND user_id=?", (cid or "", user_id))
            if not r:
                return None, "Unknown confirmation_id."
            row = dict(r[0])
            if row["used"]:
                return None, "That confirmation was already used."
            if row["expires_at"] < time.time():
                return None, "That confirmation expired. Ask again."
            self._x("UPDATE confirmations SET used=1 WHERE id=?", (cid,))
            row["action"] = json.loads(row["action"])
            return row, ""

    # ---- MCP sessions
    def add_mcp_session(self, user_id: str, client_id: str) -> str:
        sid = secrets.token_urlsafe(24)
        self._x("INSERT INTO mcp_sessions VALUES (?,?,?,?)", (sid, user_id, client_id, time.time()))
        return sid

    def mcp_session(self, sid: str) -> dict | None:
        r = self._q("SELECT * FROM mcp_sessions WHERE id=?", (sid or "",))
        return dict(r[0]) if r else None

    def drop_mcp_session(self, sid: str) -> None:
        self._x("DELETE FROM mcp_sessions WHERE id=?", (sid,))

    # ---- audit
    def audit(self, event: str, user_id: str | None = None, ip: str | None = None, **detail) -> None:
        self._x("INSERT INTO audit (ts,user_id,event,ip,detail) VALUES (?,?,?,?,?)",
                (time.time(), user_id, event, ip, json.dumps(scrub(detail), default=str)))

    def audit_rows(self, limit: int = 100, user_id: str | None = None, event: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM audit WHERE 1=1", []
        if user_id:
            sql += " AND user_id=?"; args.append(user_id)
        if event:
            sql += " AND event=?"; args.append(event)
        sql += " ORDER BY id DESC LIMIT ?"; args.append(limit)
        return [dict(r) | {"detail": json.loads(r["detail"])} for r in self._q(sql, args)]

    def purge_expired(self) -> None:
        now = time.time()
        with self._lock:
            self._x("DELETE FROM auth_requests WHERE expires_at<?", (now,))
            self._x("DELETE FROM auth_codes WHERE expires_at<?", (now - 86400,))
            self._x("DELETE FROM confirmations WHERE expires_at<?", (now - 3600,))
            self._x("DELETE FROM tokens WHERE expires_at<?", (now - 86400,))
