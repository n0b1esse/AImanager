from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from wb_web.ai.models import GenerationResult, TokenUsage
from wb_web.db.base import get_sessionmaker
from wb_web.db.models import Review, Shop, Subscription, User
from wb_web.worker import process_generation_queue, publish_sweep


class StubProvider:
    name = "stub"
    model = "stub-1"

    async def generate(self, context, profile):
        return GenerationResult(
            text="Спасибо за отзыв! Нам важно ваше мнение.",
            provider=self.name,
            model=self.model,
            usage=TokenUsage(input_tokens=3, output_tokens=4, total_tokens=7),
        )


async def _seed(
    email: str,
    *,
    mode: str,
    automation_paused: bool = False,
    review_state: str = "new",
    generated_text: str = "Спасибо за отзыв! Мы учли ваше замечание.",
):
    sm = get_sessionmaker()
    async with sm() as session:
        user = User(email=email, trial_ends_at=datetime.now(UTC) + timedelta(days=7))
        session.add(user)
        await session.flush()
        session.add(
            Subscription(
                user_id=user.id,
                plan="trial",
                status="active",
                provider="manual",
                current_period_end=user.trial_ends_at,
            )
        )
        await session.flush()
        shop = Shop(
            owner_id=user.id,
            name=f"w-{email}",
            wb_token_encrypted="enc",
            mode=mode,
            automation_paused=automation_paused,
            ai_provider="ollama",
            ai_model="stub-1",
        )
        session.add(shop)
        await session.flush()
        review = Review(
            shop_id=shop.id, wb_review_id=f"wb-{email}", state=review_state,
            text="Всё хорошо", rating=5, generated_text=generated_text,
        )
        session.add(review)
        await session.commit()
        return shop.id, review.id


@pytest.mark.asyncio
async def test_semi_auto_shop_generates(monkeypatch) -> None:
    monkeypatch.setattr(
        "wb_web.ai.generate.build_provider_for_shop",
        lambda shop, **kwargs: StubProvider(),
    )
    _, review_id = await _seed("semi-a@example.com", mode="semi")

    generated = await process_generation_queue(max_items=5)
    assert generated == 1

    sm = get_sessionmaker()
    async with sm() as session:
        review = (
            await session.execute(select(Review).where(Review.id == review_id))
        ).scalar_one()
        assert review.state == "generated"
        assert review.generated_text
        assert review.ai_tokens_total == 7


@pytest.mark.asyncio
async def test_manual_shop_not_processed(monkeypatch) -> None:
    monkeypatch.setattr(
        "wb_web.ai.generate.build_provider_for_shop",
        lambda shop, **kwargs: StubProvider(),
    )
    _, review_id = await _seed("manual-a@example.com", mode="manual")
    assert await process_generation_queue(max_items=5) == 0

    sm = get_sessionmaker()
    async with sm() as session:
        review = (
            await session.execute(select(Review).where(Review.id == review_id))
        ).scalar_one()
        assert review.state == "new"


@pytest.mark.asyncio
async def test_paused_shop_not_processed(monkeypatch) -> None:
    monkeypatch.setattr(
        "wb_web.ai.generate.build_provider_for_shop",
        lambda shop, **kwargs: StubProvider(),
    )
    _, review_id = await _seed("paused-a@example.com", mode="auto", automation_paused=True)
    assert await process_generation_queue(max_items=5) == 0


class FakePublisherClient:
    def __init__(self) -> None:
        self.closed = False
        self.remote: dict[str, dict] = {}

    async def aclose(self) -> None:
        self.closed = True

    async def get_review(self, wb_review_id: str) -> dict:
        return {"id": wb_review_id, "answer": self.remote.get(wb_review_id)}

    async def post_answer(self, wb_review_id: str, text: str) -> None:
        self.remote[wb_review_id] = {"text": text, "state": "published"}


@pytest.mark.asyncio
async def test_worker_publishes_approved_review(monkeypatch) -> None:
    """P0-2: the worker must actually publish, not return 'claimed_no_client'."""
    client = FakePublisherClient()
    monkeypatch.setattr("wb_web.worker.build_publisher_for_shop", lambda shop: (client, client))
    _, review_id = await _seed("pub-a@example.com", mode="auto", review_state="approved")

    assert await publish_sweep() == "published"

    sm = get_sessionmaker()
    async with sm() as session:
        review = (await session.execute(select(Review).where(Review.id == review_id))).scalar_one()
        assert review.state == "published"
        assert review.publication_marker == f"aim:{review.shop_id}:wb-pub-a@example.com"
    assert client.closed is True


@pytest.mark.asyncio
async def test_worker_reclaims_stale_publishing_review(monkeypatch) -> None:
    """P0-2: an ambiguous timeout must be reconciled, not wedged forever."""
    client = FakePublisherClient()
    monkeypatch.setattr("wb_web.worker.build_publisher_for_shop", lambda shop: (client, client))
    _, review_id = await _seed("pub-b@example.com", mode="auto", review_state="publishing")
    sm = get_sessionmaker()
    async with sm() as session:
        review = (await session.execute(select(Review).where(Review.id == review_id))).scalar_one()
        review.claimed_at = datetime.now(UTC) - timedelta(minutes=10)
        review.claim_expires_at = datetime.now(UTC) - timedelta(minutes=8)
        await session.commit()

    assert await publish_sweep() == "published"
    async with sm() as session:
        review = (await session.execute(select(Review).where(Review.id == review_id))).scalar_one()
        assert review.state == "published"


@pytest.mark.asyncio
async def test_worker_kill_switch_blocks_publish(monkeypatch) -> None:
    """P2-9: admin kill switch must halt auto-publishing too."""
    client = FakePublisherClient()
    monkeypatch.setattr("wb_web.worker.build_publisher_for_shop", lambda shop: (client, client))
    _, review_id = await _seed(
        "pub-c@example.com", mode="auto", automation_paused=True, review_state="approved"
    )
    assert await publish_sweep() == "skipped_inactive_shop"
    async with get_sessionmaker()() as session:
        review = (await session.execute(select(Review).where(Review.id == review_id))).scalar_one()
        assert review.state == "approved"
        assert review.claimed_at is None
