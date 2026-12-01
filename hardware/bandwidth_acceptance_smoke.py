"""Gated Ceyear 4082F acceptance of the production fixed-bandwidth setup."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Mapping

from hardware.read_only_smoke import SmokeExecutionError, resolve_report_path, write_report
from instrument import spectrum_bandwidth
from instrument.drivers.spectrum_analyzer import ScpiSpectrumAnalyzerDriver
from instrument.transport.visa_transport import VisaScpiTransport


MODE = "bandwidth_acceptance"
_GEOMETRY = {"center_hz": "FREQ:CENT", "span_hz": "FREQ:SPAN"}
_MANUAL_START_HZ = (300_000.0, 100_000.0)


def _require_no_device_error(transport: VisaScpiTransport) -> None:
    response = transport.query("SYST:ERR?").strip()
    if int(response.split(",", 1)[0]) != 0:
        raise AssertionError(f"Analyzer SYST:ERR? returned {response!r}")


def _wait(transport: VisaScpiTransport) -> None:
    response = transport.query("*OPC?").strip()
    if response not in {"1", "+1"}:
        raise AssertionError(f"Analyzer *OPC? returned {response!r}")


def _read_geometry(transport: VisaScpiTransport) -> dict[str, float]:
    geometry = {}
    for key, command in _GEOMETRY.items():
        response = transport.query(f"{command}?").strip()
        try:
            value = float(response)
        except ValueError as exc:
            raise ValueError(f"Analyzer {command}? returned invalid frequency {response!r}") from exc
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"Analyzer {command}? returned invalid frequency {response!r}")
        geometry[key] = value
    return geometry


def _write_frequency(transport: VisaScpiTransport, key: str, value: float) -> None:
    # Preserve full readback precision while restoring the exact saved geometry.
    transport.write(f"{_GEOMETRY[key]} {value!r}")


def _geometry_write_order(target: dict[str, float], other: dict[str, float]) -> tuple[str, str]:
    # Move the center with the smaller span, so neither sweep edge needs to
    # move outside the range implied by the two endpoints.
    if target["span_hz"] < other["span_hz"]:
        return "span_hz", "center_hz"
    return "center_hz", "span_hz"


def _geometry_matches(actual: dict[str, float], expected: dict[str, float]) -> bool:
    return all(
        math.isclose(actual[key], value, rel_tol=1e-9, abs_tol=1e-6)
        for key, value in expected.items()
    )


def _check_bandwidth(
    analyzer: ScpiSpectrumAnalyzerDriver, state: dict[str, Any], *, timeout_s: float,
    auto: bool, expected_hz: tuple[float, float] | None = None,
) -> None:
    analyzer.transport.set_timeout_s(timeout_s)
    _wait(analyzer.transport)
    state["rbw_auto"] = analyzer.read_resolution_bandwidth_auto(timeout_s=timeout_s)
    state["vbw_auto"] = analyzer.read_video_bandwidth_auto(timeout_s=timeout_s)
    state["rbw_hz"] = analyzer.read_resolution_bandwidth_hz(timeout_s=timeout_s)
    state["vbw_hz"] = analyzer.read_video_bandwidth_hz(timeout_s=timeout_s)
    _require_no_device_error(analyzer.transport)
    for index, key in enumerate(("rbw", "vbw")):
        if state[f"{key}_auto"] is not auto:
            raise AssertionError(f"{key.upper()} AUTO expected {auto}, read {state[f'{key}_auto']}")
        actual = state[f"{key}_hz"]
        if not math.isfinite(actual) or actual <= 0:
            raise AssertionError(f"{key.upper()} returned invalid bandwidth {actual!r} Hz")
        if expected_hz is not None and not math.isclose(actual, expected_hz[index], rel_tol=1e-6):
            raise AssertionError(f"{key.upper()} expected {expected_hz[index]:g} Hz, read {actual:g} Hz")


def _read_bandwidth_state(analyzer: ScpiSpectrumAnalyzerDriver, timeout_s: float) -> dict[str, Any]:
    return {
        "rbw_auto": analyzer.read_resolution_bandwidth_auto(timeout_s=timeout_s),
        "vbw_auto": analyzer.read_video_bandwidth_auto(timeout_s=timeout_s),
        "rbw_hz": analyzer.read_resolution_bandwidth_hz(timeout_s=timeout_s),
        "vbw_hz": analyzer.read_video_bandwidth_hz(timeout_s=timeout_s),
    }


def _restore_bandwidth_state(
    analyzer: ScpiSpectrumAnalyzerDriver, state: Mapping[str, Any], timeout_s: float,
) -> list[str]:
    try:
        spectrum_bandwidth.restore_spectrum_analyzer_bandwidth(
            analyzer, (state["rbw_hz"], state["vbw_hz"], state["rbw_auto"], state["vbw_auto"]),
            timeout_s=timeout_s,
        )
    except Exception as exc:
        return [str(exc)]
    return []


def _exercise_bandwidth(
    analyzer: ScpiSpectrumAnalyzerDriver, result: dict[str, Any], timeout_s: float,
) -> None:
    transport = analyzer.transport
    fixed_hz = (
        spectrum_bandwidth.DEFAULT_RESOLUTION_BANDWIDTH_HZ,
        spectrum_bandwidth.DEFAULT_VIDEO_BANDWIDTH_HZ,
    )
    original = _read_geometry(transport)
    result["original_geometry"] = original
    original_bandwidth = _read_bandwidth_state(analyzer, timeout_s)
    result["original_bandwidth"] = original_bandwidth
    _require_no_device_error(transport)
    # Both probe values differ from the corresponding saved value. Probe after
    # the helper so a frequency/span change that re-enables AUTO fails acceptance.
    probe = {
        "center_hz": 2.3e9 if original["center_hz"] != 2.3e9 else 2.4e9,
        "span_hz": 10e6 if original["span_hz"] != 10e6 else 20e6,
    }
    operation_error: Exception | None = None
    try:
        for name, auto in (("auto_start", True), ("manual_start", False)):
            case: dict[str, Any] = {"before": {}, "after": {}}
            result[name] = case
            analyzer.set_resolution_bandwidth_auto(auto, timeout_s=timeout_s)
            analyzer.set_video_bandwidth_auto(auto, timeout_s=timeout_s)
            if not auto:
                analyzer.set_resolution_bandwidth_hz(_MANUAL_START_HZ[0], timeout_s=timeout_s)
                analyzer.set_video_bandwidth_hz(_MANUAL_START_HZ[1], timeout_s=timeout_s)
            _check_bandwidth(
                analyzer, case["before"], timeout_s=timeout_s, auto=auto,
                expected_hz=None if auto else _MANUAL_START_HZ,
            )
            spectrum_bandwidth.apply_spectrum_analyzer_bandwidth(analyzer, timeout_s=timeout_s)
            _check_bandwidth(analyzer, case["after"], timeout_s=timeout_s, auto=False, expected_hz=fixed_hz)

        transport.set_timeout_s(timeout_s)
        for key in _geometry_write_order(probe, original):
            _write_frequency(transport, key, probe[key])
        _wait(transport)
        result["probe_geometry"] = _read_geometry(transport)
        _require_no_device_error(transport)
        if not _geometry_matches(result["probe_geometry"], probe):
            raise AssertionError(f"Probe geometry expected {probe}, read {result['probe_geometry']}")
        _check_bandwidth(
            analyzer, result.setdefault("after_probe", {}), timeout_s=timeout_s, auto=False, expected_hz=fixed_hz,
        )
    except Exception as exc:
        operation_error = exc
    finally:
        # Try both restores even when one write fails; retain both the execution
        # and recovery errors in the report instead of masking the former.
        try:
            transport.set_timeout_s(timeout_s)
        except Exception as exc:
            result.setdefault("restore_errors", []).append(f"Restore timeout setup: {exc}")
        for key in _geometry_write_order(original, probe):
            try:
                _write_frequency(transport, key, original[key])
            except Exception as exc:
                result.setdefault("restore_errors", []).append(f"{_GEOMETRY[key]}: {exc}")
        try:
            _wait(transport)
            result["restored_geometry"] = _read_geometry(transport)
            _require_no_device_error(transport)
            if not _geometry_matches(result["restored_geometry"], original):
                raise AssertionError(f"Expected {original}, read {result['restored_geometry']}")
        except Exception as exc:
            result.setdefault("restore_errors", []).append(f"Restore verification: {exc}")
    restore_errors = result.get("restore_errors", [])
    if operation_error is None and not restore_errors:
        try:
            _check_bandwidth(
                analyzer, result.setdefault("final_bandwidth", {}), timeout_s=timeout_s,
                auto=False, expected_hz=fixed_hz,
            )
        except Exception as exc:
            operation_error = exc
    if operation_error is not None or restore_errors:
        bandwidth_errors = _restore_bandwidth_state(analyzer, original_bandwidth, timeout_s)
        if bandwidth_errors:
            result["bandwidth_restore_errors"] = bandwidth_errors
            diagnostic = "Analyzer bandwidth restore failed: " + "; ".join(bandwidth_errors)
            if operation_error is not None:
                operation_error.add_note(diagnostic)
            else:
                restore_errors.append(diagnostic)
    if operation_error is not None:
        if restore_errors:
            raise RuntimeError(
                f"{type(operation_error).__name__}: {operation_error}; "
                "Analyzer geometry restore failed: " + "; ".join(restore_errors)
            ) from operation_error
        raise operation_error
    if restore_errors:
        raise RuntimeError("Analyzer geometry restore failed: " + "; ".join(result["restore_errors"]))


def execute_and_write_bandwidth_report(
    config: Mapping[str, Any], resource_manager: Any = None, *,
    config_path: str | Path, hardware_root: str | Path,
    resource_manager_factory: Any = None,
) -> dict[str, Any]:
    """Run after the shared smoke gate; open only the configured analyzer."""
    if config.get("environment") != "hardware_smoke" or config.get("smoke_mode") != MODE:
        raise ValueError(f"Hardware configuration must select smoke_mode={MODE}")
    if type(config.get("max_action_count")) is not int or config["max_action_count"] != 0:
        raise ValueError("Bandwidth acceptance must have max_action_count=0")
    devices = config.get("devices", {})
    if not isinstance(devices, Mapping) or set(devices) != {"spectrum_analyzer"}:
        raise ValueError("Bandwidth acceptance requires exactly one spectrum_analyzer configuration")
    device = devices["spectrum_analyzer"]
    if not isinstance(device, Mapping) or not isinstance(device.get("address"), str) or not device["address"].strip():
        raise ValueError("spectrum_analyzer requires a device address")
    if set(device) - {"address", "timeout_ms"}:
        raise ValueError("Bandwidth acceptance accepts only address and timeout_ms for spectrum_analyzer")
    timeout_ms = device.get("timeout_ms", 5000)
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 60_000:
        raise ValueError("timeout_ms must be an integer from 1 to 60000")
    if not isinstance(config.get("result_path"), (str, Path)) or not str(config["result_path"]).strip():
        raise ValueError("Bandwidth acceptance requires a relative result_path")
    report_path = resolve_report_path(config_path, config["result_path"], hardware_root)
    timeout_s = timeout_ms / 1000

    result: dict[str, Any] = {"operations": [], "closed": False}
    report: dict[str, Any] = {"mode": MODE, "devices": {"spectrum_analyzer": result}, "resources_closed": False}
    manager = resource = transport = None
    failure: Exception | None = None

    def record(operation: str, command: str, response: str | None = None) -> None:
        item = {"operation": operation, "command": command}
        if response is not None:
            item["response"] = response
        result["operations"].append(item)

    try:
        if resource_manager is not None and resource_manager_factory is not None:
            raise ValueError("Pass resource_manager or resource_manager_factory, not both")
        manager = resource_manager
        if manager is None:
            if resource_manager_factory is None:
                import pyvisa

                resource_manager_factory = pyvisa.ResourceManager
            manager = resource_manager_factory()
        resource = manager.open_resource(device["address"], open_timeout=timeout_ms)
        transport = VisaScpiTransport(resource, timeout_s=timeout_s, recorder=record)
        result["identity"] = transport.query("*IDN?").strip()
        spectrum_bandwidth.require_supported_spectrum_analyzer(result["identity"])
        analyzer = ScpiSpectrumAnalyzerDriver(transport)
        analyzer.connect(timeout_s=timeout_s)
        _exercise_bandwidth(analyzer, result, timeout_s)
    except Exception as exc:
        failure = exc
    finally:
        close_errors = []
        if transport is not None:
            try:
                transport.close()
                result["closed"] = True
            except Exception as exc:
                close_errors.append(f"Analyzer close: {exc}")
        elif resource is not None:
            try:
                resource.close()
                result["closed"] = True
            except Exception as exc:
                close_errors.append(f"Analyzer close: {exc}")
        if manager is not None:
            try:
                manager.close()
            except Exception as exc:
                close_errors.append(f"Resource manager close: {exc}")
        report["resources_closed"] = not close_errors
        if close_errors:
            report["close_errors"] = close_errors
            if failure is None:
                failure = RuntimeError("Bandwidth acceptance resource close failed")
    if failure is not None:
        report["error"] = f"{type(failure).__name__}: {failure}"
        if getattr(failure, "__notes__", None):
            report["error_notes"] = list(failure.__notes__)
    write_report(report, report_path)
    if failure is not None:
        raise SmokeExecutionError(str(failure), report) from failure
    return report
