"""Build a marketplace publisher bound to a shop (WB or Ozon).

Returns the object implementing ``WBReviewsClient`` plus the underlying HTTP client,
which the caller MUST close in a ``finally`` block. Kept separate from
``queue.publish`` to avoid a circular import with the marketplace adapters.
"""

from __future__ import annotations

from typing import Any

from wb_web.db.models import Shop
from wb_web.queue.publish import WBReviewsClient


def build_publisher_for_shop(shop: Shop) -> tuple[WBReviewsClient, Any]:
    """Return (publisher, client_to_close) for the shop's marketplace."""
    if shop.marketplace == "ozon":
        from wb_web.ozon.adapter import OzonReviewsAdapter
        from wb_web.ozon.client import OzonClient

        client = OzonClient.from_shop(shop)
        return OzonReviewsAdapter(client), client

    from wb_web.wb.adapter import WBReviewsAdapter
    from wb_web.wb.sync import build_client_for_shop

    client = build_client_for_shop(shop)
    return WBReviewsAdapter(client), client
