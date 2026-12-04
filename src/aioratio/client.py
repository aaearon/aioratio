"""High-level Ratio EV Charging API client.

Orchestrates :class:`CognitoSrpAuth`, :class:`_CloudTransport`, and the
typed dataclass models. ``RatioClient`` is the only public entry point
expected to be used by library consumers.
"""

from __future__ import annotations

import base64
import dataclasses
import json as _json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote as _url_quote

import aiohttp

from ._session import SessionLike
from ._transport import _CloudTransport
from .auth import CognitoSrpAuth
from .const import (
    API_BASE_URL,
    COGNITO_CLIENT_ID,
    COGNITO_REGION,
    COGNITO_USER_POOL_ID,
)
from .exceptions import RatioApiError, RatioAuthError
from .models import (
    Charger,
    ChargerOverview,
    ChargeSchedule,
    ChargeScheduleUpdate,
    CpmsConfig,
    InstallerOcppSettings,
    OcppSettingsUpdate,
    SessionHistoryPage,
    SolarSettings,
    SolarSettingsUpdate,
    UserSettings,
    UserSettingsUpdate,
    Vehicle,
)
from .models.diagnostics import ChargerDiagnostics
from .token_store import MemoryTokenStore, TokenStore

_LOGGER = logging.getLogger(__name__)


def _snake_to_camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(p.title() for p in parts[1:])


def _to_camel_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {_snake_to_camel(k): _to_camel_keys(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_camel_keys(v) for v in value]
    return value


def _new_transaction_id() -> str:
    return uuid.uuid4().hex[:16]


def _q(segment: str) -> str:
    """Percent-encode a path segment, rejecting empty and dot segments.

    ``.`` and ``..`` are not touched by percent-encoding and URL
    normalisation would collapse them, redirecting the request to a
    different API path.
    """
    if segment in ("", ".", ".."):
        raise ValueError(f"invalid URL path segment: {segment!r}")
    return _url_quote(segment, safe="")


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode the (unverified) payload of a JWT."""
    if not token:
        raise RatioAuthError("missing id token")
    parts = token.split(".")
    if len(parts) < 2:
        raise RatioAuthError("malformed id token")
    payload = parts[1]
    # urlsafe base64 may lack padding
    padding = "=" * (-len(payload) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload + padding)
        return _json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as err:
        raise RatioAuthError(f"failed to decode id token: {err}") from err


def _epoch_seconds(value: datetime | int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return int(value.timestamp())
    return int(value)


def _ensure_list(payload: Any, key: str) -> list[Any]:
    """Return ``payload[key]`` if dict-wrapped, else ``payload`` if list."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        v = payload.get(key)
        if isinstance(v, list):
            return v
        return []
    if payload is None:
        return []
    raise RatioApiError(f"unexpected response type for {key}: {type(payload).__name__}")


class RatioClient:
    """Async client for the Ratio EV Charging cloud API."""

    def __init__(
        self,
        *,
        email: str | None = None,
        password: str | None = None,
        token_store: TokenStore | None = None,
        session: SessionLike | None = None,
        client_id: str = COGNITO_CLIENT_ID,
        user_pool_id: str = COGNITO_USER_POOL_ID,
        region: str = COGNITO_REGION,
        base_url: str = API_BASE_URL,
        timeout: float = 30.0,
    ) -> None:
        self._email = email
        self._password = password
        self._token_store = token_store or MemoryTokenStore()
        self._client_id = client_id
        self._user_pool_id = user_pool_id
        self._region = region
        self._base_url = base_url
        self._timeout = timeout

        self._supplied_session = session is not None
        self._session: SessionLike | None = session
        self._auth: CognitoSrpAuth | None = None
        self._transport: _CloudTransport | None = None
        self._closed = False
        self._cached_user_id: str | None = None
        self._cached_user_id_token: str | None = None

        if session is not None:
            self._init_components(session)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def _init_components(self, session: SessionLike) -> None:
        self._auth = CognitoSrpAuth(
            email=self._email,
            password=self._password,
            token_store=self._token_store,
            session=session,
            client_id=self._client_id,
            user_pool_id=self._user_pool_id,
            region=self._region,
            timeout=self._timeout,
        )
        self._transport = _CloudTransport(
            auth=self._auth,
            session=session,
            base_url=self._base_url,
            timeout=self._timeout,
        )

    def _ensure_session(self) -> SessionLike:
        if self._session is None:
            session = aiohttp.ClientSession()
            self._session = session
            self._init_components(session)
            return session
        return self._session

    @property
    def transport(self) -> _CloudTransport:
        """Return the bound transport, creating a session if needed."""
        self._check_closed()
        if self._transport is None:
            self._ensure_session()
        assert self._transport is not None
        return self._transport

    @property
    def auth(self) -> CognitoSrpAuth:
        self._check_closed()
        if self._auth is None:
            self._ensure_session()
        assert self._auth is not None
        return self._auth

    async def __aenter__(self) -> RatioClient:
        self._check_closed()
        self._ensure_session()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._session is not None and not self._supplied_session:
            await self._session.close()
        self._session = None
        self._auth = None
        self._transport = None
        self._cached_user_id = None
        self._cached_user_id_token = None

    def _check_closed(self) -> None:
        if self._closed:
            raise RatioApiError("client is closed")

    # ------------------------------------------------------------------
    # Auth-related helpers
    # ------------------------------------------------------------------
    async def login(self) -> None:
        """Force a fresh login, ignoring any cached token state."""
        self._check_closed()
        await self.auth.login()

    async def user_id(self) -> str:
        """Return the ``sub`` claim from the current ID token.

        The result is cached and reused until the underlying ID token
        changes (e.g. after a refresh that issues a new ``id_token``).
        """
        self._check_closed()
        # ensure tokens are present (will trigger login if needed)
        await self.auth.get_access_token()
        bundle = await self._token_store.load()
        if bundle is None or not bundle.id_token:
            raise RatioAuthError("no id token available")
        if self._cached_user_id is not None and self._cached_user_id_token == bundle.id_token:
            return self._cached_user_id
        payload = _decode_jwt_payload(bundle.id_token)
        sub = payload.get("sub") or payload.get("cognito:username")
        if not sub:
            raise RatioAuthError("id token has no sub claim")
        self._cached_user_id = str(sub)
        self._cached_user_id_token = bundle.id_token
        return self._cached_user_id

    # ------------------------------------------------------------------
    # Chargers
    # ------------------------------------------------------------------
    async def chargers(self) -> list[Charger]:
        self._check_closed()
        uid = await self.user_id()
        data = await self.transport.request("GET", f"/users/{_q(uid)}/chargers")
        items = _ensure_list(data, "chargers")
        return [Charger.from_dict(c) for c in items if isinstance(c, dict)]

    async def chargers_overview(self) -> list[ChargerOverview]:
        self._check_closed()
        uid = await self.user_id()
        data = await self.transport.request(
            "GET",
            f"/users/{_q(uid)}/chargers/status",
            params={"id": "overview"},
        )
        items = _ensure_list(data, "chargers")
        return [ChargerOverview.from_dict(c) for c in items if isinstance(c, dict)]

    async def charger_overview(self, serial: str) -> ChargerOverview:
        self._check_closed()
        uid = await self.user_id()
        data = await self.transport.request(
            "GET",
            f"/users/{_q(uid)}/chargers/{_q(serial)}/status",
            params={"id": "overview"},
        )
        if not isinstance(data, dict):
            raise RatioAuthError("unexpected response for charger_overview")
        return ChargerOverview.from_dict(data)

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    async def _send_command(
        self,
        serial: str,
        command_id: str,
        body: dict[str, Any],
    ) -> None:
        uid = await self.user_id()
        await self.transport.request(
            "PUT",
            f"/users/{_q(uid)}/chargers/{_q(serial)}/command",
            params={"id": command_id},
            json=body,
        )

    async def start_charge(self, serial: str, vehicle_id: str | None = None) -> None:
        self._check_closed()
        params: dict[str, Any] = {}
        if vehicle_id is not None:
            params["vehicleId"] = vehicle_id
        body: dict[str, Any] = {
            "transactionId": _new_transaction_id(),
            "command": "start-charge",
            "startCommandParameters": params,
        }
        await self._send_command(serial, "start-charge", body)

    async def stop_charge(self, serial: str) -> None:
        self._check_closed()
        body = {
            "transactionId": _new_transaction_id(),
            "command": "stop-charge",
        }
        await self._send_command(serial, "stop-charge", body)

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    async def _get_settings(self, serial: str, kind: str) -> dict[str, Any] | None:
        """GET a settings document and strip the {kind}Settings envelope."""
        uid = await self.user_id()
        data = await self.transport.request(
            "GET",
            f"/users/{_q(uid)}/chargers/{_q(serial)}/settings",
            params={"id": kind},
        )
        if isinstance(data, dict):
            envelope = f"{kind}Settings"
            inner = data.get(envelope)
            if isinstance(inner, dict):
                return inner
            return data
        return None

    async def _put_settings(self, serial: str, kind: str, body: dict[str, Any]) -> None:
        """PUT a settings document, wrapping in {transactionId, {kind}Settings}."""
        uid = await self.user_id()
        envelope = f"{kind}Settings"
        inner = body[envelope] if envelope in body else body
        wrapped = {
            "transactionId": _new_transaction_id(),
            envelope: inner,
        }
        await self.transport.request(
            "PUT",
            f"/users/{_q(uid)}/chargers/{_q(serial)}/settings",
            params={"id": kind},
            json=wrapped,
        )

    @staticmethod
    def _coerce_body(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        to_dict = getattr(value, "to_dict", None)
        if callable(to_dict):
            result = to_dict()
            if not isinstance(result, dict):
                raise TypeError(
                    f"{type(value).__name__}.to_dict() returned {type(result).__name__}, expected dict"
                )
            return result
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            return _to_camel_keys(dataclasses.asdict(value))
        raise TypeError(f"cannot serialise {type(value).__name__} to JSON body")

    async def user_settings(self, serial: str) -> UserSettings:
        self._check_closed()
        data = await self._get_settings(serial, "user")
        return UserSettings.from_dict(data or {})

    async def set_user_settings(
        self, serial: str, settings: UserSettings | UserSettingsUpdate | dict
    ) -> None:
        self._check_closed()
        await self._put_settings(serial, "user", self._coerce_body(settings))

    async def charge_schedule(self, serial: str) -> ChargeSchedule:
        self._check_closed()
        data = await self._get_settings(serial, "chargeSchedule")
        return ChargeSchedule.from_dict(data or {})

    async def set_charge_schedule(self, serial: str, schedule: ChargeScheduleUpdate | dict) -> None:
        """PUT a sparse charge-schedule update.

        :class:`ChargeSchedule` (the GET model) is rejected: its ``bool``
        fields cannot express "leave unchanged", so writing it back always
        reasserts ``enabled``, ``randomizedTimeOffsetEnabled`` and the whole
        week plan. A model populated from a GET re-emits what it parsed, but a
        newly or sparsely constructed one applies its ``False`` defaults — so
        the write can silently disable the schedule and reset the randomized
        offset, and in every case overwrites the stored week plan. The check
        has to happen here rather than in ``_coerce_body()``, which would
        otherwise fall back to ``dataclasses.asdict()`` and send an even worse
        body.
        """
        self._check_closed()
        if isinstance(schedule, ChargeSchedule):
            raise TypeError(
                "set_charge_schedule() does not accept the ChargeSchedule read model; "
                "build a sparse ChargeScheduleUpdate with only the fields you intend "
                "to change"
            )
        await self._put_settings(serial, "chargeSchedule", self._coerce_body(schedule))

    async def solar_settings(self, serial: str) -> SolarSettings:
        self._check_closed()
        data = await self._get_settings(serial, "solar")
        return SolarSettings.from_dict(data or {})

    async def set_solar_settings(
        self, serial: str, settings: SolarSettings | SolarSettingsUpdate | dict
    ) -> None:
        self._check_closed()
        await self._put_settings(serial, "solar", self._coerce_body(settings))

    async def diagnostics(self, serial: str) -> ChargerDiagnostics:
        self._check_closed()
        uid = await self.user_id()
        data = await self.transport.request(
            "GET",
            f"/users/{_q(uid)}/chargers/{_q(serial)}/status",
            params={"id": "diagnostics"},
        )
        return ChargerDiagnostics.from_dict(data if isinstance(data, dict) else {})

    async def ocpp_settings(self, serial: str) -> InstallerOcppSettings:
        self._check_closed()
        data = await self._get_settings(serial, "installerOcpp")
        return InstallerOcppSettings.from_dict(data if isinstance(data, dict) else {})

    async def set_ocpp_settings(
        self, serial: str, settings: InstallerOcppSettings | OcppSettingsUpdate | dict
    ) -> None:
        self._check_closed()
        await self._put_settings(serial, "installerOcpp", self._coerce_body(settings))

    async def cpms_options(self, serial: str) -> list[CpmsConfig]:
        """Return the operator-exposed CPMS options for ``serial``.

        Returns an empty list when the operator exposes no options
        (HTTP 403 or 404). Other transport failures, including 5xx and
        rate-limit errors, propagate to the caller — earlier versions
        of this method also returned ``[]`` for those cases, but doing
        so silently masked outages.
        """
        self._check_closed()
        uid = await self.user_id()
        try:
            data = await self.transport.request(
                "GET",
                f"/users/{_q(uid)}/chargers/{_q(serial)}/config/ocpp/charge-point-management-systems",
            )
        except RatioApiError as err:
            if err.status in (403, 404):
                _LOGGER.debug("cpms_options(%s): %s -> empty list", serial, err.status)
                return []
            raise
        items = _ensure_list(data, "cpmsList")
        return [CpmsConfig.from_dict(c) for c in items if isinstance(c, dict)]

    async def grant_upgrade_permission(
        self,
        serial: str,
        firmware_update_job_ids: list[str],
    ) -> None:
        """Grant permission to apply queued firmware update jobs."""
        self._check_closed()
        if not firmware_update_job_ids:
            raise ValueError("firmware_update_job_ids must be non-empty")
        body: dict[str, Any] = {
            "transactionId": _new_transaction_id(),
            "command": "grant-upgrade-permission",
            "grantUpgradePermissionParameters": {
                "firmwareUpdateJobIds": list(firmware_update_job_ids),
            },
        }
        await self._send_command(serial, "grant-upgrade-permission", body)

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------
    async def session_history(
        self,
        *,
        begin_time: datetime | int | None = None,
        end_time: datetime | int | None = None,
        vehicle_id: str | None = None,
        serial_number: str | None = None,
        next_token: str | None = None,
    ) -> SessionHistoryPage:
        self._check_closed()
        uid = await self.user_id()
        params: dict[str, Any] = {}
        b = _epoch_seconds(begin_time)
        e = _epoch_seconds(end_time)
        # NOTE: APK uses epoch seconds; confirmed working in production.
        if b is not None:
            params["beginTime"] = b
        if e is not None:
            params["endTime"] = e
        if vehicle_id is not None:
            params["vehicleId"] = vehicle_id
        if serial_number is not None:
            params["serialNumber"] = serial_number
        if next_token is not None:
            params["nextToken"] = next_token
        data = await self.transport.request(
            "GET", f"/users/{_q(uid)}/session-history", params=params or None
        )
        return SessionHistoryPage.from_dict(data if isinstance(data, dict) else {})

    # ------------------------------------------------------------------
    # Vehicles
    # ------------------------------------------------------------------
    async def vehicles(self) -> list[Vehicle]:
        self._check_closed()
        uid = await self.user_id()
        data = await self.transport.request("GET", f"/users/{_q(uid)}/vehicles")
        items = _ensure_list(data, "vehicles")
        return [Vehicle.from_dict(v) for v in items if isinstance(v, dict)]

    async def add_vehicle(self, vehicle: Vehicle | dict) -> Vehicle:
        self._check_closed()
        uid = await self.user_id()
        body = self._coerce_body(vehicle)
        data = await self.transport.request("POST", f"/users/{_q(uid)}/vehicles", json=body)
        if isinstance(data, dict):
            return Vehicle.from_dict(data)
        # Some APIs echo nothing -- return what was sent.
        return Vehicle.from_dict(body)

    async def remove_vehicle(self, vehicle_id: str) -> None:
        self._check_closed()
        uid = await self.user_id()
        await self.transport.request("DELETE", f"/users/{_q(uid)}/vehicles/{_q(vehicle_id)}")


__all__ = ["RatioClient"]
