"""校准选择与启动输入快照的共享契约用例（PG-05 E2）。

本步第一次定型“校准选择状态 + 启动输入快照”：

- 选择事实只有 ``CalibrationSelection`` 一份，``StageResultDigest`` 只在 ``record()``
  生成一次；
- “加载数据”目标、来源文案、缺失输入提示与控制台检查由同一实现给出；
- 无驱放模式保留映射选择，但启动快照省略该输入；有驱放模式必须包含；
- Quick 适配器只把同一规则映射成会话载荷，不缓存第二份状态。

```powershell
$python -m unittest tests.ui.test_calibration_selection -v
```
"""

from __future__ import annotations

import inspect
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

from application.dto.measurement_requests import StageResultDigest
from presentation.qt.calibration_selection import (
    CABLE_LOSS_KEY,
    CALIBRATION_INPUT_LABELS,
    CALIBRATION_KEYS,
    CALIBRATION_LOAD_LABELS,
    DRIVER_MAPPING_KEY,
    DRIVER_UNUSED_DETAIL,
    CalibrationSelection,
    LaunchInputSnapshot,
)
from presentation.qt.measurement_console_model import CheckState
from presentation.qt.measurement_start_facade import StartMeasurementRequest
from presentation.qt.measurement_state import MeasurementKind, StageResultSelection
from presentation.qt.quick.measurement_session_adapter import (
    QuickCalibrationSelectionAdapter,
)

ROOT = Path(__file__).resolve().parents[2]

_IMPORT_PROBE = textwrap.dedent(
    """
    import sys

    sys.path.insert(0, sys.argv[1])
    import presentation.qt.calibration_selection  # noqa: F401

    forbidden = sorted(
        name
        for name in sys.modules
        if name.startswith("PySide6")
        or name
        in {
            "presentation.qt.quick.measurement_session",
            "presentation.qt.quick.workspace",
            "presentation.qt.quick.configuration_window",
        }
    )
    print(";".join(forbidden))
    """
)

_CREATED_AT = "2026-11-11T01:02:03+00:00"


def _record(
    state: CalibrationSelection,
    key: str = CABLE_LOSS_KEY,
    *,
    filename: str = "20261111T010203Z_a1b2c3d4.json",
    sha256: str = "a" * 64,
    size_bytes: int = 128,
) -> CalibrationSelection:
    return state.record(
        key,
        path=f"test_results/{key}/{filename}",
        filename=filename,
        created_at=_CREATED_AT,
        sha256=sha256,
        size_bytes=size_bytes,
    )


class CalibrationSelectionContractTests(unittest.TestCase):
    def test_module_is_qt_free_and_does_not_import_page_hosts(self):
        completed = subprocess.run(
            [sys.executable, "-c", _IMPORT_PROBE, str(ROOT)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=ROOT,
            timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "")

    def test_public_surface_is_explicit_and_has_no_private_names(self):
        import presentation.qt.calibration_selection as module

        expected = {
            "CABLE_LOSS_KEY",
            "CALIBRATION_INPUT_LABELS",
            "CALIBRATION_KEYS",
            "CALIBRATION_LOAD_LABELS",
            "DRIVER_MAPPING_KEY",
            "DRIVER_UNUSED_DETAIL",
            "CalibrationSelection",
            "LaunchInputSnapshot",
        }
        self.assertEqual(set(module.__all__), expected)
        self.assertEqual(
            [name for name in module.__all__ if name.startswith("_")], []
        )

    def test_the_two_calibration_keys_and_labels_are_stable(self):
        self.assertEqual(CALIBRATION_KEYS, (CABLE_LOSS_KEY, DRIVER_MAPPING_KEY))
        self.assertEqual(CALIBRATION_LOAD_LABELS[CABLE_LOSS_KEY], "线损数据")
        self.assertEqual(CALIBRATION_LOAD_LABELS[DRIVER_MAPPING_KEY], "驱放数据")
        self.assertEqual(CALIBRATION_INPUT_LABELS[CABLE_LOSS_KEY], "线损测量结果")
        self.assertEqual(
            CALIBRATION_INPUT_LABELS[DRIVER_MAPPING_KEY], "驱动映射测量结果"
        )

    def test_default_state_has_no_selection(self):
        state = CalibrationSelection()
        self.assertIsNone(state.cable_loss)
        self.assertIsNone(state.driver_mapping)
        self.assertFalse(state.is_selected(CABLE_LOSS_KEY))
        self.assertFalse(state.is_selected(DRIVER_MAPPING_KEY))

    def test_state_rejects_non_selection_values(self):
        with self.assertRaises(TypeError):
            CalibrationSelection(cable_loss=object())
        with self.assertRaises(TypeError):
            CalibrationSelection(driver_mapping={"path": "x"})

    def test_selection_reads_by_key_and_rejects_unknown_keys(self):
        state = _record(CalibrationSelection())
        self.assertIs(state.selection(CABLE_LOSS_KEY), state.cable_loss)
        self.assertIs(state.selection(DRIVER_MAPPING_KEY), state.driver_mapping)
        with self.assertRaises(ValueError):
            state.selection("power_supply")
        with self.assertRaises(TypeError):
            state.selection(1)

    def test_record_builds_the_selection_digest_from_the_facts(self):
        state = _record(CalibrationSelection(), sha256="b" * 64, size_bytes=256)
        selection = state.cable_loss
        self.assertIsInstance(selection, StageResultSelection)
        self.assertEqual(selection.filename, "20261111T010203Z_a1b2c3d4.json")
        self.assertEqual(selection.created_at, _CREATED_AT)
        self.assertEqual(selection.digest, StageResultDigest("b" * 64, 256))
        self.assertEqual(selection.digest.sha256, "b" * 64)
        self.assertEqual(selection.digest.size_bytes, 256)

    def test_replacing_one_input_keeps_the_other_selection_object(self):
        state = _record(
            _record(CalibrationSelection(), DRIVER_MAPPING_KEY, filename="mapping.json"),
            CABLE_LOSS_KEY,
            filename="cable.json",
        )
        mapping = state.driver_mapping
        replaced = _record(state, CABLE_LOSS_KEY, filename="second.json")
        self.assertIs(replaced.driver_mapping, mapping)
        self.assertIsNot(replaced.cable_loss, state.cable_loss)
        self.assertEqual(
            replaced.cable_loss.filename, "second.json"
        )

    def test_record_rejects_invalid_digest_facts(self):
        with self.assertRaises(ValueError):
            _record(CalibrationSelection(), sha256="A" * 63)
        with self.assertRaises(ValueError):
            _record(CalibrationSelection(), size_bytes=-1)
        with self.assertRaises(ValueError):
            _record(CalibrationSelection(), key="unknown")

    def test_load_targets_list_cable_only_when_driver_is_disabled(self):
        state = _record(CalibrationSelection())
        targets = state.load_targets(requires_driver_mapping=False)
        self.assertEqual([target.key for target in targets], [CABLE_LOSS_KEY])
        self.assertEqual(targets[0].label, "线损数据")

    def test_load_targets_list_both_inputs_when_driver_is_enabled(self):
        state = _record(_record(CalibrationSelection(), DRIVER_MAPPING_KEY))
        targets = state.load_targets(requires_driver_mapping=True)
        self.assertEqual(
            [target.key for target in targets],
            [CABLE_LOSS_KEY, DRIVER_MAPPING_KEY],
        )
        self.assertEqual([target.label for target in targets], ["线损数据", "驱放数据"])

    def test_load_target_sources_show_the_selected_file_and_time(self):
        state = _record(CalibrationSelection())
        target = state.load_targets(requires_driver_mapping=False)[0]
        self.assertEqual(
            target.source,
            "20261111T010203Z_a1b2c3d4.json\n测量时间：2026-11-11T01:02:03+00:00",
        )

    def test_load_tooltip_matches_load_targets(self):
        state = _record(CalibrationSelection())
        tooltip = state.load_tooltip(requires_driver_mapping=False)
        self.assertIn("加载数据", tooltip)
        self.assertIn("线损数据：20261111T010203Z_a1b2c3d4.json", tooltip)
        self.assertNotIn("驱放数据", tooltip)
        tooltip = state.load_tooltip(requires_driver_mapping=True)
        self.assertIn("驱放数据：未选择", tooltip)

    def test_missing_inputs_without_driver_require_only_cable(self):
        self.assertEqual(
            CalibrationSelection().missing_inputs(requires_driver_mapping=False),
            ("线损测量结果",),
        )
        state = _record(CalibrationSelection())
        self.assertEqual(
            state.missing_inputs(requires_driver_mapping=False), ()
        )

    def test_missing_inputs_with_driver_require_mapping(self):
        state = _record(CalibrationSelection())
        self.assertEqual(
            state.missing_inputs(requires_driver_mapping=True),
            ("驱动映射测量结果",),
        )
        both = _record(state, DRIVER_MAPPING_KEY)
        self.assertEqual(both.missing_inputs(requires_driver_mapping=True), ())

    def test_prompt_keeps_the_page_wording(self):
        self.assertEqual(
            CalibrationSelection().prompt(
                "驱动映射", requires_driver_mapping=False
            ),
            "请先加载驱动映射使用的线损测量结果",
        )
        self.assertEqual(
            CalibrationSelection().prompt(
                "主功放", requires_driver_mapping=True
            ),
            "请先加载主功放使用的线损测量结果和驱动映射测量结果",
        )
        state = _record(CalibrationSelection())
        self.assertIsNone(
            state.prompt("主功放", requires_driver_mapping=False)
        )
        self.assertEqual(
            state.prompt("主功放", requires_driver_mapping=True),
            "请先加载主功放使用的驱动映射测量结果",
        )

    def test_prompt_requires_a_non_empty_owner(self):
        for owner in ("", "   ", None, 3):
            with self.subTest(owner=owner):
                with self.assertRaises((ValueError, TypeError)):
                    CalibrationSelection().prompt(
                        owner, requires_driver_mapping=False
                    )

    def test_launch_snapshot_omits_mapping_without_driver_but_keeps_selection(self):
        state = _record(
            _record(CalibrationSelection(), DRIVER_MAPPING_KEY, filename="mapping.json")
        )
        snapshot = state.launch_inputs(requires_driver_mapping=False)
        self.assertIsInstance(snapshot, LaunchInputSnapshot)
        self.assertEqual(snapshot.cable_loss_path, state.cable_loss.path)
        self.assertIs(snapshot.cable_loss_digest, state.cable_loss.digest)
        self.assertIsNone(snapshot.driver_mapping_path)
        self.assertIsNone(snapshot.driver_mapping_digest)
        # 选择本身保留在本页；切回驱放模式时还能继续使用。
        self.assertIsNotNone(state.driver_mapping)

    def test_launch_snapshot_includes_mapping_with_driver(self):
        state = _record(
            _record(CalibrationSelection(), DRIVER_MAPPING_KEY, filename="mapping.json",
                    sha256="c" * 64, size_bytes=512)
        )
        snapshot = state.launch_inputs(requires_driver_mapping=True)
        self.assertEqual(snapshot.driver_mapping_path, state.driver_mapping.path)
        self.assertIs(snapshot.driver_mapping_digest, state.driver_mapping.digest)
        self.assertEqual(snapshot.path_for(DRIVER_MAPPING_KEY), state.driver_mapping.path)
        self.assertEqual(
            snapshot.digest_for(DRIVER_MAPPING_KEY), state.driver_mapping.digest
        )

    def test_launch_snapshot_fields_match_the_start_request_keywords(self):
        fields = LaunchInputSnapshot().request_fields()
        parameters = inspect.signature(StartMeasurementRequest.from_session).parameters
        for name in fields:
            self.assertIn(name, parameters)
        state = _record(_record(CalibrationSelection(), DRIVER_MAPPING_KEY))
        request = StartMeasurementRequest.from_session(
            MeasurementKind.DRIVER_MAPPING,
            object(),
            **state.launch_inputs(requires_driver_mapping=True).request_fields(),
        )
        self.assertEqual(request.cable_loss_path, Path(state.cable_loss.path))
        self.assertEqual(
            request.driver_mapping_path, Path(state.driver_mapping.path)
        )
        self.assertEqual(request.cable_loss_digest, state.cable_loss.digest)
        self.assertEqual(request.driver_mapping_digest, state.driver_mapping.digest)

    def test_snapshot_rejects_a_digest_without_its_path(self):
        with self.assertRaises(ValueError):
            LaunchInputSnapshot(driver_mapping_digest=StageResultDigest("a" * 64, 1))
        with self.assertRaises(TypeError):
            LaunchInputSnapshot(cable_loss_path="x", cable_loss_digest=object())

    def test_input_checks_omit_the_driver_row_without_driver(self):
        checks = CalibrationSelection().input_checks(
            requires_driver_mapping=False
        )
        self.assertEqual([check.label for check in checks], ["线损结果"])
        self.assertIs(checks[0].state, CheckState.WAITING)

    def test_input_checks_mark_driver_optional_when_unused(self):
        checks = CalibrationSelection().input_checks(
            requires_driver_mapping=False,
            driver_row_when_unused=DRIVER_UNUSED_DETAIL,
        )
        self.assertEqual(
            [check.label for check in checks], ["线损结果", "驱动映射结果"]
        )
        self.assertIs(checks[1].state, CheckState.OPTIONAL)
        self.assertEqual(checks[1].detail, "无驱放模式不使用")

    def test_input_checks_require_mapping_with_driver(self):
        checks = _record(CalibrationSelection()).input_checks(
            requires_driver_mapping=True
        )
        self.assertEqual(
            [check.label for check in checks], ["线损结果", "驱动映射结果"]
        )
        self.assertIs(checks[0].state, CheckState.READY)
        self.assertIs(checks[1].state, CheckState.WAITING)

    def test_boolean_driver_mode_is_enforced(self):
        with self.assertRaises(TypeError):
            CalibrationSelection().load_targets(requires_driver_mapping="yes")
        with self.assertRaises(TypeError):
            CalibrationSelection().launch_inputs(requires_driver_mapping=1)


class QuickCalibrationAdapterTests(unittest.TestCase):
    def _adapter(self, state, mode):
        return QuickCalibrationSelectionAdapter(
            owner="驱动映射",
            selection=lambda: state["value"],
            requires_driver_mapping=lambda: mode["value"],
        )

    def test_adapter_reads_the_same_shared_rules(self):
        state = {"value": _record(CalibrationSelection())}
        mode = {"value": False}
        adapter = self._adapter(state, mode)
        self.assertEqual(
            adapter.load_tooltip_text(),
            state["value"].load_tooltip(requires_driver_mapping=False),
        )
        self.assertEqual(
            adapter.start_block_reason(),
            state["value"].prompt("驱动映射", requires_driver_mapping=False),
        )
        self.assertEqual(
            adapter.request_fields(),
            state["value"].launch_inputs(
                requires_driver_mapping=False
            ).request_fields(),
        )

    def test_adapter_follows_driver_mode_changes_without_caching(self):
        state = {"value": _record(CalibrationSelection())}
        mode = {"value": False}
        adapter = self._adapter(state, mode)
        self.assertEqual(
            [target.key for target in adapter.selection.load_targets(
                requires_driver_mapping=False
            )],
            [CABLE_LOSS_KEY],
        )
        self.assertIsNone(adapter.start_block_reason())
        mode["value"] = True
        self.assertEqual(
            adapter.start_block_reason(),
            "请先加载驱动映射使用的驱动映射测量结果",
        )
        self.assertIsNone(adapter.request_fields()["driver_mapping_path"])

    def test_adapter_follows_state_replacement_without_caching(self):
        state = {"value": CalibrationSelection()}
        adapter = self._adapter(state, {"value": False})
        self.assertEqual(
            adapter.start_block_reason(),
            "请先加载驱动映射使用的线损测量结果",
        )
        state["value"] = _record(CalibrationSelection())
        self.assertIsNone(adapter.start_block_reason())
        self.assertEqual(
            adapter.selection.cable_loss.filename, "20261111T010203Z_a1b2c3d4.json"
        )

    def test_adapter_marks_the_mapping_optional_when_driver_is_off(self):
        adapter = QuickCalibrationSelectionAdapter(
            owner="主功放",
            selection=lambda: CalibrationSelection(),
            requires_driver_mapping=lambda: False,
        )
        checks = adapter.input_checks(
            driver_row_when_unused=DRIVER_UNUSED_DETAIL
        )
        self.assertEqual(
            [check.label for check in checks], ["线损结果", "驱动映射结果"]
        )
        self.assertIs(checks[1].state, CheckState.OPTIONAL)

    def test_adapter_rejects_bad_owner_and_providers(self):
        with self.assertRaises(ValueError):
            QuickCalibrationSelectionAdapter(
                owner=" ",
                selection=lambda: CalibrationSelection(),
                requires_driver_mapping=lambda: False,
            )
        adapter = QuickCalibrationSelectionAdapter(
            owner="主功放",
            selection=lambda: object(),
            requires_driver_mapping=lambda: False,
        )
        with self.assertRaises(TypeError):
            adapter.selection


class UnfinishedLoadCategoryIsolationTests(unittest.TestCase):
    """S3.3：「未完成测量」分类与校准输入/正式结果互斥，未完成存档不进入校准候选。"""

    def test_default_load_targets_remain_only_calibration_keys(self):
        state = _record(CalibrationSelection())
        for requires_driver in (False, True):
            with self.subTest(requires_driver_mapping=requires_driver):
                targets = state.load_targets(requires_driver_mapping=requires_driver)
                expected = (
                    [CABLE_LOSS_KEY, DRIVER_MAPPING_KEY]
                    if requires_driver
                    else [CABLE_LOSS_KEY]
                )
                self.assertEqual([t.key for t in targets], expected)
                self.assertTrue(all(t.category == "calibration" for t in targets))
                self.assertNotIn(
                    "unfinished_measurements", [t.key for t in targets]
                )

    def test_explicit_unfinished_option_appends_separate_target_only(self):
        from presentation.qt.load_target_model import (
            LOAD_CATEGORY_CALIBRATION,
            LOAD_CATEGORY_FORMAL_RESULT,
            LOAD_CATEGORY_UNFINISHED,
            UNFINISHED_LOAD_KEY,
        )

        state = _record(CalibrationSelection())
        targets = state.load_targets(
            requires_driver_mapping=True,
            include_unfinished=True,
            unfinished_source="2 个未完成阶段任务",
        )
        self.assertEqual(
            [t.key for t in targets],
            [CABLE_LOSS_KEY, DRIVER_MAPPING_KEY, UNFINISHED_LOAD_KEY],
        )
        self.assertEqual(targets[-1].category, LOAD_CATEGORY_UNFINISHED)
        self.assertEqual(targets[-1].label, "未完成测量")

        # 加入未完成入口后，校准记录与启动输入完全不受影响
        self.assertEqual(targets[0].key, CABLE_LOSS_KEY)
        self.assertIsNotNone(state.cable_loss)
        self.assertEqual(state.cable_loss.filename, "20261111T010203Z_a1b2c3d4.json")
        snapshot = state.launch_inputs(requires_driver_mapping=True)
        self.assertEqual(snapshot.cable_loss_path, state.cable_loss.path)
        self.assertIsNone(snapshot.driver_mapping_path)

        categories = state.load_categories(requires_driver_mapping=True)
        self.assertEqual(
            [c.key for c in categories],
            [
                LOAD_CATEGORY_CALIBRATION,
                LOAD_CATEGORY_FORMAL_RESULT,
                LOAD_CATEGORY_UNFINISHED,
            ],
        )
        self.assertEqual(sum(1 for c in categories if c.selected), 1)
        self.assertNotIn(
            UNFINISHED_LOAD_KEY, categories[0].target_keys()
        )

    def test_unfinished_keys_cannot_be_recorded_or_selected_as_calibration(self):
        from presentation.qt.load_target_model import UNFINISHED_LOAD_KEY

        state = CalibrationSelection()
        for bad_key in (UNFINISHED_LOAD_KEY, "unfinished", "20261224T010000Z_a1b2c3d4:amplifier"):
            with self.subTest(key=bad_key):
                with self.assertRaises(ValueError):
                    state.select(bad_key, None)
                with self.assertRaises(ValueError):
                    state.record(
                        bad_key,
                        path="stage.json",
                        filename="stage.json",
                        created_at=_CREATED_AT,
                        sha256="a" * 64,
                        size_bytes=32,
                    )
                self.assertIsNone(state.launch_inputs(requires_driver_mapping=True).cable_loss_path)


class S43CalibrationConsumerCompatibilityTests(unittest.TestCase):
    """S4.3：旧消费者校准选择保持原接口，未完成阶段任务严格排除在校准候选之外。"""

    def test_completed_historical_and_new_results_keep_launch_snapshot_contract(self):
        state = CalibrationSelection().record(
            CABLE_LOSS_KEY,
            path=f"test_results/cable_loss/cable_loss_{'a' * 32}.json",
            filename=f"cable_loss_{'a' * 32}.json",
            created_at="2026-10-28T01:02:03Z",
            sha256="a" * 64,
            size_bytes=256,
        )
        snapshot = state.launch_inputs(requires_driver_mapping=False)
        self.assertEqual(snapshot.cable_loss_path, state.cable_loss.path)
        self.assertEqual(snapshot.cable_loss_digest.sha256, "a" * 64)
        self.assertIsNone(snapshot.driver_mapping_path)

    def test_unfinished_stage_task_ids_partial_keys_and_summaries_cannot_be_selected(self):
        from presentation.qt.load_target_model import UNFINISHED_LOAD_KEY

        state = CalibrationSelection()
        forbidden_keys = (
            UNFINISHED_LOAD_KEY,
            "20261227T010203Z_a1b2:cable_loss",
            "20261227T010203Z_a1b2:driver_mapping",
            "amplifier",
            "",
        )
        for key in forbidden_keys:
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    state.record(
                        key,
                        path="test_results/cable_loss/cable_loss_partial.json",
                        filename="cable_loss_partial.json",
                        created_at="2026-10-28T01:02:03Z",
                        sha256="0" * 64,
                        size_bytes=10,
                    )
        for bad_target_key in (UNFINISHED_LOAD_KEY, "20261227T010203Z_a1b2:amplifier"):
            targets = state.load_targets(requires_driver_mapping=True)
            self.assertNotIn(bad_target_key, [t.key for t in targets])
        categories = state.load_categories(requires_driver_mapping=True)
        for category in categories:
            self.assertNotIn("20261227T010203Z_a1b2:cable_loss", category.target_keys())


if __name__ == "__main__":
    unittest.main()
