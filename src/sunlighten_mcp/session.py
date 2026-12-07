"""The signed-in user's upstream session: account data over REST/GraphQL, and an MQTT
connection opened on demand and closed when idle. Credentials are re-read from
credentials.json whenever the file changes, so `sunlighten-mcp sign-in` takes effect
in running servers without a restart."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import Callable

from .config import Settings
from .state import Credentials, StateDb
from .sunlighten import protocol as P
from .sunlighten.api import SunlightenApi, UpstreamAuthExpired, UpstreamError
from .sunlighten.mqtt import MqttAuthRejected, MqttError, MqttWsClient, make_client_id

log = logging.getLogger(__name__)
ACCOUNT_TTL = 300.0
RELINK = ("Sunlighten sign-in {why}. Repeat the Google sign-in in SETUP.md: open the Google page, have the "
          "user approve (and enter a security code if asked), capture the redirect without displaying it, "
          "then run `sunlighten-mcp sign-in --google` (or sign in with email and password).")


class RelinkRequired(Exception):
    pass


class ControlError(Exception):
    pass


class Sauna:
    """Live view of one sauna, updated from that user's MQTT messages. Port of the daemon's SaunaRecord."""

    def __init__(self, purchase: dict, email: str, lights_logic):
        self.raw_id = P.clean_str(purchase.get("itemId"), 64)
        self.id = P.normalize_sauna_id(self.raw_id)
        self.name = P.clean_str(purchase.get("saunaName") or self.raw_id, 64)
        self.model = P.clean_str(purchase.get("modelName"), 64)
        self.interior_light_supported = P.lights_logic_supports_interior(lights_logic, self.id)
        self.connected = False
        self.cabin_temp_live = False
        self.anchor_sec, self.anchor_mono = 0, 0.0
        self.last_error = ""
        self.state = P.default_wire_state(self.id, email)
        self.pending: list[tuple[str, float]] = []
        self.seen = asyncio.Event()

    def update_meta(self, p: dict, lights_logic) -> None:
        self.name = P.clean_str(p.get("saunaName") or self.name, 64)
        self.model = P.clean_str(p.get("modelName") or self.model, 64)
        self.interior_light_supported = P.lights_logic_supports_interior(lights_logic, self.id)

    def program_id(self) -> int:
        return P.clamp_int((self.state.get("Program") or {}).get("ProgramId"), -1, 7, -1)

    def running(self) -> bool:
        return self.program_id() >= 0

    def remaining_sec(self) -> int:
        if not self.running() or self.anchor_sec <= 0:
            return 0
        return max(0, self.anchor_sec - int(max(0.0, time.monotonic() - self.anchor_mono)))

    def note_local(self, cmd: str) -> None:
        now = time.monotonic()
        self.pending = [(c, t) for c, t in self.pending if now - t < 1.5][-15:] + [(cmd, now)]

    def skip_stale_echo(self, cmd: str) -> bool:
        now = time.monotonic()
        self.pending = [(c, t) for c, t in self.pending if now - t < 1.5]
        if not self.pending:
            return False
        if cmd == "set_initialState":
            return True
        for i, (c, _t) in enumerate(self.pending):
            if c == cmd:
                del self.pending[: i + 1]
                return bool(self.pending)
        return False

    def apply(self, cmd: str, incoming: dict, email: str, from_remote: bool = True) -> None:
        if from_remote:
            self.connected = True
        if cmd == "set_stopProgram":
            keep = {"lights": P.norm_lights(self.state.get("lights")), "CabinTemperature": self.state.get("CabinTemperature", 32),
                    "SetTemperature": self.state.get("SetTemperature", 60)}
            self.state = P.default_wire_state(self.id, email) | keep
            self.cabin_temp_live, self.anchor_sec, self.anchor_mono = False, 0, 0.0
            return
        if not isinstance(incoming, dict):
            return
        if cmd == "set_internalExternalLight":
            if isinstance(incoming.get("lights"), dict):
                self.state["lights"] = P.norm_lights(incoming["lights"], self.state.get("lights"))
            return
        merged = P.clone_wire_state(incoming, self.id, email)
        if P.clamp_int(incoming.get("SetTemperature"), 0, 75, 0) == 0:
            merged["SetTemperature"] = self.state.get("SetTemperature") or 60
        if "CabinTemperature" not in incoming:
            merged["CabinTemperature"] = self.state.get("CabinTemperature", 32)
        if not isinstance(incoming.get("lights"), dict):
            merged["lights"] = P.norm_lights(self.state.get("lights"))
        prog = merged["Program"]
        if prog["ProgramId"] >= 0:
            self.anchor_sec, self.anchor_mono = prog["duration"]["minutes"] * 60 + prog["duration"]["seconds"], time.monotonic()
            if from_remote and "CabinTemperature" in incoming:
                self.cabin_temp_live = True
        else:
            self.cabin_temp_live, self.anchor_sec, self.anchor_mono = False, 0, 0.0
        self.state = merged

    def public(self) -> dict:
        prog, lights = self.state.get("Program") or {}, self.state.get("lights") or {}
        running, preheat = self.running(), P.clamp_int(prog.get("preheatTime"), 0, 60, 0)
        cabin = P.clamp_int(self.state.get("CabinTemperature"), -10, 110, 32) if (self.connected and running and self.cabin_temp_live) else None
        target = P.clamp_int(self.state.get("SetTemperature"), 0, 75, 60)
        session = ("preheating" if running and preheat > 0 else "running" if running else "idle") if self.connected else "unknown (offline)"
        return {
            "name": self.name, "id": self.id, "model": self.model or None,
            "status": "online" if self.connected else "offline", "session": session,
            "program": (P.clean_str(prog.get("ProgramName"), 80) or None) if running else None,
            "current_temp_f": P.c_to_f(cabin) if cabin is not None else None, "current_temp_c": cabin,
            "target_temp_f": P.c_to_f(target), "target_temp_c": target,
            "remaining_min": round(self.remaining_sec() / 60, 1), "preheat_min": preheat if running else 0,
            "interior_light": P.clamp_int(lights.get("internalLight"), 0, 10, 0),
            "interior_light_supported": self.interior_light_supported,
            "exterior_light": lights.get("externalLight") in ("on", True, 1),
            "last_error": self.last_error or None,
        }


class Session:
    def __init__(self, cfg: Settings, db: StateDb, api: SunlightenApi | None = None):
        self.cfg, self.db = cfg, db
        self.api = api or SunlightenApi(cfg.auth_url, cfg.api_url, cfg.gql_url)
        self.creds_file = Credentials(cfg.creds_path)
        self.lock = asyncio.Lock()
        self._creds: dict = {}
        self._creds_mtime: int = -1
        self.email = self.sl_user_id = ""
        self.saunas: dict[str, Sauna] = {}
        self.order: list[str] = []
        self.custom_programs: list[dict] = []
        self.schedules: list[dict] = []
        self.account_loaded = 0.0
        self.mqtt: MqttWsClient | None = None
        self.mqtt_status = "disconnected"
        self.device_id = ""
        self.last_used = time.monotonic()
        self._reaper: asyncio.Task | None = None

    @property
    def token(self) -> str:
        return self._creds.get("token", "")

    def touch(self) -> None:
        self.last_used = time.monotonic()

    def creds_status(self) -> dict:
        c = self.creds_file.load()
        if not c:
            return {"signed_in": False}
        return {"signed_in": True, "email": c.get("email"), "method": c.get("method"),
                "status": c.get("status", "active"), "remembers_password": bool(c.get("password"))}

    async def _load_creds(self) -> None:
        """(Re)load credentials.json if it changed; reset all upstream state on change."""
        m = self.creds_file.mtime()
        if m == self._creds_mtime and self._creds:
            if self._creds.get("status", "active") != "active":
                raise RelinkRequired(RELINK.format(why="expired"))
            return
        await self._drop_mqtt()
        self._creds, self._creds_mtime = (self.creds_file.load() or {}), m
        self.saunas, self.order, self.account_loaded = {}, [], 0.0
        if not self._creds:
            raise RelinkRequired(RELINK.format(why="is missing (not signed in yet)"))
        if self._creds.get("status", "active") != "active":
            raise RelinkRequired(RELINK.format(why="expired"))
        self.email = str(self._creds.get("email") or "").lower()
        self.sl_user_id = str(self._creds.get("user_id") or "")

    # ---- upstream auth
    async def _reauth(self) -> None:
        """Token rejected upstream: re-login with a remembered password, else require re-link."""
        await self._drop_mqtt()
        pw = self._creds.get("password")
        if not pw:
            self.creds_file.update(status="needs_relink")
            self._creds_mtime = self.creds_file.mtime()
            self._creds["status"] = "needs_relink"
            self.db.audit("upstream_token_expired", action="needs_relink")
            raise RelinkRequired(RELINK.format(why="expired"))
        try:
            _uid, tok = await self.api.login(self.email, pw)
        except UpstreamError:
            self.creds_file.update(status="needs_relink")
            self._creds_mtime = self.creds_file.mtime()
            self._creds["status"] = "needs_relink"
            self.db.audit("upstream_relogin_failed")
            raise RelinkRequired(RELINK.format(why="expired and the saved password no longer works")) from None
        self._creds["token"] = tok
        self.creds_file.update(token=tok, status="active", renewed_at=time.time())
        self._creds_mtime = self.creds_file.mtime()
        self.db.audit("upstream_token_refreshed", via="remembered_password")

    async def _with_reauth(self, fn):
        try:
            return await fn()
        except (UpstreamAuthExpired, MqttAuthRejected):
            await self._reauth()
            return await fn()

    # ---- account data (REST + GraphQL)
    async def ensure_account(self, force: bool = False) -> None:
        await self._load_creds()
        if not force and self.account_loaded and time.monotonic() - self.account_loaded < ACCOUNT_TTL:
            return

        async def load():
            return await self.api.get_user_details(self.email, self.sl_user_id, self.token)

        details = await self._with_reauth(load)
        if P.clean_str(details.get("emailId"), 120).lower() not in ("", self.email):
            raise UpstreamError("Sunlighten returned a different account than the one signed in; refusing.")
        lights_logic = details.get("LIGHTS_LOGIC") if isinstance(details.get("LIGHTS_LOGIC"), list) else []
        purchases = details.get("purchases") if isinstance(details.get("purchases"), list) else []
        try:
            self.custom_programs = await self.api.get_custom_programs(self.token)
        except UpstreamError:
            self.custom_programs = []
        try:
            self.schedules = await self.api.get_schedules(self.token)
        except UpstreamError:
            self.schedules = []
        new, order = {}, []
        for p in purchases[: P.MAX_SAUNAS]:
            sid = P.normalize_sauna_id(p.get("itemId")) if isinstance(p, dict) else ""
            if not sid or sid in new:
                continue
            rec = self.saunas.get(sid)
            if rec:
                rec.update_meta(p, lights_logic)
            else:
                rec = Sauna(p, self.email, lights_logic)
            new[sid] = rec
            order.append(sid)
        self.saunas, self.order = new, order
        self.account_loaded = time.monotonic()
        if self.mqtt and self.mqtt.connected:
            await self._subscribe_all()

    # ---- MQTT (on demand)
    async def ensure_mqtt(self) -> None:
        await self.ensure_account()
        if not self.order or (self.mqtt and self.mqtt.connected):
            return
        await self._drop_mqtt()

        async def connect():
            self.mqtt_status = "connecting"
            self.device_id = f"{int(time.time() * 1000)}{os.urandom(1)[0] % 20}_AA"
            c = MqttWsClient(self.cfg.mqtt_url, make_client_id(self.email), "", self.token, self._on_message)
            try:
                await c.connect()
            except Exception:
                self.mqtt_status = "error"
                raise
            return c

        try:
            self.mqtt = await self._with_reauth(connect)
        except MqttError as exc:
            raise UpstreamError(str(exc)) from None
        self.mqtt_status = "connected"
        self.db.audit("mqtt_connected")
        for s in self.saunas.values():
            s.seen.clear()
        await self._subscribe_all()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.gather(*(s.seen.wait() for s in self.saunas.values())), self.cfg.mqtt_probe_wait_sec)

    async def _subscribe_all(self) -> None:
        if not self.mqtt:
            return
        for sid in self.order:
            await self.mqtt.subscribe(f"acp/{sid}/out")
            await self.mqtt.subscribe(f"acp/{sid}/status")
            await self.mqtt.publish(f"acp/{sid}/in", P.initial_state_payload(
                P.clone_wire_state(self.saunas[sid].state, sid, self.email), self.device_id))

    async def _on_message(self, topic: str, payload: bytes) -> None:
        parts = topic.split("/")
        if len(parts) != 3 or parts[0] != "acp":
            return
        rec = self.saunas.get(parts[1])
        if rec is None:          # ignore anything for a sauna not on this account
            return
        try:
            msg = json.loads(payload.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict):
            return
        if parts[2] == "status":
            rec.connected = rec.cabin_temp_live = False
            rec.seen.set()
            return
        if parts[2] != "out":
            return
        cmd = str(msg.get("cmd") or "set_initialState")
        state = msg.get("state") if isinstance(msg.get("state"), dict) else msg.get("data")
        if cmd == "set_acpStarted":
            rec.connected = True
            if self.mqtt and self.mqtt.connected:
                await self.mqtt.publish(f"acp/{rec.id}/in", P.initial_state_payload(
                    P.clone_wire_state(rec.state, rec.id, self.email), self.device_id))
        elif cmd == "set_errorFound":
            rec.last_error = P.clean_str(msg.get("error") or state or "Sauna error", 160)
        elif rec.skip_stale_echo(cmd):
            rec.connected = True
        else:
            rec.apply(cmd, state if isinstance(state, dict) else {}, self.email)
        rec.seen.set()

    async def _drop_mqtt(self) -> None:
        c, self.mqtt = self.mqtt, None
        self.mqtt_status = "disconnected"
        for s in self.saunas.values():
            s.connected = s.cabin_temp_live = False
        if c is not None:
            await c.close()
            self.db.audit("mqtt_closed")

    async def publish_cmd(self, sid: str, cmd: str, mutate: Callable[[Sauna, dict], bool | None]) -> Sauna:
        await self.ensure_mqtt()
        rec = self.saunas.get(sid)
        if rec is None:
            raise ControlError("Unknown sauna for this account.")
        if not (self.mqtt and self.mqtt.connected):
            raise ControlError("Not connected to Sunlighten right now. Try again shortly.")
        if not rec.connected:
            raise ControlError(f"{rec.name} is offline (its tablet is not connected to Sunlighten's cloud).")
        new_state = P.clone_wire_state(rec.state, rec.id, self.email)
        if mutate(rec, new_state) is False:
            return rec
        new_state["MetaData"].update({"SaunaId": rec.id, "UserEmail": self.email, "Device": "AA", "TimeStamp": P.js_date_now()})
        rec.note_local(cmd)
        await self.mqtt.publish(f"acp/{rec.id}/in", P.command_payload(new_state, cmd))
        rec.apply(cmd, new_state, self.email, from_remote=False)
        return rec

    # ---- idle reaper
    async def reap_once(self) -> None:
        if self.mqtt and time.monotonic() - self.last_used >= self.cfg.mqtt_idle_sec and not self.lock.locked():
            async with self.lock:
                await self._drop_mqtt()

    async def _reap_loop(self, every: float) -> None:
        while True:
            await asyncio.sleep(every)
            try:
                await self.reap_once()
                self.db.purge()
            except Exception:
                log.exception("reaper failed")

    def start(self, every: float = 5.0) -> None:
        self._reaper = asyncio.create_task(self._reap_loop(every))

    async def close(self) -> None:
        if self._reaper:
            self._reaper.cancel()
            with contextlib.suppress(BaseException):
                await self._reaper
        await self._drop_mqtt()
        self._creds = {}
        await self.api.aclose()
