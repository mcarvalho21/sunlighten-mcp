"""Operator CLI: invites, users, revocation, audit log, key generation.

  sunlighten-admin invite add someone@example.com [--note "..."]
  sunlighten-admin invite remove someone@example.com
  sunlighten-admin invite list
  sunlighten-admin users
  sunlighten-admin disable someone@example.com      # also revokes their tokens
  sunlighten-admin enable someone@example.com
  sunlighten-admin revoke someone@example.com       # sign out every client
  sunlighten-admin audit [--limit 50] [--email ...] [--event ...]
  sunlighten-admin gen-master-key [--kid k1]        # prints a NEW key spec; put it in your secret store
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from .kms import generate_local_key
from .store import Store


def _store() -> Store:
    data = os.environ.get("SH_DATA_DIR") or "./data"
    return Store(os.path.join(data, "sunlighten-hosted.db"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sunlighten-admin", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    inv = sub.add_parser("invite")
    inv.add_argument("action", choices=["add", "remove", "list"])
    inv.add_argument("email", nargs="?")
    inv.add_argument("--note", default="")
    sub.add_parser("users")
    for name in ("disable", "enable", "revoke"):
        sub.add_parser(name).add_argument("email")
    au = sub.add_parser("audit")
    au.add_argument("--limit", type=int, default=50)
    au.add_argument("--email")
    au.add_argument("--event")
    gk = sub.add_parser("gen-master-key")
    gk.add_argument("--kid", default=time.strftime("k%Y%m%d"))
    a = ap.parse_args(argv)

    if a.cmd == "gen-master-key":
        print(f"SH_LOCAL_MASTER_KEYS={a.kid}:{generate_local_key()}")
        print("# Store this in your secret manager. Prepend new keys to rotate; keep old ones to read old records.", file=sys.stderr)
        return 0
    st = _store()
    if a.cmd == "invite":
        if a.action == "list":
            for r in st.invites():
                print(f"{r['email']}\t{r['note']}")
            return 0
        if not a.email:
            ap.error("email required")
        if a.action == "add":
            st.invite(a.email, a.note)
            st.audit("invite_added", None, "cli", email=a.email.lower())
        else:
            ok = st.uninvite(a.email)
            u = st.user_by_email(a.email)
            if u:
                st.revoke_user(u["id"])
            st.audit("invite_removed", u["id"] if u else None, "cli", email=a.email.lower())
            print("removed" if ok else "not found")
        return 0
    if a.cmd == "users":
        for u in st.users():
            print(f"{u['email']}\t{u['id']}\tlink={u['status']}\tvia={u['method']}\t{'DISABLED' if u['disabled'] else 'active'}")
        return 0
    if a.cmd in ("disable", "enable", "revoke"):
        u = st.user_by_email(a.email)
        if not u:
            print("no such user", file=sys.stderr)
            return 1
        if a.cmd != "enable":
            n = st.revoke_user(u["id"])
            print(f"revoked {n} tokens")
        if a.cmd in ("disable", "enable"):
            st.set_disabled(u["id"], a.cmd == "disable")
        st.audit(f"user_{a.cmd}", u["id"], "cli")
        return 0
    if a.cmd == "audit":
        uid = None
        if a.email:
            u = st.user_by_email(a.email)
            uid = u["id"] if u else "none"
        for r in reversed(st.audit_rows(a.limit, uid, a.event)):
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"]))
            print(f"{ts}\t{r['event']}\t{r['user_id'] or '-'}\t{r['ip'] or '-'}\t{json.dumps(r['detail'])}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
