"""Settings from environment variables. Defaults point at the real Sunlighten cloud, because
that's what a signed-in user needs. Tests always override them with the mock."""
from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse

HARD_MAX_TEMP_F = 167      # Sunlighten's own ceiling (75 C)
HARD_MAX_DURATION_MIN = 360
HARD_MAX_PREHEAT_MIN = 60
DEFAULT_HOME = "/workspace/sunlighten-mcp-state"   # survives box refreshes (not dist/build/.cache)


class ConfigError(Exception):
    pass


def _int(env, name, default, lo, hi, clamp_high: bool = False):
    raw = env.get(name)
    if raw in (None, ""):
        return default
    try:
        v = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer") from None
    if clamp_high and v > hi:
        v = hi
    if not lo <= v <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return v


@dataclass
class Settings:
    home: str = DEFAULT_HOME
    auth_url: str = "https://auth.sunlighten.com"
    api_url: str = "https://api.sunlighten.com"
    gql_url: str = "https://prod-graphql.api.sunlighten.com/v1/graphql"
    mqtt_url: str = "wss://prod-mqtt.api.sunlighten.com:8083/mqtt"
    max_temp_f: int = HARD_MAX_TEMP_F
    max_duration_min: int = HARD_MAX_DURATION_MIN
    max_preheat_min: int = HARD_MAX_PREHEAT_MIN
    confirm_ttl_sec: int = 120
    mqtt_idle_sec: int = 120
    mqtt_probe_wait_sec: float = 2.5
    rl_tool_per_min: int = 30
    rl_control_per_min: int = 6
    http_port: int = 8766

    @property
    def creds_path(self) -> str:
        return os.path.join(self.home, "credentials.json")

    @property
    def db_path(self) -> str:
        return os.path.join(self.home, "state.db")

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        d = cls()
        s = cls(
            home=os.path.abspath(os.path.expanduser(env.get("SUNLIGHTEN_MCP_HOME") or d.home)),
            auth_url=(env.get("SUNLIGHTEN_AUTH_URL") or d.auth_url).rstrip("/"),
            api_url=(env.get("SUNLIGHTEN_API_URL") or d.api_url).rstrip("/"),
            gql_url=env.get("SUNLIGHTEN_GQL_URL") or d.gql_url,
            mqtt_url=env.get("SUNLIGHTEN_MQTT_URL") or d.mqtt_url,
            max_temp_f=_int(env, "SUNLIGHTEN_MAX_TEMP_F", HARD_MAX_TEMP_F, 80, HARD_MAX_TEMP_F, clamp_high=True),
            max_duration_min=_int(env, "SUNLIGHTEN_MAX_DURATION_MIN", HARD_MAX_DURATION_MIN, 1, HARD_MAX_DURATION_MIN, clamp_high=True),
            max_preheat_min=_int(env, "SUNLIGHTEN_MAX_PREHEAT_MIN", HARD_MAX_PREHEAT_MIN, 0, HARD_MAX_PREHEAT_MIN, clamp_high=True),
            confirm_ttl_sec=_int(env, "SUNLIGHTEN_CONFIRM_TTL_SEC", 120, 15, 900),
            mqtt_idle_sec=_int(env, "SUNLIGHTEN_MQTT_IDLE_SEC", 120, 5, 3600),
            rl_tool_per_min=_int(env, "SUNLIGHTEN_RL_TOOL_PER_MIN", 30, 1, 10000),
            rl_control_per_min=_int(env, "SUNLIGHTEN_RL_CONTROL_PER_MIN", 6, 1, 1000),
            http_port=_int(env, "SUNLIGHTEN_MCP_PORT", 8766, 1024, 65535),
        )
        for name in ("auth_url", "api_url", "gql_url"):
            if urlparse(getattr(s, name)).scheme not in ("https", "http"):
                raise ConfigError(f"SUNLIGHTEN_{name.upper()} must be http(s)")
        if urlparse(s.mqtt_url).scheme not in ("wss", "ws"):
            raise ConfigError("SUNLIGHTEN_MQTT_URL must be ws(s)://")
        return s
