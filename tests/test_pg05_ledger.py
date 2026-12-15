"""PG-05 legacy debt and compact work-set contracts."""

import unittest

from tools.pg05_ledger import context, debts, progress


class LedgerTests(unittest.TestCase):
    def test_exit_is_not_a_step_and_suffixes_are_preserved(self):
        plan = ('- [ ] **H-exit** 阶段 H\n### H8a first\n- [x] **H8a** 完成\n'
                '### H8b second\n- [ ] **H8b** 完成\n**阶段 H 出口判据**')
        self.assertEqual(progress(plan), {'H8a': True, 'H8b': False})
        window = context(plan, '### H8a · first\n- 状态：通过\n- 详情：日志\n', 'H8b')
        self.assertIn('H8b second', window)
        self.assertIn('状态：通过', window)
        self.assertNotIn('日志', window)
        self.assertNotIn('出口判据', window)
        with self.assertRaises(ValueError):
            progress(plan.replace('**H8a**', '**H8b**'))

    def test_global_rows_include_unassigned_and_follow_last_revision(self):
        table = ('## 偏差台账\n| 编号 | 现象 | 状态 | 影响后续步骤 |\n|---|---|---|---|\n'
                 '| D-001 | a\\|b | open | 无 |\n| D-002 | c | open | F、H |\n'
                 '| D-002 | c | fixed | 无 |\n')
        rows = debts(table)
        self.assertEqual(rows['D-001'][0], 'open')
        self.assertEqual(rows['D-002'][0], 'fixed')
        with self.assertRaises(ValueError):
            debts(table.replace('fixed', 'typo'))
