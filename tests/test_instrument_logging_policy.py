"""PG-04 B1：instrument 日志政策与初始化前记录契约。"""

import ast
import importlib
import logging
import subprocess
import sys
import tempfile
import textwrap
import unittest
from io import StringIO
from pathlib import Path

from infrastructure.logging import app_logging
from instrument import _logging


ROOT = Path(__file__).resolve().parents[1]
INSTRUMENT_LOGGER_MODULES = (
    "instrument.flow.cleanup",
    "instrument.power_recovery",
    "instrument.measurement_factory",
    "instrument.power_control",
    "instrument.power_protection",
    "instrument.measurement_adapter",
    "instrument.simulation_port",
    "instrument.spectrum_recovery",
)


class InstrumentLoggingPolicyTests(unittest.TestCase):
    def test_modules_keep_the_existing_logger_names(self):
        for module_name in INSTRUMENT_LOGGER_MODULES:
            with self.subTest(module=module_name):
                module = importlib.import_module(module_name)
                self.assertEqual(module.logger.name, f"pa_auto_test.{module_name}")

    def test_get_logger_is_idempotent_and_does_not_duplicate_the_prefix(self):
        first = _logging.get_logger("instrument.example")
        second = _logging.get_logger("instrument.example")
        prefixed = _logging.get_logger("pa_auto_test.instrument.example")

        self.assertIs(first, second)
        self.assertIs(first, prefixed)
        self.assertEqual(first.name, "pa_auto_test.instrument.example")
        root = logging.getLogger(_logging.ROOT_LOGGER_NAME)
        self.assertEqual(
            sum(isinstance(handler, logging.NullHandler) for handler in root.handlers),
            1,
        )

    def test_records_before_setup_are_silent_and_do_not_reach_root(self):
        script = textwrap.dedent(
            """
            import importlib
            import logging
            from io import StringIO

            for name in (
                "instrument.flow.cleanup",
                "instrument.power_recovery",
                "instrument.measurement_factory",
                "instrument.power_control",
                "instrument.power_protection",
                "instrument.measurement_adapter",
                "instrument.simulation_port",
                "instrument.spectrum_recovery",
            ):
                importlib.import_module(name)

            root_output = StringIO()
            root_handler = logging.StreamHandler(root_output)
            root = logging.getLogger()
            root.addHandler(root_handler)
            logging.getLogger("pa_auto_test.instrument.flow.cleanup").warning(
                "before-setup-marker"
            )
            assert root_output.getvalue() == "", root_output.getvalue()
            assert logging.getLogger("pa_auto_test").propagate is False
            """
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("before-setup-marker", completed.stderr)

    def test_infrastructure_logger_created_first_cannot_leak_instrument_records(self):
        script = textwrap.dedent(
            """
            import logging
            from io import StringIO

            from infrastructure.logging.app_logging import get_logger
            get_logger("app.gui_runtime")
            import instrument.measurement_factory

            output = StringIO()
            handler = logging.StreamHandler(output)
            root = logging.getLogger()
            root.addHandler(handler)
            try:
                logging.getLogger("pa_auto_test.instrument.measurement_factory").warning(
                    "initialization-order-marker"
                )
            finally:
                root.removeHandler(handler)
            assert output.getvalue() == "", output.getvalue()
            assert logging.getLogger("pa_auto_test").propagate is False
            """
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_infrastructure_setup_still_accepts_and_redacts_instrument_records(self):
        app_logging.reset_logging()
        with tempfile.TemporaryDirectory() as directory:
            try:
                log_path = app_logging.setup_logging(directory)
                logger = _logging.get_logger("instrument.flow.cleanup")
                logger.warning(
                    "release TCPIP0::192.168.1.201::inst0::INSTR failed"
                )
                for handler in logging.getLogger(_logging.ROOT_LOGGER_NAME).handlers:
                    handler.flush()
                content = log_path.read_text(encoding="utf-8")
                self.assertIn("pa_auto_test.instrument.flow.cleanup", content)
                self.assertIn("release [REDACTED:visa] failed", content)
                self.assertNotIn("192.168.1.201", content)
            finally:
                app_logging.reset_logging()

    def test_instrument_does_not_import_infrastructure_logging(self):
        violations = []
        for path in (ROOT / "instrument").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    modules = [node.module or ""]
                else:
                    continue
                for module in modules:
                    if module == "infrastructure.logging" or module.startswith(
                        "infrastructure.logging."
                    ):
                        violations.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(violations, [])


if __name__ == "__main__":
    unittest.main()
