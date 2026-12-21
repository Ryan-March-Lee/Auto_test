"""File-backed registration and read-only confirmation."""

from application.dto.device_registration import (
    DeviceRegistrationLookup,
    DeviceRegistrationLookupStatus,
    DeviceRegistrationRequest,
)
from application.ports.device_discovery import SCAN_MODE_NETWORK
from application.ports.device_registration import (
    DeviceAlreadyRegistered,
    DeviceRegistrationLabelConflict,
    DeviceRegistrationRejected,
    DeviceRegistrationUnconfirmed,
)
from domain.instruments.models import (
    Instrument,
    InstrumentEndpoint,
    InstrumentIdentity,
    normalize_full_code,
    normalize_model,
    normalize_text,
    normalize_vendor,
)
from infrastructure.filesystem.paths import PathService

from .instrument_registry import (
    InstrumentRegistry,
    InstrumentRegistryCommitPendingError,
    InstrumentRegistryConflictError,
    InstrumentRegistryLabelConflictError,
    InstrumentRegistryLabelGenerationError,
    InstrumentRegistryTargetExistsError,
)


class FileDeviceRegistration:
    def __init__(self, paths: PathService) -> None:
        self._path = paths.instruments_file

    def register(self, request: DeviceRegistrationRequest) -> Instrument:
        if request.scan_source != SCAN_MODE_NETWORK:
            raise DeviceRegistrationRejected("Registration requires a real network scan")
        identity = request.identity
        if identity is None:
            raise DeviceRegistrationRejected("Registration requires a device identity")
        registry = InstrumentRegistry.load(self._path)
        try:
            return registry.register_new(identity, request.role, request.endpoint)
        except InstrumentRegistryTargetExistsError as error:
            raise DeviceAlreadyRegistered(str(error)) from error
        except (InstrumentRegistryLabelConflictError, InstrumentRegistryLabelGenerationError) as error:
            raise DeviceRegistrationLabelConflict(str(error)) from error
        except InstrumentRegistryConflictError as error:
            raise DeviceRegistrationRejected(str(error)) from error
        except InstrumentRegistryCommitPendingError as error:
            found = self._lookup(error.identity, error.role, error.endpoint, error.label)
            if found.instrument is not None:
                return found.instrument
            raise DeviceRegistrationUnconfirmed(str(error)) from error

    def lookup(
        self, request: DeviceRegistrationRequest, *, label: str
    ) -> DeviceRegistrationLookup:
        identity = request.identity
        if identity is None:
            raise DeviceRegistrationRejected("Confirmation requires a device identity")
        return self._lookup(identity, request.role, request.endpoint, label)

    def _lookup(
        self, identity: InstrumentIdentity, role: str, endpoint: InstrumentEndpoint, label: str
    ) -> DeviceRegistrationLookup:
        status = DeviceRegistrationLookupStatus
        try:
            instrument = InstrumentRegistry.load(self._path).get_by_device_key(identity.device_key)
        except (OSError, ValueError, TypeError) as error:
            raise DeviceRegistrationUnconfirmed(
                "Could not confirm registration from the device registry"
            ) from error
        if instrument is None:
            return DeviceRegistrationLookup(status.MISSING)
        expected = (
            normalize_vendor(identity.vendor), normalize_model(identity.model),
            normalize_full_code(identity.full_code), normalize_text(identity.order_no) or None,
            normalize_text(identity.firmware) or None, role, label, normalize_text(endpoint.ip),
        )
        actual = (
            instrument.vendor, instrument.model, instrument.full_code, instrument.order_no,
            instrument.firmware, instrument.role, instrument.label, instrument.current_ip,
        )
        if actual != expected:
            return DeviceRegistrationLookup(status.CONFLICT)
        return DeviceRegistrationLookup(status.MATCH, instrument)
