"""QML 源码检查和当前发布目录的隔离加载门禁。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import PySide6

from release_manifest import RELEASE_FILES, build_manifest


ROOT = Path(__file__).resolve().parents[1]
QML_DIRECTORY = Path("presentation/qt/quick")

# 由发布目录之外的进程执行。加载全部组件，再用现有生产装配实例化启动页。
_LOAD_RELEASE = """
import sys
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QImageReader
from PySide6.QtQml import QQmlComponent, QQmlEngine
from PySide6.QtQuickWidgets import QQuickWidget

release = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(release))
from presentation.qt.main_window import MainWindow, build_application
from presentation.qt.connection_diagrams import PICTURE_FILES
from presentation.qt.theme import WELCOME_BACKGROUND_FILE

app = build_application([])
images = [WELCOME_BACKGROUND_FILE, *PICTURE_FILES]
images.extend(release / path for path in sys.argv[2].splitlines())
for image in images:
    if not image.resolve().is_relative_to(release) or QImageReader(str(image)).read().isNull():
        raise RuntimeError(f'Release image not found or cannot be decoded: {image}')

engine = QQmlEngine()
for relative in sys.argv[3:]:
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(release / relative)))
    if not component.isReady():
        raise RuntimeError(component.errorString())

window = MainWindow()
try:
    window.show()
    app.processEvents()
    hosts = window.findChildren(QQuickWidget)
    if not window.welcome_page.isVisible():
        raise RuntimeError('Production window did not show the welcome page')
    if not any(Path(host.source().toLocalFile()).name == 'TestConfigurationForm.qml' for host in hosts):
        raise RuntimeError('TestConfigurationForm.qml was not mounted by the production window')
    for host in hosts:
        if host.status() != QQuickWidget.Status.Ready:
            raise RuntimeError('\\n'.join(error.toString() for error in host.errors()))
        if not Path(host.source().toLocalFile()).resolve().is_relative_to(release):
            raise RuntimeError(f'QML loaded outside the release: {host.source().toString()}')
finally:
    if not window.close():
        raise RuntimeError('Production window refused to close')
"""


def _qml_sources():
    return sorted(path.relative_to(ROOT) for path in (ROOT / QML_DIRECTORY).rglob("*.qml"))


def _qmllint() -> Path:
    """从 PySide6 锁定安装中定位 qmllint，不依赖开发者全局 PATH。"""
    package_directory = Path(PySide6.__file__).resolve().parent
    names = ("qmllint.exe", "qmllint")
    for name in names:
        candidate = package_directory / name
        if candidate.is_file():
            return candidate
    raise AssertionError(f"当前锁定的 PySide6 安装没有提供 qmllint: {package_directory}")


class QmlReleaseGateTests(unittest.TestCase):
    def test_qml_sources_are_inside_the_declared_release_boundary(self):
        sources = _qml_sources()
        self.assertTrue(sources, "QML 发布目录中没有组件")
        for source in sources:
            relative = source.as_posix()
            with self.subTest(qml=relative):
                self.assertTrue(
                    any(
                        relative == entry or relative.startswith(f"{entry}/")
                        for entry in RELEASE_FILES
                    ),
                    f"{relative} 不在发布清单登记的边界内",
                )

    def test_all_qml_components_pass_locked_qmllint(self):
        sources = _qml_sources()
        self.assertTrue(sources, "QML 发布目录中没有组件")
        completed = subprocess.run(
            [str(_qmllint()), "--max-warnings", "0", *(str(source) for source in sources)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            f"qmllint 检查失败:\n{completed.stdout}\n{completed.stderr}",
        )

    def test_staged_release_loads_and_detects_missing_qml_with_source_location(self):
        with tempfile.TemporaryDirectory(prefix="pa-qml-release-") as directory:
            outside = Path(directory)
            release = outside / "release"
            for entry in build_manifest(ROOT)["release_files"]:
                source, target = ROOT / entry, release / entry
                if source.is_dir():
                    shutil.copytree(
                        source, target, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                    )
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)

            env = os.environ.copy()
            for name in ("QML_IMPORT_PATH", "QML2_IMPORT_PATH", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
                env.pop(name, None)
            env.update(QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software",
                       AUTO_TEST_PYTHON=sys.executable)

            def run(*args):
                return subprocess.run(
                    [sys.executable, "-I", *args], cwd=outside, env=env,
                    capture_output=True, encoding="utf-8", errors="replace", timeout=90,
                )

            for flag in ("--check", "--validate-config"):
                # -I removes the script directory, so add only the staged project root.
                result = run("-c", "import sys; sys.path.insert(0, sys.argv.pop(1)); "
                             "import launcher; sys.exit(launcher.main())", str(release), flag)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            icon_dir = ROOT / "presentation" / "qt" / "assets"
            icons = sorted(path.relative_to(ROOT).as_posix() for path in icon_dir.glob("*.svg"))
            self.assertTrue(icons, "发布目录应包含界面图标")
            load_args = ("-c", _LOAD_RELEASE, str(release), "\n".join(icons))
            sources = [source.as_posix() for source in _qml_sources()]
            result = run(*load_args, *sources)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotRegex(result.stderr, r"\.qml:\d+(?::\d+)?:")

            (release / QML_DIRECTORY / "MeasurementButton.qml").unlink()
            broken = run(*load_args, (QML_DIRECTORY / "Welcome.qml").as_posix())
            self.assertNotEqual(broken.returncode, 0, broken.stdout + broken.stderr)
            self.assertRegex(broken.stderr, r"Welcome\.qml:\d+(?::\d+)?:.*MeasurementButton")


if __name__ == "__main__":
    unittest.main()
