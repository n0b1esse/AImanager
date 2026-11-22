"""Regression tests for the P0/P1 access-and-logging fixes (audit 2026-11-22)."""

from __future__ import annotations

from email.message import EmailMessage

import pytest
from pydantic import ValidationError

from wb_web.core.config import Settings, get_settings
from wb_web.core.mailer import send_email


def test_production_rejects_direct_login() -> None:
    """P0-1: DIRECT_LOGIN=true must never pass production config validation."""
    with pytest.raises(ValidationError):
        Settings(app_env="production", direct_login=True, _env_file=None)
    # Non-production opt-in still works for local development.
    settings = Settings(app_env="development", direct_login=True, _env_file=None)
    assert settings.direct_login is True


@pytest.mark.asyncio
async def test_console_mailer_never_logs_token(monkeypatch, caplog) -> None:
    """P1-2: the one-time magic-link token must not appear in console logs."""
    settings = get_settings()
    monkeypatch.setattr(settings, "smtp_host", "")
    monkeypatch.setattr(settings, "app_env", "test")

    token = "a1b2c3-one-time-magic-token-xyz"
    message = EmailMessage()
    message["To"] = "user@example.com"
    message["Subject"] = "Вход в Авто-ответчик"
    message.set_content(f"Ссылка: https://example.com/auth/link?token={token}\n")

    with caplog.at_level("WARNING"):
        assert await send_email(message) == "console"
    assert token not in caplog.text
    assert "body omitted" in caplog.text
