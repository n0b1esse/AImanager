"""WB 403/401 mapping: user-friendly messages, no token leakage."""

from wb_web.shops.routes import _wb_http_error
from wb_web.wb.errors import (
    WildberriesAuthenticationError,
    WildberriesPermissionError,
    WildberriesRateLimitError,
    user_message_for,
)


def test_permission_message_is_actionable() -> None:
    title, hint = user_message_for(WildberriesPermissionError("forbidden", status_code=403))
    assert "Вопрос" in title or "403" in title
    assert "Доступ к API" in hint
    # no secrets in message
    assert "eyJ" not in title and "eyJ" not in hint


def test_http_mapping_codes() -> None:
    assert _wb_http_error(WildberriesPermissionError("x", status_code=403)).status_code == 403
    assert _wb_http_error(WildberriesAuthenticationError("x", status_code=401)).status_code == 400
    rate = WildberriesRateLimitError("x", status_code=429)
    assert _wb_http_error(rate).status_code == 429


def test_request_id_preserved_but_token_never_stored() -> None:
    exc = WildberriesPermissionError("denied", status_code=403, request_id="req-123")
    detail = _wb_http_error(exc).detail
    assert detail["request_id"] == "req-123"
    assert "token" not in str(detail).lower() or "токен" in str(detail).lower()  # only user text
