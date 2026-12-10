"""AST regression gate and behavioral tests ensuring caught exceptions are logged without raw details."""

from __future__ import annotations

import ast
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "neos_agent"
LOG_METHODS = {"debug", "info", "warning", "error", "critical", "exception", "log"}
SAFE_EXC_ATTRS = {"status_code", "attempts", "code", "errno"}
RESPONSE_BODY_ATTRS = {"text", "content", "body"}


def _is_safe_type_name(node: ast.AST, exc_name: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "__name__"
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "type"
        and len(node.value.args) == 1
        and isinstance(node.value.args[0], ast.Name)
        and node.value.args[0].id == exc_name
    )


def _uses_raw_exc(node: ast.AST, exc_name: str) -> bool:
    if _is_safe_type_name(node, exc_name):
        return False
    if isinstance(node, ast.Name) and node.id == exc_name:
        return True
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in ("str", "repr") and any(
            isinstance(arg, ast.Name) and arg.id == exc_name for arg in node.args
        ):
            return True
    if isinstance(node, ast.Attribute):
        # Allow only known scalar metadata attributes (e.g. error.status_code);
        # otherwise inspect node.value so str(exc).strip(), exc.__str__(),
        # exc.with_traceback(...), exc.response.text, and type(exc).__doc__ fail.
        if (
            isinstance(node.value, ast.Name)
            and node.value.id == exc_name
            and node.attr in SAFE_EXC_ATTRS
        ):
            return False
        return _uses_raw_exc(node.value, exc_name)
    if isinstance(node, ast.JoinedStr):
        return any(
            _uses_raw_exc(value.value, exc_name)
            for value in node.values
            if isinstance(value, ast.FormattedValue)
        )
    for child in ast.iter_child_nodes(node):
        if _uses_raw_exc(child, exc_name):
            return True
    return False


def _is_log_or_print_call(call: ast.Call) -> bool:
    if isinstance(call.func, ast.Name) and call.func.id == "print":
        return True
    if isinstance(call.func, ast.Attribute) and call.func.attr in LOG_METHODS:
        target = call.func.value
        if isinstance(target, ast.Name) and "log" in target.id.lower():
            return True
        if isinstance(target, ast.Attribute) and "log" in target.attr.lower():
            return True
    return False


def _scan_source(source: str, filename: str) -> list[str]:
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.name:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and _is_log_or_print_call(sub):
                    for arg in [*sub.args, *(kw.value for kw in sub.keywords)]:
                        if _uses_raw_exc(arg, node.name):
                            violations.append(f"{filename}:{sub.lineno}: {ast.unparse(sub)}")
    return violations


def _uses_raw_response_body(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr in RESPONSE_BODY_ATTRS:
            base = sub.value
            base_name = (
                base.id
                if isinstance(base, ast.Name)
                else base.attr
                if isinstance(base, ast.Attribute)
                else ""
            )
            if "resp" in base_name.lower():
                return True
    return False


def _scan_response_body_logs(source: str, filename: str) -> list[str]:
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []
    for sub in ast.walk(tree):
        if isinstance(sub, ast.Call) and _is_log_or_print_call(sub):
            for arg in [*sub.args, *(kw.value for kw in sub.keywords)]:
                if _uses_raw_response_body(arg):
                    violations.append(f"{filename}:{sub.lineno}: {ast.unparse(sub)}")
    return violations


def test_no_raw_exception_logging_across_neos_agent():
    violations: list[str] = []
    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        rel = str(py_file.relative_to(SRC_ROOT))
        violations.extend(_scan_source(py_file.read_text(encoding="utf-8"), rel))
    assert violations == [], "Raw exception variables logged:\n" + "\n".join(violations)


def test_no_raw_response_body_logged_in_neos_agent():
    violations: list[str] = []
    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        rel = str(py_file.relative_to(SRC_ROOT))
        violations.extend(_scan_response_body_logs(py_file.read_text(encoding="utf-8"), rel))
    assert violations == [], "Raw HTTP response bodies logged:\n" + "\n".join(violations)


def test_response_body_log_gate_catches_token_resp_text():
    sample = """
logger.error("bad1: %s", token_resp.text)
logger.warning(f"bad2: {resp.content}")
print(response.body)
logger.error("ok: %s", token_resp.status_code)
"""
    hits = _scan_response_body_logs(sample, "synthetic_resp.py")
    assert len(hits) == 3
    assert any("token_resp.text" in hit for hit in hits)
    assert any("resp.content" in hit for hit in hits)
    assert any("response.body" in hit for hit in hits)
    assert not any("status_code" in hit for hit in hits)


def test_log_redaction_gate_catches_raw_str_repr_and_fstring():
    bad = """
try:
    work()
except Exception as exc:
    logger.error("bad1: %s", exc)
    logger.warning("bad2: %s", str(exc))
    logger.info(f"bad3: {exc}")
    logger.error("bad4: %s", str(exc).strip())
    logger.error("bad5: %s", exc.__str__())
    logger.error("bad6: %s", exc.with_traceback(None))
    logger.error("bad7: %s", type(exc).__doc__)
    print(f"bad8: {exc}")
    app.logger.error("bad9: %s", exc)
    logger.error("ok1: %s", type(exc).__name__)
    logger.warning("ok2: %s", exc.status_code)
    logger.log(logging.WARNING, f"ok3: {exc.status_code}")
"""
    hits = _scan_source(bad, "synthetic.py")
    assert len(hits) == 9
    for idx in range(1, 10):
        assert any(f"bad{idx}" in hit for hit in hits), f"missed bad{idx} in {hits}"
    assert not any("ok" in hit for hit in hits), f"unexpected false positive in {hits}"


@pytest.mark.asyncio
async def test_compliance_ai_summary_logs_only_exception_type(caplog):
    from neos_agent.api.compliance import _ai_summary

    with caplog.at_level(logging.ERROR, logger="neos_agent.api.compliance"):
        with patch(
            "neos_agent.api.compliance.acompletion",
            new=AsyncMock(side_effect=RuntimeError("secret_api_key_sk_live_999")),
        ):
            summary, issues = await _ai_summary("facts")

    assert (summary, issues) == (None, None)
    assert "RuntimeError" in caplog.text
    assert "secret_api_key_sk_live_999" not in caplog.text


def test_oauth_verify_id_token_logs_only_exception_type(caplog):
    import jwt
    from neos_agent.api.oauth import verify_azoa_id_token

    fake_key = SimpleNamespace(key_id="kid-1", key="pubkey")
    with caplog.at_level(logging.WARNING, logger="neos_agent.api.oauth"):
        with (
            patch.object(jwt, "get_unverified_header", return_value={"alg": "ES256", "kid": "kid-1"}),
            patch.object(jwt.PyJWKSet, "from_dict", return_value=SimpleNamespace(keys=[fake_key])),
            patch.object(jwt, "decode", side_effect=ValueError("secret_jwt_payload_xyz")),
        ):
            claims = verify_azoa_id_token(
                "header.payload.sig",
                {"keys": []},
                expected_issuer="https://issuer.example",
                expected_audience="client-1",
                expected_nonce="nonce-1",
            )

    assert claims is None
    assert "ValueError" in caplog.text
    assert "secret_jwt_payload_xyz" not in caplog.text


class _MockAsyncHttpClient:
    def __init__(self, response: httpx.Response):
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, *args, **kwargs):
        return self.response


@pytest.mark.asyncio
async def test_oauth_token_exchange_redacts_json_error_description(caplog):
    from neos_agent.api.oauth import (
        _exchange_azoa_code,
        _exchange_google_code,
        _exchange_linkedin_code,
    )

    settings = SimpleNamespace(
        OAUTH_REDIRECT_BASE="https://neos.example",
        GOOGLE_CLIENT_ID="g-id",
        GOOGLE_CLIENT_SECRET="g-secret",
        LINKEDIN_CLIENT_ID="li-id",
        LINKEDIN_CLIENT_SECRET="li-secret",
        AZOA_OIDC_ISSUER="https://azoa.example",
        AZOA_OIDC_CLIENT_ID="azoa-id",
        AZOA_OIDC_CLIENT_SECRET="azoa-secret",
    )
    resp = httpx.Response(
        400,
        json={
            "error": "invalid_grant",
            "error_description": "SENSITIVE_OAUTH_SECRET_999",
        },
    )

    with caplog.at_level(logging.ERROR, logger="neos_agent.api.oauth"):
        with patch("neos_agent.api.oauth.httpx.AsyncClient", return_value=_MockAsyncHttpClient(resp)):
            caplog.clear()
            assert await _exchange_google_code("code-1", settings, code_verifier="v") is None
            assert "status=400" in caplog.text and "invalid_grant" in caplog.text
            assert "SENSITIVE_OAUTH_SECRET_999" not in caplog.text

            caplog.clear()
            assert await _exchange_linkedin_code("code-2", settings, code_verifier="v") is None
            assert "status=400" in caplog.text and "invalid_grant" in caplog.text
            assert "SENSITIVE_OAUTH_SECRET_999" not in caplog.text

        caplog.clear()
        azoa_client = _MockAsyncHttpClient(resp)
        assert await _exchange_azoa_code("code-3", "v", "nonce-1", settings, http_client=azoa_client) is None
        assert "status=400" in caplog.text and "invalid_grant" in caplog.text
        assert "SENSITIVE_OAUTH_SECRET_999" not in caplog.text


@pytest.mark.asyncio
async def test_oauth_token_exchange_redacts_non_json_upstream_body(caplog):
    from neos_agent.api.oauth import (
        _exchange_azoa_code,
        _exchange_google_code,
        _exchange_linkedin_code,
    )

    settings = SimpleNamespace(
        OAUTH_REDIRECT_BASE="https://neos.example",
        GOOGLE_CLIENT_ID="g-id",
        GOOGLE_CLIENT_SECRET="g-secret",
        LINKEDIN_CLIENT_ID="li-id",
        LINKEDIN_CLIENT_SECRET="li-secret",
        AZOA_OIDC_ISSUER="https://azoa.example",
        AZOA_OIDC_CLIENT_ID="azoa-id",
        AZOA_OIDC_CLIENT_SECRET="azoa-secret",
    )
    resp = httpx.Response(502, text="<html>SECRET_PROXY_TOKEN</html>")

    with caplog.at_level(logging.ERROR, logger="neos_agent.api.oauth"):
        with patch("neos_agent.api.oauth.httpx.AsyncClient", return_value=_MockAsyncHttpClient(resp)):
            assert await _exchange_google_code("code-1", settings) is None
            assert await _exchange_linkedin_code("code-2", settings) is None
        azoa_client = _MockAsyncHttpClient(resp)
        assert await _exchange_azoa_code("code-3", "v", "nonce-1", settings, http_client=azoa_client) is None

    assert "status=502" in caplog.text
    assert "error=unknown" in caplog.text
    assert "SECRET_PROXY_TOKEN" not in caplog.text


@pytest.mark.asyncio
async def test_bridge_link_outbox_redacts_transport_exception():
    import uuid
    from datetime import datetime, timezone
    from neos_agent.services.bridge_link import drain_bridge_notice_outbox

    row = SimpleNamespace(
        bridge_link_id=uuid.uuid4(),
        payload={"kind": "notice"},
        attempt_count=0,
        state="pending",
        last_error=None,
        due_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    link = SimpleNamespace(
        is_active=True,
        notice_url="https://peer.example/hook",
        outbound_signing_secret="signing-secret",
    )

    class _FakeScalars:
        def all(self):
            return [row]

    class _FakeExecResult:
        def scalars(self):
            return _FakeScalars()

    class _FakeSession:
        async def execute(self, _stmt):
            return _FakeExecResult()

        async def get(self, _model, _id):
            return link

        async def flush(self):
            return None

    async def _failing_post(_url: str, _raw: bytes, _sig: str) -> int:
        raise RuntimeError("proxy https://user:secret@internal:8080 refused")

    counts = await drain_bridge_notice_outbox(_FakeSession(), post=_failing_post)
    assert counts["retried"] == 1
    assert row.last_error == "Transport error (RuntimeError)"
    assert "secret" not in (row.last_error or "")
    assert "internal" not in (row.last_error or "")


@pytest.mark.asyncio
async def test_pipeline_executor_redacts_unexpected_errors_while_preserving_validation(caplog):
    from neos_agent.skills.pipeline_executor import (
        PipelineExecutionError,
        PipelineExecutor,
        ValidationError,
    )
    from neos_agent.skills.pipeline_schema import PipelineConfig, PipelineStep, TargetTool

    config = PipelineConfig(
        target_tool=TargetTool(
            name="demo_tool",
            description="demo",
            pipeline=[PipelineStep(op="custom_step", args={})],
        )
    )

    executor = PipelineExecutor(db=AsyncMock())

    async def _boom(_args, _ctx, _db):
        raise RuntimeError("postgresql://user:SUPER_SECRET_DB@internal:5432/neos")

    executor.register_handler("custom_step", _boom)
    with caplog.at_level(logging.WARNING, logger="neos_agent.skills.pipeline_executor"):
        res = await executor.execute(config, {})

    assert res["success"] is False
    assert res["error"] == "Handler 'custom_step' failed"
    assert res["step"] == 0
    assert "SUPER_SECRET_DB" not in res["error"]
    assert "SUPER_SECRET_DB" not in caplog.text

    executor2 = PipelineExecutor(db=AsyncMock())

    async def _invalid(_args, _ctx, _db):
        raise ValidationError("email", "Invalid email format")

    executor2.register_handler("custom_step", _invalid)
    res2 = await executor2.execute(config, {})
    assert res2 == {"success": False, "error": "Validation error: Invalid email format", "field": "email"}

    executor_domain = PipelineExecutor(db=AsyncMock())

    async def _domain_error(_args, _ctx, _db):
        raise PipelineExecutionError(0, "Domain step rejected")

    executor_domain.register_handler("custom_step", _domain_error)
    res_domain = await executor_domain.execute(config, {})
    assert res_domain == {"success": False, "error": "Domain step rejected", "step": 0}

    executor3 = PipelineExecutor(db=AsyncMock())
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="neos_agent.skills.pipeline_executor"):
        # Passing None for args exercises an unexpected TypeError inside execute() via its public seam.
        res3 = await executor3.execute(config, None)  # type: ignore[arg-type]
    assert res3 == {"success": False, "error": "Pipeline execution failed"}
    assert "TypeError" in caplog.text
    assert "NoneType" not in res3["error"]
    assert "NoneType" not in caplog.text


@pytest.mark.asyncio
async def test_auth_me_unauthenticated_does_not_emit_info_or_cookie_names(caplog):
    from neos_agent.api.auth import api_me

    request = SimpleNamespace(
        app=SimpleNamespace(ctx=SimpleNamespace(settings=SimpleNamespace(SESSION_SECRET="s"))),
        cookies={"unrelated_sensitive_cookie": "secret-val"},
        headers={"origin": "https://evil.example", "referer": "https://evil.example/reset?token=abc"},
    )
    with caplog.at_level(logging.DEBUG, logger="neos_agent.api.auth"):
        resp = await api_me(request)

    assert resp.status == 401
    assert not [rec for rec in caplog.records if rec.levelno >= logging.INFO]
    assert "unrelated_sensitive_cookie" not in caplog.text
    assert "evil.example" not in caplog.text
    assert "token=abc" not in caplog.text


@pytest.mark.asyncio
async def test_api_logout_redacts_cleanup_exception(caplog):
    import uuid
    from neos_agent.api.auth import api_logout
    from neos_agent.auth.middleware import make_session_cookie

    secret = "test-logout-secret-0123456789abcdef"
    cookie = make_session_cookie(str(uuid.uuid4()), secret)

    class _FailingDbCtx:
        async def __aenter__(self):
            raise RuntimeError("DB_SECRET_DSN_999")

        async def __aexit__(self, *_args):
            return False

    request = SimpleNamespace(
        app=SimpleNamespace(
            ctx=SimpleNamespace(
                settings=SimpleNamespace(SESSION_SECRET=secret),
                db=lambda: _FailingDbCtx(),
            )
        ),
        cookies={"neos_session": cookie},
    )
    with caplog.at_level(logging.WARNING, logger="neos_agent.api.auth"):
        resp = await api_logout(request)

    assert resp.status == 200
    assert "RuntimeError" in caplog.text
    assert "DB_SECRET_DSN_999" not in caplog.text


def test_sanic_lifecycle_listeners_omit_deprecated_loop_arg():
    import inspect
    from sanic import Sanic
    from neos_agent.config import Settings
    from neos_agent.main import create_app

    prev_test_mode = Sanic.test_mode
    prev_registry = dict(Sanic._app_registry)
    Sanic.test_mode = True
    try:
        app = create_app(Settings())
        inspected: list[str] = []
        for item in app._future_listeners:
            fn = getattr(item, "listener", item)
            params = list(inspect.signature(fn).parameters)
            assert "loop" not in params, f"listener {fn.__name__} still accepts deprecated loop parameter"
            inspected.append(fn.__name__)

        assert len(inspected) >= 5
        for expected in ("load_skills", "init_db", "close_db", "start_cron", "stop_cron"):
            assert expected in inspected
    finally:
        Sanic._app_registry.clear()
        Sanic._app_registry.update(prev_registry)
        Sanic.test_mode = prev_test_mode


@pytest.mark.asyncio
async def test_azoa_outbox_redacts_transport_errors_and_upstream_bodies():
    import uuid
    from neos_agent.integrations.azoa.worker import drain_azoa_outbox

    eco_id = uuid.uuid4()
    eco_config = SimpleNamespace(
        ecosystem_id=eco_id,
        enabled=True,
        azoa_base_url="https://azoa.example.org",
        azoa_api_key="azoa-key",
        azoa_tenant_id="tenant-1",
    )

    def _make_row(idem: str) -> SimpleNamespace:
        return SimpleNamespace(
            ecosystem_id=eco_id,
            idempotency_key=idem,
            operation="revoke_tenant_consent",
            payload_json={"azoa_subject": "sub-1", "reason": "exit", "ecosystem_id": str(eco_id)},
            stepup_envelope_json=None,
            binding_id=None,
            member_id=None,
            attempt_count=0,
            state="pending",
            last_error=None,
            azoa_receipt_json=None,
        )

    row_connect = _make_row("idem-connect")
    row_502 = _make_row("idem-502")
    row_200_html = _make_row("idem-200-html")

    class _FakeScalars:
        def __init__(self, items):
            self._items = items

        def all(self):
            return self._items

    class _FakeSession:
        def __init__(self, items):
            self._items = items

        async def scalars(self, _stmt):
            return _FakeScalars(self._items)

        async def scalar(self, _stmt):
            return eco_config

        async def flush(self):
            return None

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        idem = request.headers["Idempotency-Key"]
        if idem == "idem-connect":
            raise httpx.ConnectError("proxy https://user:SECRET_PROXY@internal:8080 refused", request=request)
        if idem == "idem-502":
            return httpx.Response(502, text="<html>SECRET_UPSTREAM_BODY</html>")
        return httpx.Response(200, text="<html>SECRET_RECEIPT_HTML</html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_transport)) as client:
        stats = await drain_azoa_outbox(_FakeSession([row_connect, row_502, row_200_html]), http_client=client)

    assert stats == {"processed": 3, "applied": 1, "failed": 2, "skipped": 0}
    assert row_connect.last_error == "Transport error (ConnectError)"
    assert "SECRET_PROXY" not in (row_connect.last_error or "")
    assert row_502.last_error == "HTTP 502"
    assert "SECRET_UPSTREAM_BODY" not in (row_502.last_error or "")
    assert row_200_html.azoa_receipt_json == {"status": 200}
    assert "SECRET_RECEIPT_HTML" not in str(row_200_html.azoa_receipt_json)


@pytest.mark.asyncio
async def test_html_logout_redacts_cleanup_exception(caplog):
    import uuid
    from neos_agent.auth.middleware import make_session_cookie
    from neos_agent.auth.routes import logout

    secret = "test-html-logout-secret-0123456789abcdef"
    cookie = make_session_cookie(str(uuid.uuid4()), secret)

    class _FailingDbCtx:
        async def __aenter__(self):
            raise RuntimeError("HTML_LOGOUT_DB_SECRET")

        async def __aexit__(self, *_args):
            return False

    request = SimpleNamespace(
        app=SimpleNamespace(
            ctx=SimpleNamespace(
                settings=SimpleNamespace(SESSION_SECRET=secret),
                db=lambda: _FailingDbCtx(),
            )
        ),
        cookies={"neos_session": cookie},
    )
    with caplog.at_level(logging.WARNING, logger="neos_agent.auth.routes"):
        resp = await logout(request)

    assert resp.status == 200
    assert "RuntimeError" in caplog.text
    assert "HTML_LOGOUT_DB_SECRET" not in caplog.text


@pytest.mark.asyncio
async def test_cron_tasks_redact_db_exceptions(caplog):
    from neos_agent.services.cron import _cleanup_expired_sessions, _drain_bridge_notices

    class _FailingDbCtx:
        async def __aenter__(self):
            raise RuntimeError("CRON_DB_SECRET_XYZ")

        async def __aexit__(self, *_args):
            return False

    app = SimpleNamespace(ctx=SimpleNamespace(db=lambda: _FailingDbCtx()))
    with caplog.at_level(logging.WARNING, logger="neos_agent.services.cron"):
        await _drain_bridge_notices(app)
        await _cleanup_expired_sessions(app)

    assert caplog.text.count("RuntimeError") == 2
    assert "CRON_DB_SECRET_XYZ" not in caplog.text


def test_no_logger_exception_or_exc_info_across_neos_agent():
    violations: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _is_log_or_print_call(node):
                if isinstance(node.func, ast.Attribute) and node.func.attr == "exception":
                    violations.append(f"{path.relative_to(SRC_ROOT)}:{node.lineno}")
                for kw in node.keywords:
                    if kw.arg in {"exc_info", "stack_info"} and not (
                        isinstance(kw.value, ast.Constant) and kw.value.value in (False, None)
                    ):
                        violations.append(f"{path.relative_to(SRC_ROOT)}:{node.lineno} ({kw.arg}=...)")

    assert not violations, f"Found unredacted logger.exception or exc_info/stack_info calls: {violations}"


@pytest.mark.asyncio
async def test_dashboard_summary_redacts_db_exception(caplog):
    import uuid
    from neos_agent.api.dashboard import dashboard_summary

    eco_id = uuid.uuid4()

    class _FailingDbCtx:
        async def __aenter__(self):
            raise RuntimeError("DASHBOARD_DB_SECRET_999")

        async def __aexit__(self, *_args):
            return False

    request = SimpleNamespace(
        args={},
        ctx=SimpleNamespace(
            member=SimpleNamespace(id=uuid.uuid4()),
            selected_ecosystem_ids=[eco_id],
            authorized_ecosystem_ids=[eco_id],
        ),
        app=SimpleNamespace(ctx=SimpleNamespace(db=lambda: _FailingDbCtx())),
    )
    with caplog.at_level(logging.WARNING, logger="neos_agent.api.dashboard"):
        resp = await dashboard_summary(request)

    assert resp.status == 500
    assert b"DASHBOARD_DB_SECRET_999" not in resp.body
    assert "RuntimeError" in caplog.text
    assert "DASHBOARD_DB_SECRET_999" not in caplog.text


@pytest.mark.asyncio
async def test_chat_shared_session_redacts_db_exception(caplog):
    from neos_agent.api.chat import get_shared_session

    class _FailingDbCtx:
        async def __aenter__(self):
            raise RuntimeError("CHAT_DB_SECRET_999")

        async def __aexit__(self, *_args):
            return False

    request = SimpleNamespace(
        args={},
        ctx=SimpleNamespace(member=None),
        app=SimpleNamespace(ctx=SimpleNamespace(db=lambda: _FailingDbCtx())),
    )
    with caplog.at_level(logging.WARNING, logger="neos_agent.api.chat"):
        resp = await get_shared_session(request, "tok-1")

    assert resp.status == 500
    assert b"CHAT_DB_SECRET_999" not in resp.body
    assert "RuntimeError" in caplog.text
    assert "CHAT_DB_SECRET_999" not in caplog.text


@pytest.mark.asyncio
async def test_governance_tool_crash_redacts_exception_details(caplog):
    from neos_agent.agent import governance_tools

    async def _crashing_tool(_args, _db_session, **_kwargs):
        raise RuntimeError("TOOL_SECRET_DSN_999")

    with patch.dict(governance_tools._TOOL_HANDLERS, {"crashing_wave43_tool": _crashing_tool}):
        with caplog.at_level(logging.WARNING, logger="neos_agent.agent.governance_tools"):
            result = await governance_tools.execute_tool("crashing_wave43_tool", {}, AsyncMock())

    assert result == {"success": False, "error": "Tool failed: RuntimeError"}
    assert "RuntimeError" in caplog.text
    assert "TOOL_SECRET_DSN_999" not in caplog.text


@pytest.mark.asyncio
async def test_universal_profile_level_sync_redacts_transport_exception(caplog):
    from neos_agent.services.universal_profile import sync_level_badge

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("https://user:UP_SECRET_999@up.internal/level", request=request)

    settings = SimpleNamespace(UP_CONNECTION_CODE="code-1", UP_API="https://up.example/api/v1/up", UP_SITE="neos")
    async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_transport)) as client:
        with caplog.at_level(logging.WARNING, logger="neos_agent.services.universal_profile"):
            ok = await sync_level_badge(settings, person_id="person-1", level="Builder", http_client=client)

    assert ok is False
    assert "ConnectError" in caplog.text
    assert "UP_SECRET_999" not in caplog.text


@pytest.mark.asyncio
async def test_member_messaging_broadcast_redacts_exception_even_at_debug(caplog):
    import uuid
    from neos_agent.messaging.connections import connection_manager
    from neos_agent.services.member_messaging import broadcast_committed

    session = SimpleNamespace(info={"member_message_events": [([uuid.uuid4()], uuid.uuid4(), {"kind": "msg"})]})
    with patch.object(
        connection_manager,
        "broadcast_to_participants",
        AsyncMock(side_effect=RuntimeError("WS_SECRET_TOKEN_999")),
    ):
        with caplog.at_level(logging.DEBUG, logger="neos_agent.services.member_messaging"):
            await broadcast_committed(session)

    assert "RuntimeError" in caplog.text
    assert "WS_SECRET_TOKEN_999" not in caplog.text
