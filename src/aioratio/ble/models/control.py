"""``ChargeControl`` request payload + response.

Sources:
  - ``charger/data/data_source/ble/ChargeControlRequest$$serializer.java`` (transaction, control)
  - ``charger/data/data_source/ble/ChargeControlResponse$$serializer.java`` (transaction, result)
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Self


class ChargeControl(StrEnum):
    """Allowed values for ``ChargeControlRequest.control``.

    Lowercase on the wire: ``ChargerOverviewRepository.java`` builds the
    request with the literals ``"start"`` and ``"stop"``.
    """

    START = "start"
    STOP = "stop"


@dataclass(slots=True)
class ChargeControlResponse:
    transaction: str
    result: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cls(transaction=data["transaction"], result=data["result"])


__all__ = ["ChargeControl", "ChargeControlResponse"]
