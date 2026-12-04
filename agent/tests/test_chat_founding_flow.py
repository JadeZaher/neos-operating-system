"""Founding flow through the chat SSE seam: create an ecosystem, then draft its core agreement in the same turn."""
import json

from sqlalchemy import select

from neos_agent.db.models import Agreement, Ecosystem
from tests.test_g_agent_assistant import _chat, _model_turn, env  # noqa: F401

_ECOSYSTEM = {"name": "Riverbank Stewards", "description": "Environmental stewardship"}
_AGREEMENT = {"ecosystem": "Riverbank Stewards", "title": "Core stewardship agreement", "type": "ecosystem",
              "domain": "Core governance", "text": "We care for the river together."}


async def test_founder_drafts_core_agreement_in_new_ecosystem_and_cannot_found_a_second_one(env):
    events, _, _ = await _chat(env, "ben", "Create an ecosystem with a core agreement for environmental stewardship", [
        _model_turn(calls=(("create_ecosystem", _ECOSYSTEM),)),
        _model_turn(calls=(("create_agreement_draft", _AGREEMENT),)),
        _model_turn(calls=(("create_ecosystem", {**_ECOSYSTEM, "name": "Riverbank Stewards 2"}),)),
        _model_turn("Riverbank Stewards is founded with a draft core agreement."),
    ])
    founded, agreement_result, retry_result = [json.loads(data) for kind, data in events if kind == "tool_result"]
    assert founded["success"], founded
    assert agreement_result["success"], agreement_result
    assert not retry_result["success"] and "already founded" in retry_result["error"]
    async with env.db() as db:
        ecosystems = (await db.scalars(select(Ecosystem).where(Ecosystem.name.like("Riverbank%")))).all()
        assert [eco.name for eco in ecosystems] == ["Riverbank Stewards"]
        agreement = (await db.scalars(select(Agreement).where(Agreement.title == _AGREEMENT["title"]))).one()
        assert agreement.ecosystem_id == ecosystems[0].id and agreement.status == "draft"
