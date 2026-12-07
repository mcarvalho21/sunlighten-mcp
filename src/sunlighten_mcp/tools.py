"""MCP tools for the signed-in user's saunas, with safety caps and confirm-gated heat commands."""
from __future__ import annotations

from dataclasses import dataclass

from .config import Settings
from .session import ControlError, RelinkRequired, Sauna, Session
from .state import StateDb
from .sunlighten import protocol as P
from .sunlighten.api import UpstreamError


class ToolError(Exception):
    pass


CONTROL_TOOLS = {"start_session", "set_temperature", "skip_preheat", "confirm_action", "stop_session", "set_lights"}

_SAUNA = {"type": "string", "description": "Sauna name or id from list_saunas."}
_RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
_CONFIRM_NOTE = ("Does NOT heat anything by itself: it returns a confirmation_id and a summary. Show the summary to the "
                 "human and call confirm_action only after they explicitly say yes in this conversation.")


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


def tool_defs(cfg: Settings) -> list[dict]:
    cap = f"Safety caps on this server: max {cfg.max_temp_f}°F, max {cfg.max_duration_min} min session, max {cfg.max_preheat_min} min preheat."
    return [
        {"name": "account_status", "title": "Account status", "annotations": _RO,
         "description": "Whether a Sunlighten account is signed in (and as whom), cloud connection, and the safety caps. Never contacts the sauna.",
         "inputSchema": _schema({})},
        {"name": "list_saunas", "title": "List saunas", "annotations": _RO,
         "description": "List the saunas on your linked Sunlighten account with live status and temperatures.",
         "inputSchema": _schema({})},
        {"name": "get_status", "title": "Sauna status", "annotations": _RO,
         "description": "Live status of one sauna (or all if omitted): session, temperatures, remaining time, lights.",
         "inputSchema": _schema({"sauna": _SAUNA})},
        {"name": "list_programs", "title": "List programs", "annotations": _RO,
         "description": "Preset programs, your custom programs, and your schedules (read-only).",
         "inputSchema": _schema({})},
        {"name": "start_session", "title": "Start a sauna session (asks for confirmation)",
         "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
         "description": "Prepare to start heating a sauna. program defaults to 'quick' (Quick Mode, which takes minutes and "
                        "temp_f). Other programs: a preset key (weight, cardio, detox, pain, relax, antiaging) or a custom "
                        f"program name from list_programs. {_CONFIRM_NOTE} {cap}",
         "inputSchema": _schema({"sauna": _SAUNA,
                                 "program": {"type": "string", "description": "quick (default), preset key, or custom program name"},
                                 "minutes": {"type": "integer", "minimum": 1, "maximum": cfg.max_duration_min},
                                 "temp_f": {"type": "number", "minimum": 80, "maximum": cfg.max_temp_f},
                                 "preheat_min": {"type": "integer", "minimum": 0, "maximum": cfg.max_preheat_min}}, ["sauna"])},
        {"name": "set_temperature", "title": "Change target temperature (asks for confirmation)",
         "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
         "description": f"Prepare to change the target temperature of a running Quick Mode or custom session. {_CONFIRM_NOTE} {cap}",
         "inputSchema": _schema({"sauna": _SAUNA, "temp_f": {"type": "number", "minimum": 80, "maximum": cfg.max_temp_f}}, ["sauna", "temp_f"])},
        {"name": "skip_preheat", "title": "Skip preheat (asks for confirmation)",
         "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
         "description": f"Prepare to end preheat and start the session now. {_CONFIRM_NOTE}",
         "inputSchema": _schema({"sauna": _SAUNA}, ["sauna"])},
        {"name": "confirm_action", "title": "Confirm a pending heat command",
         "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
         "description": "Execute a pending start/heat command. ONLY call this after the human has explicitly approved the "
                        "exact summary in this conversation. Single use; expires quickly.",
         "inputSchema": _schema({"confirmation_id": {"type": "string"}}, ["confirmation_id"])},
        {"name": "stop_session", "title": "Stop a sauna session",
         "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
         "description": "Stop the running session (turns heaters off). No confirmation needed.",
         "inputSchema": _schema({"sauna": _SAUNA}, ["sauna"])},
        {"name": "set_lights", "title": "Set lights",
         "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
         "description": "Set interior light brightness (0-10) and/or exterior light (on/off).",
         "inputSchema": _schema({"sauna": _SAUNA, "interior": {"type": "integer", "minimum": 0, "maximum": 10},
                                 "exterior": {"type": "boolean"}}, ["sauna"])},
    ]


def _int(v, name, lo, hi, cap=False):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v:
        raise ToolError(f"'{name}' must be an integer")
    if cap and v > hi:
        raise ToolError(f"'{name}' {int(v)} is above this server's safety cap of {hi}")
    if not lo <= v <= hi:
        raise ToolError(f"'{name}' must be between {lo} and {hi}")
    return int(v)


@dataclass
class Tools:
    cfg: Settings
    db: StateDb

    def _temp_c(self, temp_f) -> int:
        if isinstance(temp_f, bool) or not isinstance(temp_f, (int, float)):
            raise ToolError("temp_f must be a number (Fahrenheit)")
        if temp_f > self.cfg.max_temp_f:
            raise ToolError(f"temp_f {temp_f} is above this server's safety cap of {self.cfg.max_temp_f}°F")
        if temp_f < 80:
            raise ToolError("temp_f must be at least 80")
        temp_c = P.f_to_c(temp_f)
        while P.c_to_f(temp_c) > self.cfg.max_temp_f:   # saunas take whole °C; never round up past the cap
            temp_c -= 1
        return temp_c

    def _check_caps(self, temp_c: int, minutes: int, preheat: int) -> None:
        if P.c_to_f(temp_c) > self.cfg.max_temp_f:
            raise ToolError(f"That program heats to {P.c_to_f(temp_c)}°F, above the safety cap of {self.cfg.max_temp_f}°F.")
        if minutes > self.cfg.max_duration_min:
            raise ToolError(f"That program runs {minutes} min, above the safety cap of {self.cfg.max_duration_min} min.")
        if preheat > self.cfg.max_preheat_min:
            raise ToolError(f"Preheat {preheat} min is above the safety cap of {self.cfg.max_preheat_min} min.")

    @staticmethod
    def _resolve(us: Session, ref) -> Sauna:
        avail = ", ".join(f"{s.name} ({s.id})" for s in us.saunas.values()) or "none"
        if ref is None or not str(ref).strip():
            raise ToolError(f"'sauna' is required. Your saunas: {avail}")
        r = str(ref).strip().lower()
        nid = P.normalize_sauna_id(r)
        hit = [s for s in us.saunas.values() if r in (s.name.lower(), s.raw_id.lower()) or (nid and s.id == nid)]
        if not hit:
            hit = [s for s in us.saunas.values() if s.name.lower().startswith(r)]
        if len(hit) != 1:
            raise ToolError(f"Sauna '{P.clean_str(ref, 60)}': {'ambiguous' if hit else 'not on your account'}. Your saunas: {avail}")
        return hit[0]

    @staticmethod
    def _program_known_locally(ref: object) -> bool:
        r = str(ref or "quick").strip().lower()
        if r in P.PROGRAM_BY_KEY or r in {"", "quick"}:
            return True
        return any(str(v["fullTitle"]).lower() == r or str(k) == r for k, v in P.PRESET_PROGRAMS.items())

    def _program(self, us: Session, ref, minutes, temp_f, preheat) -> dict:
        r = str(ref or "quick").strip().lower()
        pid = P.PROGRAM_BY_KEY.get(r)
        if pid is None:
            pid = next((k for k, v in P.PRESET_PROGRAMS.items() if str(v["fullTitle"]).lower() == r or str(k) == r), None)
        if pid == 7:
            if preheat not in (None, 0):
                raise ToolError("Quick Mode has no preheat; leave preheat_min out.")
            mins = _int(minutes, "minutes", 1, self.cfg.max_duration_min, cap=True) if minutes is not None else min(30, self.cfg.max_duration_min)
            temp_c = self._temp_c(temp_f) if temp_f is not None else P.f_to_c(min(140, self.cfg.max_temp_f))
            return {"kind": "preset", "program_id": 7, "name": "Quick Mode", "minutes": mins, "temp_c": temp_c, "preheat": 0}
        if pid is not None:
            if minutes is not None or temp_f is not None:
                raise ToolError("Preset programs have fixed time and temperature; use program 'quick' to choose them.")
            pr = P.PRESET_PROGRAMS[pid]
            pre = _int(preheat, "preheat_min", 0, self.cfg.max_preheat_min, cap=True) if preheat is not None else 0
            return {"kind": "preset", "program_id": pid, "name": pr["fullTitle"], "minutes": pr["minutes"], "temp_c": pr["tempC"], "preheat": pre}
        cp = next((c for c in us.custom_programs if c["name"].lower() == r or c["id"].lower() == r), None)
        if not cp:
            names = ", ".join(["quick", *P.PROGRAM_BY_KEY.keys()][:8] + [c["name"] for c in us.custom_programs])
            raise ToolError(f"Unknown program '{P.clean_str(ref, 60)}'. Options: {names}")
        if minutes is not None or temp_f is not None:
            raise ToolError("Custom programs use their saved time and temperature.")
        pre = _int(preheat, "preheat_min", 0, self.cfg.max_preheat_min, cap=True) if preheat is not None else 0
        return {"kind": "custom", "program_id": P.CUSTOM_PROGRAM_ID, "custom_id": cp["id"], "name": cp["name"],
                "minutes": cp["duration_min"], "temp_c": cp["temp_c"], "preheat": pre}

    def _pending(self, us: Session, action: dict, summary: str) -> dict:
        cid = self.db.add_confirmation(action, summary, self.cfg.confirm_ttl_sec)
        self.db.audit("confirmation_created", confirmation_id=cid, action=action)
        return {"status": "confirmation_required", "confirmation_id": cid, "summary": summary,
                "expires_in_sec": self.cfg.confirm_ttl_sec,
                "next_step": "Show the summary to the human. If they explicitly approve, call confirm_action with this confirmation_id."}

    async def call(self, us: Session, name: str, a: dict) -> dict:
        try:
            return await getattr(self, f"t_{name}")(us, a)
        except (ControlError, UpstreamError, RelinkRequired) as exc:
            raise ToolError(str(exc)) from None

    async def t_account_status(self, us, a):
        return {"account": us.creds_status(), "cloud_connection": us.mqtt_status,
                "safety_caps": {"max_temp_f": self.cfg.max_temp_f, "max_duration_min": self.cfg.max_duration_min,
                                "max_preheat_min": self.cfg.max_preheat_min, "start_and_heat_need_confirmation": True},
                "sign_in_help": ("If not signed in or expired: open "
                                 f"{self.cfg.auth_url}/google in a browser you control, have the user approve Google "
                                 "sign-in (tap the account, and enter a security code if Google asks), capture the "
                                 "login redirect to a mode-0600 file without displaying it, set SUNLIGHTEN_REDIRECT_URL "
                                 "from that file (do not echo it), run `sunlighten-mcp sign-in --google`, then shred "
                                 "the file (see SETUP.md).")}

    async def t_list_saunas(self, us, a):
        await us.ensure_mqtt()
        return {"cloud_connection": us.mqtt_status, "saunas": [us.saunas[s].public() for s in us.order]}

    async def t_get_status(self, us, a):
        await us.ensure_mqtt()
        if a.get("sauna"):
            return {"cloud_connection": us.mqtt_status, "sauna": self._resolve(us, a["sauna"]).public()}
        return await self.t_list_saunas(us, a)

    async def t_list_programs(self, us, a):
        await us.ensure_account()
        return {"presets": [{"key": k, "name": v["fullTitle"], "minutes": v["minutes"], "temp_f": P.c_to_f(v["tempC"]),
                             "allowed_by_caps": P.c_to_f(v["tempC"]) <= self.cfg.max_temp_f and v["minutes"] <= self.cfg.max_duration_min}
                            for k, v in ((next(kk for kk, vv in P.PROGRAM_BY_KEY.items() if vv == pid), pr) for pid, pr in P.PRESET_PROGRAMS.items())],
                "custom_programs": [{"name": c["name"], "id": c["id"], "minutes": c["duration_min"], "temp_f": P.c_to_f(c["temp_c"]),
                                     "description": c["description"],
                                     "allowed_by_caps": P.c_to_f(c["temp_c"]) <= self.cfg.max_temp_f and c["duration_min"] <= self.cfg.max_duration_min}
                                    for c in us.custom_programs],
                "schedules": [s | {"sauna_id": s["sauna_id"]} for s in us.schedules if s["sauna_id"] in us.saunas]}

    async def t_start_session(self, us, a):
        # Check caps on locally-known programs before any network call, so an over-cap
        # request never reaches Sunlighten (REST, GraphQL, or MQTT).
        if self._program_known_locally(a.get("program")):
            prog = self._program(us, a.get("program"), a.get("minutes"), a.get("temp_f"), a.get("preheat_min"))
            self._check_caps(prog["temp_c"], prog["minutes"], prog["preheat"])
            await us.ensure_account()
            s = self._resolve(us, a.get("sauna"))
        else:
            await us.ensure_account()
            s = self._resolve(us, a.get("sauna"))
            prog = self._program(us, a.get("program"), a.get("minutes"), a.get("temp_f"), a.get("preheat_min"))
            self._check_caps(prog["temp_c"], prog["minutes"], prog["preheat"])
        summary = (f"Start {prog['name']} on {s.name}: {prog['minutes']} min at {P.c_to_f(prog['temp_c'])}°F"
                   + (f", {prog['preheat']} min preheat" if prog["preheat"] else "") + ".")
        return self._pending(us, {"op": "start", "sauna_id": s.id, **prog}, summary)

    async def t_set_temperature(self, us, a):
        temp_c = self._temp_c(a.get("temp_f"))
        await us.ensure_mqtt()
        s = self._resolve(us, a.get("sauna"))
        if s.running() and s.program_id() not in (6, 7):
            raise ToolError("Temperature can only be changed during Quick Mode or custom programs.")
        return self._pending(us, {"op": "set_temp", "sauna_id": s.id, "temp_c": temp_c},
                             f"Set {s.name} target to {P.c_to_f(temp_c)}°F.")

    async def t_skip_preheat(self, us, a):
        await us.ensure_mqtt()
        s = self._resolve(us, a.get("sauna"))
        if not s.running():
            raise ToolError(f"{s.name} has no session running.")
        return self._pending(us, {"op": "skip_preheat", "sauna_id": s.id}, f"End preheat on {s.name} and start the session now.")

    async def t_confirm_action(self, us, a):
        row, why = self.db.take_confirmation(str(a.get("confirmation_id") or ""))
        if not row:
            raise ToolError(why)
        act = row["action"]
        await us.ensure_mqtt()
        s = us.saunas.get(act["sauna_id"])
        if s is None:
            raise ToolError("That sauna is no longer on your account.")
        if act["op"] == "start":
            self._check_caps(act["temp_c"], act["minutes"], act["preheat"])   # caps may have tightened since
            heaters = {}
            if act["kind"] == "custom":
                await us.ensure_account(force=True)
                cp = next((c for c in us.custom_programs if c["id"] == act["custom_id"]), None)
                if not cp or cp["temp_c"] != act["temp_c"] or cp["duration_min"] != act["minutes"]:
                    raise ToolError("That custom program changed since you confirmed. Ask again.")
                heaters = cp.get("segments") or {}

            def mut(_r, st):
                st["SetTemperature"] = act["temp_c"]
                st["Program"] = {"ProgramName": act["name"], "ProgramId": act["program_id"],
                                 "duration": {"minutes": str(act["minutes"]), "seconds": 0},
                                 "isCustomProgramActive": act["kind"] == "custom", "heaters": heaters, "preheatTime": act["preheat"]}
            cmd = "set_startProgram"
        elif act["op"] == "set_temp":
            if P.c_to_f(act["temp_c"]) > self.cfg.max_temp_f:
                raise ToolError("Above the current safety cap.")

            def mut(rec, st):
                pid = P.clamp_int((st.get("Program") or {}).get("ProgramId"), -1, 7, -1)
                if pid >= 0 and pid not in (6, 7):
                    raise ControlError("Temperature can only be changed during Quick Mode or custom programs.")
                if pid < 0:
                    rec.state["SetTemperature"] = act["temp_c"]
                    return False
                st["SetTemperature"] = act["temp_c"]
                return True
            cmd = "set_updateTemperature"
        elif act["op"] == "skip_preheat":
            def mut(_r, st):
                if P.clamp_int((st.get("Program") or {}).get("ProgramId"), -1, 7, -1) < 0:
                    raise ControlError("No session is running.")
                st["Program"]["preheatTime"] = 0
            cmd = "set_startProgramImmediately"
        else:
            raise ToolError("Unknown action.")
        rec = await us.publish_cmd(s.id, cmd, mut)
        self.db.audit("command_sent", cmd=cmd, sauna_id=s.id, confirmation_id=row["id"], summary=row["summary"])
        return {"ok": True, "executed": row["summary"], "sauna": rec.public()}

    async def t_stop_session(self, us, a):
        await us.ensure_mqtt()
        s = self._resolve(us, a.get("sauna"))
        rec = await us.publish_cmd(s.id, "set_stopProgram", lambda _r, st: st["Program"].update({"ProgramId": -1, "preheatTime": 0}))
        self.db.audit("command_sent", cmd="set_stopProgram", sauna_id=s.id)
        return {"ok": True, "sauna": rec.public()}

    async def t_set_lights(self, us, a):
        if a.get("interior") is None and a.get("exterior") is None:
            raise ToolError("Give interior (0-10) and/or exterior (true/false).")
        inner = _int(a["interior"], "interior", 0, 10) if a.get("interior") is not None else None
        if a.get("exterior") is not None and not isinstance(a["exterior"], bool):
            raise ToolError("'exterior' must be true or false")
        await us.ensure_mqtt()
        s = self._resolve(us, a.get("sauna"))

        def mut(_r, st):
            if inner is not None:
                st["lights"]["internalLight"] = inner
            if a.get("exterior") is not None:
                st["lights"]["externalLight"] = "on" if a["exterior"] else "off"
        rec = await us.publish_cmd(s.id, "set_internalExternalLight", mut)
        self.db.audit("command_sent", cmd="set_internalExternalLight", sauna_id=s.id)
        return {"ok": True, "sauna": rec.public()}
