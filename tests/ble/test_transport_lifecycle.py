"""``BleakBleTransport`` connection lifecycle against a stand-in bleak client."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import bleak_retry_connector
import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from aioratio.ble.client import BleClient
from aioratio.ble.transport import BleakBleTransport
from aioratio.exceptions import RatioBleConnectionError


class FakeBleakClient:
    """Just enough of ``BleakClient`` to drive connect / notify / drop."""

    def __init__(self, disconnected_callback: Callable[[Any], None]) -> None:
        self._disconnected_callback = disconnected_callback
        self.is_connected = True
        self.disconnect_calls = 0
        self.start_notify_calls = 0
        self.stop_notify_calls = 0
        self.notify_cb: Callable[[Any, bytearray], None] | None = None
        self.start_notify_error: BaseException | None = None
        self.disconnect_error: BaseException | None = None
        self.start_notify_gate: asyncio.Event | None = None
        self.read_gate: asyncio.Event | None = None
        self.disconnect_gate: asyncio.Event | None = None

    async def start_notify(self, _uuid: str, cb: Callable[[Any, bytearray], None]) -> None:
        self.start_notify_calls += 1
        if self.start_notify_gate is not None:
            await self.start_notify_gate.wait()
        if self.start_notify_error is not None:
            raise self.start_notify_error
        self.notify_cb = cb

    async def stop_notify(self, _uuid: str) -> None:
        self.stop_notify_calls += 1

    async def read_gatt_char(self, _uuid: str) -> bytes:
        if self.read_gate is not None:
            await self.read_gate.wait()
        return b"\x06"

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        if self.disconnect_gate is not None:
            await self.disconnect_gate.wait()
        if self.disconnect_error is not None:
            raise self.disconnect_error
        if self.is_connected:
            self.drop()

    def drop(self) -> None:
        self.is_connected = False
        self._disconnected_callback(self)


class Connector:
    """Replacement for ``establish_connection`` that hands out fake clients."""

    def __init__(self) -> None:
        self.clients: list[FakeBleakClient] = []
        self.client_classes: list[type[Any]] = []
        self.prepare: Callable[[FakeBleakClient], None] = lambda _client: None

    async def __call__(
        self, client_class: type[Any], *_args: Any, **kwargs: Any
    ) -> FakeBleakClient:
        self.client_classes.append(client_class)
        client = FakeBleakClient(kwargs["disconnected_callback"])
        self.prepare(client)
        self.clients.append(client)
        return client


@pytest.fixture()
def connector(monkeypatch: pytest.MonkeyPatch) -> Connector:
    fake = Connector()
    monkeypatch.setattr(bleak_retry_connector, "establish_connection", fake)
    return fake


def _device() -> BLEDevice:
    return BLEDevice(
        "AA:BB:CC:DD:EE:FF",
        "RATIO_TEST",
        {"path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"},
    )


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_disconnect_after_remote_drop_releases_bleak_client(connector: Connector) -> None:
    calls: list[int] = []
    client = BleClient(_device(), disconnected_callback=lambda: calls.append(1))
    await client.connect()
    bleak_client = connector.clients[0]

    bleak_client.drop()
    assert client.is_connected is False
    await client.disconnect()
    await client.disconnect()

    assert bleak_client.disconnect_calls == 1
    assert bleak_client.stop_notify_calls == 0
    assert calls == [1]


async def test_disconnect_after_remote_drop_swallows_release_errors(connector: Connector) -> None:
    """The link is already gone, so a failing release is not the caller's problem."""
    client = BleClient(_device())
    await client.connect()
    connector.clients[0].drop()
    connector.clients[0].disconnect_error = BleakError("bus closed")
    await client.disconnect()
    assert connector.clients[0].disconnect_calls == 1


async def test_disconnect_before_connect_is_a_no_op(connector: Connector) -> None:
    await BleClient(_device()).disconnect()
    await BleakBleTransport(_device()).disconnect()
    assert connector.clients == []


async def test_start_notify_failure_closes_link(connector: Connector) -> None:
    def prepare(c: FakeBleakClient) -> None:
        c.start_notify_error = BleakError("no such characteristic")

    connector.prepare = prepare
    transport = BleakBleTransport(_device())
    with pytest.raises(BleakError):
        await transport.connect()
    assert connector.clients[0].disconnect_calls == 1

    connector.prepare = lambda _c: None
    await transport.connect()
    assert connector.clients[1].start_notify_calls == 1


@pytest.mark.parametrize("gate", ["start_notify_gate", "read_gate"])
async def test_cancelled_connect_closes_link(connector: Connector, gate: str) -> None:
    connector.prepare = lambda c: setattr(c, gate, asyncio.Event())
    calls: list[int] = []
    client = BleClient(_device(), disconnected_callback=lambda: calls.append(1))
    task = asyncio.create_task(client.connect())
    await _settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert connector.clients[0].disconnect_calls == 1
    assert client.is_connected is False
    assert calls == []


async def test_disconnect_finishes_cleanup_interrupted_by_second_cancel(
    connector: Connector,
) -> None:
    """HA cancels again after 2 s, then calls ``disconnect()``; that must retry."""

    def prepare(c: FakeBleakClient) -> None:
        c.read_gate = asyncio.Event()
        c.disconnect_gate = asyncio.Event()

    connector.prepare = prepare
    client = BleClient(_device())
    task = asyncio.create_task(client.connect())
    await _settle()
    task.cancel()
    await _settle()
    bleak_client = connector.clients[0]
    assert bleak_client.disconnect_calls == 1
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert bleak_client.disconnect_gate is not None
    bleak_client.disconnect_gate.set()
    await client.disconnect()
    assert bleak_client.disconnect_calls == 2
    assert bleak_client.is_connected is False


async def test_reconnect_after_drop_resubscribes_and_releases_old_client(
    connector: Connector,
) -> None:
    client = BleClient(_device())
    await client.connect()
    connector.clients[0].drop()

    await client.connect()

    assert client.is_connected is True
    assert connector.clients[0].disconnect_calls == 1
    assert connector.clients[1].start_notify_calls == 1


async def test_late_callbacks_from_old_client_do_not_touch_new_connection(
    connector: Connector,
) -> None:
    calls: list[int] = []
    transport = BleakBleTransport(_device())
    client = BleClient(transport=transport, disconnected_callback=lambda: calls.append(1))
    await client.connect()
    old = connector.clients[0]
    old.drop()
    await client.connect()
    received: list[bytes] = []
    transport.set_tx_callback(received.append)

    old._disconnected_callback(old)
    assert old.notify_cb is not None
    old.notify_cb(None, bytearray(b"stale"))

    assert client.is_connected is True
    assert calls == [1]
    assert received == []
    new = connector.clients[1]
    assert new.notify_cb is not None
    new.notify_cb(None, bytearray(b"fresh"))
    assert received == [b"fresh"]


@pytest.mark.parametrize("gate", ["start_notify_gate", "read_gate"])
async def test_drop_during_connect_fails_connect(connector: Connector, gate: str) -> None:
    connector.prepare = lambda c: setattr(c, gate, asyncio.Event())
    calls: list[int] = []
    client = BleClient(_device(), disconnected_callback=lambda: calls.append(1))
    task = asyncio.create_task(client.connect())
    await _settle()
    bleak_client = connector.clients[0]
    bleak_client.drop()
    getattr(bleak_client, gate).set()
    with pytest.raises(RatioBleConnectionError):
        await task
    assert client.is_connected is False
    assert bleak_client.disconnect_calls == 1
    assert calls == []


async def test_disconnect_during_connect_wins(connector: Connector) -> None:
    connector.prepare = lambda c: setattr(c, "read_gate", asyncio.Event())
    client = BleClient(_device())
    connecting = asyncio.create_task(client.connect())
    await _settle()
    disconnecting = asyncio.create_task(client.disconnect())
    await _settle()
    gate = connector.clients[0].read_gate
    assert gate is not None
    gate.set()
    await asyncio.gather(connecting, disconnecting)
    assert client.is_connected is False
    assert connector.clients[0].is_connected is False


async def test_connect_timeout_applies_to_each_attempt(
    connector: Connector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``establish_connection`` hard-codes 20 s per attempt; ours must win."""
    seen: list[dict[str, Any]] = []

    class RecordingClient:
        async def connect(self, **kwargs: Any) -> None:
            seen.append(kwargs)

    monkeypatch.setattr(bleak_retry_connector, "BleakClientWithServiceCache", RecordingClient)
    await BleClient(_device(), connect_timeout=7.5).connect()

    client_class = connector.client_classes[0]
    assert issubclass(client_class, RecordingClient)
    await client_class().connect(timeout=20.0, dangerous_use_bleak_cache=True)
    assert seen == [{"timeout": 7.5, "dangerous_use_bleak_cache": True}]
