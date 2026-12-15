"""Shop routes. Tenant isolation enforced by CurrentShop / owner filters.

Secrets: WB tokens are Fernet-encrypted at rest; responses carry only a mask.
"""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from wb_web.auth.deps import CurrentShop, CurrentUser, SessionDep
from wb_web.billing.access import ActiveAccess
from wb_web.billing.plans import max_shops_for
from wb_web.core.security import SecretEncryptor, mask_secret
from wb_web.db.models import Shop
from wb_web.niches import load_packs
from wb_web.wb.errors import (
    WildberriesAuthenticationError,
    WildberriesError,
    WildberriesPermissionError,
    WildberriesRateLimitError,
    user_message_for,
)
from wb_web.wb.sync import sync_shop_reviews, verify_shop_connection

router = APIRouter(prefix="/shops", tags=["shops"])

logger = logging.getLogger("wb_web.shops")


class CreateShopBody(BaseModel):
    # name is optional — if empty we auto-fetch from marketplace API
    name: str = Field(default="", max_length=200)
    marketplace: Literal["wb", "ozon"] = "wb"
    wb_token: str = Field(default="", max_length=4000)
    ozon_client_id: str = Field(default="", max_length=64)
    ozon_api_key: str = Field(default="", max_length=4000)
    niche_ids: list[str] = Field(default_factory=list)


class PreviewShopBody(BaseModel):
    marketplace: Literal["wb", "ozon"] = "wb"
    wb_token: str = Field(default="", max_length=4000)
    ozon_client_id: str = Field(default="", max_length=64)
    ozon_api_key: str = Field(default="", max_length=4000)


async def _resolve_wb_display_name(wb_token: str) -> str | None:
    """Try to fetch seller display name from WB. Returns None on failure."""
    wb_token = wb_token.strip()
    if len(wb_token) < 8:
        return None
    try:
        from wb_web.wb.client import WildberriesClient

        async with WildberriesClient(wb_token) as client:
            validation = await client.validate_token(require_feedback_access=False)
            return validation.seller.display_name or validation.seller.name
    except Exception:
        return None


async def _resolve_ozon_display_name(client_id: str, api_key: str) -> str | None:
    """Try to fetch seller display name from Ozon."""
    client_id = client_id.strip()
    api_key = api_key.strip()
    if len(client_id) < 3 or len(api_key) < 8:
        return None
    try:
        from wb_web.ozon.client import OzonClient

        async with OzonClient(client_id=client_id, api_key=api_key) as client:
            info = await client.get_seller_info()
            name = client.seller_display_name(info)
            return name
    except Exception:
        return None


def _public(shop: Shop) -> dict:
    def _mask(encrypted: str) -> str | None:
        if not encrypted:
            return None
        try:
            return mask_secret(SecretEncryptor.from_settings().decrypt(encrypted))
        except ValueError:
            return "••••unreadable"

    return {
        "id": shop.id,
        "name": shop.name,
        "marketplace": shop.marketplace,
        "wb_seller_name": shop.wb_seller_name,
        "wb_token_masked": _mask(shop.wb_token_encrypted),
        "ozon_client_id_masked": (shop.ozon_client_id[:2] + "…" + shop.ozon_client_id[-2:]) if shop.ozon_client_id else None,
        "ozon_api_key_masked": _mask(shop.ozon_api_key_encrypted),
        "niche_ids": shop.niche_ids,
        "mode": shop.mode,
        "automation_paused": shop.automation_paused,
        "is_active": shop.is_active,
        "created_at": shop.created_at.isoformat(),
    }


@router.post("/preview")
async def preview_shop(body: PreviewShopBody, user: CurrentUser, _access: ActiveAccess) -> dict:
    """Validate credentials without creating a shop and return the cabinet name pulled from API."""
    if body.marketplace == "ozon":
        client_id = body.ozon_client_id.strip()
        api_key = body.ozon_api_key.strip()
        if len(client_id) < 3 or len(api_key) < 8:
            raise HTTPException(status_code=400, detail="ozon: Client-Id и Api-Key обязательны")
        try:
            from wb_web.ozon.client import OzonClient
            from wb_web.ozon.sync import fetch_ozon_seller_name  # noqa: F401

            async with OzonClient(client_id=client_id, api_key=api_key) as client:
                # Try seller/info
                name = None
                try:
                    info = await client.get_seller_info()
                    name = client.seller_display_name(info)
                except Exception:
                    name = None
                # Fallback: probe reviews access so user sees if key has rights
                feedback_access = True
                try:
                    await client.list_reviews(status="NEW", limit=20)
                except Exception:
                    feedback_access = False
                if not name:
                    name = f"Ozon · {client_id}"
                return {
                    "marketplace": "ozon",
                    "seller_name": name,
                    "display_name": name,
                    "feedback_access": feedback_access,
                    "suggested_shop_name": name,
                }
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Ozon API error: {exc.__class__.__name__}: {str(exc)[:200]}") from exc
    else:
        wb_token = body.wb_token.strip()
        if len(wb_token) < 8:
            raise HTTPException(status_code=400, detail="wb: token обязателен")
        try:
            from wb_web.wb.client import WildberriesClient

            async with WildberriesClient(wb_token) as client:
                validation = await client.validate_token(require_feedback_access=False)
                name = validation.seller.display_name or validation.seller.name
                return {
                    "marketplace": "wb",
                    "seller_name": validation.seller.name,
                    "display_name": name,
                    "feedback_access": validation.feedback_access,
                    "suggested_shop_name": name,
                }
        except WildberriesError as exc:
            raise _wb_http_error(exc) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"WB API error: {exc.__class__.__name__}") from exc


@router.post("", status_code=201)
async def create_shop(body: CreateShopBody, user: CurrentUser, session: SessionDep, _access: ActiveAccess) -> dict:
    # P0-4: enforce the public cabinet limit on the server, not just in marketing.
    max_shops = max_shops_for(_access.plan)
    if max_shops is not None:
        count = (
            await session.execute(
                select(func.count(Shop.id)).where(Shop.owner_id == user.id)
            )
        ).scalar_one()
        if count >= max_shops:
            raise HTTPException(
                status_code=402,
                detail={
                    "error": "shop_limit_reached",
                    "plan": _access.plan,
                    "limit": max_shops,
                },
            )
    name = body.name.strip()
    available = set(load_packs())
    unknown = [nid for nid in body.niche_ids if nid not in available]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"unknown niche_ids: {unknown}. available: {sorted(available)}",
        )
    # If name left empty — pull it from marketplace API
    resolved_seller_name: str | None = None
    if not name:
        if body.marketplace == "ozon":
            resolved_seller_name = await _resolve_ozon_display_name(body.ozon_client_id, body.ozon_api_key)
            if resolved_seller_name:
                name = resolved_seller_name
            else:
                cid = body.ozon_client_id.strip()
                if cid:
                    name = f"Ozon {cid[:4]}…{cid[-2:]}" if len(cid) > 6 else f"Ozon {cid}"
                else:
                    raise HTTPException(status_code=400, detail="Укажите Client-Id/Api-Key или название кабинета вручную")
        else:
            resolved_seller_name = await _resolve_wb_display_name(body.wb_token)
            if resolved_seller_name:
                name = resolved_seller_name
            else:
                raise HTTPException(
                    status_code=400,
                    detail="Не удалось получить название кабинета из WB API — укажите название вручную или проверьте токен",
                )
        name = name.strip()[:200]
        if not name:
            raise HTTPException(status_code=400, detail="Название кабинета не удалось определить — укажите вручную")
    # Validate final name
    if not name or len(name) > 200:
        raise HTTPException(status_code=400, detail="Название кабинета должно быть 1..200 символов")

    encryptor = SecretEncryptor.from_settings()
    if body.marketplace == "ozon":
        client_id = body.ozon_client_id.strip()
        api_key = body.ozon_api_key.strip()
        if len(client_id) < 3 or len(api_key) < 8:
            raise HTTPException(status_code=400, detail="ozon: Client-Id (>=3 символов) и Api-Key (>=8) обязательны")
        shop = Shop(
            owner_id=user.id,
            name=name,
            marketplace="ozon",
            wb_token_encrypted="",
            wb_seller_name=resolved_seller_name,
            ozon_client_id=client_id,
            ozon_api_key_encrypted=encryptor.encrypt(api_key),
            niche_ids=body.niche_ids,
            mode="manual",
        )
    else:
        wb_token = body.wb_token.strip()
        if len(wb_token) < 8:
            raise HTTPException(status_code=400, detail="wb: token (>=8 символов) обязателен")
        shop = Shop(
            owner_id=user.id,
            name=name,
            marketplace="wb",
            wb_token_encrypted=encryptor.encrypt(wb_token),
            wb_seller_name=resolved_seller_name,
            niche_ids=body.niche_ids,
            mode="manual",
        )
    session.add(shop)
    await session.commit()
    await session.refresh(shop)
    return _public(shop)


@router.get("")
async def list_shops(user: CurrentUser, session: SessionDep) -> dict:
    result = await session.execute(select(Shop).where(Shop.owner_id == user.id).order_by(Shop.id))
    return {"shops": [_public(shop) for shop in result.scalars()]}


def _wb_http_error(exc: WildberriesError) -> HTTPException:
    title, hint = user_message_for(exc)
    status = getattr(exc, "status_code", None) or 502
    # Маппим WB-статусы в HTTP-статусы нашего API, сохраняя request_id для логов.
    code = exc.__class__.__name__
    detail: dict = {"error": code, "message": title, "hint": hint}
    if getattr(exc, "request_id", None):
        detail["request_id"] = exc.request_id
    if status == 429 or isinstance(exc, WildberriesRateLimitError):
        detail["retry_after"] = getattr(exc, "retry_after", None)
        return HTTPException(status_code=429, detail=detail)
    if isinstance(exc, WildberriesAuthenticationError):
        return HTTPException(status_code=400, detail=detail)
    if isinstance(exc, WildberriesPermissionError):
        # 403 от WB — это проблема прав токена, а не нашего сервера.
        # Отдаём 403 с понятным текстом, чтобы фронт не показывал голый класс.
        return HTTPException(status_code=403, detail=detail)
    # Остальное — 502 с текстом, без токенов.
    mapped = 502 if not isinstance(status, int) or not 400 <= status < 600 else status
    return HTTPException(status_code=mapped, detail=detail)


@router.post("/{shop_id}/verify")
async def verify_shop(shop: CurrentShop, session: SessionDep, _access: ActiveAccess) -> dict:
    try:
        if shop.marketplace == "ozon":
            from wb_web.ozon.sync import verify_ozon_connection

            result = await verify_ozon_connection(shop)
        else:
            result = await verify_shop_connection(shop)
    except WildberriesError as exc:
        raise _wb_http_error(exc) from exc
    except Exception as exc:  # ozon client errors
        raise HTTPException(status_code=502, detail=f"Marketplace API error: {exc.__class__.__name__}") from exc
    if result.get("seller_name"):
        shop.wb_seller_name = result["seller_name"]
        await session.commit()
    return result


@router.post("/{shop_id}/sync")
async def sync_shop(shop: CurrentShop, session: SessionDep, _access: ActiveAccess) -> dict:
    try:
        if shop.marketplace == "ozon":
            from wb_web.ozon.sync import sync_ozon_reviews

            result = await sync_ozon_reviews(session, shop)
        else:
            result = await sync_shop_reviews(session, shop)
    except WildberriesError as exc:
        raise _wb_http_error(exc) from exc
    except Exception as exc:  # ozon client errors
        raise HTTPException(status_code=502, detail=f"Marketplace API error: {exc.__class__.__name__}") from exc
    return {"fetched": result.fetched, "created": result.created, "updated": result.updated}


class UpdateTokenBody(BaseModel):
    wb_token: str = Field(default="", max_length=4000)
    ozon_client_id: str = Field(default="", max_length=64)
    ozon_api_key: str = Field(default="", max_length=4000)


@router.patch("/{shop_id}/token")
async def update_shop_token(body: UpdateTokenBody, shop: CurrentShop, session: SessionDep, _access: ActiveAccess) -> dict:
    """Заменить ключ без пересоздания магазина. Проверяет seller-info перед сохранением."""
    from wb_web.core.events import track

    encryptor = SecretEncryptor.from_settings()
    if shop.marketplace == "ozon":
        client_id = body.ozon_client_id.strip()
        api_key = body.ozon_api_key.strip()
        if len(client_id) < 3 or len(api_key) < 8:
            raise HTTPException(status_code=400, detail="ozon: Client-Id (>=3) и Api-Key (>=8) обязательны")
        shop.ozon_client_id = client_id
        shop.ozon_api_key_encrypted = encryptor.encrypt(api_key)
        await session.commit()
        await track(session, event="shop.token_updated", user_id=shop.owner_id, shop_id=shop.id)
        return _public(shop)
    token = body.wb_token.strip()
    if len(token) < 8:
        raise HTTPException(status_code=400, detail="wb: token (>=8 символов) обязателен")
    try:
        from wb_web.wb.client import WildberriesClient

        async with WildberriesClient(token) as client:
            validation = await client.validate_token(require_feedback_access=False)
            shop.wb_seller_name = validation.seller.name or shop.wb_seller_name
            feedback_access = validation.feedback_access
    except WildberriesError as exc:
        raise _wb_http_error(exc) from exc
    shop.wb_token_encrypted = encryptor.encrypt(token)
    await session.commit()
    await track(session, event="shop.token_updated", user_id=shop.owner_id, shop_id=shop.id)
    out = _public(shop)
    out["feedback_access"] = feedback_access
    return out


@router.delete("/{shop_id}")
async def delete_shop(shop: CurrentShop, session: SessionDep, _access: ActiveAccess) -> dict:
    from wb_web.core.events import track

    shop_id = shop.id
    await session.delete(shop)
    await session.commit()
    await track(session, event="shop.delete", user_id=shop.owner_id, shop_id=shop_id)
    return {"ok": True, "id": shop_id}


@router.get("/{shop_id}")
async def get_shop(shop: CurrentShop) -> dict:
    return _public(shop)


class AIConfigBody(BaseModel):
    """P1-1: provider/model/base_url/api_key belong to the owner only (managed LLM).

    They are intentionally absent here so a tenant cannot make the server POST to an
    arbitrary URL (SSRF) or override the admin-controlled provider chain.
    """

    instructions: str | None = Field(default=None, max_length=4000)
    style: Literal["friendly", "formal", "neutral", "premium", "warm", "concise"] | None = None
    response_length: Literal["very_short", "short", "medium", "detailed"] | None = None
    max_characters: int | None = Field(default=None, ge=32, le=2000)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    use_emoji: bool | None = None
    daily_limit: int | None = Field(default=None, ge=0, le=10000)
    negative_requires_approval: bool | None = None


def _ai_public(shop: Shop) -> dict:
    key_set = bool(shop.ai_api_key_encrypted)
    masked = None
    if key_set:
        try:
            masked = mask_secret(SecretEncryptor.from_settings().decrypt(shop.ai_api_key_encrypted))
        except ValueError:
            masked = "����unreadable"
    return {
        "provider": shop.ai_provider,
        "model": shop.ai_model,
        "base_url": shop.ai_base_url,
        "api_key_configured": key_set,
        "api_key_masked": masked,
        "instructions": shop.ai_instructions,
        "style": shop.ai_style,
        "response_length": shop.ai_response_length,
        "max_characters": shop.ai_max_characters,
        "temperature": shop.ai_temperature,
        "use_emoji": shop.ai_use_emoji,
        "daily_limit": shop.ai_daily_limit,
        "negative_requires_approval": shop.ai_negative_requires_approval,
    }


_FIELD_MAP = {
    "instructions": "ai_instructions",
    "style": "ai_style",
    "response_length": "ai_response_length",
    "max_characters": "ai_max_characters",
    "temperature": "ai_temperature",
    "use_emoji": "ai_use_emoji",
    "daily_limit": "ai_daily_limit",
    "negative_requires_approval": "ai_negative_requires_approval",
}


@router.get("/{shop_id}/ai")
async def get_ai_config(shop: CurrentShop) -> dict:
    return _ai_public(shop)


@router.patch("/{shop_id}/ai")
async def update_ai_config(
    shop: CurrentShop, body: AIConfigBody, session: SessionDep, _access: ActiveAccess
) -> dict:
    data = body.model_dump(exclude_unset=True)
    for key, attr in _FIELD_MAP.items():
        if key in data:
            setattr(shop, attr, data[key])
    await session.commit()
    await session.refresh(shop)
    return _ai_public(shop)
