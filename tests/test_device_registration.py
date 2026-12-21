import tempfile
import unittest
from dataclasses import replace
from json import JSONDecodeError
from pathlib import Path
from unittest.mock import DEFAULT, Mock, call, patch

from application.device_registration import DeviceRegistrationService
from application.dto.device_registration import DeviceRegistrationLookupStatus, DeviceRegistrationRequest
from application.ports.device_registration import (
    DeviceAlreadyRegistered,
    DeviceRegistrationLabelConflict,
    DeviceRegistrationRejected,
    DeviceRegistrationUnconfirmed,
)
from domain.instruments.model_support import project_model_support
from domain.instruments.models import InstrumentEndpoint, InstrumentIdentity
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.device_registration import FileDeviceRegistration
from infrastructure.persistence import instrument_registry
from infrastructure.persistence.instrument_registry import InstrumentRegistry


class DeviceRegistrationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.paths = PathService(Path(directory))
        self.adapter = FileDeviceRegistration(self.paths)
        self.service = DeviceRegistrationService(self.adapter)
        self.request = DeviceRegistrationRequest(
            InstrumentIdentity.from_idn("Ceyear,4082F,12345678,1.0"),
            " Ceyear,4082F,12345678,1.0 ",
            "spectrum_analyzer",
            InstrumentEndpoint("192.0.2.5", idn_port=5025),
            "network",
        )

    def test_simulated_guards_leave_registry_bytes_unchanged(self):
        self.service.register(self.request)
        before = self.paths.instruments_file.read_bytes()
        simulated = replace(self.request, scan_source="simulated")
        with patch.object(InstrumentRegistry, "load") as load:
            for entry in (self.service, self.adapter):
                with self.subTest(entry=entry), self.assertRaises(DeviceRegistrationRejected):
                    entry.register(simulated)
            load.assert_not_called()
        self.assertEqual(self.paths.instruments_file.read_bytes(), before)

    def test_invalid_requests_do_not_reach_port(self):
        port = Mock(spec=FileDeviceRegistration)
        service = DeviceRegistrationService(port)
        for request in (
            replace(self.request, identity=None, raw_idn=None),
            replace(self.request, identity=replace(self.request.identity, model="")),
            replace(self.request, role="PS1"),
            replace(self.request, endpoint=InstrumentEndpoint("")),
            replace(self.request, endpoint=InstrumentEndpoint("999.1.1.1")),
            replace(self.request, scan_source="unknown"),
        ):
            with self.subTest(request=request), self.assertRaises(DeviceRegistrationRejected):
                service.register(request)
        port.register.assert_not_called()

    def test_projection_preserves_raw_idn_and_structured_identity(self):
        port = Mock(wraps=self.adapter)
        service = DeviceRegistrationService(port)
        with patch(
            "application.device_registration.project_model_support", wraps=project_model_support
        ) as projection:
            service.register(self.request)
        self.assertIs(port.register.call_args.args[0], self.request)
        self.assertIs(projection.call_args.kwargs["identity"], self.request.identity)
        self.assertIs(projection.call_args.kwargs["raw_idn"], self.request.raw_idn)

    def test_projection_pairs_survive_preview_registration_and_confirmation(self):
        config = self.paths.config_file
        snapshot = self.paths.configuration_snapshots_dir / "named.json"
        run_snapshot = self.paths.root / "runs" / "trial" / "config_snapshot.json"
        protected = (config, snapshot, run_snapshot)
        for path in protected:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'{"sentinel": true}\n')
        before = [path.read_bytes() for path in protected]
        cases = (
            ("spectrum_analyzer", "Ceyear,4082F", ("supported", "none")),
            ("spectrum_analyzer", "Other,4082F", ("unsupported", "known_rule_rejection")),
            ("signal_generator", None, ("undeclared", "rule_undeclared")),
            ("spectrum_analyzer", None, ("undeclared", "identity_insufficient")),
        )
        for number, (role, raw_idn, expected) in enumerate(cases, 1):
            with self.subTest(expected=expected):
                identity = replace(self.request.identity, full_code=f"1234567{number}")
                request = replace(self.request, identity=identity, role=role, raw_idn=raw_idn)
                port = Mock(wraps=self.adapter)
                service = DeviceRegistrationService(port)
                with patch.object(InstrumentRegistry, "load") as load:
                    preview = service.preview(identity=identity, raw_idn=raw_idn, role=role)
                    load.assert_not_called()
                port.register.assert_not_called()
                result = service.register(request)
                port.register.assert_called_once_with(request)
                confirmation = service.lookup(request, label=result.instrument.label)
                self.assertEqual(confirmation.status, DeviceRegistrationLookupStatus.MATCH)
                projection = project_model_support(role, identity=identity, raw_idn=raw_idn)
                self.assertEqual((projection.status, projection.reason), expected)
                for value in (preview, result, confirmation.result):
                    self.assertEqual(
                        (value.model_support_status, value.model_support_reason),
                        (projection.status, projection.reason),
                    )
        registry = InstrumentRegistry.load(self.paths.instruments_file)
        self.assertEqual(registry.schema_version, 4)
        for entry in registry.raw["instruments"]:
            self.assertTrue({"model_support_status", "model_support_reason", "raw_idn",
                             "scan_source"}.isdisjoint(entry))
        self.assertEqual([path.read_bytes() for path in protected], before)

    def test_read_only_lookup_distinguishes_missing_match_and_conflict(self):
        self.assertEqual(self.service.lookup(self.request, label="unused").status,
                         DeviceRegistrationLookupStatus.MISSING)
        self.assertFalse(self.paths.instruments_file.exists())
        result = self.service.register(self.request)
        before = self.paths.instruments_file.read_bytes()
        label = result.instrument.label
        self.assertEqual(self.service.lookup(self.request, label=label).result, result)
        self.assertEqual(self.service.lookup(self.request, label="wrong").status,
                         DeviceRegistrationLookupStatus.CONFLICT)
        self.assertEqual(self.paths.instruments_file.read_bytes(), before)

    def test_registry_existing_target_and_label_errors_are_mapped(self):
        self.service.register(self.request)
        before = self.paths.instruments_file.read_bytes()
        with self.assertRaises(DeviceAlreadyRegistered):
            self.service.register(self.request)
        other = replace(self.request, identity=replace(self.request.identity, full_code="87654321"))
        with patch.object(instrument_registry, "generate_instrument_label",
                          side_effect=instrument_registry.InstrumentLabelError("no label")):
            with self.assertRaises(DeviceRegistrationLabelConflict):
                self.service.register(other)
        self.assertEqual(self.paths.instruments_file.read_bytes(), before)

    def test_pending_commit_reads_back_once_and_preserves_request_projection(self):
        cases = (
            ("match", "spectrum_analyzer", "Ceyear,4082F", ("supported", "none")),
            ("match", "spectrum_analyzer", "Other,4082F", ("unsupported", "known_rule_rejection")),
            ("match", "signal_generator", None, ("undeclared", "rule_undeclared")),
            ("match", "spectrum_analyzer", None, ("undeclared", "identity_insufficient")),
            ("missing", "spectrum_analyzer", None, None),
            ("mismatch", "spectrum_analyzer", None, None),
            ("read-error", "spectrum_analyzer", None, None),
        )
        for outcome, role, raw_idn, expected in cases:
            with self.subTest(outcome=outcome, expected=expected):
                self.paths.instruments_file.unlink(missing_ok=True)
                request = replace(self.request, role=role, raw_idn=raw_idn)
                registry = InstrumentRegistry.load(self.paths.instruments_file)
                instrument = registry.register_new(request.identity, role, request.endpoint)
                pending = instrument_registry.InstrumentRegistryCommitPendingError(
                    self.paths.instruments_file, request.identity.device_key,
                    identity=request.identity, role=role, endpoint=request.endpoint,
                    label="wrong" if outcome == "mismatch" else instrument.label,
                    expected_entry=registry.raw["instruments"][0], cause=OSError("release failed"),
                )
                if outcome == "missing":
                    self.paths.instruments_file.unlink()
                before = (self.paths.instruments_file.read_bytes()
                          if self.paths.instruments_file.exists() else None)
                read_error = JSONDecodeError("Readback failed", "{", 1)
                with (
                    patch.object(InstrumentRegistry, "register_new", side_effect=pending) as write,
                    patch.object(
                        InstrumentRegistry, "load", wraps=InstrumentRegistry.load,
                        side_effect=[DEFAULT, read_error] if outcome == "read-error" else None,
                    ) as load,
                ):
                    if expected is None:
                        with self.assertRaises(DeviceRegistrationUnconfirmed) as unconfirmed:
                            self.service.register(request)
                        if outcome == "read-error":
                            self.assertIs(unconfirmed.exception.__cause__, read_error)
                            self.assertEqual(load.call_args_list, [call(self.paths.instruments_file)] * 2)
                    else:
                        result = self.service.register(request)
                        self.assertEqual(result.instrument, instrument)
                        self.assertEqual((result.model_support_status, result.model_support_reason), expected)
                    write.assert_called_once_with(request.identity, role, request.endpoint)
                after = (self.paths.instruments_file.read_bytes()
                         if self.paths.instruments_file.exists() else None)
                self.assertEqual(after, before)
