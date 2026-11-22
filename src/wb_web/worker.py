"""Background worker: generate replies and publish them idempotently.

The publisher is built from the claimed review's shop (WB or Ozon) at claim time,
so the auto-publish path is live instead of dormant. Run:

    python -m wb_web.worker [--interval 5]
"""

from __future__ import annotations

import argparse
import asyncio
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from wb_web.ai.generate import generate_for_review
from wb_web.billing.access import compute_access
from wb_web.core.events import track, zero_edit_meta
from wb_web.core.http import close_http_client
from wb_web.db.base import get_sessionmaker
from wb_web.db.models import Review, Shop, Subscription, User
from wb_web.queue import claim_next_task, publish_review
from wb_web.queue.factory import build_publisher_for_shop

logger = logging.getLogger("wb_web.worker")


async def _release_claim(session: AsyncSession, review: Review) -> None:
    """Give a claimed row back immediately instead of waiting out the lease."""
    review.claimed_at = None
    review.claim_expires_at = None
    review.claim_token = None
    await session.commit()


async def _shop_has_access(session: AsyncSession, shop: Shop) -> bool:
    """P1-5: automated paths must respect the same billing gate as web routes."""
    user = await session.get(User, shop.owner_id)
    if user is None or not user.is_active:
        return False
    subscription = (
        await session.execute(select(Subscription).where(Subscription.user_id == user.id))
    ).scalar_one_or_none()
    return compute_access(user, subscription).allowed


async def publish_sweep() -> str | None:
    """Claim one review, build the right marketplace adapter, publish, close it."""
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        review = await claim_next_task(session, lease_seconds=120)
        if review is None:
            return None
        shop = await session.get(Shop, review.shop_id)
        if shop is None or not shop.is_active or shop.automation_paused:
            # P2-9: admin kill switch and deactivated shops halt auto-publishing.
            await _release_claim(session, review)
            return "skipped_inactive_shop"
        if not await _shop_has_access(session, shop):
            await _release_claim(session, review)
            return "skipped_no_access"
        publisher, client = build_publisher_for_shop(shop)
        try:
            result = await publish_review(session, review, publisher)
            if result.outcome in ("published", "remote_already_answered"):
                await track(
                    session,
                    event="review.published",
                    user_id=shop.owner_id,
                    shop_id=shop.id,
                    meta=zero_edit_meta(review.ai_raw_text, review.generated_text),
                )
            logger.info(
                "publish attempt finished",
                extra={"review_id": review.id, "action": result.outcome},
            )
            return result.outcome
        finally:
            await client.aclose()


async def process_generation_queue(max_items: int = 3) -> int:
    """Generate replies for new reviews in semi/auto shops with live access."""
    sessionmaker = get_sessionmaker()
    generated = 0
    async with sessionmaker() as session:
        rows = (
            await session.execute(
                select(Review)
                .join(Shop, Shop.id == Review.shop_id)
                .where(
                    Review.state == "new",
                    Shop.mode.in_(("semi", "auto")),
                    Shop.is_active.is_(True),
                    Shop.automation_paused.is_(False),
                )
                .order_by(Review.id)
                .limit(max_items)
            )
        ).scalars().all()
        for review in rows:
            shop = await session.get(Shop, review.shop_id)
            if shop is None or not await _shop_has_access(session, shop):
                continue
            try:
                await generate_for_review(session, shop, review)
                generated += 1
                logger.info(
                    "generated reply",
                    extra={"review_id": review.id, "action": "generated"},
                )
            except Exception as exc:  # noqa: BLE001 — keep the batch alive
                logger.warning(
                    "generation failed",
                    extra={"review_id": review.id, "status": type(exc).__name__},
                )
    return generated


async def run_once() -> str:
    generated = await process_generation_queue(3)
    published = await publish_sweep()
    return f"generated={generated} published={published}"


async def main_loop(interval: float) -> None:
    logger.info("worker started", extra={"action": "worker_start"})
    while True:
        try:
            await run_once()
        except Exception:  # noqa: BLE001 — worker must survive bad iterations
            logger.exception("worker iteration failed")
        await asyncio.sleep(interval)


def main() -> int:
    parser = argparse.ArgumentParser(description="Авто-ответчик background worker")
    parser.add_argument("--interval", type=float, default=5.0)
    args = parser.parse_args()
    try:
        asyncio.run(main_loop(args.interval))
    except KeyboardInterrupt:
        logger.info("worker stopped", extra={"action": "worker_stop"})
    finally:
        asyncio.run(close_http_client())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
