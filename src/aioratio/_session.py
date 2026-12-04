"""Structural type for the HTTP session aioratio needs."""

from __future__ import annotations

from types import TracebackType
from typing import Any, Protocol

import aiohttp


class _ResponseContext(Protocol):
    """Async context manager yielding an :class:`aiohttp.ClientResponse`."""

    async def __aenter__(self) -> aiohttp.ClientResponse: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> object: ...


class SessionLike(Protocol):
    """The subset of :class:`aiohttp.ClientSession` aioratio calls.

    :class:`aiohttp.ClientSession` satisfies this, as does any duck-typed
    wrapper (for example an outbound-URL guard) that provides these methods.
    Keyword arguments are listed explicitly (not ``**kwargs``) because
    ``ClientSession`` does not accept arbitrary keywords.
    """

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = ...,
        json: Any = ...,
        headers: dict[str, str] = ...,
        timeout: aiohttp.ClientTimeout = ...,
    ) -> _ResponseContext: ...

    def post(
        self,
        url: str,
        *,
        headers: dict[str, str] = ...,
        json: Any = ...,
        timeout: aiohttp.ClientTimeout = ...,
    ) -> _ResponseContext: ...

    async def close(self) -> Any: ...
