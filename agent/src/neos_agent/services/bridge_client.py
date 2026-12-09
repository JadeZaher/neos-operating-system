"""Async HTTP client for calling a linked Bridge Rooms server from NEOS services and MCP tools."""
from __future__ import annotations

import logging
from typing import Any, Callable

import httpx

from neos_agent.db.models import EcosystemBridgeLink, MemberBridgeLink

logger = logging.getLogger(__name__)

WORKING_DRAFT_WATERMARK = "Working Draft — Not in Force"
DEFAULT_DRAFT_FOLDER = "Working drafts"

# Optional test/runtime override returning an httpx.AsyncClient or compatible transport
_CLIENT_FACTORY: Callable[[], httpx.AsyncClient] | None = None


def set_bridge_http_client_factory(factory: Callable[[], httpx.AsyncClient] | None) -> None:
    """Inject a custom `httpx.AsyncClient` factory (e.g. `httpx.MockTransport` in tests)."""
    global _CLIENT_FACTORY
    _CLIENT_FACTORY = factory


def _make_client() -> httpx.AsyncClient:
    if _CLIENT_FACTORY is not None:
        return _CLIENT_FACTORY()
    return httpx.AsyncClient(timeout=15.0)


def _headers(link: EcosystemBridgeLink, member_link: MemberBridgeLink | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "X-NEOS-Ecosystem-Id": str(link.ecosystem_id),
    }
    if member_link is not None and member_link.room_actor_ref:
        headers["X-NEOS-Room-Actor"] = member_link.room_actor_ref
    if member_link is not None and member_link.encrypted_bridge_key:
        headers["Authorization"] = f"Bearer {member_link.encrypted_bridge_key}"
    return headers


def ensure_working_draft_watermark(content: str) -> str:
    """Ensure shared Bridge room files carry the non-binding working draft watermark."""
    if WORKING_DRAFT_WATERMARK.lower() in (content or "").lower():
        return content
    return f"> **{WORKING_DRAFT_WATERMARK}**\n\n{content}"


async def list_rooms(
    link: EcosystemBridgeLink,
    member_link: MemberBridgeLink | None = None,
) -> list[dict[str, Any]]:
    base = link.bridge_api_url.rstrip("/")
    async with _make_client() as client:
        resp = await client.get(f"{base}/api/rooms", headers=_headers(link, member_link))
        resp.raise_for_status()
        data = resp.json()
    if isinstance(data, dict):
        return list(data.get("rooms") or data.get("items") or [])
    return list(data) if isinstance(data, list) else []


async def read_room(
    link: EcosystemBridgeLink,
    member_link: MemberBridgeLink | None,
    room_id: str,
    *,
    mode: str = "catchup",
    limit: int = 50,
) -> dict[str, Any]:
    base = link.bridge_api_url.rstrip("/")
    params = {"mode": mode, "limit": max(1, min(limit, 200))}
    async with _make_client() as client:
        resp = await client.get(
            f"{base}/api/rooms/{room_id}/ai",
            params=params,
            headers=_headers(link, member_link),
        )
        resp.raise_for_status()
        return resp.json()


async def read_subject(
    link: EcosystemBridgeLink,
    member_link: MemberBridgeLink | None,
    room_id: str,
    subject_id: str,
) -> dict[str, Any]:
    base = link.bridge_api_url.rstrip("/")
    async with _make_client() as client:
        resp = await client.get(
            f"{base}/api/rooms/{room_id}/subjects/{subject_id}",
            headers=_headers(link, member_link),
        )
        resp.raise_for_status()
        return resp.json()


async def list_room_agreements(
    link: EcosystemBridgeLink,
    member_link: MemberBridgeLink | None,
    room_id: str,
) -> list[dict[str, Any]]:
    base = link.bridge_api_url.rstrip("/")
    async with _make_client() as client:
        resp = await client.get(
            f"{base}/api/rooms/{room_id}/agreements",
            headers=_headers(link, member_link),
        )
        resp.raise_for_status()
        data = resp.json()
    if isinstance(data, dict):
        return list(data.get("agreements") or data.get("items") or [])
    return list(data) if isinstance(data, list) else []


async def post_to_room(
    link: EcosystemBridgeLink,
    member_link: MemberBridgeLink | None,
    *,
    room_id: str,
    content: str,
    thread_id: str | None = None,
    title: str | None = None,
    open_sealed: bool = False,
) -> dict[str, Any]:
    """Post an approved message to a Bridge room. Hard-blocks `openSealed` on AI/MCP paths."""
    if open_sealed:
        raise ValueError("openSealed is forbidden on AI/MCP bridge posts; sealed prompts require direct human action.")
    base = link.bridge_api_url.rstrip("/")
    payload: dict[str, Any] = {
        "content": content,
        "openSealed": False,
    }
    if thread_id:
        payload["thread_id"] = thread_id
    if title:
        payload["title"] = title
    async with _make_client() as client:
        resp = await client.post(
            f"{base}/api/rooms/{room_id}/messages",
            json=payload,
            headers=_headers(link, member_link),
        )
        resp.raise_for_status()
        return resp.json()


async def share_file(
    link: EcosystemBridgeLink,
    member_link: MemberBridgeLink | None,
    *,
    room_id: str,
    filename: str,
    content: str,
    folder: str = DEFAULT_DRAFT_FOLDER,
    base_version_id: str | None = None,
) -> dict[str, Any]:
    """Share a watermarked working-draft file into a Bridge room."""
    base = link.bridge_api_url.rstrip("/")
    payload: dict[str, Any] = {
        "room_id": room_id,
        "filename": filename,
        "content": ensure_working_draft_watermark(content),
        "folder": folder or DEFAULT_DRAFT_FOLDER,
    }
    if base_version_id:
        payload["base_version_id"] = base_version_id
    async with _make_client() as client:
        resp = await client.post(
            f"{base}/api/rooms/file",
            json=payload,
            headers=_headers(link, member_link),
        )
        resp.raise_for_status()
        return resp.json()
