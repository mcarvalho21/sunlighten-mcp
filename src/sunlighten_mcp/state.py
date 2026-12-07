"""On-box state. Everything lives in one directory (SUNLIGHTEN_MCP_HOME, mode 0700):

  credentials.json   the Sunlighten token (and password only if the user opted in), mode 0600
  state.db           audit log, pending confirmations, rate-limit buckets (shared by every
                     server process on the box, so two agents can't double the limits)
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import tempfile
import threading
import time

_SECRET_KEYS = ("token", "password", "secret", "code", "verifier", "pasted", "authorization", "cookie")


def ensure_home(home: str) -> None:
    os.makedirs(home, mode=0o700, exist_ok=True)
    os.chmod(home, 0o700)


def scrub(obj):
    """Drop anything that looks secret before it reaches the audit log."""
    if isinstance(obj, dict):
        return {k: ("[redacted]" if any(s in k.lower() for s in _SECRET_KEYS) else scrub(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v) for v in obj[:50]]
    if isinstance(obj, str):
        return obj[:300]
    return obj


class Credentials:
    """credentials.json: written atomically with 0600 permissions; never logged."""

    def __init__(self, path: str):
        self.path = path

    def load(self) -> dict | None:
        try:
            with open(self.path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("token") else None

    def mtime(self) -> int:
        try:
            return os.stat(self.path).st_mtime_ns
        except OSError:
            return 0

    def save(self, data: dict) -> None:
        home = os.path.dirname(self.path)
        ensure_home(home)
        fd, tmp = tempfile.mkstemp(dir=home, prefix=".cred-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def update(self, **kw) -> None:
        cur = self.load()
        if cur is None and os.path.exists(self.path):
            raise OSError("credentials file exists but is unreadable; refusing to overwrite it")
        cur = cur or {}
        cur.update(kw)
        self.save(cur)

    def clear(self) -> bool:
        try:
            os.unlink(self.path)
            return True
        except FileNotFoundError:
            return False


SCHEMA = """
CREATE TABLE IF NOT EXISTS confirmations (
  id TEXT PRIMARY KEY, action TEXT NOT NULL, summary TEXT NOT NULL, expires_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ratelimit (key TEXT PRIMARY KEY, tokens REAL NOT NULL, ts REAL NOT NULL);
"""


class StateDb:
    def __init__(self, path: str):
        ensure_home(os.path.dirname(path))
        new = not os.path.exists(path)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        if new:
            os.chmod(path, 0o600)
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)

    def _q(self, sql, args=()):
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _x(self, sql, args=()):
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def close(self):
        with self._lock:
            self._db.close()

    # ---- audit
    def audit(self, event: str, **detail) -> None:
        self._x("INSERT INTO audit (ts,event,detail) VALUES (?,?,?)", (time.time(), event, json.dumps(scrub(detail), default=str)))

    def audit_rows(self, limit: int = 100, event: str | None = None) -> list[dict]:
        sql = "SELECT * FROM audit"
        args: list = []
        if event:
            sql += " WHERE event=?"
            args.append(event)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) | {"detail": json.loads(r["detail"])} for r in self._q(sql, args)]

    # ---- confirmations
    def add_confirmation(self, action: dict, summary: str, ttl: int) -> str:
        cid = f"cf_{secrets.token_urlsafe(9)}"
        self._x("INSERT INTO confirmations VALUES (?,?,?,?,0)", (cid, json.dumps(action), summary, time.time() + ttl))
        return cid

    def take_confirmation(self, cid: str) -> tuple[dict | None, str]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                r = self._db.execute("SELECT * FROM confirmations WHERE id=?", (cid or "",)).fetchall()
                if not r:
                    return None, "Unknown confirmation_id."
                row = dict(r[0])
                if row["used"]:
                    return None, "That confirmation was already used."
                if row["expires_at"] < time.time():
                    return None, "That confirmation expired. Ask again."
                self._db.execute("UPDATE confirmations SET used=1 WHERE id=?", (cid,))
                row["action"] = json.loads(row["action"])
                return row, ""
            finally:
                self._db.execute("COMMIT")

    def purge(self) -> None:
        now = time.time()
        self._x("DELETE FROM confirmations WHERE expires_at<?", (now - 3600,))
        self._x("DELETE FROM audit WHERE ts<?", (now - 180 * 86400,))

    # ---- rate limits (token bucket shared across processes)
    def rate_hit(self, key: str, per_min: int, cost: float = 1.0) -> float:
        """Spend `cost`. Returns 0 if allowed, else seconds until allowed."""
        rate, cap = per_min / 60.0, float(per_min)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                now = time.time()
                r = self._db.execute("SELECT tokens, ts FROM ratelimit WHERE key=?", (key,)).fetchone()
                tokens = cap if r is None else min(cap, r["tokens"] + max(0.0, now - r["ts"]) * rate)
                if tokens < cost:
                    self._db.execute("INSERT OR REPLACE INTO ratelimit VALUES (?,?,?)", (key, tokens, now))
                    return (cost - tokens) / rate
                self._db.execute("INSERT OR REPLACE INTO ratelimit VALUES (?,?,?)", (key, tokens - cost, now))
                return 0.0
            finally:
                self._db.execute("COMMIT")
