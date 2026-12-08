"""Shared GUI integration fixtures that must not be imported from test modules."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from application.configuration_authoring import author_official_configuration


def fully_valid_gui_config(
    *,
    driver_enabled: bool = False,
    estimated_gain_db: float = 1.0,
    driver_max_input_power: float = 10.0,
) -> dict:
    """完整有效的 GUI 组合配置（默认驱动模式关闭，DUT 通道已确认接线）。"""
    return author_official_configuration({
        "schema_version": "1.1",
        "test_frequencies": [2.4],
        "signal_source": {"start_power": -10.0, "stop_power": 0.0, "step": 1.0},
        "compression_point": {"type": "5dB"},
        "driver_mode": (
            {
                "enabled": True,
                "estimated_gain_db": estimated_gain_db,
                "max_input_power": driver_max_input_power,
            }
            if driver_enabled
            else {"enabled": False}
        ),
        "attenuator": {"type": "30dB"},
        "dut_config": {
            "max_input_power": 30.0,
            "power_supply_count": 1,
            "drain_channel": {"supply_id": "DP8B1519", "channel": "CH2"},
        },
        "instruments": {
            "signal_generator": {"address": "sim::sg", "model": "SG", "enabled": True},
            "spectrum_analyzer": {"address": "sim::sa", "model": "SA", "enabled": True},
            "power_supplies": {
                "DP8B1519": {
                    "label": "DP8B1519",
                    "device_key": "rigol technologies:dp8b214901519",
                    "full_code": "DP8B214901519",
                    "model": "DP832A",
                    "address": "sim::ps1",
                    "enabled": True,
                    "channels": {
                        "CH1": {
                            "voltage": {"value": 2.8},
                            "current": {"value": 0.1},
                        },
                        "CH2": {
                            "voltage": {"value": 28.0},
                            "current": {"value": 2.0},
                        },
                    },
                }
            },
        },
        "device_bindings": {
            "signal_generator": {"visa_address": "sim::sg", "source": "scan"},
            "spectrum_analyzer": {"visa_address": "sim::sa", "source": "scan"},
            "power_supplies": {
                "DP8B1519": {
                    "device_key": "rigol technologies:dp8b214901519",
                    "full_code": "DP8B214901519",
                    "visa_address": "sim::ps1",
                    "source": "scan",
                }
            },
        },
        "power_supply_assignment": {
            "driver_amplifier": {
                "power_plan": {"power_sequence": [], "inter_channel_delay_s": 0.0},
            },
            "dut_amplifier": {
                "power_plan": {
                    "power_sequence": [
                        {"supply_id": "DP8B1519", "channel": "CH1"},
                        {"supply_id": "DP8B1519", "channel": "CH2"},
                    ],
                    "inter_channel_delay_s": 2.0,
                },
            },
        },
    })


class RecordingConnectionWorker:
    """Connection worker double: records start/stop without opening a device."""

    def __init__(self, run):
        self.run = run
        self.started = False
        self.stopped = False
        self.unreleased_port = None
        self.signals = SimpleNamespace(
            finished=MagicMock(),
            result=MagicMock(),
            stopped=MagicMock(),
            error=MagicMock(),
            message=MagicMock(),
            progress=MagicMock(),
        )

    def start(self):
        self.started = True

    def isRunning(self):
        return False

    def stop(self):
        self.stopped = True

    def wait(self, timeout_ms=None):
        return True


class ConnectedPort:
    """Measurement port double with deterministic, successful close behavior."""

    def __init__(self):
        self.close_calls = 0

    def close_all(self, *, close_rf=False):
        self.close_calls += 1
        return []


__all__ = ["ConnectedPort", "RecordingConnectionWorker", "fully_valid_gui_config"]
