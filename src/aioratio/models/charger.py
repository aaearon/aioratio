"""Charger-related dataclass models derived from APK DTOs.

Field names mirror the JSON keys produced by the cloud API (Kotlinx
Serialization uses Kotlin property names by default — no remapping
annotations were observed in the decompiled DTOs).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Self

from ..exceptions import RatioApiError


def _required(data: dict[str, Any], key: str) -> Any:
    if key not in data:
        raise RatioApiError(f"missing required field: {key}")
    return data[key]


def _int_or_zero(value: Any) -> int:
    """``int(value)``, treating an explicit ``null`` like a missing key."""
    return 0 if value is None else int(value)


@dataclass(slots=True)
class Charger:
    """Basic charger registration record.

    Source: ``charger/data/data_source/cloud/Charger.java`` —
    only ``serialNumber`` was present in 3.9.1.
    """

    serial_number: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cls(serial_number=_required(data, "serialNumber"))

    def to_dict(self) -> dict[str, Any]:
        return {"serialNumber": self.serial_number}


@dataclass(slots=True)
class ChargerStatusError:
    """A single error indicator entry inside ``ChargerStatus.indicators``.

    Source: ``ChargerStatusErrorDTO.java``.
    """

    error_code: int

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cls(error_code=int(data["errorCode"]))


@dataclass(slots=True)
class Indicators:
    """Detailed live indicators for a charger.

    Source: ``IndicatorsDTO.java``.
    """

    charging_state: str | None = None
    errors: list[ChargerStatusError] = field(default_factory=list)
    is_charge_session_active: bool = False
    is_charging_authorized: bool | None = None
    is_charging_disabled: bool = False
    is_charging_disabled_reason: str | None = None
    is_charging_paused: bool = False
    is_power_reduced_by_dso: bool = False
    is_vehicle_connected: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        errors_raw = data.get("errors") or []
        return cls(
            charging_state=data.get("chargingState"),
            errors=[ChargerStatusError.from_dict(e) for e in errors_raw],
            is_charge_session_active=bool(data.get("isChargeSessionActive", False)),
            is_charging_authorized=data.get("isChargingAuthorized"),
            is_charging_disabled=bool(data.get("isChargingDisabled", False)),
            is_charging_disabled_reason=data.get("isChargingDisabledReason"),
            is_charging_paused=bool(data.get("isChargingPaused", False)),
            is_power_reduced_by_dso=bool(data.get("isPowerReducedByDSO", False)),
            is_vehicle_connected=bool(data.get("isVehicleConnected", False)),
        )


@dataclass(slots=True)
class ChargerStatus:
    """Connection/availability/error subset.

    Source: ``ChargerStatusDTO.java``.
    """

    is_charge_start_allowed: bool
    is_charge_stop_allowed: bool
    indicators: Indicators | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        ind = data.get("indicators")
        return cls(
            is_charge_start_allowed=bool(data.get("isChargeStartAllowed", False)),
            is_charge_stop_allowed=bool(data.get("isChargeStopAllowed", False)),
            indicators=Indicators.from_dict(ind) if isinstance(ind, dict) else None,
        )


@dataclass(slots=True)
class ChargeSessionStatus:
    """Live charge-session snapshot embedded in the charger overview.

    Source: ``ChargeSessionStatusDTO.java``.
    """

    actual_charging_power: int
    vehicle_id: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cls(
            actual_charging_power=_int_or_zero(data.get("actualChargingPower")),
            vehicle_id=data.get("vehicleId"),
        )


@dataclass(slots=True)
class FirmwareUpdateJob:
    """Firmware update job entry.

    Source: ``FirmwareUpdateJobDTO.java`` + ``FirmwareUpdateJobDTO$$serializer.java``.
    """

    job_id: str | None = None
    requires_permission: bool = True
    type: str | None = None
    status: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cls(
            job_id=data.get("firmwareUpdateJobId"),
            requires_permission=bool(data.get("firmwareUpdateJobRequiresPermission", True)),
            type=data.get("firmwareUpdateJobType"),
            status=data.get("firmwareUpdateJobStatus"),
        )


@dataclass(slots=True)
class ChargerFirmwareStatus:
    """Firmware status block inside the charger overview.

    Source: ``ChargerFirmwareStatusDTO.java``.
    """

    is_firmware_update_available: bool = False
    is_firmware_update_allowed: bool = False
    firmware_update_jobs: list[FirmwareUpdateJob] = field(default_factory=list)
    firmware_update_status: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        jobs_raw = data.get("firmwareUpdateJobs") or []
        return cls(
            is_firmware_update_available=bool(data.get("isFirmwareUpdateAvailable", False)),
            is_firmware_update_allowed=bool(data.get("isFirmwareUpdateAllowed", False)),
            firmware_update_jobs=[FirmwareUpdateJob.from_dict(j) for j in jobs_raw],
            firmware_update_status=data.get("firmwareUpdateStatus"),
        )


@dataclass(slots=True)
class LastUpdatedTimestamp:
    """Per-setting last-updated marker.

    Source: ``LastUpdatedTimeStampsDTO.java``.
    """

    last_updated: int
    setting: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cls(
            last_updated=_int_or_zero(data.get("lastUpdated")),
            setting=data.get("setting"),
        )


@dataclass(slots=True)
class ChargerOverview:
    """Rich charger state object — the per-charger overview returned by
    ``/chargers/status?id=overview``.

    Source: ``ChargerModelDTO.java``.
    """

    serial_number: str
    cloud_connection_state: str | None = None
    charger_status: ChargerStatus | None = None
    charge_session_status: ChargeSessionStatus | None = None
    charger_firmware_status: ChargerFirmwareStatus | None = None
    last_updated_timestamps: list[LastUpdatedTimestamp] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        cs = data.get("chargerStatus")
        css = data.get("chargeSessionStatus")
        cfs = data.get("chargerFirmwareStatus")
        ts_raw = data.get("lastUpdatedTimestamps") or []
        return cls(
            serial_number=_required(data, "serialNumber"),
            cloud_connection_state=data.get("cloudConnectionState"),
            charger_status=ChargerStatus.from_dict(cs) if isinstance(cs, dict) else None,
            charge_session_status=ChargeSessionStatus.from_dict(css)
            if isinstance(css, dict)
            else None,
            charger_firmware_status=ChargerFirmwareStatus.from_dict(cfs)
            if isinstance(cfs, dict)
            else None,
            last_updated_timestamps=[LastUpdatedTimestamp.from_dict(t) for t in ts_raw],
        )
