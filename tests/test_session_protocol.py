"""``SessionLike`` accepts aiohttp sessions and duck-typed wrappers.

CI runs ``mypy`` over this module too, so the assignments below are the
real assertion; the runtime checks just exercise the same shapes.
"""

from __future__ import annotations

from typing import Any

import aiohttp

from aioratio import RatioClient, SessionLike


class _DuckSession:
    """Not a ClientSession subclass; loosely typed like a guard wrapper."""

    async def close(self) -> None:
        return None

    def request(self, method: str, url: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    def post(self, url: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


async def test_client_session_satisfies_protocol() -> None:
    async with aiohttp.ClientSession() as real:
        like: SessionLike = real
        client = RatioClient(session=like)
        assert client._session is real


async def test_duck_typed_session_accepted() -> None:
    duck = _DuckSession()
    client = RatioClient(session=duck)
    assert client._session is duck
    await client.close()
    # A supplied session is never closed by the client.
    assert client._session is None
