"""检查常用控件变量的清理登记，不匹配注释、字符串或普通文件句柄。"""

import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]
SCANNED_DIRECTORIES = (
    ROOT / "tests" / "ui",
    ROOT / "tests" / "integration",
)
_WIDGET_NAMES = frozenset({"button", "card", "dialog", "host", "page", "panel", "widget", "window"})


def _close_only_lines(source: str) -> list[int]:
    offenders = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        if not isinstance(node.func, ast.Attribute) or node.func.attr != "addCleanup":
            continue
        callback = node.args[0]
        if not isinstance(callback, ast.Attribute) or callback.attr != "close":
            continue
        receiver = callback.value
        name = receiver.id if isinstance(receiver, ast.Name) else (
            receiver.attr if isinstance(receiver, ast.Attribute) else ""
        )
        if name in _WIDGET_NAMES:
            offenders.append(node.lineno)
    return sorted(offenders)


def _offending_lines():
    offenders = []
    for directory in SCANNED_DIRECTORIES:
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("test_*.py")):
            for number in _close_only_lines(path.read_text(encoding="utf-8-sig")):
                offenders.append(f"{path.relative_to(ROOT)}:{number}")
    return offenders


class QtWidgetCleanupGateTests(unittest.TestCase):
    def test_multiline_call_is_detected_but_comments_and_file_cleanup_are_not(self):
        source = """\
# self.addCleanup(window.close)
self.addCleanup(file.close)
self.addCleanup(
    self.window.close,
)
"""
        self.assertEqual(_close_only_lines(source), [3])

    def test_cleanup_destroys_widgets_instead_of_only_closing_them(self):
        offenders = _offending_lines()
        self.assertEqual(
            offenders,
            [],
            "清理阶段请改用 tests.support.qt_cleanup.destroy_widgets：\n"
            + "\n".join(offenders),
        )


if __name__ == "__main__":
    unittest.main()
