"""QML 源码检查和当前发布目录的隔离加载门禁。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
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

# QML 组件里引用的 Python 注册类型（欢迎页的 ModeButtonPainted、仪器卡片的绘制项）必须先
# 注册，与生产装配（QuickHost / QQmlApplicationEngine 加载路径）一致。
from presentation.qt.quick.qml_types import (
    register_action_type,
    register_card_types,
    register_mode_button_type,
)
register_mode_button_type()
register_card_types()
register_action_type()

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

# 让启动器以默认或显式 QML 入口进入事件循环，验证生产装配并正常关窗。
_LOAD_QML_RELEASE = """
import sys
from pathlib import Path

import PySide6
from PySide6.QtCore import QCoreApplication, QLibraryInfo, QTimer
from PySide6.QtQml import qmlContext
from PySide6.QtQuick import QQuickWindow

release = Path(sys.argv.pop(1)).resolve()
sys.path.insert(0, str(release))
import launcher

runtime = Path(PySide6.__file__).resolve().parent
interpreter_directory = Path(sys.executable).resolve().parent
plugins = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath)).resolve()
if not plugins.is_relative_to(runtime):
    raise RuntimeError(f'Qt plugins are outside the locked PySide6 package: {plugins}')
QCoreApplication.setLibraryPaths([str(plugins)])

verified = False

def verify_and_close():
    global verified
    from PySide6.QtGui import QGuiApplication

    app = QGuiApplication.instance()
    windows = app.topLevelWindows()
    try:
        if len(windows) != 1 or not isinstance(windows[0], QQuickWindow):
            raise RuntimeError(f'Expected one Qt Quick application window, got: {windows}')
        window = windows[0]
        if window.objectName() != 'configurationWindow' or not window.isVisible():
            raise RuntimeError('Independent release did not display its application window')
        wizard = window.property('wizard')
        if wizard.page != 'welcome':
            raise RuntimeError(f'Independent release opened unexpected page: {wizard.page}')
        context = qmlContext(window)
        source = Path(context.baseUrl().toLocalFile()).resolve()
        if source != release / 'presentation/qt/quick/ConfigurationWindow.qml':
            raise RuntimeError(f'Independent window loaded outside the release: {source}')
        engine = context.engine()
        allowed = {interpreter_directory, release, release / 'presentation/qt/quick'}
        for entry in engine.importPathList():
            if entry.startswith('qrc:'):
                continue
            path = Path(entry).resolve()
            if path == interpreter_directory or path.is_relative_to(runtime) or path in allowed:
                continue
            raise RuntimeError(f'Unexpected QML import path: {entry}')
        verified = True
    finally:
        if not windows:
            app.exit(1)
        else:
            # The first close is intercepted by QML, which queues the permitted retry.
            windows[0].close()

# A queued callback installed during application construction runs inside app.exec().
from PySide6 import QtGui
class ProbeApplication(QtGui.QGuiApplication):
    def __init__(self, args):
        super().__init__(args)
        QTimer.singleShot(0, verify_and_close)
        QTimer.singleShot(15000, lambda: self.exit(1))

QtGui.QGuiApplication = ProbeApplication
exit_code = launcher.main()
if exit_code == 0 and not verified:
    raise RuntimeError('Independent release exited before the window was verified')
sys.exit(exit_code)
"""


# 让启动器以显式回退入口启动混合窗口的事件循环，通过定时器验证生产装配并正常关窗。
_LOAD_WIDGETS_RELEASE = """
import sys
from pathlib import Path

from PySide6 import QtWidgets
from PySide6.QtCore import QTimer
from PySide6.QtQuickWidgets import QQuickWidget

release = Path(sys.argv.pop(1)).resolve()
sys.path.insert(0, str(release))
import launcher

verified = False

def verify_and_close():
    global verified
    app = QtWidgets.QApplication.instance()
    windows = []
    try:
        from presentation.qt.main_window import MainWindow
        windows = [
            widget for widget in app.topLevelWidgets()
            if isinstance(widget, MainWindow) and widget.isVisible()
        ]
        if len(windows) != 1:
            raise RuntimeError(f'Expected one mixed production window, got: {windows}')
        window = windows[0]
        if not window.welcome_page.isVisible():
            raise RuntimeError('Mixed release did not show the welcome page')
        hosts = window.findChildren(QQuickWidget)
        if not any(Path(host.source().toLocalFile()).name == 'TestConfigurationForm.qml' for host in hosts):
            raise RuntimeError('TestConfigurationForm.qml was not mounted by the mixed release')
        for host in hosts:
            if host.status() != QQuickWidget.Status.Ready:
                raise RuntimeError('\\n'.join(error.toString() for error in host.errors()))
            if not Path(host.source().toLocalFile()).resolve().is_relative_to(release):
                raise RuntimeError(f'QML loaded outside the release: {host.source().toString()}')
        verified = True
    finally:
        if not windows:
            app.exit(1)
        elif not windows[0].close():
            app.exit(1)
        else:
            app.quit()

class ProbeApplication(QtWidgets.QApplication):
    def __init__(self, args):
        super().__init__(args)
        QTimer.singleShot(0, verify_and_close)
        QTimer.singleShot(15000, lambda: self.exit(1))

QtWidgets.QApplication = ProbeApplication
try:
    exit_code = launcher.main()
except SystemExit as error:
    exit_code = int(error.code or 0)
if exit_code == 0 and not verified:
    raise RuntimeError('Mixed release exited before the window was verified')
sys.exit(exit_code)
"""


def _qml_sources():
    return sorted(path.relative_to(ROOT) for path in (ROOT / QML_DIRECTORY).rglob("*.qml"))


def _release_files(root, entries):
    """按声明边界列出实际应进入隔离副本的文件，排除运行时字节码缓存。"""
    files = []
    for entry in entries:
        source = root / entry
        if source.is_dir():
            files.extend(
                path.relative_to(root).as_posix()
                for path in source.rglob("*")
                if path.is_file()
                and "__pycache__" not in path.parts
                and path.suffix != ".pyc"
            )
        elif source.is_file():
            files.append(entry)
    return sorted(set(files))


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

    def test_release_manifest_matches_the_declared_release_boundary(self):
        manifest = build_manifest(ROOT)
        missing = [entry for entry in RELEASE_FILES if not (ROOT / entry).exists()]
        self.assertEqual(missing, [], f"发布清单声明的路径缺失: {missing}")
        self.assertEqual(manifest["release_files"], list(RELEASE_FILES))

    def test_staged_release_loads_and_detects_missing_qml_with_source_location(self):
        with tempfile.TemporaryDirectory(prefix="pa-qml-release-") as directory:
            outside = Path(directory)
            release = outside / "release"
            manifest = build_manifest(ROOT)
            self.assertEqual(manifest["release_files"], list(RELEASE_FILES))
            for entry in manifest["release_files"]:
                source, target = ROOT / entry, release / entry
                if source.is_dir():
                    shutil.copytree(
                        source, target, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                    )
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
            expected = _release_files(ROOT, manifest["release_files"])
            actual = sorted(
                path.relative_to(release).as_posix()
                for path in release.rglob("*")
                if path.is_file()
            )
            self.assertEqual(
                actual,
                expected,
                "发布隔离产物清单与 release_manifest.py 声明不一致："
                f"缺少 {sorted(set(expected) - set(actual))}，"
                f"多出 {sorted(set(actual) - set(expected))}",
            )

            env = os.environ.copy()
            for name in ("QML_IMPORT_PATH", "QML2_IMPORT_PATH", "QT_PLUGIN_PATH",
                         "QT_QPA_PLATFORM_PLUGIN_PATH", "QT_QUICK_CONTROLS_CONF"):
                env.pop(name, None)
            env.update(QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software",
                       QML_DISABLE_DISK_CACHE="1", AUTO_TEST_PYTHON=sys.executable)

            def run_probe(label, args):
                try:
                    return subprocess.run(
                        [sys.executable, "-I", "-B", *args], cwd=outside, env=env,
                        capture_output=True, encoding="utf-8", errors="replace", timeout=90,
                    )
                except (OSError, subprocess.TimeoutExpired) as error:
                    error.add_note(f"发布探针: {label}")
                    raise

            def run_batch(pool, probes):
                # 先提交整批，再按声明顺序收齐结果；下一次修改发布副本必须等本批结束。
                pending = [(label, pool.submit(run_probe, label, args)) for label, args in probes]
                return [(label, future.result()) for label, future in pending]

            def assert_clean_success(label, result):
                self.assertEqual(result.returncode, 0, f"{label}: {result.stdout}{result.stderr}")
                self.assertNotRegex(result.stderr, r"\.qml:\d+(?::\d+)?:", label)

            # -I removes the script directory, so add only the staged project root.
            launcher_script = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
                               "import launcher; sys.exit(launcher.main())")
            qml_args = ("-c", _LOAD_QML_RELEASE, str(release))
            widgets_args = ("-c", _LOAD_WIDGETS_RELEASE, str(release), "--widgets")
            workers = min(3, os.cpu_count() or 1)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                # 先并发验证启动检查；此时仍是无 config.json 的隔离副本。
                checks = run_batch(pool, [
                    ("launcher --check", ("-c", launcher_script, str(release), "--check")),
                    ("launcher --validate-config",
                     ("-c", launcher_script, str(release), "--validate-config")),
                ])
                for label, result in checks:
                    self.assertEqual(result.returncode, 0, f"{label}: {result.stdout}{result.stderr}")
                self.assertFalse(
                    (release / "config.json").exists(),
                    "启动检查阶段不应生成 config.json",
                )

                icon_dir = ROOT / "presentation" / "qt" / "assets"
                icons = sorted(path.relative_to(ROOT).as_posix() for path in icon_dir.glob("*.svg"))
                self.assertTrue(icons, "发布目录应包含界面图标")
                load_args = ("-c", _LOAD_RELEASE, str(release), "\n".join(icons))
                sources = [source.as_posix() for source in _qml_sources()]
                # 只让首个混合窗口生成配置，避免与 --widgets 并发写入。
                result = run_probe("load_release", (*load_args, *sources))
                assert_clean_success("load_release", result)
                self.assertTrue(
                    (release / "config.json").is_file(),
                    "加载发布后应已生成 config.json",
                )

                results = run_batch(pool, [
                    ("launcher default", qml_args),
                    ("launcher --quick-preview", (*qml_args, "--quick-preview")),
                    ("launcher --widgets", widgets_args),
                ])
                for label, result in results:
                    assert_clean_success(label, result)

                (release / QML_DIRECTORY / "MeasurementButton.qml").unlink()
                broken = run_batch(pool, [
                    ("missing MeasurementButton / load_release",
                     (*load_args, (QML_DIRECTORY / "Welcome.qml").as_posix())),
                    ("missing MeasurementButton / default", qml_args),
                    ("missing MeasurementButton / --quick-preview",
                     (*qml_args, "--quick-preview")),
                ])
                load_label, load_broken = broken[0]
                self.assertNotEqual(
                    load_broken.returncode, 0,
                    f"{load_label}: {load_broken.stdout}{load_broken.stderr}",
                )
                self.assertRegex(
                    load_broken.stderr,
                    r"Welcome\.qml:\d+(?::\d+)?:.*MeasurementButton",
                )

                diagnostics = []
                for label, broken_result in broken[1:]:
                    self.assertEqual(
                        broken_result.returncode, 6,
                        f"{label}: {broken_result.stdout}{broken_result.stderr}",
                    )
                    match = re.search(
                        r"ConfigurationWindow\.qml:\d+(?::\d+)?:.*MeasurementButton",
                        broken_result.stderr,
                    )
                    self.assertIsNotNone(
                        match, f"{label}: {broken_result.stdout}{broken_result.stderr}"
                    )
                    diagnostics.append(match.group(0))
                self.assertEqual(diagnostics[0], diagnostics[1])

                (release / "presentation/qt/main_window.py").unlink()
                broken_widgets = run_probe("missing main_window.py / --widgets", widgets_args)
                self.assertEqual(
                    broken_widgets.returncode, 6,
                    f"missing main_window.py / --widgets: {broken_widgets.stdout}{broken_widgets.stderr}",
                )
                self.assertIn(
                    "GUI 启动失败: presentation/qt/main_window.py 文件不存在",
                    broken_widgets.stderr,
                )

if __name__ == "__main__":
    unittest.main()
