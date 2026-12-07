"""sunlighten-mcp: sign in, run the MCP server, and manage it.

  sunlighten-mcp sign-in --google            # reads SUNLIGHTEN_REDIRECT_URL (captured redirect), or stdin
  sunlighten-mcp sign-in --email you@x.com   # reads the password from stdin; --remember to auto-renew
  sunlighten-mcp sign-out
  sunlighten-mcp status [--json]             # local only: signed in? as whom? server running?
  sunlighten-mcp saunas                      # read-only: list saunas (contacts Sunlighten, never controls)
  sunlighten-mcp stdio                       # MCP over stdio (what a bot registers)
  sunlighten-mcp serve                       # MCP over localhost HTTP, foreground
  sunlighten-mcp start|stop|restart          # MCP over localhost HTTP, background (idempotent)
  sunlighten-mcp audit [--limit N]
  sunlighten-mcp doctor
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import signal
import stat
import subprocess
import sys
import time
import urllib.request

from . import __version__
from .config import ConfigError, Settings
from .linking import LinkError, verify_google_paste, verify_password
from .state import Credentials, StateDb, ensure_home
from .sunlighten.api import SunlightenApi

REDIRECT_ENV = "SUNLIGHTEN_REDIRECT_URL"


def _read_secret(prompt: str) -> str:
    if sys.stdin.isatty():
        return getpass.getpass(prompt)
    return sys.stdin.read().strip()


def google_link_text() -> str:
    """Prefer SUNLIGHTEN_REDIRECT_URL so the captured redirect never appears in a command line or chat."""
    text = (os.environ.get(REDIRECT_ENV) or "").strip()
    if text:
        return text
    return _read_secret("Sunlighten Google redirect or token: ")


async def do_sign_in(cfg: Settings, *, google_text: str | None = None, email: str | None = None,
                     password: str | None = None, remember: bool = False) -> dict:
    api = SunlightenApi(cfg.auth_url, cfg.api_url, cfg.gql_url)
    try:
        if google_text is not None:
            acct = await verify_google_paste(api, google_text)
        else:
            acct = await verify_password(api, email or "", password or "", remember)
    finally:
        await api.aclose()
    data = {"token": acct.token, "email": acct.email, "user_id": acct.sunlighten_user_id, "method": acct.method,
            "status": "active", "signed_in_at": time.time()}
    if acct.password:
        data["password"] = acct.password
    Credentials(cfg.creds_path).save(data)
    db = StateDb(cfg.db_path)
    db.audit("signed_in", method=acct.method, email=acct.email, remembered_password=bool(acct.password))
    db.close()
    return {"signed_in": True, "email": acct.email, "method": acct.method, "remembers_password": bool(acct.password)}


async def list_saunas_readonly(cfg: Settings) -> dict:
    from .server import Dispatcher
    d = Dispatcher(cfg)
    try:
        r = await d.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_saunas", "arguments": {}}})
    finally:
        await d.close()
    if not r or "result" not in r:
        return {"ok": False, "result": "no response"}
    res = r["result"]
    return {"ok": not res["isError"], "result": res.get("structuredContent") or res["content"][0]["text"]}


# ------------------------------------------------------------------ background HTTP server
def _pidfile(cfg):
    return os.path.join(cfg.home, "server.pid")


def _running_pid(cfg) -> int | None:
    try:
        pid = int(open(_pidfile(cfg)).read().strip())
        os.kill(pid, 0)
        cmd = open(f"/proc/{pid}/cmdline", "rb").read().decode(errors="replace")
        return pid if "sunlighten_mcp" in cmd and "serve" in cmd else None
    except (OSError, ValueError):
        return None


def _health(cfg, timeout=2.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{cfg.http_port}/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def start(cfg) -> str:
    if _running_pid(cfg) and _health(cfg):
        return f"already running on http://127.0.0.1:{cfg.http_port}/mcp"
    stop(cfg)
    ensure_home(cfg.home)
    log = open(os.path.join(cfg.home, "server.log"), "ab")
    p = subprocess.Popen([sys.executable, "-m", "sunlighten_mcp", "serve"], stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                         start_new_session=True, env=os.environ.copy())
    open(_pidfile(cfg), "w").write(str(p.pid))
    for _ in range(50):
        if _health(cfg):
            return f"started on http://127.0.0.1:{cfg.http_port}/mcp (pid {p.pid})"
        if p.poll() is not None:
            break
        time.sleep(0.2)
    raise SystemExit(f"server failed to start; see {os.path.join(cfg.home, 'server.log')}")


def stop(cfg) -> str:
    pid = _running_pid(cfg)
    if not pid:
        try:
            os.unlink(_pidfile(cfg))
        except OSError:
            pass
        return "not running"
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        try:
            os.kill(pid, 0)
            time.sleep(0.1)
        except OSError:
            break
    else:
        os.kill(pid, signal.SIGKILL)
    try:
        os.unlink(_pidfile(cfg))
    except OSError:
        pass
    return "stopped"


def status(cfg) -> dict:
    c = Credentials(cfg.creds_path).load()
    mode = None
    if os.path.exists(cfg.creds_path):
        mode = oct(stat.S_IMODE(os.stat(cfg.creds_path).st_mode))
    return {"version": __version__, "home": cfg.home,
            "account": ({"signed_in": True, "email": c.get("email"), "method": c.get("method"), "status": c.get("status", "active"),
                         "remembers_password": bool(c.get("password"))} if c else {"signed_in": False}),
            "credentials_file_mode": mode,
            "google_sign_in_url": f"{cfg.auth_url}/google",
            "http_server": {"running": bool(_running_pid(cfg)) and _health(cfg), "url": f"http://127.0.0.1:{cfg.http_port}/mcp"},
            "safety_caps": {"max_temp_f": cfg.max_temp_f, "max_duration_min": cfg.max_duration_min, "max_preheat_min": cfg.max_preheat_min}}


def doctor(cfg) -> list[str]:
    out = []
    out.append(f"python {sys.version.split()[0]} at {sys.executable}")
    out.append(f"home {cfg.home} exists={os.path.isdir(cfg.home)} mode={oct(stat.S_IMODE(os.stat(cfg.home).st_mode)) if os.path.isdir(cfg.home) else '-'}")
    if os.path.exists(cfg.creds_path):
        m = stat.S_IMODE(os.stat(cfg.creds_path).st_mode)
        out.append(f"credentials mode={oct(m)} {'OK' if m == 0o600 else 'TOO OPEN: run chmod 600'}")
        c = Credentials(cfg.creds_path).load() or {}
        out.append(f"signed in as {c.get('email')} ({c.get('method')}), status={c.get('status', 'active')}" if c.get("token")
                   else "credentials file unreadable or empty: run sunlighten-mcp sign-in")
    else:
        out.append("credentials: not signed in (run sunlighten-mcp sign-in)")
    launcher = os.path.join(cfg.home, "bin", "sunlighten-mcp")
    out.append(f"launcher {launcher} {'OK' if os.access(launcher, os.X_OK) else 'missing: run install.sh'}")
    rp = os.path.join(cfg.home, "repo-path")
    if os.path.exists(rp):
        repo = open(rp).read().strip()
        out.append(f"checkout {repo} {'OK' if os.path.exists(os.path.join(repo, 'install.sh')) else 'MISSING: re-clone it'}")
    out.append(f"upstream: {cfg.api_url} | {cfg.mqtt_url}")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sunlighten-mcp", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    si = sub.add_parser("sign-in", help="link your Sunlighten account")
    g = si.add_mutually_exclusive_group(required=True)
    g.add_argument("--google", action="store_true", help=f"read the captured Google redirect from ${REDIRECT_ENV}, or from stdin if unset")
    g.add_argument("--email", help="email+password sign-in; password is read from stdin")
    si.add_argument("--remember", action="store_true", help="also store the password (0600 file) so expired tokens renew automatically")
    sub.add_parser("sign-out")
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")
    sub.add_parser("saunas")
    sub.add_parser("stdio")
    sub.add_parser("serve")
    for n in ("start", "stop", "restart"):
        sub.add_parser(n)
    au = sub.add_parser("audit")
    au.add_argument("--limit", type=int, default=30)
    sub.add_parser("doctor")
    sub.add_parser("version")
    a = ap.parse_args(argv)

    try:
        cfg = Settings.from_env()
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(level=os.environ.get("SUNLIGHTEN_LOG_LEVEL", "WARNING"), stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")

    if a.cmd == "version":
        print(__version__)
    elif a.cmd == "sign-in":
        try:
            if a.google:
                text = google_link_text()
                r = asyncio.run(do_sign_in(cfg, google_text=text))
            else:
                pw = _read_secret("Sunlighten password: ")
                r = asyncio.run(do_sign_in(cfg, email=a.email, password=pw, remember=a.remember))
        except LinkError as exc:
            print(f"sign-in failed: {exc}", file=sys.stderr)
            return 1
        print(f"signed in as {r['email']} ({r['method']})")
    elif a.cmd == "sign-out":
        removed = Credentials(cfg.creds_path).clear()
        db = StateDb(cfg.db_path)
        db.audit("signed_out")
        db.close()
        print("signed out" if removed else "was not signed in")
    elif a.cmd == "status":
        s = status(cfg)
        if a.json:
            print(json.dumps(s, indent=2))
        else:
            acct = s["account"]
            if acct["signed_in"]:
                print(f"account: {acct.get('email')} ({acct.get('status')}, via {acct.get('method')})")
            else:
                print("account: not signed in")
                print(f"to sign in: open {s['google_sign_in_url']} in a browser you control, have the user approve Google sign-in, capture the redirect to a mode-0600 file (do not display it), set {REDIRECT_ENV} from that file (do not echo it), run: sunlighten-mcp sign-in --google, then shred the file (see SETUP.md)")
            print(f"http server: {'running at ' + s['http_server']['url'] if s['http_server']['running'] else 'not running (stdio mode needs none)'}")
            caps = s["safety_caps"]
            print(f"caps: {caps['max_temp_f']}°F, {caps['max_duration_min']} min session, {caps['max_preheat_min']} min preheat")
    elif a.cmd == "saunas":
        r = asyncio.run(list_saunas_readonly(cfg))
        print(json.dumps(r, indent=2))
        return 0 if r["ok"] else 1
    elif a.cmd == "stdio":
        from .server import run_stdio
        asyncio.run(run_stdio(cfg))
    elif a.cmd == "serve":
        import uvicorn

        from .server import http_app
        uvicorn.run(http_app(cfg, os.environ.get("SUNLIGHTEN_MCP_HTTP_TOKEN", "")), host="127.0.0.1", port=cfg.http_port,
                    log_level="warning", server_header=False, access_log=False)
    elif a.cmd == "start":
        print(start(cfg))
    elif a.cmd == "stop":
        print(stop(cfg))
    elif a.cmd == "restart":
        stop(cfg)
        print(start(cfg))
    elif a.cmd == "audit":
        db = StateDb(cfg.db_path)
        for r in reversed(db.audit_rows(a.limit)):
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['ts']))}\t{r['event']}\t{json.dumps(r['detail'])}")
        db.close()
    elif a.cmd == "doctor":
        print("\n".join(doctor(cfg)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
