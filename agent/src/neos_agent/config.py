"""Centralized configuration using pydantic-settings.

Loads from environment variables and .env files. Required variables
(DATABASE_URL) cause a startup error if missing.
"""

from __future__ import annotations

import logging
import os
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Resolve .env files relative to this file so it works regardless of CWD.
# Monorepo root .env is loaded first; agent/.env overrides it when present.
_AGENT_DIR = Path(__file__).resolve().parent.parent.parent  # agent/
_ROOT_ENV_FILE = _AGENT_DIR.parent.parent / ".env"          # NEOS/.env
_ENV_FILE = _AGENT_DIR / ".env"                             # agent/.env

_logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    DATABASE_URL: str
    # AI Provider settings (LiteLLM/OpenRouter)
    # Legacy Anthropic fields remain for compatibility with older integrations.
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_BASE_URL: str | None = None
    # OpenRouter free tier: sign up at https://openrouter.ai/keys
    # Free models: openrouter/quasar-alpha, openrouter/google/gemini-flash-1.5,
    # openrouter/meta-llama/llama-3.1-8b-instruct:free
    AI_API_KEY: str = Field(
        default="",  # Empty = AI disabled (governance still works)
        validation_alias=AliasChoices("AI_API_KEY", "OPENROUTER_KEY"),
    )
    AI_BASE_URL: str = "https://openrouter.ai/api/v1"
    AI_MODEL: str = "openrouter/qwen/qwen3-30b-a3b-instruct-2507"  # Default OpenRouter model
    AI_PROVIDER: str = "openrouter"  # openrouter, anthropic, openai, local
    AI_DECISION_MODEL: str = ""
    AI_DECISION_TIMEOUT_SECONDS: float = Field(default=6.0, ge=0.25, le=15)

    NEOS_CORE_PATH: str = "../neos-core"
    LOG_LEVEL: str = "info"
    CORS_ORIGINS: str = "http://localhost:5173,http://localhost:8000"
    SESSION_SECRET: str = ""
    SESSION_MAX_AGE_HOURS: int = 24

    # Private Railway bucket (empty = media redirects disabled)
    AWS_ENDPOINT_URL: str = ""
    AWS_ACCESS_KEY_ID: str = ""
    AWS_SECRET_ACCESS_KEY: str = ""
    AWS_S3_BUCKET_NAME: str = ""
    AWS_DEFAULT_REGION: str = ""
    AWS_S3_URL_STYLE: Literal["virtual", "path"] = "virtual"

    # OAuth settings (empty = disabled)
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    LINKEDIN_CLIENT_ID: str = ""
    LINKEDIN_CLIENT_SECRET: str = ""
    OAUTH_REDIRECT_BASE: str = ""  # Base URL for OAuth callback (backend URL)
    FRONTEND_URL: str = ""  # Frontend URL for post-OAuth redirect (if different from OAUTH_REDIRECT_BASE)

    # Optional AZOA OIDC & Agreement Enforcement settings (empty/False = disabled)
    AZOA_OIDC_ISSUER: str = ""
    AZOA_OIDC_CLIENT_ID: str = ""
    AZOA_OIDC_CLIENT_SECRET: str = ""
    AZOA_OIDC_SCOPES: str = ""
    AZOA_OIDC_AUDIENCE: str = ""
    AZOA_OIDC_JWKS_URL: str = ""
    AZOA_OIDC_AUTHORIZE_URL: str = ""
    AZOA_OIDC_TOKEN_URL: str = ""
    AZOA_OIDC_USERINFO_URL: str = ""
    AZOA_ENFORCEMENT_ENABLED: bool = False
    AZOA_STEPUP_REQUIRED_ALGORITHMS: str = "ES256"

    # Optional Universal Profile (Tribe Match) ticket sign-in (empty = disabled)
    UP_API: str = ""
    UP_SITE: str = ""
    UP_CONNECTION_CODE: str = ""
    UP_PORTAL_URL: str = ""

    # Ecosystem a self-registered account joins when the request names none.
    # Matches an ecosystem id or the slug of its name (e.g. "omnione"); empty = oldest ecosystem
    # (created_at, then founded_date). Set it in every deployment; see api/AGENTS.md "Sign-up placement".
    SIGNUP_DEFAULT_ECOSYSTEM_SLUG: str = ""

    # The platform home ecosystem's id (a UUID); overrides the pinned app_settings row
    # "platform_home_ecosystem_id". See api/AGENTS.md "Platform admin (G-Authority)".
    PLATFORM_HOME_ECOSYSTEM_ID: str = ""
    NODE_ADMIN_BOOTSTRAP_USER_IDS: str = ""

    ENGAGEMENT_EXTERNAL_ENABLED: bool = False
    ENGAGEMENT_EMAIL_ENABLED: bool = False
    ENGAGEMENT_PUSH_ENABLED: bool = False
    ENGAGEMENT_SMS_ENABLED: bool = False
    ENGAGEMENT_PUBLIC_URL: str = ""
    ENGAGEMENT_API_PUBLIC_URL: str = ""
    ENGAGEMENT_SIGNING_SECRET: str = ""
    WEBHOOK_SECRET_KEY: str = ""
    ENGAGEMENT_WORKER_INTERVAL_SECONDS: float = Field(default=15, ge=1, le=300)
    ENGAGEMENT_SEND_TIMEOUT_SECONDS: float = Field(default=15, ge=1, le=30)
    RESEND_API_KEY: str = ""
    RESEND_FROM: str = ""
    RESEND_REPLY_TO: str = ""
    RESEND_WEBHOOK_SECRET: str = ""
    VAPID_PUBLIC_KEY: str = ""
    VAPID_PRIVATE_KEY: str = ""
    VAPID_SUBJECT: str = ""
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_API_KEY_SID: str = ""
    TWILIO_API_KEY_SECRET: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_MESSAGING_SERVICE_SID: str = ""
    TWILIO_VERIFY_SERVICE_SID: str = ""

    # LiveKit Cloud + Deepgram STT + NEOS MCP live meeting bridge (empty = disabled)
    LIVEKIT_URL: str = "wss://neos-25pkcq7u.livekit.cloud"
    LIVEKIT_API_KEY: str = ""
    LIVEKIT_API_SECRET: str = ""
    DEEPGRAM_API_KEY: str = ""
    NEOS_MCP_URL: str = "http://localhost:8100/mcp"
    NEOS_API_INTERNAL_URL: str = "http://localhost:8000"
    NEOS_MEET_WORKER_SECRET: str = ""
    # Dedicated system User UUID with active NodeAdmin assignment for audited A2A governance actions
    MEET_SYSTEM_AGENT_USER_ID: str = ""

    model_config = SettingsConfigDict(
        env_file=(str(_ROOT_ENV_FILE), str(_ENV_FILE)),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    @model_validator(mode="after")
    def _resolve_ai_key(self) -> Settings:
        """Sync AI_* and legacy ANTHROPIC_* settings."""
        if not self.AI_API_KEY and self.ANTHROPIC_API_KEY:
            self.AI_API_KEY = self.ANTHROPIC_API_KEY
        if not self.ANTHROPIC_API_KEY and self.AI_API_KEY:
            self.ANTHROPIC_API_KEY = self.AI_API_KEY
        if not self.ANTHROPIC_BASE_URL and self.AI_BASE_URL:
            self.ANTHROPIC_BASE_URL = self.AI_BASE_URL
        return self

    @model_validator(mode="after")
    def _validate_session_secret(self) -> Settings:
        if not self.SESSION_SECRET or self.SESSION_SECRET == "change-me-in-production":
            if os.environ.get("NEOS_ENV", "development") == "production":
                raise ValueError("SESSION_SECRET must be set in production")
            self.SESSION_SECRET = secrets.token_hex(32)
            _logger.warning(
                "SESSION_SECRET not set — using random value "
                "(sessions won't persist across restarts)"
            )
        return self

    @model_validator(mode="after")
    def _validate_webhook_secret(self) -> Settings:
        key = (self.WEBHOOK_SECRET_KEY or "").strip()
        if os.environ.get("NEOS_ENV", "development") == "production" and len(key.encode("utf-8")) < 32:
            raise ValueError("WEBHOOK_SECRET_KEY (>= 32 bytes) must be set in production; it no longer falls back to SESSION_SECRET")
        return self


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
