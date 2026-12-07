"""MCP server: one JSON-RPC dispatcher, two transports.

  stdio  (default; what a Grok Bot registers with AddMcpServer command/args)
  http   localhost-only Streamable HTTP (JSON responses) on 127.0.0.1:<port>/mcp
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time

from . import __version__
from .config import Settings
from .session import RelinkRequired, Session
from .state import StateDb
from .tools import CONTROL_TOOLS, ToolError, Tools, tool_defs

log = logging.getLogger("sunlighten_mcp")
SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


class Dispatcher:
    def __init__(self, cfg: Settings, db: StateDb | None = None, session: Session | None = None):
        self.cfg = cfg
        self.db = db or StateDb(cfg.db_path)
        self.session = session or Session(cfg, self.db)
        self.tools = Tools(cfg, self.db)
        self.tool_list = tool_defs(cfg)
        self.by_name = {t["name"]: t for t in self.tool_list}

    def caps_text(self) -> str:
        c = self.cfg
        return f"Safety caps: up to {c.max_temp_f}°F, {c.max_duration_min} min sessions, {c.max_preheat_min} min preheat."

    async def handle(self, m) -> dict | None:
        """Handle one JSON-RPC message. Returns a response, or None for notifications/responses."""
        if not isinstance(m, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        if "method" not in m or "id" not in m:
            return None
        mid, method, params = m.get("id"), m.get("method"), m.get("params") or {}

        def ok(result):
            return {"jsonrpc": "2.0", "id": mid, "result": result}

        def err(code, text):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

        if method == "initialize":
            want = params.get("protocolVersion")
            return ok({"protocolVersion": want if want in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                       "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": "sunlighten-mcp", "title": "Sunlighten sauna", "version": __version__},
                       "instructions": "Controls the saunas on the Sunlighten account signed in on this computer. Starting or "
                                       "heating returns a confirmation_id: show the summary to the human and call "
                                       "confirm_action only after they explicitly approve. " + self.caps_text()})
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": self.tool_list})
        if method in ("resources/list", "prompts/list"):
            return ok({method.split("/")[0]: []})
        if method != "tools/call":
            return err(-32601, f"Method not found: {method}")
        name, args = params.get("name") or "", params.get("arguments") or {}
        tdef = self.by_name.get(name)
        if not tdef:
            return err(-32602, f"Unknown tool: {name}")
        if not isinstance(args, dict):
            return err(-32602, "arguments must be an object")

        def tool_err(text):
            return ok({"content": [{"type": "text", "text": text}], "isError": True})

        unknown = set(args) - set(tdef["inputSchema"]["properties"])
        if unknown:
            return tool_err(f"Unexpected argument(s): {', '.join(sorted(unknown))}")
        missing = [r for r in tdef["inputSchema"]["required"] if args.get(r) is None]
        if missing:
            return tool_err(f"Missing required argument(s): {', '.join(missing)}")
        wait = self.db.rate_hit("tool", self.cfg.rl_tool_per_min)
        if not wait and name in CONTROL_TOOLS:
            wait = self.db.rate_hit("control", self.cfg.rl_control_per_min)
        if wait:
            self.db.audit("rate_limited", tool=name)
            return tool_err(f"Rate limit reached; try again in {int(wait) + 1}s.")
        started = time.monotonic()
        us = self.session
        try:
            async with us.lock:
                us.touch()
                out = await self.tools.call(us, name, args)
                us.touch()
            self.db.audit("tool_call", tool=name, args=args, ok=True, ms=int((time.monotonic() - started) * 1000))
            return ok({"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out, "isError": False})
        except (ToolError, RelinkRequired) as exc:
            self.db.audit("tool_call", tool=name, args=args, ok=False, error=str(exc)[:200])
            return tool_err(str(exc))
        except Exception as exc:                # never leak internals or secrets
            log.exception("tool %s failed", name)
            self.db.audit("tool_call", tool=name, args=args, ok=False, error=exc.__class__.__name__)
            return tool_err(f"Internal error ({exc.__class__.__name__}). Try again.")

    async def close(self) -> None:
        await self.session.close()
        self.db.close()


# ------------------------------------------------------------------ stdio
async def run_stdio(cfg: Settings) -> None:
    d = Dispatcher(cfg)
    d.session.start()
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=2_000_000)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    out_lock = asyncio.Lock()
    pending: set[asyncio.Task] = set()

    async def write(obj) -> None:
        data = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
        async with out_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    async def one(msg) -> None:
        if isinstance(msg, list):
            outs = [r for r in [await d.handle(m) for m in msg] if r is not None]
            if outs:
                await write(outs)
            return
        r = await d.handle(msg)
        if r is not None:
            await write(r)

    try:
        while True:
            line = await reader.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                await write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            t = asyncio.create_task(one(msg))
            pending.add(t)
            t.add_done_callback(pending.discard)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    finally:
        await d.close()


# ------------------------------------------------------------------ localhost HTTP
def http_app(cfg: Settings, token: str = ""):
    import contextlib
    import hmac

    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    d = Dispatcher(cfg)
    local_origins = {f"http://127.0.0.1:{cfg.http_port}", f"http://localhost:{cfg.http_port}"}

    async def mcp(req: Request):
        origin = req.headers.get("origin")
        if origin and origin.rstrip("/") not in local_origins:      # DNS-rebinding protection
            return JSONResponse({"error": "origin not allowed"}, 403)
        if token and not hmac.compare_digest(req.headers.get("authorization", ""), f"Bearer {token}"):
            return JSONResponse({"error": "unauthorized"}, 401)
        if req.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        raw = await req.body()
        if len(raw) > 1_000_000:
            return Response(status_code=413)
        try:
            msg = json.loads(raw or b"null")
        except ValueError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, 400)
        if isinstance(msg, list):
            outs = [r for r in [await d.handle(m) for m in msg] if r is not None]
            return JSONResponse(outs) if outs else Response(status_code=202)
        r = await d.handle(msg)
        return JSONResponse(r) if r is not None else Response(status_code=202)

    async def health(_req):
        return JSONResponse({"ok": True, "version": __version__})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        d.session.start()
        try:
            yield
        finally:
            await d.close()

    return Starlette(routes=[Route("/mcp", mcp, methods=["POST", "GET", "DELETE"]), Route("/health", health)], lifespan=lifespan)
