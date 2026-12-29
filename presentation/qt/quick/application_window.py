"""Local Qt Quick window loader for the independent wizard assembly."""

from pathlib import Path

from PySide6.QtCore import QCoreApplication, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow

from ..theme import base_font
from ..window_geometry import fit_window_to_screen

CONFIGURATION_WINDOW = Path(__file__).resolve().with_name("ConfigurationWindow.qml")


class ApplicationWindowEngine(QQmlApplicationEngine):
    """独立 QML 引擎宿主；业务安全停机由调用方先完成。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._destroyed = False
        self._exclude_application_directory_import_path()

    def _exclude_application_directory_import_path(self) -> None:
        """移除 Qt 默认加入的 applicationDirPath，避免从解释器目录解析 QML。

        Windows 上 uv/venv 通过启动器运行基础解释器，applicationDirPath 会指向
        共享的基础 Python 安装目录而不是项目虚拟环境；该目录不属于发布边界。
        """
        application_directory = Path(QCoreApplication.applicationDirPath()).resolve()
        import_paths = list(self.importPathList())
        filtered = [
            entry
            for entry in import_paths
            if entry.startswith("qrc:") or Path(entry).resolve() != application_directory
        ]
        if filtered != import_paths:
            self.setImportPathList(filtered)

    @property
    def is_destroyed(self):
        """请求销毁状态；不覆盖 QObject.destroyed 原生信号。"""
        return self._destroyed

    def destroy(self) -> None:
        """公开、幂等的销毁入口；实际 C++ 释放发生在 DeferredDelete。"""
        if self._destroyed:
            return
        self._destroyed = True
        self.deleteLater()

    def load(self, url):
        if self._destroyed:
            raise RuntimeError("QML 引擎已销毁，不能再次加载组件")
        return super().load(url)


def apply_base_font() -> None:
    """把 Widgets 的 ``base_font()`` 装到当前应用，QML 的默认文字度量才会与之一致。

    QML 里没写 ``font.family`` 的文字沿用应用默认字体。不装这份字体时 Qt 只回落到
    ``Sans Serif``（9pt），中文字形的上下伸与行距都和 ``Microsoft YaHei UI`` 不同：
    28pt 标题会从 Widgets 的 47px 变成 49px，整页内容因此向下错开 2px。字体族与磅值
    都取自同一份常量，两个入口的默认文字因此同源。
    """
    app = QGuiApplication.instance()
    if app is None:
        return
    font = base_font()
    current = app.font()
    if list(current.families()) == list(font.families()) and current.pointSizeF() == font.pointSizeF():
        return
    app.setFont(font)


def load_application_window(initial_properties: dict, *, source=CONFIGURATION_WINDOW, plots=(),
                            fit_to_screen=True):
    """Return the owning engine and its hidden (already positioned) root window."""
    from .qml_types import (
        register_action_type,
        register_card_types,
        register_mode_button_type,
    )

    apply_base_font()
    register_mode_button_type()
    register_card_types()
    register_action_type()
    engine = ApplicationWindowEngine()
    try:
        for plot in plots:
            plot.register_provider(engine)
        diagnostics = []

        def capture(errors):
            diagnostics.extend(error.toString() for error in errors)

        engine.warnings.connect(capture)
        try:
            engine.setInitialProperties(initial_properties)
            url = QUrl.fromLocalFile(str(Path(source).resolve()))
            engine.load(url)
            roots = engine.rootObjects()
            if len(roots) != 1 or not isinstance(roots[0], QQuickWindow):
                detail = "\n".join(diagnostics) or "expected one ApplicationWindow"
                raise RuntimeError(f"Unable to load {url.toLocalFile()}:\n{detail}")
        finally:
            engine.warnings.disconnect(capture)
        window = roots[0]
        if fit_to_screen:
            fit_window_to_screen(window)
        return engine, window
    except (OSError, ValueError, RuntimeError, TypeError):
        # 加载失败时调用方拿不到 engine，必须由装配入口收尾。
        engine.deleteLater()
        raise
