"""Persistence boundary for new device registration and read-only confirmation."""

from typing import Protocol

from application.dto.device_registration import (
    DeviceRegistrationLookup,
    DeviceRegistrationRequest,
)
from domain.instruments.models import Instrument


class DeviceRegistrationRejected(ValueError):
    """The request is ineligible for registration."""


class DeviceAlreadyRegistered(DeviceRegistrationRejected):
    """The target device key already exists."""


class DeviceRegistrationLabelConflict(DeviceRegistrationRejected):
    """No valid unique label can be assigned."""


class DeviceRegistrationUnconfirmed(RuntimeError):
    """The current disk state could not confirm the expected registration."""


class DeviceRegistrationPort(Protocol):
    def register(self, request: DeviceRegistrationRequest) -> Instrument: ...

    def lookup(
        self, request: DeviceRegistrationRequest, *, label: str
    ) -> DeviceRegistrationLookup: ...
