"""Per-user upstream state: decrypted Sunlighten credentials, account data, and an MQTT
connection opened on demand and closed when idle. One UserSession per user; nothing is shared."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import Callable

from .kms import Kms, link_aad, open_sealed, seal
from .store import Store
from .sunlighten import protocol as P
from .sunlighten.api import SunlightenApi, UpstreamAuthExpired, UpstreamError
from .sunlighten.mqtt import MqttAuthRejected, MqttError, MqttWsClient, make_client_id

log = logging.getLogger(__name__)
ACCOUNT_TTL = 300.0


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


class UserSession:
    def __init__(self, mgr: "SessionManager", user_id: str, email: str, sl_user_id: str, creds: dict, method: str):
        self.mgr, self.user_id, self.email, self.sl_user_id = mgr, user_id, email, sl_user_id
        self._creds, self.method = creds, method       # {"token":..., "password": optional}
        self.lock = asyncio.Lock()
        self.saunas: dict[str, Sauna] = {}
        self.order: list[str] = []
        self.custom_programs: list[dict] = []
        self.schedules: list[dict] = []
        self.account_loaded = 0.0
        self.mqtt: MqttWsClient | None = None
        self.mqtt_status = "disconnected"
        self.device_id = ""
        self.last_used = time.monotonic()

    @property
    def token(self) -> str:
        return self._creds.get("token", "")

    def touch(self) -> None:
        self.last_used = time.monotonic()

    # ---- upstream auth
    async def _reauth(self) -> None:
        """Token rejected upstream: re-login with a remembered password, else require re-link."""
        await self._drop_mqtt()
        pw = self._creds.get("password")
        if not pw:
            self.mgr.store.set_link_status(self.user_id, "needs_relink")
            self.mgr.store.audit("upstream_token_expired", self.user_id, action="needs_relink")
            raise RelinkRequired(self.mgr.relink_message())
        try:
            sl_uid, tok = await self.mgr.api.login(self.email, pw)
        except UpstreamError:
            self.mgr.store.set_link_status(self.user_id, "needs_relink")
            self.mgr.store.audit("upstream_relogin_failed", self.user_id)
            raise RelinkRequired(self.mgr.relink_message()) from None
        self._creds = {"token": tok, "password": pw}
        self.mgr.store.save_link(self.user_id, seal(self.mgr.kms, self._creds, link_aad(self.user_id)), self.method)
        self.mgr.store.audit("upstream_token_refreshed", self.user_id, via="remembered_password")

    async def _with_reauth(self, fn):
        try:
            return await fn()
        except (UpstreamAuthExpired, MqttAuthRejected):
            await self._reauth()
            return await fn()

    # ---- account data (REST + GraphQL)
    async def ensure_account(self, force: bool = False) -> None:
        if not force and self.account_loaded and time.monotonic() - self.account_loaded < ACCOUNT_TTL:
            return

        async def load():
            return await self.mgr.api.get_user_details(self.email, self.sl_user_id, self.token)

        details = await self._with_reauth(load)
        if P.clean_str(details.get("emailId"), 120).lower() not in ("", self.email):
            raise UpstreamError("Sunlighten returned a different account than the one linked; refusing.")
        lights_logic = details.get("LIGHTS_LOGIC") if isinstance(details.get("LIGHTS_LOGIC"), list) else []
        purchases = details.get("purchases") if isinstance(details.get("purchases"), list) else []
        try:
            self.custom_programs = await self.mgr.api.get_custom_programs(self.token)
        except UpstreamError:
            self.custom_programs = []
        try:
            self.schedules = await self.mgr.api.get_schedules(self.token)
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
        if not self.order:
            return
        if self.mqtt and self.mqtt.connected:
            return
        await self._drop_mqtt()

        async def connect():
            self.mqtt_status = "connecting"
            self.device_id = f"{int(time.time() * 1000)}{os.urandom(1)[0] % 20}_AA"
            c = MqttWsClient(self.mgr.mqtt_url, make_client_id(self.email), "", self.token, self._on_message)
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
        self.mgr.store.audit("mqtt_connected", self.user_id)
        for s in self.saunas.values():
            s.seen.clear()
        await self._subscribe_all()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.gather(*(s.seen.wait() for s in self.saunas.values())), self.mgr.probe_wait)

    async def _subscribe_all(self) -> None:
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
        if rec is None:          # never accept data for a sauna this user does not own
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
            self.mgr.store.audit("mqtt_closed", self.user_id)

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

    async def close(self) -> None:
        await self._drop_mqtt()
        self._creds = {}


class SessionManager:
    def __init__(self, store: Store, kms: Kms, api: SunlightenApi, mqtt_url: str, base_url: str,
                 mqtt_idle_sec: int = 120, session_idle_sec: int = 900, probe_wait: float = 2.5):
        self.store, self.kms, self.api, self.mqtt_url, self.base_url = store, kms, api, mqtt_url, base_url
        self.mqtt_idle_sec, self.session_idle_sec, self.probe_wait = mqtt_idle_sec, session_idle_sec, probe_wait
        self._sessions: dict[str, UserSession] = {}
        self._glock = asyncio.Lock()
        self._reaper: asyncio.Task | None = None

    def relink_message(self) -> str:
        return (f"Your Sunlighten sign-in expired. Re-link at {self.base_url}/link "
                "(paste a fresh Google redirect link or token), then try again.")

    async def get(self, user_id: str) -> UserSession:
        async with self._glock:
            s = self._sessions.get(user_id)
            if s is None:
                user, link = self.store.user(user_id), self.store.link(user_id)
                if not user or not link:
                    raise RelinkRequired(f"No Sunlighten account linked. Link one at {self.base_url}/link")
                if link["status"] != "active":
                    raise RelinkRequired(self.relink_message())
                creds = open_sealed(self.kms, link["blob"], link_aad(user_id))
                s = UserSession(self, user_id, user["email"], user["sunlighten_user_id"], creds, link["method"])
                self._sessions[user_id] = s
            s.touch()
            return s

    async def invalidate(self, user_id: str) -> None:
        """Drop cached state (after re-link, revoke, or disable)."""
        async with self._glock:
            s = self._sessions.pop(user_id, None)
        if s:
            async with s.lock:
                await s.close()

    def active_mqtt_count(self) -> int:
        return sum(1 for s in self._sessions.values() if s.mqtt and s.mqtt.connected)

    async def reap_once(self) -> None:
        now = time.monotonic()
        for uid, s in list(self._sessions.items()):
            idle = now - s.last_used
            if s.mqtt and idle >= self.mqtt_idle_sec and not s.lock.locked():
                async with s.lock:
                    await s._drop_mqtt()
            if idle >= self.session_idle_sec and not s.lock.locked():
                await self.invalidate(uid)

    async def _reap_loop(self, every: float) -> None:
        while True:
            await asyncio.sleep(every)
            try:
                await self.reap_once()
                self.store.purge_expired()
            except Exception:
                log.exception("reaper failed")

    def start(self, every: float = 5.0) -> None:
        self._reaper = asyncio.create_task(self._reap_loop(every))

    async def stop(self) -> None:
        if self._reaper:
            self._reaper.cancel()
            with contextlib.suppress(BaseException):
                await self._reaper
        for uid in list(self._sessions):
            await self.invalidate(uid)
