"""Command dispatch: queueing, rejection and transaction bookkeeping."""

from __future__ import annotations

import asyncio
import gc
import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from aioratio.ble.client import BleClient
from aioratio.ble.models import (
    ChargeControl,
    SolarSettingsUpdate,
    TimeSettingsUpdate,
    UserSettingsUpdate,
)
from aioratio.exceptions import (
    RatioBleConnectionError,
    RatioBleProtocolError,
    RatioBleUnsupportedCommandError,
)

from .fake_transport import FakeBleTransport

_COMMANDS: list[tuple[str, Callable[[BleClient], Awaitable[Any]]]] = [
    ("GetProductInformation", lambda c: c.get_product_information()),
    ("ChargerStatus", lambda c: c.get_charger_status()),
    ("GetChargerSensorValues", lambda c: c.get_charger_sensor_values()),
    ("ChargeControl", lambda c: c.charge_control(ChargeControl.START)),
    ("GetUserSettings", lambda c: c.get_user_settings()),
    ("SetUserSettings", lambda c: c.set_user_settings(UserSettingsUpdate())),
    ("GetSolarSettings", lambda c: c.get_solar_settings()),
    ("SetSolarSettings", lambda c: c.set_solar_settings(SolarSettingsUpdate())),
    ("GetTimeSettings", lambda c: c.get_time_settings()),
    (
        "SetTimeSettings",
        lambda c: c.set_time_settings(
            TimeSettingsUpdate(time_zone_area_location="Europe/Amsterdam", time_zone_posix="CET-1")
        ),
    ),
    ("GetNetworkStatus", lambda c: c.get_network_status()),
    ("GetOcppStatus", lambda c: c.get_ocpp_status()),
    ("GetBackendStatus", lambda c: c.get_backend_status()),
    ("WifiScan", lambda c: c.wifi_scan()),
    ("WifiConnect", lambda c: c.wifi_connect("net", "hunter2")),
]


@pytest.fixture()
def transport() -> FakeBleTransport:
    return FakeBleTransport(protocol_version=6)


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _classnames(transport: FakeBleTransport) -> list[str]:
    return [w[: w.index(b"{")].decode() for w in transport.writes]


@pytest.mark.parametrize(("name", "call"), _COMMANDS, ids=[n for n, _ in _COMMANDS])
@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ("Failed", RatioBleProtocolError),
        ("something-new", RatioBleProtocolError),
        ("unsupported", RatioBleUnsupportedCommandError),
        ("Unsupported", RatioBleUnsupportedCommandError),
    ],
)
async def test_rejected_command_raises(
    transport: FakeBleTransport,
    name: str,
    call: Callable[[BleClient], Awaitable[Any]],
    result: str,
    expected: type[Exception],
) -> None:
    transport.register_static(f"{name}Request", f"{name}Response", {"result": result})
    async with BleClient(transport=transport) as client:
        with pytest.raises(expected) as info:
            await call(client)
    assert f"{name}Request" in str(info.value)
    assert result in str(info.value)
    assert "hunter2" not in str(info.value)
    assert "aHVudGVyMg==" not in str(info.value)


async def test_success_is_case_insensitive_and_missing_result_is_tolerated(
    transport: FakeBleTransport,
) -> None:
    async with BleClient(transport=transport) as client:
        transport.register_static(
            "ChargeControlRequest", "ChargeControlResponse", {"result": "Success"}
        )
        await client.charge_control(ChargeControl.START)
        transport.register_static("SetUserSettingsRequest", "SetUserSettingsResponse", {})
        await client.set_user_settings(UserSettingsUpdate(maximum_charging_current=16))


@pytest.mark.parametrize("result", ["Failed", "Unsupported"])
async def test_poll_sensor_values_yields_failed_reads(
    transport: FakeBleTransport, result: str
) -> None:
    """Raising here would make HA's session loop reconnect forever."""
    transport.register_static(
        "GetChargerSensorValuesRequest", "GetChargerSensorValuesResponse", {"result": result}
    )
    async with BleClient(transport=transport) as client:
        seen = []
        async for resp in client.poll_sensor_values(period=0):
            seen.append(resp.result)
            if len(seen) == 2:
                break
    assert seen == [result, result]


def _register_scan(transport: FakeBleTransport, ap: Callable[[int], dict[str, Any]]) -> None:
    transport.register_static(
        "WifiScanRequest", "WifiScanResponse", {"result": "success", "numberOfFoundNetworks": 3}
    )

    def factory(req: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        return "WifiAccessPointResponse", {"transaction": req["transaction"], **ap(req["index"])}

    transport.register_response("WifiAccessPointRequest", factory)


async def test_wifi_scan_skips_rejected_access_point(transport: FakeBleTransport) -> None:
    _register_scan(
        transport,
        lambda i: {"result": "Failed"} if i == 1 else {"result": "success", "index": i},
    )
    async with BleClient(transport=transport) as client:
        assert [ap.index for ap in await client.wifi_scan()] == [0, 2]


async def test_wifi_scan_propagates_connection_errors(transport: FakeBleTransport) -> None:
    def ap(index: int) -> dict[str, Any]:
        if index == 1:
            transport.fire_remote_disconnect()
        return {"result": "success", "index": index}

    _register_scan(transport, ap)
    client = BleClient(transport=transport)
    await client.connect()
    with pytest.raises(RatioBleConnectionError):
        await client.wifi_scan()


async def test_queued_command_is_not_written_after_disconnect(
    transport: FakeBleTransport,
) -> None:
    client = BleClient(transport=transport)
    await client.connect()
    first = asyncio.create_task(client.get_charger_status())
    queued = asyncio.create_task(client.charge_control(ChargeControl.START))
    await _settle()
    transport.fire_remote_disconnect()
    results = await asyncio.gather(first, queued, return_exceptions=True)
    assert [type(r) for r in results] == [RatioBleConnectionError] * 2
    assert _classnames(transport) == ["ChargerStatusRequest"]


async def test_queued_command_is_not_written_to_a_newer_connection() -> None:
    class SlowWrite(FakeBleTransport):
        gate = asyncio.Event()

        async def write_rx(self, payload: bytes) -> None:
            await super().write_rx(payload)
            await self.gate.wait()

    transport = SlowWrite(protocol_version=6)
    transport.register_static(
        "ChargeControlRequest", "ChargeControlResponse", {"result": "success"}
    )
    client = BleClient(transport=transport)
    await client.connect()
    first = asyncio.create_task(client.get_charger_status())
    queued = asyncio.create_task(client.charge_control(ChargeControl.START))
    await _settle()
    # The first write is still in flight, holding the lock, across the reconnect.
    transport.fire_remote_disconnect()
    await client.connect()
    transport.gate.set()
    results = await asyncio.gather(first, queued, return_exceptions=True)
    assert [type(r) for r in results] == [RatioBleConnectionError] * 2
    assert _classnames(transport) == ["ChargerStatusRequest"]
    assert client.is_connected is True


async def test_decode_error_only_fails_the_request_on_the_wire(
    transport: FakeBleTransport,
) -> None:
    """A queued command either runs or errors, never both."""
    transport.register_static(
        "ChargeControlRequest", "ChargeControlResponse", {"result": "success"}
    )
    client = BleClient(transport=transport)
    await client.connect()
    first = asyncio.create_task(client.get_charger_status())
    queued = asyncio.create_task(client.charge_control(ChargeControl.START))
    await _settle()
    assert transport._tx_cb is not None
    transport._tx_cb(b"garbage\x00")
    with pytest.raises(RatioBleProtocolError):
        await first
    assert (await queued).result == "success"
    await client.disconnect()


async def test_cancelled_request_is_deregistered(transport: FakeBleTransport) -> None:
    client = BleClient(transport=transport)
    await client.connect()
    on_wire = asyncio.create_task(client.get_charger_status())
    queued = asyncio.create_task(client.charge_control(ChargeControl.START))
    await _settle()
    queued.cancel()
    on_wire.cancel()
    await asyncio.gather(on_wire, queued, return_exceptions=True)
    assert client._registry.pending_count == 0
    assert _classnames(transport) == ["ChargerStatusRequest"]
    await client.disconnect()


async def test_drop_during_failing_write_leaves_no_unretrieved_exception() -> None:
    class DropsWhileWriting(FakeBleTransport):
        async def write_rx(self, payload: bytes) -> None:
            self.fire_remote_disconnect()
            raise OSError("link lost")

    noise: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: noise.append(ctx))
    client = BleClient(transport=DropsWhileWriting(protocol_version=6))
    await client.connect()
    with pytest.raises(RatioBleConnectionError):
        await client.get_charger_status()
    gc.collect()
    await asyncio.sleep(0)
    assert noise == []


async def test_partial_frame_does_not_leak_into_next_connection(
    transport: FakeBleTransport,
) -> None:
    transport.register_static(
        "ChargeControlRequest", "ChargeControlResponse", {"result": "success"}
    )
    client = BleClient(transport=transport)
    await client.connect()
    assert transport._tx_cb is not None
    transport._tx_cb(b'ChargerStatusResponse{"trans')
    transport.fire_remote_disconnect()
    await client.connect()
    assert (await client.charge_control(ChargeControl.STOP)).result == "success"
    await client.disconnect()


@pytest.mark.parametrize(
    ("control", "wire"), [(ChargeControl.START, "start"), (ChargeControl.STOP, "stop")]
)
async def test_charge_control_wire_values(
    transport: FakeBleTransport, control: ChargeControl, wire: str
) -> None:
    transport.register_static(
        "ChargeControlRequest", "ChargeControlResponse", {"result": "success"}
    )
    async with BleClient(transport=transport) as client:
        await client.charge_control(control)
    body = json.loads(transport.writes[0][len("ChargeControlRequest") : -1])
    assert body["control"] == wire


async def test_wifi_connect_outlasts_the_general_command_timeout() -> None:
    """Joining a network is slow; the app allows 45 s for it."""
    transport = FakeBleTransport(protocol_version=6)
    client = BleClient(transport=transport, command_timeout=0.05)
    await client.connect()

    join = asyncio.create_task(client.wifi_connect("net", "hunter2"))
    await asyncio.sleep(0.15)
    assert not join.done()

    frame = transport.writes[-1]
    txn = json.loads(frame[frame.index(b"{") : -1])["transaction"]
    transport._deliver("WifiConnectResponse", {"transaction": txn, "result": "success"})
    assert (await join).result == "success"
    await client.disconnect()
