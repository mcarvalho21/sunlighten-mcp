import base64
import json
import time

import pytest

from sunlighten_hosted.config import ConfigError, Settings
from sunlighten_hosted.kms import AwsKms, GcpKms, KmsError, LocalKms, link_aad, open_sealed, seal
from sunlighten_hosted.ratelimit import RateLimiter
from sunlighten_hosted.store import Store, scrub
from sunlighten_hosted.sunlighten import protocol as P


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


# ---------------- KMS / envelope encryption
def test_envelope_roundtrip_aad_binding_and_tamper():
    k = LocalKms({"k1": b"\x02" * 32}, "k1")
    blob = seal(k, {"token": "secret-tok"}, link_aad("u_a"))
    assert "secret-tok" not in blob
    assert open_sealed(k, blob, link_aad("u_a")) == {"token": "secret-tok"}
    with pytest.raises(KmsError):
        open_sealed(k, blob, link_aad("u_b"))                     # copied to another user's row
    env = json.loads(blob)
    env["ct"] = base64.b64encode(b"\x00" * 30).decode()
    with pytest.raises(KmsError):
        open_sealed(k, json.dumps(env), link_aad("u_a"))
    with pytest.raises(KmsError):
        open_sealed(LocalKms({"k1": b"\x03" * 32}, "k1"), blob, link_aad("u_a"))   # wrong master key


def test_local_kms_rotation_and_spec():
    old = LocalKms({"k1": b"\x02" * 32}, "k1")
    blob = seal(old, {"t": 1}, b"aad")
    spec = f"k2:{base64.b64encode(b'\x05' * 32).decode()},k1:{base64.b64encode(b'\x02' * 32).decode()}"
    new = LocalKms.from_spec(spec)
    assert new.primary == "k2" and open_sealed(new, blob, b"aad") == {"t": 1}
    assert json.loads(seal(new, {"t": 2}, b"aad"))["kid"] == "k2"
    for bad in ("", "nokey", "k1:notbase64!!", f"k1:{base64.b64encode(b'short').decode()}"):
        with pytest.raises(KmsError):
            LocalKms.from_spec(bad)


class _FakeGcp:
    def __init__(self):
        self.k = LocalKms({"g": b"\x09" * 32}, "g")

    def encrypt(self, request):
        assert request["additional_authenticated_data"]
        return type("R", (), {"ciphertext": self.k.wrap(request["plaintext"], request["additional_authenticated_data"])[1]})

    def decrypt(self, request):
        return type("R", (), {"plaintext": self.k.unwrap("g", request["ciphertext"], request["additional_authenticated_data"])})


class _FakeAws:
    def __init__(self):
        self.k = LocalKms({"a": b"\x08" * 32}, "a")

    def encrypt(self, KeyId, Plaintext, EncryptionContext):
        return {"KeyId": KeyId, "CiphertextBlob": self.k.wrap(Plaintext, EncryptionContext["aad"].encode())[1]}

    def decrypt(self, KeyId, CiphertextBlob, EncryptionContext):
        return {"Plaintext": self.k.unwrap("a", CiphertextBlob, EncryptionContext["aad"].encode())}


@pytest.mark.parametrize("kms", [GcpKms("projects/p/locations/l/keyRings/r/cryptoKeys/k", client=_FakeGcp()),
                                 AwsKms("arn:aws:kms:us-east-1:1:key/x", client=_FakeAws())])
def test_cloud_kms_adapters_with_fake_clients(kms):
    blob = seal(kms, {"token": "t"}, link_aad("u1"))
    assert open_sealed(kms, blob, link_aad("u1")) == {"token": "t"}
    with pytest.raises(KmsError):
        open_sealed(kms, blob, link_aad("u2"))


# ---------------- store
def test_store_codes_tokens_confirmations(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    uid = s.upsert_user("A@x.com", "sl1")
    assert s.upsert_user("a@x.com", "sl1") == uid
    code = s.add_code(client_id="c", user_id=uid, redirect_uri="r", code_challenge="x", scope="sauna", resource="m")
    row, replay = s.consume_code(code)
    assert row and not replay
    t = s.issue_tokens(user_id=uid, client_id="c", scope="sauna", resource="m", access_ttl=60, refresh_ttl=60)
    s.mark_code_family(row["code_hash"], t["family_id"])
    assert s.consume_code(code) == (None, True)
    assert s.token(t["access_token"], "access")["revoked"] == 1
    assert s.token(t["access_token"], "refresh") is None                  # kinds don't cross
    cf = s.add_confirmation(uid, {"op": "start"}, "sum", 60)
    assert s.take_confirmation(cf, "someone-else") == (None, "Unknown confirmation_id.")
    assert s.take_confirmation(cf, uid)[0]["action"] == {"op": "start"}
    assert s.take_confirmation(cf, uid)[1].startswith("That confirmation was already used")
    raw = open(tmp_path / "t.db", "rb").read()
    assert t["access_token"].encode() not in raw and code.encode() not in raw


def test_audit_scrub():
    out = scrub({"tool": "x", "args": {"password": "p", "temp_f": 120}, "access_token": "t", "nested": [{"pasted": "s"}]})
    assert out == {"tool": "x", "args": {"password": "[redacted]", "temp_f": 120}, "access_token": "[redacted]", "nested": [{"pasted": "[redacted]"}]}


# ---------------- config / rate limit
BASE_ENV = {"SH_BASE_URL": "https://sauna.example.com", "SUNLIGHTEN_AUTH_URL": "https://a", "SUNLIGHTEN_API_URL": "https://b",
            "SUNLIGHTEN_GQL_URL": "https://c/v1/graphql", "SUNLIGHTEN_MQTT_URL": "wss://d:8083/mqtt"}


def test_config():
    s = Settings.from_env(BASE_ENV)
    assert s.mcp_url == "https://sauna.example.com/mcp" and s.max_temp_f == 150 and s.max_duration_min == 60
    with pytest.raises(ConfigError):
        Settings.from_env(BASE_ENV | {"SH_BASE_URL": "http://sauna.example.com"})
    assert Settings.from_env(BASE_ENV | {"SH_BASE_URL": "http://localhost:8080"}).base_url == "http://localhost:8080"
    with pytest.raises(ConfigError):
        Settings.from_env(BASE_ENV | {"SH_MAX_TEMP_F": "200"})              # above Sunlighten's 167F ceiling
    with pytest.raises(ConfigError):
        Settings.from_env({k: v for k, v in BASE_ENV.items() if k != "SUNLIGHTEN_MQTT_URL"})
    with pytest.raises(ConfigError):
        Settings.from_env(BASE_ENV | {"SUNLIGHTEN_MQTT_URL": "https://d"})


def test_rate_limiter(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    rl = RateLimiter()
    assert [rl.hit("k", 2) for _ in range(3)][:2] == [0.0, 0.0]
    assert rl.hit("k", 2) > 0
    now[0] += 30
    assert rl.hit("k", 2) == 0.0
    assert rl.hit("other", 2) == 0.0
