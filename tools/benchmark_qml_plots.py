"""Retired tool: benchmark_qml_plots.

H11 退役了混合 Widgets 主窗口与 Widgets 测量页面宿主，依赖它们的旧工具不再可运行。
历史演示/基准请按归档提交复现；入口保留并返回退出码 2，避免静默成功。
"""

from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=None, help="历史参数")
    parser.add_argument("--fps", type=int, default=None, help="历史参数")
    parser.add_argument("--speed", type=float, default=None, help="历史参数")
    parser.add_argument("--verbose", action="store_true", help="历史参数")
    parser.add_argument("--repetitions", type=int, default=None, help="历史参数")
    parser.parse_args(argv)
    print(
        "benchmark_qml_plots 已随 H11 退役：Widgets 混合窗口与旧测量页面/宿主已删除，"
        "历史产物请按归档提交复现。",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
