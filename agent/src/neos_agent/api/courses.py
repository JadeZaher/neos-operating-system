"""JSON API blueprint for course management.

Blueprint: courses_api_bp, url_prefix="/api/v1/courses"

Manages learning courses scoped to ecosystems.
Returns JSON responses only.
"""

from __future__ import annotations

import logging
import re
import uuid
import datetime as _dt
from typing import Optional

from pydantic import BaseModel, ValidationError
from sanic import Blueprint, json
from sanic.request import Request
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from neos_agent.db.course_models import Course, Quiz
from neos_agent.db.models import Domain, Member
from neos_agent.api.errors import ApiError
from neos_agent.api.guards import caller_in, caller_user_id
from neos_agent.api.helpers import get_ecosystem_ids, parse_pagination, require_auth
from neos_agent.api.policy import can_manage_onboarding
from neos_agent.api.quizzes import quiz_steward_or_error

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Local Pydantic schemas
# ---------------------------------------------------------------------------


class CourseListItem(BaseModel):
    id: uuid.UUID
    ecosystem_id: uuid.UUID
    domain_id: Optional[uuid.UUID] = None
    title: str
    description: Optional[str] = None
    is_onboarding_required: bool
    sort_order: int
    created_at: _dt.datetime
    updated_at: _dt.datetime


class QuizSummary(BaseModel):
    id: uuid.UUID
    title: str
    mode: str
    is_published: bool
    visibility: str


class CourseDetail(CourseListItem):
    created_by: Optional[uuid.UUID] = None
    quizzes: list[QuizSummary] = []


class CourseCreateRequest(BaseModel):
    ecosystem_id: uuid.UUID
    domain_id: Optional[uuid.UUID] = None
    title: str
    description: Optional[str] = None
    created_by: Optional[uuid.UUID] = None
    is_onboarding_required: bool = False
    sort_order: int = 0


class CourseUpdateRequest(BaseModel):
    domain_id: Optional[uuid.UUID] = None
    title: Optional[str] = None
    description: Optional[str] = None
    is_onboarding_required: Optional[bool] = None
    sort_order: Optional[int] = None


# ---------------------------------------------------------------------------
# Blueprint
# ---------------------------------------------------------------------------

courses_api_bp = Blueprint("courses_api", url_prefix="/api/v1/courses")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------



def _escape_like(value: str) -> str:
    return re.sub(r"([%_\\])", r"\\\1", value)


def _course_to_list_item(c: Course) -> dict:
    return CourseListItem(
        id=c.id,
        ecosystem_id=c.ecosystem_id,
        domain_id=c.domain_id,
        title=c.title,
        description=c.description,
        is_onboarding_required=c.is_onboarding_required,
        sort_order=c.sort_order,
        created_at=c.created_at,
        updated_at=c.updated_at,
    ).model_dump(mode="json")


def _quiz_summary(q: Quiz) -> dict:
    return QuizSummary(
        id=q.id,
        title=q.title,
        mode=q.mode,
        is_published=q.is_published,
        visibility=q.visibility,
    ).model_dump(mode="json")


def _course_to_detail(c: Course, *, include_unpublished: bool = False) -> dict:
    quizzes = c.quizzes or []
    visible_quizzes = quizzes if include_unpublished else [q for q in quizzes if q.is_published]
    return CourseDetail(
        id=c.id,
        ecosystem_id=c.ecosystem_id,
        domain_id=c.domain_id,
        title=c.title,
        description=c.description,
        is_onboarding_required=c.is_onboarding_required,
        sort_order=c.sort_order,
        created_at=c.created_at,
        updated_at=c.updated_at,
        created_by=c.created_by,
        quizzes=[_quiz_summary(q) for q in visible_quizzes],
    ).model_dump(mode="json")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@courses_api_bp.get("/")
async def list_courses(request: Request):
    """GET /api/v1/courses -- Paginated list of courses scoped to caller's ecosystems.

    Query params: ecosystem_id, q (search title), page (default 1), per_page (default 25, max 100).
    """
    member, err = require_auth(request)
    if err:
        return err

    page_request = parse_pagination(request)

    eco_filter: uuid.UUID | None = None
    eco_id_str = request.args.get("ecosystem_id")
    if eco_id_str:
        try:
            eco_filter = uuid.UUID(eco_id_str)
        except ValueError:
            return json({"error": "Invalid ecosystem_id"}, status=400)

    has_explicit_eco_list = bool(request.args.get("ecosystem_ids"))
    selected_ids = get_ecosystem_ids(request)

    async with request.app.ctx.db() as session:
        memberships = (
            await session.scalars(
                select(Member).where(
                    Member.user_id == caller_user_id(request),
                    Member.current_status.in_(("active", "pending_consent")),
                )
            )
        ).all()
        readable_ids = [m.ecosystem_id for m in memberships]
        readable_set = set(readable_ids)
        if eco_filter is not None:
            if has_explicit_eco_list:
                allowed_ids = [eco_filter] if (eco_filter in readable_set and eco_filter in set(selected_ids)) else []
            else:
                allowed_ids = [eco_filter] if eco_filter in readable_set else []
        elif has_explicit_eco_list or selected_ids:
            selected_set = set(selected_ids)
            allowed_ids = [eid for eid in readable_ids if eid in selected_set]
        else:
            allowed_ids = readable_ids

        if not allowed_ids:
            return json({
                "items": [],
                "total": 0,
                "page": page_request.page,
                "per_page": page_request.per_page,
            })

        stmt = (
            select(Course)
            .where(Course.ecosystem_id.in_(allowed_ids))
            .order_by(Course.sort_order.asc(), Course.created_at.desc())
        )

        search = request.args.get("q")
        if search:
            pattern = f"%{_escape_like(search)}%"
            stmt = stmt.where(Course.title.ilike(pattern))

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = await session.scalar(count_stmt) or 0

        stmt = stmt.offset(page_request.offset).limit(page_request.per_page)
        result = await session.execute(stmt)
        courses = result.scalars().all()

    return json({
        "items": [_course_to_list_item(c) for c in courses],
        "total": total,
        "page": page_request.page,
        "per_page": page_request.per_page,
    })


@courses_api_bp.get("/<course_id:str>")
async def get_course(request: Request, course_id: str):
    """GET /api/v1/courses/:id -- Course detail with quizzes."""
    member, err = require_auth(request)
    if err:
        return err

    try:
        cid = uuid.UUID(course_id)
    except ValueError:
        return json({"error": "Invalid course ID"}, status=400)

    async with request.app.ctx.db() as session:
        result = await session.execute(
            select(Course)
            .where(Course.id == cid)
            .options(selectinload(Course.quizzes))
        )
        course = result.scalar_one_or_none()
        if course is None:
            return json({"error": "Course not found"}, status=404)

        row = await caller_in(session, request, course.ecosystem_id)
        editable = can_manage_onboarding(row, course.ecosystem_id)
        if not editable and (row is None or row.current_status not in {"active", "pending_consent"}):
            raise ApiError(404, "Course not found")

    return json(_course_to_detail(course, include_unpublished=editable))


@courses_api_bp.post("/")
async def create_course(request: Request):
    """POST /api/v1/courses -- Create a new course."""
    member, err = require_auth(request)
    if err:
        return err

    raw_body = request.json if request.json is not None else {}
    if not isinstance(raw_body, dict):
        return json({"error": "Invalid course request"}, status=400)
    try:
        body = CourseCreateRequest.model_validate(raw_body)
    except ValidationError:
        return json({"error": "Invalid course request"}, status=400)

    async with request.app.ctx.db() as session:
        author = await quiz_steward_or_error(session, request, body.ecosystem_id, creating=True)
        if body.domain_id is not None:
            domain_ecosystem = await session.scalar(select(Domain.ecosystem_id).where(Domain.id == body.domain_id))
            if domain_ecosystem is None or domain_ecosystem != body.ecosystem_id:
                raise ApiError(400, "Choose a domain of the course's ecosystem", {"field": "domain_id"})

        course = Course(
            id=uuid.uuid4(),
            ecosystem_id=body.ecosystem_id,
            domain_id=body.domain_id,
            title=body.title,
            description=body.description,
            created_by=author.id if isinstance(author, Member) else None,
            is_onboarding_required=body.is_onboarding_required,
            sort_order=body.sort_order,
        )
        session.add(course)
        await session.commit()
        await session.refresh(course)

    return json(_course_to_list_item(course), status=201)


@courses_api_bp.put("/<course_id:str>")
async def update_course(request: Request, course_id: str):
    """PUT /api/v1/courses/:id -- Update an existing course."""
    member, err = require_auth(request)
    if err:
        return err

    try:
        cid = uuid.UUID(course_id)
    except ValueError:
        return json({"error": "Invalid course ID"}, status=400)

    raw_body = request.json if request.json is not None else {}
    if not isinstance(raw_body, dict):
        return json({"error": "Invalid course request"}, status=400)
    try:
        body = CourseUpdateRequest.model_validate(raw_body)
    except ValidationError:
        return json({"error": "Invalid course request"}, status=400)

    async with request.app.ctx.db() as session:
        result = await session.execute(select(Course).where(Course.id == cid).with_for_update())
        course = result.scalar_one_or_none()

        if course is None:
            return json({"error": "Course not found"}, status=404)

        await quiz_steward_or_error(session, request, course.ecosystem_id)
        if "domain_id" in body.model_fields_set:
            if body.domain_id is not None:
                domain_ecosystem = await session.scalar(select(Domain.ecosystem_id).where(Domain.id == body.domain_id))
                if domain_ecosystem is None or domain_ecosystem != course.ecosystem_id:
                    raise ApiError(400, "Choose a domain of the course's ecosystem", {"field": "domain_id"})
            course.domain_id = body.domain_id
        if body.title is not None:
            course.title = body.title
        if "description" in body.model_fields_set:
            course.description = body.description
        if body.is_onboarding_required is not None:
            course.is_onboarding_required = body.is_onboarding_required
        if body.sort_order is not None:
            course.sort_order = body.sort_order

        await session.commit()
        await session.refresh(course)

    return json(_course_to_list_item(course))
