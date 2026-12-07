"""Async per-call Sunlighten REST + GraphQL client. Holds no user state; the token is passed per call."""
from __future__ import annotations

import asyncio
import json

import httpx

from sunlighten_mcp import __version__
from .protocol import (GQL_CUSTOM_PROGRAMS, GQL_SCHEDULES, MAX_PROGRAMS, MAX_SCHEDULES, clamp_int, clean_str,
                       norm_custom_program, normalize_sauna_id)

MAX_HTTP_BYTES = 2 * 1024 * 1024
RETRYABLE_STATUS = frozenset({502, 503, 504})
MAX_ATTEMPTS = 3
RETRY_BASE_SEC = 0.02


class UpstreamAuthExpired(Exception):
    """Sunlighten rejected the stored token (re-login or re-link needed)."""


class UpstreamError(Exception):
    pass


def _is_ok(resp: dict) -> bool:
    return resp.get("result") is True or str(resp.get("result", "")).lower() == "true"


class SunlightenApi:
    def __init__(self, auth_url: str, api_url: str, gql_url: str, timeout: float = 10.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.auth_url, self.api_url, self.gql_url = auth_url.rstrip("/"), api_url.rstrip("/"), gql_url
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport, follow_redirects=False,
                                         headers={"Accept": "application/json", "User-Agent": f"sunlighten-mcp/{__version__}"})

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _json(self, method: str, url: str, body: dict | None = None, token: str | None = None) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        last_err: Exception | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                resp = await self._client.request(method, url, json=body, headers=headers)
            except httpx.HTTPError as exc:
                last_err = UpstreamError(f"Network error talking to Sunlighten ({exc.__class__.__name__})")
                if attempt + 1 >= MAX_ATTEMPTS:
                    raise last_err from None
                await asyncio.sleep(RETRY_BASE_SEC * (2 ** attempt))
                continue
            if resp.status_code in RETRYABLE_STATUS and attempt + 1 < MAX_ATTEMPTS:
                last_err = UpstreamError(f"HTTP {resp.status_code}")
                await asyncio.sleep(RETRY_BASE_SEC * (2 ** attempt))
                continue
            if resp.status_code == 401:
                raise UpstreamAuthExpired("Sunlighten session expired (HTTP 401)")
            if len(resp.content) > MAX_HTTP_BYTES:
                raise UpstreamError("Response exceeded size limit")
            try:
                obj = resp.json() if resp.content else {}
            except (json.JSONDecodeError, ValueError):
                raise UpstreamError(f"Invalid response from Sunlighten (HTTP {resp.status_code})") from None
            if resp.status_code >= 400:
                msg = obj.get("value") or obj.get("message") or obj.get("error") if isinstance(obj, dict) else None
                raise UpstreamError(clean_str(msg, 200) if msg else f"HTTP {resp.status_code}")
            return obj if isinstance(obj, dict) else {}
        raise last_err or UpstreamError("Sunlighten request failed")

    async def login(self, email: str, password: str) -> tuple[str, str]:
        """Return (user_id, token)."""
        resp = await self._json("POST", f"{self.auth_url}/login", {"emailId": email.strip().lower(), "password": password})
        if not _is_ok(resp):
            val = resp.get("value") or resp.get("message") or "Invalid email or password"
            if str(val) == "No password is linked to the user":
                raise UpstreamError("This Sunlighten account uses Google sign-in. Use the Google tab instead.")
            raise UpstreamError(clean_str(val, 200))
        tok, uid = str(resp.get("token") or "").strip(), str(resp.get("userId") or resp.get("uuid") or "").strip()
        if not tok or not uid:
            raise UpstreamError("Login response missing token or userId")
        return uid, tok

    async def get_user_details(self, email: str, user_id: str, token: str) -> dict:
        resp = await self._json("POST", f"{self.api_url}/users/v2/getDetails", {"emailId": email, "userId": user_id}, token=token)
        if not _is_ok(resp) or not isinstance(resp.get("value"), dict):
            msg = resp.get("value") or resp.get("message") or "Failed to load account details"
            if "token" in str(msg).lower() or "unauthor" in str(msg).lower():
                raise UpstreamAuthExpired(clean_str(msg, 160))
            raise UpstreamError(clean_str(msg, 200))
        return resp["value"]

    async def _gql_list(self, query: str, key: str, token: str, limit: int) -> list[dict]:
        data = (await self._json("POST", self.gql_url, {"query": query}, token=token)).get("data")
        items = data.get(key) if isinstance(data, dict) else None
        return [r for r in items[:limit] if isinstance(r, dict) and not r.get("is_deleted")] if isinstance(items, list) else []

    async def get_custom_programs(self, token: str) -> list[dict]:
        return [norm_custom_program(r) for r in await self._gql_list(GQL_CUSTOM_PROGRAMS, "customprograms", token, MAX_PROGRAMS)]

    async def get_schedules(self, token: str) -> list[dict]:
        return [
            {"id": clean_str(r.get("id"), 80), "name": clean_str(r.get("name") or r.get("program_name") or "Scheduled", 80),
             "program_name": clean_str(r.get("program_name") or "", 80), "sauna_id": normalize_sauna_id(r.get("saunaId")),
             "start_time": clean_str(r.get("program_start_time"), 48),
             "duration_min": clamp_int(r.get("program_in_min"), 0, 360, 30),
             "preheat_min": clamp_int(r.get("preheat_in_min"), 0, 60, 0)}
            for r in await self._gql_list(GQL_SCHEDULES, "scheduleprograms", token, MAX_SCHEDULES)
        ]
