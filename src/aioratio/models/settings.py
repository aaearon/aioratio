"""Charger settings dataclass models.

Sources: ``charger_settings/data/data_source/cloud/UserSettings.java``,
``SolarSettings.java``, ``ChargeModeSettings.java`` and the schedule
DTOs under ``charger_schedule/data/data_source``.

These models are deliberately permissive — many of the underlying
Kotlin DTOs use ``ValueDTO<T>`` / ``EnumDataClass<T>`` wrappers whose
exact JSON shape was not exhaustively decoded. Consumers needing the
raw payload can use ``raw``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Self

# Accept both zero-padded ("07:00") and single-digit-hour ("7:00") forms.
# The pre-validation behaviour was ``int(x) for x in value.split(":")``,
# which silently accepted both; refusing the un-padded form outright would
# be a regression for direct library users.
_HHMM_RE = re.compile(r"^(?:[01]?\d|2[0-3]):[0-5]\d$")


def _parse_hhmm(value: str, field_name: str) -> tuple[int, int]:
    """Validate ``H:MM``/``HH:MM`` and return ``(hour, minute)``.

    Accepts 00:00 through 23:59 in either zero-padded (``07:00``) or
    single-digit-hour (``7:00``) form. Raises ``ValueError`` with a clear
    message on malformed input rather than letting ``int()`` fail deep
    inside :meth:`ScheduleSlot.to_dict`.
    """
    if not isinstance(value, str) or not _HHMM_RE.match(value):
        raise ValueError(f"ScheduleSlot.{field_name} must be 'HH:MM' (00:00-23:59); got {value!r}")
    h, m = value.split(":")
    return int(h), int(m)


def _integer_payload_value(field_name: str, value: float) -> int:
    """Coerce ``value`` to ``int`` for a serializer field typed ``Int?``.

    The cloud PUT DTOs type every current/delay field as a nullable Kotlin
    ``Int``, so a fractional value can never be represented on the wire.
    """
    if not float(value).is_integer():
        raise ValueError(f"{field_name} must be an integer-valued number, got {value!r}")
    return int(value)


def _required_payload_value(field_name: str, value: str | None) -> str:
    """Return ``value`` for a serializer field typed non-nullable ``String``.

    Some nested PUT objects are optional as a whole but complete-or-nothing
    once present: omitting a member is not a sparse update, it is a malformed
    object. Raising here names the missing field, which the backend never
    does — it answers a malformed value with a bare HTTP 502.
    """
    if value is None:
        raise ValueError(f"{field_name} is required and must not be None")
    return value


@dataclass(slots=True)
class UpperLowerLimitSetting:
    """Numeric setting with optional bounds.

    The exact JSON shape varies per setting in the APK; ``raw`` preserves
    whatever the cloud returns so ``to_dict()`` can echo it back.
    """

    value: float | None = None
    lower: float | None = None
    upper: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cls(
            value=_as_float(data.get("value")),
            lower=_as_float(data.get("lower") or data.get("lowerLimit")),
            upper=_as_float(data.get("upper") or data.get("upperLimit")),
            raw=dict(data),
        )

    def to_dict(self) -> dict[str, Any]:
        out = dict(self.raw)
        if self.value is not None:
            raw_value = self.raw.get("value")
            if type(raw_value) is int:
                # ``int.is_integer()`` only exists from Python 3.12; this package
                # supports 3.11, and ``value`` may legitimately be an ``int``
                # (e.g. ``dataclasses.replace(setting, value=16)``).
                if not float(self.value).is_integer():
                    raise ValueError(
                        "UpperLowerLimitSetting.value must be integral when the "
                        f"original raw value was an int; got {self.value!r}"
                    )
                out["value"] = int(self.value)
            else:
                out["value"] = self.value
        return out


@dataclass(slots=True)
class EnumValue:
    """Generic ``EnumDataClass<T>`` wrapper from the APK.

    ``EnumDataClass$$serializer.java``:36-38 declares all three elements —
    ``value``, ``isChangeAllowed`` and ``allowedValues`` — as required
    (``addElement(..., false)``).
    """

    value: str | None = None
    allowed_values: list[str] = field(default_factory=list)
    is_change_allowed: bool = True
    """Whether the charger will accept a write to this setting.

    Defaults to ``True`` so a consumer gating on it does not black out every
    setting when the key is absent, mirroring :class:`OcppFieldStatus`.
    """

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        av = data.get("allowedValues") or []
        return cls(
            value=data.get("value"),
            allowed_values=[str(v) for v in av],
            is_change_allowed=bool(data.get("isChangeAllowed", True)),
        )


@dataclass(slots=True)
class ChargeModeSettings:
    """Charging-mode setting with allowed values.

    Source: ``ChargeModeSettings.java``. Its serializer
    (``ChargeModeSettings$$serializer.java``:41-43) carries the same three
    required elements as :class:`EnumValue`, ``isChangeAllowed`` included.
    """

    value: str | None = None
    allowed_values: list[str] = field(default_factory=list)
    is_change_allowed: bool = True
    """Whether the charger will accept a charging-mode change. See
    :attr:`EnumValue.is_change_allowed` for why this defaults to ``True``."""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        av = data.get("allowedValues") or []
        return cls(
            value=data.get("value"),
            allowed_values=[str(v) for v in av],
            is_change_allowed=bool(data.get("isChangeAllowed", True)),
        )


@dataclass(slots=True)
class UserSettings:
    """User-configurable charger settings.

    Source: ``UserSettings.java``.
    """

    cable_settings: EnumValue | None = None
    charging_mode: ChargeModeSettings | None = None
    maximum_charging_current: UpperLowerLimitSetting | None = None
    minimum_charging_current: UpperLowerLimitSetting | None = None
    start_mode: EnumValue | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        def _enum(key: str) -> EnumValue | None:
            v = data.get(key)
            return EnumValue.from_dict(v) if isinstance(v, dict) else None

        def _limit(key: str) -> UpperLowerLimitSetting | None:
            v = data.get(key)
            return UpperLowerLimitSetting.from_dict(v) if isinstance(v, dict) else None

        cm = data.get("chargingMode")
        return cls(
            cable_settings=_enum("cableSettings"),
            charging_mode=ChargeModeSettings.from_dict(cm) if isinstance(cm, dict) else None,
            maximum_charging_current=_limit("maximumChargingCurrent"),
            minimum_charging_current=_limit("minimumChargingCurrent"),
            start_mode=_enum("startMode"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Emit the PUT shape: flat nullable strings and integers.

        The GET response wraps every field in a value object
        (``{"value": ..., "isChangeAllowed": ..., "allowedValues": [...]}`` or
        ``{"value": N, "lowerLimit": N, "upperLimit": N, "isChangeAllowed": ...}``),
        but ``SetUserSettings$$serializer.java`` declares five optional fields
        typed ``String?``, ``String?``, ``Int?``, ``Int?``, ``String?``. Echoing
        the GET wrappers back makes the API reject the whole request with
        ``Changing setting "cableSettings" ... is out of range``.

        Prefer :class:`UserSettingsUpdate` for writes — it can express "leave
        this field alone", which a GET model populated by the cloud cannot.
        """
        out: dict[str, Any] = {}
        if self.cable_settings is not None and self.cable_settings.value is not None:
            out["cableSettings"] = self.cable_settings.value
        if self.charging_mode is not None and self.charging_mode.value is not None:
            out["chargingMode"] = self.charging_mode.value
        if (
            self.maximum_charging_current is not None
            and self.maximum_charging_current.value is not None
        ):
            out["maximumChargingCurrent"] = _integer_payload_value(
                "maximumChargingCurrent", self.maximum_charging_current.value
            )
        if (
            self.minimum_charging_current is not None
            and self.minimum_charging_current.value is not None
        ):
            out["minimumChargingCurrent"] = _integer_payload_value(
                "minimumChargingCurrent", self.minimum_charging_current.value
            )
        if self.start_mode is not None and self.start_mode.value is not None:
            out["startMode"] = self.start_mode.value
        return out


@dataclass(slots=True)
class UserSettingsUpdate:
    """Sparse PUT payload for ``SetUserSettings`` — sends flat values.

    Source: ``SetUserSettings$$serializer.java``. All five fields are optional
    and nullable, and ``core/JsonKt.java`` sets ``explicitNulls=false``, so the
    app omits every field it is not changing. ``None`` therefore means "leave
    unchanged", not "clear".
    """

    start_mode: str | None = None
    cable_settings: str | None = None
    minimum_charging_current: int | None = None
    maximum_charging_current: int | None = None
    charging_mode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.start_mode is not None:
            out["startMode"] = self.start_mode
        if self.cable_settings is not None:
            out["cableSettings"] = self.cable_settings
        if self.minimum_charging_current is not None:
            out["minimumChargingCurrent"] = _integer_payload_value(
                "minimumChargingCurrent", self.minimum_charging_current
            )
        if self.maximum_charging_current is not None:
            out["maximumChargingCurrent"] = _integer_payload_value(
                "maximumChargingCurrent", self.maximum_charging_current
            )
        if self.charging_mode is not None:
            out["chargingMode"] = self.charging_mode
        return out


@dataclass(slots=True)
class SolarSettings:
    """Solar / PV related settings.

    Source: ``SolarSettings.java``.
    """

    pure_solar_starting_current: UpperLowerLimitSetting | None = None
    smart_solar_starting_current: UpperLowerLimitSetting | None = None
    sun_off_delay_minutes: UpperLowerLimitSetting | None = None
    sun_on_delay_minutes: UpperLowerLimitSetting | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        def _limit(key: str) -> UpperLowerLimitSetting | None:
            v = data.get(key)
            return UpperLowerLimitSetting.from_dict(v) if isinstance(v, dict) else None

        return cls(
            pure_solar_starting_current=_limit("pureSolarStartingCurrent"),
            smart_solar_starting_current=_limit("smartSolarStartingCurrent"),
            sun_off_delay_minutes=_limit("sunOffDelayMinutes"),
            sun_on_delay_minutes=_limit("sunOnDelayMinutes"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Emit the PUT shape: flat nullable integers (not nested value objects).

        The GET response uses ``{"value": N, "isChangeAllowed": ..., ...}``
        wrappers, but the APK's ``SetSolarSettings`` DTO serialises each
        field as a bare ``Integer?``.
        """
        out: dict[str, Any] = {}
        if (
            self.pure_solar_starting_current is not None
            and self.pure_solar_starting_current.value is not None
        ):
            out["pureSolarStartingCurrent"] = _integer_payload_value(
                "pureSolarStartingCurrent", self.pure_solar_starting_current.value
            )
        if (
            self.smart_solar_starting_current is not None
            and self.smart_solar_starting_current.value is not None
        ):
            out["smartSolarStartingCurrent"] = _integer_payload_value(
                "smartSolarStartingCurrent", self.smart_solar_starting_current.value
            )
        if self.sun_off_delay_minutes is not None and self.sun_off_delay_minutes.value is not None:
            out["sunOffDelayMinutes"] = _integer_payload_value(
                "sunOffDelayMinutes", self.sun_off_delay_minutes.value
            )
        if self.sun_on_delay_minutes is not None and self.sun_on_delay_minutes.value is not None:
            out["sunOnDelayMinutes"] = _integer_payload_value(
                "sunOnDelayMinutes", self.sun_on_delay_minutes.value
            )
        return out


@dataclass(slots=True)
class SolarSettingsUpdate:
    """Sparse PUT payload for ``SetSolarSettings`` — bare integers.

    Source: ``SetSolarSettings$$serializer.java``, four optional elements whose
    child serializers are all ``getNullable(IntSerializer)``. ``None`` means
    "leave unchanged". The live API rejects both ``{"value": N}`` wrappers and
    stringified numbers with HTTP 502, so the value must reach the wire as a
    JSON integer.
    """

    smart_solar_starting_current: int | None = None
    pure_solar_starting_current: int | None = None
    sun_off_delay_minutes: int | None = None
    sun_on_delay_minutes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.smart_solar_starting_current is not None:
            out["smartSolarStartingCurrent"] = _integer_payload_value(
                "smartSolarStartingCurrent", self.smart_solar_starting_current
            )
        if self.pure_solar_starting_current is not None:
            out["pureSolarStartingCurrent"] = _integer_payload_value(
                "pureSolarStartingCurrent", self.pure_solar_starting_current
            )
        if self.sun_off_delay_minutes is not None:
            out["sunOffDelayMinutes"] = _integer_payload_value(
                "sunOffDelayMinutes", self.sun_off_delay_minutes
            )
        if self.sun_on_delay_minutes is not None:
            out["sunOnDelayMinutes"] = _integer_payload_value(
                "sunOnDelayMinutes", self.sun_on_delay_minutes
            )
        return out


_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY_ABBR_TO_FULL: dict[str, str] = {
    "MON": "monday",
    "TUE": "tuesday",
    "WED": "wednesday",
    "THU": "thursday",
    "FRI": "friday",
    "SAT": "saturday",
    "SUN": "sunday",
}


@dataclass(slots=True)
class DelayedStartSetting:
    """Delayed-start configuration.

    Source: ``DelayedStartSetting`` in ``charger_schedule``.
    Fields: ``beginTimeHour`` (int), ``beginTimeMinute`` (int),
    ``chargingMode`` (nullable enum string).

    The GET response wraps the whole object in ``{"value": {...}}``
    and each inner field in its own ``{"value": ...}`` wrapper.
    """

    begin_time_hour: int = 0
    begin_time_minute: int = 0
    charging_mode: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        v = data.get("value")
        inner = v if isinstance(v, dict) else data
        return cls(
            begin_time_hour=int(_unwrap_value(inner.get("beginTimeHour"), 0)),
            begin_time_minute=int(_unwrap_value(inner.get("beginTimeMinute"), 0)),
            charging_mode=_unwrap_str(inner.get("chargingMode")),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "beginTimeHour": self.begin_time_hour,
            "beginTimeMinute": self.begin_time_minute,
        }
        if self.charging_mode is not None:
            out["chargingMode"] = self.charging_mode
        return out


@dataclass(slots=True)
class ScheduleSlot:
    """Single charging session inside a weekly schedule.

    Source: ``ScheduledChargingSession`` in ``charger_schedule``.
    The APK uses per-day lists of ``{beginTimeHour, beginTimeMinute,
    endTimeHour, endTimeMinute, chargingMode?}`` objects.

    ``start``/``end`` accept either ``"HH:MM"`` strings (convenience)
    or pre-split hour/minute ints. ``days`` lists the days this slot
    applies to (e.g. ``["monday", "tuesday"]``).
    """

    start: str | None = None
    end: str | None = None
    days: list[str] = field(default_factory=list)
    charging_mode: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        days = data.get("days") or []
        start = data.get("start") or data.get("startTime")
        end = data.get("end") or data.get("endTime")
        if start is None and data.get("beginTimeHour") is not None:
            start = (
                f"{data['beginTimeHour']:02d}:{_unwrap_value(data.get('beginTimeMinute'), 0):02d}"
            )
        if end is None and data.get("endTimeHour") is not None:
            end = f"{data['endTimeHour']:02d}:{_unwrap_value(data.get('endTimeMinute'), 0):02d}"
        return cls(
            start=start,
            end=end,
            days=[_DAY_ABBR_TO_FULL.get(str(d).upper(), str(d).lower()) for d in days],
            charging_mode=data.get("chargingMode"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialise to a ``ScheduledChargingSession`` wire object.

        ``ScheduledChargingSession$$serializer.java:42-45`` declares all four
        time fields required and ``childSerializers()`` types them as four bare
        ``IntSerializer.INSTANCE``, so a slot missing ``start`` or ``end``
        cannot be represented on the wire. ``_week_schedule()`` copies each
        slot into every selected day, so accepting one here would emit a
        serializer-invalid week plan.
        """
        begin_h, begin_m = _parse_hhmm(
            _required_payload_value("ScheduleSlot.start", self.start), "start"
        )
        end_h, end_m = _parse_hhmm(_required_payload_value("ScheduleSlot.end", self.end), "end")
        out: dict[str, Any] = {
            "beginTimeHour": begin_h,
            "beginTimeMinute": begin_m,
            "endTimeHour": end_h,
            "endTimeMinute": end_m,
        }
        if self.charging_mode is not None:
            out["chargingMode"] = self.charging_mode
        return out


def _week_schedule(slots: list[ScheduleSlot]) -> dict[str, list[dict[str, Any]]]:
    """Build the ``WeekScheduleSetting`` object for a charge-schedule PUT.

    ``WeekScheduleSetting$$serializer.java`` declares all seven day keys as
    required (``addElement("monday", false)`` ...), so every day is present
    even when it holds no sessions. A slot with no ``days`` applies to all of
    them, matching the previous behaviour.

    An unrecognised day raises ``ValueError``: dropping it would send an empty
    week and erase the stored plan.
    """
    week: dict[str, list[dict[str, Any]]] = {day: [] for day in _DAYS}
    for slot in slots:
        serialised = slot.to_dict()
        for day in slot.days or _DAYS:
            day_lower = _DAY_ABBR_TO_FULL.get(str(day).upper(), str(day).lower())
            if day_lower not in week:
                raise ValueError(
                    f"ScheduleSlot.days has unknown day {day!r}; use full names "
                    f"({', '.join(_DAYS)}) or three-letter abbreviations "
                    f"({', '.join(a.lower() for a in _DAY_ABBR_TO_FULL)}), in any case"
                )
            week[day_lower].append(dict(serialised))
    return week


@dataclass(slots=True)
class ChargeSchedule:
    """Charge schedule with a list of slots.

    Source: ``ChargeScheduleGetSettings.java`` /
    ``ChargeSchedulePutSettings.java``.

    The GET response wraps booleans/enums in ``{"value": ...}``
    objects and nests slots under per-day keys in ``weekSchedule``.

    This is a **read** model only and deliberately has no ``to_dict()``: its
    ``enabled`` and ``randomized_time_offset_enabled`` fields are plain
    ``bool``s and so cannot represent "leave this field unchanged", which is
    exactly what a sparse PUT needs. Use :class:`ChargeScheduleUpdate` to
    write; :meth:`RatioClient.set_charge_schedule` rejects this class.
    """

    enabled: bool = False
    schedule_type: str | None = None
    randomized_time_offset_enabled: bool = False
    delayed_start: DelayedStartSetting | None = None
    slots: list[ScheduleSlot] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        slots: list[ScheduleSlot] = []
        week = data.get("weekSchedule")
        if isinstance(week, dict):
            for day in _DAYS:
                day_slots = week.get(day) or []
                for s in day_slots:
                    if isinstance(s, dict):
                        slot = ScheduleSlot.from_dict(s)
                        if day not in slot.days:
                            slot.days.append(day)
                        slots.append(slot)
        else:
            slots_raw = data.get("slots") or data.get("weekScheduleSlots") or []
            slots = [ScheduleSlot.from_dict(s) for s in slots_raw if isinstance(s, dict)]

        ds_raw = data.get("delayedStart")
        delayed_start: DelayedStartSetting | None = None
        # ``{"value": null}`` is an unset delayed start, not one at 00:00.
        if isinstance(ds_raw, dict) and not ("value" in ds_raw and ds_raw["value"] is None):
            delayed_start = DelayedStartSetting.from_dict(ds_raw)

        return cls(
            enabled=_parse_bool(_unwrap_value(data.get("enabled"), False)),
            schedule_type=_unwrap_str(data.get("scheduleType")),
            randomized_time_offset_enabled=_parse_bool(
                _unwrap_value(data.get("randomizedTimeOffsetEnabled"), False)
            ),
            delayed_start=delayed_start,
            slots=slots,
        )


@dataclass(slots=True)
class ChargeScheduleUpdate:
    """Sparse PUT payload for ``ChargeSchedulePutSettings``.

    Source: ``ChargeSchedulePutSettings$$serializer.java``. All five elements
    are ``addElement(..., true)`` and every child serializer is wrapped in
    ``getNullable(...)``; ``core/JsonKt.java`` sets ``explicitNulls = false``.
    ``None`` therefore means "leave this field unchanged", which the GET model
    :class:`ChargeSchedule` cannot express — that is why it has no ``to_dict``.

    The three app call sites each send a different three-key subset:

    * week plan (``WeekPlanViewModel``) — ``enabled``, ``scheduleType``,
      ``weekSchedule``
    * delayed start (``DelayedStartViewModel``) — ``enabled``, ``scheduleType``,
      ``delayedStart``
    * schedule toggle (``ChargeScheduleViewModel``) — ``enabled``,
      ``randomizedTimeOffsetEnabled``, ``scheduleType``

    ``slots`` serialises to ``weekSchedule`` and is emitted **independently**
    of ``schedule_type``: the serializer imposes no coupling between the two,
    so choosing a valid combination is the caller's responsibility.
    """

    enabled: bool | None = None
    randomized_time_offset_enabled: bool | None = None
    schedule_type: str | None = None  # ScheduleType: "WeekSchedule" | "DelayedStart"
    delayed_start: DelayedStartSetting | None = None
    slots: list[ScheduleSlot] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.enabled is not None:
            out["enabled"] = self.enabled
        if self.randomized_time_offset_enabled is not None:
            out["randomizedTimeOffsetEnabled"] = self.randomized_time_offset_enabled
        if self.schedule_type is not None:
            out["scheduleType"] = self.schedule_type
        if self.delayed_start is not None:
            out["delayedStart"] = self.delayed_start.to_dict()
        if self.slots is not None:
            out["weekSchedule"] = _week_schedule(self.slots)
        return out


@dataclass(slots=True)
class CpmsConfig:
    """A CPMS entry from either the current setting or the options list.

    GET ``cpms.value``: ``{centralSystem, url}`` (ConfiguredCpms).
    List endpoint: ``{name, url, cpidType}`` (ConfigurableCpms).
    Both shapes are accepted; ``central_system`` captures the label field.
    """

    central_system: str | None = None
    url: str | None = None
    cpid_type: str | None = None  # cpidType from ConfigurableCpms options list

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CpmsConfig:
        return cls(
            central_system=data.get("centralSystem") or data.get("name"),
            url=data.get("url"),
            cpid_type=data.get("cpidType"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Emit the ``ConfiguredCpms`` PUT shape — both keys, always.

        ``ConfiguredCpms$$serializer.java``:40-47 declares ``centralSystem``
        and ``url`` as required (``addElement(..., false)``) and non-nullable
        (bare ``StringSerializer``, no ``getNullable`` wrapper). A partially
        populated instance therefore cannot be serialised; raise instead of
        sending an object the API will reject with an opaque 502.

        ``from_dict`` stays tolerant — the GET ``cpms.value`` payload and the
        ``ConfigurableCpms`` options list may legitimately be incomplete.
        """
        return {
            "centralSystem": _required_payload_value(
                "CpmsConfig.central_system", self.central_system
            ),
            "url": _required_payload_value("CpmsConfig.url", self.url),
        }


@dataclass(slots=True)
class OcppFieldStatus:
    """Metadata from ``ValueDTOWithReason`` for a single OCPP field.

    Defaults to ``is_change_allowed=True`` so that entities created before the
    first coordinator refresh are not immediately shown as unavailable. The
    coordinator will overwrite with real data on the first successful fetch.
    """

    is_change_allowed: bool = True
    change_not_allowed_reason: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OcppFieldStatus:
        return cls(
            is_change_allowed=bool(data.get("isChangeAllowed", True)),
            change_not_allowed_reason=_unwrap_str(data.get("changeNotAllowedReason")),
        )


@dataclass(slots=True)
class InstallerOcppSettings:
    """Installer OCPP settings.

    GET shape: each field is a ``ValueDTOWithReason`` wrapper.
    PUT shape (``to_dict``): flat — only the three writable values, no metadata.

    Source: ``InstallerOcppSettings.java`` (cloud data source),
    ``SetInstallerOcppSettings.java``, ``ChargePointIdentifier.java``.
    """

    enabled: bool | None = None
    cpms: CpmsConfig | None = None
    charge_point_identifier: str | None = None
    enabled_status: OcppFieldStatus = field(default_factory=OcppFieldStatus)
    cpms_status: OcppFieldStatus = field(default_factory=OcppFieldStatus)
    charge_point_identifier_status: OcppFieldStatus = field(default_factory=OcppFieldStatus)
    charge_point_identifier_max_length: int | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InstallerOcppSettings:
        enabled_raw = data.get("enabled")
        cpms_raw = data.get("cpms")
        cpid_raw = data.get("chargePointIdentifier")

        enabled: bool | None = None
        enabled_status = OcppFieldStatus()
        if isinstance(enabled_raw, dict):
            v = enabled_raw.get("value")
            enabled = bool(v) if v is not None else None
            enabled_status = OcppFieldStatus.from_dict(enabled_raw)
        elif enabled_raw is not None:
            enabled = bool(enabled_raw)

        cpms: CpmsConfig | None = None
        cpms_status = OcppFieldStatus()
        if isinstance(cpms_raw, dict):
            if "isChangeAllowed" in cpms_raw:
                # GET shape: ValueDTOWithReason wrapper
                v = cpms_raw.get("value")
                cpms = CpmsConfig.from_dict(v) if isinstance(v, dict) else None
                cpms_status = OcppFieldStatus.from_dict(cpms_raw)
            else:
                # Flat CpmsConfig dict (e.g. round-tripped from to_dict)
                cpms = CpmsConfig.from_dict(cpms_raw)

        charge_point_identifier: str | None = None
        cpid_status = OcppFieldStatus()
        cpid_max_length: int | None = None
        if isinstance(cpid_raw, dict):
            charge_point_identifier = cpid_raw.get("value")
            cpid_status = OcppFieldStatus.from_dict(cpid_raw)
            ml = cpid_raw.get("maxLength")
            cpid_max_length = int(ml) if ml is not None else None
        elif isinstance(cpid_raw, str):
            charge_point_identifier = cpid_raw

        return cls(
            enabled=enabled,
            cpms=cpms,
            charge_point_identifier=charge_point_identifier,
            enabled_status=enabled_status,
            cpms_status=cpms_status,
            charge_point_identifier_status=cpid_status,
            charge_point_identifier_max_length=cpid_max_length,
        )

    def to_dict(self) -> dict[str, Any]:
        """Emit the flat PUT shape — only the three writable fields."""
        out: dict[str, Any] = {}
        if self.enabled is not None:
            out["enabled"] = self.enabled
        if self.cpms is not None:
            out["cpms"] = self.cpms.to_dict()
        if self.charge_point_identifier is not None:
            out["chargePointIdentifier"] = self.charge_point_identifier
        return out


@dataclass(slots=True)
class OcppSettingsUpdate:
    """Sparse PUT payload for ``SetInstallerOcppSettings``.

    Source: ``SetInstallerOcppSettings$$serializer.java`` — three optional
    elements typed ``Boolean?``, ``ConfiguredCpms?`` and ``String?``. ``cpms``
    is legitimately a nested object (``ConfiguredCpms$$serializer.java``:
    required ``centralSystem`` and ``url`` strings); what it never carries is
    the GET ``ValueDTOWithReason`` envelope.
    """

    enabled: bool | None = None
    cpms: CpmsConfig | None = None
    charge_point_identifier: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.enabled is not None:
            out["enabled"] = self.enabled
        if self.cpms is not None:
            out["cpms"] = self.cpms.to_dict()
        if self.charge_point_identifier is not None:
            out["chargePointIdentifier"] = self.charge_point_identifier
        return out


def _parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lower = value.lower()
        if lower == "true":
            return True
        if lower == "false":
            return False
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _unwrap_value(v: Any, default: Any = None) -> Any:
    """APK uses ``ValueDTO<T>`` wrappers — accept both the unwrapped
    primitive and the ``{"value": ...}`` shape.
    """
    if isinstance(v, dict) and "value" in v:
        v = v["value"]
    return v if v is not None else default


def _unwrap_str(v: Any) -> str | None:
    v = _unwrap_value(v)
    return None if v is None else str(v)
