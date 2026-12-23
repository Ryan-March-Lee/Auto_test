"""S1.3 SQLite 日志/同步定案探针与预算判定测试（首次创建）。

覆盖计划「审查判据」要求的六项正负矩阵：

    ① selected 全通过且未选候选有强门禁失败 → 退出 0、overall/per_config 全通过、
   first_failure=null、unselected_failures 独立记录且不污染 selected；
② 无候选可选/无候选通过 → 结构合法、selected=null、per_config 全 false、
   overall=false、first_failure={reason:no_eligible_candidate}、退出非 0；
③ first_failure 伪造 → 非 0；
④ selected 存在失败轮而未选全通过 / 全通过候选却 selected=null → 非 0；
⑤ unselected_failures 错收/漏收/顺序/写入 selected → 非 0；
⑥ candidate_modes 非法模式/重复模式/映射缺失/selected 非合法成员 → 非 0。

同时覆盖：预算百分位固定 nearest-rank 口径、载荷生成/摘要规则、结构与聚合一致性
（缺样本、摘要不符、序号不连续、阈值不等、recovery 失败、checkpoint 模式不符）、
`--assert-budget` 拒绝 implementation/resume-research 证据目录，以及按证据选定的生产
存储策略（含无候选通过时的清晰失败状态）。
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from infrastructure.persistence import resume_storage_policy
from tools import resume_storage_probe as probe


MODES = [dict(item) for item in probe.DEFAULT_CANDIDATE_MODES]


def _build_measurements(mode_latency_overrides=None, *, all_high=False):
    measurements = probe.make_default_measurements(MODES)
    for key in list(measurements):
        measurements[key] = dict(measurements[key])
        if all_high:
            measurements[key]["background_error_count"] = 1
        elif mode_latency_overrides and key[1] in mode_latency_overrides:
            # 性能不再是候选门禁；用后台只读错误构造未选候选的强门禁失败。
            measurements[key]["background_error_count"] = 1
    return measurements


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.passing_measurements = _build_measurements()
        cls.passing_doc = probe.assemble_probe_results(
            MODES, cls.passing_measurements, evidence_dir="test/passing"
        )
        # 只有 delete 候选的后台只读门禁失败。
        cls.delete_fail_measurements = _build_measurements({"delete_full"})
        cls.delete_fail_doc = probe.assemble_probe_results(
            MODES, cls.delete_fail_measurements, evidence_dir="test/delete-fail"
        )
        # 两个候选都因后台只读错误失败。
        cls.all_fail_measurements = _build_measurements(all_high=True)
        cls.all_fail_doc = probe.assemble_probe_results(
            MODES, cls.all_fail_measurements, evidence_dir="test/all-fail"
        )
        cls.empty_doc = probe.assemble_probe_results([], {}, evidence_dir="test/empty")

    def _run_cli(self, document=None, *, directory=None):
        if directory is None:
            directory = tempfile.mkdtemp(prefix="s13-budget-")
        base = Path(directory)
        if document is not None:
            (base / "probe-results.json").write_text(
                json.dumps(document, ensure_ascii=False), encoding="utf-8"
            )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = probe.main(["--assert-budget", "--verify-dir", str(base)])
        return code, base, out.getvalue(), err.getvalue()

    def assert_invalid(self, document):
        with self.assertRaises(probe.BudgetValidationError):
            probe.validate_probe_results(document)
        code, base, out, err = self._run_cli(document)
        self.assertNotEqual(code, 0, "非法 probe-results 必须退出非 0")
        self.assertTrue((base / "assert-budget" / "stderr.txt").is_file())
        self.assertEqual(
            (base / "assert-budget" / "exit_code.txt").read_text(encoding="utf-8").strip(),
            str(code),
        )


class SelectedPassingSelectionTests(_Base):
    """① selected 全通过、未选候选仅性能失败。"""

    def test_all_pass_selects_first_candidate_and_exits_zero(self):
        outcome = probe.validate_probe_results(copy.deepcopy(self.passing_doc))
        self.assertEqual(outcome.selected_candidate, "wal_full")
        self.assertTrue(outcome.overall_budget_pass)
        self.assertTrue(all(outcome.per_config_pass.values()))
        self.assertIsNone(self.passing_doc["first_failure"])
        self.assertEqual(self.passing_doc["unselected_failures"], [])
        self.assertIs(self.passing_doc["power_loss_tested"], False)
        self.assertIs(self.passing_doc["real_hardware_tested"], False)

        code, base, out, err = self._run_cli(copy.deepcopy(self.passing_doc))
        self.assertEqual(code, 0, err)
        self.assertTrue((base / "assert-budget" / "stdout.txt").is_file())
        self.assertEqual(
            (base / "assert-budget" / "exit_code.txt").read_text(encoding="utf-8").strip(),
            "0",
        )

    def test_unselected_performance_failure_does_not_block_selected(self):
        outcome = probe.validate_probe_results(copy.deepcopy(self.delete_fail_doc))
        self.assertEqual(outcome.selected_candidate, "wal_full")
        self.assertTrue(outcome.overall_budget_pass)
        self.assertIsNone(self.delete_fail_doc["first_failure"])
        failures = self.delete_fail_doc["unselected_failures"]
        # 6 个配置 × 3 轮 = 18 条 delete 强门禁失败，且不含 wal。
        self.assertEqual(len(failures), 18)
        self.assertTrue(all(item["candidate_id"] == "delete_full" for item in failures))
        code, _, _, err = self._run_cli(copy.deepcopy(self.delete_fail_doc))
        self.assertEqual(code, 0, err)

    def test_legacy_selection_annotation_does_not_override_revised_choice(self):
        document = probe.assemble_probe_results(
            MODES,
            self.passing_measurements,
            selected_candidate="delete_full",
            evidence_dir="test/legacy-stale-selection",
        )
        document["tool_version"] = probe.LEGACY_TOOL_VERSION
        outcome = probe.validate_probe_results(document)
        self.assertEqual(outcome.selected_candidate, "wal_full")
        self.assertTrue(outcome.overall_budget_pass)


class NoEligibleCandidateTests(_Base):
    """② 无候选可选 / 无候选通过。"""

    def test_empty_candidate_modes_marks_no_eligible(self):
        document = copy.deepcopy(self.empty_doc)
        self.assertEqual(document["candidate_modes"], [])
        outcome = probe.validate_probe_results(document)
        self.assertIsNone(outcome.selected_candidate)
        self.assertFalse(outcome.overall_budget_pass)
        self.assertTrue(all(value is False for value in document["per_config_pass"].values()))
        self.assertEqual(document["first_failure"], {"reason": "no_eligible_candidate"})
        code, base, out, err = self._run_cli(copy.deepcopy(document))
        self.assertNotEqual(code, 0)
        self.assertTrue((base / "assert-budget" / "stderr.txt").is_file() or out)

    def test_all_candidates_failing_marks_no_eligible(self):
        document = copy.deepcopy(self.all_fail_doc)
        outcome = probe.validate_probe_results(document)
        self.assertIsNone(outcome.selected_candidate)
        self.assertFalse(outcome.overall_budget_pass)
        self.assertEqual(document["first_failure"], {"reason": "no_eligible_candidate"})
        self.assertEqual(len(document["unselected_failures"]), 36)
        code, _, _, _ = self._run_cli(copy.deepcopy(document))
        self.assertNotEqual(code, 0)


class FirstFailureForgeryTests(_Base):
    """③ first_failure 伪造必须退出非 0。"""

    def _passing_with(self, mutation):
        document = copy.deepcopy(self.passing_doc)
        mutation(document)
        return document

    def test_passing_selection_with_non_null_first_failure_rejected(self):
        document = self._passing_with(
            lambda d: d.__setitem__(
                "first_failure",
                {
                    "config_id": "cable_loss_zero",
                    "candidate_id": "wal_full",
                    "round_index": 1,
                    "phase": "commit_latency",
                    "index": 0,
                    "code": "x",
                    "message": "y",
                },
            )
        )
        self.assert_invalid(document)

    def test_selected_failing_but_first_failure_null_rejected(self):
        document = probe.assemble_probe_results(
            MODES, self.delete_fail_measurements, selected_candidate="delete_full",
            evidence_dir="test/forced-fail",
        )
        document["first_failure"] = None
        self.assert_invalid(document)

    def test_first_failure_extra_field_rejected(self):
        def mutation(d):
            d["first_failure"] = {
                "config_id": "cable_loss_default",
                "candidate_id": "delete_full",
                "round_index": 1,
                "phase": "commit_latency",
                "index": 0,
                "code": "x",
                "message": "y",
                "extra": "z",
            }
        document = probe.assemble_probe_results(
            MODES, self.delete_fail_measurements, selected_candidate="delete_full",
            evidence_dir="test/forced-fail",
        )
        mutation(document)
        self.assert_invalid(document)

    def test_first_failure_wrong_candidate_id_rejected(self):
        document = probe.assemble_probe_results(
            MODES, self.delete_fail_measurements, selected_candidate="delete_full",
            evidence_dir="test/forced-fail",
        )
        document["first_failure"]["candidate_id"] = "wal_full"
        self.assert_invalid(document)

    def test_first_failure_message_mismatch_rejected(self):
        document = probe.assemble_probe_results(
            MODES, self.delete_fail_measurements, selected_candidate="delete_full",
            evidence_dir="test/forced-fail",
        )
        document["first_failure"]["message"] = "被改写"
        self.assert_invalid(document)


class SelectedVsUnselectedTests(_Base):
    """④ selected 有失败轮 / 全通过候选却 null。"""

    def test_selected_has_failing_round_while_other_passes_rejected(self):
        document = probe.assemble_probe_results(
            MODES, self.delete_fail_measurements, selected_candidate="delete_full",
            evidence_dir="test/forced-fail",
        )
        self.assert_invalid(document)

    def test_passing_candidate_exists_but_selected_null_rejected(self):
        document = probe.assemble_probe_results(
            MODES, self.passing_measurements, selected_candidate=None,
            evidence_dir="test/forced-null",
        )
        self.assert_invalid(document)


class UnselectedFailuresIntegrityTests(_Base):
    """⑤ unselected_failures 错收/漏收/顺序/写入 selected 必须非 0。"""

    def test_include_passing_candidate_rejected(self):
        document = copy.deepcopy(self.delete_fail_doc)
        document["unselected_failures"].append(
            {
                "config_id": "cable_loss_default",
                "candidate_id": "wal_full",
                "round_index": 1,
                "phase": "commit_latency",
                "index": 0,
                "code": "x",
                "message": "y",
            }
        )
        self.assert_invalid(document)

    def test_missing_unselected_failure_rejected(self):
        document = copy.deepcopy(self.delete_fail_doc)
        document["unselected_failures"].pop()
        self.assert_invalid(document)

    def test_wrong_order_rejected(self):
        document = copy.deepcopy(self.delete_fail_doc)
        document["unselected_failures"][0], document["unselected_failures"][-1] = (
            document["unselected_failures"][-1],
            document["unselected_failures"][0],
        )
        self.assert_invalid(document)

    def test_writing_selected_failure_into_unselected_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["unselected_failures"] = [
            {
                "config_id": "cable_loss_default",
                "candidate_id": "wal_full",
                "round_index": 1,
                "phase": "commit_latency",
                "index": 0,
                "code": "x",
                "message": "y",
            }
        ]
        self.assert_invalid(document)


class CandidateModeErrorsTests(_Base):
    """⑥ candidate_modes / 映射 / selected 成员错误必须非 0。"""

    def test_illegal_mode_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["candidate_modes"][0]["mode"] = "OTHER"
        self.assert_invalid(document)

    def test_duplicate_mode_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["candidate_modes"][1]["mode"] = document["candidate_modes"][0]["mode"]
        self.assert_invalid(document)

    def test_candidate_mapping_missing_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["configs"][0]["candidates"].pop()
        self.assert_invalid(document)

    def test_selected_not_member_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["selected_candidate"] = "not-a-candidate"
        self.assert_invalid(document)


class StructuralIntegrityTests(_Base):
    """缺样本/摘要/序号/阈值/checkpoint/recovery 结构错误必须非 0。"""

    def test_missing_sample_array_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        del document["configs"][0]["candidates"][0]["rounds"][0]["commit_latency_samples_ms"]
        self.assert_invalid(document)

    def test_summary_not_recomputed_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["configs"][0]["candidates"][0]["rounds"][0]["commit_latency_ms"]["p95"] = 0.0
        self.assert_invalid(document)

    def test_commit_sequence_not_contiguous_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        sequence = document["configs"][0]["candidates"][0]["rounds"][0]["commit_sequence"]
        sequence[0] = 999
        self.assert_invalid(document)

    def test_commit_sequence_sha_mismatch_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["configs"][0]["candidates"][0]["rounds"][0]["commit_sequence_sha256"] = "0" * 64
        self.assert_invalid(document)

    def test_payload_digests_sha_mismatch_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["configs"][0]["candidates"][0]["rounds"][0]["payload_digests_sha256"] = "0" * 64
        self.assert_invalid(document)

    def test_busy_timeout_mismatch_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["configs"][0]["candidates"][0]["rounds"][0]["busy_timeout_ms"] = 100
        self.assert_invalid(document)

    def test_checkpoint_mode_mismatch_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        round_doc = document["configs"][0]["candidates"][0]["rounds"][0]
        # wal_full 的 checkpoint 被改成 delete 等效口径。
        round_doc["checkpoint"]["kind"] = "delete_equivalent"
        self.assert_invalid(document)

    def test_threshold_mismatch_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["configs"][0]["thresholds"]["p95_ms"] = 999
        self.assert_invalid(document)

    def test_write_failure_recovery_flag_false_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["configs"][0]["candidates"][0]["rounds"][0]["write_failure_recovery"][
            "no_extra_points"
        ] = False
        self.assert_invalid(document)

    def test_process_termination_recovery_sha_mismatch_rejected(self):
        document = copy.deepcopy(self.passing_doc)
        document["configs"][0]["candidates"][0]["rounds"][0][
            "process_termination_recovery"
        ]["sequence_sha256"] = "0" * 64
        self.assert_invalid(document)


class IsolationGuardTests(_Base):
    """--assert-budget 只读正式验证唯一目录，拒绝 implementation/resume-research。"""

    def test_rejects_implementation_evidence_directory(self):
        base = Path(tempfile.mkdtemp(prefix="s13-iso-")) / "implementation" / "run1"
        base.mkdir(parents=True)
        (base / "probe-results.json").write_text(
            json.dumps(self.passing_doc), encoding="utf-8"
        )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = probe.main(["--assert-budget", "--verify-dir", str(base)])
        self.assertNotEqual(code, 0)
        self.assertIn("implementation", err.getvalue())

    def test_assert_output_must_be_new_child_and_does_not_overwrite(self):
        base = Path(tempfile.mkdtemp(prefix="s13-output-"))
        (base / "probe-results.json").write_text(
            json.dumps(self.passing_doc), encoding="utf-8"
        )
        output = base / "assert-budget-new"
        code = probe.main([
            "--assert-budget", "--verify-dir", str(base), "--assert-output", str(output)
        ])
        self.assertEqual(code, 0)
        marker = output / "marker.txt"
        marker.write_text("keep", encoding="utf-8")
        code = probe.main([
            "--assert-budget", "--verify-dir", str(base), "--assert-output", str(output)
        ])
        self.assertEqual(code, 2)
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_default_assert_output_also_rejects_overwrite(self):
        base = Path(tempfile.mkdtemp(prefix="s13-default-output-"))
        (base / "probe-results.json").write_text(
            json.dumps(self.passing_doc), encoding="utf-8"
        )
        self.assertEqual(probe.main(["--assert-budget", "--verify-dir", str(base)]), 0)
        marker = base / "assert-budget" / "marker.txt"
        marker.write_text("keep", encoding="utf-8")
        self.assertEqual(probe.main(["--assert-budget", "--verify-dir", str(base)]), 2)
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_assert_output_file_path_is_rejected_without_traceback(self):
        base = Path(tempfile.mkdtemp(prefix="s13-file-output-"))
        (base / "probe-results.json").write_text(
            json.dumps(self.passing_doc), encoding="utf-8"
        )
        output_file = base / "assert-output"
        output_file.write_text("keep", encoding="utf-8")
        code = probe.main([
            "--assert-budget", "--verify-dir", str(base), "--assert-output", str(output_file)
        ])
        self.assertEqual(code, 2)
        self.assertEqual(output_file.read_text(encoding="utf-8"), "keep")

    def test_missing_probe_results_in_verify_dir_rejected(self):
        base = Path(tempfile.mkdtemp(prefix="s13-iso-"))
        code, _, _, err = self._run_cli(directory=str(base))
        self.assertNotEqual(code, 0)
        self.assertIn("probe-results.json", err)


class AggregationAndPayloadRuleTests(unittest.TestCase):
    """固定 nearest-rank 口径与载荷生成/摘要规则。"""

    def test_nearest_rank_definition(self):
        samples = list(range(1, 801))
        self.assertEqual(probe.nearest_rank(samples, 0.5), 400)
        self.assertEqual(probe.nearest_rank(samples, 0.95), 760)
        self.assertEqual(probe.nearest_rank(samples, 0.99), 792)
        self.assertEqual(probe.nearest_rank(samples, 1.0), 800)
        # 停止样本 20 个：第 ceil(0.95*20)=19 个。
        self.assertEqual(probe.nearest_rank(list(range(1, 21)), 0.95), 19)

    def test_payload_generation_rule(self):
        for sequence_index in (1, 400, 401, 600, 601, 800):
            block = probe._block_for_sequence(sequence_index)
            size_bytes = block["size_bytes"]
            digest = hashlib.sha256(
                f"{block['seed']}:{sequence_index}:{size_bytes}".encode("utf-8")
            ).digest()
            expected = (digest * (size_bytes // 32 + 1))[:size_bytes]
            self.assertEqual(
                probe.payload_bytes_for_sequence(sequence_index), expected
            )

    def test_sequence_sha_and_digests_length(self):
        self.assertEqual(
            probe.sequence_sha256(800),
            hashlib.sha256(
                json.dumps(
                    list(range(1, 801)),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            ).hexdigest(),
        )
        self.assertEqual(len(probe.payload_digests_sha256()), 64)
        self.assertEqual(
            probe.payload_distribution_sha256(),
            probe.sha256_canonical(probe.payload_distribution_document()),
        )


class ProductionStoragePolicyTests(unittest.TestCase):
    """按证据选定的生产策略：未定案/未选状态必须拒绝生产构造且不声称候选通过。"""

    def test_policy_state_is_self_consistent(self):
        profile = resume_storage_policy.SELECTED_STORAGE_PROFILE
        if profile is None:
            # 未定案或无合格候选：必须处于 pending/no_eligible 且不预选任何候选。
            self.assertIn(
                resume_storage_policy.SELECTION_STATUS,
                {"pending_probe_evidence", "no_eligible_candidate"},
            )
            self.assertIsNone(resume_storage_policy.SELECTED_CANDIDATE_ID)
            self.assertEqual(
                resume_storage_policy.selection_is_pending(),
                resume_storage_policy.SELECTION_STATUS == "pending_probe_evidence",
            )
        else:
            self.assertIn(profile.mode, resume_storage_policy.ALLOWED_CANDIDATE_MODES)
            self.assertEqual(profile.busy_timeout_ms, resume_storage_policy.BUSY_TIMEOUT_MS)
            expected_journal = "WAL" if profile.mode == "WAL+FULL" else "DELETE"
            self.assertEqual(profile.journal_mode, expected_journal)
            self.assertEqual(profile.synchronous, "FULL")
            self.assertEqual(profile.candidate_id, resume_storage_policy.SELECTED_CANDIDATE_ID)
            self.assertFalse(resume_storage_policy.selection_is_pending())

    def test_build_profile_rejects_illegal_mode(self):
        with self.assertRaises(resume_storage_policy.ResumeStoragePolicyError):
            resume_storage_policy.build_profile("x", "WAL+NORMAL")

    def test_pending_policy_rejects_production_construction(self):
        """未定案状态必须 fail-closed：require/build_store 都拒绝，不声称候选通过。"""
        from unittest.mock import patch

        with patch.object(resume_storage_policy, "SELECTED_STORAGE_PROFILE", None), patch.object(
            resume_storage_policy, "SELECTION_STATUS", "pending_probe_evidence"
        ), patch.object(resume_storage_policy, "SELECTED_CANDIDATE_ID", None):
            with self.assertRaises(resume_storage_policy.ResumeStoragePolicyError) as raised:
                resume_storage_policy.require_storage_profile()
            self.assertIn("未定案", str(raised.exception))
            with tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(resume_storage_policy.ResumeStoragePolicyError):
                    resume_storage_policy.build_store(Path(directory) / "resume.sqlite3")

    def test_no_candidate_passed_state_rejects_without_claim(self):
        """无候选通过（非 pending）同样拒绝，且不得声称候选通过。"""
        from unittest.mock import patch

        with patch.object(resume_storage_policy, "SELECTED_STORAGE_PROFILE", None), patch.object(
            resume_storage_policy, "SELECTION_STATUS", "no_eligible_candidate"
        ), patch.object(resume_storage_policy, "SELECTED_CANDIDATE_ID", None):
            with self.assertRaises(resume_storage_policy.ResumeStoragePolicyError) as raised:
                resume_storage_policy.require_storage_profile()
            self.assertIn("没有候选", str(raised.exception))

    def test_build_store_follows_current_policy(self):
        profile = resume_storage_policy.SELECTED_STORAGE_PROFILE
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "resume.sqlite3"
            if profile is None:
                with self.assertRaises(resume_storage_policy.ResumeStoragePolicyError):
                    resume_storage_policy.build_store(target)
                return
            store = resume_storage_policy.build_store(target)
            self.assertEqual(store._journal_mode, profile.journal_mode)
            self.assertEqual(store._synchronous, profile.synchronous)
            self.assertEqual(store._busy_timeout_ms, profile.busy_timeout_ms)


if __name__ == "__main__":
    unittest.main()
