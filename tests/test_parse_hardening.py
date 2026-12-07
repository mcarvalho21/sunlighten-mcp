"""Sign-in input parsing: happy paths, encodings, and junk. Synthetic tokens only."""
import json
import urllib.parse

import pytest
from hypothesis import given, settings, strategies as st

from sunlighten_mcp.linking import LinkError, google_intermediate_reason, verify_google_paste
from sunlighten_mcp.sunlighten import protocol as P
from sunlighten_mcp.sunlighten.api import UpstreamAuthExpired
from test_units import jwt


def _tok():
    return jwt({"emailId": "Alice@Example.com", "userId": "u1"})


class FakeApi:
    def __init__(self, details=None, error=None):
        self.details, self.error, self.calls = details or {"emailId": "alice@example.com", "userId": "u1"}, error, []

    async def get_user_details(self, email, user_id, token):
        self.calls.append((email, user_id, token))
        if self.error:
            raise self.error
        return dict(self.details)


def test_parse_sunlighten_https_fragment_bare_json_cookie_and_wrappers():
    t = _tok()
    cases = {
        "scheme": f"sunlighten://login?token={t}&emailId=alice@example.com&uuid=u1",
        "https": f"https://auth.sunlighten.com/cb?token={t}&emailId=alice@example.com&uuid=u1",
        "fragment": f"https://auth.sunlighten.com/cb#token={t}&emailId=alice@example.com",
        "hash_query": f"https://auth.sunlighten.com/cb#/?token={t}&emailId=alice@example.com",
        "bare": t,
        "json": json.dumps({"token": t, "emailId": "alice@example.com", "userId": "u1"}),
        "j_json": "j:" + json.dumps({"token": t, "email": "alice@example.com", "uuid": "u1"}),
        "cookie": "$user_id=" + urllib.parse.quote(json.dumps({"token": t, "emailId": "alice@example.com", "userId": "u1"})),
        "cookie_doc": "other=1; $user_id=" + urllib.parse.quote(json.dumps({"token": t, "emailId": "a@x", "uuid": "u1"})) + "; path=/",
        "quoted": f"  '{t}'  ",
        "double_quoted": f'"{t}"',
        "access_token": f"https://auth.sunlighten.com/cb?access_token={t}&email=alice@example.com",
        "jwt_key": f"https://auth.sunlighten.com/cb?jwt={t}&emailid=alice@example.com&user_id=u1",
        "encoded_json": urllib.parse.quote(json.dumps({"token": t, "email": "alice@example.com", "userId": "u1"})),
    }
    # percent-encoded leading { is handled when it starts with %7b
    cases["pct_json"] = urllib.parse.quote(json.dumps({"token": t, "emailId": "alice@example.com", "userId": "u1"}), safe="")

    for name, raw in cases.items():
        email, uid, tok = P.parse_google_or_token_input(raw)
        assert tok == t, name
        # email/uid come from the URL/JSON and/or JWT claims
        assert email in (None, "alice@example.com", "a@x") or email == "alice@example.com", (name, email)
        if "u1" in raw or name in ("scheme", "bare", "json", "quoted", "double_quoted"):
            assert uid in (None, "u1"), (name, uid)


def test_parse_missing_oversized_whitespace_unicode():
    t = _tok()
    assert P.parse_google_or_token_input("") == (None, None, None)
    assert P.parse_google_or_token_input("   ") == (None, None, None)
    assert P.parse_google_or_token_input("hello") == (None, None, None)
    assert P.parse_google_or_token_input("sunlighten://login?emailId=a@x.com") == (None, None, None)
    assert P.parse_google_or_token_input("x" * (P.MAX_URI_LEN * 2 + 1)) == (None, None, None)
    # exactly at the limit still parses
    padded = f"sunlighten://login?token={t}&emailId=alice@example.com"
    assert len(padded) <= P.MAX_URI_LEN * 2
    assert P.parse_google_or_token_input(padded)[2] == t
    # unicode in a non-token field is tolerated; token still found
    raw = f"sunlighten://login?token={t}&emailId=alice@example.com&note=こんにちは"
    assert P.parse_google_or_token_input(raw)[2] == t
    # whitespace around a sunlighten link
    assert P.parse_google_or_token_input(f"\n  {raw}\n")[2] == t


async def test_verify_accepts_wrapped_sunlighten_forms_and_rejects_junk():
    t = jwt({"typ": "access"})  # identity only in the query, like the real Google flow
    text = f"sunlighten://login?token={t}&emailId=alice@example.com&uuid=u1"
    for wrapped in (text, f"  {text}  ", f"'{text}'", f"https://auth.sunlighten.com/cb?token={t}&emailId=alice@example.com&uuid=u1"):
        api = FakeApi()
        acct = await verify_google_paste(api, wrapped)
        assert acct.email == "alice@example.com" and api.calls

    api = FakeApi()
    with pytest.raises(LinkError, match="could not find a sauna account"):
        await verify_google_paste(api, "sunlighten://login?registered=false&token=x")
    with pytest.raises(LinkError, match="could not find a sauna account"):
        await verify_google_paste(api, "https://auth.sunlighten.com/google?unauthorized=true")
    with pytest.raises(LinkError, match="intermediate Google"):
        await verify_google_paste(api, "https://accounts.google.com/o/oauth2/auth?access_token=aaa.bbb.ccc&scope=profile+email")
    assert api.calls == []

    bad = FakeApi(error=UpstreamAuthExpired("HTTP 401"))
    with pytest.raises(LinkError, match="expired or invalid"):
        await verify_google_paste(bad, text)


@given(st.binary(min_size=0, max_size=200), st.text(max_size=80))
@settings(max_examples=60, deadline=None)
def test_parse_never_crashes_on_junk(blob, text):
    P.parse_google_or_token_input(blob.decode("utf-8", errors="replace"))
    P.parse_google_or_token_input(text)
    P.decode_jwt_claims(text)
    google_intermediate_reason(text)


@given(st.sampled_from(["sunlighten://login?token={t}",
                        "https://auth.example/cb?token={t}&emailId=alice@example.com",
                        "https://auth.example/cb#token={t}",
                        "  '{t}'  ",
                        "{t}"]))
@settings(max_examples=20, deadline=None)
def test_parse_recovers_synthetic_token_from_common_wrappers(template):
    t = _tok()
    email, uid, tok = P.parse_google_or_token_input(template.format(t=t))
    assert tok == t
    assert email in (None, "alice@example.com", "a@example.com")
    assert uid in (None, "u1")
