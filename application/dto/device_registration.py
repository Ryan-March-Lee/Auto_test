"""Inputs and outcomes for registering a device discovered on the network."""

from dataclasses import dataclass
from enum import Enum

from domain.instruments.model_support import ModelSupportReason, ModelSupportStatus
from domain.instruments.models import Instrument, InstrumentEndpoint, InstrumentIdentity


@dataclass(frozen=True)
class DeviceRegistrationRequest:
    identity: InstrumentIdentity | None
    raw_idn: str | None
    role: str
    endpoint: InstrumentEndpoint
    scan_source: str


@dataclass(frozen=True)
class DeviceRegistrationPreview:
    model_support_status: ModelSupportStatus
    model_support_reason: ModelSupportReason


@dataclass(frozen=True)
class DeviceRegistrationResult:
    instrument: Instrument
    model_support_status: ModelSupportStatus
    model_support_reason: ModelSupportReason


class DeviceRegistrationLookupStatus(str, Enum):
    MATCH = "match"
    MISSING = "missing"
    CONFLICT = "conflict"


@dataclass(frozen=True)
class DeviceRegistrationLookup:
    status: DeviceRegistrationLookupStatus
    instrument: Instrument | None = None


@dataclass(frozen=True)
class DeviceRegistrationConfirmation:
    status: DeviceRegistrationLookupStatus
    result: DeviceRegistrationResult | None = None
