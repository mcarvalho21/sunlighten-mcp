"""Link a Sunlighten account: verify the pasted Google redirect/token or email+password with
Sunlighten, and prove the verified account is the one the caller claims."""
from __future__ import annotations

from dataclasses import dataclass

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


def claimed_email_from_paste(text: str) -> str | None:
    email, _uid, tok = P.parse_google_or_token_input(text)
    claims = P.decode_jwt_claims(tok or "")
    return (claims.get("emailId") or claims.get("email") or email or "").strip().lower() or None


async def verify_google_paste(api: SunlightenApi, text: str) -> VerifiedAccount:
    low = (text or "").lower()
    if "unauthorized" in low or "registered=false" in low:
        raise LinkError("Sunlighten could not find a sauna account linked to that Google email.")
    email, uid, tok = P.parse_google_or_token_input(text)
    if not tok:
        raise LinkError("No Sunlighten token found. Paste the full sunlighten:// link (or the token) from the Google sign-in.")
    claims = P.decode_jwt_claims(tok)
    claim_email = str(claims.get("emailId") or claims.get("email") or "").strip().lower()
    claim_uid = str(claims.get("userId") or claims.get("uuid") or claims.get("sub") or "").strip()
    if not claim_email and not claim_uid:
        raise LinkError("That token carries no account identity, so it can't be linked safely.")
    # Identity comes from the token Sunlighten signed, never from editable URL params.
    if email and claim_email and email != claim_email:
        raise LinkError("The pasted link's email doesn't match its token.")
    try:
        details = await api.get_user_details(claim_email or email or "", claim_uid or uid or "", tok)
    except UpstreamAuthExpired:
        raise LinkError("Sunlighten rejected that token (expired or invalid). Sign in with Google again and paste the new link.") from None
    except UpstreamError as exc:
        raise LinkError(f"Sunlighten error: {exc}") from None
    return _bind(details, claim_email, claim_uid, tok, None, "google")


async def verify_password(api: SunlightenApi, email: str, password: str, remember: bool) -> VerifiedAccount:
    email = (email or "").strip().lower()
    if not email or not password:
        raise LinkError("Enter your Sunlighten email and password.")
    try:
        sl_uid, tok = await api.login(email, password)
        details = await api.get_user_details(email, sl_uid, tok)
    except (UpstreamError, UpstreamAuthExpired) as exc:
        raise LinkError(str(exc) or "Sign-in failed.") from None
    return _bind(details, email, sl_uid, tok, password if remember else None, "password")


def _bind(details: dict, want_email: str, want_uid: str, tok: str, pw: str | None, method: str) -> VerifiedAccount:
    got_email = P.clean_str(details.get("emailId"), 120).lower()
    got_uid = P.clean_str(details.get("userId"), 80)
    if not got_email or not got_uid:
        raise LinkError("Sunlighten account details are missing email or user id.")
    if (want_email and want_email != got_email) or (want_uid and want_uid != got_uid):
        raise LinkError("Sunlighten returned a different account than the token belongs to; refusing to link.")
    return VerifiedAccount(got_email, got_uid, tok, pw, method)
