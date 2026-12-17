"""真实窗口手动验收（历史场景已随 H8a 退役）。

H8a 删除了 Widgets 仪表配置页面及其等待/发牌/翻牌覆盖层，旧场景依赖的页面与
控件已不存在。入口保留并返回退出码 2，提示按归档提交复现旧 Widgets 基线。
QML 发现页的交互帧由 ``tools/capture_discovery_interaction.py`` 采集。

用法::

    & "D:\\Anaconda\\envs\\Auto_test\\python.exe" tools/manual_acceptance.py
"""

from __future__ import annotations

import argparse
import sys


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale", type=float, default=None, help="历史参数")
    parser.add_argument("--label", default="", help="历史参数")
    parser.add_argument("--output", default=None, help="历史参数")
    parser.add_argument("--only", nargs="+", default=None, help="历史参数")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    _parse_args(argv)
    print(
        "manual_acceptance 已随 H8a 退役：Widgets 仪表配置页面与发现动画覆盖层已删除，"
        "旧真实窗口验收请按归档提交复现；QML 发现页交互帧请使用 "
        "tools/capture_discovery_interaction.py。",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
