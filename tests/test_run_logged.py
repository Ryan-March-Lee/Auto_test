"""Contract tests for the standalone evidence command wrapper."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import run_logged


class RunLoggedTests(unittest.TestCase):
    def test_run_logged_records_successful_command(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            with patch.object(run_logged, 'PROJECT_ROOT', project), patch.object(
                run_logged, 'evidence_path', side_effect=lambda group: project / 'artifacts' / group / 'run'
            ):
                code = run_logged.main(['--group', 'pg05/F7/review', '--', sys.executable, '-c',
                                        "import sys; print('中文输出'); print('诊断', file=sys.stderr)"])
            output = project / 'artifacts' / 'pg05' / 'F7' / 'review' / 'run'
            self.assertEqual(code, 0)
            self.assertEqual('中文输出\n', (output / 'stdout.log').read_text(encoding='utf-8'))
            self.assertEqual('诊断\n', (output / 'stderr.log').read_text(encoding='utf-8'))
            metadata = json.loads((output / 'metadata.json').read_text(encoding='utf-8'))
            self.assertEqual(metadata['status'], 'passed')
            self.assertEqual(metadata['wrapper_executable'], sys.executable)
            self.assertEqual((output / 'exit-code.txt').read_text(encoding='utf-8'), '0\n')

    def test_missing_program_leaves_diagnostics_and_failure_record(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'evidence'
            with patch.object(run_logged, 'evidence_path', return_value=output):
                code = run_logged.main(['--group', 'probe', '--', str(Path(folder) / 'missing.exe')])
            self.assertEqual(code, 127)
            self.assertIn('missing.exe', (output / 'stderr.log').read_text(encoding='utf-8'))
            self.assertEqual((output / 'exit-code.txt').read_text(encoding='utf-8'), '127\n')
            self.assertEqual(json.loads((output / 'metadata.json').read_text(encoding='utf-8'))['status'], 'failed')

    def test_run_logged_preserves_nonzero_command_status(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            with patch.object(run_logged, 'PROJECT_ROOT', project), patch.object(
                run_logged, 'evidence_path', side_effect=lambda group: project / 'artifacts' / 'run'
            ):
                code = run_logged.main(['--group', 'probe', '--', sys.executable, '-c', 'raise SystemExit(9)'])
            output = project / 'artifacts' / 'run'
            self.assertEqual(code, 9)
            self.assertEqual((output / 'exit-code.txt').read_text(encoding='utf-8'), '9\n')
            self.assertEqual(json.loads((output / 'metadata.json').read_text(encoding='utf-8'))['status'], 'failed')

    def test_startup_failure_without_evidence_files_reports_to_stderr(self):
        import io
        from contextlib import redirect_stderr

        error = io.StringIO()
        with patch.object(run_logged.subprocess, 'run', side_effect=OSError('not found')), redirect_stderr(error):
            code = run_logged.run_command(['missing.exe'], Path('.'), {}, None, None)
        self.assertEqual(code, 127)
        self.assertIn('missing.exe', error.getvalue())

    def test_interrupt_is_recorded_with_exit_code_130(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'evidence'
            with patch.object(run_logged, 'evidence_path', return_value=output), patch.object(
                run_logged.subprocess, 'run', side_effect=KeyboardInterrupt
            ):
                code = run_logged.main(['--group', 'probe', '--', sys.executable, '-c', 'pass'])
            self.assertEqual(code, 130)
            metadata = json.loads((output / 'metadata.json').read_text(encoding='utf-8'))
            self.assertEqual(metadata['status'], 'interrupted')
            self.assertEqual((output / 'exit-code.txt').read_text(encoding='utf-8'), '130\n')


if __name__ == '__main__':
    unittest.main()
