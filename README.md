# aioratio

Async Python client for the [Ratio](https://www.ratio-electric.com/) EV Charging cloud API.

[![PyPI](https://img.shields.io/pypi/v/aioratio.svg)](https://pypi.org/project/aioratio/)
[![Python](https://img.shields.io/pypi/pyversions/aioratio.svg)](https://pypi.org/project/aioratio/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

## What this is

A standalone, async, dependency-light Python client for the cloud API behind
the official Ratio EV Charging mobile app. Authenticates via AWS Cognito
(USER_SRP_AUTH, plus DEVICE_SRP_AUTH when device tracking is on), persists tokens,
exposes typed dataclass models for chargers, sessions, settings, and
vehicles. Designed to be embedded in Home Assistant integrations or used
directly from scripts.

An optional `[ble]` extra adds a local Inspiro IPC BLE client
(`aioratio.BleClient`) for charger control without going through the cloud.

This is an unofficial library. Not affiliated with Ratio.

## Install

```bash
pip install aioratio
```

Requires Python 3.11+. Only runtime dep is `aiohttp>=3.9`.

## Quick start

```python
import asyncio
import aiohttp
from aioratio import RatioClient, JsonFileTokenStore

async def main() -> None:
    async with aiohttp.ClientSession() as session:
        client = RatioClient(
            email="you@example.com",
            password="...",
            token_store=JsonFileTokenStore("ratio-tokens.json"),
            session=session,
        )
        async with client:
            chargers = await client.chargers_overview()
            for c in chargers:
                print(c.serial_number, c.cloud_connection_state)

            await client.start_charge(chargers[0].serial_number,
                                      vehicle_id="<your-vehicle-id>")

asyncio.run(main())
```

The token store persists the access and refresh tokens, so subsequent runs
refresh instead of logging in again. It also stores Cognito device metadata
(DeviceKey, DeviceGroupKey, DevicePassword) when Cognito issues it, which it
currently does not (see [Cognito specifics](#cognito-specifics-notes-for-maintainers-and-llms)).

## Public API

`RatioClient` is the entry point. Construct with email + password (and
optionally a `TokenStore`), use as an async context manager.

| Method | Returns | Notes |
|---|---|---|
| `login()` | `None` | Force a fresh login. Idempotent. |
| `user_id()` | `str` | Cognito `sub` claim from the IdToken. |
| `chargers()` | `list[Charger]` | Bare charger registry. |
| `chargers_overview()` | `list[ChargerOverview]` | Aggregate status of all chargers (single call). |
| `charger_overview(serial)` | `ChargerOverview` | Single-charger full state. |
| `start_charge(serial, vehicle_id=None)` | `None` | `vehicle_id` is optional but recommended; if omitted, the client sends an empty `startCommandParameters` object. |
| `stop_charge(serial)` | `None` | |
| `user_settings(serial)` | `UserSettings` | |
| `set_user_settings(serial, settings)` | `None` | Accepts a sparse `UserSettingsUpdate` (recommended — sends only the keys you set), a `UserSettings` dataclass, or a pre-formed camelCase dict. |
| `charge_schedule(serial)` | `ChargeSchedule` | |
| `set_charge_schedule(serial, schedule)` | `None` | Takes a sparse `ChargeScheduleUpdate` (sends only the keys you set) or a pre-formed camelCase dict. Passing the `ChargeSchedule` read model raises `TypeError`. |
| `solar_settings(serial)` | `SolarSettings` | |
| `set_solar_settings(serial, settings)` | `None` | Accepts a sparse `SolarSettingsUpdate` (recommended), a `SolarSettings` dataclass, or a pre-formed camelCase dict. |
| `grant_upgrade_permission(serial, firmware_update_job_ids)` | `None` | Approve queued firmware update jobs by id. Raises `ValueError` if the list is empty. |
| `diagnostics(serial)` | `ChargerDiagnostics` | Read-only system info: hardware/firmware versions, network status (WiFi/ethernet), backend connectivity, OCPP status. |
| `ocpp_settings(serial)` | `InstallerOcppSettings` | Read installer OCPP settings including `is_change_allowed` metadata per field. |
| `set_ocpp_settings(serial, settings)` | `None` | Write OCPP settings (enabled, cpms, charge_point_identifier). Accepts a sparse `OcppSettingsUpdate` (recommended), `InstallerOcppSettings`, or a flat dict. |
| `cpms_options(serial)` | `list[CpmsConfig]` | List operator-provided CPMS choices. Returns `[]` on 403/error (operator may not expose this). |
| `session_history(...)` | `SessionHistoryPage` | Paginated; pass `next_token` to continue. |
| `vehicles()` | `list[Vehicle]` | |
| `add_vehicle(vehicle)` | `Vehicle` | |
| `remove_vehicle(vehicle_id)` | `None` | |

Errors:

- `RatioAuthError` -- credentials invalid, refresh expired, unsupported Cognito challenge. Never raised for a Cognito outage or throttling. `status` and `code` carry Cognito's HTTP status and exception type when it rejected the call.
- `RatioApiError` -- non-2xx response from the REST API, or a Cognito outage, WAF block or malformed response (see `status`). Also raised when calling methods on a closed client.
- `RatioRateLimitError` -- HTTP 429, or Cognito throttling (including "Password attempts exceeded").
- `RatioConnectionError` -- network/timeout failure.
- `RatioError` -- common base.

All public methods raise `RatioApiError("client is closed")` after `close()` has been called. User-supplied path segments (serial numbers, user IDs, vehicle IDs) are percent-encoded to prevent path traversal.

Token storage:

- `JsonFileTokenStore(path)` — atomic writes, mode 0o600.
- `MemoryTokenStore()` — for tests / ephemeral CLI use.
- `TokenStore` (ABC) — implement `load()` / `save()` / `clear()` to plug into other backends (e.g. HA's `Store` helper).

## Optional BLE support (`aioratio[ble]`)

The charger speaks Inspiro IPC (null-byte-delimited JSON) over a single BLE
GATT service. `aioratio.BleClient` is the optional local-control counterpart
to the cloud `RatioClient`.

```bash
pip install aioratio[ble]
```

Cloud-only installs do **not** pull in `bleak`; the BLE subpackage is
lazy-imported. Touching `aioratio.BleClient` without the `[ble]` extras
raises `RuntimeError` with an install hint.

### Quick start

```python
import asyncio
from aioratio import BleClient
from bleak import BleakScanner

async def main() -> None:
    device = await BleakScanner.find_device_by_address("AA:BB:CC:DD:EE:FF")
    async with BleClient(device) as client:
        info = await client.get_product_information()
        status = await client.get_charger_status()
        print(info.connectivity_controller.serial_number, status.indicators)

asyncio.run(main())
```

### Public BLE API

`BleClient` is an async context manager (`async with BleClient(device) as c:`).

Construction options:

- `BleClient(device)` — takes a `bleak.backends.device.BLEDevice`. Prefer this
  whenever you already have a `BLEDevice` in hand (e.g. any caller routing
  through a BLE proxy).
- `BleClient.from_address(address)` — convenience for scripts; scans for the
  device first.
- `BleClient.from_service_info(info)` — accepts anything carrying a `BLEDevice`
  on `.device` (duck-typed). Convenient when the caller is handed a
  discovery-record wrapper rather than the raw `BLEDevice`.

| Method | Returns | Notes |
|---|---|---|
| `connect()` / `disconnect()` | `None` | Manual lifecycle; prefer `async with`. |
| `get_product_information()` | `ProductInformationResponse` | Serial numbers, firmware/hardware versions. |
| `get_charger_status()` | `ChargerStatusResponse` | Cloud-connection state + charging indicators. |
| `get_charger_sensor_values()` | `ChargerSensorValuesResponse` | Live per-phase V/I. Voltages are deciV; use `voltage_phase_{1,2,3}_volts` / `current_phase_{1,2,3}_amps`. |
| `charge_control(control)` | `ChargeControlResponse` | `ChargeControl.START` / `STOP`. |
| `get_user_settings()` / `set_user_settings(update)` | … | Get returns `SettableValue`-wrapped fields (`{value, isChangeAllowed, allowedValues?, lowerLimit?, upperLimit?}`); set takes a flat `UserSettingsUpdate`. |
| `get_solar_settings()` / `set_solar_settings(update)` | … | Same shape asymmetry. |
| `get_time_settings()` / `set_time_settings(update)` | … | Same shape asymmetry. |
| `get_network_status()` | `NetworkStatusResponse` | Wi-Fi / ethernet / IPv4 detail. SSID is base64 on the wire, decoded on `.ssid`. |
| `get_ocpp_status()` / `get_backend_status()` | … | `central_system` / `url` are base64 on the wire, decoded on the property. |
| `wifi_scan()` | `list[WifiAccessPoint]` | Triggers a scan and follows up with one `WifiAccessPointRequest` per AP. |
| `wifi_connect(ssid, password)` | `WifiConnectResponse` | Pass plain text; SSID and password are base64-encoded for you, as in the app source. The password encoding has not been captured on hardware. Waits at least 45 s for the join. |

Each command is gated against the charger's reported Inspiro IPC protocol
version (read from the Version characteristic on connect); calls below the
minimum raise `RatioBleUnsupportedCommandError` before any wire write.

A response whose `result` is not `success` raises: `RatioBleUnsupportedCommandError`
for `unsupported`, otherwise `RatioBleProtocolError`. The exception is
`poll_sensor_values()`, which yields a rejected read (check `.result`) so chargers
without sensor support do not cause reconnect loops.

After a remote drop, call `disconnect()` or `connect()` again: the transport holds
OS resources until then. `connect_timeout` applies to each connection attempt.

### Discovery

Chargers advertise with manufacturer ID `0x0BFF` (3071) and a local name
prefixed `RATIO_`. `parse_advertisement` accepts the same shape as
`bleak.backends.scanner.AdvertisementData` and returns `None` for non-Ratio
adverts:

```python
from aioratio.ble import parse_advertisement

adv = parse_advertisement(adv_data.local_name, adv_data.manufacturer_data)
if adv is not None:
    print(adv.local_name, hex(adv.manufacturer_byte))
```

Home Assistant's `BluetoothServiceInfoBleak` exposes `.name` (not
`.local_name`) and `.manufacturer_data` — use `parse_service_info` to skip
the field re-mapping in `async_step_bluetooth`:

```python
from aioratio.ble import parse_service_info

adv = parse_service_info(discovery_info)
```

Note: the advertised manufacturer byte is **not** the IPC protocol version.
One charger advertises `0x03` but reports `0x06` (BASELINE_4_0_0) on the
Version characteristic — read the characteristic for the authoritative value.

### Bonding and errors

The charger requires an SMP-bonded link before any GATT operation; the
Version characteristic read returns *Insufficient Authentication* until the
bond exists. Pairing uses a per-device PIN printed in the charger
documentation, so `BleClient` does not auto-bond — the caller is responsible
for bonding before `connect()` succeeds (BlueZ pairing agent on Linux, OS
pairing dialog on Windows / macOS).

When the GATT op fails for lack of a bond, `BleClient.connect()` raises
`RatioBleNotBondedError` (a `RatioBleError` subclass), distinct from the
generic `RatioBleConnectionError`, so callers can distinguish "needs pairing"
from "lost the link":

- `RatioBleError` — common base for the optional BLE client.
- `RatioBleConnectionError` — transport-level failure (scan, connect, GATT).
- `RatioBleNotBondedError` — peer rejected GATT for lack of a bond.
- `RatioBleProtocolError` — Inspiro IPC framing error, or the charger rejected the command.
- `RatioBleUnsupportedCommandError` — command below the charger's protocol
  version, or reported as unsupported by the charger.

`scripts/ble_smoke.py` walks the priority reads against a real charger
(excluded from the wheel).

## Architecture

```
+-------------------+       +-----------------+       +------------+
|   RatioClient     |  -->  | _CloudTransport |  -->  | aiohttp    |
|  (public façade)  |       |  (private)      |       +------------+
+-------------------+       +-----------------+
        |                           |
        |                           v 401 retry once via auth
        v
+-------------------+       +-----------------+
| CognitoSrpAuth    |  -->  | TokenStore      |
| USER_SRP +        |       | (Memory/JSON)   |
| DEVICE_SRP +      |       +-----------------+
| REFRESH_TOKEN     |
+-------------------+
        |
        v
+-------------------+
| srp.py            |
| Cognito SRP-6a    |
+-------------------+
```

Files under `src/aioratio/`:

- `client.py` — public `RatioClient` async context manager.
- `_transport.py` -- private aiohttp transport. 401 -> invalidate_access_token -> retry once.
- `auth.py` -- `CognitoSrpAuth` driver: USER_SRP first-login, ConfirmDevice + UpdateDeviceStatus, REFRESH_TOKEN_AUTH (with rotation handling), DEVICE_SRP_AUTH second-login. Refresh serialised via `asyncio.Lock`. Accepts a `timeout` parameter (default 30s) for Cognito HTTP calls. Exposes `invalidate_access_token(rejected_token=None)` to force a refresh on the next access; passing the rejected token makes concurrent 401s share one refresh.
- `srp.py` — pure-Python Cognito SRP-6a (3072-bit MODP, `Caldera Derived Key` HKDF, Java-style timestamp). Uses Java `BigInteger.toByteArray()` (`padHex`) semantics throughout — variable length with `0x00` sign byte when high bit set. Both `UserSrp` and `DeviceSrp` variants.
- `token_store.py` — `TokenBundle` dataclass + `TokenStore` ABC + `MemoryTokenStore` + `JsonFileTokenStore` (atomic write).
- `models/` — dataclasses derived from APK DTOs: `Charger`, `ChargerOverview`, `ChargerStatus`, `UserSettings`, `ChargeSchedule`, `SolarSettings`, `InstallerOcppSettings`, `CpmsConfig`, `ChargerDiagnostics`, `Session`, `SessionHistoryPage`, `Vehicle`, plus nested types. All have a `from_dict()` classmethod tolerant of unknown fields. `InstallerOcppSettings.to_dict()` emits the flat PUT shape; `ChargerDiagnostics` and `ChargeSchedule` are read-only (no `to_dict`). Writes should go through the sparse `*Update` DTOs.
- `exceptions.py`, `const.py`.

## Cognito specifics (notes for maintainers and LLMs)

The Ratio user pool uses `USER_SRP_AUTH` with no client secret. Pool `eu-west-1_mH4sFjLoF`, client `78cs05mc0hc5ibqv1tui22n962`, region `eu-west-1`, API base `https://8q4y72fwo3.execute-api.eu-west-1.amazonaws.com/prod` — all centralised in `const.py`.

Confirmed-live behaviours:

- **Device tracking is off in the pool (checked 2026-12-24).** `ListDevices` answers `InvalidUserPoolConfigurationException: Device tracking not currently enabled for this pool.` Every login is `InitiateAuth(USER_SRP_AUTH)` → `RespondToAuthChallenge(PASSWORD_VERIFIER)` → tokens, with no `NewDeviceMetadata`. An unknown `DEVICE_KEY` left in a token store is ignored, both on login and on refresh.
- When tracking was on, a first login also returned `NewDeviceMetadata` → `ConfirmDevice` (with our generated device verifier) → `UpdateDeviceStatus(remembered)`, and later logins went PASSWORD_VERIFIER → `DEVICE_SRP_AUTH` → `DEVICE_PASSWORD_VERIFIER` → tokens. The code still supports this in case it is turned back on.
- If Cognito rejects the stored device, the login restarts once without device metadata. A rejected password is never retried. Tested against a fake Cognito only.
- The REST API answers an expired, malformed or missing access token with 401, which triggers the refresh and retry. A well-formed token with an invalid signature gets 403 `Access Denied`, which does not.
- `REFRESH_TOKEN_AUTH` does **not** rotate the refresh token (server keeps the existing one; library handles either case).
- `compute_x` uses the format `poolName + username + ":" + password` (no colon between pool and user). All `salt`, `verifier`, `A`, `B`, `u`, `S` use Java `BigInteger.toByteArray` byte semantics, not fixed-length padding.
- `start-charge` requires `startCommandParameters` to always be present in the body (empty object is accepted; missing object is not).

## Development

```bash
git clone https://github.com/aaearon/aioratio
cd aioratio
uv venv --python 3.11        # or python3.11 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q
```

Tests are run with ``pytest``. Live smoke against a real account
lives in `scripts/smoke.py` (reads creds from `../.env`).

The SRP vector tests are intentionally self-consistent and do not catch
encoding bugs against Cognito — see commit `0283fb5` for two real bugs that
slipped past them. Live smoke is the source of truth.

## Status

Early. Used in production by [`home-assistant-ratio`](https://github.com/aaearon/home-assistant-ratio) against the **Ratio Solar** charger. Field nullability across some models is best-effort against the decompiled APK; flag mismatches as issues.

- **`set_solar_settings` HTTP 502** ([#9](https://github.com/aaearon/aioratio/issues/9)): Fixed. The cloud PUT endpoint expects flat nullable integers (`"sunOffDelayMinutes": 5`), not the nested value objects returned by GET (`{"value": 5, "isChangeAllowed": true, ...}`). `SolarSettings.to_dict()` now emits the correct PUT shape. Smoke-tested against the live API.
- `ScheduleSlot` has an explicit `to_dict()` for controlled serialisation. `ChargeSchedule.to_dict()` was **removed** ([#28](https://github.com/aaearon/aioratio/issues/28)) — its `bool` fields could not express "leave unchanged", so every PUT disabled the schedule, reset `randomizedTimeOffsetEnabled` and overwrote the stored week plan. Use `ChargeScheduleUpdate`; `set_charge_schedule()` now rejects the read model with `TypeError`.
- **`set_user_settings` HTTP 400** ([#25](https://github.com/aaearon/aioratio/issues/25)): Fixed. `SetUserSettings` declares five optional, nullable fields — two `Int?` and three `String?` — so `UserSettings.to_dict()` now emits bare scalars (`"cableSettings": "LockAutomatically"`) instead of echoing the GET value objects, which the API rejected with `Changing setting "cableSettings" ... is out of range`. Use `UserSettingsUpdate` to write a single key.
- `UpperLowerLimitSetting.to_dict()` echoes back the full raw GET shape for round-tripping; it is no longer used to build PUT bodies.
- **Sparse update DTOs** ([#29](https://github.com/aaearon/aioratio/issues/29)): `UserSettingsUpdate`, `SolarSettingsUpdate`, `OcppSettingsUpdate` and `ChargeScheduleUpdate` each mirror their `Set*$$serializer.java` element list, emit only the fields you set, and are the supported way to write settings without re-asserting cached values.
- **`Vehicle.to_dict()` omits `None`** ([#27](https://github.com/aaearon/aioratio/issues/27)): all four `Vehicle$$serializer` elements are optional and the app writes under `explicitNulls=false`, so `add_vehicle()` no longer posts `"vehicleId": null, "vehicleState": null`.

## License

MIT.

## Disclaimer

Unofficial. Reverse-engineered from the public Android APK and observed
Cognito traffic. Use at your own risk; the API is not contractually
stable. No affiliation with Ratio.
