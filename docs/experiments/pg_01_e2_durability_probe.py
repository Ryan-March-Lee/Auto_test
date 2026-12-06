"""PG-01 E-2 Windows 原子替换耐久性能力探针；不接入生产，只操作临时目录。

区分三类证据：普通替换失败、子进程崩溃、系统崩溃/断电。本探针只执行前两类，
并探测 Windows 目录句柄的 flush 能力；真正的断电需要专门设备与授权，不能由此推断。
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from infrastructure.filesystem.atomic_json import read_json, write_json_atomic  # noqa: E402


def _directory_flush_probe(directory: Path) -> dict[str, object]:
    result: dict[str, object] = {}
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError as error:
        result["python_os_open_directory"] = f"{type(error).__name__}: {error}"
    else:
        try:
            os.fsync(descriptor)
            result["python_os_open_directory"] = "fsync succeeded"
        except OSError as error:
            result["python_os_open_directory"] = f"fsync {type(error).__name__}: {error}"
        finally:
            os.close(descriptor)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p
    flush_file = kernel32.FlushFileBuffers
    flush_file.argtypes = [ctypes.c_void_p]
    flush_file.restype = ctypes.c_int
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int
    invalid = ctypes.c_void_p(-1).value
    # FILE_FLAG_BACKUP_SEMANTICS 允许打开目录；目录 FlushFileBuffers 需要读写句柄，
    # desired_access=0 会返回 WinError 5，形成“不支持”的假阴性。
    generic_read_write = 0x80000000 | 0x40000000
    share_read_write_delete = 0x1 | 0x2 | 0x4
    open_existing = 3
    file_flag_backup_semantics = 0x02000000
    result["win_directory_access"] = "GENERIC_READ | GENERIC_WRITE"
    handle = create_file(
        str(directory), generic_read_write, share_read_write_delete, None,
        open_existing, file_flag_backup_semantics, None,
    )
    if handle in (None, invalid):
        result["win_createfile_directory"] = f"failed winerror={ctypes.get_last_error()}"
    else:
        try:
            result["win_createfile_directory"] = "opened"
            result["win_flushfilebuffers_directory"] = (
                "succeeded" if flush_file(handle) else f"failed winerror={ctypes.get_last_error()}"
            )
        finally:
            close_handle(handle)
    return result


def run_probe() -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="pg01-e2-") as temporary:
        directory = Path(temporary)
        target = directory / "document.json"
        write_json_atomic(target, {"value": 1})
        result: dict[str, object] = {
            "platform": sys.platform,
            "python": sys.version,
            "volume_root": str(directory.resolve().anchor),
            "fsync_then_replace_visible": read_json(target),
        }

        original = target.read_bytes()
        with patch("infrastructure.filesystem.atomic_json.os.replace", side_effect=PermissionError(5, "denied")):
            try:
                write_json_atomic(target, {"value": 2})
            except PermissionError:
                result["replace_failure_old_file_preserved"] = target.read_bytes() == original
            else:
                result["replace_failure_old_file_preserved"] = False

        child_code = (
            "import os, sys\n"
            "from infrastructure.filesystem.atomic_json import write_json_atomic\n"
            "write_json_atomic(sys.argv[1], {'value': 3})\n"
            "os._exit(7)\n"
        )
        child = subprocess.run(
            [sys.executable, "-c", child_code, str(target)],
            cwd=str(Path(__file__).resolve().parents[2]),
            check=False,
        )
        result["process_crash_exit_code"] = child.returncode
        result["process_crash_visible_document"] = read_json(target)
        result["directory_flush"] = _directory_flush_probe(directory)
        result["power_loss_test"] = "not run: requires dedicated hardware and authorization"
        return result


if __name__ == "__main__":
    print(json.dumps(run_probe(), ensure_ascii=False, indent=2))
