"""PG-04 F1/F2：运行、测量控制与仪器资源三种状态模型的边界契约。

锁定：

- 三种模型各有唯一所有者，枚举类型与职责不合并；
- 状态所有者所在模块不导入其他状态层，跨枚举状态也不能被当作字符串吸收；
- 持久化运行/阶段状态只接受本层状态，测量控制状态不被写入正式阶段结果；
- 已删除的旧领域会话模型不再出现在 ``domain`` 包面或其源模块中；
- 模块边界说明同时点名其余两个模型，避免后续“统一状态”重构抹掉区别。
"""

import ast
import unittest

import domain
from application.dto import MeasurementStatus
from application.lifecycle import MeasurementLifecycle
from domain.run.models import (
    RunStatus,
    StageStatus,
    coerce_status,
    default_manifest,
)
from instrument.ports import InstrumentState
from tests.support.architecture_imports import ROOT, dependency_imports_in_tree

# 状态所有者所在模块不得导入的下游/上游包前缀。既可以是包根（``app``），也可以
# 是精确的点分前缀（``domain.run``），由共享扫描器按点分边界匹配。
FORBIDDEN_IMPORTS = {
    "domain/run/models.py": ("app", "application", "infrastructure", "instrument", "presentation"),
    "application/lifecycle/measurement_lifecycle.py": (
        "app",
        "domain.run",
        "infrastructure",
        "instrument",
        "presentation",
    ),
    "application/lifecycle/measurement_runtime.py": (
        "app",
        "domain.run",
        "infrastructure",
        "instrument",
        "presentation",
    ),
    "instrument/ports.py": ("app", "domain", "infrastructure", "presentation"),
}


def _forbidden_imports(relative_path: str):
    """返回状态所有者模块里命中禁止前缀的导入。

    复用生产门禁的共享扫描器，覆盖嵌套导入、相对导入和字面量动态导入；不再维护
    只识别绝对 ``import`` 的第二套简化规则。
    """
    path = ROOT / relative_path
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), str(path))
    return dependency_imports_in_tree(
        tree,
        path,
        frozenset(FORBIDDEN_IMPORTS[relative_path]),
    )


def _module_docstring(relative_path: str) -> str:
    tree = ast.parse((ROOT / relative_path).read_text(encoding="utf-8-sig"))
    return ast.get_docstring(tree, clean=False) or ""


class StateModelBoundaryTests(unittest.TestCase):
    def test_state_owners_do_not_import_other_state_layers(self):
        for path in FORBIDDEN_IMPORTS:
            imports = _forbidden_imports(path)
            with self.subTest(path=path):
                self.assertEqual(
                    imports,
                    {},
                    f"{path} 不允许导入 {', '.join(sorted(imports)) or '其它状态层'}",
                )

    def test_state_owner_scan_covers_nested_absolute_and_dynamic_imports(self):
        """曾经漏检的导入形式必须能被 F2 扫描器捕获。"""
        path = ROOT / "application/lifecycle/measurement_lifecycle.py"
        forbidden = frozenset(
            FORBIDDEN_IMPORTS["application/lifecycle/measurement_lifecycle.py"]
        )
        sources = {
            "from-package-submodule": "from domain import run\n",
            "nested-import": (
                "def _load():\n"
                "    from domain.run.models import MeasurementLifecycle\n"
            ),
            "import-from-submodule": "from domain.run import models\n",
            "dynamic-importlib-literal": (
                "import importlib\n"
                "importlib.import_module('domain.run.models')\n"
            ),
        }
        for name, source in sources.items():
            with self.subTest(form=name):
                imports = dependency_imports_in_tree(
                    ast.parse(source), path, forbidden
                )
                self.assertNotEqual(imports, {}, f"{name} 未被状态边界扫描器识别")

    def test_state_enums_are_distinct_and_keep_their_own_members(self):
        enums = (RunStatus, StageStatus, MeasurementStatus, InstrumentState)
        for index, first in enumerate(enums):
            for second in enums[index + 1 :]:
                self.assertIsNot(first, second)
        self.assertIn("WAITING_FOR_CONTINUE", MeasurementStatus.__members__)
        self.assertNotIn("WAITING_FOR_CONTINUE", RunStatus.__members__)
        self.assertNotIn("WAITING_FOR_CONTINUE", StageStatus.__members__)
        self.assertIn("SKIPPED", StageStatus.__members__)
        self.assertNotIn("SKIPPED", RunStatus.__members__)
        self.assertNotIn("SKIPPED", MeasurementStatus.__members__)
        self.assertIn("POWERED", InstrumentState.__members__)
        self.assertIn("CLEANED", InstrumentState.__members__)
        self.assertNotIn("POWERED", RunStatus.__members__)
        self.assertNotIn("CLEANED", MeasurementStatus.__members__)

    def test_persisted_run_and_stage_states_reject_control_or_resource_states(self):
        manifest = default_manifest("f2-state-model-boundary")
        with self.assertRaises(ValueError):
            manifest.with_status(MeasurementStatus.WAITING_FOR_CONTINUE)
        with self.assertRaises(ValueError):
            manifest.with_status(InstrumentState.CONNECTED)
        with self.assertRaises(ValueError):
            manifest.stage("cable_loss").transition_to(MeasurementStatus.STOPPING)

    def test_cross_status_enums_are_rejected_even_when_the_text_value_matches(self):
        """``running``/``created`` 等共享文本不得让别的状态域混入。"""
        with self.assertRaisesRegex(ValueError, "MeasurementStatus"):
            coerce_status(MeasurementStatus.RUNNING, RunStatus, field_name="运行状态")
        with self.assertRaisesRegex(ValueError, "InstrumentState"):
            coerce_status(InstrumentState.CREATED, RunStatus, field_name="运行状态")
        with self.assertRaisesRegex(ValueError, "RunStatus"):
            coerce_status(RunStatus.RUNNING, StageStatus, field_name="阶段状态")
        manifest = default_manifest("f2-cross-enum")
        with self.assertRaises(ValueError):
            manifest.with_status(MeasurementStatus.RUNNING)
        with self.assertRaises(ValueError):
            manifest.transition_stage("cable_loss", RunStatus.RUNNING)
        # 读取 manifest 等既有边界仍按字符串契约接受文本值。
        self.assertIs(
            coerce_status("running", RunStatus, field_name="运行状态"),
            RunStatus.RUNNING,
        )

    def test_measurement_control_state_is_in_memory_and_has_no_persisted_identity(self):
        lifecycle = MeasurementLifecycle().prepare().start().wait_for_continue()
        field_names = set(lifecycle.__dataclass_fields__)
        self.assertLessEqual(field_names, {"status", "stop_intent", "reason", "error"})
        self.assertLessEqual({"status", "stop_intent"}, field_names)
        self.assertEqual(lifecycle.status, MeasurementStatus.WAITING_FOR_CONTINUE)
        self.assertFalse(hasattr(lifecycle, "to_dict"))
        self.assertFalse(hasattr(lifecycle, "run_id"))
        self.assertFalse(hasattr(lifecycle, "stage"))

    def test_instrument_state_is_resource_only(self):
        # 物理资源状态不参与运行、阶段或测量控制状态的枚举成员。
        for enum_type in (RunStatus, StageStatus, MeasurementStatus):
            self.assertNotIn("VALIDATED", enum_type.__members__)
            self.assertNotIn("CONNECTED", enum_type.__members__)
            self.assertNotIn("MEASURING", enum_type.__members__)
        self.assertEqual(InstrumentState.CLEANED.value, "cleaned")

    def test_domain_package_no_longer_exposes_the_removed_session_models(self):
        for name in ("MeasurementState", "MeasurementSession"):
            with self.subTest(name=name):
                self.assertNotIn(name, getattr(domain, "__all__", ()))
                self.assertFalse(hasattr(domain, name))
        source = (ROOT / "domain" / "models.py").read_text(encoding="utf-8")
        self.assertNotIn("class MeasurementState", source)
        self.assertNotIn("class MeasurementSession", source)

    def test_boundary_docs_name_the_other_state_models(self):
        expected = {
            "domain/run/models.py": ("MeasurementLifecycle", "InstrumentState"),
            "application/lifecycle/measurement_lifecycle.py": (
                "RunStatus",
                "StageStatus",
                "InstrumentState",
            ),
            "instrument/ports.py": ("RunStatus", "StageStatus", "MeasurementLifecycle"),
        }
        for path, names in expected.items():
            doc = _module_docstring(path)
            for name in names:
                with self.subTest(path=path, name=name):
                    self.assertIn(name, doc, f"{path} 的边界说明必须点名 {name}")


if __name__ == "__main__":
    unittest.main()
