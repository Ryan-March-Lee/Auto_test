"""Application use case for device registration and model support preview."""

from ipaddress import IPv4Address

from application.dto.device_registration import (
    DeviceRegistrationConfirmation,
    DeviceRegistrationPreview,
    DeviceRegistrationRequest,
    DeviceRegistrationResult,
)
from application.ports.device_discovery import SCAN_MODE_NETWORK
from application.ports.device_registration import (
    DeviceRegistrationPort,
    DeviceRegistrationRejected,
)
from domain.instruments.model_support import project_model_support
from domain.instruments.models import (
    DEVICE_ROLES,
    InstrumentEndpoint,
    InstrumentIdentity,
    normalize_full_code,
    normalize_model,
    normalize_vendor,
)


def _validate_request(request: DeviceRegistrationRequest) -> None:
    if request.scan_source != SCAN_MODE_NETWORK:
        raise DeviceRegistrationRejected("Registration requires a real network scan")
    identity = request.identity
    if not isinstance(identity, InstrumentIdentity):
        raise DeviceRegistrationRejected("Registration requires a complete device identity")
    if not all(isinstance(value, str) for value in (
        identity.vendor, identity.model, identity.full_code,
    )) or not all((
        normalize_vendor(identity.vendor),
        normalize_model(identity.model),
        normalize_full_code(identity.full_code),
    )):
        raise DeviceRegistrationRejected("Registration requires a complete device identity")
    if request.role not in DEVICE_ROLES:
        raise DeviceRegistrationRejected(f"Invalid device role: {request.role!r}")
    endpoint = request.endpoint
    if not isinstance(endpoint, InstrumentEndpoint) or not isinstance(endpoint.ip, str):
        raise DeviceRegistrationRejected("Registration requires a network endpoint")
    try:
        IPv4Address(endpoint.ip.strip())
    except ValueError as error:
        raise DeviceRegistrationRejected(f"Invalid device address: {endpoint.ip!r}") from error


class DeviceRegistrationService:
    def __init__(self, port: DeviceRegistrationPort) -> None:
        self._port = port

    def preview(
        self, *, identity: InstrumentIdentity | None, raw_idn: str | None, role: str
    ) -> DeviceRegistrationPreview:
        support = project_model_support(role, identity=identity, raw_idn=raw_idn)
        return DeviceRegistrationPreview(support.status, support.reason)

    def register(self, request: DeviceRegistrationRequest) -> DeviceRegistrationResult:
        _validate_request(request)
        support = self.preview(
            identity=request.identity, raw_idn=request.raw_idn, role=request.role
        )
        instrument = self._port.register(request)
        return DeviceRegistrationResult(
            instrument, support.model_support_status, support.model_support_reason
        )

    def lookup(
        self, request: DeviceRegistrationRequest, *, label: str
    ) -> DeviceRegistrationConfirmation:
        """Confirm the current disk record without attributing it to this request."""
        _validate_request(request)
        found = self._port.lookup(request, label=label)
        if found.instrument is None:
            return DeviceRegistrationConfirmation(found.status)
        support = self.preview(
            identity=request.identity, raw_idn=request.raw_idn, role=request.role
        )
        return DeviceRegistrationConfirmation(
            found.status,
            DeviceRegistrationResult(
                found.instrument, support.model_support_status, support.model_support_reason
            ),
        )
