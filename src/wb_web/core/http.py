"""One shared httpx client for outbound LLM calls (P1-3).

Creating a new AsyncClient per review leaks sockets/FDs on the 1 GB VPS. The
client is created lazily and closed on app/worker shutdown.
"""

from __future__ import annotations

import httpx

_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=90.0, limits=httpx.Limits(max_connections=20))
    return _client


async def close_http_client() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None
