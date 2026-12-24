"""BLE transport abstraction.

``BleTransport`` is a thin protocol around the GATT operations the IPC client
needs. Production uses ``BleakBleTransport``, which delegates to
``bleak_retry_connector.establish_connection`` for resilient connects with
retry/backoff. Tests substitute a ``FakeBleTransport``.

The transport is intentionally minimal: connect/disconnect, version-byte read,
RX-characteristic write, and a single TX-notify callback hook. Everything else
(framing, transactions, protocol gating) lives one layer up in ``BleClient``.

Pair-and-retry: ESPHome ``bluetooth_proxy`` keeps its ``is_paired_`` flag
per-connection. After the first connection bonds (LTK persisted in proxy
NVS), each *subsequent* connection still issues GATT ops with
``ESP_GATT_AUTH_REQ_NONE`` and is rejected with
``status=15`` (insufficient encryption). The proxy only restarts encryption
from the stored LTK when ``bluetooth_device_pair`` arrives on the *live*
connection — which ``bleak.BleakClient.pair()`` translates to. So every GATT
op here is wrapped in a single pair-and-retry on bond-required, run on the
same ``BleakClient`` (and therefore the same proxy connection) that the read
is happening on.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, runtime_checkable

from ..exceptions import RatioBleConnectionError
from .const import RX_CHAR_UUID, TX_CHAR_UUID, VERSION_CHAR_UUID

if TYPE_CHECKING:  # pragma: no cover — bleak is optional at runtime
    from bleak import BleakClient
    from bleak.backends.device import BLEDevice


TxCallback = Callable[[bytes], None]

T = TypeVar("T")


# Substrings that BlueZ / bleak / bleak_esphome surface when a peer rejects
# GATT access for lack of an SMP bond. Matched against ``str(exc).lower()``
# because the concrete exception class varies between bleak backends
# (BleakError, BleakDBusError, OSError, BleakGATTProtocolError ...).
_BOND_REQUIRED_MARKERS = (
    "insufficient authentication",
    "insufficient encryption",
    "insufficient encryption key size",
    "att error: 0x05",  # insufficient authentication
    "att error: 0x0f",  # insufficient encryption
    "att error: 0x0c",  # insufficient encryption key size
    "error=5 ",  # bleak_esphome wording (handle=N error=5 description=...)
    "error=15 ",
    "not paired",
)


def _looks_like_bond_required(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _BOND_REQUIRED_MARKERS)


DisconnectedCallback = Callable[[], None]


@runtime_checkable
class BleTransport(Protocol):
    """Minimal GATT surface ``BleClient`` depends on."""

    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def read_version(self) -> int: ...
    async def write_rx(self, payload: bytes) -> None: ...
    def set_tx_callback(self, cb: TxCallback) -> None: ...
    def set_disconnected_callback(self, cb: DisconnectedCallback | None) -> None: ...


class BleakBleTransport:
    """Production transport. Connects via ``bleak_retry_connector`` for resilience.

    ``connect_timeout`` limits each connection attempt, not the whole
    ``connect()`` call. ``bleak_retry_connector`` also caps an attempt at 60 s.
    """

    def __init__(
        self,
        device: BLEDevice,
        *,
        name: str = "ratio-charger",
        connect_timeout: float = 20.0,
        max_attempts: int = 3,
        disconnected_callback: DisconnectedCallback | None = None,
    ) -> None:
        self._device = device
        self._name = name
        self._connect_timeout = connect_timeout
        self._max_attempts = max_attempts
        self._client: BleakClient | None = None
        self._tx_cb: TxCallback | None = None
        self._disconnected_cb: DisconnectedCallback | None = disconnected_callback
        self._notify_active = False

    async def connect(self) -> None:
        client = self._client
        if client is None or not client.is_connected:
            await self._release_dropped_client()
            client = await self._establish()
            self._client = client
        if self._notify_active:
            return
        try:
            await self._subscribe(client)
            if not client.is_connected:
                raise RatioBleConnectionError("link dropped while subscribing to notifications")
        except BaseException:
            # Includes cancellation: nobody else knows this link is open.
            try:
                await self.disconnect()
            except Exception:  # the original error matters more
                pass
            raise
        self._notify_active = True

    async def _establish(self) -> BleakClient:
        from bleak_retry_connector import (
            BleakClientWithServiceCache,
            establish_connection,
        )

        connect_timeout = self._connect_timeout

        # ``establish_connection`` passes a hard-coded 20 s ``timeout`` to every
        # ``client.connect()`` attempt and offers no parameter for it, but it
        # does take the client class. Defined here, not at module level, so it
        # derives from Home Assistant's patched class when there is one.
        class _Client(BleakClientWithServiceCache):
            async def connect(self, **kwargs: Any) -> None:
                await super().connect(**{**kwargs, "timeout": connect_timeout})

        return await establish_connection(
            _Client,
            self._device,
            self._name,
            max_attempts=self._max_attempts,
            use_services_cache=True,
            disconnected_callback=self._on_bleak_disconnect,
        )

    async def _subscribe(self, client: BleakClient) -> None:
        def on_notify(_sender: object, data: bytearray) -> None:
            # A late notification from a replaced client must not reach the
            # connection that replaced it.
            if client is self._client:
                self._on_notify(_sender, data)

        await self._with_pair_retry(lambda: client.start_notify(TX_CHAR_UUID, on_notify))

    async def _release_dropped_client(self) -> None:
        """Free a dropped client's resources (BlueZ: its D-Bus connection)."""
        client, self._client = self._client, None
        self._notify_active = False
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception:  # the link is already gone
            pass
        except BaseException:
            # Cancelled mid-release: keep the client so it can be retried.
            self._client = client
            raise

    async def disconnect(self) -> None:
        client = self._client
        if client is None:
            return
        try:
            if self._notify_active:
                self._notify_active = False
                try:
                    await client.stop_notify(TX_CHAR_UUID)
                except Exception:  # noqa: BLE001
                    # already torn down — fall through to disconnect
                    pass
        finally:
            # Even when the link is already down: bleak frees its own resources
            # (BlueZ: the D-Bus connection) only here.
            await client.disconnect()
        # Reached only on success, so an interrupted disconnect can be retried.
        if self._client is client:
            self._client = None

    async def read_version(self) -> int:
        client = self._client
        assert client is not None
        raw = await self._with_pair_retry(lambda: client.read_gatt_char(VERSION_CHAR_UUID))
        data = bytes(raw)
        if not data:
            raise ValueError("Version characteristic read returned empty payload")
        return data[0]

    async def write_rx(self, payload: bytes) -> None:
        client = self._client
        assert client is not None
        await self._with_pair_retry(
            lambda: client.write_gatt_char(RX_CHAR_UUID, payload, response=False)
        )

    async def _with_pair_retry(self, op: Callable[[], Awaitable[T]]) -> T:
        """Run ``op``; on bond-required, ``pair()`` once and retry exactly once.

        Pair MUST run on the same underlying ``BleakClient`` as ``op`` so that
        the ESPHome proxy's per-connection ``is_paired_`` flag flips to true
        before the retry. A separate ``BleakClient`` would pair successfully
        but not affect the connection that does the read.

        Errors from ``pair()`` itself (``NotImplementedError`` if the proxy
        lacks the PAIRING feature flag, ``BleakError`` if the charger rejects
        SMP) are propagated unchanged — caller decides how to surface them.
        """
        client = self._client
        try:
            return await op()
        except Exception as exc:  # noqa: BLE001 — wide net, narrowed by marker check
            if not _looks_like_bond_required(exc):
                raise
        assert client is not None
        await client.pair()
        return await op()

    def set_tx_callback(self, cb: TxCallback) -> None:
        self._tx_cb = cb

    def set_disconnected_callback(self, cb: DisconnectedCallback | None) -> None:
        self._disconnected_cb = cb

    def _on_notify(self, _sender: object, data: bytearray) -> None:
        cb = self._tx_cb
        if cb is not None:
            cb(bytes(data))

    def _on_bleak_disconnect(self, client: BleakClient) -> None:
        # Failed attempts inside ``establish_connection`` and clients that have
        # since been replaced report here too; neither is the current link.
        if client is not self._client:
            return
        self._notify_active = False
        # Strip the BleakClient arg — our public callback shape is no-arg so it
        # matches the protocol regardless of underlying backend.
        cb = self._disconnected_cb
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001 — user callback
                pass


__all__ = [
    "BleTransport",
    "BleakBleTransport",
    "DisconnectedCallback",
    "TxCallback",
    "_looks_like_bond_required",
]
