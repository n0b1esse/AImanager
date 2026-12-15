"""Server-rendered PRG frontend (no JS framework). Actions = plain forms.

Every mutating handler re-checks the subscription access gate server-side;
the HTML merely reflects state. Errors land on the next page as ?msg=…&kind=…
"""

from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

import qrcode
import qrcode.image.svg
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from wb_web import __version__
from wb_web.admin import totp as admin_totp
from wb_web.admin.audit import record_admin_action
from wb_web.admin.deps import (
    ADMIN_2FA_COOKIE,
    ADMIN_2FA_TTL_SECONDS,
    admin_2fa_cookie_valid,
    get_admin_role,
    get_or_create_admin_user,
    owner_emails,
    role_for_email,
)
from wb_web.ai.generate import AIRequestError, DailyLimitExceeded, generate_for_review
from wb_web.auth.deps import get_optional_user
from wb_web.auth.service import login_direct, request_magic_link
from wb_web.billing.access import resolve_access
from wb_web.billing.activate import activate_subscription
from wb_web.billing.plans import PLANS, get_plan, max_shops_for, normalize_plan
from wb_web.core.config import get_settings
from wb_web.core.events import track, zero_edit_meta
from wb_web.core.http import get_http_client
from wb_web.core.security import SecretEncryptor, mask_secret
from wb_web.core.session import SESSION_COOKIE, SESSION_TTL_SECONDS, sign_session
from wb_web.db.base import get_session
from wb_web.db.models import AdminAuditLog, AdminUser, LLMProvider, Review, Shop, Subscription, User
from wb_web.niches import load_packs
from wb_web.queue import publish_review
from wb_web.queue.factory import build_publisher_for_shop
from wb_web.stats import admin_sales, client_stats
from wb_web.wb.sync import sync_shop_reviews, verify_shop_connection

logger = logging.getLogger("wb_web.web")


class LLMModelsPreviewBody(BaseModel):
    base_url: str = ""
    api_key: str = ""

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))

STATE_LABELS = {
    "new": "новая",
    "generated": "ответ готов",
    "approved": "одобрено",
    "published": "опубликовано",
    "skipped": "пропущено",
    "failed": "ошибка",
    "publishing": "публикуется",
}

SessionDep = Annotated[AsyncSession, Depends(get_session)]


class WebRedirect(Exception):
    def __init__(self, url: str) -> None:
        self.url = url


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _with_msg(url: str, msg: str, kind: str = "ok") -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    return _redirect(f"{url}{sep}msg={quote(msg)}&kind={kind}")


def _set_web_session_cookie(response: RedirectResponse, user_id: int) -> None:
    settings = get_settings()
    response.set_cookie(
        SESSION_COOKIE,
        sign_session({"uid": user_id}, settings.session_secret, SESSION_TTL_SECONDS),
        httponly=True,
        samesite="lax",
        secure=settings.app_env == "production",
        max_age=SESSION_TTL_SECONDS,
        path="/",
    )


async def _web_user(request: Request, session: SessionDep) -> User:
    user = await get_optional_user(request, session)
    if user is None:
        raise WebRedirect("/login")
    return user


async def _ctx(request: Request, session: SessionDep, **kwargs):
    user = await _web_user(request, session)
    access = await resolve_access(user, session)
    # Effective role includes DB-assigned admins (UI), not only env
    eff_role = await get_admin_role(session, user.email)
    return user, access, {
        "user": user,
        "access": access,
        "is_owner": eff_role == "owner",
        "is_admin": eff_role is not None,
        "admin_role": eff_role,
        "is_owner_env": user.email.lower() in owner_emails(),
        "flash": request.query_params.get("msg"),
        "flash_kind": request.query_params.get("kind", "ok"),
        "version": __version__,
        **kwargs,
    }


def _require_access(access) -> None:
    if not access.allowed:
        raise WebRedirect("/app/billing?msg=subscription_required&kind=warn")


def _qr_svg(data: str) -> str:
    factory = qrcode.image.svg.SvgPathImage
    img = qrcode.make(data, image_factory=factory, box_size=8, border=2)
    buffer = io.BytesIO()
    img.save(buffer)
    return buffer.getvalue().decode()


def _set_admin_2fa_cookie(response: RedirectResponse, admin_id: int) -> None:
    settings = get_settings()
    token = sign_session(
        {"adm": admin_id, "purpose": "admin2fa"},
        settings.session_secret,
        ADMIN_2FA_TTL_SECONDS,
    )
    response.set_cookie(
        ADMIN_2FA_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=settings.app_env == "production",
        max_age=ADMIN_2FA_TTL_SECONDS,
        path="/",
    )


async def _admin_guard(request: Request, session: AsyncSession):
    user = await _web_user(request, session)
    admin = await get_or_create_admin_user(session, user.email)
    if admin is None:
        raise WebRedirect(f"/app?msg={quote('Недостаточно прав')}&kind=err")
    if not admin.totp_enabled:
        raise WebRedirect("/app/admin/setup")
    if not admin_2fa_cookie_valid(request, admin):
        raise WebRedirect("/app/admin/2fa")
    return user, admin


def _mask_llm_key(encrypted: str) -> str:
    if not encrypted:
        return "—"
    try:
        return mask_secret(SecretEncryptor.from_settings().decrypt(encrypted))
    except Exception:  # noqa: BLE001 — never leak key material to the page
        return "сохранён"


# ---------- public ----------

@router.get("/")
async def root(request: Request, session: SessionDep):
    user = await get_optional_user(request, session)
    return _redirect("/app" if user else "/login")


@router.get("/login")
async def login_page(request: Request, session: SessionDep):
    user = await get_optional_user(request, session)
    if user is not None:
        return _redirect("/app")
    selected = normalize_plan(request.query_params.get("plan"))
    ctx = {
        "user": None,
        "access": None,
        "flash": request.query_params.get("msg"),
        "flash_kind": request.query_params.get("kind", "ok"),
        "is_owner": False,
        "selected_plan": selected,
        "selected": get_plan(selected) if selected else None,
        "plans": PLANS,
        "direct_login": get_settings().direct_login,
    }
    return templates.TemplateResponse(request, "login.html", ctx)


@router.post("/login")
async def login_submit(
    request: Request,
    session: SessionDep,
    email: Annotated[str, Form()],
    plan: Annotated[str | None, Form()] = None,
):
    settings = get_settings()
    try:
        selected = normalize_plan(plan)
        if settings.direct_login:
            # TEMPORARY until SMTP/mailboxes are live: enter -> immediately in the app.
            user = await login_direct(session, email, selected)
            response = _redirect("/app")
            _set_web_session_cookie(response, user.id)
            return response
        raw = await request_magic_link(session, email, selected)
        suffix = f"&plan={selected}" if selected else ""
        dev_link = f"/auth/link?token={raw}{suffix}" if settings.app_env != "production" else None
        ctx = {
            "user": None,
            "access": None,
            "flash": None,
            "sent": email.strip().lower(),
            "dev_link": dev_link,
            "is_owner": False,
            "selected_plan": selected,
            "selected": get_plan(selected) if selected else None,
            "plans": PLANS,
        }
        return templates.TemplateResponse(request, "login.html", ctx)
    except ValueError:
        ctx = {
            "user": None,
            "access": None,
            "flash": "Некорректный email",
            "flash_kind": "err",
            "is_owner": False,
            "selected_plan": normalize_plan(plan),
            "selected": get_plan(plan) if normalize_plan(plan) else None,
            "plans": PLANS,
        }
        return templates.TemplateResponse(request, "login.html", ctx, status_code=400)


# ---------- app ----------

@router.get("/app")
async def dashboard(request: Request, session: SessionDep):
    user, access, ctx = await _ctx(request, session)

    async def _count(state: str) -> int:
        return int(
            (
                await session.execute(
                    select(func.count(Review.id))
                    .join(Shop, Shop.id == Review.shop_id)
                    .where(Shop.owner_id == user.id, Review.state == state)
                )
            ).scalar_one()
        )

    stats = {
        "new": await _count("new"),
        "generated": await _count("generated"),
        "approved": await _count("approved"),
    }
    shops = (
        await session.execute(select(Shop).where(Shop.owner_id == user.id).order_by(Shop.id))
    ).scalars().all()
    ctx.update({"stats": stats, "shops": shops})
    return templates.TemplateResponse(request, "dashboard.html", ctx)


@router.get("/app/shops")
async def shops_page(request: Request, session: SessionDep):
    user, access, ctx = await _ctx(request, session)
    shops = (
        await session.execute(select(Shop).where(Shop.owner_id == user.id).order_by(Shop.id))
    ).scalars().all()
    encryptor = SecretEncryptor.from_settings()
    masks = {}
    for shop in shops:
        entry = {}
        if shop.marketplace == "ozon":
            entry["client_id"] = (shop.ozon_client_id[:2] + "…" + shop.ozon_client_id[-2:]) if shop.ozon_client_id else "—"
            try:
                entry["api_key"] = mask_secret(encryptor.decrypt(shop.ozon_api_key_encrypted)) if shop.ozon_api_key_encrypted else "••••"
            except ValueError:
                entry["api_key"] = "••••unreadable"
        else:
            try:
                entry["wb"] = mask_secret(encryptor.decrypt(shop.wb_token_encrypted))
            except ValueError:
                entry["wb"] = "••••unreadable"
        masks[shop.id] = entry
    ctx.update({"shops": shops, "niches": load_packs(), "masks": masks})
    return templates.TemplateResponse(request, "shops.html", ctx)


@router.post("/app/shops/preview")
async def shops_preview(
    request: Request,
    session: SessionDep,
    marketplace: Annotated[str, Form()] = "wb",
    wb_token: Annotated[str, Form()] = "",
    ozon_client_id: Annotated[str, Form()] = "",
    ozon_api_key: Annotated[str, Form()] = "",
):
    """AJAX preview: validate credentials and return suggested name. No DB write."""
    user, access, _ = await _ctx(request, session)
    if not access.allowed:
        # Return JSON instead of redirect so fetch() can show a proper error
        return JSONResponse(
            {"ok": False, "error": "Подписка неактивна — проверка ключей недоступна. Оплатите подписку или попросите админа включить льготу."},
            status_code=402,
        )
    marketplace = marketplace if marketplace in {"wb", "ozon"} else "wb"
    if marketplace == "ozon":
        client_id = ozon_client_id.strip()
        api_key = ozon_api_key.strip()
        if len(client_id) < 3 or len(api_key) < 8:
            return JSONResponse({"ok": False, "error": "Укажите Client-Id и Api-Key"}, status_code=400)
        try:
            from wb_web.ozon.client import OzonClient

            async with OzonClient(client_id=client_id, api_key=api_key) as client:
                name = None
                try:
                    info = await client.get_seller_info()
                    name = client.seller_display_name(info)
                except Exception:
                    name = None
                feedback_access = True
                try:
                    await client.list_reviews(status="NEW", limit=20)
                except Exception:
                    feedback_access = False
                if not name:
                    name = f"Ozon {client_id}"
                return JSONResponse({"ok": True, "marketplace": "ozon", "display_name": name, "suggested_name": name, "feedback_access": feedback_access})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"Ozon API: {exc.__class__.__name__}: {str(exc)[:200]}"}, status_code=502)
    else:
        wb_token = wb_token.strip()
        if len(wb_token) < 8:
            return JSONResponse({"ok": False, "error": "WB токен слишком короткий"}, status_code=400)
        try:
            from wb_web.wb.client import WildberriesClient
            from wb_web.wb.errors import WildberriesError, user_message_for

            async with WildberriesClient(wb_token) as client:
                validation = await client.validate_token(require_feedback_access=False)
                name = validation.seller.display_name or validation.seller.name
                return JSONResponse({"ok": True, "marketplace": "wb", "display_name": name, "suggested_name": name, "feedback_access": validation.feedback_access, "seller_name": validation.seller.name})
        except WildberriesError as exc:
            title, hint = user_message_for(exc)
            logger.warning(
                "shop preview failed",
                extra={
                    "user_id": user.id,
                    "status_code": getattr(exc, "status_code", None),
                    "request_id": getattr(exc, "request_id", None),
                    "action": exc.__class__.__name__,
                },
            )
            mapped = 403 if exc.__class__.__name__ == "WildberriesPermissionError" else 502
            if exc.__class__.__name__ == "WildberriesAuthenticationError":
                mapped = 400
            return JSONResponse({"ok": False, "error": f"{title} {hint}"}, status_code=mapped)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"WB API: {exc.__class__.__name__}: {str(exc)[:200]}"}, status_code=502)


@router.post("/app/shops")
async def shops_create(
    request: Request,
    session: SessionDep,
    name: Annotated[str, Form()] = "",
    wb_token: Annotated[str, Form()] = "",
    niche_ids: Annotated[list[str] | None, Form()] = None,
    marketplace: Annotated[str, Form()] = "wb",
    ozon_client_id: Annotated[str, Form()] = "",
    ozon_api_key: Annotated[str, Form()] = "",
):
    user, access, _ = await _ctx(request, session)
    _require_access(access)
    max_shops = max_shops_for(access.plan)
    if max_shops is not None:
        count = (
            await session.execute(select(func.count(Shop.id)).where(Shop.owner_id == user.id))
        ).scalar_one()
        if count >= max_shops:
            return _with_msg("/app/shops", f"Лимит кабинетов вашего тарифа: {max_shops}", "err")
    niche_ids = niche_ids or []
    name = name.strip()
    marketplace = marketplace if marketplace in {"wb", "ozon"} else "wb"
    available = set(load_packs())
    unknown = [n for n in niche_ids if n not in available]
    if unknown:
        return _with_msg("/app/shops", f"Неизвестные ниши: {', '.join(unknown)}", "err")
    # Auto-pull name from marketplace if user left it empty
    resolved_seller_name: str | None = None
    if not name:
        if marketplace == "ozon":
            try:
                from wb_web.ozon.client import OzonClient

                cid = ozon_client_id.strip()
                akey = ozon_api_key.strip()
                if len(cid) >= 3 and len(akey) >= 8:
                    async with OzonClient(client_id=cid, api_key=akey) as _cli:
                        try:
                            _info = await _cli.get_seller_info()
                            resolved_seller_name = _cli.seller_display_name(_info)
                        except Exception:
                            resolved_seller_name = None
                        if resolved_seller_name:
                            name = resolved_seller_name.strip()[:200]
                        else:
                            name = f"Ozon {cid[:4]}…{cid[-2:]}" if len(cid) > 6 else f"Ozon {cid}" if cid else ""
            except Exception:
                pass
            if not name:
                return _with_msg("/app/shops", "Не удалось получить название из Ozon — укажите название вручную и проверьте ключи", "err")
        else:
            try:
                from wb_web.wb.client import WildberriesClient

                token = wb_token.strip()
                if len(token) >= 8:
                    async with WildberriesClient(token) as _cli:
                        _v = await _cli.validate_token(require_feedback_access=False)
                        resolved_seller_name = _v.seller.display_name or _v.seller.name
                        if resolved_seller_name:
                            name = resolved_seller_name.strip()[:200]
            except Exception:
                pass
            if not name:
                return _with_msg("/app/shops", "Не удалось получить название из WB API — укажите название вручную или проверьте токен", "err")
        if not name or len(name) > 200:
            return _with_msg("/app/shops", "Название кабинета должно быть 1..200 символов", "err")

    encryptor = SecretEncryptor.from_settings()
    if marketplace == "ozon":
        client_id = ozon_client_id.strip()
        api_key = ozon_api_key.strip()
        if len(client_id) < 3 or len(api_key) < 8:
            return _with_msg("/app/shops", "Ozon: укажите Client-Id и Api-Key (>= 8 символов)", "err")
        shop = Shop(
            owner_id=user.id,
            name=name,
            marketplace="ozon",
            wb_token_encrypted="",
            wb_seller_name=resolved_seller_name,
            ozon_client_id=client_id,
            ozon_api_key_encrypted=encryptor.encrypt(api_key),
            niche_ids=niche_ids,
            mode="manual",
        )
    else:
        wb_token = wb_token.strip()
        if len(wb_token) < 8:
            return _with_msg("/app/shops", "WB токен короче 8 символов", "err")
        if not name or len(name) > 200:
            return _with_msg("/app/shops", "Название должно быть 1..200 символов", "err")
        shop = Shop(
            owner_id=user.id,
            name=name,
            marketplace="wb",
            wb_token_encrypted=encryptor.encrypt(wb_token),
            wb_seller_name=resolved_seller_name,
            niche_ids=niche_ids,
            mode="manual",
        )
    session.add(shop)
    await session.commit()
    await track(session, event="shop.create", user_id=user.id, shop_id=shop.id)
    suffix = f" — «{name}»" if name else ""
    return _with_msg("/app/shops", f"Кабинет подключён{suffix} · маркетплейс: {marketplace.upper()}")


async def _owned_shop(session: SessionDep, user: User, shop_id: int) -> Shop | None:
    return (
        await session.execute(select(Shop).where(Shop.id == shop_id, Shop.owner_id == user.id))
    ).scalar_one_or_none()


@router.post("/app/shops/{shop_id}/token")
async def shop_update_token(
    request: Request,
    session: SessionDep,
    shop_id: int,
    wb_token: Annotated[str, Form()] = "",
    ozon_client_id: Annotated[str, Form()] = "",
    ozon_api_key: Annotated[str, Form()] = "",
):
    """Заменить ключ кабинета без пересоздания магазина (фикс 403)."""
    user, access, _ = await _ctx(request, session)
    _require_access(access)
    shop = await _owned_shop(session, user, shop_id)
    if shop is None:
        return _with_msg("/app/shops", "Магазин не найден", "err")
    encryptor = SecretEncryptor.from_settings()
    try:
        if shop.marketplace == "ozon":
            client_id = ozon_client_id.strip()
            api_key = ozon_api_key.strip()
            if len(client_id) < 3 or len(api_key) < 8:
                return _with_msg("/app/shops", "Ozon: укажите Client-Id и Api-Key (>= 8 символов)", "err")
            from wb_web.ozon.client import OzonClient

            async with OzonClient(client_id=client_id, api_key=api_key) as cli:
                try:
                    info = await cli.get_seller_info()
                    shop.wb_seller_name = cli.seller_display_name(info) or shop.wb_seller_name
                except Exception:
                    pass
            shop.ozon_client_id = client_id
            shop.ozon_api_key_encrypted = encryptor.encrypt(api_key)
            await session.commit()
            await track(session, event="shop.token_updated", user_id=user.id, shop_id=shop.id)
            return _with_msg("/app/shops", "Ключ Ozon обновлён. Нажмите «Проверить», затем «Синхронизировать».")
        else:
            from wb_web.wb.client import WildberriesClient
            from wb_web.wb.errors import WildberriesError, user_message_for

            token = wb_token.strip()
            if len(token) < 8:
                return _with_msg("/app/shops", "WB токен короче 8 символов", "err")
            try:
                async with WildberriesClient(token) as cli:
                    validation = await cli.validate_token(require_feedback_access=False)
                    shop.wb_seller_name = validation.seller.name or shop.wb_seller_name
                    has_feedback = validation.feedback_access
            except WildberriesError as exc:
                title, hint = user_message_for(exc)
                logger.warning(
                    "shop token update failed",
                    extra={
                        "user_id": user.id,
                        "shop_id": shop.id,
                        "status_code": getattr(exc, "status_code", None),
                        "request_id": getattr(exc, "request_id", None),
                        "action": exc.__class__.__name__,
                    },
                )
                return _with_msg("/app/shops", f"Новый токен не принят: {title} {hint}", "err")
            shop.wb_token_encrypted = encryptor.encrypt(token)
            await session.commit()
            await track(session, event="shop.token_updated", user_id=user.id, shop_id=shop.id)
            if has_feedback is False:
                from wb_web.wb.errors import WB_FIX_HINT

                return _with_msg(
                    "/app/shops",
                    f"Токен сохранён, продавец найден, но доступа к отзывам нет. {WB_FIX_HINT}",
                    "warn",
                )
            return _with_msg("/app/shops", "Токен обновлён. Нажмите «Проверить», затем «Синхронизировать».")
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "shop token update failed", extra={"user_id": user.id, "shop_id": shop.id, "action": type(exc).__name__}
        )
        return _with_msg("/app/shops", f"Не удалось обновить ключ: {exc.__class__.__name__}", "err")


@router.post("/app/shops/{shop_id}/delete")
async def shop_delete(request: Request, session: SessionDep, shop_id: int):
    user, access, _ = await _ctx(request, session)
    _require_access(access)
    shop = await _owned_shop(session, user, shop_id)
    if shop is None:
        return _with_msg("/app/shops", "Магазин не найден", "err")
    name = shop.name
    await session.delete(shop)
    await session.commit()
    await track(session, event="shop.delete", user_id=user.id, shop_id=shop_id)
    return _with_msg("/app/shops", f"Кабинет «{name}» удалён вместе с очередью")


@router.post("/app/shops/{shop_id}/verify")
async def shop_verify(request: Request, session: SessionDep, shop_id: int):
    user, access, _ = await _ctx(request, session)
    _require_access(access)
    shop = await _owned_shop(session, user, shop_id)
    if shop is None:
        return _with_msg("/app/shops", "Магазин не найден", "err")
    try:
        if shop.marketplace == "ozon":
            from wb_web.ozon.sync import verify_ozon_connection

            result = await verify_ozon_connection(shop)
        else:
            result = await verify_shop_connection(shop)
        if result.get("seller_name"):
            shop.wb_seller_name = result["seller_name"]
            await session.commit()
        # Подсветить отсутствие прав на отзывы даже при успешном seller-info.
        if result.get("feedback_access") is False:
            from wb_web.wb.errors import WB_FIX_HINT

            return _with_msg(
                "/app/shops",
                f"Продавец найден ({result.get('display_name')}), но нет доступа к отзывам. {WB_FIX_HINT}",
                "warn",
            )
        return _with_msg("/app/shops", f"Подключение работает: {result.get('display_name')}")
    except Exception as exc:  # noqa: BLE001 — operator-safe message only
        from wb_web.wb.errors import WildberriesError, user_message_for

        if isinstance(exc, WildberriesError):
            title, hint = user_message_for(exc)
            logger.warning(
                "shop verify failed",
                extra={
                    "user_id": user.id,
                    "shop_id": shop.id,
                    "status_code": getattr(exc, "status_code", None),
                    "request_id": getattr(exc, "request_id", None),
                    "action": exc.__class__.__name__,
                },
            )
            return _with_msg("/app/shops", f"{title} {hint}", "err")
        logger.warning("shop verify failed", extra={"user_id": user.id, "shop_id": shop.id, "action": type(exc).__name__})
        return _with_msg("/app/shops", f"Маркетплейс недоступен: {exc.__class__.__name__}", "err")


@router.post("/app/shops/{shop_id}/sync")
async def shop_sync(request: Request, session: SessionDep, shop_id: int):
    user, access, _ = await _ctx(request, session)
    _require_access(access)
    shop = await _owned_shop(session, user, shop_id)
    if shop is None:
        return _with_msg("/app/shops", "Магазин не найден", "err")
    try:
        if shop.marketplace == "ozon":
            from wb_web.ozon.sync import sync_ozon_reviews

            result = await sync_ozon_reviews(session, shop)
        else:
            result = await sync_shop_reviews(session, shop)
        return _with_msg(
            "/app/shops",
            f"Синхронизировано: получено {result.fetched}, новых {result.created}, обновлено {result.updated}",
        )
    except Exception as exc:  # noqa: BLE001
        from wb_web.wb.errors import WildberriesError, user_message_for

        if isinstance(exc, WildberriesError):
            title, hint = user_message_for(exc)
            logger.warning(
                "shop sync failed",
                extra={
                    "user_id": user.id,
                    "shop_id": shop.id,
                    "status_code": getattr(exc, "status_code", None),
                    "request_id": getattr(exc, "request_id", None),
                    "action": exc.__class__.__name__,
                },
            )
            # Короткий flash + полная подсказка: шаблон показывает msg целиком.
            return _with_msg("/app/shops", f"{title} {hint}", "err")
        logger.warning("shop sync failed", extra={"user_id": user.id, "shop_id": shop.id, "action": type(exc).__name__})
        return _with_msg("/app/shops", f"Синхронизация не удалась: {exc.__class__.__name__}", "err")


@router.get("/app/shops/{shop_id}/ai")
async def shop_ai(request: Request, session: SessionDep, shop_id: int):
    user, access, ctx = await _ctx(request, session)
    shop = await _owned_shop(session, user, shop_id)
    if shop is None:
        return _with_msg("/app/shops", "Магазин не найден", "err")
    try:
        api_key_masked = (
            mask_secret(SecretEncryptor.from_settings().decrypt(shop.ai_api_key_encrypted))
            if shop.ai_api_key_encrypted
            else None
        )
    except ValueError:
        api_key_masked = "••••unreadable"
    ctx.update({"shop": shop, "api_key_masked": api_key_masked})
    return templates.TemplateResponse(request, "shop_ai.html", ctx)


@router.post("/app/shops/{shop_id}/ai")
async def shop_ai_save(
    request: Request,
    session: SessionDep,
    shop_id: int,
    instructions: Annotated[str, Form()] = "",
    style: Annotated[str, Form()] = "friendly",
    response_length: Annotated[str, Form()] = "short",
    max_characters: Annotated[int, Form()] = 600,
    temperature: Annotated[str, Form()] = "",
    use_emoji: Annotated[str | None, Form()] = None,
    daily_limit: Annotated[int, Form()] = 200,
    negative_requires_approval: Annotated[str | None, Form()] = None,
):
    user, access, _ = await _ctx(request, session)
    _require_access(access)
    shop = await _owned_shop(session, user, shop_id)
    if shop is None:
        return _with_msg("/app/shops", "Магазин не найден", "err")

    # Provider/model/key are owned by admins — client cannot change them here.
    shop.ai_instructions = instructions.strip() or None
    shop.ai_style = style
    shop.ai_response_length = response_length
    shop.ai_max_characters = max(32, min(2000, int(max_characters)))
    raw_temp = temperature.strip()
    shop.ai_temperature = float(raw_temp) if raw_temp else None
    shop.ai_use_emoji = bool(use_emoji)
    shop.ai_daily_limit = max(0, min(10000, int(daily_limit)))
    shop.ai_negative_requires_approval = bool(negative_requires_approval)
    await session.commit()
    return _with_msg(f"/app/shops/{shop_id}/ai", "Настройки ИИ сохранены")


@router.get("/app/reviews")
async def reviews_page(
    request: Request,
    session: SessionDep,
    state: Annotated[str | None, Query()] = None,
    shop_id: Annotated[int | None, Query()] = None,
):
    user, access, ctx = await _ctx(request, session)
    stmt = (
        select(Review)
        .join(Shop, Shop.id == Review.shop_id)
        .where(Shop.owner_id == user.id)
        .order_by(Review.id.desc())
        .limit(100)
    )
    if state:
        stmt = stmt.where(Review.state == state)
    if shop_id is not None:
        stmt = stmt.where(Review.shop_id == shop_id)
    reviews = (await session.execute(stmt)).scalars().all()
    shops = (
        await session.execute(select(Shop).where(Shop.owner_id == user.id))
    ).scalars().all()
    ctx.update(
        {
            "reviews": [_review_dict(review) for review in reviews],
            "shop_names": {shop.id: shop.name for shop in shops},
            "shops": shops,
            "state": state,
            "shop_id": shop_id,
        }
    )
    return templates.TemplateResponse(request, "reviews.html", ctx)


def _review_dict(review: Review) -> dict:
    return {
        "id": review.id,
        "shop_id": review.shop_id,
        "wb_review_id": review.wb_review_id,
        "state": review.state,
        "state_label": STATE_LABELS.get(review.state, review.state),
        "rating": review.rating,
        "text": review.text,
        "generated_text": review.generated_text,
        "error": review.error,
    }


async def _owned_review(session: SessionDep, user: User, shop_id: int, review_id: int) -> Review | None:
    shop = await _owned_shop(session, user, shop_id)
    if shop is None:
        return None
    return (
        await session.execute(
            select(Review).where(Review.id == review_id, Review.shop_id == shop.id)
        )
    ).scalar_one_or_none()


@router.post("/app/shops/{shop_id}/reviews/{review_id}/generate")
async def review_generate(request: Request, session: SessionDep, shop_id: int, review_id: int):
    user, access, _ = await _ctx(request, session)
    _require_access(access)
    review = await _owned_review(session, user, shop_id, review_id)
    if review is None:
        return _with_msg("/app/reviews", "Отзыв не найден", "err")
    shop = await _owned_shop(session, user, shop_id)
    try:
        await generate_for_review(session, shop, review)  # type: ignore[arg-type]
        return _with_msg("/app/reviews", "Ответ сгенерирован — проверьте и одобрите")
    except DailyLimitExceeded as exc:
        return _with_msg("/app/reviews", f"Дневной лимит ИИ исчерпан: {exc}", "warn")
    except AIRequestError as exc:
        return _with_msg("/app/reviews", str(exc), "err")
    except Exception as exc:  # noqa: BLE001 — provider/transport; token-free by design
        return _with_msg("/app/reviews", f"Ошибка генерации: {exc.__class__.__name__}", "err")


@router.post("/app/shops/{shop_id}/reviews/{review_id}/edit")
async def review_edit(
    request: Request,
    session: SessionDep,
    shop_id: int,
    review_id: int,
    text: Annotated[str, Form()] = "",
):
    user, access, _ = await _ctx(request, session)
    _require_access(access)
    review = await _owned_review(session, user, shop_id, review_id)
    if review is None:
        return _with_msg("/app/reviews", "Отзыв не найден", "err")
    text = text.strip()
    if not text:
        return _with_msg("/app/reviews", "Пустой текст", "err")
    if len(text) > 5000:
        return _with_msg("/app/reviews", "Ответ длиннее 5000 символов", "err")
    review.generated_text = text
    if review.state == "new":
        review.state = "generated"
    await session.commit()
    return _with_msg("/app/reviews", "Текст ответа сохранён")


@router.post("/app/shops/{shop_id}/reviews/{review_id}/approve")
async def review_approve(request: Request, session: SessionDep, shop_id: int, review_id: int):
    user, access, _ = await _ctx(request, session)
    _require_access(access)
    review = await _owned_review(session, user, shop_id, review_id)
    if review is None:
        return _with_msg("/app/reviews", "Отзыв не найден", "err")
    if review.state != "generated" or not (review.generated_text or "").strip():
        return _with_msg("/app/reviews", "Одобрять можно только готовый ответ", "err")
    review.state = "approved"
    await session.commit()
    await track(
        session,
        event="review.approved",
        user_id=user.id,
        shop_id=shop_id,
        meta=zero_edit_meta(review.ai_raw_text, review.generated_text),
    )
    return _with_msg("/app/reviews", "Ответ одобрен. Публикация — только по кнопке «Опубликовать».")


@router.post("/app/shops/{shop_id}/reviews/{review_id}/skip")
async def review_skip(request: Request, session: SessionDep, shop_id: int, review_id: int):
    user, access, _ = await _ctx(request, session)
    _require_access(access)  # P2-2: skip is a mutation and must respect the billing gate
    review = await _owned_review(session, user, shop_id, review_id)
    if review is None:
        return _with_msg("/app/reviews", "Отзыв не найден", "err")
    review.state = "skipped"
    await session.commit()
    await track(session, event="review.skipped", user_id=user.id, shop_id=shop_id)
    return _with_msg("/app/reviews", "Отзыв пропущен")


@router.post("/app/shops/{shop_id}/reviews/{review_id}/publish")
async def review_publish(request: Request, session: SessionDep, shop_id: int, review_id: int):
    user, access, _ = await _ctx(request, session)
    _require_access(access)
    review = await _owned_review(session, user, shop_id, review_id)
    if review is None:
        return _with_msg("/app/reviews", "Отзыв не найден", "err")
    if review.state != "approved":
        return _with_msg("/app/reviews", "Публикация доступна только из статуса «одобрено»", "err")
    shop = await _owned_shop(session, user, shop_id)
    publisher, client = build_publisher_for_shop(shop)
    try:
        result = await publish_review(session, review, publisher)
        if result.outcome == "published":
            await track(
                session,
                event="review.published",
                user_id=user.id,
                shop_id=shop_id,
                meta=zero_edit_meta(review.ai_raw_text, review.generated_text),
            )
            return _with_msg("/app/reviews", "Ответ опубликован в Wildberries")
        if result.outcome == "remote_already_answered":
            return _with_msg("/app/reviews", "На стороне WB уже есть ответ — отмечен опубликованным")
        if result.outcome == "ambiguous":
            return _with_msg(
                "/app/reviews",
                "Связь оборвалась при публикации: ответ мог быть опубликован. Проверьте статус кнопкой «Синхронизировать» в магазине.",
                "warn",
            )
        return _with_msg("/app/reviews", f"Публикация: {result.outcome}", "warn")
    except Exception as exc:  # noqa: BLE001 — safe class name only
        from wb_web.wb.errors import WildberriesError, user_message_for

        if isinstance(exc, WildberriesError):
            title, hint = user_message_for(exc)
            logger.warning(
                "review publish failed",
                extra={
                    "user_id": user.id,
                    "shop_id": shop_id,
                    "review_id": review_id,
                    "status_code": getattr(exc, "status_code", None),
                    "request_id": getattr(exc, "request_id", None),
                    "action": exc.__class__.__name__,
                },
            )
            return _with_msg("/app/reviews", f"{title} {hint}", "err")
        # Ozon / адаптер: класс безопасен, текста с секретами нет.
        logger.warning(
            "review publish failed",
            extra={"user_id": user.id, "shop_id": shop_id, "review_id": review_id, "action": type(exc).__name__},
        )
        return _with_msg("/app/reviews", f"WB недоступен: {exc.__class__.__name__}", "err")
    finally:
        await client.aclose()


@router.get("/app/stats")
async def stats_page(request: Request, session: SessionDep):
    user, access, ctx = await _ctx(request, session)
    stats = await client_stats(session, user.id)
    ctx.update({"stats": stats})
    return templates.TemplateResponse(request, "stats.html", ctx)


@router.get("/app/billing")
async def billing_page(request: Request, session: SessionDep):
    user, access, ctx = await _ctx(request, session)
    subscription = (
        await session.execute(select(Subscription).where(Subscription.user_id == user.id))
    ).scalar_one_or_none()
    ctx.update({"subscription": subscription, "plans": PLANS})
    return templates.TemplateResponse(request, "billing.html", ctx)


@router.post("/app/billing/request")
async def billing_request(request: Request, session: SessionDep, plan: Annotated[str, Form()] = "starter"):
    user, access, _ = await _ctx(request, session)
    logger.info("subscription request", extra={"user_id": user.id, "action": plan})
    return _with_msg("/app/billing", "Запрос отправлен. Оператор свяжется с вами по email.")


@router.get("/app/admin/setup")
async def admin_setup_page(request: Request, session: SessionDep):
    user = await _web_user(request, session)
    admin = await get_or_create_admin_user(session, user.email)
    if admin is None:
        return _with_msg("/app", "Недостаточно прав", "err")
    if admin.totp_enabled:
        return _redirect("/app/admin")
    if not admin.totp_secret_encrypted:
        secret = admin_totp.new_secret()
        admin.totp_secret_encrypted = admin_totp.encrypt_secret(secret)
        await session.commit()
    secret = admin_totp.decrypt_secret(admin.totp_secret_encrypted)
    uri = admin_totp.otpauth_uri(user.email, secret)
    ctx = await _ctx(request, session)
    ctx[2].update({"secret": secret, "qr_svg": _qr_svg(uri), "otpauth_uri": uri, "role": admin.role})
    return templates.TemplateResponse(request, "admin_setup.html", ctx[2])


@router.post("/app/admin/setup")
async def admin_setup_confirm(
    request: Request,
    session: SessionDep,
    code: Annotated[str, Form()] = "",
):
    user = await _web_user(request, session)
    admin = await get_or_create_admin_user(session, user.email)
    if admin is None:
        return _with_msg("/app", "Недостаточно прав", "err")
    if admin.totp_enabled:
        return _redirect("/app/admin")
    if not admin.totp_secret_encrypted:
        return _with_msg("/app/admin/setup", "Секрет не создан, обновите страницу", "err")
    secret = admin_totp.decrypt_secret(admin.totp_secret_encrypted)
    if not admin_totp.verify(secret, code):
        return _with_msg("/app/admin/setup", "Неверный код, попробуйте ещё раз", "err")
    admin.totp_enabled = True
    await session.commit()
    response = _with_msg("/app/admin", "2FA включена")
    _set_admin_2fa_cookie(response, admin.id)
    return response


@router.get("/app/admin/2fa")
async def admin_2fa_page(request: Request, session: SessionDep):
    user = await _web_user(request, session)
    admin = await get_or_create_admin_user(session, user.email)
    if admin is None:
        return _with_msg("/app", "Недостаточно прав", "err")
    if not admin.totp_enabled:
        return _redirect("/app/admin/setup")
    if admin_2fa_cookie_valid(request, admin):
        return _redirect("/app/admin")
    ctx = await _ctx(request, session)
    ctx[2].update({"role": admin.role})
    return templates.TemplateResponse(request, "admin_2fa.html", ctx[2])


@router.post("/app/admin/2fa")
async def admin_2fa_verify(
    request: Request,
    session: SessionDep,
    code: Annotated[str, Form()] = "",
):
    user = await _web_user(request, session)
    admin = await get_or_create_admin_user(session, user.email)
    if admin is None:
        return _with_msg("/app", "Недостаточно прав", "err")
    if not admin.totp_enabled:
        return _redirect("/app/admin/setup")
    secret = admin_totp.decrypt_secret(admin.totp_secret_encrypted)
    if not admin_totp.verify(secret, code):
        return _with_msg("/app/admin/2fa", "Неверный код", "err")
    response = _redirect("/app/admin")
    _set_admin_2fa_cookie(response, admin.id)
    return response


@router.get("/app/admin")
async def admin_page(request: Request, session: SessionDep):
    user, access, ctx = await _ctx(request, session)
    admin = await get_or_create_admin_user(session, user.email)
    if admin is None:
        return _with_msg("/app", "Недостаточно прав", "err")
    if not admin.totp_enabled:
        return _redirect("/app/admin/setup")
    if not admin_2fa_cookie_valid(request, admin):
        return _redirect("/app/admin/2fa")
    users_total = (await session.execute(select(func.count(User.id)))).scalar_one()
    shops_total = (await session.execute(select(func.count(Shop.id)))).scalar_one()
    plan_counts = dict(
        (await session.execute(select(Subscription.plan, func.count(Subscription.id)).group_by(Subscription.plan))).all()
    )
    users = (
        await session.execute(select(User).order_by(User.id.desc()).limit(50))
    ).scalars().all()
    subs = {
        row.user_id: row
        for row in (
            await session.execute(select(Subscription).where(Subscription.user_id.in_([u.id for u in users])))
        ).scalars()
    }
    # Admin roles for each user (env + DB) — with graceful fallback if migration not yet applied
    try:
        admin_rows_all = (await session.execute(select(AdminUser).where(AdminUser.email.in_([u.email.lower() for u in users])))).scalars().all()
        admin_map = {r.email: r.role for r in admin_rows_all}
        billing_exempt_map = {r.email: bool(getattr(r, "billing_exempt", False)) for r in admin_rows_all}
    except Exception as exc:
        # Fallback for DB before migration 202612140100 (no billing_exempt column)
        if "billing_exempt" in str(exc).lower() or "no such column" in str(exc).lower():
            await session.rollback()
            billing_exempt_map = {}
            try:
                rows_em = (
                    await session.execute(
                        select(AdminUser.email, AdminUser.role).where(AdminUser.email.in_([u.email.lower() for u in users]))
                    )
                ).all()
                admin_map = {r.email: r.role for r in rows_em}
            except Exception:
                admin_map = {}
        else:
            raise
    # Also include env roles for those not yet in DB
    for u in users:
        if u.email.lower() not in admin_map:
            env_r = role_for_email(u.email)
            if env_r:
                admin_map[u.email.lower()] = env_r
    rows = []
    for u in users:
        s = subs.get(u.id)
        rows.append(
            {
                "id": u.id,
                "email": u.email,
                "is_active": u.is_active,
                "admin_role": admin_map.get(u.email.lower()),
                "is_env_owner": u.email.lower() in {e.lower() for e in get_settings().owner_emails.split(",") if e.strip()},
                "billing_exempt": billing_exempt_map.get(u.email.lower(), False),
                "subscription": None
                if s is None
                else {
                    "plan": s.plan,
                    "status": s.status,
                    "current_period_end": s.current_period_end.isoformat() if s.current_period_end else None,
                },
            }
        )
    audit_entries = (
        await session.execute(select(AdminAuditLog).order_by(AdminAuditLog.id.desc()).limit(10))
    ).scalars().all()
    sales = await admin_sales(session)
    admin = await get_or_create_admin_user(session, user.email)
    if admin is not None:
        ctx["admin_role"] = admin.role
    llm_rows = (
        await session.execute(select(LLMProvider).order_by(LLMProvider.priority, LLMProvider.id))
    ).scalars().all()
    llm_providers = [
        {
            "id": p.id,
            "label": p.label,
            "base_url": p.base_url,
            "models": ", ".join(p.models),
            "priority": p.priority,
            "enabled": p.enabled,
            "key_masked": _mask_llm_key(p.api_key_encrypted),
        }
        for p in llm_rows
    ]
    ctx.update(
        {
            "summary": {"users_total": users_total, "shops_total": shops_total, "plans": plan_counts},
            "rows": rows,
            "audit_entries": audit_entries,
            "sales": sales,
            "llm_providers": llm_providers,
        }
    )
    return templates.TemplateResponse(request, "admin.html", ctx)


@router.post("/app/admin/llm/models")
async def admin_llm_models_preview(
    request: Request,
    session: SessionDep,
    body: LLMModelsPreviewBody,
):
    """Fetch available models from the provider's /models endpoint (owner only, with confirmation)."""
    user, admin = await _admin_guard(request, session)
    if admin.role != "owner":
        return JSONResponse({"detail": "owner required"}, status_code=403)
    base_url = (body.base_url or "").strip().rstrip("/")
    api_key = (body.api_key or "").strip()
    # Base URL hidden — auto-infer if empty (after key)
    if not base_url or not base_url.startswith(("http://", "https://")):
        if not api_key:
            return JSONResponse({"detail": "Укажите Base URL или API-ключ (выбери пресет OpenRouter/Z.ai)"}, status_code=400)
        # infer from key prefix
        if api_key.startswith("sk-or-"):
            base_url = "https://openrouter.ai/api/v1"
        elif api_key.startswith("sk-proj-") or api_key.startswith("sk-"):
            base_url = "https://api.openai.com/v1"
        else:
            # default: try OpenRouter first, backend will fallback to Z.ai if needed
            base_url = "https://openrouter.ai/api/v1"
        if not base_url.startswith(("http://", "https://")):
            return JSONResponse({"detail": "Не удалось определить Base URL, открой «Дополнительно» и укажи его"}, status_code=400)
    # If user pasted a console URL (…/console/…/models) — it's a web page, not API.
    if "/console" in base_url.lower():
        return JSONResponse(
            {
                "detail": "Похоже, вы вставили ссылку из консоли (…/console/…), а не API Base URL. Для OpenRouter это https://openrouter.ai/api/v1, для OpenAI — https://api.openai.com/v1, для Z.ai — https://open.bigmodel.cn/api/paas/v4. Вставьте именно Base URL из документации провайдера."
            },
            status_code=400,
        )
    # Build models URL: OpenAI-compatible uses /models; avoid doubling if already ends with /models
    clean = base_url.rstrip("/")
    if clean.lower().endswith("/models"):
        models_url = clean
    else:
        models_url = f"{clean}/models"
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    client = get_http_client()
    try:
        resp = await client.get(models_url, headers=headers, timeout=15)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"detail": f"Не удалось подключиться к {models_url}: {exc.__class__.__name__}: {str(exc)[:200]}"}, status_code=502)
    if resp.status_code in {401, 403}:
        return JSONResponse({"detail": "Ключ отклонён или не имеет прав (401/403) — проверьте API-ключ"}, status_code=resp.status_code)
    if resp.status_code == 429:
        return JSONResponse({"detail": "Провайдер вернул 429 — лимит запросов"}, status_code=429)
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("error", {}).get("message") or resp.text[:300]
        except Exception:
            detail = resp.text[:300]
        return JSONResponse({"detail": f"Провайдер вернул {resp.status_code} на {models_url}: {detail}"}, status_code=resp.status_code)
    # Try JSON, but give detailed error if HTML/text
    try:
        payload = resp.json()
    except Exception:
        ctype = resp.headers.get("content-type", "")
        snippet = (resp.text or "")[:800].strip()
        if "<html" in snippet.lower() or "text/html" in ctype.lower():
            return JSONResponse(
                {
                    "detail": f"Провайдер вернул HTML вместо JSON (HTTP {resp.status_code}, {ctype}). Похоже, Base URL — страница сайта, а не API. Для OpenRouter используйте https://openrouter.ai/api/v1, для Z.ai — https://open.bigmodel.cn/api/paas/v4, для OpenAI — https://api.openai.com/v1. URL запроса: {models_url}"
                },
                status_code=502,
            )
        return JSONResponse(
            {"detail": f"Провайдер вернул не-JSON (HTTP {resp.status_code}, {ctype}): {snippet[:400]} — URL: {models_url}"},
            status_code=502,
        )
    # OpenAI-compatible shape: {"data": [{"id": "model", ...}, ...]} or {"models": [...]}
    raw_models: list = []
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            raw_models = payload["data"]
        elif isinstance(payload.get("models"), list):
            raw_models = payload["models"]
        elif isinstance(payload.get("result"), list):
            raw_models = payload["result"]
    elif isinstance(payload, list):
        raw_models = payload
    models: list[str] = []
    for item in raw_models:
        if isinstance(item, str):
            models.append(item)
        elif isinstance(item, dict):
            mid = item.get("id") or item.get("name") or item.get("model")
            if mid:
                models.append(str(mid))
    models = sorted(set(m.strip() for m in models if m and m.strip()))
    if not models:
        return JSONResponse({"detail": "Провайдер не вернул ни одной модели"}, status_code=502)
    return JSONResponse({"models": models, "count": len(models)})


@router.post("/app/admin/users/{user_id}/role")
async def admin_set_role(
    request: Request,
    session: SessionDep,
    user_id: int,
    role: Annotated[str, Form()] = "",
    confirm: Annotated[str, Form()] = "",
):
    """Owner assigns support/owner role to any user (with explicit confirmation)."""
    user, admin = await _admin_guard(request, session)
    if admin.role != "owner":
        return _with_msg("/app/admin", "Роль support: доступ только для просмотра", "err")
    if confirm.strip().lower() != "да" and confirm.strip().lower() != "yes" and confirm.strip() != "1":
        # Fallback: also accept hidden confirm token "confirm"
        if confirm.strip() != "confirm":
            return _with_msg("/app/admin", "Подтвердите назначение — напишите «да»", "err")
    target = await session.get(User, user_id)
    if target is None:
        return _with_msg("/app/admin", "Пользователь не найден", "err")
    if target.id == user.id:
        return _with_msg("/app/admin", "Нельзя менять свою роль", "err")
    # Env owners are immutable via UI
    if target.email.lower() in {e.lower() for e in get_settings().owner_emails.split(",") if e.strip()}:
        return _with_msg("/app/admin", "Этот email — владелец из OWNER_EMAILS (env) и меняется только в секретах", "err")
    role = role.strip().lower()
    if role not in {"support", "owner", "none"}:
        return _with_msg("/app/admin", "Роль должна быть support / owner / none", "err")
    # Ensure AdminUser row exists
    existing = (await session.execute(select(AdminUser).where(AdminUser.email == target.email.lower()))).scalar_one_or_none()
    if role == "none":
        if existing is not None:
            await session.delete(existing)
            await session.commit()
        await record_admin_action(
            session, actor_id=user.id, action="admin_role.remove", target=target.email, detail={"role": "none"}, ip=request.client.host if request.client else None,
        )
        return _with_msg("/app/admin", f"Права админа у {target.email} сняты")
    # Create or update
    if existing is None:
        existing = AdminUser(email=target.email.lower(), role=role, totp_enabled=False, totp_secret_encrypted="")
        session.add(existing)
    else:
        existing.role = role
        # Reset 2FA if role changed to force re-setup
        if not existing.totp_enabled:
            existing.totp_secret_encrypted = ""
    await session.commit()
    await record_admin_action(
        session, actor_id=user.id, action="admin_role.grant", target=target.email, detail={"role": role}, ip=request.client.host if request.client else None,
    )
    return _with_msg("/app/admin", f"{target.email} — назначен как {role}")


@router.post("/app/admin/llm/add")
async def admin_llm_add(
    request: Request,
    session: SessionDep,
    label: Annotated[str, Form()] = "",
    base_url: Annotated[str, Form()] = "",
    api_key: Annotated[str, Form()] = "",
    models: Annotated[str, Form()] = "",
    priority: Annotated[int, Form()] = 0,
):
    user, admin = await _admin_guard(request, session)
    if admin.role != "owner":
        return _with_msg("/app/admin", "Роль support: доступ только для просмотра", "err")
    label, base_url = label.strip(), base_url.strip()
    # Base URL hidden — auto-infer if empty
    if not base_url or not base_url.startswith(("http://", "https://")):
        ak = api_key.strip()
        if ak.startswith("sk-or-"):
            base_url = "https://openrouter.ai/api/v1"
        elif ak.startswith("sk-proj-") or ak.startswith("sk-"):
            base_url = "https://api.openai.com/v1"
        elif ak:
            # try Z.ai as fallback for custom
            base_url = "https://open.bigmodel.cn/api/paas/v4"
    model_list = [m.strip() for m in models.split(",") if m.strip()]
    # Minimal: label optional — auto from host; models optional — try to pull from API if empty
    if not label:
        try:
            from urllib.parse import urlparse

            host = (urlparse(base_url).hostname or "").lower()
            if "openrouter" in host:
                label = "OpenRouter"
            elif "z.ai" in host or "bigmodel" in host or "zhipu" in host:
                label = "Z.ai"
            elif "openai" in host:
                label = "OpenAI"
            elif host:
                label = host
            else:
                label = "Провайдер"
        except Exception:
            label = "Провайдер"
    # If models empty but we have base_url+key, try to auto-pull once (minimal UX: just key+URL)
    if not model_list and base_url.startswith(("http://", "https://")) and "/console" not in base_url.lower():
        try:
            from wb_web.core.http import get_http_client

            clean = base_url.rstrip("/")
            if clean.lower().endswith("/models"):
                models_url = clean
            else:
                models_url = f"{clean}/models"
            headers: dict[str, str] = {}
            if api_key.strip():
                headers["Authorization"] = f"Bearer {api_key.strip()}"
            client = get_http_client()
            resp = await client.get(models_url, headers=headers, timeout=12)
            if resp.status_code < 400:
                try:
                    payload = resp.json()
                    raw: list = []
                    if isinstance(payload, dict):
                        if isinstance(payload.get("data"), list):
                            raw = payload["data"]
                        elif isinstance(payload.get("models"), list):
                            raw = payload["models"]
                    elif isinstance(payload, list):
                        raw = payload
                    pulled = []
                    for item in raw:
                        if isinstance(item, str):
                            pulled.append(item)
                        elif isinstance(item, dict):
                            mid = item.get("id") or item.get("name") or item.get("model")
                            if mid:
                                pulled.append(str(mid))
                    pulled = [m.strip() for m in pulled if m.strip()][:20]  # cap 20 for auto
                    if pulled:
                        model_list = pulled
                except Exception:
                    pass
        except Exception:
            pass
    if "/console" in base_url.lower():
        return _with_msg("/app/admin", "Base URL похож на страницу консоли (…/console/…/models). Нужен именно API Base URL: OpenRouter — https://openrouter.ai/api/v1, OpenAI — https://api.openai.com/v1, Z.ai — https://open.bigmodel.cn/api/paas/v4. Скопируйте Base URL из документации, а не ссылку из адресной строки консоли.", "err")
    if not base_url.startswith(("http://", "https://")) or not model_list:
        return _with_msg("/app/admin", "Укажите URL (http/https) и хотя бы одну модель — или вставьте API-ключ и нажмите «Загрузить модели из API»", "err")
    row = LLMProvider(
        label=label[:80],
        base_url=base_url[:300],
        api_key_encrypted=SecretEncryptor.from_settings().encrypt(api_key) if api_key else "",
        models=model_list,
        priority=priority,
        enabled=True,
    )
    session.add(row)
    await record_admin_action(
        session,
        actor_id=user.id,
        action="llm_provider.add",
        target=label[:80],
        detail={"base_url": base_url[:120], "models": model_list, "api_key": "provided" if api_key else "empty"},
        ip=request.client.host if request.client else None,
    )
    return _with_msg("/app/admin", f"Провайдер «{label}» добавлен")


@router.post("/app/admin/llm/{provider_id}/toggle")
async def admin_llm_toggle(request: Request, session: SessionDep, provider_id: int):
    user, admin = await _admin_guard(request, session)
    if admin.role != "owner":
        return _with_msg("/app/admin", "Роль support: доступ только для просмотра", "err")
    row = (await session.execute(select(LLMProvider).where(LLMProvider.id == provider_id))).scalar_one_or_none()
    if row is None:
        return _with_msg("/app/admin", "Провайдер не найден", "err")
    row.enabled = not row.enabled
    await record_admin_action(
        session,
        actor_id=user.id,
        action="llm_provider.toggle",
        target=row.label[:80],
        detail={"enabled": row.enabled},
        ip=request.client.host if request.client else None,
    )
    return _with_msg("/app/admin", f"«{row.label}»: {'включён' if row.enabled else 'выключен'}")


@router.post("/app/admin/llm/{provider_id}/delete")
async def admin_llm_delete(request: Request, session: SessionDep, provider_id: int):
    user, admin = await _admin_guard(request, session)
    if admin.role != "owner":
        return _with_msg("/app/admin", "Роль support: доступ только для просмотра", "err")
    row = (await session.execute(select(LLMProvider).where(LLMProvider.id == provider_id))).scalar_one_or_none()
    if row is None:
        return _with_msg("/app/admin", "Провайдер не найден", "err")
    label = row.label
    await session.delete(row)
    await record_admin_action(
        session,
        actor_id=user.id,
        action="llm_provider.delete",
        target=label[:80],
        ip=request.client.host if request.client else None,
    )
    return _with_msg("/app/admin", f"«{label}» удалён")


@router.post("/app/admin/llm/{provider_id}/edit")
async def admin_llm_edit(
    request: Request,
    session: SessionDep,
    provider_id: int,
    label: Annotated[str, Form()] = "",
    base_url: Annotated[str, Form()] = "",
    api_key: Annotated[str, Form()] = "",
    models: Annotated[str, Form()] = "",
    priority: Annotated[int, Form()] = 0,
):
    user, admin = await _admin_guard(request, session)
    if admin.role != "owner":
        return _with_msg("/app/admin", "Роль support: доступ только для просмотра", "err")
    row = (await session.execute(select(LLMProvider).where(LLMProvider.id == provider_id))).scalar_one_or_none()
    if row is None:
        return _with_msg("/app/admin", "Провайдер не найден", "err")
    model_list = [m.strip() for m in models.split(",") if m.strip()]
    if not label.strip() or not base_url.startswith(("http://", "https://")) or not model_list:
        return _with_msg("/app/admin", "Укажите название, URL и модели", "err")
    row.label = label.strip()[:80]
    row.base_url = base_url.strip()[:300]
    row.models = model_list
    row.priority = priority
    if api_key:
        row.api_key_encrypted = SecretEncryptor.from_settings().encrypt(api_key)
    await record_admin_action(
        session,
        actor_id=user.id,
        action="llm_provider.edit",
        target=row.label[:80],
        detail={"base_url": row.base_url[:120], "models": model_list, "api_key": "updated" if api_key else "kept"},
        ip=request.client.host if request.client else None,
    )
    return _with_msg("/app/admin", f"«{row.label}» обновлён")


@router.post("/app/admin/users/{user_id}/activate")
async def admin_activate(
    request: Request,
    session: SessionDep,
    user_id: int,
    plan: Annotated[str, Form()] = "starter",
    months: Annotated[int, Form()] = 1,
):
    user, access, _ = await _ctx(request, session)
    user, admin = await _admin_guard(request, session)
    if admin.role != "owner":
        return _with_msg("/app/admin", "Роль support: доступ только для просмотра", "err")
    try:
        await activate_subscription(
            session,
            actor_id=user.id,
            target_user_id=user_id,
            plan=plan if plan in {"starter", "pro", "business"} else "starter",
            months=max(1, min(24, int(months))),
            ip=request.client.host if request.client else None,
        )
    except ValueError as exc:
        return _with_msg("/app/admin", str(exc), "err")
    return _with_msg("/app/admin", f"Пользователь #{user_id} активирован ({plan}, {months} мес.)")


@router.post("/app/admin/users/{user_id}/toggle")
async def admin_toggle(
    request: Request,
    session: SessionDep,
    user_id: int,
    active: Annotated[str, Form()] = "false",
):
    user, admin = await _admin_guard(request, session)
    if admin.role != "owner":
        return _with_msg("/app/admin", "Роль support: доступ только для просмотра", "err")
    target = await session.get(User, user_id)
    if target is None:
        return _with_msg("/app/admin", "Пользователь не найден", "err")
    if role_for_email(target.email) == "owner":
        return _with_msg("/app/admin", "Нельзя деактивировать owner", "err")
    target.is_active = str(active).lower() == "true"
    await record_admin_action(
        session,
        actor_id=user.id,
        action="user.reactivate" if target.is_active else "user.deactivate",
        target=f"user:{target.id}",
        detail={"is_active": target.is_active},
        ip=request.client.host if request.client else None,
    )
    return _with_msg("/app/admin", f"Пользователь #{user_id}: {'включён' if target.is_active else 'отключён'}")


@router.post("/app/admin/users/{user_id}/billing-exempt")
async def admin_toggle_billing_exempt(
    request: Request,
    session: SessionDep,
    user_id: int,
    exempt: Annotated[str, Form()] = "false",
):
    """Owner toggles billing exemption for an admin (no paywall). Only for admins."""
    user, admin = await _admin_guard(request, session)
    if admin.role != "owner":
        return _with_msg("/app/admin", "Роль support: доступ только для просмотра", "err")
    target = await session.get(User, user_id)
    if target is None:
        return _with_msg("/app/admin", "Пользователь не найден", "err")
    want_exempt = str(exempt).lower() in {"true", "1", "on", "yes", "да"}
    # Target must be an admin (has AdminUser row or is env owner). If not admin, create admin first or deny.
    admin_target = (await session.execute(select(AdminUser).where(AdminUser.email == target.email.lower()))).scalar_one_or_none()
    # Allow toggling for any user that is currently an admin OR if we want to make them exempt we auto-create admin as support?
    # But per spec: selection for which admins we remove subscription — so only existing admins.
    if admin_target is None:
        # If env owner without DB row, create it
        env_role = role_for_email(target.email)
        if env_role is None:
            return _with_msg("/app/admin", "Пользователь не является админом — сначала назначьте роль support/owner", "err")
        admin_target = AdminUser(email=target.email.lower(), role=env_role, billing_exempt=want_exempt)
        session.add(admin_target)
    else:
        admin_target.billing_exempt = want_exempt
    await session.commit()
    await record_admin_action(
        session,
        actor_id=user.id,
        action="admin_billing_exempt.enable" if want_exempt else "admin_billing_exempt.disable",
        target=target.email,
        detail={"billing_exempt": want_exempt, "role": admin_target.role},
        ip=request.client.host if request.client else None,
    )
    state = "включена (без подписки)" if want_exempt else "выключена (подписка нужна)"
    return _with_msg("/app/admin", f"Подписка для {target.email}: {state}")
