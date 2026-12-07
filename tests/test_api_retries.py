"""HTTP client: 5xx and network retries, 401 not retried, 4xx not retried. No real network."""
import httpx
import pytest

from sunlighten_mcp.sunlighten.api import SunlightenApi, UpstreamAuthExpired, UpstreamError


def api_with(handler) -> SunlightenApi:
    return SunlightenApi("http://auth.test", "http://api.test", "http://gql.test/gql",
                         transport=httpx.MockTransport(handler), timeout=2.0)


async def test_retries_503_then_succeeds():
    hits = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        if hits["n"] < 3:
            return httpx.Response(503, json={"message": "busy"})
        return httpx.Response(200, json={"result": True, "token": "tok", "userId": "u1"})

    api = api_with(handler)
    try:
        uid, tok = await api.login("a@x.com", "pw")
        assert (uid, tok) == ("u1", "tok") and hits["n"] == 3
    finally:
        await api.aclose()


async def test_retries_network_error_then_succeeds():
    hits = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        if hits["n"] == 1:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"result": True, "value": {"emailId": "a@x.com", "userId": "u1"}})

    api = api_with(handler)
    try:
        d = await api.get_user_details("a@x.com", "u1", "tok")
        assert d["emailId"] == "a@x.com" and hits["n"] == 2
    finally:
        await api.aclose()


async def test_gives_up_after_three_5xx():
    hits = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        return httpx.Response(502, json={"message": "bad gateway"})

    api = api_with(handler)
    try:
        with pytest.raises(UpstreamError, match="bad gateway"):
            await api.login("a@x.com", "pw")
        assert hits["n"] == 3
    finally:
        await api.aclose()


async def test_401_and_4xx_are_not_retried():
    hits = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        if request.url.path.endswith("/login"):
            return httpx.Response(400, json={"result": False, "value": "nope"})
        return httpx.Response(401, json={"message": "Unauthorized"})

    api = api_with(handler)
    try:
        with pytest.raises(UpstreamError, match="nope"):
            await api.login("a@x.com", "pw")
        with pytest.raises(UpstreamAuthExpired, match="401"):
            await api.get_user_details("a@x.com", "u1", "tok")
        assert hits["n"] == 2
        assert api._client.headers["User-Agent"].startswith("sunlighten-mcp/")
    finally:
        await api.aclose()
