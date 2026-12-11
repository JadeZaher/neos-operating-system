"""Owner- and ecosystem-scoped outbound webhook endpoints."""
from __future__ import annotations

import logging
import uuid

from sanic import Blueprint, Request, json
from sqlalchemy import func, or_, select

from neos_agent.api.auth import SlidingWindowRateLimiter
from neos_agent.api.engagement import require_engagement_write
from neos_agent.api.errors import ApiError
from neos_agent.api.guards import caller_in
from neos_agent.api.helpers import parse_json_object, require_auth_user, str_field
from neos_agent.api.policy import can_administer_ecosystem
from neos_agent.db.models.webhooks import OutboundWebhook, OutboundWebhookDelivery
from neos_agent.services import outbound_webhooks as svc

logger = logging.getLogger(__name__)

# Reuses the auth sliding-window limiter; keyed per user rather than per IP.
webhook_test_rate_limiter = SlidingWindowRateLimiter({"webhook_test": (5, 60.0)})

webhooks_api_bp = Blueprint("webhooks_api", url_prefix="/api/v1/webhooks")


def _parse_event_types(raw) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise ApiError(400, "Select at least one valid event type")
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str) or item not in svc.WEBHOOK_EVENT_CATALOG or item == "webhook.test":
            raise ApiError(400, f"Unsupported webhook event type: {item!r}")
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


def _parse_ecosystem_id(body: dict) -> uuid.UUID | None:
    raw = body.get("ecosystem_id")
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ApiError(400, "Invalid ecosystem_id")
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ApiError(400, "Invalid ecosystem_id") from None


async def _load_accessible_webhook(
    session,
    request: Request,
    user,
    webhook_id: uuid.UUID,
) -> OutboundWebhook:
    """Resolve webhook ensuring live authorization: personal hooks match owner, ecosystem hooks require active steward."""
    hook = await session.scalar(select(OutboundWebhook).where(OutboundWebhook.id == webhook_id))
    if hook is None:
        raise ApiError(404, "Webhook not found")

    if hook.scope == "ecosystem" and hook.ecosystem_id is not None:
        try:
            caller = await caller_in(session, request, hook.ecosystem_id)
        except ApiError:
            raise ApiError(404, "Webhook not found") from None
        if not can_administer_ecosystem(caller, hook.ecosystem_id):
            raise ApiError(404, "Webhook not found")
        return hook

    if hook.owner_user_id != user.id:
        raise ApiError(404, "Webhook not found")
    return hook


@webhooks_api_bp.get("/")
async def list_webhooks(request: Request):
    user, error = require_auth_user(request)
    if error:
        return error

    async with request.app.ctx.db() as session:
        candidates = (
            await session.scalars(
                select(OutboundWebhook)
                .where(
                    or_(
                        OutboundWebhook.owner_user_id == user.id,
                        OutboundWebhook.scope == "ecosystem",
                    )
                )
                .order_by(OutboundWebhook.created_at.desc())
            )
        ).all()

        steward_cache: dict[uuid.UUID, bool] = {}
        visible: list[dict] = []
        for hook in candidates:
            if hook.scope == "personal":
                if hook.owner_user_id == user.id:
                    visible.append(svc.serialize_webhook(hook))
                continue

            eco_id = hook.ecosystem_id
            if eco_id is None:
                continue
            if eco_id not in steward_cache:
                try:
                    caller = await caller_in(session, request, eco_id)
                    steward_cache[eco_id] = can_administer_ecosystem(caller, eco_id)
                except ApiError:
                    steward_cache[eco_id] = False
            if steward_cache[eco_id]:
                visible.append(svc.serialize_webhook(hook))

    return json({
        "webhooks_supported": svc.is_webhook_crypto_configured(request.app.ctx.settings),
        "event_catalog": sorted(e for e in svc.WEBHOOK_EVENT_CATALOG if e != "webhook.test"),
        "webhooks": visible,
    })


@webhooks_api_bp.post("/")
async def create_webhook(request: Request):
    user, error = require_engagement_write(request)
    if error:
        return error

    if not svc.is_webhook_crypto_configured(request.app.ctx.settings):
        raise ApiError(503, "Webhook signing encryption is not configured on this node")

    body = parse_json_object(request)
    name = (str_field(body, "name") or "").strip()
    if not name or len(name) > 120:
        raise ApiError(400, "'name' is required (1-120 characters)")

    scope = (str_field(body, "scope") or "personal").lower()
    if scope not in svc.WEBHOOK_SCOPES:
        raise ApiError(400, f"Unsupported scope: {scope}")

    ecosystem_id = _parse_ecosystem_id(body)
    event_types = _parse_event_types(body.get("event_types"))

    raw_url = body.get("target_url")
    if not isinstance(raw_url, str):
        raise ApiError(400, "'target_url' is required")
    try:
        clean_url = await svc.validate_webhook_target(raw_url)
    except ValueError as err:
        logger.warning("Webhook create rejected target: %s", err)
        raise ApiError(400, svc.TARGET_NOT_ALLOWED) from None

    async with request.app.ctx.db() as session:
        if scope == "ecosystem":
            if ecosystem_id is None:
                raise ApiError(400, "'ecosystem_id' is required for ecosystem webhooks")
            caller = await caller_in(session, request, ecosystem_id)
            if not can_administer_ecosystem(caller, ecosystem_id):
                raise ApiError(403, "Only ecosystem stewards can register ecosystem webhooks")
        else:
            ecosystem_id = None

        active_count = await session.scalar(
            select(func.count(OutboundWebhook.id)).where(
                OutboundWebhook.owner_user_id == user.id,
                OutboundWebhook.active.is_(True),
            )
        )
        if int(active_count or 0) >= svc.MAX_WEBHOOKS_PER_OWNER:
            raise ApiError(409, f"Maximum {svc.MAX_WEBHOOKS_PER_OWNER} active webhooks reached")

        plaintext_secret, prefix = svc.generate_webhook_secret()
        encrypted_secret = svc.encrypt_webhook_secret(
            plaintext_secret,
            user.id,
            ecosystem_id,
            settings=request.app.ctx.settings,
        )

        hook = OutboundWebhook(
            id=uuid.uuid4(),
            owner_user_id=user.id,
            scope=scope,
            ecosystem_id=ecosystem_id,
            name=name,
            target_url=clean_url,
            signing_secret_enc=encrypted_secret,
            secret_prefix=prefix,
            event_types=event_types,
            active=True,
        )
        session.add(hook)
        await session.commit()
        await session.refresh(hook)
        payload = {"webhook": svc.serialize_webhook(hook), "signing_secret": plaintext_secret}

    return json(payload, status=201)


@webhooks_api_bp.patch("/<webhook_id:uuid>")
async def update_webhook(request: Request, webhook_id: uuid.UUID):
    user, error = require_engagement_write(request)
    if error:
        return error

    body = parse_json_object(request)
    async with request.app.ctx.db() as session:
        hook = await _load_accessible_webhook(session, request, user, webhook_id)

        if "name" in body:
            name = (str_field(body, "name") or "").strip()
            if not name or len(name) > 120:
                raise ApiError(400, "'name' must be 1-120 characters")
            hook.name = name

        if "active" in body:
            if not isinstance(body["active"], bool):
                raise ApiError(400, "'active' must be a boolean")
            if body["active"] and not hook.active:
                if hook.revoked_by_admin_at is not None:
                    raise ApiError(403, "This webhook was revoked by a node administrator and cannot be re-activated")
                active_count = await session.scalar(
                    select(func.count(OutboundWebhook.id)).where(
                        OutboundWebhook.owner_user_id == hook.owner_user_id,
                        OutboundWebhook.active.is_(True),
                    )
                )
                if int(active_count or 0) >= svc.MAX_WEBHOOKS_PER_OWNER:
                    raise ApiError(409, f"Maximum {svc.MAX_WEBHOOKS_PER_OWNER} active webhooks reached")
            hook.active = body["active"]

        if "event_types" in body:
            hook.event_types = _parse_event_types(body.get("event_types"))

        await session.commit()
        await session.refresh(hook)
        payload = {"webhook": svc.serialize_webhook(hook)}
    return json(payload)


@webhooks_api_bp.delete("/<webhook_id:uuid>")
async def delete_webhook(request: Request, webhook_id: uuid.UUID):
    user, error = require_engagement_write(request)
    if error:
        return error

    async with request.app.ctx.db() as session:
        hook = await _load_accessible_webhook(session, request, user, webhook_id)
        await session.delete(hook)
        await session.commit()
    return json({"deleted": True, "id": str(webhook_id)})


@webhooks_api_bp.post("/<webhook_id:uuid>/rotate-secret")
async def rotate_webhook_secret(request: Request, webhook_id: uuid.UUID):
    user, error = require_engagement_write(request)
    if error:
        return error
    if not svc.is_webhook_crypto_configured(request.app.ctx.settings):
        raise ApiError(503, "Webhook signing encryption is not configured on this node")

    async with request.app.ctx.db() as session:
        hook = await _load_accessible_webhook(session, request, user, webhook_id)
        if hook.revoked_by_admin_at is not None:
            raise ApiError(403, "This webhook was revoked by a node administrator and its secret cannot be rotated")
        plaintext_secret, prefix = svc.generate_webhook_secret()
        hook.signing_secret_enc = svc.encrypt_webhook_secret(
            plaintext_secret,
            hook.owner_user_id,
            hook.ecosystem_id,
            settings=request.app.ctx.settings,
        )
        hook.secret_prefix = prefix
        await session.commit()
        await session.refresh(hook)
        payload = {"webhook": svc.serialize_webhook(hook), "signing_secret": plaintext_secret}

    return json(payload)


@webhooks_api_bp.post("/<webhook_id:uuid>/test")
async def test_webhook(request: Request, webhook_id: uuid.UUID):
    user, error = require_engagement_write(request)
    if error:
        return error
    if not svc.is_webhook_crypto_configured(request.app.ctx.settings):
        raise ApiError(503, "Webhook signing encryption is not configured on this node")

    allowed, retry_after = webhook_test_rate_limiter.check("webhook_test", str(user.id))
    if not allowed:
        return json(
            {"error": "Too many webhook tests. Please try again shortly.", "retry_after": retry_after},
            status=429,
            headers={"Retry-After": str(retry_after)},
        )

    event_id = f"test-{uuid.uuid4()}"
    payload_body = {
        "event": "webhook.test",
        "event_id": event_id,
        "webhook_id": str(webhook_id),
        "owner_user_id": str(user.id),
        "timestamp": svc._stamp(svc._utcnow()),
    }
    payload_json = svc.json.dumps(payload_body, separators=(",", ":"), sort_keys=True)
    delivery_id = uuid.uuid4()

    # Phase 1: persist processing delivery & decrypt outside network I/O
    async with request.app.ctx.db() as session:
        hook = await _load_accessible_webhook(session, request, user, webhook_id)
        try:
            signing_secret = svc.decrypt_webhook_secret(
                hook.signing_secret_enc,
                hook.owner_user_id,
                hook.ecosystem_id,
                settings=request.app.ctx.settings,
            )
        except Exception:
            raise ApiError(500, "Unable to decrypt webhook signing secret") from None

        prepared = svc.PreparedWebhookDelivery(
            delivery_id=delivery_id,
            webhook_id=hook.id,
            target_url=hook.target_url,
            signing_secret=signing_secret,
            event_type="webhook.test",
            payload_json=payload_json,
        )
        delivery = OutboundWebhookDelivery(
            id=delivery_id,
            webhook_id=hook.id,
            event_id=event_id,
            event_type="webhook.test",
            payload_json=payload_json,
            attempt_count=0,
            status="processing",
            claim_token="test-direct",
        )
        session.add(delivery)
        await session.commit()

    # Phase 2: execute HTTPS delivery completely outside DB transaction
    ok, http_status, err_msg = await svc.send_signed_webhook_http(prepared)

    # Phase 3: finalize manual test attempt (failed pings stop in dead_letter without background retries)
    now = svc._utcnow()
    async with request.app.ctx.db() as session:
        delivery = await session.get(OutboundWebhookDelivery, delivery_id)
        if delivery is None:
            raise ApiError(404, "Webhook not found")
        hook = await session.get(OutboundWebhook, prepared.webhook_id)
        delivery.attempt_count = 1
        delivery.claim_token = None
        delivery.last_http_status = http_status
        if ok:
            delivery.status = "delivered"
            delivery.delivered_at = now
            if hook is not None:
                hook.last_delivered_at = now
        else:
            delivery.status = "dead_letter"
            delivery.last_error = (err_msg or "Test delivery failed")[:512]
            delivery.next_attempt_at = None
            if hook is not None:
                hook.last_failed_at = now
        await session.commit()
        await session.refresh(delivery)
        resp_payload = {"ok": ok, "delivery": svc.serialize_delivery(delivery)}
    return json(resp_payload)


@webhooks_api_bp.get("/<webhook_id:uuid>/deliveries")
async def list_webhook_deliveries(request: Request, webhook_id: uuid.UUID):
    user, error = require_auth_user(request)
    if error:
        return error

    async with request.app.ctx.db() as session:
        hook = await _load_accessible_webhook(session, request, user, webhook_id)
        rows = (
            await session.scalars(
                select(OutboundWebhookDelivery)
                .where(OutboundWebhookDelivery.webhook_id == hook.id)
                .order_by(OutboundWebhookDelivery.created_at.desc())
                .limit(25)
            )
        ).all()

    return json({"deliveries": [svc.serialize_delivery(r) for r in rows]})
