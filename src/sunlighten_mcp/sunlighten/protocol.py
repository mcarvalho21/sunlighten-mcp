"""Pure helpers ported from the single-user omarchy-sunlighten daemon.

Nothing here does I/O. Everything is deterministic and unit-tested.
"""
from __future__ import annotations

import base64
import json
import re
import struct
import time
import urllib.parse
import uuid

MAX_URI_LEN = 4096
MAX_SAUNAS, MAX_PROGRAMS, MAX_SCHEDULES = 32, 100, 100

PRESET_PROGRAMS = {
    0: {"fullTitle": "Weight Loss", "minutes": 30, "tempC": 60},
    1: {"fullTitle": "Cardio", "minutes": 45, "tempC": 60},
    2: {"fullTitle": "Detoxification", "minutes": 37, "tempC": 55},
    3: {"fullTitle": "Pain Relief", "minutes": 30, "tempC": 55},
    4: {"fullTitle": "Relaxation", "minutes": 40, "tempC": 55},
    5: {"fullTitle": "Anti Aging", "minutes": 30, "tempC": 55},
    7: {"fullTitle": "Quick Mode", "minutes": 30, "tempC": 60},
}
PROGRAM_BY_KEY = {
    "weight": 0, "weightloss": 0, "weight_loss": 0, "cardio": 1,
    "detox": 2, "detoxification": 2, "pain": 3, "painrelief": 3, "pain_relief": 3,
    "relax": 4, "relaxation": 4, "antiaging": 5, "anti-aging": 5, "anti_aging": 5,
    "quick": 7, "quickmode": 7, "quick_mode": 7,
}
CUSTOM_PROGRAM_ID = 6

GQL_CUSTOM_PROGRAMS = (
    "query MyQuery { customprograms(where: { is_deleted: { _eq: false } }) {"
    " id description duration_in_min is_deleted name segments temp updatedAt } }"
)
GQL_SCHEDULES = (
    "query scheduleprograms { scheduleprograms(where: { is_deleted: { _eq: false } }) {"
    " id is_deleted mode name saunaId repeat program_start_time program_name program_in_min preheat_in_min } }"
)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WS_RE = re.compile(r"\s+")
_SAUNA_CLEAN_RE = re.compile(r"[^a-z0-9-]+")
_SAUNA_VALID_RE = re.compile(r"^[a-z0-9-]+$")
_JWT_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
_USER_ID_COOKIE_RE = re.compile(r"(?:^|[;\s])\$user_id=([^;\s]+)")


def clean_str(value, max_len: int = 128) -> str:
    if value is None:
        return ""
    s = _WS_RE.sub(" ", _CTRL_RE.sub(" ", str(value))).strip()
    return s[: max_len - 1] + "…" if len(s) > max_len else s


def clamp_int(value, lo: int, hi: int, default: int) -> int:
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return default
    return lo if n < lo else (hi if n > hi else n)


def c_to_f(c: float) -> int:
    return int(round((9.0 * float(c)) / 5.0 + 32.0))


def f_to_c(f: float) -> int:
    return int(round((5.0 * (float(f) - 32.0)) / 9.0))


def normalize_sauna_id(raw_id) -> str:
    """Port of Sunlighten's NormalizeSaunaID()."""
    if not raw_id:
        return ""
    if isinstance(raw_id, list):
        raw_id = raw_id[0] if raw_id else ""
    s = str(raw_id).lower()
    if not _SAUNA_VALID_RE.match(s):
        s = _SAUNA_CLEAN_RE.sub("", s.replace("_", "-"))
    return s.replace("-", "")


def iso_utc_now() -> str:
    now = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int((now - int(now)) * 1000):03d}Z"


def js_date_now() -> str:
    return time.strftime("%a %b %d %Y %H:%M:%S GMT%z")


def decode_jwt_claims(token: str) -> dict:
    """Read (NOT verify) a JWT's claims. Sunlighten verifies the signature when the token is used."""
    parts = (token or "").strip().split(".")
    if len(parts) != 3:
        return {}
    try:
        raw = base64.urlsafe_b64decode((parts[1] + "=" * (-len(parts[1]) % 4)).encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _finalize(email, uid, tok):
    if tok:
        claims = decode_jwt_claims(str(tok))
        email = email or claims.get("emailId") or claims.get("email")
        uid = uid or claims.get("userId") or claims.get("uuid") or claims.get("sub")
    return (
        str(email).strip().lower() if email else None,
        str(uid).strip() if uid else None,
        str(tok).strip() if tok else None,
    )


def parse_google_or_token_input(raw_text: str) -> tuple[str | None, str | None, str | None]:
    """Parse (email, user_id, token) from a sunlighten:// URI, redirect URL, cookie, JSON, or bare JWT."""
    text = (raw_text or "").strip().strip("'\"")
    if not text or len(text) > MAX_URI_LEN * 2:
        return None, None, None
    if m := _USER_ID_COOKIE_RE.search(text):
        text = urllib.parse.unquote(m.group(1)).strip()
    if text[:7].lower().startswith(("%7b", "j%3a%7b")):
        text = urllib.parse.unquote(text).strip()
    if text.startswith("j:"):
        text = text[2:].strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                obj = obj["$user_id"] if isinstance(obj.get("$user_id"), dict) else obj
                return _finalize(obj.get("emailId") or obj.get("email"),
                                 obj.get("uuid") or obj.get("userId") or obj.get("user_id"), obj.get("token"))
        except json.JSONDecodeError:
            pass
    qparts: list[str] = []
    if any(ch in text for ch in ("?", "#", "://")):
        p = urllib.parse.urlparse(text)
        if p.query:
            qparts.append(p.query)
        if p.fragment:
            frag = p.fragment.lstrip("?")
            qparts.append(frag.split("?", 1)[1] if "?" in frag else frag)
        if not qparts and "?" in text:
            qparts.append(text.split("?", 1)[1].split("#", 1)[0])
    else:
        qparts.append(text)
    qs: dict[str, list[str]] = {}
    for qp in qparts:
        for k, vals in urllib.parse.parse_qs(qp, keep_blank_values=False).items():
            qs.setdefault(k.lower(), []).extend(vals)

    def pick(*keys):
        return next((qs[k][0] for k in keys if qs.get(k)), None)

    if tok := pick("token", "accesstoken", "access_token", "jwt"):
        return _finalize(pick("emailid", "email"), pick("uuid", "userid", "user_id", "id"), tok)
    return _finalize(None, None, text) if _JWT_RE.match(text) else (None, None, None)


def lights_logic_supports_interior(lights_logic, sauna_id: str) -> bool:
    """Port of Sunlighten's LIGHTS_LOGIC range check; defaults True if absent."""
    sid = normalize_sauna_id(sauna_id)
    if not isinstance(lights_logic, list) or not lights_logic or not sid:
        return True
    matches = [
        (k, e) for e in lights_logic if isinstance(e, dict)
        for k in (str(e.get("itemName", "")).lower(),) if k and k in sid
    ]
    if not matches:
        return True
    key, best = max(matches, key=lambda pair: len(pair[0]))
    try:
        num = int(sid.replace(key, "").replace("-", ""))
    except ValueError:
        return True
    rng, buf = best.get("range"), best.get("buffer")
    try:
        show = isinstance(rng, list) and len(rng) >= 2 and int(rng[0]) <= num <= int(rng[1])
    except (TypeError, ValueError):
        show = False
    if isinstance(buf, list) and len(buf) >= 2 and buf[0] is not None and buf[1] is not None:
        try:
            if int(buf[0]) <= num <= int(buf[1]):
                show = False
        except (TypeError, ValueError):
            pass
    return show


def norm_lights(lights, fallback=None) -> dict:
    fb = fallback if isinstance(fallback, dict) else {"internalLight": 0, "externalLight": "off"}
    src = lights if isinstance(lights, dict) else fb
    il = src["internalLight"] if "internalLight" in src else fb.get("internalLight")
    ext = src["externalLight"] if "externalLight" in src else fb.get("externalLight")
    return {"internalLight": clamp_int(il, 0, 10, 0), "externalLight": "on" if ext in ("on", True, 1) else "off"}


def default_wire_state(sauna_id: str, email: str) -> dict:
    return {
        "lights": {"internalLight": 0, "externalLight": "off"},
        "Program": {"ProgramName": "", "ProgramId": -1, "isCustomProgramActive": False, "heaters": {},
                    "preheatTime": 0, "duration": {"minutes": 0, "seconds": 0}},
        "SetTemperature": 60, "CabinTemperature": 32,
        "MetaData": {"UserEmail": email, "SaunaId": sauna_id, "TimeStamp": js_date_now(), "Device": "AA",
                     "lastCommandRecievedFromId": ""},
    }


def clone_wire_state(state: dict, sauna_id: str, email: str) -> dict:
    if not isinstance(state, dict):
        return default_wire_state(sauna_id, email)
    raw_prog, raw_meta = state.get("Program"), state.get("MetaData")
    prog: dict = raw_prog if isinstance(raw_prog, dict) else {}
    raw_dur = prog.get("duration")
    dur: dict = raw_dur if isinstance(raw_dur, dict) else {}
    heaters = prog.get("heaters")
    meta: dict = raw_meta if isinstance(raw_meta, dict) else {}
    return {
        "lights": norm_lights(state.get("lights")),
        "Program": {
            "ProgramName": clean_str(prog.get("ProgramName"), 80),
            "ProgramId": clamp_int(prog.get("ProgramId"), -1, 7, -1),
            "isCustomProgramActive": bool(prog.get("isCustomProgramActive", False)),
            "heaters": dict(heaters) if isinstance(heaters, dict) and len(heaters) <= 64
            else (list(heaters[:64]) if isinstance(heaters, list) else {}),
            "preheatTime": clamp_int(prog.get("preheatTime"), 0, 60, 0),
            "duration": {"minutes": clamp_int(dur.get("minutes"), 0, 360, 0), "seconds": clamp_int(dur.get("seconds"), 0, 59, 0)},
        },
        "SetTemperature": clamp_int(state.get("SetTemperature"), 0, 75, 60),
        "CabinTemperature": clamp_int(state.get("CabinTemperature"), -10, 110, 32),
        "MetaData": {"UserEmail": email, "SaunaId": sauna_id, "TimeStamp": js_date_now(), "Device": "AA",
                     "lastCommandRecievedFromId": clean_str(meta.get("lastCommandRecievedFromId"), 64)},
    }


def norm_custom_program(row: dict) -> dict:
    segs = row.get("segments") or row.get("heater_settings")
    return {
        "id": clean_str(row.get("id"), 80),
        "name": clean_str(row.get("name") or row.get("Custom_program_name") or "Custom Program", 80),
        "description": clean_str(row.get("description") or row.get("custom_program_description") or "", 140),
        "duration_min": clamp_int(row.get("duration_in_min") or row.get("custom_program_duration_in_min"), 1, 360, 30),
        "temp_c": clamp_int(row.get("temp") if row.get("temp") is not None else row.get("Custom_program_temperature"), 0, 75, 65),
        "segments": segs if isinstance(segs, (dict, list)) else {},
    }


def initial_state_payload(state: dict, device_id: str) -> str:
    return json.dumps({"state": state, "cmd": "set_initialState", "timeStamp": iso_utc_now(),
                       "deviceId": device_id, "sessionId": str(uuid.uuid4()), "self": "Web"}, separators=(",", ":"))


def command_payload(state: dict, cmd: str) -> str:
    return json.dumps({"state": state, "cmd": cmd, "timeStamp": iso_utc_now()}, separators=(",", ":"))


# ---------------------------------------------------------------- MQTT 3.1.1 framing

def encode_varint(n: int) -> bytes:
    if n < 0 or n > 268435455:
        raise ValueError("MQTT remaining length out of range")
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | 0x80 if n > 0 else byte)
        if n == 0:
            return bytes(out)


def decode_varint(buf: bytes | bytearray, offset: int) -> tuple[int | None, int]:
    mult, val, pos = 1, 0, offset
    for _ in range(4):
        if pos >= len(buf):
            return None, 0
        b = buf[pos]
        pos += 1
        val += (b & 0x7F) * mult
        if (b & 0x80) == 0:
            return val, pos - offset
        mult *= 128
    raise ValueError("Malformed MQTT remaining length")


def mqtt_str(s: str) -> bytes:
    raw = s.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def build_connect(client_id: str, username: str, password: str, keepalive: int = 45) -> bytes:
    body = mqtt_str("MQTT") + bytes([0x04, 0xC2]) + struct.pack("!H", keepalive) + mqtt_str(client_id) + mqtt_str(username) + mqtt_str(password)
    return bytes([0x10]) + encode_varint(len(body)) + body


def build_subscribe(packet_id: int, topic: str, qos: int = 0) -> bytes:
    body = struct.pack("!H", packet_id & 0xFFFF) + mqtt_str(topic) + bytes([qos & 0x03])
    return bytes([0x82]) + encode_varint(len(body)) + body


def build_publish(topic: str, payload: bytes) -> bytes:
    body = mqtt_str(topic) + payload
    return bytes([0x30]) + encode_varint(len(body)) + body


def build_puback(packet_id: int) -> bytes:
    return struct.pack("!BBH", 0x40, 2, packet_id & 0xFFFF)


PINGREQ, PINGRESP, DISCONNECT = b"\xC0\x00", b"\xD0\x00", b"\xE0\x00"


def split_packets(buf: bytearray, max_len: int = 512 * 1024) -> list[tuple[int, int, bytes]]:
    """Pop complete MQTT packets from buf. Returns [(type, flags, body)]; leaves partial data."""
    out = []
    while len(buf) >= 2:
        rem, nvar = decode_varint(buf, 1)
        if rem is None:
            break
        if rem > max_len:
            raise ValueError("MQTT packet exceeds size limit")
        if len(buf) < 1 + nvar + rem:
            break
        out.append((buf[0] >> 4, buf[0] & 0x0F, bytes(buf[1 + nvar: 1 + nvar + rem])))
        del buf[: 1 + nvar + rem]
    return out


def parse_publish(flags: int, body: bytes) -> tuple[str, int | None, bytes] | None:
    if len(body) < 2:
        return None
    tlen = struct.unpack("!H", body[:2])[0]
    if len(body) < 2 + tlen:
        return None
    topic, pos, qos = body[2: 2 + tlen].decode("utf-8", errors="replace"), 2 + tlen, (flags >> 1) & 0x03
    pid = None
    if qos > 0:
        if len(body) < pos + 2:
            return None
        pid, pos = struct.unpack("!H", body[pos: pos + 2])[0], pos + 2
    return topic, pid, body[pos:]
