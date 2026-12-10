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
