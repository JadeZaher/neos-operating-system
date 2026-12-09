"""Next-steps queue tests for pending-member entry quizzes, broken gates, and assigned quizzes."""

from __future__ import annotations

import datetime as dt
import uuid

from neos_agent.db.course_models import Quiz, QuizResult
from neos_agent.db.models import QuizAssignment
from tests.test_onboarding_flows import (  # noqa: F401 — world is the shared fixture
    GATE_AGREEMENT,
    OASIS,
    OASIS_QUIZ,
    OMNI_QUIZ,
    OMNIONE,
    PEOPLE,
    call,
    queue_actions,
    world,
)


async def test_pending_newcomer_sees_both_agreement_consent_and_required_entry_quiz(world):
    """When an ecosystem configures both an agreement and an entry quiz, both show in the queue."""
    items = await queue_actions(world, "nia")
    assert items == [
        ("consent_to_join", "Consent to Universal Agreement Field"),
        ("take_entry_quiz", "Take Community Onboarding"),
    ]


async def test_unavailable_entry_quiz_alerts_steward_without_offering_confirm_membership(world):
    """Unpublished entry quiz blocks automatic activation, notifies the steward to repair, and hides confirm."""
    async with world.db() as session:
        quiz = await session.get(Quiz, OMNI_QUIZ)
        quiz.is_published = False
        await session.commit()

    # Clear the agreement consent for nia so only the broken entry quiz gate stands in the way.
    consented = await call(
        world,
        "post",
        "nia",
        f"/api/v1/agreements/{GATE_AGREEMENT}/consent",
        json={"attestation": "I consent to the Universal Agreement Field"},
    )
    assert consented.status == 201, consented.text

    nia_items = await queue_actions(world, "nia")
    assert nia_items == [("entry_quiz_unavailable", "Entry quiz unavailable: Community Onboarding")]

    steward_resp = await call(world, "get", "sam", "/api/v1/me/next-steps")
    assert steward_resp.status == 200, steward_resp.text
    steward_newcomer = [item for item in steward_resp.json["items"] if item["kind"] == "newcomer"]
    assert [(item["action"], item["title"], item["link"]) for item in steward_newcomer] == [
        ("repair_entry_quiz", "Repair entry quiz: Community Onboarding", "/quiz/manage"),
    ]


async def test_assigned_quiz_surfaces_for_active_member_and_clears_when_completed(world):
    """Steward-assigned non-entry quizzes surface with due dates and clear on verified completion."""
    due = dt.date.today() + dt.timedelta(days=5)
    async with world.db() as session:
        session.add(
            QuizAssignment(
                id=uuid.uuid4(),
                quiz_id=OASIS_QUIZ,
                member_id=PEOPLE["kit"].member_id(OASIS),
                ecosystem_id=OASIS,
                assigned_by=PEOPLE["bea"].member_id(OASIS),
                due_date=due,
                status="assigned",
            )
        )
        await session.commit()

    kit_resp = await call(world, "get", "kit", "/api/v1/me/next-steps")
    assert kit_resp.status == 200, kit_resp.text
    assigned = [item for item in kit_resp.json["items"] if item["action"] == "take_assigned_quiz"]
    assert len(assigned) == 1
    assert assigned[0]["title"] == "Complete Oasis basics"
    assert assigned[0]["due"] == due.isoformat()
    assert f"/quiz/take/{OASIS_QUIZ}" in assigned[0]["link"]

    # Recording a verified passing result clears the assigned quiz from the queue.
    async with world.db() as session:
        session.add(
            QuizResult(
                id=uuid.uuid4(),
                quiz_id=OASIS_QUIZ,
                member_id=PEOPLE["kit"].member_id(OASIS),
                score=100,
                is_passed=True,
                completion_verified=True,
                survey_results={"q1": "consent"},
            )
        )
        await session.commit()

    after_resp = await call(world, "get", "kit", "/api/v1/me/next-steps")
    assert after_resp.status == 200
    assert [item for item in after_resp.json["items"] if item["action"] == "take_assigned_quiz"] == []
