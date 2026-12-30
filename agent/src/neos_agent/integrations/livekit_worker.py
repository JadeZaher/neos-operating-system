"""LiveKit Cloud + Deepgram STT worker for live NEOS governance meetings.

Runs as a standalone Railway worker service:
    python -m neos_agent.integrations.livekit_worker start

Flow:
1. Joins a LiveKit room (created via POST /api/v1/meet/events/:id/join).
2. Subscribes to each participant's isolated audio track (identity = neos_user_id).
3. Streams audio to Deepgram STT to produce speaker-attributed final segments.
4. Persists segments via neos-api (respecting the meeting's transcript_enabled toggle).
5. Extracts candidate NEOS governance actions (ACT proposals/advice/consent/agreements
   and Shares & Needs) via LiteLLM, posts them to neos-api's tiered draft endpoint
   (auto-logging Tier 1 advice via neos-mcp; staging Tier 2 actions as pending drafts),
   and broadcasts live transcript + action cards back over LiveKit's DataChannel.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_EXTRACTION_SYSTEM_PROMPT = """You are the NEOS Governance Meeting Listener.
Given a speaker-attributed utterance from a live governance meeting and the meeting context
(ecosystem_id, linked_record_kind, linked_record_id), decide whether the speaker is
explicitly expressing a concrete NEOS governance action.

Return STRICT JSON ONLY: {"actions": [...]} (empty list if normal conversation).

Allowed mcp_tool_name values:
- Tier 1 (auto-log non-destructive advice):
  - "record_proposal_advice": {"proposal_id": str, "advice_text": str}
- Tier 2 (staged for 1-tap speaker confirmation):
  - "create_proposal": {"ecosystem_id": str, "title": str, "type": str, "proposed_change": str}
  - "submit_proposal_consent": {"proposal_id": str, "position": "consent"|"stand_aside"|"objection", "objection_text": str|null}
  - "transition_proposal": {"proposal_id": str, "status": str, "note": str}
  - "create_agreement": {"ecosystem_id": str, "title": str, "type": str, "text": str}
  - "attest_agreement_consent": {"agreement_id": str, "attestation": str}
  - "transition_agreement": {"agreement_id": str, "status": str, "evidence": str}
  - "create_governance_health_audit": {"ecosystem_id": str, "audit_scope": str, "findings": str, "overall_health": "healthy"|"attention_needed"|"at_risk"}
  - "create_domain": {"ecosystem_id": str, "name": str, "purpose": str}
  - "update_domain": {"domain_id": str, "purpose": str|null, "status": "active"|"paused"|"archived"|null}
  - "update_ecosystem_settings": {"ecosystem_id": str, "description": str|null, "mission": str|null, "tagline": str|null}
  - "list_node_admin_audit": {"limit": int}
  - "node_operator_inspect_resource": {"resource_type": str, "resource_id": str}
  - "join_ecosystem": {"ecosystem_id": str}
  - "post_share_need": {"domain": str, "type": "share"|"need", "title": str, "description": str}
  - "respond_to_share_need": {"post": str, "message": str}

Each item in "actions" must have:
{"mcp_tool_name": str, "mcp_arguments": dict, "summary": str}

Be conservative: only emit an action when the speaker clearly states an advice point,
proposal, consent position, objection, agreement change, or share/need offer/request.
"""


def _api_base() -> str:
    return os.environ.get("NEOS_API_INTERNAL_URL", "http://localhost:8000").rstrip("/")


def _worker_headers() -> dict[str, str]:
    secret = os.environ.get("NEOS_MEET_WORKER_SECRET", "").strip()
    return {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}


async def persist_segment(
    client: httpx.AsyncClient,
    session_id: str,
    speaker: dict[str, Any],
    text: str,
    started_ms: int | None = None,
    ended_ms: int | None = None,
) -> dict[str, Any] | None:
    resp = await client.post(
        f"{_api_base()}/api/v1/meet/internal/sessions/{session_id}/segments",
        headers=_worker_headers(),
        json={
            "user_id": speaker.get("neos_user_id"),
            "member_id": speaker.get("member_id"),
            "speaker_name": speaker.get("speaker_name", "Participant"),
            "text": text,
            "started_ms": started_ms,
            "ended_ms": ended_ms,
        },
    )
    if resp.status_code in (200, 201):
        return resp.json()
    logger.warning("Failed persisting segment (%s): %s", resp.status_code, resp.text)
    return None


async def stage_action_draft(
    client: httpx.AsyncClient,
    session_id: str,
    target_user_id: str,
    action: dict[str, Any],
    source_segment_ids: list[str],
) -> dict[str, Any] | None:
    """Dispatch an extracted governance action via NEOS's audited A2A JSON-RPC endpoint."""
    import uuid

    task_id = str(uuid.uuid4())
    resp = await client.post(
        f"{_api_base()}/api/v1/meet/a2a",
        headers=_worker_headers(),
        json={
            "jsonrpc": "2.0",
            "id": task_id,
            "method": "tasks/send",
            "params": {
                "task_id": task_id,
                "meeting_session_id": session_id,
                "target_user_id": target_user_id,
                "mcp_tool_name": action["mcp_tool_name"],
                "mcp_arguments": action.get("mcp_arguments") or {},
                "summary": action.get("summary") or action["mcp_tool_name"],
                "source_segment_ids": source_segment_ids,
            },
        },
    )
    if resp.status_code in (200, 201):
        body = resp.json()
        return (body.get("result") or {}).get("draft")
    logger.warning("Failed A2A draft dispatch (%s): %s", resp.status_code, resp.text)
    return None


async def extract_governance_actions(
    speaker: dict[str, Any],
    text: str,
    recent_context: list[str],
) -> list[dict[str, Any]]:
    """OpenRouter / LiteLLM fallback for natural-language governance intent extraction."""
    import re
    import litellm

    api_key = ""
    model = ""
    base_url = "https://openrouter.ai/api/v1"
    provider = "openrouter"
    timeout_sec = 6.0

    try:
        from neos_agent.config import get_settings

        s = get_settings()
        api_key = s.AI_API_KEY or ""
        model = s.AI_DECISION_MODEL or s.AI_MODEL or ""
        base_url = s.AI_BASE_URL or base_url
        provider = (s.AI_PROVIDER or "openrouter").lower()
        timeout_sec = float(s.AI_DECISION_TIMEOUT_SECONDS or 6.0)
    except Exception:
        api_key = os.environ.get("AI_API_KEY") or os.environ.get("OPENROUTER_KEY") or os.environ.get("ANTHROPIC_API_KEY") or ""
        model = os.environ.get("AI_DECISION_MODEL") or os.environ.get("AI_MODEL") or "openrouter/qwen/qwen3-30b-a3b-instruct-2507"
        base_url = os.environ.get("AI_BASE_URL") or base_url
        provider = (os.environ.get("AI_PROVIDER") or "openrouter").lower()

    if not api_key:
        return []

    if provider == "openrouter" and model and not model.startswith("openrouter/"):
        model = f"openrouter/{model}"
    use_openrouter = provider == "openrouter" or model.startswith("openrouter/")

    user_prompt = json.dumps(
        {
            "ecosystem_id": speaker.get("ecosystem_id"),
            "linked_record_kind": speaker.get("linked_record_kind"),
            "linked_record_id": speaker.get("linked_record_id"),
            "speaker_name": speaker.get("speaker_name"),
            "recent_transcript": recent_context[-6:],
            "utterance": text,
        }
    )

    try:
        litellm.drop_params = True
        kwargs: dict[str, Any] = {
            "model": model,
            "api_key": api_key,
            "messages": [
                {"role": "system", "content": _EXTRACTION_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "timeout": timeout_sec,
            "num_retries": 0,
            "max_retries": 0,
        }
        if use_openrouter:
            kwargs["api_base"] = base_url.rstrip("/")
            kwargs["extra_headers"] = {
                "HTTP-Referer": "https://neos.primusneo.com",
                "X-Title": "NEOS Live Governance Agent",
            }
        async with asyncio.timeout(timeout_sec + 1.0):
            resp = await litellm.acompletion(**kwargs)
        raw = (resp.choices[0].message.content or "{}").strip()
        # Strip <think>...</think> blocks and markdown code fences (common on Qwen3 / OpenRouter)
        raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
        parsed = json.loads(raw)
        actions = parsed.get("actions")
        return actions if isinstance(actions, list) else []
    except Exception:
        logger.exception("Governance intent extraction failed")
        return []


async def handle_final_utterance(
    *,
    room: Any,
    http_client: httpx.AsyncClient,
    speaker: dict[str, Any],
    text: str,
    recent_context: list[str],
    started_ms: int | None = None,
    ended_ms: int | None = None,
) -> None:
    """Persist transcript turn, extract tiered MCP actions, and broadcast over LiveKit DataChannel."""
    session_id = speaker.get("meeting_session_id")
    user_id = speaker.get("neos_user_id")
    if not session_id or not user_id:
        return

    seg_resp = await persist_segment(http_client, session_id, speaker, text, started_ms, ended_ms)
    seg_id = seg_resp.get("segment", {}).get("id") if isinstance(seg_resp, dict) else None

    # Broadcast live transcript line to room UI
    await room.local_participant.publish_data(
        json.dumps(
            {
                "type": "transcript_segment",
                "segment_id": seg_id,
                "user_id": user_id,
                "speaker_name": speaker.get("speaker_name"),
                "text": text,
            }
        ).encode("utf-8"),
        reliable=True,
    )

    recent_context.append(f"{speaker.get('speaker_name')}: {text}")
    actions = await extract_governance_actions(speaker, text, recent_context)
    for action in actions:
        if not isinstance(action, dict) or not action.get("mcp_tool_name"):
            continue
        draft = await stage_action_draft(
            http_client,
            session_id=session_id,
            target_user_id=user_id,
            action=action,
            source_segment_ids=[seg_id] if seg_id else [],
        )
        if draft:
            await room.local_participant.publish_data(
                json.dumps({"type": "meeting_action_draft", "draft": draft}).encode("utf-8"),
                reliable=True,
            )


async def entrypoint(ctx: Any) -> None:
    """LiveKit Agents entrypoint: subscribe to per-speaker audio tracks with Deepgram STT."""
    from livekit import rtc
    from livekit.agents import AutoSubscribe, stt
    from livekit.plugins import deepgram

    await ctx.connect(auto_subscribe=AutoSubscribe.AUDIO_ONLY)
    dg_stt = deepgram.STT(
        api_key=os.environ["DEEPGRAM_API_KEY"],
        model="nova-2-general",
        interim_results=False,
        smart_format=True,
    )
    http_client = httpx.AsyncClient(timeout=15.0)
    recent_context: list[str] = []
    tasks: set[asyncio.Task] = set()

    async def _process_track(track: rtc.Track, participant: rtc.RemoteParticipant) -> None:
        meta = json.loads(participant.metadata or "{}")
        speaker = {
            "neos_user_id": meta.get("neos_user_id", participant.identity),
            "member_id": meta.get("member_id"),
            "ecosystem_id": meta.get("ecosystem_id"),
            "meeting_session_id": meta.get("meeting_session_id"),
            "linked_record_kind": meta.get("linked_record_kind"),
            "linked_record_id": meta.get("linked_record_id"),
            "speaker_name": participant.name or participant.identity,
        }
        audio_stream = rtc.AudioStream(track)
        stt_stream = dg_stt.stream()

        async def _feed_audio() -> None:
            async for event in audio_stream:
                stt_stream.push_frame(event.frame)
            stt_stream.end_input()

        async def _consume_stt() -> None:
            async for ev in stt_stream:
                if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT and ev.alternatives:
                    transcript = ev.alternatives[0].text.strip()
                    if transcript:
                        await handle_final_utterance(
                            room=ctx.room,
                            http_client=http_client,
                            speaker=speaker,
                            text=transcript,
                            recent_context=recent_context,
                        )

        await asyncio.gather(_feed_audio(), _consume_stt())

    @ctx.room.on("track_subscribed")
    def on_track_subscribed(
        track: rtc.Track,
        publication: rtc.RemoteTrackPublication,
        participant: rtc.RemoteParticipant,
    ) -> None:
        if track.kind != rtc.TrackKind.KIND_AUDIO:
            return
        task = asyncio.create_task(_process_track(track, participant))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    try:
        await asyncio.Future()
    finally:
        for t in list(tasks):
            t.cancel()
        await http_client.aclose()


def main() -> None:
    from livekit.agents import WorkerOptions, cli

    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))


if __name__ == "__main__":
    main()
