import subprocess
import sys
import unittest
from dataclasses import FrozenInstanceError, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import get_args, get_type_hints

import app.events as legacy_events
from application.dto import measurement_events
from application.ports import measurement_events as measurement_event_ports


_EVENT_NAMES = (
    "ProgressEvent",
    "RecoveryProgressEvent",
    "MessageEvent",
    "RealtimeDataEvent",
    "CheckpointEvent",
    "CompletedEvent",
    "StoppedEvent",
    "FailedEvent",
)


class MeasurementEventContractTests(unittest.TestCase):
    def test_legacy_entry_reexports_the_same_event_objects(self):
        for name in ("MeasurementEvent", "MeasurementEventType", *_EVENT_NAMES):
            with self.subTest(name=name):
                self.assertIs(getattr(legacy_events, name), getattr(measurement_events, name))
        self.assertIs(legacy_events.EventSink, measurement_event_ports.EventSink)

    def test_event_fields_and_defaults_are_unchanged(self):
        timestamp = datetime(2026, 12, 9, tzinfo=timezone.utc)
        cases = (
            (measurement_events.ProgressEvent("run-1", timestamp), {"fraction": 0.0, "stage": ""}),
            (
                measurement_events.RecoveryProgressEvent(
                    "run-1", timestamp, phase="scanning", supply_id="supply-1", message="扫描中"
                ),
                {
                    "done": 0, "total": 0, "device_kind": "power_supply", "attempt": 0,
                },
            ),
            (measurement_events.MessageEvent("run-1", timestamp), {"message": "", "level": "info"}),
            (
                measurement_events.RealtimeDataEvent("run-1", timestamp),
                {"measurement": "", "data": {}},
            ),
            (
                measurement_events.CheckpointEvent("run-1", timestamp),
                {"checkpoint": "", "prompt": "", "required": True},
            ),
            (measurement_events.CompletedEvent("run-1", timestamp), {"result_id": ""}),
            (measurement_events.StoppedEvent("run-1", timestamp), {"reason": "", "emergency": False}),
            (
                measurement_events.FailedEvent("run-1", timestamp),
                {"error_type": "", "message": ""},
            ),
        )
        for event, defaults in cases:
            with self.subTest(event=type(event).__name__):
                self.assertEqual(event.run_id, "run-1")
                self.assertIs(event.timestamp, timestamp)
                self.assertIsInstance(event, measurement_events.MeasurementEvent)
                values = {item.name: getattr(event, item.name) for item in fields(event)}
                for name, value in defaults.items():
                    self.assertEqual(values[name], value)
                with self.assertRaises(FrozenInstanceError):
                    event.run_id = "run-2"

    def test_default_timestamp_is_current_utc_and_recovery_arguments_are_keyword_only(self):
        before = datetime.now(timezone.utc)
        event = measurement_events.ProgressEvent("run-1")
        after = datetime.now(timezone.utc)
        self.assertLessEqual(before, event.timestamp)
        self.assertLessEqual(event.timestamp, after)
        self.assertEqual(event.timestamp.utcoffset().total_seconds(), 0)
        with self.assertRaises(TypeError):
            measurement_events.RecoveryProgressEvent(
                "run-1", "scanning", "supply-1", "扫描中"
            )

    def test_event_type_alias_contains_only_concrete_published_events(self):
        self.assertEqual(
            set(get_args(measurement_events.MeasurementEventType)),
            {getattr(measurement_events, name) for name in _EVENT_NAMES},
        )

    def test_event_sink_annotation_resolves_at_runtime(self):
        hints = get_type_hints(measurement_event_ports.EventSink.publish)
        self.assertIs(hints["event"], measurement_events.MeasurementEventType)
        self.assertIs(hints["return"], type(None))

    def test_port_and_dto_can_be_imported_first_in_fresh_processes(self):
        root = Path(__file__).resolve().parents[1]
        imports = (
            "import application.ports.measurement_events; import application.dto.measurement_events",
            "import application.dto.measurement_events; import application.ports.measurement_events",
        )
        resolve_hints = (
            "from typing import get_type_hints; "
            "from application.ports.measurement_events import EventSink; "
            "get_type_hints(EventSink.publish)"
        )
        for source in (*imports, *(f"{source}; {resolve_hints}" for source in imports)):
            with self.subTest(source=source):
                result = subprocess.run(
                    [sys.executable, "-c", source],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
