"""Tests for how _CloudTransport and CognitoSrpAuth handle 401s together."""

from __future__ import annotations

import asyncio
import time
from typing import Any, cast

import pytest

from aioratio._transport import _CloudTransport
from aioratio.auth import CognitoSrpAuth
from aioratio.exceptions import RatioAuthError
from aioratio.token_store import MemoryTokenStore, TokenBundle

REQUESTS = 5


class _Response:
    headers = {"Content-Type": "application/json"}

    def __init__(self, session: _Session, token: str) -> None:
        self._session = session
        self._token = token
        self.status = 0

    async def __aenter__(self) -> _Response:
        self.status = await self._session.answer(self._token)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def read(self) -> bytes:
        return b"{}"


class _Session:
    """Ratio API stand-in: subclasses choose the status for each token."""

    def __init__(self) -> None:
        self.tokens: list[str] = []

    def request(self, method: str, url: str, *, headers: dict[str, str], **kw: Any) -> _Response:
        token = headers["Authorization"].removeprefix("Bearer ")
        self.tokens.append(token)
        return _Response(self, token)

    async def answer(self, token: str) -> int:
        raise NotImplementedError


async def _make(session: _Session) -> tuple[_CloudTransport, list[str]]:
    """Return a transport on real auth, and the flow of each Cognito call made."""
    store = MemoryTokenStore()
    await store.save(
        TokenBundle(
            access_token="T0", id_token="ID", refresh_token="R", expires_at=time.time() + 1000
        )
    )
    auth = CognitoSrpAuth(email="u", password="p", token_store=store, session=None)
    flows: list[str] = []

    async def cognito(target: str, body: dict[str, Any]) -> dict[str, Any]:
        flows.append(body["AuthFlow"])
        await asyncio.sleep(0)
        return {"AuthenticationResult": {"AccessToken": f"T{len(flows)}", "ExpiresIn": 3600}}

    auth._cognito_call = cast(Any, cognito)
    return _CloudTransport(auth=auth, session=cast(Any, session)), flows


async def test_interleaved_401s_refresh_once() -> None:
    """Each 401 for T0 lands after the previous request already refreshed."""

    class Interleaved(_Session):
        def __init__(self) -> None:
            super().__init__()
            self.all_sent = asyncio.Event()
            self.rejected = 0

        async def answer(self, token: str) -> int:
            if token != "T0":
                return 200
            index = self.rejected
            self.rejected += 1
            if self.rejected == REQUESTS:
                self.all_sent.set()
            await self.all_sent.wait()
            if index:
                await asyncio.wait([tasks[index - 1]])
            return 401

    session = Interleaved()
    transport, flows = await _make(session)
    tasks = [asyncio.create_task(transport.request("GET", "/x")) for _ in range(REQUESTS)]
    async with asyncio.timeout(5):
        assert await asyncio.gather(*tasks) == [{}] * REQUESTS

    assert flows == ["REFRESH_TOKEN_AUTH"]
    assert session.tokens == ["T0"] * REQUESTS + ["T1"] * REQUESTS


async def test_simultaneous_401s_refresh_once() -> None:
    class Simultaneous(_Session):
        async def answer(self, token: str) -> int:
            await asyncio.sleep(0)
            return 401 if token == "T0" else 200

    transport, flows = await _make(Simultaneous())
    await asyncio.gather(*(transport.request("GET", "/x") for _ in range(REQUESTS)))
    assert flows == ["REFRESH_TOKEN_AUTH"]


async def test_still_401_after_refresh_raises_auth_error() -> None:
    class AlwaysRejected(_Session):
        async def answer(self, token: str) -> int:
            return 401

    session = AlwaysRejected()
    transport, flows = await _make(session)
    with pytest.raises(RatioAuthError, match="after refresh"):
        await transport.request("GET", "/x")
    assert session.tokens == ["T0", "T1"]
    assert flows == ["REFRESH_TOKEN_AUTH"]
