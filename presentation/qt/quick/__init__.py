"""Qt Quick components embedded in the Qt Widgets presentation.

``QML_IMPORT_PATH`` 必须指向本目录：欢迎页的 ``ModeButtonPainted`` 来自 Python 注册的
``ParityButton`` 模块，它在 :file:`ParityButton/qmldir` 里登记。``QQmlEngine`` 默认只
扫描它自己的默认导入路径，本目录不在其中，于是 ``import ParityButton 1.0`` 会报
"module is not installed"。这里在包被导入时补上这一条，Widgets 宿主（``QuickHost``）与
独立窗口引擎因此都能解析到它。
"""

from __future__ import annotations

import os
from pathlib import Path

_DIRECTORY = Path(__file__).resolve().parent
_QML_IMPORT_PATH = "QML_IMPORT_PATH"


def _expose_qml_import_path() -> None:
    """把本目录加进 ``QML_IMPORT_PATH``，已有的路径原样保留。"""
    entries = [
        item
        for item in os.environ.get(_QML_IMPORT_PATH, "").split(os.pathsep)
        if item
    ]
    if str(_DIRECTORY) in entries:
        return
    entries.insert(0, str(_DIRECTORY))
    os.environ[_QML_IMPORT_PATH] = os.pathsep.join(entries)


_expose_qml_import_path()
