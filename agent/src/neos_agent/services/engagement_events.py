"""Transactional occurrence producers and generic domain observer hook."""
from __future__ import annotations

from dataclasses import dataclass, field
import inspect
from typing import Any, Awaitable, Callable
import uuid

from sqlalchemy import select

from neos_agent.db.models import Conversation, ConversationParticipant, Member
from neos_agent.services.engagement import record_event


@dataclass(frozen=True)
class DomainOccurrence:
    """One validated domain mutation emitted inside the caller's active transaction."""

    kind: str
    action: str
    source: Any
    ecosystem_id: uuid.UUID | None = None
    actor_user_id: uuid.UUID | None = None
    member_id: uuid.UUID | None = None
    occurrence_id: uuid.UUID | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


DomainOccurrenceListener = Callable[[Any, DomainOccurrence], Awaitable[None] | None]
_DOMAIN_OCCURRENCE_LISTENERS: list[DomainOccurrenceListener] = []
_PENDING_OCCURRENCES_KEY = "_pending_domain_occurrences"


def on_domain_occurrence(listener: DomainOccurrenceListener) -> DomainOccurrenceListener:
    """Register an observer ``listener(session, occurrence)`` run inside the caller's transaction."""
    if listener not in _DOMAIN_OCCURRENCE_LISTENERS:
        _DOMAIN_OCCURRENCE_LISTENERS.append(listener)
    return listener


def remove_domain_occurrence_listener(listener: DomainOccurrenceListener) -> None:
    """Unregister a previously registered domain occurrence observer."""
    while listener in _DOMAIN_OCCURRENCE_LISTENERS:
        _DOMAIN_OCCURRENCE_LISTENERS.remove(listener)


def emit_domain_occurrence_sync(session, occurrence: DomainOccurrence) -> None:
    """Invoke synchronous listeners immediately and queue async listeners for ``drain_domain_occurrences``."""
    has_async = False
    for listener in list(_DOMAIN_OCCURRENCE_LISTENERS):
        if inspect.iscoroutinefunction(listener):
            has_async = True
        else:
            listener(session, occurrence)
    if has_async and hasattr(session, "info"):
        session.info.setdefault(_PENDING_OCCURRENCES_KEY, []).append(occurrence)


async def drain_domain_occurrences(session) -> None:
    """Await any async domain occurrence listeners queued during synchronous lifecycle steps."""
    if not hasattr(session, "info"):
        return
    pending: list[DomainOccurrence] = session.info.pop(_PENDING_OCCURRENCES_KEY, [])
    for occurrence in pending:
        for listener in list(_DOMAIN_OCCURRENCE_LISTENERS):
            if inspect.iscoroutinefunction(listener):
                await listener(session, occurrence)


async def emit_domain_occurrence(session, occurrence: DomainOccurrence) -> None:
    """Drain any queued sync occurrences and notify all sync + async listeners for ``occurrence``."""
    await drain_domain_occurrences(session)
    for listener in list(_DOMAIN_OCCURRENCE_LISTENERS):
        res = listener(session, occurrence)
        if inspect.isawaitable(res):
            await res


async def source_event(session, source, *, kind, family, action, actor_user_id=None, occurrence_id=None):
    """Record one validated mutation occurrence without committing."""
    scope = getattr(source, "ecosystem_id", None)
    occ_id = occurrence_id or uuid.uuid4()
    event = await record_event(
        session, event_key=f"{kind}:{source.id}:{action}:{occ_id}",
        family=family, event_type=f"{kind}.{action}", source_kind=kind, source_id=source.id,
        ecosystem_id=scope, actor_user_id=actor_user_id,
        domain_id=source.id if kind == "domain" else getattr(source, "domain_id", None),
        team_id=source.id if kind == "team" else getattr(source, "team_id", None),
    )
    await emit_domain_occurrence(
        session,
        DomainOccurrence(
            kind=kind,
            action=action,
            source=source,
            ecosystem_id=scope,
            actor_user_id=actor_user_id,
            occurrence_id=occ_id,
            metadata={"family": family},
        ),
    )
    return event


async def message_event(session, message):
    """Record recipient-only activity shared by all message producers."""
    conversation = await session.get(Conversation, message.conversation_id)
    if conversation is None:
        return None
    sender_user_id = await session.scalar(select(Member.user_id).where(Member.id == message.sender_id))
    recipients = set((await session.scalars(
        select(Member.user_id).join(ConversationParticipant, ConversationParticipant.member_id == Member.id)
        .where(ConversationParticipant.conversation_id == conversation.id,
               Member.user_id.is_not(None), Member.current_status == "active")
    )).all())
    recipients.discard(sender_user_id)
    return await record_event(
        session, event_key=f"message:{message.id}", family="messages", event_type="conversation.message",
        source_kind="conversation", source_id=conversation.id,
        ecosystem_id=conversation.ecosystem_id, actor_user_id=sender_user_id,
        audience_user_ids=sorted(str(user_id) for user_id in recipients),
    )
