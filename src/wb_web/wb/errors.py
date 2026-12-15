"""Typed errors raised by the official Wildberries API integration.

The token and request headers are deliberately never stored on errors.
"""

from __future__ import annotations

from typing import Any


class WildberriesError(Exception):
    """Base class for errors safe to surface in the desktop UI.

    The token and request headers are deliberately never stored on the error.
    """

    default_message = "Wildberries API request failed"

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        request_id: str | None = None,
        details: Any = None,
    ) -> None:
        super().__init__(message or self.default_message)
        self.status_code = status_code
        self.request_id = request_id
        self.details = details


class WildberriesTransportError(WildberriesError):
    default_message = "Could not connect to Wildberries API"


class WildberriesTimeoutError(WildberriesTransportError):
    default_message = "Wildberries API request timed out"


class WildberriesBadRequestError(WildberriesError):
    default_message = "Wildberries API rejected the request"


class WildberriesAuthenticationError(WildberriesError):
    default_message = "Wildberries API token is invalid or expired"


class WildberriesPaymentRequiredError(WildberriesError):
    default_message = "Wildberries API requires payment for this operation"


class WildberriesPermissionError(WildberriesError):
    default_message = "The token does not grant access to questions and reviews"


class WildberriesNotFoundError(WildberriesError):
    default_message = "The requested Wildberries resource was not found"


class WildberriesConflictError(WildberriesError):
    default_message = "The review already has an answer"


class WildberriesValidationError(WildberriesError):
    default_message = "Wildberries API could not process the request"


class WildberriesRateLimitError(WildberriesError):
    default_message = "Wildberries API request limit was reached"

    def __init__(self, *args: Any, retry_after: float | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.retry_after = retry_after


class WildberriesServerError(WildberriesError):
    default_message = "Wildberries API is temporarily unavailable"


class WildberriesResponseError(WildberriesError):
    default_message = "Wildberries API returned an invalid response"


# Человеко-понятные тексты для UI (RU). Токен и заголовки никогда сюда не попадают.
WB_FIX_HINT = (
    "В кабинете WB → Настройки → Доступ к API создайте новый токен, "
    "отметьте категорию «Вопросы и отзывы» (feedbacks API), скопируйте целиком "
    "и вставьте заново. Старый токен с неполными правами будет давать 403."
)

WB_USER_MESSAGES: dict[str, tuple[str, str]] = {
    "WildberriesAuthenticationError": (
        "WB-токен недействителен или истёк. Создайте новый токен и вставьте заново.",
        "Проверьте, что скопировали токен целиком без пробелов, срок жизни токена WB — 180 дней.",
    ),
    "WildberriesPermissionError": (
        "Токен без доступа к «Вопросам и отзывам» (WB вернул 403). "
        "Продавец найден, но отзывы/вопросы закрыты для этого токена.",
        WB_FIX_HINT,
    ),
    "WildberriesRateLimitError": (
        "WB ограничил запросы (429). Подождите минуту и нажмите «Синхронизировать» ещё раз.",
        "Если повторяется — уменьшите частоту синхронизаций.",
    ),
    "WildberriesPaymentRequiredError": (
        "WB требует оплату за эту операцию (402).",
        "Проверьте тариф WB API в кабинете продавца.",
    ),
    "WildberriesNotFoundError": (
        "WB не нашёл ресурс (404). Возможно, отзыв уже удалён.",
        "Обновите очередь кнопкой «Синхронизировать».",
    ),
    "WildberriesConflictError": (
        "На этот отзыв уже есть ответ в WB (409).",
        "Нажмите «Синхронизировать» — статус подтянется автоматически.",
    ),
    "WildberriesValidationError": (
        "WB отклонил запрос (422). Проверьте текст ответа.",
        "Ответ должен быть 2..5000 символов.",
    ),
    "WildberriesServerError": (
        "WB временно недоступен (5xx). Попробуйте через минуту.",
        "Повтор безопасен: вставка отзывов идемпотентна.",
    ),
    "WildberriesTransportError": (
        "Нет связи с WB API. Проверьте интернет/VPS и попробуйте ещё раз.",
        "Если повторяется дольше 10 минут — смотрите логи по request_id.",
    ),
    "WildberriesTimeoutError": (
        "WB не ответил вовремя. Нажмите «Синхронизировать» ещё раз.",
        "Повтор безопасен: вставка отзывов идемпотентна.",
    ),
}


def user_message_for(exc: WildberriesError) -> tuple[str, str]:
    """Вернуть (заголовок, подсказка) для показа в UI по типу ошибки."""
    pair = WB_USER_MESSAGES.get(exc.__class__.__name__)
    if pair is not None:
        return pair
    base = str(exc) or exc.default_message
    return (f"Маркетплейс недоступен: {exc.__class__.__name__} ({base[:160]})", WB_FIX_HINT)
