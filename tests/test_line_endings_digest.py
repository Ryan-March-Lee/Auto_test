"""行尾规范化摘要的契约（数据包摘要与检出方式无关）。

``readings.json`` 的 ``source`` 记录生成时场景/打包结果的 SHA-256，运行期按同一
口径复核。入库内容是 LF，但 ``core.autocrlf`` 会让本机检出成 CRLF；摘要必须只看
换行规范化后的字节，才能让数据包结论不随机器变化。
"""

import hashlib
import tempfile
import unittest
from pathlib import Path

from infrastructure.filesystem.line_endings import (
    canonical_file_sha256,
    normalize_line_endings,
)


class LineEndingNormalizationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def _write(self, name: str, payload: bytes) -> Path:
        path = self.directory / name
        path.write_bytes(payload)
        return path

    def test_crlf_and_lf_produce_the_same_digest(self):
        lf_payload = '{"a": 1,\n "b": [1, 2]\n}\n'.encode("utf-8")
        lf = self._write("lf.json", lf_payload)
        crlf = self._write("crlf.json", lf_payload.replace(b"\n", b"\r\n"))

        self.assertEqual(canonical_file_sha256(lf), canonical_file_sha256(crlf))

    def test_content_changes_still_change_the_digest(self):
        first = self._write("first.json", b'{"a": 1}\n')
        second = self._write("second.json", b'{"a": 2}\n')

        self.assertNotEqual(
            canonical_file_sha256(first), canonical_file_sha256(second)
        )

    def test_cardinality_and_size_still_change_the_digest(self):
        """换行不算漂移，但多一个空格、少一个换行都仍然是数据变化。"""
        base = b'{"a": 1,\n "b": 2}\n'
        exact = self._write("exact.json", base)
        spaced = self._write("spaced.json", base.replace(b'": 1', b'":  1'))
        fewer_newlines = self._write("short.json", base.replace(b"\n", b"", 1))

        self.assertNotEqual(canonical_file_sha256(exact), canonical_file_sha256(spaced))
        self.assertNotEqual(
            canonical_file_sha256(exact), canonical_file_sha256(fewer_newlines)
        )

    def test_trailing_carriage_return_is_preserved(self):
        # 规范化只处理 CRLF 对：孤立的 CR 是内容，不能被当成换行。
        self.assertEqual(normalize_line_endings(b"a\rb"), b"a\rb")
        self.assertEqual(normalize_line_endings(b"a\r\nb"), b"a\nb")
        path = self._write("trailing.json", b"a\r\nb\r")
        self.assertEqual(canonical_file_sha256(path), hashlib.sha256(b"a\nb\r").hexdigest())

    def test_chunk_boundary_splitting_a_crlf_is_handled(self):
        """分块读取时 CR 与 LF 可能落在两块之间，摘要仍要等于一次读入的结果。"""
        prefix = b"x" * (1024 * 1024 - 1)
        chunked = self._write("chunked.json", prefix + b"\r\ny\r\n")

        self.assertEqual(
            canonical_file_sha256(chunked), hashlib.sha256(prefix + b"\ny\n").hexdigest()
        )


if __name__ == "__main__":
    unittest.main()
