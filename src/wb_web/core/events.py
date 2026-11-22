"""Product analytics events (append-only). Never breaks the request path."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from wb_web.db.models import ProductEvent

logger = logging.getLogger("wb_web.events")


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        for j, cb in enumerate(b, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def zero_edit_meta(raw_text: str | None, final_text: str | None) -> dict[str, Any]:
    """Meta for the North Star metric: was the published reply left untouched?"""
    if raw_text is None:
        return {}
    distance = _levenshtein(raw_text.strip(), (final_text or "").strip())
    return {"edit_distance": distance, "zero_edit": distance == 0}


async def track(
    session: AsyncSession,
    *,
    event: str,
    user_id: int | None = None,
    shop_id: int | None = None,
    meta: dict[str, Any] | None = None,
) -> None:
    try:
        session.add(
            ProductEvent(
                event=event[:64],
                user_id=user_id,
                shop_id=shop_id,
                event_meta=meta or {},
            )
        )
        await session.commit()
    except Exception:  # noqa: BLE001 — analytics must not break the app
        # P2-5: a failed insert leaves the session in a failed transaction state.
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001
            pass
        logger.warning("product event track failed", extra={"action": event})
