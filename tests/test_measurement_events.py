import subprocess
import sys
import unittest
from dataclasses import FrozenInstanceError, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import get_args, get_type_hints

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


class MeasurementS31EventBoundaryTests(unittest.TestCase):
    """S3.1：写失败报警与停机报告复用既有事件集合，不新增“已保存”事件。"""

    def test_write_failure_alarm_reuses_message_event_and_keeps_union_unchanged(self):
        self.assertEqual(
            set(get_args(measurement_events.MeasurementEventType)),
            {getattr(measurement_events, name) for name in _EVENT_NAMES},
        )
        from application.lifecycle.measurement_runtime import (
            InterruptionCause,
            MeasurementInterruptionCoordinator,
        )
        from domain.resume.models import InterruptionKind

        class _Sink:
            def __init__(self):
                self.events = []

            def publish(self, event):
                self.events.append(event)

        sink = _Sink()
        coordinator = MeasurementInterruptionCoordinator(
            run_id="20261226T010203Z_evnt0001",
            stage="cable_loss",
            event_sink=sink,
        )
        report = coordinator.build_report(
            InterruptionCause(
                kind=InterruptionKind.WRITE_FAILURE,
                reason="存档写入失败",
                reason_code="write_failure",
                abnormal=True,
            )
        )
        enriched = coordinator.publish_write_failure_alarm(
            RuntimeError("存储介质不可写"), report
        )
        self.assertEqual(len(sink.events), 1)
        event = sink.events[0]
        self.assertIsInstance(event, measurement_events.MessageEvent)
        self.assertEqual(event.level, "error")
        self.assertIn("RuntimeError", event.message)
        self.assertIn("存储介质不可写", event.message)
        self.assertNotIn("保存成功", event.message)
        self.assertNotIn("成功保存", event.message)
        self.assertFalse(enriched.save_confirmation_requested)
        self.assertFalse(enriched.partial_result_saved)
        self.assertFalse(enriched.formal_result_saved)


if __name__ == "__main__":
    unittest.main()
