"""Linking rules, using only synthetic tokens (never real Sunlighten or Google credentials)."""
import base64
import json

import pytest

from sunlighten_mcp.linking import LinkError, google_intermediate_reason, verify_google_paste
from sunlighten_mcp.sunlighten.api import UpstreamAuthExpired


def jwt(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{body}.c2ln"


class FakeApi:
    def __init__(self, details=None, error=None):
        self.details, self.error, self.calls = details, error, []

    async def get_user_details(self, email, user_id, token):
        self.calls.append({"email": email, "user_id": user_id, "token": token})
        if self.error:
            raise self.error
        return dict(self.details)


async def test_sunlighten_link_with_identity_only_in_query_succeeds():
    """Sunlighten Google-flow tokens may omit email/userId in the JWT; the query carries them."""
    tok = jwt({"typ": "access", "iat": 1, "exp": 9_000_000_000})  # no emailId / userId / sub
    text = f"sunlighten://login?token={tok}&emailId=alice@example.com&uuid=uid-alice"
    api = FakeApi(details={"emailId": "alice@example.com", "userId": "uid-alice"})
    acct = await verify_google_paste(api, text)
    assert acct.email == "alice@example.com" and acct.sunlighten_user_id == "uid-alice" and acct.method == "google"
    assert api.calls == [{"email": "alice@example.com", "user_id": "uid-alice", "token": tok}]


async def test_bare_token_without_claims_still_asks_the_api():
    """The daemon calls get_user_details whenever a token is present, even with no email/uid."""
    tok = jwt({"typ": "access"})
    api = FakeApi(details={"emailId": "alice@example.com", "userId": "uid-alice"})
    acct = await verify_google_paste(api, tok)
    assert acct.email == "alice@example.com" and api.calls == [{"email": "", "user_id": "", "token": tok}]


async def test_google_shaped_url_and_token_are_rejected_without_calling_the_api():
    api = FakeApi(details={"emailId": "should-not-be-used", "userId": "x"})
    gtok = jwt({"iss": "https://accounts.google.com", "scope": "profile email", "aud": "example.apps.googleusercontent.com"})
    cases = (
        f"https://accounts.google.com/o/oauth2/v2/auth?access_token={gtok}&scope=profile+email",
        f"https://oauth2.googleapis.com/token?access_token={gtok}",
        gtok,
        jwt({"scope": "profile email", "token_type": "Bearer"}),  # no iss, no identity
    )
    for text in cases:
        api.calls.clear()
        with pytest.raises(LinkError, match="intermediate Google"):
            await verify_google_paste(api, text)
        assert api.calls == [], text
        assert google_intermediate_reason(text)


async def test_sunlighten_scheme_is_not_treated_as_google_even_if_token_has_scope():
    tok = jwt({"scope": "profile email", "typ": "access"})  # odd but not a Google URL
    text = f"sunlighten://login?token={tok}&emailId=alice@example.com&uuid=uid-alice"
    assert google_intermediate_reason(text) is None
    api = FakeApi(details={"emailId": "alice@example.com", "userId": "uid-alice"})
    acct = await verify_google_paste(api, text)
    assert acct.email == "alice@example.com"


async def test_unauthorized_and_invalid_tokens_still_fail():
    api = FakeApi(details={"emailId": "alice@example.com", "userId": "uid-alice"})
    with pytest.raises(LinkError, match="could not find a sauna account"):
        await verify_google_paste(api, "sunlighten://login?registered=false")
    with pytest.raises(LinkError, match="could not find a sauna account"):
        await verify_google_paste(api, "https://auth.sunlighten.com/login?unauthorized=1")
    assert api.calls == []

    tok = jwt({"typ": "access"})
    text = f"sunlighten://login?token={tok}&emailId=alice@example.com&uuid=uid-alice"
    bad = FakeApi(error=UpstreamAuthExpired("Unauthorized"))
    with pytest.raises(LinkError, match="expired or invalid"):
        await verify_google_paste(bad, text)
    assert len(bad.calls) == 1

    with pytest.raises(LinkError, match="No Sunlighten token found"):
        await verify_google_paste(api, "hello world")


async def test_claim_identity_must_agree_with_api():
    """If the JWT names an account, a different API reply is refused (confused-deputy / IDOR)."""
    tok = jwt({"emailId": "carol@example.com", "userId": "uid-carol"})
    text = f"sunlighten://login?token={tok}&emailId=alice@example.com&uuid=uid-alice"
    api = FakeApi(details={"emailId": "alice@example.com", "userId": "uid-alice"})
    with pytest.raises(LinkError, match="different account"):
        await verify_google_paste(api, text)
    assert api.calls  # the API was consulted; the reply was rejected
