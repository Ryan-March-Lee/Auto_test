"""使用项目配置的 Python 解释器启动独立 QML 预览。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from infrastructure.runtime import configured_python


def main() -> int:
    """转交给项目启动器，保持 QML 入口与常规启动检查一致。"""
    interpreter = configured_python()
    if interpreter is None:
        print(
            "未配置项目 Python 解释器，请在项目根目录 .env 中设置 AUTO_TEST_PYTHON。",
            file=sys.stderr,
        )
        return 4
    if not interpreter.is_file():
        print(f"项目 Python 解释器不存在: {interpreter}", file=sys.stderr)
        return 4

    try:
        result = subprocess.run(
            [str(interpreter), str(PROJECT_ROOT / "launcher.py"), "--quick-preview"],
            cwd=PROJECT_ROOT,
            check=False,
        )
    except OSError as error:
        print(f"无法启动 QML 预览: {error}", file=sys.stderr)
        return 6
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
