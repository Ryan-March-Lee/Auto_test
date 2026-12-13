"""PG-05 D6：共享 controller 绑定的直接用例与模块闭包。

``PageControllerBindingMixin`` 已从 ``pages`` 迁到 ``controller_binding``；
本模块直接对共享绑定断言，不经过页面注册表，也不构造 Qt 控件：

- 绑定、重绑、关闭与幂等语义（重绑先断开旧连接，关闭后不可再绑）；
- 连接失败回滚与断开失败重试（旧信号不会残留消费）；
- 子进程导入 ``controller_binding`` 后不得加载 ``pages``、Qt 宿主模块。
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

from presentation.qt import controller_binding
from presentation.qt.controller_binding import PageControllerBindingMixin

ROOT = Path(__file__).resolve().parents[2]


class _Signal:
    def __init__(self, *, connect_error=None, disconnect_errors=0):
        self.slots = []
        self.connect_error = connect_error
        self.disconnect_errors = disconnect_errors

    def connect(self, slot):
        if self.connect_error is not None:
            raise self.connect_error
        self.slots.append(slot)

    def disconnect(self, slot):
        if self.disconnect_errors:
            self.disconnect_errors -= 1
            raise RuntimeError("disconnect failed")
        self.slots.remove(slot)


class _Controller:
    def __init__(self, *, progress=None, result=None):
        self.progress = progress or _Signal()
        self.result = result or _Signal()


class _Bound(PageControllerBindingMixin):
    def __init__(self):
        super().__init__()
        self.events = []

    def _connect_controller_signals(self, controller):
        self._connect_signal(controller.progress, self._on_progress)

    def _on_progress(self, value):
        self.events.append(value)

    def on_deactivated(self):
        self.events.append("deactivated")


class PageControllerBindingTests(unittest.TestCase):
    def test_rebinding_disconnects_the_previous_controller(self):
        binding = _Bound()
        first = _Controller()
        second = _Controller()

        binding.bind_controller(first)
        first.progress.slots[0](10)
        binding.bind_controller(second)
        second.progress.slots[0](20)

        self.assertEqual(binding.events, [10, 20])
        self.assertEqual(first.progress.slots, [])
        self.assertEqual(len(second.progress.slots), 1)
        self.assertIs(binding.controller, second)

    def test_close_is_idempotent_and_blocks_rebinding(self):
        binding = _Bound()
        controller = _Controller()
        binding.bind_controller(controller)

        binding.close()
        binding.close()

        self.assertIsNone(binding.controller)
        self.assertEqual(controller.progress.slots, [])
        self.assertEqual(binding.events, ["deactivated"])
        with self.assertRaises(RuntimeError):
            binding.bind_controller(controller)

    def test_none_controller_is_rejected(self):
        with self.assertRaises(TypeError):
            _Bound().bind_controller(None)

    def test_failed_connection_rolls_back_earlier_signals(self):
        class _TwoSignal(_Bound):
            def _connect_controller_signals(self, controller):
                super()._connect_controller_signals(controller)
                self._connect_signal(controller.result, self._on_progress)

        controller = _Controller(result=_Signal(connect_error=RuntimeError("connect failed")))
        binding = _TwoSignal()

        with self.assertRaisesRegex(RuntimeError, "connect failed"):
            binding.bind_controller(controller)

        self.assertIsNone(binding.controller)
        self.assertEqual(controller.progress.slots, [])
        self.assertEqual(controller.result.slots, [])

    def test_failed_disconnect_keeps_the_signal_for_the_next_cleanup(self):
        progress = _Signal(disconnect_errors=1)
        result = _Signal()

        class _TwoSignal(_Bound):
            def _connect_controller_signals(self, controller):
                self._connect_signal(controller.progress, self._on_progress)
                self._connect_signal(controller.result, self._on_progress)

        binding = _TwoSignal()
        binding.bind_controller(_Controller(progress=progress, result=result))

        with self.assertRaisesRegex(RuntimeError, "disconnect failed"):
            binding.close()

        self.assertTrue(binding._closed)
        self.assertIsNone(binding.controller)
        self.assertEqual(progress.slots, [binding._on_progress])
        self.assertEqual(result.slots, [])

        binding.close()
        self.assertEqual(progress.slots, [])

    def test_shared_binding_is_not_a_pages_export(self):
        from presentation.qt import pages

        self.assertIsInstance(_Bound(), PageControllerBindingMixin)
        self.assertIs(pages.BasePage.__mro__[1], PageControllerBindingMixin)
        self.assertNotIn("PageControllerBindingMixin", pages.__all__)

    def test_importing_the_binding_module_does_not_load_pages_or_hosts(self):
        code = (
            "import json, sys\n"
            "import presentation.qt.controller_binding\n"
            "names = sorted(sys.modules)\n"
            "print(json.dumps({\n"
            "    'pages': [n for n in names if n == 'presentation.qt.pages'],\n"
            "    'hosts': [n for n in names if n in (\n"
            "        'PySide6.QtWidgets', 'PySide6.QtQuickWidgets',\n"
            "        'presentation.qt.quick.host')],\n"
            "}))\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), '{"pages": [], "hosts": []}')
        self.assertIs(controller_binding.PageControllerBindingMixin, PageControllerBindingMixin)


if __name__ == "__main__":
    unittest.main()