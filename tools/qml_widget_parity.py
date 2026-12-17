"""逐页对照静态版式工具（历史基线已全部退役）。

H7 退役欢迎 Widgets 页面，H8a 退役仪器配置 Widgets 页面后，本工具已没有仍保留的
Widgets 对照页面；旧页面基线按对应归档提交复现，不再在本脚本重建旧控件。保留入口是
为了让旧调用得到明确退役提示而不是静默成功。

用法::

    & "D:\\Anaconda\\envs\\Auto_test\\python.exe" tools/qml_widget_parity.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.evidence_paths import output_argument


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page", default=None)
    parser.add_argument("--measure", action="store_true", help="历史参数")
    parser.add_argument("--output", type=output_argument)
    parser.parse_args(argv)
    print(
        "qml_widget_parity 已退役：欢迎页（H7）与仪表配置页（H8a）的 Widgets 对照页面均已删除；"
        "旧基线请按归档提交复现。",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
