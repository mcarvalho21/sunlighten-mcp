"""Settings, read from environment variables. See .env.example."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import urlparse

HARD_MAX_TEMP_F = 167      # Sunlighten's own ceiling (75 C)
HARD_MAX_DURATION_MIN = 360
HARD_MAX_PREHEAT_MIN = 60


class ConfigError(Exception):
    pass


def _int(env, name, default, lo, hi):
    raw = env.get(name)
    if raw in (None, ""):
        return default
    try:
        v = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer") from None
    if not lo <= v <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return v


@dataclass
class Settings:
    base_url: str
    sunlighten_auth_url: str
    sunlighten_api_url: str
    sunlighten_gql_url: str
    sunlighten_mqtt_url: str
    data_dir: str = "./data"
    kms: str = "local"
    local_master_keys: str = ""          # "kid1:base64key,kid2:base64key"; first is primary
    gcp_kms_key: str = ""
    aws_kms_key_id: str = ""
    max_temp_f: int = 150
    max_duration_min: int = 60
    max_preheat_min: int = 30
    confirm_ttl_sec: int = 120
    mqtt_idle_sec: int = 120
    mqtt_probe_wait_sec: float = 2.5
    session_idle_sec: int = 900
    access_ttl_sec: int = 3600
    refresh_ttl_sec: int = 30 * 86400
    rl_tool_per_min: int = 30
    rl_control_per_min: int = 6
    rl_auth_per_min: int = 10
    trust_proxy: bool = False
    allowed_origins: list[str] = field(default_factory=list)
    max_clients: int = 5000

    @property
    def issuer(self) -> str:
        return self.base_url

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/mcp"

    @property
    def db_path(self) -> str:
        return os.path.join(self.data_dir, "sunlighten-hosted.db")

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)

        def req(name):
            v = (env.get(name) or "").strip()
            if not v:
                raise ConfigError(f"{name} is required (see .env.example)")
            return v

        base = req("SH_BASE_URL").rstrip("/")
        p = urlparse(base)
        loopback = p.hostname in ("localhost", "127.0.0.1", "::1")
        if p.scheme != "https" and not (p.scheme == "http" and loopback):
            raise ConfigError("SH_BASE_URL must be https:// (http:// only allowed for localhost)")
        s = cls(
            base_url=base,
            sunlighten_auth_url=req("SUNLIGHTEN_AUTH_URL"),
            sunlighten_api_url=req("SUNLIGHTEN_API_URL"),
            sunlighten_gql_url=req("SUNLIGHTEN_GQL_URL"),
            sunlighten_mqtt_url=req("SUNLIGHTEN_MQTT_URL"),
            data_dir=env.get("SH_DATA_DIR") or "./data",
            kms=(env.get("SH_KMS") or "local").lower(),
            local_master_keys=env.get("SH_LOCAL_MASTER_KEYS") or "",
            gcp_kms_key=env.get("SH_GCP_KMS_KEY") or "",
            aws_kms_key_id=env.get("SH_AWS_KMS_KEY_ID") or "",
            max_temp_f=_int(env, "SH_MAX_TEMP_F", 150, 80, HARD_MAX_TEMP_F),
            max_duration_min=_int(env, "SH_MAX_DURATION_MIN", 60, 1, HARD_MAX_DURATION_MIN),
            max_preheat_min=_int(env, "SH_MAX_PREHEAT_MIN", 30, 0, HARD_MAX_PREHEAT_MIN),
            confirm_ttl_sec=_int(env, "SH_CONFIRM_TTL_SEC", 120, 15, 900),
            mqtt_idle_sec=_int(env, "SH_MQTT_IDLE_SEC", 120, 5, 3600),
            session_idle_sec=_int(env, "SH_SESSION_IDLE_SEC", 900, 10, 86400),
            access_ttl_sec=_int(env, "SH_ACCESS_TTL_SEC", 3600, 60, 86400),
            refresh_ttl_sec=_int(env, "SH_REFRESH_TTL_SEC", 30 * 86400, 3600, 365 * 86400),
            rl_tool_per_min=_int(env, "SH_RL_TOOL_PER_MIN", 30, 1, 10000),
            rl_control_per_min=_int(env, "SH_RL_CONTROL_PER_MIN", 6, 1, 1000),
            rl_auth_per_min=_int(env, "SH_RL_AUTH_PER_MIN", 10, 1, 10000),
            trust_proxy=(env.get("SH_TRUST_PROXY") or "0") in ("1", "true", "yes"),
            allowed_origins=[o.strip().rstrip("/") for o in (env.get("SH_ALLOWED_ORIGINS") or "").split(",") if o.strip()],
        )
        for name in ("sunlighten_auth_url", "sunlighten_api_url", "sunlighten_gql_url"):
            if urlparse(getattr(s, name)).scheme not in ("https", "http"):
                raise ConfigError(f"{name.upper()} must be http(s)")
        if urlparse(s.sunlighten_mqtt_url).scheme not in ("wss", "ws"):
            raise ConfigError("SUNLIGHTEN_MQTT_URL must be ws(s)://")
        return s
