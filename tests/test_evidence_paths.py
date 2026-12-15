"""Engineering artifacts stay out of production, run, and simulation data roots."""

from concurrent.futures import ThreadPoolExecutor
import tempfile
from threading import Barrier
import unittest
from pathlib import Path

from tests.support.directory_guard import DirectoryGuard
from tools.evidence_paths import check_output, evidence_path


class PlanEvidencePathTests(unittest.TestCase):
    """未完成的步骤只能把新证据指向 artifacts/，历史路径保留原样。"""

    def test_unfinished_steps_and_shared_rules_use_the_artifact_tree(self):
        import re

        plan = Path(__file__).parents[1] / 'docs' / 'PG-05双前端共享内核与Widgets退役执行计划.md'
        text = plan.read_text(encoding='utf-8-sig')
        states = {
            step: mark != ' '
            for mark, step in re.findall(r'^- \[([ xX])\] \*\*([B-H]\d+[a-z]?)\*\* ', text, re.M)
        }
        unfinished = [step for step, done in states.items() if not done]
        self.assertTrue(unfinished)
        for step in unfinished:
            start = text.index(f'### {step} ')
            section = re.split(
                r'^(?:###|\*\*阶段 )', text[start + 4:], maxsplit=1, flags=re.M
            )[0]
            with self.subTest(step=step):
                self.assertNotIn('test_results/pg05/', section)
                self.assertNotIn('test_results/parity/', section)
                self.assertIn('artifacts/', section)
        self.assertIn(
            '所有新执行、审查与复跑证据统一写到 `artifacts/pg05/<步骤>/<用途>/<运行编号>/`',
            text,
        )
        self.assertIn('tools/run_logged.py --group pg05/<步骤>/review', text)


class EvidencePathTests(unittest.TestCase):
    def test_parallel_evidence_writers_during_guarded_run_are_isolated(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve()
            guard = DirectoryGuard(project)
            barrier = Barrier(3, timeout=10)

            def write_probe(role, value):
                path = evidence_path(f'pg05/F7/{role}', project=project)
                path.mkdir(parents=True)
                barrier.wait()
                target = path / 'facts.txt'
                target.write_text(value, encoding='utf-8')
                return target

            with ThreadPoolExecutor(max_workers=3) as pool:
                files = list(pool.map(write_probe, ['execution', 'review', 'review'], ['a', 'b', 'c']))
            guard.assert_untouched()
            self.assertEqual([p.read_text(encoding='utf-8') for p in files], ['a', 'b', 'c'])
            self.assertTrue(all(p.is_relative_to(project / 'artifacts' / 'pg05' / 'F7') for p in files))

    def test_group_rejects_absolute_traversal_and_windows_reserved_names(self):
        for value in ('../test_results', '/outside', r'C:\runs', 'pg05/CON'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                evidence_path(value)

    def test_explicit_paths_reject_repository_roots_and_nested_aliases(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            for value in (project / 'test_results' / 'evidence', project / 'artifacts-old' / 'log.txt',
                          project / 'runs' / 'probe', project / 'temp/simulation_runs/probe',
                          project / 'artifacts/../test_results/probe'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    check_output(value, project=project)
            accepted = check_output(project / 'artifacts' / 'checks' / 'log.txt', project=project)
            self.assertEqual(accepted, project / 'artifacts' / 'checks' / 'log.txt')

    def test_link_under_artifacts_cannot_point_to_business_data(self):
        from tests.test_mock_data_paths import _create_directory_link, _remove_link

        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve()
            target = project / 'test_results'
            target.mkdir()
            link = project / 'artifacts' / 'linked'
            link.parent.mkdir()
            _create_directory_link(self, target, link)
            try:
                with self.assertRaises(ValueError):
                    evidence_path('linked/review', project=project)
                with self.assertRaises(ValueError):
                    check_output(link / 'capture', project=project)
            finally:
                _remove_link(link)

    def test_external_output_directory_is_allowed(self):
        with tempfile.TemporaryDirectory() as project_folder, tempfile.TemporaryDirectory() as external:
            destination = check_output(Path(external) / 'evidence', project=Path(project_folder))
            self.assertEqual(destination, Path(external) / 'evidence')


if __name__ == '__main__':
    unittest.main()
