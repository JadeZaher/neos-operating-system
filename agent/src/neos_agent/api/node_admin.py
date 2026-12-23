"""Explicit support mode and publicly readable intervention history."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from html import escape
import uuid
from functools import wraps

import httpx
from pydantic import ValidationError
from sanic import Blueprint, json
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.exc import IntegrityError

from neos_agent.api.errors import ApiError
from neos_agent.config import get_settings
from neos_agent.api.helpers import parse_body
from neos_agent.api.schemas.node_admin import NodeAdminGrantRequest, NodeAdminRevokeRequest, SupportCommandRequest, SupportInspectRequest
from neos_agent.db.models import Ecosystem, Member, NodeAdmin, NodeAdminAction, NodeAdminSnapshot, User
from neos_agent.db.models.engagement import EngagementEvent, EngagementInboxItem, NotificationContact
from neos_agent.db.models._base import GUID
from neos_agent.services.engagement_providers import ProviderTransport, setting
from neos_agent.services.node_admin import PUBLIC_REASONS, audit_event, authorize, change_admin, execute_command, inspect_resource, json_value, log_failure, public_reason, resource_spec, serialize_audit, serialize_resource
from neos_agent.services.node_admin_catalog import SETTING_KEYS, catalog_entry, registry

node_admin_api_bp = Blueprint("node_admin_api", url_prefix="/api/v1/node-admin")


def actor_id(request):
    user = getattr(request.ctx, "user", None)
    return user.id if user else None


def audited(handler):
    @wraps(handler)
    async def wrapped(request, *args, **kwargs):
        try:
            body = request.json if isinstance(request.json, dict) else {}
        except Exception:
            body = {}
        try:
            organization = uuid.UUID(str(body.get("organization_id"))) if body.get("organization_id") else None
        except (ValueError, TypeError):
            organization = None
        try:
            reason = public_reason(body.get("reason", "Technical support"))
        except ApiError:
            reason = "Technical support"
        try:
            return await handler(request, *args, **kwargs)
        except (ApiError, ValidationError, IntegrityError) as exc:
            # Do not copy untrusted bodies, identifiers, database errors or private values into the public log.
            await log_failure(request.app.ctx.db, actor_id(request), "support_request", "node_support", outcome="denied" if isinstance(exc, ApiError) and exc.status in {401, 403} else "failed", organization_id=organization, reason=reason)
            if isinstance(exc, ApiError):
                return json({"error": exc.message, **exc.extra}, status=exc.status)
            return json({"error": "Invalid support request" if isinstance(exc, ValidationError) else "The correction conflicts with existing records"}, status=400 if isinstance(exc, ValidationError) else 409)
        except Exception:
            await log_failure(request.app.ctx.db, actor_id(request), "support_request", "node_support", outcome="failed", organization_id=organization, reason=reason)
            return json({"error": "Support request failed; no correction was committed"}, status=500)
    return wrapped


def pagination(request):
    try:
        page = max(1, int(request.args.get("page", 1)))
        size = min(100, max(1, int(request.args.get("per_page", 25))))
        if page > 1000000:
            raise ValueError()
        return page, size
    except ValueError:
        raise ApiError(400, "Invalid pagination") from None


@node_admin_api_bp.get("/catalog")
@audited
async def catalog(request):
    async with request.app.ctx.db() as session:
        actor = await authorize(session, actor_id(request))
        organizations = (await session.scalars(select(Ecosystem).order_by(Ecosystem.name).limit(1000))).all()
        session.add(audit_event(actor, "catalog", "node_support"))
        result = {"items": [catalog_entry(spec) for spec in sorted(registry().values(), key=lambda s: s.key)],
                  "reason_categories": sorted(PUBLIC_REASONS),
                  "organizations": [{"id": str(row.id), "name": row.name} for row in organizations]}
        await session.commit()
    return json(result)


@node_admin_api_bp.get("/resources/<kind:str>")
@audited
async def resources(request, kind):
    spec = resource_spec(kind)
    page, size = pagination(request)
    async with request.app.ctx.db() as session:
        actor = await authorize(session, actor_id(request))
        query = select(spec.model)
        org = request.args.get("organization_id")
        if org:
            try:
                org_id = uuid.UUID(org)
            except ValueError:
                raise ApiError(400, "Invalid organization identifier") from None
            if "ecosystem_id" in spec.model.__table__.columns:
                query = query.where(spec.model.ecosystem_id == org_id)
            elif kind == "ecosystems":
                query = query.where(spec.model.id == org_id)
            else:
                raise ApiError(400, "This resource is scoped through its parent; locate it by identifier")
        if kind == "app_settings":
            query = query.where(spec.model.key.in_(SETTING_KEYS))
        search = request.args.get("q", "")[:150].strip()
        if search:
            terms = []
            try:
                search_uuid = uuid.UUID(search)
            except ValueError:
                search_uuid = None
            for field in ("name", "title", "display_name", "username", "member_id", "proposal_id", "agreement_id", "badge_key", "key"):
                if field in spec.model.__table__.columns:
                    terms.append(cast(getattr(spec.model, field), String).ilike("%" + search.replace("%", "\\%").replace("_", "\\_") + "%"))
                    if search_uuid is not None and isinstance(spec.model.__table__.columns[field].type, GUID):
                        terms.append(getattr(spec.model, field) == search_uuid)
            try:
                search_id = uuid.UUID(search)
                terms.append(getattr(spec.model, next(iter(spec.model.__table__.primary_key.columns)).name) == search_id)
            except ValueError:
                pass
            if terms:
                query = query.where(or_(*terms))
            else:
                query = query.where(False)
        total = await session.scalar(select(func.count()).select_from(query.subquery()))
        primary = next(iter(spec.model.__table__.primary_key.columns))
        rows = (await session.scalars(query.order_by(getattr(spec.model, primary.name)).offset((page - 1) * size).limit(size))).all()
        session.add(audit_event(actor, "list", kind, organization_id=uuid.UUID(org) if org else None))
        result = {"items": [serialize_resource(spec, row, listing=True) for row in rows], "total": total, "page": page, "per_page": size}
        await session.commit()
    return json(result)


@node_admin_api_bp.post("/inspect")
@audited
async def inspect(request):
    data = parse_body(request, SupportInspectRequest, error_message="Invalid support request")
    return json(await inspect_resource(request.app.ctx.db, actor_id(request), data.resource_type, data.resource_id, data.reason))


@node_admin_api_bp.post("/commands")
@audited
async def command(request):
    data = parse_body(request, SupportCommandRequest, error_message="Invalid support request")
    return json(await execute_command(request.app.ctx.db, actor_id(request), data))


@node_admin_api_bp.get("/admins")
@audited
async def admins(request):
    async with request.app.ctx.db() as session:
        actor = await authorize(session, actor_id(request))
        rows = (await session.execute(select(NodeAdmin, User).join(User, User.id == NodeAdmin.user_id).order_by(NodeAdmin.granted_at))).all()
        items = [{"user_id": str(admin.user_id), "display_name": user.display_name, "active": admin.active, "granted_at": json_value(admin.granted_at),
                  "granted_by_user_id": json_value(admin.granted_by_user_id), "revoked_at": json_value(admin.revoked_at)} for admin, user in rows]
        session.add(audit_event(actor, "list", "node_admins"))
        await session.commit()
    return json({"items": items})


@node_admin_api_bp.get("/users")
@audited
async def users(request):
    async with request.app.ctx.db() as session:
        actor = await authorize(session, actor_id(request))
        query = select(User)
        search = request.args.get("q", "")[:150].replace("%", "\\%").replace("_", "\\_")
        if search:
            query = query.where(or_(User.display_name.ilike(f"%{search}%"), User.username.ilike(f"%{search}%")))
        rows = (await session.scalars(query.order_by(User.display_name).limit(100))).all()
        session.add(audit_event(actor, "list", "users"))
        await session.commit()
    return json({"items": [{"id": str(user.id), "display_name": user.display_name, "username": user.username} for user in rows]})


@node_admin_api_bp.post("/admins")
@audited
async def grant(request):
    data = parse_body(request, NodeAdminGrantRequest, error_message="Invalid support request")
    return json(await change_admin(request.app.ctx.db, actor_id(request), data.user_id, data.reason))


@node_admin_api_bp.post("/admins/<user_id:uuid>/revoke")
@audited
async def revoke(request, user_id):
    data = parse_body(request, NodeAdminRevokeRequest, error_message="Invalid support request")
    return json(await change_admin(request.app.ctx.db, actor_id(request), user_id, data.reason, revoke=True))


@node_admin_api_bp.get("/audit")
async def audit(request):
    page, size = pagination(request)
    async with request.app.ctx.db() as session:
        query = select(NodeAdminAction)
        for name in ("actor_user_id", "organization_id", "resource_type", "resource_id", "outcome"):
            value = request.args.get(name)
            if value:
                if name.endswith("user_id") or name == "organization_id":
                    try:
                        value = uuid.UUID(value)
                    except ValueError:
                        raise ApiError(400, "Invalid audit filter") from None
                query = query.where(getattr(NodeAdminAction, name) == value)
        total = await session.scalar(select(func.count()).select_from(query.subquery()))
        rows = (await session.scalars(query.order_by(NodeAdminAction.created_at.desc(), NodeAdminAction.id.desc()).offset((page - 1) * size).limit(size))).all()
    return json({"items": [serialize_audit(row) for row in rows], "total": total, "page": page, "per_page": size})


@node_admin_api_bp.get("/audit/<event_id:uuid>")
async def audit_detail(request, event_id):
    async with request.app.ctx.db() as session:
        event = await session.get(NodeAdminAction, event_id)
        if event is None:
            raise ApiError(404, "Support audit event not found")
        return json(serialize_audit(event))


@node_admin_api_bp.get("/roster")
async def roster(request):
    async with request.app.ctx.db() as session:
        rows = (await session.scalars(select(User).join(NodeAdmin, NodeAdmin.user_id == User.id).where(NodeAdmin.active.is_(True), User.disabled_at.is_(None)).order_by(User.display_name))).all()
    return json({"items": [{"user_id": str(user.id), "display_name": user.display_name, "profile_url": f"/users/{user.id}",
                           "node_admin_badge": {"key": "node_admin", "label": "Node admin"}} for user in rows]})


@node_admin_api_bp.get("/archives")
@audited
async def archives(request):
    page, size = pagination(request)
    async with request.app.ctx.db() as session:
        actor = await authorize(session, actor_id(request))
        query = select(NodeAdminSnapshot).where(NodeAdminSnapshot.operation == "archive_evidence")
        for name in ("resource_type", "resource_id"):
            if request.args.get(name):
                query = query.where(getattr(NodeAdminSnapshot, name) == request.args[name])
        total = await session.scalar(select(func.count()).select_from(query.subquery()))
        rows = (await session.scalars(query.order_by(NodeAdminSnapshot.created_at.desc()).offset((page - 1) * size).limit(size))).all()
        result = {"items": [{name: json_value(getattr(row, name)) for name in ("id", "action_id", "resource_type", "resource_id", "created_at")} for row in rows], "total": total}
        session.add(audit_event(actor, "list_archives", "node_support"))
        await session.commit()
    return json(result)


def _contact_hash(channel: str, destination: str) -> str:
    return hashlib.sha256(f"{channel}:{destination.strip().lower()}".encode("utf-8")).hexdigest()


@node_admin_api_bp.get("/contacts")
@audited
async def list_contacts(request):
    """GET /api/v1/node-admin/contacts -- list users and their active email/SMS contacts."""
    org = request.args.get("organization_id")
    search = request.args.get("q", "")[:150].strip()
    async with request.app.ctx.db() as session:
        actor = await authorize(session, actor_id(request))
        query = select(User).where(User.disabled_at.is_(None))
        if org:
            try:
                org_id = uuid.UUID(org)
            except ValueError:
                raise ApiError(400, "Invalid organization identifier") from None
            member_user_ids = select(Member.user_id).where(
                Member.ecosystem_id == org_id,
                Member.user_id.is_not(None),
                Member.current_status == "active",
            )
            query = query.where(User.id.in_(member_user_ids))
        if search:
            pat = "%" + search.replace("%", "\\%").replace("_", "\\_") + "%"
            query = query.where(or_(User.display_name.ilike(pat), User.username.ilike(pat)))
        users = (await session.scalars(query.order_by(User.display_name).limit(200))).all()
        user_ids = [u.id for u in users]
        contacts_by_user: dict[uuid.UUID, dict[str, dict]] = {uid: {} for uid in user_ids}
        if user_ids:
            contact_rows = (await session.scalars(
                select(NotificationContact).where(
                    NotificationContact.user_id.in_(user_ids),
                    NotificationContact.revoked_at.is_(None),
                ).order_by(NotificationContact.generation.desc())
            )).all()
            for row in contact_rows:
                if row.channel not in contacts_by_user[row.user_id]:
                    contacts_by_user[row.user_id][row.channel] = {
                        "id": str(row.id),
                        "channel": row.channel,
                        "destination": row.destination,
                        "verified": row.verified_at is not None,
                    }
        session.add(audit_event(actor, "list_contacts", "node_support"))
        await session.commit()
    return json({
        "items": [
            {
                "user_id": str(u.id),
                "display_name": u.display_name,
                "username": u.username,
                "email": contacts_by_user[u.id].get("email", {}).get("destination"),
                "email_verified": contacts_by_user[u.id].get("email", {}).get("verified", False),
                "sms": contacts_by_user[u.id].get("sms", {}).get("destination"),
                "sms_verified": contacts_by_user[u.id].get("sms", {}).get("verified", False),
            }
            for u in users
        ]
    })


@node_admin_api_bp.post("/contacts")
@audited
async def upsert_contact(request):
    """POST /api/v1/node-admin/contacts -- add or update a member's email or SMS contact."""
    body = request.json if isinstance(request.json, dict) else {}
    try:
        target_user_id = uuid.UUID(str(body.get("user_id") or ""))
    except ValueError:
        raise ApiError(400, "Valid user_id is required") from None
    channel = str(body.get("channel") or "").strip().lower()
    if channel not in {"email", "sms"}:
        raise ApiError(400, "channel must be 'email' or 'sms'")
    destination = str(body.get("destination") or "").strip()
    if not destination or len(destination) > 320:
        raise ApiError(400, "Valid destination is required")
    if channel == "email" and ("@" not in destination or "." not in destination.split("@")[-1]):
        raise ApiError(400, "Valid email address is required")
    reason = public_reason(body.get("reason", "Technical support"))

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with request.app.ctx.db() as session:
        actor = await authorize(session, actor_id(request))
        target = await session.get(User, target_user_id)
        if target is None:
            raise ApiError(404, "User not found")
        existing = (await session.scalars(
            select(NotificationContact).where(
                NotificationContact.user_id == target_user_id,
                NotificationContact.channel == channel,
            ).order_by(NotificationContact.generation.desc())
        )).all()
        next_gen = (existing[0].generation + 1) if existing else 1
        for row in existing:
            if row.revoked_at is None:
                row.revoked_at = now
        contact = NotificationContact(
            id=uuid.uuid4(),
            user_id=target_user_id,
            channel=channel,
            destination=destination,
            destination_hash=_contact_hash(channel, destination),
            generation=next_gen,
            verified_at=now,
        )
        session.add(contact)
        if channel == "sms":
            members = (await session.scalars(select(Member).where(Member.user_id == target_user_id))).all()
            for m in members:
                m.phone = destination
        session.add(audit_event(actor, "upsert_contact", "node_support", reason=reason))
        await session.commit()
    return json({
        "id": str(contact.id),
        "user_id": str(target_user_id),
        "channel": channel,
        "destination": destination,
        "verified": True,
    }, status=201)


@node_admin_api_bp.post("/messages")
@audited
async def send_operator_message(request):
    """POST /api/v1/node-admin/messages -- send in-app and/or email notifications to members."""
    body = request.json if isinstance(request.json, dict) else {}
    scope = str(body.get("scope") or "").strip().lower()
    if scope not in {"ecosystem", "users", "all"}:
        raise ApiError(400, "scope must be 'ecosystem', 'users', or 'all'")
    channels = body.get("channels") or ["in_app"]
    if not isinstance(channels, list) or not channels or any(c not in {"in_app", "email"} for c in channels):
        raise ApiError(400, "channels must be a non-empty list of 'in_app' and/or 'email'")
    subject = str(body.get("subject") or "").strip()
    message_body = str(body.get("body") or "").strip()
    link_url = str(body.get("link_url") or "").strip() or None
    if not subject or len(subject) > 200:
        raise ApiError(400, "subject is required (max 200 chars)")
    if not message_body or len(message_body) > 8000:
        raise ApiError(400, "body is required (max 8000 chars)")
    reason = public_reason(body.get("reason", "Technical support"))

    ecosystem_id = None
    explicit_user_ids: list[uuid.UUID] = []
    if scope == "ecosystem":
        try:
            ecosystem_id = uuid.UUID(str(body.get("ecosystem_id") or ""))
        except ValueError:
            raise ApiError(400, "Valid ecosystem_id is required for ecosystem scope") from None
    elif scope == "users":
        raw_ids = body.get("user_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ApiError(400, "user_ids list is required for users scope")
        try:
            explicit_user_ids = [uuid.UUID(str(uid)) for uid in raw_ids]
        except ValueError:
            raise ApiError(400, "All user_ids must be valid UUIDs") from None

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with request.app.ctx.db() as session:
        actor = await authorize(session, actor_id(request))
        if scope == "ecosystem":
            user_query = select(User).where(
                User.disabled_at.is_(None),
                User.id.in_(
                    select(Member.user_id).where(
                        Member.ecosystem_id == ecosystem_id,
                        Member.user_id.is_not(None),
                        Member.current_status == "active",
                    )
                ),
            )
        elif scope == "users":
            user_query = select(User).where(User.disabled_at.is_(None), User.id.in_(explicit_user_ids))
        else:
            user_query = select(User).where(User.disabled_at.is_(None))
        recipients = (await session.scalars(user_query.order_by(User.display_name))).all()
        recipient_ids = [u.id for u in recipients]

        in_app_sent = 0
        if "in_app" in channels and recipient_ids:
            event = EngagementEvent(
                id=uuid.uuid4(),
                event_key=f"node_operator:{uuid.uuid4().hex}",
                family="node_operator",
                event_type="operator_notice",
                actor_user_id=actor.id,
                ecosystem_id=ecosystem_id,
                source_kind="node_admin",
                source_id=actor.id,
                audience_user_ids=[str(uid) for uid in recipient_ids],
                occurred_at=now,
                fanout_complete=True,
            )
            session.add(event)
            await session.flush()
            for uid in recipient_ids:
                session.add(EngagementInboxItem(
                    id=uuid.uuid4(),
                    user_id=uid,
                    event_id=event.id,
                    reason_code="node_operator_notice",
                    in_app_visible=True,
                ))
                in_app_sent += 1

        email_map: dict[uuid.UUID, str] = {}
        if "email" in channels and recipient_ids:
            contact_rows = (await session.scalars(
                select(NotificationContact).where(
                    NotificationContact.user_id.in_(recipient_ids),
                    NotificationContact.channel == "email",
                    NotificationContact.revoked_at.is_(None),
                    NotificationContact.suppressed_at.is_(None),
                ).order_by(NotificationContact.generation.desc())
            )).all()
            for row in contact_rows:
                if row.user_id not in email_map:
                    email_map[row.user_id] = row.destination

        session.add(audit_event(actor, "operator_message", "node_support", organization_id=ecosystem_id, reason=reason))
        await session.commit()

    email_sent = 0
    email_skipped_no_contact = 0
    email_failed = 0
    if "email" in channels and recipient_ids:
        settings_obj = getattr(request.app.ctx, "settings", None) or get_settings()
        from_addr = setting(settings_obj, "RESEND_FROM", "") or "NEOS <notifications@neos.primusneo.com>"
        raw_timeout = setting(settings_obj, "ENGAGEMENT_SEND_TIMEOUT_SECONDS", 15)
        try:
            timeout = min(30.0, max(1.0, float(raw_timeout or 15)))
        except (TypeError, ValueError):
            timeout = 15.0
        html_body = (
            f"<div style='font-family:Inter,system-ui,sans-serif;max-width:600px;margin:0 auto;'>"
            f"<h2>{escape(subject)}</h2>"
            f"<p style='white-space:pre-wrap;'>{escape(message_body)}</p>"
            + (f"<p><a href='{escape(link_url)}'>Open in NEOS</a></p>" if link_url else "")
            + "</div>"
        )
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5), follow_redirects=False) as client:
            transport = ProviderTransport(settings_obj, client)
            for uid in recipient_ids:
                dest = email_map.get(uid)
                if not dest:
                    email_skipped_no_contact += 1
                    continue
                payload = {
                    "from": from_addr,
                    "to": [dest],
                    "subject": subject,
                    "text": message_body + (f"\n\n{link_url}" if link_url else ""),
                    "html": html_body,
                }
                try:
                    res = await transport._email(payload, f"opmsg-{uuid.uuid4().hex}")
                    if res.status == "accepted":
                        email_sent += 1
                    else:
                        email_failed += 1
                except Exception:
                    email_failed += 1

    return json({
        "scope": scope,
        "ecosystem_id": str(ecosystem_id) if ecosystem_id else None,
        "recipient_count": len(recipients),
        "in_app_sent": in_app_sent,
        "email_sent": email_sent,
        "email_skipped_no_contact": email_skipped_no_contact,
        "email_failed": email_failed,
    }, status=201)
