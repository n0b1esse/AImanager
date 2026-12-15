"""Application settings from environment / .env."""

from __future__ import annotations

from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    # Dev default is SQLite; production uses postgresql+asyncpg://...
    database_url: str = "sqlite+aiosqlite:///./dev.db"
    # Fernet key for encrypting WB tokens and AI provider keys at rest.
    fernet_key: str = ""
    # Secret for signing session cookies. Dev-only default — override in .env / VPS.
    session_secret: str = "dev-only-change-me"
    # Magic link lifetime in minutes.
    magic_link_ttl_minutes: int = 15
    # Local-dev only. Entering any email logs straight in — never enable in production (P0-1).
    direct_login: bool = False
    sentry_dsn: str = ""
    # Subscription prices for the internal sales dashboard (price_seller_unit = ваша валюта)
    price_starter: float = 0.0
    price_pro: float = 0.0
    price_business: float = 0.0
    price_currency: str = "KGS"
    # Payment provider: manual (текущий, по реквизитам) | yookassa (следующий шаг).
    # YooKassa включается отдельной задачей: create_checkout + webhook /billing/webhook/yookassa.
    payment_provider: str = "manual"
    yookassa_shop_id: str = ""
    yookassa_secret_key: str = ""
    yookassa_return_url: str = ""
    # Public base URL used in emails (e.g. https://avto-otvetchik.com). Empty in dev.
    public_base_url: str = ""
    # Comma-separated emails that become admin on first login (later: DB-driven roles).
    owner_emails: str = ""
    # Comma-separated emails that become read-only support admins
    admin_support_emails: str = ""
    # Email backends: console (dev default) or smtp
    mail_from: str = "Авто-ответчик <no-reply@localhost>"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = True

    @model_validator(mode="after")
    def _reject_insecure_production(self) -> Settings:
        """P0-1: direct login by arbitrary email must never reach production."""
        if self.app_env == "production" and self.direct_login:
            raise ValueError("DIRECT_LOGIN=true is forbidden when APP_ENV=production (P0-1)")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
