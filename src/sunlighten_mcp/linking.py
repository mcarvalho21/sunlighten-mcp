"""Link a Sunlighten account: verify a captured Google redirect/token or email+password with
Sunlighten. Account identity comes from Sunlighten's get_user_details response."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

from .sunlighten import protocol as P
from .sunlighten.api import SunlightenApi, UpstreamAuthExpired, UpstreamError


class LinkError(Exception):
    pass


@dataclass
class VerifiedAccount:
    email: str
    sunlighten_user_id: str
    token: str
    password: str | None
    method: str


# Intermediate Google hosts — not the final sunlighten:// callback.
_GOOGLE_HOST_SUFFIXES = (".google.com", ".googleapis.com", ".googleusercontent.com")
_GOOGLE_ISS_MARKERS = ("accounts.google.com", "googleapis.com", "//google.com/")
_NOT_SUNLIGHTEN_REDIRECT = (
    "This looks like an intermediate Google sign-in URL or token, not the final Sunlighten "
    "login redirect. Recapture the redirect after Google approval (do not display it), set "
    "SUNLIGHTEN_REDIRECT_URL from a mode-0600 temp file (do not echo it), run sign-in --google "
    "again, then shred the file (see SETUP.md)."
)


def claimed_email_from_paste(text: str) -> str | None:
    email, _uid, tok = P.parse_google_or_token_input(text)
    claims = P.decode_jwt_claims(tok or "")
    return (claims.get("emailId") or claims.get("email") or email or "").strip().lower() or None


def _hostname(text: str) -> str:
    try:
        return (urlparse((text or "").strip()).hostname or "").lower()
    except ValueError:
        return ""


def _is_google_host(host: str) -> bool:
    return host == "google.com" or any(host.endswith(s) for s in _GOOGLE_HOST_SUFFIXES)


def google_intermediate_reason(text: str) -> str | None:
    """If this is clearly a Google intermediate (not a Sunlighten callback), return the error."""
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        parsed = None
    scheme = (parsed.scheme or "").lower() if parsed else ""
    if scheme == "sunlighten":
        return None
    host = _hostname(raw)
    if _is_google_host(host):
        return _NOT_SUNLIGHTEN_REDIRECT
    _email, _uid, tok = P.parse_google_or_token_input(raw)
    claims = P.decode_jwt_claims(tok or "")
    iss = str(claims.get("iss") or "").lower()
    if any(m in iss for m in _GOOGLE_ISS_MARKERS):
        return _NOT_SUNLIGHTEN_REDIRECT
    # Google access tokens often have scope/scp (e.g. "profile email") and no Sunlighten identity.
    scope = str(claims.get("scope") or claims.get("scp") or "").strip()
    if scope and not (claims.get("emailId") or claims.get("userId") or claims.get("uuid") or _email or _uid):
        return _NOT_SUNLIGHTEN_REDIRECT
    return None


async def verify_google_paste(api: SunlightenApi, text: str) -> VerifiedAccount:
    low = (text or "").lower()
    if "unauthorized" in low or "registered=false" in low:
        raise LinkError("Sunlighten could not find a sauna account linked to that Google email.")
    if reason := google_intermediate_reason(text):
        raise LinkError(reason)
    email, uid, tok = P.parse_google_or_token_input(text)
    if not tok:
        raise LinkError("No Sunlighten token found. Recapture the final login redirect after Google approval (see SETUP.md).")
    claims = P.decode_jwt_claims(tok)
    claim_email = str(claims.get("emailId") or claims.get("email") or "").strip().lower()
    claim_uid = str(claims.get("userId") or claims.get("uuid") or claims.get("sub") or "").strip()
    # Identity is whatever get_user_details returns. Email/uid from the URL or claims are only
    # request hints, matching the working daemon's _complete_token_login. If the JWT itself
    # names an account, that must agree with the API (guards a confused-deputy / IDOR reply).
    try:
        details = await api.get_user_details(email or "", uid or "", tok)
    except UpstreamAuthExpired:
        raise LinkError("Sunlighten rejected that token (expired or invalid). Sign in with Google again and recapture the login redirect (see SETUP.md).") from None
    except UpstreamError as exc:
        raise LinkError(f"Sunlighten error: {exc}") from None
    return _bind(details, email or "", uid or "", tok, None, "google",
                 require_email=claim_email, require_uid=claim_uid)


async def verify_password(api: SunlightenApi, email: str, password: str, remember: bool) -> VerifiedAccount:
    email = (email or "").strip().lower()
    if not email or not password:
        raise LinkError("Enter your Sunlighten email and password.")
    try:
        sl_uid, tok = await api.login(email, password)
        details = await api.get_user_details(email, sl_uid, tok)
    except (UpstreamError, UpstreamAuthExpired) as exc:
        raise LinkError(str(exc) or "Sign-in failed.") from None
    return _bind(details, email, sl_uid, tok, password if remember else None, "password",
                 require_email=email, require_uid=sl_uid)


def _bind(details: dict, email: str, uid: str, tok: str, pw: str | None, method: str, *,
          require_email: str = "", require_uid: str = "") -> VerifiedAccount:
    got_email = P.clean_str(details.get("emailId") or email, 120).lower()
    got_uid = P.clean_str(details.get("userId") or uid, 80)
    if not got_email or not got_uid:
        raise LinkError("Sunlighten account details are missing email or user id.")
    if (require_email and require_email != got_email) or (require_uid and require_uid != got_uid):
        raise LinkError("Sunlighten returned a different account than the token belongs to; refusing to link.")
    return VerifiedAccount(got_email, got_uid, tok, pw, method)
