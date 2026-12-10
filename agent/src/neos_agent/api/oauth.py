"""OAuth / OIDC & Universal Profile authentication endpoints.

Blueprint: oauth_bp, url_prefix="/api/v1/auth/oauth"

Supports:
  - Google & LinkedIn OAuth (confidential client + RFC 7636 S256 PKCE)
  - Opt-in AZOA OIDC (RFC 7636 S256 PKCE + ES256 JWKS id_token verification,
    strictly zero email auto-linking, plus progressive in-place link/unlink
    for Tier 0 anonymous `did:key` users)
  - Optional Universal Profile (Tribe Match) Ed25519 handback ticket login
    backed by DB `ExternalTicketNonce` replay protection.

When `AZOA_OIDC_ISSUER == ""` and `UP_CONNECTION_CODE == ""`, anonymous
`did:key` and username/password login stay 100% untouched and neither
provider appears in `/api/v1/auth/oauth/providers`.
"""

from __future__ import annotations

import base64
import binascii
import datetime as _dt
import hashlib
import hmac
import json as _json
import logging
import re
import secrets
import time
import uuid
from datetime import timedelta, timezone
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from sanic import Blueprint, json
from sanic.request import Request
from sanic.response import redirect
from sqlalchemy import select

from neos_agent.api.errors import ApiError
from neos_agent.api.helpers import parse_json_object, str_field
from neos_agent.auth.middleware import make_session_cookie, verify_session_cookie
from neos_agent.db.models import (
    AuthSession,
    User,
    UserDeviceKey,
    UserExternalIdentity,
)
from neos_agent.services.universal_profile import (
    UP_PROVIDER,
    exchange_ticket as exchange_up_ticket,
    is_up_configured,
    upsert_universal_profile_identity,
)

from .auth import (
    SignupEcosystemNotFound,
    create_signup_member,
    existing_membership,
    requested_ecosystem_id,
    signup_ecosystem,
)

logger = logging.getLogger(__name__)

# Client route listing the agreements a pending newcomer must consent to.
CONSENT_GATE_PATH = "/welcome/consent"

oauth_bp = Blueprint("oauth", url_prefix="/api/v1/auth/oauth")

_OAUTH_STATE_TTL_SECONDS = 10 * 60
_OAUTH_STATE_CLOCK_SKEW_SECONDS = 60
_OAUTH_TRANSACTION_COOKIE = "neos_oauth_transaction"
_OAUTH_COOKIE_PATH = "/api/v1/auth/oauth"
AZOA_PROVIDER = "azoa"


def _str_setting(settings, name: str) -> str:
    """Safely read a string setting (guards against MagicMock in legacy tests)."""
    val = getattr(settings, name, "")
    return val.strip() if isinstance(val, str) else ""


def _is_azoa_oidc_configured(settings) -> bool:
    return bool(_str_setting(settings, "AZOA_OIDC_ISSUER") and _str_setting(settings, "AZOA_OIDC_CLIENT_ID"))


def _generate_pkce_pair() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge)`` using RFC 7636 S256."""
    code_verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge


def _normalize_frontend_origin(value: str) -> str | None:
    """Return a canonical HTTP(S) origin, or None for a non-origin URL."""
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except (AttributeError, ValueError):
        return None

    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None

    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    default_port = (
        (parsed.scheme == "http" and port == 80)
        or (parsed.scheme == "https" and port == 443)
    )
    authority = host if port is None or default_port else f"{host}:{port}"
    return f"{parsed.scheme}://{authority}"


def _allowed_frontend_origins(settings) -> set[str]:
    """Build the redirect allowlist from explicit frontend/CORS settings."""
    configured = [
        _str_setting(settings, "FRONTEND_URL"),
        *_str_setting(settings, "CORS_ORIGINS").split(","),
    ]
    return {
        normalized
        for value in configured
        if value.strip() != "*"
        if (normalized := _normalize_frontend_origin(value)) is not None
    }


def _fallback_frontend_origin(settings) -> str:
    """Choose a safe configured destination for rejected callbacks."""
    frontend = _normalize_frontend_origin(_str_setting(settings, "FRONTEND_URL"))
    if frontend:
        return frontend

    for value in _str_setting(settings, "CORS_ORIGINS").split(","):
        origin = _normalize_frontend_origin(value)
        if origin:
            return origin

    redirect_base = _normalize_frontend_origin(
        _str_setting(settings, "OAUTH_REDIRECT_BASE")
    )
    return redirect_base or "http://localhost:5173"


def _sign_json_token(payload: dict, secret: str) -> str:
    encoded_payload = base64.urlsafe_b64encode(
        _json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).rstrip(b"=").decode("ascii")
    signature = hmac.new(
        secret.encode("utf-8"), encoded_payload.encode("ascii"), hashlib.sha256
    ).digest()
    encoded_signature = base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")
    return f"{encoded_payload}.{encoded_signature}"


def _verify_json_token(token: str, secret: str) -> dict | None:
    try:
        encoded_payload, encoded_signature = token.split(".", 1)
        expected_signature = hmac.new(
            secret.encode("utf-8"),
            encoded_payload.encode("ascii"),
            hashlib.sha256,
        ).digest()
        supplied_signature = base64.urlsafe_b64decode(
            encoded_signature + "=" * (-len(encoded_signature) % 4)
        )
        if not hmac.compare_digest(expected_signature, supplied_signature):
            return None
        payload = _json.loads(
            base64.urlsafe_b64decode(
                encoded_payload + "=" * (-len(encoded_payload) % 4)
            )
        )
    except (
        AttributeError,
        binascii.Error,
        TypeError,
        ValueError,
        UnicodeDecodeError,
        _json.JSONDecodeError,
    ):
        return None
    return payload if isinstance(payload, dict) else None


def _create_oauth_state(
    provider: str,
    frontend_origin: str,
    secret: str,
    *,
    now: int | None = None,
    ecosystem_id: uuid.UUID | None = None,
    mode: str = "login",
) -> str:
    """Sign the frontend destination and OAuth request metadata."""
    issued_at = int(time.time() if now is None else now)
    payload: dict = {
        "v": 1,
        "provider": provider,
        "origin": frontend_origin,
        "nonce": secrets.token_urlsafe(24),
        "iat": issued_at,
        "exp": issued_at + _OAUTH_STATE_TTL_SECONDS,
    }
    if ecosystem_id is not None:
        payload["ecosystem_id"] = str(ecosystem_id)
    if mode != "login":
        payload["mode"] = mode
    return _sign_json_token(payload, secret)


def _seal_oauth_transaction(
    *,
    state: str,
    provider: str,
    code_verifier: str,
    secret: str,
    oidc_nonce: str | None = None,
    mode: str = "login",
    link_user_id: uuid.UUID | None = None,
    now: int | None = None,
) -> str:
    """Seal browser-bound PKCE verifier, OIDC nonce, and link-mode context in an HMAC cookie."""
    issued_at = int(time.time() if now is None else now)
    payload: dict = {
        "v": 2,
        "kind": "oauth_tx",
        "provider": provider,
        "state": state,
        "code_verifier": code_verifier,
        "mode": mode,
        "iat": issued_at,
        "exp": issued_at + _OAUTH_STATE_TTL_SECONDS,
    }
    if oidc_nonce:
        payload["oidc_nonce"] = oidc_nonce
    if link_user_id is not None:
        payload["link_user_id"] = str(link_user_id)
    return _sign_json_token(payload, secret)


def _open_oauth_transaction(
    cookie_value: str | None,
    state: str,
    provider: str,
    secret: str,
    *,
    now: int | None = None,
) -> dict | None:
    """Verify the browser-bound OAuth transaction cookie against ``state``."""
    if not cookie_value or not state:
        return None
    tx = _verify_json_token(cookie_value, secret)
    current_time = int(time.time() if now is None else now)
    if (
        tx is not None
        and tx.get("v") == 2
        and tx.get("kind") == "oauth_tx"
        and tx.get("provider") == provider
        and isinstance(tx.get("state"), str)
        and hmac.compare_digest(tx["state"], state)
        and isinstance(tx.get("exp"), int)
        and tx["exp"] > current_time
        and isinstance(tx.get("code_verifier"), str)
        and len(tx["code_verifier"]) >= 43
    ):
        return tx

    # Legacy compatibility for Google/LinkedIn callers that set cookie == state directly.
    if provider in {"google", "linkedin"} and hmac.compare_digest(state, cookie_value):
        return {
            "v": 1,
            "provider": provider,
            "state": state,
            "code_verifier": None,
            "oidc_nonce": None,
            "mode": "login",
            "link_user_id": None,
        }
    return None


def _verify_oauth_state(
    state: str,
    provider: str,
    settings,
    *,
    now: int | None = None,
) -> str | None:
    """Validate a signed state and return its allowed frontend origin."""
    payload = _verify_json_token(state, settings.SESSION_SECRET)
    if payload is None:
        return None

    current_time = int(time.time() if now is None else now)
    issued_at = payload.get("iat")
    expires_at = payload.get("exp")
    nonce = payload.get("nonce")
    origin = payload.get("origin")
    if (
        payload.get("v") != 1
        or payload.get("provider") != provider
        or type(issued_at) is not int
        or type(expires_at) is not int
        or expires_at <= current_time
        or issued_at > current_time + _OAUTH_STATE_CLOCK_SKEW_SECONDS
        or expires_at - issued_at != _OAUTH_STATE_TTL_SECONDS
        or not isinstance(nonce, str)
        or len(nonce) < 16
        or not isinstance(origin, str)
    ):
        return None

    normalized_origin = _normalize_frontend_origin(origin)
    try:
        requested_ecosystem_id(payload)
    except SignupEcosystemNotFound:
        return None
    if (
        normalized_origin != origin
        or normalized_origin not in _allowed_frontend_origins(settings)
    ):
        return None
    return normalized_origin


def _frontend_redirect(frontend_origin: str, path: str, **query: str) -> str:
    """Build an encoded redirect URL beneath a validated frontend origin."""
    suffix = f"?{urlencode(query)}" if query else ""
    return f"{frontend_origin}{path}{suffix}"


def _clear_oauth_transaction_cookie(response):
    """Expire the browser-bound OAuth transaction cookie."""
    response.delete_cookie(
        _OAUTH_TRANSACTION_COOKIE,
        path=_OAUTH_COOKIE_PATH,
    )
    return response


def _oauth_callback_redirect(frontend_origin: str, path: str, **query: str):
    """Create a callback redirect that consumes the OAuth transaction."""
    response = redirect(_frontend_redirect(frontend_origin, path, **query))
    return _clear_oauth_transaction_cookie(response)


async def _resolve_authenticated_user(session, request: Request, settings) -> User | None:
    """Resolve the currently signed-in User from request.ctx or `neos_session` cookie."""
    ctx_user = getattr(request.ctx, "user", None)
    if ctx_user is not None:
        db_user = await session.get(User, ctx_user.id)
        if db_user is not None and db_user.disabled_at is None:
            return db_user

    ctx_member = getattr(request.ctx, "member", None)
    if ctx_member is not None and getattr(ctx_member, "user_id", None) is not None:
        db_user = await session.get(User, ctx_member.user_id)
        if db_user is not None and db_user.disabled_at is None:
            return db_user

    cookie_val = request.cookies.get("neos_session")
    if not cookie_val:
        return None
    session_id_str = verify_session_cookie(cookie_val, settings.SESSION_SECRET)
    if not session_id_str:
        return None
    try:
        session_uuid = uuid.UUID(session_id_str)
    except ValueError:
        return None
    auth_session = await session.get(AuthSession, session_uuid)
    if auth_session is None:
        return None
    now = _dt.datetime.now(timezone.utc)
    expires_at = auth_session.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= now:
        return None
    db_user = await session.get(User, auth_session.user_id)
    if db_user is None or db_user.disabled_at is not None:
        return None
    return db_user


# ---------------------------------------------------------------------------
# Provider helpers
# ---------------------------------------------------------------------------

_OAUTH_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _safe_oauth_error_code(resp: httpx.Response) -> str:
    """Extract only a bounded OAuth error code identifier; never log raw body text."""
    try:
        payload = resp.json()
    except Exception:
        return "unknown"
    if isinstance(payload, dict):
        code = payload.get("error")
        if isinstance(code, str) and _OAUTH_ERROR_CODE_RE.fullmatch(code):
            return code
    return "unknown"


async def _exchange_google_code(
    code: str,
    settings,
    *,
    code_verifier: str | None = None,
) -> dict | None:
    """Exchange Google auth code for user info."""
    redirect_uri = f"{settings.OAUTH_REDIRECT_BASE}/api/v1/auth/oauth/google/callback"
    token_data = {
        "code": code,
        "client_id": settings.GOOGLE_CLIENT_ID,
        "client_secret": settings.GOOGLE_CLIENT_SECRET,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    if code_verifier:
        token_data["code_verifier"] = code_verifier

    async with httpx.AsyncClient(timeout=15) as http:
        token_resp = await http.post(
            "https://oauth2.googleapis.com/token",
            data=token_data,
        )
        if token_resp.status_code != 200:
            logger.error(
                "Google token exchange failed: status=%s error=%s",
                token_resp.status_code,
                _safe_oauth_error_code(token_resp),
            )
            return None
        tokens = token_resp.json()

        userinfo_resp = await http.get(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        if userinfo_resp.status_code != 200:
            return None
        return userinfo_resp.json()


async def _exchange_linkedin_code(
    code: str,
    settings,
    *,
    code_verifier: str | None = None,
) -> dict | None:
    """Exchange LinkedIn auth code for user info."""
    redirect_uri = f"{settings.OAUTH_REDIRECT_BASE}/api/v1/auth/oauth/linkedin/callback"
    token_data = {
        "code": code,
        "client_id": settings.LINKEDIN_CLIENT_ID,
        "client_secret": settings.LINKEDIN_CLIENT_SECRET,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    if code_verifier:
        token_data["code_verifier"] = code_verifier

    async with httpx.AsyncClient(timeout=15) as http:
        token_resp = await http.post(
            "https://www.linkedin.com/oauth/v2/accessToken",
            data=token_data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if token_resp.status_code != 200:
            logger.error(
                "LinkedIn token exchange failed: status=%s error=%s",
                token_resp.status_code,
                _safe_oauth_error_code(token_resp),
            )
            return None
        tokens = token_resp.json()

        userinfo_resp = await http.get(
            "https://api.linkedin.com/v2/userinfo",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        if userinfo_resp.status_code != 200:
            return None
        info = userinfo_resp.json()
        return {
            "id": info.get("sub"),
            "name": info.get("name"),
            "email": info.get("email"),
            "picture": info.get("picture"),
        }


def _azoa_endpoints(settings) -> dict[str, str]:
    issuer = _str_setting(settings, "AZOA_OIDC_ISSUER").rstrip("/")
    return {
        "issuer": issuer,
        "authorize_url": _str_setting(settings, "AZOA_OIDC_AUTHORIZE_URL") or f"{issuer}/connect/authorize",
        "token_url": _str_setting(settings, "AZOA_OIDC_TOKEN_URL") or f"{issuer}/connect/token",
        "jwks_url": _str_setting(settings, "AZOA_OIDC_JWKS_URL") or f"{issuer}/.well-known/jwks.json",
        "scopes": _str_setting(settings, "AZOA_OIDC_SCOPES") or "openid azoa",
        "audience": _str_setting(settings, "AZOA_OIDC_AUDIENCE") or _str_setting(settings, "AZOA_OIDC_CLIENT_ID"),
    }


def verify_azoa_id_token(
    id_token: str,
    jwks_data: dict,
    *,
    expected_issuer: str,
    expected_audience: str,
    expected_nonce: str,
) -> dict | None:
    """Verify an AZOA ES256 `id_token` against JWKS, checking `iss`, `aud`, `nonce`, and `exp`."""
    try:
        header = jwt.get_unverified_header(id_token)
        if header.get("alg") != "ES256":
            logger.warning("AZOA id_token rejected: unexpected alg=%s", header.get("alg"))
            return None
        jwk_set = jwt.PyJWKSet.from_dict(jwks_data)
        kid = header.get("kid")
        signing_key = None
        if kid:
            for jwk_key in jwk_set.keys:
                if jwk_key.key_id == kid:
                    signing_key = jwk_key.key
                    break
        elif len(jwk_set.keys) == 1:
            signing_key = jwk_set.keys[0].key
        if signing_key is None:
            logger.warning("AZOA id_token rejected: no matching JWKS key for kid=%s", kid)
            return None

        claims = jwt.decode(
            id_token,
            signing_key,
            algorithms=["ES256"],
            audience=expected_audience,
            issuer=expected_issuer,
            options={"require": ["iss", "sub", "aud", "exp", "nonce"]},
        )
    except Exception as exc:
        logger.warning("AZOA id_token verification failed (%s)", type(exc).__name__)
        return None

    token_nonce = claims.get("nonce")
    if not isinstance(token_nonce, str) or not hmac.compare_digest(token_nonce, expected_nonce):
        logger.warning("AZOA id_token rejected: nonce mismatch")
        return None
    return claims


async def _exchange_azoa_code(
    code: str,
    code_verifier: str,
    oidc_nonce: str,
    settings,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> dict | None:
    """Exchange an AZOA authorization code with S256 PKCE and verify the ES256 `id_token`."""
    endpoints = _azoa_endpoints(settings)
    redirect_uri = f"{_str_setting(settings, 'OAUTH_REDIRECT_BASE')}/api/v1/auth/oauth/azoa/callback"
    token_data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": _str_setting(settings, "AZOA_OIDC_CLIENT_ID"),
        "code_verifier": code_verifier,
    }
    client_secret = _str_setting(settings, "AZOA_OIDC_CLIENT_SECRET")
    if client_secret:
        token_data["client_secret"] = client_secret

    owns_client = http_client is None
    http = http_client or httpx.AsyncClient(timeout=15)
    try:
        token_resp = await http.post(endpoints["token_url"], data=token_data)
        if token_resp.status_code != 200:
            logger.error(
                "AZOA token exchange failed: status=%s error=%s",
                token_resp.status_code,
                _safe_oauth_error_code(token_resp),
            )
            return None
        tokens = token_resp.json()
        id_token = tokens.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            logger.error("AZOA token response missing id_token")
            return None

        jwks_resp = await http.get(endpoints["jwks_url"])
        if jwks_resp.status_code != 200:
            logger.error("AZOA JWKS fetch failed: %s", jwks_resp.status_code)
            return None
        jwks_data = jwks_resp.json()
    finally:
        if owns_client:
            await http.aclose()

    return verify_azoa_id_token(
        id_token,
        jwks_data,
        expected_issuer=endpoints["issuer"],
        expected_audience=endpoints["audience"],
        expected_nonce=oidc_nonce,
    )


async def _issue_session_redirect(
    request: Request,
    session,
    user: User,
    settings,
    *,
    frontend_origin: str,
    landing_path: str,
):
    session_id = uuid.uuid4()
    expires_at = _dt.datetime.now(timezone.utc) + timedelta(hours=settings.SESSION_MAX_AGE_HOURS)
    auth_session = AuthSession(
        id=session_id,
        user_id=user.id,
        expires_at=expires_at,
        user_agent=request.headers.get("user-agent"),
        ip_address=request.remote_addr,
    )
    session.add(auth_session)
    await session.commit()

    cookie_value = make_session_cookie(str(session_id), settings.SESSION_SECRET)
    redirect_url = _frontend_redirect(frontend_origin, landing_path)
    response = _clear_oauth_transaction_cookie(redirect(redirect_url))
    response.add_cookie(
        "neos_session",
        cookie_value,
        httponly=True,
        secure=True,
        samesite="Lax",
        max_age=settings.SESSION_MAX_AGE_HOURS * 3600,
        path="/",
    )
    return response


# ---------------------------------------------------------------------------
# Routes — static routes registered before dynamic `<provider:str>` routes
# ---------------------------------------------------------------------------

@oauth_bp.get("/providers")
async def oauth_providers(request: Request):
    """GET /api/v1/auth/oauth/providers — List available OAuth/OIDC providers."""
    settings = request.app.ctx.settings
    providers = []
    if _str_setting(settings, "GOOGLE_CLIENT_ID"):
        providers.append({"id": "google", "name": "Google"})
    if _str_setting(settings, "LINKEDIN_CLIENT_ID"):
        providers.append({"id": "linkedin", "name": "LinkedIn"})
    if _is_azoa_oidc_configured(settings):
        providers.append({"id": AZOA_PROVIDER, "name": "AZOA", "pkce": True, "supports_link": True})
    if is_up_configured(settings):
        providers.append({"id": UP_PROVIDER, "name": "Universal Profile", "ticket": True})
    return json({"providers": providers})


@oauth_bp.post("/azoa/link")
async def azoa_link_initiate(request: Request):
    """POST /api/v1/auth/oauth/azoa/link — Start progressive in-place AZOA link for an authenticated User."""
    settings = request.app.ctx.settings
    if not _is_azoa_oidc_configured(settings):
        return json({"error": "AZOA OIDC not configured"}, status=503)

    try:
        body = parse_json_object(request)
        body_origin = str_field(body, "origin") or None
    except ApiError as exc:
        return json({"error": exc.message}, status=400)
    requested_origin = body_origin or request.args.get("origin")
    if requested_origin is None:
        frontend_origin = _fallback_frontend_origin(settings)
    else:
        frontend_origin = _normalize_frontend_origin(requested_origin)
        if frontend_origin not in _allowed_frontend_origins(settings):
            return json({"error": "Frontend origin is not allowed"}, status=400)

    async with request.app.ctx.db() as session:
        user = await _resolve_authenticated_user(session, request, settings)
        if user is None:
            return json({"error": "Authentication required"}, status=401)
        user_id = user.id

    code_verifier, code_challenge = _generate_pkce_pair()
    oidc_nonce = secrets.token_urlsafe(24)
    state = _create_oauth_state(
        AZOA_PROVIDER,
        frontend_origin,
        settings.SESSION_SECRET,
        mode="link",
    )
    tx_cookie = _seal_oauth_transaction(
        state=state,
        provider=AZOA_PROVIDER,
        code_verifier=code_verifier,
        oidc_nonce=oidc_nonce,
        mode="link",
        link_user_id=user_id,
        secret=settings.SESSION_SECRET,
    )
    endpoints = _azoa_endpoints(settings)
    redirect_uri = f"{_str_setting(settings, 'OAUTH_REDIRECT_BASE')}/api/v1/auth/oauth/azoa/callback"
    params = {
        "response_type": "code",
        "client_id": _str_setting(settings, "AZOA_OIDC_CLIENT_ID"),
        "redirect_uri": redirect_uri,
        "scope": endpoints["scopes"],
        "state": state,
        "nonce": oidc_nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    response = json({"url": f"{endpoints['authorize_url']}?{urlencode(params)}", "mode": "link"})
    response.add_cookie(
        _OAUTH_TRANSACTION_COOKIE,
        tx_cookie,
        httponly=True,
        secure=True,
        samesite="None",
        max_age=_OAUTH_STATE_TTL_SECONDS,
        path=_OAUTH_COOKIE_PATH,
    )
    return response


@oauth_bp.delete("/azoa/link")
async def azoa_unlink(request: Request):
    """DELETE /api/v1/auth/oauth/azoa/link — Cleanly unlink AZOA back to Tier 0 without locking user out."""
    settings = request.app.ctx.settings
    async with request.app.ctx.db() as session:
        user = await _resolve_authenticated_user(session, request, settings)
        if user is None:
            return json({"error": "Authentication required"}, status=401)

        identities = list(
            (
                await session.scalars(
                    select(UserExternalIdentity).where(
                        UserExternalIdentity.user_id == user.id,
                        UserExternalIdentity.provider == AZOA_PROVIDER,
                        UserExternalIdentity.revoked_at.is_(None),
                    )
                )
            ).all()
        )
        if not identities:
            return json({"error": "No active AZOA identity linked"}, status=404)

        # Prevent accidental self-lockout if the user has no local/fallback auth anchor.
        active_device_key = await session.scalar(
            select(UserDeviceKey.id).where(
                UserDeviceKey.user_id == user.id,
                UserDeviceKey.revoked_at.is_(None),
            ).limit(1)
        )
        other_external = await session.scalar(
            select(UserExternalIdentity.id).where(
                UserExternalIdentity.user_id == user.id,
                UserExternalIdentity.provider != AZOA_PROVIDER,
                UserExternalIdentity.revoked_at.is_(None),
            ).limit(1)
        )
        has_fallback_auth = bool(
            user.did
            or user.password_hash
            or user.oauth_provider
            or active_device_key is not None
            or other_external is not None
        )
        if not has_fallback_auth:
            return json(
                {"error": "Add a DID, device key, or password before unlinking your only sign-in method"},
                status=409,
            )

        now_naive = _dt.datetime.now(timezone.utc).replace(tzinfo=None)
        for ident in identities:
            ident.revoked_at = now_naive
        await session.commit()

    return json(
        {
            "unlinked": True,
            "provider": AZOA_PROVIDER,
            "tier": 0,
            "preserved_did": user.did,
        }
    )


@oauth_bp.route("/universal_profile/callback", methods=["GET", "POST"])
async def universal_profile_callback(request: Request):
    """GET/POST /api/v1/auth/oauth/universal_profile/callback — Verify Ed25519 handback ticket."""
    settings = request.app.ctx.settings
    wants_json = request.method == "POST" or "application/json" in (request.headers.get("accept") or "")
    if not is_up_configured(settings):
        if wants_json:
            return json({"error": "Universal Profile not configured"}, status=503)
        return _oauth_callback_redirect(_fallback_frontend_origin(settings), "/login", error="up_not_configured")

    body_data: dict = {}
    body_origin: str | None = None
    if request.method == "POST":
        try:
            body_data = parse_json_object(request)
            body_origin = str_field(body_data, "origin") or None
        except ApiError as exc:
            return json({"error": exc.message}, status=400)
    ticket = request.args.get("ticket") or body_data.get("ticket") or ""
    if not isinstance(ticket, str) or not ticket.strip():
        if wants_json:
            return json({"error": "missing_ticket"}, status=400)
        return _oauth_callback_redirect(_fallback_frontend_origin(settings), "/login", error="up_missing_ticket")

    fallback_origin = _fallback_frontend_origin(settings)
    requested_origin = body_origin or request.args.get("origin")
    if requested_origin:
        norm = _normalize_frontend_origin(requested_origin)
        frontend_origin = norm if norm in _allowed_frontend_origins(settings) else fallback_origin
    else:
        frontend_origin = fallback_origin

    async with request.app.ctx.db() as session:
        handback_body, why = await exchange_up_ticket(session, settings, ticket.strip())
        if handback_body is None:
            await session.rollback()
            if wants_json:
                return json({"error": why}, status=401)
            return _oauth_callback_redirect(frontend_origin, "/login", error=f"up_{why}")

        person_id = str(handback_body.get("person_id") or "").strip()
        up_did = str(handback_body.get("did") or "").strip()
        subject = person_id or up_did
        if not subject:
            await session.rollback()
            if wants_json:
                return json({"error": "missing_subject"}, status=400)
            return _oauth_callback_redirect(frontend_origin, "/login", error="up_missing_subject")

        # If caller is already logged in, link Universal Profile in place.
        existing_user = await _resolve_authenticated_user(session, request, settings)
        if existing_user is not None:
            try:
                ident = await upsert_universal_profile_identity(
                    session,
                    user=existing_user,
                    body=handback_body,
                    issuer="tribe-match",
                )
            except ValueError as exc:
                await session.rollback()
                if wants_json:
                    return json({"error": str(exc)}, status=409)
                return _oauth_callback_redirect(frontend_origin, "/settings", error="up_already_linked")
            await session.commit()
            if wants_json:
                return json(
                    {
                        "linked": True,
                        "provider": UP_PROVIDER,
                        "user_id": str(existing_user.id),
                        "subject": ident.subject,
                        "correlation_id": ident.correlation_id,
                    }
                )
            return _oauth_callback_redirect(frontend_origin, "/settings", up_linked="1")

        # Sign-in flow: find active UserExternalIdentity(provider="universal_profile")
        ident = await session.scalar(
            select(UserExternalIdentity).where(
                UserExternalIdentity.provider == UP_PROVIDER,
                UserExternalIdentity.issuer == "tribe-match",
                UserExternalIdentity.subject == subject,
                UserExternalIdentity.revoked_at.is_(None),
            )
        )
        user = await session.get(User, ident.user_id) if ident is not None else None
        if user is None:
            display_name = str(handback_body.get("display_name") or "").strip() or f"UP-{subject[:8]}"
            user = User(display_name=display_name)
            session.add(user)
            await session.flush()
            ident = await upsert_universal_profile_identity(
                session,
                user=user,
                body=handback_body,
                issuer="tribe-match",
            )

        if user.disabled_at is not None:
            await session.rollback()
            if wants_json:
                return json({"error": "account_unavailable"}, status=403)
            return _oauth_callback_redirect(frontend_origin, "/login", error="account_unavailable")

        landing_path = "/dashboard"
        member = await existing_membership(session, user.id)
        if member is None:
            try:
                ecosystem = await signup_ecosystem(session, settings, None)
            except SignupEcosystemNotFound:
                ecosystem = None
            if ecosystem is not None:
                member, missing = await create_signup_member(
                    session,
                    user=user,
                    ecosystem=ecosystem,
                    member_id=f"up-{subject[:12]}",
                    display_name=user.display_name,
                )
                if missing:
                    landing_path = CONSENT_GATE_PATH

        if wants_json:
            session_id = uuid.uuid4()
            expires_at = _dt.datetime.now(timezone.utc) + timedelta(hours=settings.SESSION_MAX_AGE_HOURS)
            session.add(
                AuthSession(
                    id=session_id,
                    user_id=user.id,
                    expires_at=expires_at,
                    user_agent=request.headers.get("user-agent"),
                    ip_address=request.remote_addr,
                )
            )
            await session.commit()
            cookie_value = make_session_cookie(str(session_id), settings.SESSION_SECRET)
            resp = json(
                {
                    "authenticated": True,
                    "provider": UP_PROVIDER,
                    "user_id": str(user.id),
                    "subject": ident.subject,
                    "correlation_id": ident.correlation_id,
                }
            )
            resp.add_cookie(
                "neos_session",
                cookie_value,
                httponly=True,
                secure=True,
                samesite="Lax",
                max_age=settings.SESSION_MAX_AGE_HOURS * 3600,
                path="/",
            )
            return resp

        return await _issue_session_redirect(
            request,
            session,
            user,
            settings,
            frontend_origin=frontend_origin,
            landing_path=landing_path,
        )


@oauth_bp.get("/<provider:str>")
async def oauth_initiate(request: Request, provider: str):
    """GET /api/v1/auth/oauth/<provider> — Return the OAuth/OIDC redirect URL with S256 PKCE."""
    settings = request.app.ctx.settings

    if provider == "google":
        if not _str_setting(settings, "GOOGLE_CLIENT_ID"):
            return json({"error": "Google OAuth not configured"}, status=503)
    elif provider == "linkedin":
        if not _str_setting(settings, "LINKEDIN_CLIENT_ID"):
            return json({"error": "LinkedIn OAuth not configured"}, status=503)
    elif provider == AZOA_PROVIDER:
        if not _is_azoa_oidc_configured(settings):
            return json({"error": "AZOA OIDC not configured"}, status=503)
    elif provider == UP_PROVIDER:
        if not is_up_configured(settings):
            return json({"error": "Universal Profile not configured"}, status=503)
        portal = _str_setting(settings, "UP_PORTAL_URL") or "https://omnione.world/profile"
        site = _str_setting(settings, "UP_SITE") or "neos"
        return json({"url": f"{portal}?{urlencode({'connect': site})}"})
    else:
        return json({"error": f"Unknown provider: {provider}"}, status=400)

    requested_origin = request.args.get("origin")
    if requested_origin is None:
        frontend_origin = _fallback_frontend_origin(settings)
    else:
        frontend_origin = _normalize_frontend_origin(requested_origin)
        if frontend_origin not in _allowed_frontend_origins(settings):
            return json({"error": "Frontend origin is not allowed"}, status=400)

    try:
        target_id = requested_ecosystem_id(request.args)
        if target_id is not None:
            async with request.app.ctx.db() as session:
                target = await signup_ecosystem(session, settings, target_id)
                if target.status != "active":
                    raise SignupEcosystemNotFound(str(target_id))
    except SignupEcosystemNotFound:
        return json({"error": "Community is unavailable for joining"}, status=400)

    code_verifier, code_challenge = _generate_pkce_pair()
    oidc_nonce = secrets.token_urlsafe(24) if provider == AZOA_PROVIDER else None
    state = _create_oauth_state(
        provider,
        frontend_origin,
        settings.SESSION_SECRET,
        ecosystem_id=target_id,
    )
    tx_cookie = _seal_oauth_transaction(
        state=state,
        provider=provider,
        code_verifier=code_verifier,
        oidc_nonce=oidc_nonce,
        mode="login",
        secret=settings.SESSION_SECRET,
    )
    redirect_uri = (
        f"{_str_setting(settings, 'OAUTH_REDIRECT_BASE')}/api/v1/auth/oauth/{provider}/callback"
    )
    if provider == "google":
        authorization_url = "https://accounts.google.com/o/oauth2/v2/auth"
        params = {
            "client_id": settings.GOOGLE_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    elif provider == "linkedin":
        authorization_url = "https://www.linkedin.com/oauth/v2/authorization"
        params = {
            "response_type": "code",
            "client_id": settings.LINKEDIN_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "scope": "openid profile email",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    else:
        endpoints = _azoa_endpoints(settings)
        authorization_url = endpoints["authorize_url"]
        params = {
            "response_type": "code",
            "client_id": _str_setting(settings, "AZOA_OIDC_CLIENT_ID"),
            "redirect_uri": redirect_uri,
            "scope": endpoints["scopes"],
            "state": state,
            "nonce": oidc_nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }

    response = json({"url": f"{authorization_url}?{urlencode(params)}"})
    response.add_cookie(
        _OAUTH_TRANSACTION_COOKIE,
        tx_cookie,
        httponly=True,
        secure=True,
        samesite="None",
        max_age=_OAUTH_STATE_TTL_SECONDS,
        path=_OAUTH_COOKIE_PATH,
    )
    return response


@oauth_bp.get("/<provider:str>/callback")
async def oauth_callback(request: Request, provider: str):
    """GET /api/v1/auth/oauth/<provider>/callback — Handle OAuth/OIDC redirect."""
    settings = request.app.ctx.settings
    code = request.args.get("code")
    error = request.args.get("error")
    state = request.args.get("state")
    cookie_state = request.cookies.get(_OAUTH_TRANSACTION_COOKIE)
    fallback_origin = _fallback_frontend_origin(settings)

    tx = _open_oauth_transaction(
        cookie_state,
        state or "",
        provider,
        settings.SESSION_SECRET,
    )
    if tx is None:
        return _oauth_callback_redirect(
            fallback_origin,
            "/login",
            error="oauth_state_invalid",
        )

    frontend_origin = _verify_oauth_state(state or "", provider, settings)
    if frontend_origin is None:
        return _oauth_callback_redirect(
            fallback_origin,
            "/login",
            error="oauth_state_invalid",
        )

    verified_payload = _verify_json_token(state or "", settings.SESSION_SECRET) or {}
    target_id = requested_ecosystem_id(verified_payload)
    mode = tx.get("mode") or "login"

    if error or not code:
        target_path = "/settings" if mode == "link" else "/login"
        return _oauth_callback_redirect(
            frontend_origin,
            target_path,
            error="oauth_denied",
        )

    # ------------------------------------------------------------------
    # AZOA OIDC path: strict ES256 JWKS + S256 PKCE + ZERO email auto-link
    # ------------------------------------------------------------------
    if provider == AZOA_PROVIDER:
        if not _is_azoa_oidc_configured(settings):
            return _oauth_callback_redirect(frontend_origin, "/login", error="azoa_not_configured")
        code_verifier = tx.get("code_verifier")
        oidc_nonce = tx.get("oidc_nonce")
        if not code_verifier or not oidc_nonce:
            return _oauth_callback_redirect(frontend_origin, "/login", error="oauth_state_invalid")

        claims = await _exchange_azoa_code(code, code_verifier, oidc_nonce, settings)
        if not claims:
            target_path = "/settings" if mode == "link" else "/login"
            return _oauth_callback_redirect(frontend_origin, target_path, error="oauth_failed")

        iss = str(claims.get("iss") or "").strip()
        sub = str(claims.get("sub") or "").strip()
        if not iss or not sub:
            return _oauth_callback_redirect(frontend_origin, "/login", error="oauth_failed")

        azoa_id = claims.get("azoa_id")
        correlation_id = str(azoa_id).strip()[:120] if azoa_id else None
        email_verified = claims.get("email_verified") is True
        raw_email = claims.get("email")
        verified_email = (
            str(raw_email).strip()[:255]
            if email_verified and isinstance(raw_email, str) and raw_email.strip()
            else None
        )
        display_name = (
            str(claims.get("preferred_username") or claims.get("name") or "").strip()
            or f"AZOA-{sub[:8]}"
        )
        metadata_json = {
            "azoa_id": correlation_id,
            "email_verified": email_verified,
            "scope": claims.get("scope"),
        }
        now_naive = _dt.datetime.now(timezone.utc).replace(tzinfo=None)

        async with request.app.ctx.db() as session:
            existing_ident = await session.scalar(
                select(UserExternalIdentity).where(
                    UserExternalIdentity.provider == AZOA_PROVIDER,
                    UserExternalIdentity.issuer == iss,
                    UserExternalIdentity.subject == sub,
                )
            )

            # Progressive In-Place Step-Up Link (attaches AZOA to existing Tier 0 User)
            if mode == "link":
                link_user_id_raw = tx.get("link_user_id")
                try:
                    link_user_uuid = uuid.UUID(str(link_user_id_raw))
                except (TypeError, ValueError):
                    return _oauth_callback_redirect(frontend_origin, "/settings", error="oauth_state_invalid")

                user = await session.get(User, link_user_uuid)
                if user is None or user.disabled_at is not None:
                    return _oauth_callback_redirect(frontend_origin, "/login", error="account_unavailable")

                if existing_ident is not None:
                    if existing_ident.user_id != user.id and existing_ident.revoked_at is None:
                        return _oauth_callback_redirect(
                            frontend_origin, "/settings", error="identity_already_linked"
                        )
                    existing_ident.user_id = user.id
                    existing_ident.correlation_id = correlation_id or existing_ident.correlation_id
                    existing_ident.verified_email = verified_email
                    existing_ident.metadata_json = metadata_json
                    existing_ident.revoked_at = None
                    existing_ident.linked_at = now_naive
                else:
                    session.add(
                        UserExternalIdentity(
                            id=uuid.uuid4(),
                            user_id=user.id,
                            provider=AZOA_PROVIDER,
                            issuer=iss,
                            subject=sub,
                            correlation_id=correlation_id,
                            verified_email=verified_email,
                            metadata_json=metadata_json,
                            linked_at=now_naive,
                        )
                    )
                await session.commit()
                return _oauth_callback_redirect(frontend_origin, "/settings", azoa_linked="1")

            # Standard AZOA OIDC sign-in: lookup ONLY by (provider, issuer, subject) — NEVER by email!
            user: User | None = None
            if existing_ident is not None and existing_ident.revoked_at is None:
                user = await session.get(User, existing_ident.user_id)
                if user is not None:
                    existing_ident.correlation_id = correlation_id or existing_ident.correlation_id
                    if verified_email is not None:
                        existing_ident.verified_email = verified_email
                    existing_ident.metadata_json = metadata_json

            if user is None:
                user = User(display_name=display_name)
                session.add(user)
                await session.flush()
                if existing_ident is not None:
                    existing_ident.user_id = user.id
                    existing_ident.correlation_id = correlation_id
                    existing_ident.verified_email = verified_email
                    existing_ident.metadata_json = metadata_json
                    existing_ident.revoked_at = None
                    existing_ident.linked_at = now_naive
                else:
                    session.add(
                        UserExternalIdentity(
                            id=uuid.uuid4(),
                            user_id=user.id,
                            provider=AZOA_PROVIDER,
                            issuer=iss,
                            subject=sub,
                            correlation_id=correlation_id,
                            verified_email=verified_email,
                            metadata_json=metadata_json,
                            linked_at=now_naive,
                        )
                    )

            if user.disabled_at is not None:
                return _oauth_callback_redirect(frontend_origin, "/login", error="account_unavailable")

            landing_path = f"/ethos/{target_id}" if target_id else "/dashboard"
            member = await existing_membership(session, user.id)
            if member is None:
                try:
                    ecosystem = await signup_ecosystem(session, settings, target_id)
                    if target_id and ecosystem.status != "active":
                        raise SignupEcosystemNotFound(str(target_id))
                except SignupEcosystemNotFound:
                    return _oauth_callback_redirect(frontend_origin, "/login", error="community_unavailable")
                if ecosystem is None:
                    return _oauth_callback_redirect(frontend_origin, "/login", error="no_ecosystem")
                member, missing = await create_signup_member(
                    session,
                    user=user,
                    ecosystem=ecosystem,
                    member_id=f"azoa-{sub[:12]}",
                    display_name=user.display_name,
                )
                if missing:
                    landing_path = CONSENT_GATE_PATH

            return await _issue_session_redirect(
                request,
                session,
                user,
                settings,
                frontend_origin=frontend_origin,
                landing_path=landing_path,
            )

    # ------------------------------------------------------------------
    # Google / LinkedIn OAuth paths
    # ------------------------------------------------------------------
    code_verifier = tx.get("code_verifier")
    if provider == "google":
        user_info = await _exchange_google_code(code, settings, code_verifier=code_verifier)
        if not user_info:
            return _oauth_callback_redirect(frontend_origin, "/login", error="oauth_failed")
        oauth_id = user_info.get("id")
        display_name = user_info.get("name", "")
        email = user_info.get("email", "")
        picture = user_info.get("picture")

    elif provider == "linkedin":
        user_info = await _exchange_linkedin_code(code, settings, code_verifier=code_verifier)
        if not user_info:
            return _oauth_callback_redirect(frontend_origin, "/login", error="oauth_failed")
        oauth_id = user_info.get("id")
        display_name = user_info.get("name", "")
        email = user_info.get("email", "")
        picture = user_info.get("picture")

    else:
        return _oauth_callback_redirect(frontend_origin, "/login", error="unknown_provider")

    if not oauth_id:
        return _oauth_callback_redirect(frontend_origin, "/login", error="oauth_failed")

    async with request.app.ctx.db() as session:
        result = await session.execute(
            select(User).where(
                User.oauth_provider == provider,
                User.oauth_id == oauth_id,
            )
        )
        user = result.scalar_one_or_none()

        if user is None and email:
            email_result = await session.execute(
                select(User).where(User.username == email)
            )
            user = email_result.scalar_one_or_none()
            if user:
                user.oauth_provider = provider
                user.oauth_id = oauth_id
                if picture and not user.profile_picture:
                    user.profile_picture = picture

        if user is None:
            user = User(
                oauth_provider=provider,
                oauth_id=oauth_id,
                display_name=display_name or f"User-{oauth_id[:8]}",
                profile_picture=picture,
            )
            session.add(user)
            await session.flush()

        if user.disabled_at is not None:
            return _oauth_callback_redirect(frontend_origin, "/login", error="account_unavailable")

        landing_path = f"/ethos/{target_id}" if target_id else "/dashboard"
        member = await existing_membership(session, user.id)
        if member is None:
            try:
                ecosystem = await signup_ecosystem(session, settings, target_id)
                if target_id and ecosystem.status != "active":
                    raise SignupEcosystemNotFound(str(target_id))
            except SignupEcosystemNotFound:
                return _oauth_callback_redirect(frontend_origin, "/login", error="community_unavailable")
            if ecosystem is None:
                return _oauth_callback_redirect(frontend_origin, "/login", error="no_ecosystem")
            member, missing = await create_signup_member(
                session,
                user=user,
                ecosystem=ecosystem,
                member_id=f"oauth-{provider}-{oauth_id[:12]}",
                display_name=display_name or f"User-{oauth_id[:8]}",
            )
            if missing:
                landing_path = CONSENT_GATE_PATH

        return await _issue_session_redirect(
            request,
            session,
            user,
            settings,
            frontend_origin=frontend_origin,
            landing_path=landing_path,
        )
