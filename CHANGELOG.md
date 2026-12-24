# Changelog

## [Unreleased]

## [0.14.0] — 2026-12-24

### Fixed

- If Cognito rejects the stored device, the login restarts once without device
  metadata, as the app does, instead of failing until the token store is deleted.
  Rejected passwords are not retried. This is a safeguard: on 2026-12-24 the live
  user pool had device tracking disabled and ignored unknown devices, so the
  failure could not occur then. It has only been tested against a fake Cognito.
- Cognito outages, throttling, WAF blocks and malformed responses raised
  `RatioAuthError`, prompting users for new credentials, and a failed refresh
  triggered a password login. They now raise `RatioApiError` or
  `RatioRateLimitError`, with `status` set.
- Concurrent 401s caused one token refresh each; they now share one.
- Tokens were discarded when registering the device failed after a successful
  login.
- `charger_overview()` raises `RatioApiError`, not `RatioAuthError`, for an
  empty or malformed response.
- A session without `chargerSerialNumber` no longer fails the whole history page.
- An unknown day in `ScheduleSlot.days` was dropped, so the PUT could erase the
  stored week plan. It now raises `ValueError` before any request.
- Explicit `null` in numeric cloud fields no longer raises `TypeError`, and
  `delayedStart: {"value": null}` parses as `None` instead of 00:00.
- BLE: `wifi_connect()` sent the password as plain text; the app base64-encodes
  it. Open networks now send an empty `password`, which the app's serializer
  requires. The `RuntimeWarning` is gone. Not yet confirmed on hardware.
- BLE: `ChargeControl` sends `start` / `stop`, matching the app, instead of
  `Start` / `Stop`.
- BLE: the connection is released after a remote drop, a failed subscribe or a
  cancelled `connect()`, and reconnecting subscribes to notifications again
  (cleanup part of #37).
- BLE: a queued command could be written after its caller had already received an
  error, or to a later connection.
- BLE: `connect_timeout` is now applied, per connection attempt.
- BLE: `wifi_connect()` waits at least 45 s, as the app does, so a slow join is no
  longer reported as a timeout after 15 s.
- The login timestamp always uses English day and month names. Under a non-English
  `LC_TIME` locale Cognito would have received names it does not accept.
- `JsonFileTokenStore.load()` raises `RatioError`, not `AttributeError`, when the
  file holds JSON that is not an object.

### Changed

- **Breaking:** BLE commands raise when the charger answers with a result other
  than `success`: `RatioBleUnsupportedCommandError` for `unsupported`, otherwise
  `RatioBleProtocolError`. `poll_sensor_values()` still yields rejected reads.
- **Breaking:** `Session.charger_serial_number` is `str | None`.
- `RatioAuthError` has optional `status` and `code` attributes.
- `CognitoSrpAuth.invalidate_access_token()` accepts the rejected token;
  subclasses that override it must accept the argument.

## [0.13.2] — 2026-12-04

### Changed

- `RatioClient(session=...)` is now typed as the new `aioratio.SessionLike`
  protocol (`request`, `post`, `close`) instead of `aiohttp.ClientSession`, so
  duck-typed session wrappers type-check under strict mypy without subclassing
  `ClientSession` (which emits a `DeprecationWarning`). `aiohttp.ClientSession`
  still satisfies it; no runtime behaviour change.

## [0.13.1] — 2026-12-04

### Security

- Path parameters (serial, user id, vehicle id) equal to `""`, `.` or `..` now
  raise `ValueError` instead of being interpolated into the URL. Percent-encoding
  leaves dots untouched and URL normalisation collapses them, so a serial of
  `..` could redirect an authenticated request to a different API path.

### Internal

- Added a `ruff` CI job (lint + format check, `src tests`, ruff 0.15.12) as a
  sibling of the existing `test` job, so lint drift cannot land unnoticed.
- Bumped the `ruff-pre-commit` hook from `v0.6.9` to `v0.15.12`. The nine-version
  skew is why the drift accumulated: pre-commit and CI disagreed about what
  "clean" meant.
- Applied the resulting fixes: `typing.Mapping` -> `collections.abc.Mapping` in
  `tests/ble/test_discovery.py` (UP035) and one reformat in
  `src/aioratio/ble/client.py`.

## [0.13.0] — 2026-08-25

### Added

- `EnumValue.is_change_allowed` and `ChargeModeSettings.is_change_allowed`.
  `EnumDataClass$$serializer.java`:36-38 and
  `ChargeModeSettings$$serializer.java`:41-43 both declare three **required**
  elements — `value`, `isChangeAllowed`, `allowedValues` — but `from_dict`
  parsed only the first and third, so the charger's own statement about
  whether a setting is writable never reached consumers. This affects
  `startMode`, `cableSettings` and `chargingMode`. Both fields default to
  `True` when the key is absent, mirroring `OcppFieldStatus`, so a consumer
  gating on them does not black out every setting against a charger or
  fixture that omits it. Purely additive: both are read-only GET models with
  no `to_dict`.

## [0.12.0] — 2026-08-25

### Added

- Sparse cloud-write DTOs authored directly from the APK `Set*$$serializer.java`
  element lists: `ChargeScheduleUpdate`, `SolarSettingsUpdate` and
  `OcppSettingsUpdate` (joining `UserSettingsUpdate`). Each omits every field
  left as `None`, so a one-field change sends a one-key body instead of
  re-asserting the whole cached document. All are exported from
  `aioratio.models`. (#29)

### Changed

- **Breaking:** `UserSettings.to_dict()` now emits bare scalars instead of the
  nested GET-derived descriptors it echoed back. `SetUserSettings$$serializer.java`
  declares five optional, nullable fields — two `Int?` and three `String?` — so
  the wrapped shape was never a valid PUT body; the API rejected it with HTTP
  400 (`Changing setting "cableSettings" ... is out of range`). Consumers that
  persist, diff or compare this dict will see a major shape change: the
  current fields echoed back the whole raw GET descriptor, limits and all.
  (#25)

  ```python
  # before
  UserSettings.from_dict(payload).to_dict()
  # {"maximumChargingCurrent": {"value": 16, "isChangeAllowed": True,
  #                             "lowerLimit": 6, "upperLimit": 32},
  #  "cableSettings": {"value": "LockAutomatically"}}

  # after
  UserSettings.from_dict(payload).to_dict()
  # {"maximumChargingCurrent": 16, "cableSettings": "LockAutomatically"}
  ```

  Migration: for **writes**, stop round-tripping the GET model and build a
  sparse `UserSettingsUpdate` with only the keys you intend to change —
  `UserSettingsUpdate(maximum_charging_current=16)`. Keep reading the wrapped
  metadata (`is_change_allowed`, `lower_limit`, `upper_limit`) off the
  `SettableValue` attributes on `UserSettings` itself, not off `to_dict()`.

- `Vehicle.to_dict()` omits `None` fields. `Vehicle$$serializer.java` declares
  all four elements optional and `core/JsonKt.java` sets `explicitNulls=false`,
  so the app never sends `"vehicleId": null`. Consumers that persist or compare
  this dict will see fewer keys. (#27)
- `set_solar_settings()` and `set_ocpp_settings()` also accept their new
  `*Update` types; the GET models remain accepted.
- **Breaking:** `CpmsConfig.to_dict()` now always emits both `centralSystem`
  and `url`, and raises `ValueError` naming the missing attribute when either
  is `None`. `ConfiguredCpms$$serializer.java` declares both elements required
  (`addElement(..., false)`) and non-nullable (bare `StringSerializer`), so the
  previous conditional emission could nest `{"centralSystem": "Ratio"}` or `{}`
  inside an OCPP settings PUT. The API answers such a body with a bare HTTP 502
  and no diagnostic, so this now fails locally instead. `CpmsConfig.from_dict()`
  is unchanged and still accepts partial payloads from the GET `cpms.value`
  wrapper and the `ConfigurableCpms` options list. (#31)
- **Breaking:** `ScheduleSlot.to_dict()` now always emits all four time fields
  and raises `ValueError` naming `ScheduleSlot.start` or `ScheduleSlot.end`
  when either is `None`. `ScheduledChargingSession$$serializer.java:42-45`
  declares `beginTimeHour`, `beginTimeMinute`, `endTimeHour` and
  `endTimeMinute` required (`addElement(..., false)`) and non-nullable (four
  bare `IntSerializer`), so the previous conditional emission could place `{}`
  or a begin-only object into every day of a `ChargeScheduleUpdate` week plan.
  `ScheduleSlot.from_dict()` is unchanged and still parses whatever the server
  sends. (#28)

### Removed

- **Breaking:** `ChargeSchedule.to_dict()`. `ChargeSchedulePutSettings$$serializer.java`
  declares all five elements optional and nullable, but the read model's
  `enabled: bool = False` and `randomized_time_offset_enabled: bool = False`
  cannot express "leave unchanged" — so every PUT always reasserted both
  booleans and the entire week plan (including on a delayed-start write). A
  model populated from a GET re-emitted its parsed values, but a newly or
  sparsely constructed one applied the `False` defaults, so a write could
  silently disable the schedule and reset the randomized offset, and always
  overwrote the stored week plan. `set_charge_schedule()` now raises
  `TypeError` for a `ChargeSchedule` **before** any request is made, because
  `_coerce_body()` would otherwise fall back to `dataclasses.asdict()` and send
  an even worse body. Migration: build a `ChargeScheduleUpdate` with only the
  fields you intend to change. (#28)

  ```python
  # before
  await client.set_charge_schedule(serial, schedule)          # ChargeSchedule
  # after
  await client.set_charge_schedule(
      serial,
      ChargeScheduleUpdate(enabled=True, schedule_type="WeekSchedule", slots=slots),
  )
  ```

## [0.11.0] — 2026-05-15

These changes were originally drafted as `0.10.2`, but that version was
never tagged, released or published to PyPI — the work shipped as part of
`0.11.0`, so the draft section has been folded in here.

### Added

- `BleClient.poll_sensor_values(period=3.0)` — async iterator that yields
  `ChargerSensorValuesResponse` at a configurable cadence over a single held
  BLE connection. Mirrors the official phone app's poll loop (decompiled
  `ChargerInformationRepository.java:236` → `POLL_TIME.DEFAULT_BLE = 3.seconds`).
  Lets HA-side consumers drive real-time voltage/current updates without
  paying per-poll connect/pair/disconnect overhead.
- `BleClient.disconnect_future` — per-connection `asyncio.Future` resolved
  exactly once when the link drops (whether by explicit `disconnect()` or by
  an underlying transport disconnect signal). A fresh Future is installed on
  each `connect()`, so previously-awaited Futures stay resolved across
  reconnect generations.
- `BleakBleTransport` now plumbs `disconnected_callback` through to
  `bleak_retry_connector.establish_connection`, so remote disconnects
  (proxy reset, peer-initiated close, RF blip) actually surface — previously
  the signal only fired on explicit `disconnect()`.
- New `set_disconnected_callback` on the `BleTransport` protocol so the
  client can subscribe to link-loss events regardless of which transport
  implementation is in use.

### Changed

- `BleClient._exchange` widens `_send_lock` to span both the request write
  AND the response wait (transaction mutex). Matches the decompiled APK's
  `BluetoothService.java:931-963` round-trip lock. Concurrent callers — e.g.
  a sensor poll loop racing a Wi-Fi command — are now serialized end-to-end
  so writes and responses cannot interleave against the same charger. All
  existing sequential callers are unaffected; this is a strict superset of
  the previous safety.
- `_looks_like_bond_required` and `_BOND_REQUIRED_MARKERS` moved from
  `aioratio.ble.client` to `aioratio.ble.transport` (lower in the dependency
  stack). Two new markers (`error=5 ` / `error=15 `) added to catch the
  `bleak_esphome` GATT-error wording verbatim.
- Internal: tighten pyright surface, remove lazy `# type: ignore` suppressions
  (carried over from the unreleased changes since 0.10.1).

### Fixed

- `BleakBleTransport` now pairs and retries once on a bond-required GATT
  failure, on the *same* `BleakClient` connection. ESPHome `bluetooth_proxy`
  resets its per-connection `is_paired_` flag on every disconnect, so pairing
  on a separate connection (the previous home-assistant-ratio approach)
  succeeded but did not propagate to the next read — the proxy still issued
  GATT ops with `ESP_GATT_AUTH_REQ_NONE` and the charger rejected them with
  `status=15` (insufficient encryption). Wrapping each GATT op
  (`read_version`, `write_rx`, `start_notify`) in a same-connection
  pair-and-retry triggers `bluetooth_device_pair` on the live connection,
  which restarts encryption from the proxy's stored LTK. Also correct for
  BlueZ adapters: the first-ever connection bonds, subsequent connections
  auto-encrypt from the kernel's stored LTK and the retry never fires.

## [0.10.1] — 2026-05-13

### Changed

- `BleakBleTransport` now connects via `bleak_retry_connector.establish_connection`
  with retry/backoff and the `BleakClientWithServiceCache`. Eliminates the
  `BleakClient.connect() called without bleak-retry-connector` warning seen
  under Home Assistant and improves resilience to transient transport failures.
- `[ble]` extra now depends on `bleak-retry-connector>=3.0,<5`.

## [0.10.0] — 2026-05-13

### Added

- Optional BLE subpackage (`aioratio.ble`) installed via `pip install aioratio[ble]`.
  Cloud-only installs do NOT pull in `bleak`; `aioratio.BleClient` is resolved
  lazily and raises `RuntimeError` with an install hint if the extras are missing.
- `BleClient` covers every read command plus the user-level writes
  (`charge_control`, `set_user_settings`, `set_solar_settings`,
  `set_time_settings`) and the Wi-Fi recovery flow (`wifi_scan`, `wifi_connect`).
  Each command is gated against the charger's reported Inspiro IPC protocol
  version; calls below the minimum raise `RatioBleUnsupportedCommandError`
  before any wire write.
- BLE request/response dataclasses live under `aioratio.ble.models`. JSON keys
  are taken verbatim from the decompiled `<Class>$$serializer.java` descriptors
  (plus `SerializedNames.java` for the TimeSettings fields); the frozen
  reference table is at `tests/ble/_serializer_refs.py`.
- Get*Settings responses expose `SettableValue` envelopes
  (`{value, isChangeAllowed, allowedValues?, lowerLimit?, upperLimit?}`); Set\*
  updates still emit flat values — the wire is asymmetric.
- `GetNetworkStatusResponse`, `GetOcppStatusResponse`,
  `GetBackendStatusResponse` are fully modelled (`WifiInfo` / `EthernetInfo` /
  `Ipv4Info` / `OcppCpms`), exposed via `get_network_status()`,
  `get_ocpp_status()`, `get_backend_status()`.
- Wi-Fi SSID and OCPP `centralSystem` / `url` fields are base64-encoded on the
  wire; models decode and surface plain text on `ssid` / `central_system` /
  `url` with `*_raw` companion attributes for the encoded form.
  `BleClient.wifi_connect()` base64-encodes the SSID on the way out.
- `ChargerSensorValuesResponse` voltages are deciV (0.1 V) and currents are
  deciA; `voltage_phase_{1,2,3}_volts` / `current_phase_{1,2,3}_amps`
  convenience properties scale them.
- New exceptions: `RatioBleError`, `RatioBleConnectionError`,
  `RatioBleProtocolError`, `RatioBleNotBondedError`,
  `RatioBleUnsupportedCommandError`. All descend from `RatioError`.
- `aioratio.ble.const` exposes the Inspiro IPC GATT UUIDs, advertisement
  filters (manufacturer ID `0x0BFF` / 3071), and `BleProtocolVersions`.
- `aioratio.ble.parse_advertisement(local_name, manufacturer_data)` /
  `RatioAdvertisement`: discovery helper for HA's `async_step_bluetooth`
  (and any custom scanner) — accepts the same shape as
  `bleak.backends.scanner.AdvertisementData`, returns `None` for non-Ratio
  adverts. Surfaces the manufacturer byte but does not interpret it as the
  protocol version (see notes).
- `BleClient` is now an async context manager: `async with BleClient(...) as c:`
  calls `connect()` / `disconnect()` automatically.
- `BleClient.from_service_info(discovery_info)` classmethod constructs from
  anything carrying a `BLEDevice` on `.device` — matches the shape of HA's
  `home_assistant_bluetooth.BluetoothServiceInfoBleak` without aioratio
  importing the HA-only type.
- `BleClient.connect()` now distinguishes auth/bond failures from generic
  transport failures: peers reporting Insufficient Authentication /
  Insufficient Encryption / ATT 0x05 / ATT 0x0f raise `RatioBleNotBondedError`
  instead of the generic `RatioBleConnectionError`, letting HA UX surface a
  "please pair the charger" hint.
- `scripts/ble_smoke.py` walks the priority reads against a real charger
  (excluded from the wheel).

### Fixed

- `BleClient.connect()` now calls `transport.disconnect()` on `read_version()` failure, preventing a transport leak.
- `_BOND_REQUIRED_MARKERS` broadened with ATT error `0x0c` / "Insufficient Encryption Key Size".
- `parse_advertisement` docstring corrected: HA `BluetoothServiceInfoBleak` exposes `.name`, not `.local_name`.

### Changed

- Added `parse_service_info(info)` helper that duck-types on `.name` / `.manufacturer_data` for HA `BluetoothServiceInfoBleak` callers.
- Serializer-key drift tests added for `GetNetworkStatusResponse` (+ nested `WifiInfo`, `EthernetInfo`, `Ipv4Info`), `GetOcppStatusResponse`, `GetBackendStatusResponse`, `InstallerOcppSettingsV2Cpms`.

### Notes

- Bonding is required: the charger returns
  `BleakGATTProtocolError: Insufficient Authentication` on every GATT
  operation until pair completes. Pairing uses a per-device PIN printed in
  the charger documentation, so `BleClient` cannot auto-bond. On Linux /
  Home Assistant, callers register their own `org.bluez.Agent1` (e.g. via
  `python-dbus-fast`, which HA already ships) with `KeyboardOnly` /
  `KeyboardDisplay` capability and supply the PIN from `RequestPasskey`;
  HACS precedent: `phurth/ha-onecontrol`, `nogic1008/ha_lixil_shutter`.
  On Windows / macOS the OS Bluetooth dialog handles passkey entry. The
  Home Assistant `bluetooth` integration itself does **not** perform SMP
  pairing — that lives in the consuming integration's config flow.
- `IpcTransactionResult` is lowercase `"success"` / `"failed"` on the wire
  even though the decompiled descriptor implied title case;
  `is_success()` is case-insensitive defensively.
- One charger reports `protocolVersion = 6` (BASELINE_4_0_0) from the Version
  characteristic but advertises `0x03` in manufacturer data — the advertised
  byte is **not** the IPC protocol version; trust the characteristic read.
- `[ble]` extras pin `bleak>=0.22,<4`.


## [0.9.1] — 2026-05-13

### Fixed

- `OcppDiagnosticStatus.cpms_name` now reads the `centralSystem` key from the
  cloud `ocppStatus.cpms` object. Previously it looked up `name` (which the
  cloud never emits), so `cpms_name` was always `None` for real payloads.
  Verified against `ConfiguredCpms$$serializer.java` and a live capture.

## [0.9.0] — 2026-05-10

### Fixed

- `FirmwareUpdateJob` now parses the cloud payload fields `firmwareUpdateJobId`,
  `firmwareUpdateJobRequiresPermission`, `firmwareUpdateJobType`, and
  `firmwareUpdateJobStatus`. Previously the parser looked for `jobId`/`id`/`type`/
  `status` (none of which the cloud actually emits), so `job_id` was silently
  `None` for every real payload — silently breaking `grant_upgrade_permission`
  flows that rely on populated job IDs.

### Changed (BREAKING)

- `FirmwareUpdateJob.raw` field removed. The schema is now fully decoded from
  `FirmwareUpdateJobDTO$$serializer.java` so the raw-payload escape hatch is no
  longer needed.
- `FirmwareUpdateJob.from_dict` no longer recognizes the legacy/incorrect
  `jobId` / `id` / `type` / `status` flat keys. Callers passing those keys must
  switch to the real cloud keys (`firmwareUpdateJob*` prefix).
- New `FirmwareUpdateJob.requires_permission: bool` field (defaults to `True`,
  matching the kotlinx default).

## [0.8.0] — 2026-05-09

### Added

- Module-level loggers (`aioratio.auth`, `aioratio.client`, `aioratio.token_store`,
  `aioratio._transport`) emit DEBUG-level events for login, refresh, 401 retry,
  rate-limit hits, and HTTP failures. No credentials, tokens, or device passwords
  are ever logged. Note the transport logger uses the leading-underscore module
  name because the module is private (`aioratio._transport`).
- `RatioApiError.status` attribute carries the originating HTTP status code
  (or `None` if the error was not raised from an HTTP response). Existing
  call sites that construct `RatioApiError("...")` keep working unchanged.
- `__version__` is now exported from the top-level `aioratio` package.

### Changed

- **BREAKING:** `cpms_options(serial)` now only returns `[]` for HTTP 403/404
  responses; other transport failures (5xx, rate-limit, malformed JSON) now
  propagate as `RatioApiError` / `RatioRateLimitError` instead of being
  silently swallowed. **Callers that relied on the empty-list fallback for
  non-403/404 errors must add explicit error handling.** The downstream
  `home-assistant-ratio` integration already wraps this call in its own
  per-call try/except in the coordinator, so HACS users do not need to act.
- `ScheduleSlot.to_dict()` now validates `start`/`end` strings against
  `^(?:[01]?\d|2[0-3]):[0-5]\d$` and raises a clear `ValueError`. The previous
  behaviour was to fail later inside `int(...)` with a confusing trace.
  Both zero-padded (`07:00`) and single-digit-hour (`7:00`) forms are
  accepted so direct callers aren't BC-broken.
- Tightened `_CloudTransport.request()` and `_get_settings()` return
  annotations from `Any` to `dict[str, Any] | list[Any] | None` /
  `dict[str, Any] | None` for stronger downstream type-checking.
- `RatioClient.user_id()` now caches the decoded `sub` claim per ID token,
  skipping the JWT base64-decode + JSON parse on every authenticated call.
  (The underlying `auth.get_access_token()` still loads the token store as
  before; only the parse is cached.)
- Dependency: `aiohttp>=3.9,<5` (previously unbounded upper).

### Internal

- Added `[tool.ruff]` config and applied auto-fixable lint/format pass.
- Added `.pre-commit-config.yaml` for ruff + mypy + standard hygiene hooks.
- Removed unreachable Python 3.10 typing fallbacks (package is `>=3.11`).
- Added regression coverage for `cpms_options` 403/404/5xx/no-status branches.

## [0.6.0] — 2026-05-02

### Added

- `diagnostics(serial)` → `ChargerDiagnostics`: read-only system info per
  charger (CPC serial, firmware/hardware versions, WiFi/ethernet network
  status, backend connectivity, live OCPP connection status).
- `ocpp_settings(serial)` → `InstallerOcppSettings`: installer OCPP
  settings including `enabled`, `cpms` (configured CPMS), and
  `charge_point_identifier`. Each field exposes `*_status: OcppFieldStatus`
  metadata (`is_change_allowed`, `change_not_allowed_reason`) populated from
  the `ValueDTOWithReason` GET shape.
- `set_ocpp_settings(serial, settings)`: write OCPP settings. Accepts
  `InstallerOcppSettings` (recommended) or a flat dict. `to_dict()` emits
  the flat PUT shape (`{enabled, cpms, chargePointIdentifier}`) without
  metadata wrappers.
- `cpms_options(serial)` → `list[CpmsConfig]`: list operator-provided CPMS
  options from the charger-level CPMS endpoint. Returns `[]` gracefully on
  403 or API error (operator may not expose options).
- New models: `ChargerDiagnostics`, `ProductInformation`,
  `ConnectivityController`, `MainController`, `NetworkStatus`, `WifiStatus`,
  `EthernetStatus`, `Ipv4`, `BackendStatus`, `OcppDiagnosticStatus`,
  `InstallerOcppSettings`, `CpmsConfig`, `OcppFieldStatus` — all exported
  from `aioratio.models`.

### Changed / Fixed

- `CpmsConfig` now stores `cpid_type` (from `ConfigurableCpms.cpidType`) so
  callers know the identifier format required by a given operator.
- `InstallerOcppSettings.from_dict` correctly distinguishes the GET
  `ValueDTOWithReason` wrapper from a flat `CpmsConfig` dict.
- `cpms_options()` re-raises `RatioRateLimitError` instead of swallowing it
  as an empty list — only 403/404 (operator not configured) returns `[]`.
- `Self` import uses `try/except ImportError` fallback to `typing_extensions`
  for environments that run below the declared `python_requires = ">=3.11"`
  (e.g. CI matrix). Not a supported configuration change.

### Sources

All wire shapes confirmed against decompiled APK 3.9.1:
`ChargerDiagnosticsDTO.kt`, `InstallerOcppSettings.java`,
`ChargePointIdentifier.java`, `ConfiguredCpms.java`,
`ConfigurableCpms.java`, `ValueDTOWithReason.java`,
`RequestPath.java` (ChargerConfigOcppCpmsList path).

---

## [0.5.0] — 2025-04-xx

- `grant_upgrade_permission(serial, firmware_update_job_ids)`: approve
  queued firmware update jobs.
- `set_solar_settings` HTTP 502 fix: emit flat integers in PUT body
  (not nested `{value: N}` wrappers). Smoke-tested live.
- `ScheduleSlot.to_dict()`, `ChargeSchedule.to_dict()`, improved
  `UpperLowerLimitSetting.to_dict()`.

## [0.4.0]

- `set_solar_settings`, `SolarSettings.to_dict()`.

## [0.3.0]

- `charge_schedule`, `set_charge_schedule`, `ChargeSchedule`, `ScheduleSlot`.

## [0.2.0]

- `vehicles`, `add_vehicle`, `remove_vehicle`.
- `session_history`, `SessionHistoryPage`.

## [0.1.0]

- Initial release: auth, `chargers_overview`, `user_settings`, `solar_settings`.
