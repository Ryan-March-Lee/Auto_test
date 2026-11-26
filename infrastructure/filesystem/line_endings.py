"""文本文件的行尾规范化与摘要。

仓库里的数据包（``mock_data/*/scenario.json`` 等）用 SHA-256 记录"生成时的字节事实"，
但同一份入库内容在不同机器上会因 ``core.autocrlf`` 检出成 CRLF 或 LF：直接对工作区
字节取摘要会让一个平台无关的数据包结论绑定到检出方式（A 机器通过、B 机器报“数据包被
修改”）。

本模块只回答一个问题：**按行尾规范化后的字节取摘要**。换行以外任何字节变化仍然逐字节
可见，因此“数据漂移”不被掩盖，只是不再把换行当成漂移。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .paths import PathLike


def normalize_line_endings(data: bytes) -> bytes:
    """把 CRLF 规范成 LF；其余字节原样保留。"""
    return data.replace(b"\r\n", b"\n")


def canonical_file_sha256(path: PathLike) -> str:
    """按 LF 规范化后的字节返回文件 SHA-256。

    分块读取，避免把几 MB 的场景文件整体留在内存；规范化只可能缩短数据，
    因此按块处理时先把行尾处可能被切断的 ``\\r`` 留到下一块再判断。
    """
    digest = hashlib.sha256()
    pending_cr = b""
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            data = pending_cr + chunk
            pending_cr = b""
            if data.endswith(b"\r"):
                pending_cr = b"\r"
                data = data[:-1]
            digest.update(normalize_line_endings(data))
    if pending_cr:
        digest.update(pending_cr)
    return digest.hexdigest()


__all__ = ["canonical_file_sha256", "normalize_line_endings"]
