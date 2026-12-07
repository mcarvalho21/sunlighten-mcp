import base64
import json
import os
import stat
import threading
import time

import pytest

from sunlighten_mcp.config import DEFAULT_HOME, HARD_MAX_DURATION_MIN, HARD_MAX_PREHEAT_MIN, HARD_MAX_TEMP_F, ConfigError, Settings
from sunlighten_mcp.state import Credentials, StateDb, ensure_home, scrub
from sunlighten_mcp.sunlighten import protocol as P


def jwt(claims):
    b = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{b}.c2ln"


# ---------------- protocol
def test_parse_google_inputs():
    t = jwt({"emailId": "A@Example.com", "userId": "u1"})
    assert P.parse_google_or_token_input(f"sunlighten://login?token={t}") == ("a@example.com", "u1", t)
    assert P.parse_google_or_token_input(f"https://x/cb#token={t}&emailId=a@example.com")[2] == t
    assert P.parse_google_or_token_input(t) == ("a@example.com", "u1", t)
    assert P.parse_google_or_token_input(json.dumps({"token": t, "email": "b@x.com"}))[0] == "b@x.com"
    assert P.parse_google_or_token_input("") == (None, None, None)
    assert P.parse_google_or_token_input("hello world") == (None, None, None)
    assert P.parse_google_or_token_input("x" * 10000) == (None, None, None)


def test_normalize_and_conversions():
    assert P.normalize_sauna_id("SL-ALICE-0001") == "slalice0001"
    assert P.normalize_sauna_id("ab_c d!") == "abcd"
    assert P.normalize_sauna_id(["X-1"]) == "x1" and P.normalize_sauna_id(None) == ""
    assert P.f_to_c(140) == 60 and P.c_to_f(60) == 140
    assert P.clamp_int("9e999", 0, 5, 3) == 3 and P.clamp_int(99, 0, 5, 3) == 5


def test_lights_logic():
    logic = [{"itemName": "sl", "range": [100, 200], "buffer": [150, 160]}]
    assert P.lights_logic_supports_interior(logic, "sl120") is True
    assert P.lights_logic_supports_interior(logic, "sl155") is False
    assert P.lights_logic_supports_interior(logic, "sl999") is False
    assert P.lights_logic_supports_interior([], "sl155") is True


def test_mqtt_framing_roundtrip():
    for n in (0, 127, 128, 16383, 16384, 2_097_151, 268_435_455):
        enc = P.encode_varint(n)
        assert P.decode_varint(enc, 0) == (n, len(enc))
    with pytest.raises(ValueError):
        P.encode_varint(268_435_456)
    buf = bytearray(P.build_publish("acp/x/in", b'{"a":1}') + P.PINGRESP + P.build_connect("c", "", "pw")[:3])
    pkts = P.split_packets(buf)
    assert [p[0] for p in pkts] == [3, 13] and len(buf) == 3       # partial CONNECT stays buffered
    assert P.parse_publish(pkts[0][1], pkts[0][2]) == ("acp/x/in", None, b'{"a":1}')
    with pytest.raises(ValueError):
        P.split_packets(bytearray(b"\x30\xff\xff\xff\x7f"), max_len=1000)


def test_wire_state_clone_clamps():
    st = P.clone_wire_state({"SetTemperature": 500, "Program": {"ProgramId": 99, "duration": {"minutes": 9999}}}, "s1", "e@x")
    assert st["SetTemperature"] == 75 and st["Program"]["ProgramId"] == 7 and st["Program"]["duration"]["minutes"] == 360


# ---------------- local state
def test_credentials_file_private_atomic_and_mtime(tmp_path):
    home = str(tmp_path / "st")
    ensure_home(home)
    assert stat.S_IMODE(os.stat(home).st_mode) == 0o700
    c = Credentials(os.path.join(home, "credentials.json"))
    assert c.load() is None and c.mtime() == 0
    c.save({"token": "t1", "email": "a@x"})
    assert stat.S_IMODE(os.stat(c.path).st_mode) == 0o600 and c.load()["token"] == "t1"
    m1 = c.mtime()
    time.sleep(0.01)
    c.update(status="needs_relink")
    assert c.load() == {"token": "t1", "email": "a@x", "status": "needs_relink"} and c.mtime() != m1
    assert [f for f in os.listdir(home) if f != "credentials.json"] == []     # no temp files left behind
    open(c.path, "w").write("{not json")
    assert c.load() is None
    assert c.clear() is True and not os.path.exists(c.path) and c.clear() is False


def test_scrub():
    out = scrub({"token": "a", "Password": "b", "nested": {"pasted": "c", "ok": 1}, "list": [{"access_code": "d"}], "email": "e"})
    assert out == {"token": "[redacted]", "Password": "[redacted]", "nested": {"pasted": "[redacted]", "ok": 1},
                   "list": [{"access_code": "[redacted]"}], "email": "e"}


def test_confirmations_single_use_even_concurrently(tmp_path):
    path = str(tmp_path / "s.db")
    db = StateDb(path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    cid = db.add_confirmation({"op": "x"}, "sum", 60)
    got = []
    dbs = [StateDb(path) for _ in range(6)]
    ts = [threading.Thread(target=lambda d=d: got.append(d.take_confirmation(cid))) for d in dbs]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(1 for row, _ in got if row) == 1
    assert db.take_confirmation("cf_nope") == (None, "Unknown confirmation_id.")
    old = db.add_confirmation({}, "s", 15)
    db._x("UPDATE confirmations SET expires_at=? WHERE id=?", (time.time() - 1, old))
    assert db.take_confirmation(old)[1].startswith("That confirmation expired")


def test_rate_hit_bucket(tmp_path, monkeypatch):
    db = StateDb(str(tmp_path / "s.db"))
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    assert [db.rate_hit("k", 3) for _ in range(3)] == [0, 0, 0]
    wait = db.rate_hit("k", 3)
    assert 19 < wait <= 20
    now[0] += 20.5
    assert db.rate_hit("k", 3) == 0 and db.rate_hit("other", 3) == 0


def test_audit_is_scrubbed(tmp_path):
    db = StateDb(str(tmp_path / "s.db"))
    db.audit("signed_in", email="a@x", token="SECRET-T", password="SECRET-P")
    rows = db.audit_rows(10)
    assert rows[0]["event"] == "signed_in" and "SECRET" not in json.dumps(rows)


# ---------------- config
def test_config_defaults_and_validation():
    s = Settings.from_env({})
    assert (s.max_temp_f, s.max_duration_min, s.max_preheat_min) == (167, 360, 60)
    assert (s.max_temp_f, s.max_duration_min, s.max_preheat_min) == (HARD_MAX_TEMP_F, HARD_MAX_DURATION_MIN, HARD_MAX_PREHEAT_MIN)
    assert s.home == DEFAULT_HOME and s.creds_path == os.path.join(DEFAULT_HOME, "credentials.json")
    assert not any(seg in DEFAULT_HOME.split("/") for seg in ("dist", "build", "out", "coverage", "target", ".cache"))
    assert Settings.from_env({"SUNLIGHTEN_MAX_TEMP_F": "140", "SUNLIGHTEN_MCP_HOME": "~/x"}).max_temp_f == 140
    for bad in ({"SUNLIGHTEN_MAX_DURATION_MIN": "abc"}, {"SUNLIGHTEN_MAX_TEMP_F": "79"},
                {"SUNLIGHTEN_API_URL": "ftp://x"}, {"SUNLIGHTEN_MQTT_URL": "https://x"}, {"SUNLIGHTEN_MCP_PORT": "80"}):
        with pytest.raises(ConfigError):
            Settings.from_env(bad)


def test_env_value_above_hard_max_is_clamped():
    assert Settings.from_env({"SUNLIGHTEN_MAX_TEMP_F": "200"}).max_temp_f == HARD_MAX_TEMP_F
    assert Settings.from_env({"SUNLIGHTEN_MAX_TEMP_F": "168"}).max_temp_f == HARD_MAX_TEMP_F
    assert Settings.from_env({"SUNLIGHTEN_MAX_DURATION_MIN": "999"}).max_duration_min == HARD_MAX_DURATION_MIN
    assert Settings.from_env({"SUNLIGHTEN_MAX_PREHEAT_MIN": "61"}).max_preheat_min == HARD_MAX_PREHEAT_MIN
    # lowering still works; exact ceiling is accepted
    assert Settings.from_env({"SUNLIGHTEN_MAX_TEMP_F": "150"}).max_temp_f == 150
    assert Settings.from_env({"SUNLIGHTEN_MAX_TEMP_F": "167"}).max_temp_f == HARD_MAX_TEMP_F
    assert Settings.from_env({"SUNLIGHTEN_MAX_DURATION_MIN": "360"}).max_duration_min == HARD_MAX_DURATION_MIN
    assert Settings.from_env({"SUNLIGHTEN_MAX_PREHEAT_MIN": "60"}).max_preheat_min == HARD_MAX_PREHEAT_MIN


def test_google_link_prefers_env(monkeypatch):
    from sunlighten_mcp.cli import REDIRECT_ENV, google_link_text
    monkeypatch.setenv(REDIRECT_ENV, "  sunlighten://login?token=from-env  ")
    monkeypatch.setattr("sunlighten_mcp.cli._read_secret", lambda prompt: "from-stdin")
    assert google_link_text() == "sunlighten://login?token=from-env"
    monkeypatch.setenv(REDIRECT_ENV, "   ")
    assert google_link_text() == "from-stdin"
    monkeypatch.delenv(REDIRECT_ENV, raising=False)
    assert google_link_text() == "from-stdin"


def test_update_refuses_to_clobber_corrupt_file(tmp_path):
    path = str(tmp_path / "st" / "credentials.json")
    c = Credentials(path)
    c.save({"token": "t1", "email": "a@x"})
    open(path, "w").write("{not json")
    with pytest.raises(OSError, match="unreadable"):
        c.update(status="needs_relink")
    assert open(path).read() == "{not json"          # original bytes left in place
    assert c.load() is None
    assert c.clear() is True and c.clear() is False   # logout is idempotent


def test_mqtt_proxy_selection(monkeypatch):
    from sunlighten_mcp.sunlighten.mqtt import proxy_for_connect

    # Isolate from the box environment.
    for k in (
        "SUNLIGHTEN_MQTT_PROXY", "SAND_EGRESS_TUNNEL_PROXY_ADDR",
        "WSS_PROXY", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
        "HTTP_PROXY", "http_proxy",
    ):
        monkeypatch.delenv(k, raising=False)

    prod = "wss://prod-mqtt.api.sunlighten.com:8083/mqtt"
    local = "ws://127.0.0.1:9/mqtt"
    assert proxy_for_connect(prod) is True
    assert proxy_for_connect(local) is None
    assert proxy_for_connect("ws://localhost:1883/mqtt") is None

    monkeypatch.setenv("SAND_EGRESS_TUNNEL_PROXY_ADDR", "127.0.0.1:8791")
    assert proxy_for_connect(prod) == "http://127.0.0.1:8791"
    assert proxy_for_connect(local) is None  # never proxy loopback, even on a box

    monkeypatch.setenv("HTTPS_PROXY", "http://corp-proxy:8080")
    assert proxy_for_connect(prod) is True  # standard env wins; websockets reads it
    monkeypatch.delenv("HTTPS_PROXY")

    monkeypatch.setenv("SUNLIGHTEN_MQTT_PROXY", "direct")
    assert proxy_for_connect(prod) is None
    monkeypatch.setenv("SUNLIGHTEN_MQTT_PROXY", "http://explicit:9999")
    assert proxy_for_connect(prod) == "http://explicit:9999"
    monkeypatch.setenv("SUNLIGHTEN_MQTT_PROXY", "10.0.0.2:3128")
    assert proxy_for_connect(prod) == "http://10.0.0.2:3128"
