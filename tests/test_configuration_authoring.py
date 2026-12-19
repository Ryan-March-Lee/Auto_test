"""正式配置编写的应用层测试（GUI 重构步骤 4，不需要 Qt）。

覆盖：正式 ``test_plan`` / ``run_mapping`` 的生成规则、快照身份冻结、空引用与重复通道的
处理，以及“旧文档入口与 ``ConfigurationDraft`` 入口生成同一份正式文档”。旧转发壳
``presentation.qt.configuration_authoring`` 已在步骤 13 删除，这里同时验证它不会重新出现。
"""

import ast
import copy
import json
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from application.configuration_authoring import (
    ConfigurationAuthoringError,
    ConfigurationAuthoringService,
    ConfigurationEditingDocument,
    ConfigurationVersionClassification,
    ConfigurationVersionStatus,
    OFFICIAL_SCHEMA_VERSION,
    author_official_configuration,
    classify_configuration_version,
    parse_db_value,
)
from application.configuration_draft import (
    ConfigurationDraft,
    DeviceBindingDraft,
    DeviceBindingsDraft,
)
from domain.configuration.validation_document import validate_run_configuration
from domain.configuration.validation_plan import validate_test_plan

ROOT = Path(__file__).resolve().parents[1]
GOLDEN_FIXTURE = (
    ROOT / "tests" / "fixtures" / "configuration_authoring"
    / "official_configuration_golden.json"
)


def _flat_config() -> dict:
    """一份最小的表单配置：一台电源、一条 DUT 分配。

    电源条目带身份字段（``label`` / ``full_code`` / ``device_key``）：正式运行映射的快照
    条目必须自带身份。只有地址的条目仍会被写进映射，但正式校验会报缺少身份。
    """
    return {
        "schema_version": "1.1",
        "test_frequencies": [2.4],
        "signal_source": {"start_power": -10.0, "stop_power": 0.0, "step": 1.0},
        "compression_point": {"type": "5dB"},
        "driver_mode": {"enabled": False},
        "attenuator": {"type": "30dB"},
        "dut_config": {
            "max_input_power": 30.0,
            "power_supply_count": 1,
            "drain_channel": {"supply_id": "DP8B1519", "channel": "CH2"},
        },
        "instruments": {
            "signal_generator": {"address": "sim::sg", "model": "SG", "enabled": True},
            "spectrum_analyzer": {"address": "sim::sa", "model": "SA", "enabled": True},
            "power_supplies": {
                "DP8B1519": {
                    "label": "DP8B1519",
                    "model": "DP832A",
                    "full_code": "DP8B214901519",
                    "device_key": "rigol technologies:dp8b214901519",
                    "address": "sim::ps1",
                    "enabled": True,
                    "channels": {
                        "CH1": {"voltage": {"value": 2.8}, "current": {"value": 0.1}},
                        "CH2": {"voltage": {"value": 28.0}, "current": {"value": 2.0}},
                    },
                }
            },
        },
        "power_supply_assignment": {
            "driver_amplifier": {
                "power_supply_count": 0,
                "supplies": {},
                "power_plan": {"power_sequence": [], "inter_channel_delay_s": 0.0},
            },
            "dut_amplifier": {
                "power_supply_count": 1,
                "supplies": {
                    "carrier": {
                        "supply_id": "DP8B1519",
                        "channel": ["CH1", "CH2"],
                    }
                },
                "power_plan": {
                    "power_sequence": [
                        {"supply_id": "DP8B1519", "channel": "CH1"},
                        {"supply_id": "DP8B1519", "channel": "CH2"},
                    ],
                    "inter_channel_delay_s": 2.0,
                },
            },
        },
    }


def _second_supply() -> dict:
    return {
        "label": "DP8B0885",
        "model": "DP832A",
        "full_code": "DP8B174400885",
        "device_key": "rigol technologies:dp8b174400885",
        "address": "sim::ps2",
        "enabled": True,
        "channels": {
            "CH1": {"voltage": {"value": 5.0}, "current": {"value": 0.5}},
            "CH2": {"voltage": {"value": 28.0}, "current": {"value": 1.0}},
        },
    }


def _bindings_for(document) -> DeviceBindingsDraft:
    """按配置里的仪器条目构造一份等价绑定，供草稿入口使用。

    草稿的 ``to_document()`` 从绑定重建 ``instruments``；这里模拟已经应用过设备的页面
    （绑定与配置条目同源），这样草稿入口与文档入口才是在比较同一份编辑数据。
    """
    instruments = document["instruments"]

    def binding(entry):
        return DeviceBindingDraft(
            vendor=None,
            model=entry.get("model"),
            label=entry.get("label"),
            full_code=entry.get("full_code"),
            device_key=entry.get("device_key"),
            visa_address=entry.get("address"),
            known=True,
        )

    return DeviceBindingsDraft(
        signal_generator=binding(instruments["signal_generator"]),
        spectrum_analyzer=binding(instruments["spectrum_analyzer"]),
        power_supply_bindings=tuple(
            (supply_id, binding(entry))
            for supply_id, entry in instruments["power_supplies"].items()
        ),
    )


class ConfigurationAuthoringTests(unittest.TestCase):
    def _configuration(self, document):
        from domain.configuration.document import RunConfiguration
        from domain.configuration.mapping import RunResourceMapping
        from domain.configuration.plan import TestPlan

        return RunConfiguration(
            TestPlan.from_dict(document["test_plan"]),
            RunResourceMapping.from_dict(document["run_mapping"]),
        )

    def test_settle_delay_in_formal_plan_survives_reauthoring(self):
        original = author_official_configuration(_flat_config())
        original["test_plan"]["other_parameters"] = {
            "settle_delay_s": 0,
            "site_options": {"enabled": True},
        }
        service = ConfigurationAuthoringService()
        editable = ConfigurationEditingDocument.from_mapping(
            json.loads(json.dumps(original))
        )
        self.assertFalse(service.stale_formal_sections(editable))
        self.assertFalse(service.validate_document(editable).errors)
        saved = service.author_document(editable)
        self.assertEqual(
            self._configuration(saved).test_plan.other_parameters,
            original["test_plan"]["other_parameters"],
        )
        self.assertNotIn("other_parameters", saved)

    def test_invalid_settle_delay_has_an_explicit_validation_path(self):
        service = ConfigurationAuthoringService()
        for value in (None, True, "3", -1, 61):
            with self.subTest(value=value):
                document = author_official_configuration(_flat_config())
                document["test_plan"]["other_parameters"]["settle_delay_s"] = value
                validation = service.validate_document(
                    ConfigurationEditingDocument.from_mapping(document)
                )
                self.assertEqual(
                    [issue.path for issue in validation.errors],
                    ["other_parameters.settle_delay_s"],
                )

    def test_authored_configuration_is_valid_official_schema(self):
        document = author_official_configuration(_flat_config())
        configuration = self._configuration(document)

        self.assertTrue(validate_run_configuration(configuration).valid)
        self.assertEqual(
            configuration.test_plan.drain_channel,
            {"supply_id": "DP8B1519", "channel": "CH2"},
        )
        self.assertEqual(
            [
                (item["supply_id"], item["channel"])
                for item in document["test_plan"]["dut"]["channel_settings"]
            ],
            [("DP8B1519", "CH1"), ("DP8B1519", "CH2")],
        )
        self.assertEqual(
            [
                (item["supply_id"], item["channel"])
                for item in document["run_mapping"]["dut_power_plan"]["power_sequence"]
            ],
            [("DP8B1519", "CH1"), ("DP8B1519", "CH2")],
        )

    def test_authored_configuration_accepts_multiple_drains(self):
        flat = _flat_config()
        flat["dut_config"]["drain_channel"] = [
            {"supply_id": "DP8B1519", "channel": "CH1"},
            {"supply_id": "DP8B1519", "channel": "CH2"},
        ]
        document = author_official_configuration(flat)
        configuration = self._configuration(document)

        self.assertTrue(validate_run_configuration(configuration).valid)
        self.assertEqual(
            configuration.test_plan.drain_channel,
            [
                {"supply_id": "DP8B1519", "channel": "CH1"},
                {"supply_id": "DP8B1519", "channel": "CH2"},
            ],
        )

    def test_run_mapping_freezes_instrument_identity(self):
        """信号源与频谱仪的快照条目冻结缩写码、完整设备码、设备键与地址。"""
        flat = _flat_config()
        flat["instruments"]["signal_generator"].update(
            {"label": "5462", "full_code": "105462", "device_key": "rohde&schwarz:105462"}
        )
        flat["instruments"]["spectrum_analyzer"].update(
            {
                "label": "QZNI0866",
                "full_code": "QZNI000866",
                "device_key": "ceyear technologies:qzni000866",
            }
        )

        document = author_official_configuration(flat)

        self.assertEqual(
            document["run_mapping"]["instruments"]["signal_generator"],
            {
                "label": "5462",
                "model": "SG",
                "full_code": "105462",
                "device_key": "rohde&schwarz:105462",
                "visa_address": "sim::sg",
            },
        )
        spectrum = document["run_mapping"]["instruments"]["spectrum_analyzer"]
        self.assertEqual(spectrum["label"], "QZNI0866")
        self.assertEqual(spectrum["full_code"], "QZNI000866")
        for entry in (document["run_mapping"]["instruments"]["signal_generator"], spectrum):
            self.assertNotIn("serial", entry)

    def test_unknown_channel_is_kept_as_a_physical_route(self):
        """authoring 不按通道名猜角色；未知通道按用户写的物理路由原样进入正式段。"""
        flat = _flat_config()
        flat["power_supply_assignment"]["dut_amplifier"]["power_plan"] = {
            "power_sequence": [{"supply_id": "DP8B1519", "channel": "CH99"}],
            "inter_channel_delay_s": 0.0,
        }
        flat["dut_config"]["drain_channel"] = {"supply_id": "DP8B1519", "channel": "CH99"}
        document = author_official_configuration(flat)

        self.assertEqual(
            document["test_plan"]["dut"]["channel_settings"][0]["channel"], "CH99"
        )
        self.assertEqual(
            document["run_mapping"]["dut_power_plan"]["power_sequence"],
            [{"supply_id": "DP8B1519", "channel": "CH99"}],
        )
        self.assertNotIn("role", document["test_plan"]["dut"])

    def test_1_1_output_never_rewrites_channel_roles(self):
        """1.1 正式段与编辑段都不再出现 role / power_roles / power_channels / connection。"""
        document = author_official_configuration(_flat_config())
        self.assert_no_legacy_power_fields(document)

    def assert_no_legacy_power_fields(self, document):
        def walk(value, path=""):
            if isinstance(value, dict):
                for key, item in value.items():
                    self.assertNotIn(
                        key,
                        {
                            "power_roles",
                            "power_channels",
                            "dut_power_channels",
                            "connection",
                        },
                        f"{path}.{key}",
                    )
                    if key == "role":
                        self.assertFalse(
                            path.startswith(("test_plan", "run_mapping"))
                            or ".power_supplies" in path,
                            f"电源段不得写 role: {path}.{key}",
                        )
                    walk(item, f"{path}.{key}")
            elif isinstance(value, list):
                for index, item in enumerate(value):
                    walk(item, f"{path}[{index}]")

        walk(document)

    def test_externally_powered_driver_mode_keeps_the_driver_mapping(self):
        """驱放自带供电：驱动计划为空，不占本机电源通道，但驱动映射照常生成并执行。"""
        flat = _flat_config()
        flat["driver_mode"] = {"enabled": True, "max_input_power": 20.0}
        flat["power_supply_assignment"]["driver_amplifier"] = {
            "power_supply_count": 0,
            "supplies": {},
            "power_plan": {"power_sequence": [], "inter_channel_delay_s": 0.0},
        }
        document = author_official_configuration(flat)

        self.assertTrue(document["test_plan"]["driver_mode"]["enabled"])
        self.assertNotIn("power_source", document["test_plan"]["driver_mode"])
        self.assertTrue(document["run_mapping"]["driver_mode"]["enabled"])
        self.assertNotIn("power_source", document["run_mapping"]["driver_mode"])
        self.assertEqual(
            document["run_mapping"]["driver_mode"]["power_plan"],
            {"power_sequence": [], "inter_channel_delay_s": 0.0},
        )
        self.assertTrue(validate_run_configuration(self._configuration(document)).valid)

    def test_driver_mode_does_not_write_a_power_source(self):
        """旧 1.1 文档残留的 ``power_source`` 读取时忽略，写出时删除。"""
        flat = _flat_config()
        flat["driver_mode"] = {
            "enabled": True,
            "power_source": "dc_supply",
            "max_input_power": 20.0,
        }
        flat["power_supply_assignment"]["driver_amplifier"] = {
            "power_supply_count": 1,
            "supplies": {
                "main": {"supply_id": "DP8B1519", "channel": ["CH1", "CH2"]}
            },
            "power_plan": {
                "power_sequence": [
                    {"supply_id": "DP8B1519", "channel": "CH2"},
                    {"supply_id": "DP8B1519", "channel": "CH1"},
                ],
                "inter_channel_delay_s": 1.5,
            },
        }
        document = author_official_configuration(flat)

        self.assertNotIn("power_source", document["driver_mode"])
        self.assertNotIn("power_source", document["test_plan"]["driver_mode"])
        self.assertNotIn("power_source", document["run_mapping"]["driver_mode"])
        self.assertEqual(
            document["run_mapping"]["driver_mode"]["power_plan"]["power_sequence"],
            [
                {"supply_id": "DP8B1519", "channel": "CH2"},
                {"supply_id": "DP8B1519", "channel": "CH1"},
            ],
        )

    def test_save_stamps_main_amplifier_input_power_semantics(self):
        document = author_official_configuration(_flat_config())

        self.assertEqual(
            document["signal_source"]["power_reference"], "dut_input"
        )
        self.assertEqual(
            document["test_plan"]["signal_source"]["power_reference"],
            "dut_input",
        )
        self.assertIn("estimated_gain_db", document["driver_mode"])
        self.assertIsNone(document["driver_mode"]["estimated_gain_db"])
        self.assertIn(
            "estimated_gain_db", document["test_plan"]["driver_mode"]
        )
        self.assertIn("max_input_power", document["driver_mode"])
        self.assertIsNone(document["driver_mode"]["max_input_power"])
        self.assertIn("max_input_power", document["test_plan"]["driver_mode"])

    def test_driver_gain_estimate_is_frozen_into_the_test_plan(self):
        flat = _flat_config()
        flat["driver_mode"] = {
            "enabled": True,
            "estimated_gain_db": 20.5,
            "max_input_power": 10.0,
        }

        document = author_official_configuration(flat)

        self.assertEqual(
            document["test_plan"]["driver_mode"]["estimated_gain_db"], 20.5
        )
        self.assertEqual(document["driver_mode"]["estimated_gain_db"], 20.5)
        self.assertEqual(
            document["test_plan"]["driver_mode"]["max_input_power"], 10.0
        )
        self.assertEqual(document["driver_mode"]["max_input_power"], 10.0)
        self.assertTrue(validate_run_configuration(self._configuration(document)).valid)

    def test_driver_max_input_power_is_required_by_the_save_boundary(self):
        flat = _flat_config()
        flat["driver_mode"] = {"enabled": True, "estimated_gain_db": 20.5}

        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(flat)
        )

        self.assertFalse(result.valid)
        self.assertTrue(
            any(
                issue.path.endswith("driver_mode.max_input_power")
                for issue in result.errors
            ),
            result.errors,
        )
        self.assertTrue(
            any("驱放最大输入功率" in issue.message for issue in result.errors)
        )

    def test_old_formal_sections_without_power_semantics_are_rejected(self):
        document = author_official_configuration(_flat_config())
        # 旧版本保存的正式段没有新语义字段：不再允许再次保存。
        for section in (
            document,
            document["test_plan"],
        ):
            section.get("signal_source", {}).pop("power_reference", None)
            section.get("driver_mode", {}).pop("estimated_gain_db", None)
            section.get("driver_mode", {}).pop("max_input_power", None)

        with self.assertRaises(ConfigurationAuthoringError) as raised:
            ConfigurationAuthoringService().author_document(
                ConfigurationEditingDocument.from_mapping(document)
            )

        self.assertIn("功率范围语义", str(raised.exception))

    def test_authoring_does_not_mutate_the_input(self):
        flat = _flat_config()
        original = copy.deepcopy(flat)
        author_official_configuration(flat)
        self.assertEqual(flat, original)

    def test_power_supply_follows_the_assignment_not_the_enabled_count(self):
        """正式 run_mapping 记录被分配使用的电源，而不是“唯一启用的电源”。"""
        flat = _flat_config()
        flat["instruments"]["power_supplies"]["PS2"] = {
            "address": "sim::ps2",
            "enabled": True,
            "channels": {"CH1": {"voltage": {"value": 5.0}, "current": {"value": 0.5}}},
        }
        document = author_official_configuration(flat)
        power_supplies = document["run_mapping"]["instruments"]["power_supplies"]
        self.assertEqual(sorted(power_supplies), ["DP8B1519"])
        self.assertEqual(power_supplies["DP8B1519"]["visa_address"], "sim::ps1")

    def test_run_mapping_carries_the_supply_identity_not_just_its_name(self):
        """快照条目必须自带 label / 型号 / 序列号 / 设备键，历史重现不回查注册表。"""
        document = author_official_configuration(_flat_config())
        entry = document["run_mapping"]["instruments"]["power_supplies"]["DP8B1519"]
        self.assertEqual(
            entry,
            {
                "label": "DP8B1519",
                "model": "DP832A",
                "full_code": "DP8B214901519",
                "device_key": "rigol technologies:dp8b214901519",
                "visa_address": "sim::ps1",
            },
        )
        self.assertNotIn("power_supply", document["run_mapping"]["instruments"])

    def test_channels_are_written_as_physical_routes_across_supplies(self):
        """DUT 的漏极与其它通道可以来自不同电源，顺序由用户计划决定。"""
        flat = _flat_config()
        flat["instruments"]["power_supplies"]["DP8B0885"] = _second_supply()
        flat["power_supply_assignment"]["dut_amplifier"]["power_plan"] = {
            "power_sequence": [
                {"supply_id": "DP8B0885", "channel": "CH2"},
                {"supply_id": "DP8B1519", "channel": "CH1"},
            ],
            "inter_channel_delay_s": 3.0,
        }
        flat["dut_config"]["drain_channel"] = {
            "supply_id": "DP8B0885",
            "channel": "CH2",
        }
        document = author_official_configuration(flat)

        self.assertEqual(
            [
                (item["supply_id"], item["channel"])
                for item in document["test_plan"]["dut"]["channel_settings"]
            ],
            [("DP8B0885", "CH2"), ("DP8B1519", "CH1")],
        )
        self.assertEqual(
            document["run_mapping"]["dut_power_plan"]["power_sequence"],
            [
                {"supply_id": "DP8B0885", "channel": "CH2"},
                {"supply_id": "DP8B1519", "channel": "CH1"},
            ],
        )
        self.assertEqual(
            sorted(document["run_mapping"]["instruments"]["power_supplies"]),
            ["DP8B0885", "DP8B1519"],
        )
        self.assertTrue(validate_run_configuration(self._configuration(document)).valid)

    def test_one_supply_may_power_driver_and_dut_on_different_channels(self):
        """同一台电源 CH1→驱放、CH2→DUT：计划路由唯一来源，不再需要固定分配。"""
        flat = _flat_config()
        flat["driver_mode"] = {"enabled": True, "max_input_power": 20.0}
        flat["power_supply_assignment"]["driver_amplifier"]["power_plan"] = {
            "power_sequence": [{"supply_id": "DP8B1519", "channel": "CH1"}],
            "inter_channel_delay_s": 0.0,
        }
        flat["power_supply_assignment"]["dut_amplifier"]["power_plan"] = {
            "power_sequence": [{"supply_id": "DP8B1519", "channel": "CH2"}],
            "inter_channel_delay_s": 1.0,
        }
        flat["dut_config"]["drain_channel"] = {
            "supply_id": "DP8B1519",
            "channel": "CH2",
        }

        document = author_official_configuration(flat)

        self.assertEqual(
            document["run_mapping"]["driver_mode"]["power_plan"]["power_sequence"],
            [{"supply_id": "DP8B1519", "channel": "CH1"}],
        )
        self.assertEqual(
            document["run_mapping"]["dut_power_plan"]["power_sequence"],
            [{"supply_id": "DP8B1519", "channel": "CH2"}],
        )
        self.assertEqual(
            [
                (item["supply_id"], item["channel"])
                for item in document["test_plan"]["driver_mode"]["channel_settings"]
            ],
            [("DP8B1519", "CH1")],
        )
        self.assertEqual(
            [
                (item["supply_id"], item["channel"])
                for item in document["test_plan"]["dut"]["channel_settings"]
            ],
            [("DP8B1519", "CH2")],
        )
        self.assertEqual(
            sorted(document["run_mapping"]["instruments"]["power_supplies"]),
            ["DP8B1519"],
            "同一台电源只登记一次",
        )
        self.assertNotIn(
            "supplies", document["power_supply_assignment"]["dut_amplifier"]
        )
        self.assertTrue(validate_run_configuration(self._configuration(document)).valid)

    def test_two_supplies_assigned_to_two_groups_are_both_registered(self):
        """步骤 10：多电源指派不再被拒绝，DUT 与驱动功放各登记一台独立电源。"""
        flat = _flat_config()
        flat["driver_mode"] = {"enabled": True, "max_input_power": 20.0}
        flat["instruments"]["power_supplies"]["DP8B0885"] = _second_supply()
        flat["power_supply_assignment"]["driver_amplifier"] = {
            "power_supply_count": 1,
            "supplies": {
                "driver": {"supply_id": "DP8B0885", "channel": ["CH1"]}
            },
            "power_plan": {
                "power_sequence": [{"supply_id": "DP8B0885", "channel": "CH1"}],
                "inter_channel_delay_s": 0.0,
            },
        }
        document = author_official_configuration(flat)

        power_supplies = document["run_mapping"]["instruments"]["power_supplies"]
        self.assertEqual(sorted(power_supplies), ["DP8B0885", "DP8B1519"])
        self.assertEqual(power_supplies["DP8B0885"]["visa_address"], "sim::ps2")
        self.assertEqual(
            document["run_mapping"]["driver_mode"]["power_plan"]["power_sequence"],
            [{"supply_id": "DP8B0885", "channel": "CH1"}],
        )
        self.assertTrue(validate_run_configuration(self._configuration(document)).valid)

    def test_unassigned_supplies_are_not_registered_as_the_run_supply(self):
        flat = _flat_config()
        flat["power_supply_assignment"]["dut_amplifier"]["power_plan"] = {
            "power_sequence": [],
            "inter_channel_delay_s": 0.0,
        }
        flat["dut_config"].pop("drain_channel", None)
        document = author_official_configuration(flat)
        self.assertEqual(document["run_mapping"]["instruments"]["power_supplies"], {})

        from domain.configuration.document import RunConfiguration
        from domain.configuration.mapping import RunResourceMapping
        from domain.configuration.plan import TestPlan

        configuration = RunConfiguration(
            TestPlan.from_dict(document["test_plan"]),
            RunResourceMapping.from_dict(document["run_mapping"]),
        )
        paths = {issue.path for issue in validate_run_configuration(configuration).errors}
        self.assertIn("run_mapping.instruments.power_supplies", paths)

    def test_route_without_a_supply_never_becomes_a_power_supply(self):
        """计划里不可解析的路由不会凭空写进快照。"""
        flat = _flat_config()
        flat["power_supply_assignment"]["dut_amplifier"]["power_plan"] = {
            "power_sequence": [{"supply_id": None, "channel": "CH1"}],
            "inter_channel_delay_s": 0.0,
        }
        flat["dut_config"].pop("drain_channel", None)
        document = author_official_configuration(flat)

        self.assertEqual(document["run_mapping"]["instruments"]["power_supplies"], {})
        self.assertEqual(document["test_plan"]["dut"]["channel_settings"], [])
        paths = {
            issue.path
            for issue in validate_run_configuration(
                self._configuration(document)
            ).errors
        }
        self.assertIn("run_mapping.instruments.power_supplies", paths)

    def test_a_channel_used_twice_has_one_settings_entry(self):
        """``channel_settings`` 是集合：同一物理路由只写一条，重复路由由编辑校验报告。"""
        flat = _flat_config()
        flat["power_supply_assignment"]["dut_amplifier"]["power_plan"][
            "power_sequence"
        ] = [
            {"supply_id": "DP8B1519", "channel": "CH1"},
            {"supply_id": "DP8B1519", "channel": "CH1"},
            {"supply_id": "DP8B1519", "channel": "CH2"},
        ]
        document = author_official_configuration(flat)

        routes = [
            (item["supply_id"], item["channel"])
            for item in document["test_plan"]["dut"]["channel_settings"]
        ]
        self.assertEqual(routes, [("DP8B1519", "CH1"), ("DP8B1519", "CH2")])

    def test_parse_db_value(self):
        self.assertEqual(parse_db_value("30dB"), 30.0)
        self.assertEqual(parse_db_value(" 5 dB "), 5.0)
        self.assertIsNone(parse_db_value("attenuator"))
        self.assertIsNone(parse_db_value(None))


class ConfigurationAuthoringServiceTests(unittest.TestCase):
    """服务边界：草稿入口、显式文档 DTO 与旧转发入口生成同一份正式文档。"""

    def test_source_module_owns_the_official_schema(self):
        source_path = (
            Path(__file__).resolve().parents[1]
            / "application"
            / "configuration_authoring.py"
        )
        source = source_path.read_text(encoding="utf-8")
        self.assertIn('values["test_plan"]', source)
        self.assertIn('values["run_mapping"]', source)
        self.assertEqual(OFFICIAL_SCHEMA_VERSION, "1.2")

    def test_editing_document_accepts_only_objects(self):
        document = ConfigurationEditingDocument({"test_frequencies": [1.0]})
        self.assertEqual(document.to_mapping(), {"test_frequencies": [1.0]})
        self.assertEqual(
            ConfigurationEditingDocument.from_mapping(None).to_mapping(), {}
        )
        self.assertEqual(
            ConfigurationEditingDocument.from_mapping(["not", "an", "object"]).to_mapping(),
            {},
        )
        with self.assertRaises(TypeError):
            ConfigurationEditingDocument(values=["not", "an", "object"])
        with self.assertRaises(TypeError):
            ConfigurationAuthoringService().author_document(_flat_config())

    def test_editing_document_is_copied_on_output(self):
        document = ConfigurationEditingDocument({"test_frequencies": [1.0]})
        output = document.to_mapping()
        output["test_frequencies"] = [9.9]
        self.assertEqual(document.to_mapping(), {"test_frequencies": [1.0]})

    def test_editing_document_snapshots_the_input(self):
        """构造之后改写原字典或其中的嵌套集合，都不能改变 DTO 的内容。"""
        source = {
            "test_frequencies": [1.0],
            "instruments": {"signal_generator": {"address": "sim::sg"}},
        }
        document = ConfigurationEditingDocument.from_mapping(source)
        source["test_frequencies"].append(9.9)
        source["instruments"]["signal_generator"]["address"] = "sim::other"

        self.assertEqual(document.to_mapping()["test_frequencies"], [1.0])
        self.assertEqual(
            document.to_mapping()["instruments"]["signal_generator"]["address"],
            "sim::sg",
        )

    def test_editing_document_constructor_snapshots_the_input(self):
        source = {"test_frequencies": [1.0]}
        document = ConfigurationEditingDocument(values=source)
        source["test_frequencies"].append(2.0)

        self.assertEqual(document.to_mapping(), {"test_frequencies": [1.0]})

    def test_draft_entry_matches_the_document_entry(self):
        """同一份编辑数据经草稿或文档入口，正式段必须完全一致。

        草稿入口的 ``to_document()`` 会按绑定重建 ``instruments``（键序与缺省字段都会
        规范化），因此这里比较的是正式 ``test_plan`` / ``run_mapping`` 与其版本号，而不是
        整份编辑文档；整份文档的逐字节回归由 :class:`GoldenConfigurationTests` 负责。
        """
        flat = _flat_config()
        draft = ConfigurationDraft.from_document(
            flat, bindings=_bindings_for(flat)
        ).draft

        by_draft = ConfigurationAuthoringService().author(draft)
        by_document = author_official_configuration(flat)

        self.assertEqual(by_draft["schema_version"], OFFICIAL_SCHEMA_VERSION)
        self.assertEqual(by_draft["schema_version"], by_document["schema_version"])
        self.assertEqual(by_draft["test_plan"], by_document["test_plan"])
        self.assertEqual(by_draft["run_mapping"], by_document["run_mapping"])

    def test_draft_entry_does_not_mutate_the_draft(self):
        flat = _flat_config()
        draft = ConfigurationDraft.from_document(
            flat, bindings=_bindings_for(flat)
        ).draft
        original = copy.deepcopy(draft)
        ConfigurationAuthoringService().author(draft)
        self.assertEqual(draft, original)

    def test_draft_entry_rejects_non_drafts(self):
        with self.assertRaises(TypeError):
            ConfigurationAuthoringService().author(_flat_config())

    def test_validate_document_returns_no_errors_for_a_complete_configuration(self):
        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(_flat_config())
        )

        self.assertTrue(result.valid, result.messages())

    def test_validate_document_reports_run_and_connection_issues(self):
        """正式运行校验与硬件连接校验都在应用边界执行，问题带来源错误码。"""
        flat = _flat_config()
        flat["test_frequencies"] = []
        flat["instruments"]["power_supplies"]["DP8B0885"] = _second_supply()
        flat["instruments"]["power_supplies"]["DP8B0885"]["address"] = "sim::ps1"

        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(flat)
        )

        paths = {issue.path for issue in result.errors}
        self.assertIn("frequencies.values", paths)
        self.assertIn("instruments.power_supplies.DP8B0885.address", paths)
        self.assertEqual(
            {issue.code for issue in result.errors},
            {"configuration.run_validation", "configuration.hardware_connections"},
        )

    def test_validate_document_does_not_touch_the_callers_document(self):
        flat = _flat_config()
        original = copy.deepcopy(flat)
        document = ConfigurationEditingDocument.from_mapping(flat)

        ConfigurationAuthoringService().validate_document(document)

        self.assertEqual(flat, original)
        self.assertEqual(document.to_mapping(), original)

    def test_validate_document_rejects_non_documents(self):
        with self.assertRaises(TypeError):
            ConfigurationAuthoringService().validate_document(_flat_config())

    def test_legacy_1_0_document_is_refused_before_save(self):
        flat = _flat_config()
        flat["schema_version"] = "1.0"
        with self.assertRaises(ConfigurationAuthoringError) as caught:
            author_official_configuration(flat)
        self.assertEqual(caught.exception.path, "schema_version")

    def test_save_block_reason_is_the_same_gate_as_saving(self):
        """只读判定与保存门禁同源：1.0 给出原因，1.1 与当前版允许（1.1 重写保存）。"""
        service = ConfigurationAuthoringService()
        legacy = _flat_config()
        legacy["schema_version"] = "1.0"
        previous = _flat_config()
        current = _flat_config()
        current["schema_version"] = "1.2"

        self.assertIn(
            "重新创建", service.save_block_reason(
                ConfigurationEditingDocument.from_mapping(legacy)
            )
        )
        self.assertIsNone(
            service.save_block_reason(
                ConfigurationEditingDocument.from_mapping(previous)
            )
        )
        self.assertIsNone(
            service.save_block_reason(
                ConfigurationEditingDocument.from_mapping(current)
            )
        )

    def test_1_1_document_is_rewritten_to_the_current_version(self):
        """1.1 输入在保存边界显式重写为当前版本，标量包装成单段计划。"""
        flat = _flat_config()
        self.assertEqual(flat["schema_version"], "1.1")

        document = author_official_configuration(flat)

        self.assertEqual(document["schema_version"], OFFICIAL_SCHEMA_VERSION)
        self.assertEqual(
            document["test_plan"]["schema_version"], OFFICIAL_SCHEMA_VERSION
        )
        self.assertEqual(
            document["run_mapping"]["schema_version"], OFFICIAL_SCHEMA_VERSION
        )
        expected_plan = {"start_power": -10.0, "step": 1.0, "stop_power": 0.0}
        self.assertEqual(
            document["test_plan"]["signal_source"]["power_scan_plans"],
            [expected_plan],
        )
        # 编辑段也一起升级，保存后的文件不再保留旧标量来源。
        self.assertEqual(
            document["signal_source"]["power_scan_plans"], [expected_plan]
        )
        for section in (document["signal_source"], document["test_plan"]["signal_source"]):
            for key in ("start_power", "stop_power", "step"):
                self.assertNotIn(key, section)

    def test_multiple_power_scan_plans_keep_their_order(self):
        flat = _flat_config()
        plans = [
            {"start_power": -38.0, "step": 1.0, "stop_power": -10.0},
            {"start_power": -10.0, "step": 0.25, "stop_power": -2.0},
        ]
        flat["signal_source"] = {"power_scan_plans": plans}

        document = author_official_configuration(flat)

        self.assertEqual(
            document["test_plan"]["signal_source"]["power_scan_plans"], plans
        )
        self.assertEqual(document["signal_source"]["power_scan_plans"], plans)

    def test_saved_multi_plan_document_is_valid_and_reads_back_in_order(self):
        """保存后的 1.2 文档通过正式方案校验，并能按原顺序读回草稿。"""
        flat = _flat_config()
        plans = [
            {"start_power": -38.0, "step": 1.0, "stop_power": -10.0},
            {"start_power": -10.0, "step": 0.25, "stop_power": -2.0},
        ]
        flat["signal_source"] = {"power_scan_plans": plans}

        document = author_official_configuration(flat)

        self.assertEqual(document["schema_version"], OFFICIAL_SCHEMA_VERSION)
        self.assertEqual(
            document["test_plan"]["schema_version"], OFFICIAL_SCHEMA_VERSION
        )
        validation = validate_test_plan(document["test_plan"])
        self.assertTrue(validation.valid, validation.errors)
        # 正式段直接由保存结果携带，不允许重新退回旧标量。
        self.assertEqual(
            document["test_plan"]["signal_source"]["power_scan_plans"], plans
        )
        for key in ("start_power", "stop_power", "step"):
            self.assertNotIn(key, document["test_plan"]["signal_source"])

        reread = ConfigurationDraft.from_document(document)
        self.assertTrue(reread.valid, reread.messages())
        self.assertEqual(
            [
                {
                    "start_power": plan.start.dbm,
                    "step": plan.step.db,
                    "stop_power": plan.stop.dbm,
                }
                for plan in reread.draft.sweeps
            ],
            plans,
        )
        self.assertEqual(reread.draft.power_reference, "dut_input")

    def test_invalid_plan_elements_are_passed_through_for_formal_validation(self):
        """非对象元素不能被改写成空计划对象：正式校验要按索引报告原始结构错误。"""
        flat = _flat_config()
        flat["signal_source"] = {"power_scan_plans": ["not-a-plan"]}

        document = author_official_configuration(flat)

        self.assertEqual(
            document["test_plan"]["signal_source"]["power_scan_plans"],
            ["not-a-plan"],
        )
        self.assertEqual(
            document["signal_source"]["power_scan_plans"], ["not-a-plan"]
        )

    def test_plan_items_keep_unknown_fields_and_missing_keys(self):
        """计划条目原样透传：未知字段与缺键都由正式校验按索引报告。"""
        plan_with_unknown_field = {
            "start_power": -10.0,
            "step": 1.0,
            "stop_power": 0.0,
            "unit": "dBm",
        }
        incomplete_plan = {"start_power": -10.0}
        flat = _flat_config()
        flat["signal_source"] = {
            "power_scan_plans": [plan_with_unknown_field, incomplete_plan]
        }

        document = author_official_configuration(flat)

        self.assertEqual(
            document["test_plan"]["signal_source"]["power_scan_plans"],
            [plan_with_unknown_field, incomplete_plan],
        )

        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(flat)
        )
        paths = {issue.path for issue in result.errors}
        self.assertIn("signal_source.power_scan_plans[0]", paths)
        self.assertIn("signal_source.power_scan_plans[1].step", paths)
        self.assertIn("signal_source.power_scan_plans[1].stop_power", paths)

    def test_authoring_validation_reports_plan_gaps_overlaps_and_the_dut_limit(self):
        """正式校验边界必须把计划问题按段报告，保存不能只做结构搬运。"""
        cases = (
            (
                [
                    {"start_power": -38.0, "step": 1.0, "stop_power": -10.0},
                    {"start_power": -9.0, "step": 0.5, "stop_power": -2.0},
                ],
                "signal_source.power_scan_plans[1]",
                "空档",
            ),
            (
                [
                    {"start_power": -38.0, "step": 1.0, "stop_power": -10.0},
                    {"start_power": -11.0, "step": 0.5, "stop_power": -2.0},
                ],
                "signal_source.power_scan_plans[1]",
                "重叠",
            ),
            (
                [{"start_power": 31.0, "step": 1.0, "stop_power": 32.0}],
                "signal_source.power_scan_plans[0].start_power",
                "高于有效上限",
            ),
        )
        for plans, path, keyword in cases:
            with self.subTest(path=path, keyword=keyword):
                flat = _flat_config()
                flat["signal_source"] = {"power_scan_plans": plans}

                result = ConfigurationAuthoringService().validate_document(
                    ConfigurationEditingDocument.from_mapping(flat)
                )

                self.assertTrue(
                    any(
                        issue.path == path and keyword in issue.message
                        for issue in result.errors
                    ),
                    [f"{issue.path}: {issue.message}" for issue in result.errors],
                )

    def test_authoring_validation_accepts_floating_point_noise_at_a_shared_boundary(self):
        """同一容差在正式校验边界也生效：1e-13 的表述误差不是空档。"""
        flat = _flat_config()
        flat["signal_source"] = {
            "power_scan_plans": [
                {"start_power": -10.0, "step": 1.0, "stop_power": 0.0},
                {"start_power": 1e-13, "step": 0.5, "stop_power": 5.0},
            ]
        }

        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(flat)
        )

        self.assertFalse(
            [
                issue
                for issue in result.errors
                if "空档" in issue.message or "重叠" in issue.message
            ],
            [f"{issue.path}: {issue.message}" for issue in result.errors],
        )

    def test_plan_and_scalar_scan_fields_together_are_refused(self):
        flat = _flat_config()
        flat["signal_source"]["power_scan_plans"] = [
            {"start_power": -10.0, "step": 1.0, "stop_power": 0.0}
        ]

        with self.assertRaises(ConfigurationAuthoringError) as caught:
            author_official_configuration(flat)

        self.assertEqual(caught.exception.path, "signal_source")

    def test_null_plan_and_scalar_scan_fields_together_are_refused(self):
        flat = _flat_config()
        flat["signal_source"]["power_scan_plans"] = None

        with self.assertRaises(ConfigurationAuthoringError) as caught:
            author_official_configuration(flat)

        self.assertEqual(caught.exception.path, "signal_source")

    def test_newer_schema_version_is_refused(self):
        flat = _flat_config()
        flat["schema_version"] = "2.0"
        with self.assertRaises(ConfigurationAuthoringError) as caught:
            author_official_configuration(flat)
        self.assertEqual(caught.exception.path, "schema_version")

    def test_versionless_document_with_legacy_power_fields_is_refused(self):
        flat = _flat_config()
        flat.pop("schema_version")
        flat["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH1"]["role"] = (
            "gate"
        )
        with self.assertRaises(ConfigurationAuthoringError) as caught:
            author_official_configuration(flat)
        self.assertEqual(
            caught.exception.path,
            "instruments.power_supplies.DP8B1519.channels.CH1.role",
        )

    def test_1_1_legacy_editing_fields_are_not_written_back(self):
        flat = _flat_config()
        flat["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH1"]["role"] = (
            "gate"
        )
        flat["power_supply_assignment"]["dut_amplifier"]["supplies"]["carrier"][
            "name"
        ] = "DP8B1519"
        document = author_official_configuration(flat)

        channels = document["instruments"]["power_supplies"]["DP8B1519"]["channels"]
        self.assertNotIn("role", channels["CH1"])
        dut_block = document["power_supply_assignment"]["dut_amplifier"]
        self.assertNotIn("supplies", dut_block)
        self.assertNotIn("power_supply_count", dut_block)
        self.assertNotIn("power_supply_count", document["dut_config"])

    def test_legacy_assignment_supplies_are_dropped(self):
        """旧编辑段的固定电源分配表只用于读取，保存后只保留上电计划。"""
        flat = _flat_config()
        entry = flat["power_supply_assignment"]["dut_amplifier"]["supplies"]["carrier"]
        entry["supply_id"] = None
        entry["name"] = "DP8B1519"

        document = author_official_configuration(flat)

        dut_block = document["power_supply_assignment"]["dut_amplifier"]
        self.assertNotIn("supplies", dut_block)
        self.assertEqual(
            document["run_mapping"]["dut_power_plan"]["power_sequence"],
            [
                {"supply_id": "DP8B1519", "channel": "CH1"},
                {"supply_id": "DP8B1519", "channel": "CH2"},
            ],
        )

    def test_versionless_clean_draft_is_still_saveable(self):
        flat = _flat_config()
        flat.pop("schema_version")
        document = author_official_configuration(flat)
        self.assertEqual(document["schema_version"], OFFICIAL_SCHEMA_VERSION)

    def test_stale_formal_sections_are_reported(self):
        flat = _flat_config()
        flat["schema_version"] = "1.2"
        flat["test_plan"] = {
            "schema_version": "1.2",
            "template": False,
            "signal_source": {"power_reference": "dut_input"},
        }
        issues = ConfigurationAuthoringService().stale_formal_sections(
            ConfigurationEditingDocument.from_mapping(flat)
        )
        self.assertIn("configuration.stale_formal_sections", {issue.code for issue in issues})
        self.assertIn("test_plan", {issue.path for issue in issues})

    def test_current_formal_sections_are_not_stale(self):
        flat = _flat_config()
        authored = author_official_configuration(flat)
        issues = ConfigurationAuthoringService().stale_formal_sections(
            ConfigurationEditingDocument.from_mapping(authored)
        )
        self.assertEqual(issues, ())

    def test_runtime_metadata_is_ignored_in_stale_comparison(self):
        flat = _flat_config()
        authored = author_official_configuration(flat)
        authored["run_mapping"]["run_id"] = "run-1"
        authored["run_mapping"]["run_datetime"] = "2026-08-19T10:00:00"
        authored["run_mapping"]["operator"] = "tester"
        issues = ConfigurationAuthoringService().stale_formal_sections(
            ConfigurationEditingDocument.from_mapping(authored)
        )
        self.assertEqual(issues, ())

    def test_stale_sections_do_not_block_saving_current_edits(self):
        """页面编辑后派生段必然过期；保存时整段重写，不把 stale 当成本次编辑错误。"""
        flat = _flat_config()
        flat["test_plan"] = {
            "schema_version": "1.1",
            "template": False,
            "signal_source": {"power_reference": "dut_input"},
        }
        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(flat)
        )
        self.assertNotIn(
            "configuration.stale_formal_sections",
            {issue.code for issue in result.errors},
        )


class StaleFormalSectionProjectionTests(unittest.TestCase):
    """S3.1：stale 比较只投影 authoring 由编辑段派生的白名单键。"""

    def setUp(self):
        self.service = ConfigurationAuthoringService()
        self.document = author_official_configuration(_flat_config())

    def _stale(self, document):
        return self.service.stale_formal_sections(
            ConfigurationEditingDocument.from_mapping(document)
        )

    def test_non_derived_and_authoring_metadata_fields_are_ignored(self):
        document = copy.deepcopy(self.document)
        document["test_plan"]["template"] = True
        document["test_plan"]["plan_id"] = "site-plan"
        document["test_plan"]["frequencies"]["unit"] = "MHz"
        document["test_plan"]["other_parameters"] = {
            "settle_delay_s": 0,
            "site": {"enabled": True},
        }
        document["test_plan"]["driver_mode"]["estimated_gain_db"] = 20.5
        document["test_plan"]["driver_mode"]["max_input_power"] = 10.0
        document["other_parameters"] = {"settle_delay_s": 0, "site": "editing"}
        document["run_mapping"]["template"] = True
        document["run_mapping"]["notes"] = "现场备注"
        document["run_mapping"]["run_id"] = "run-1"
        document["run_mapping"]["run_datetime"] = "2026-12-19T10:00:00"
        document["run_mapping"]["operator"] = "tester"
        before = copy.deepcopy(document)

        self.assertEqual(self._stale(document), ())
        self.assertEqual(document, before)

    def test_unknown_fields_outside_and_inside_known_structures_are_ignored(self):
        document = copy.deepcopy(self.document)
        document["unknown_top_level"] = {"kept": True}
        plan = document["test_plan"]
        plan["unknown_segment"] = {"kept": True}
        plan["frequencies"]["unknown_field"] = "kept"
        plan["signal_source"]["unknown_field"] = "kept"
        plan["signal_source"]["power_scan_plans"][0]["unknown_field"] = "kept"
        plan["compression_point"]["unknown_field"] = "kept"
        plan["attenuator"]["unknown_field"] = "kept"
        plan["dut"]["unknown_field"] = "kept"
        plan["dut"]["drain_channel"]["unknown_field"] = "kept"
        plan["dut"]["channel_settings"][0]["unknown_field"] = "kept"
        plan["driver_mode"]["unknown_field"] = "kept"
        mapping = document["run_mapping"]
        mapping["unknown_segment"] = {"kept": True}
        mapping["instruments"]["unknown_instrument"] = {"model": "X"}
        mapping["instruments"]["signal_generator"]["unknown_field"] = "kept"
        mapping["instruments"]["spectrum_analyzer"]["unknown_field"] = "kept"
        mapping["instruments"]["power_supplies"]["DP8B1519"]["unknown_field"] = (
            "kept"
        )
        mapping["driver_mode"]["unknown_field"] = "kept"
        mapping["driver_mode"]["power_plan"]["unknown_field"] = "kept"
        mapping["dut_power_plan"]["unknown_field"] = "kept"
        mapping["dut_power_plan"]["power_sequence"][0]["unknown_field"] = "kept"
        before = copy.deepcopy(document)

        self.assertEqual(self._stale(document), ())
        self.assertEqual(document, before)

    def test_derived_field_changes_are_reported_at_their_section_path(self):
        def set_field(section, path, value):
            def mutate(document):
                target = document[section]
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value

            return mutate

        def change_dut_setting(document):
            document["test_plan"]["dut"]["channel_settings"][0]["voltage"] = 9.9

        driver_setting = {
            "supply_id": "DP8B1519",
            "channel": "CH1",
            "voltage": 2.8,
            "current": 0.1,
            "voltage_protection": None,
            "current_protection": None,
            "unit_voltage": "V",
            "unit_current": "A",
        }
        cases = (
            (
                "frequencies.values",
                "test_plan",
                set_field("test_plan", ("frequencies", "values"), [9.9]),
            ),
            (
                "signal_source.power_scan_plans",
                "test_plan",
                set_field(
                    "test_plan",
                    ("signal_source", "power_scan_plans"),
                    [
                        {
                            "start_power": -9.0,
                            "step": 1.0,
                            "stop_power": 0.0,
                        }
                    ],
                ),
            ),
            (
                "signal_source.unit",
                "test_plan",
                set_field("test_plan", ("signal_source", "unit"), "dB"),
            ),
            (
                "compression_point.type",
                "test_plan",
                set_field("test_plan", ("compression_point", "type"), "3dB"),
            ),
            (
                "attenuator.value",
                "test_plan",
                set_field("test_plan", ("attenuator", "value"), 40.0),
            ),
            (
                "attenuator.unit",
                "test_plan",
                set_field("test_plan", ("attenuator", "unit"), "dBm"),
            ),
            (
                "dut.max_input_power",
                "test_plan",
                set_field("test_plan", ("dut", "max_input_power"), 20.0),
            ),
            (
                "dut.drain_channel",
                "test_plan",
                set_field(
                    "test_plan",
                    ("dut", "drain_channel"),
                    {"supply_id": "DP8B1519", "channel": "CH1"},
                ),
            ),
            (
                "dut.channel_settings",
                "test_plan",
                change_dut_setting,
            ),
            (
                "driver_mode.enabled",
                "test_plan",
                set_field("test_plan", ("driver_mode", "enabled"), True),
            ),
            (
                "driver_mode.channel_settings",
                "test_plan",
                set_field(
                    "test_plan", ("driver_mode", "channel_settings"), [driver_setting]
                ),
            ),
            (
                "run_mapping.instruments.signal_generator",
                "run_mapping",
                set_field(
                    "run_mapping",
                    ("instruments", "signal_generator", "visa_address"),
                    "sim::other",
                ),
            ),
            (
                "run_mapping.instruments.spectrum_analyzer",
                "run_mapping",
                set_field(
                    "run_mapping",
                    ("instruments", "spectrum_analyzer", "label"),
                    "SA-other",
                ),
            ),
            (
                "run_mapping.instruments.power_supplies",
                "run_mapping",
                set_field(
                    "run_mapping",
                    ("instruments", "power_supplies", "DP8B1519", "label"),
                    "DP8B1519-other",
                ),
            ),
            (
                "run_mapping.driver_mode.enabled",
                "run_mapping",
                set_field("run_mapping", ("driver_mode", "enabled"), True),
            ),
            (
                "run_mapping.driver_mode.power_plan",
                "run_mapping",
                set_field(
                    "run_mapping",
                    ("driver_mode", "power_plan"),
                    {"power_sequence": [], "inter_channel_delay_s": 1.0},
                ),
            ),
            (
                "run_mapping.dut_power_plan",
                "run_mapping",
                set_field(
                    "run_mapping",
                    ("dut_power_plan", "inter_channel_delay_s"),
                    3.0,
                ),
            ),
        )
        for label, expected_path, mutate in cases:
            with self.subTest(field=label):
                document = copy.deepcopy(self.document)
                mutate(document)
                issues = self._stale(document)
                self.assertEqual(
                    [(issue.path, issue.code) for issue in issues],
                    [(expected_path, "configuration.stale_formal_sections")],
                )

    def test_channel_settings_are_sorted_by_route_but_values_still_matter(self):
        document = copy.deepcopy(self.document)
        dut_settings = document["test_plan"]["dut"]["channel_settings"]
        self.assertEqual(len(dut_settings), 2)
        dut_settings.reverse()
        self.assertEqual(self._stale(document), ())

        document["test_plan"]["dut"]["channel_settings"][0]["voltage"] = 99.0
        issues = self._stale(document)
        self.assertEqual(
            [(issue.path, issue.code) for issue in issues],
            [("test_plan", "configuration.stale_formal_sections")],
        )

    def test_numeric_equality_is_preserved_without_stringifying_values(self):
        document = copy.deepcopy(self.document)
        document["test_plan"]["dut"]["max_input_power"] = 30
        self.assertEqual(self._stale(document), ())

        document["test_plan"]["dut"]["max_input_power"] = "30.0"
        issues = self._stale(document)
        self.assertEqual(
            [(issue.path, issue.code) for issue in issues],
            [("test_plan", "configuration.stale_formal_sections")],
        )

    def test_missing_derived_field_is_not_treated_as_explicit_none(self):
        flat = _flat_config()
        flat["dut_config"]["max_input_power"] = None
        document = author_official_configuration(flat)
        self.assertEqual(self._stale(document), ())
        self.assertIsNone(document["test_plan"]["dut"]["max_input_power"])

        document["test_plan"]["dut"].pop("max_input_power")
        issues = self._stale(document)
        self.assertEqual(
            [(issue.path, issue.code) for issue in issues],
            [("test_plan", "configuration.stale_formal_sections")],
        )

    def test_single_variable_a_b_a_control(self):
        retained = copy.deepcopy(self.document)
        retained["unknown_top"] = {"kept": True}
        retained["test_plan"]["plan_id"] = "site-plan"
        retained["test_plan"]["frequencies"]["unit"] = "MHz"
        retained["test_plan"]["other_parameters"] = {"settle_delay_s": 0}
        retained["run_mapping"]["notes"] = "现场备注"

        self.assertEqual(self._stale(retained), ())

        stale = copy.deepcopy(retained)
        stale["test_frequencies"] = [5.0]
        issues = self._stale(stale)
        self.assertEqual(
            [(issue.path, issue.code) for issue in issues],
            [("test_plan", "configuration.stale_formal_sections")],
        )

        restored = copy.deepcopy(retained)
        self.assertEqual(self._stale(restored), ())

    def test_synthetic_1_2_migration_retained_fields_stay_current(self):
        document = copy.deepcopy(self.document)
        self.assertEqual(
            [
                document["schema_version"],
                document["test_plan"]["schema_version"],
                document["run_mapping"]["schema_version"],
            ],
            ["1.2", "1.2", "1.2"],
        )
        document["retained_root"] = {"template": "site"}
        document["test_plan"]["template"] = True
        document["test_plan"]["plan_id"] = "site-plan"
        document["test_plan"]["frequencies"]["unit"] = "MHz"
        document["test_plan"]["other_parameters"] = {
            "settle_delay_s": 0,
            "site": "lab",
        }
        document["test_plan"]["signal_source"]["retained"] = True
        document["test_plan"]["dut"]["retained"] = True
        document["run_mapping"]["template"] = True
        document["run_mapping"]["notes"] = "现场备注"
        document["run_mapping"]["run_id"] = "run-1"
        document["run_mapping"]["run_datetime"] = "2026-12-19T10:00:00"
        document["run_mapping"]["operator"] = "tester"
        document["run_mapping"]["instruments"]["signal_generator"]["retained"] = True
        document["run_mapping"]["instruments"]["power_supplies"]["DP8B1519"][
            "retained"
        ] = True
        document["run_mapping"]["retained_unknown"] = {"kept": True}
        before = copy.deepcopy(document)

        self.assertEqual(self._stale(document), ())
        self.assertEqual(document, before)


class ConfigurationVersionClassificationTests(unittest.TestCase):
    """S1.3 版本分类唯一入口与无版本失败关闭契约。"""

    def _assert_classification(
        self, document, *, status, code, path, message, saveable
    ):
        result = classify_configuration_version(document)
        self.assertIsInstance(result, ConfigurationVersionClassification)
        self.assertIsInstance(result.status, ConfigurationVersionStatus)
        self.assertIsInstance(result.status, str)
        self.assertEqual(result.status, status)
        self.assertEqual(result.status.value, status.value)
        self.assertEqual(result.code, code)
        self.assertEqual(result.path, path)
        self.assertEqual(result.message, message)
        self.assertIs(result.saveable, saveable)
        return result

    def test_classification_table_covers_every_version_state(self):
        current = _flat_config()
        current["schema_version"] = "1.2"
        self._assert_classification(
            current,
            status=ConfigurationVersionStatus.CURRENT,
            code="configuration.version.current",
            path="schema_version",
            message="配置版本 1.2（当前版本）",
            saveable=True,
        )

        upgradable = _flat_config()
        self._assert_classification(
            upgradable,
            status=ConfigurationVersionStatus.UPGRADABLE,
            code="configuration.version.upgradable",
            path="schema_version",
            message="配置版本 1.1（保存时升级为 1.2）",
            saveable=True,
        )

        retired = _flat_config()
        retired["schema_version"] = "1.0"
        self._assert_classification(
            retired,
            status=ConfigurationVersionStatus.RETIRED,
            code="configuration.version.retired",
            path="schema_version",
            message=(
                "1.0 配置只能查看，不能保存；请按当前模板重新创建配置"
                "（当前写入版本 1.2）"
            ),
            saveable=False,
        )

        missing_new_draft = _flat_config()
        missing_new_draft.pop("schema_version")
        self._assert_classification(
            missing_new_draft,
            status=ConfigurationVersionStatus.MISSING_NEW_DRAFT,
            code="configuration.version.missing_new_draft",
            path="schema_version",
            message="配置缺少 schema_version（新草稿）；保存时写入 1.2",
            saveable=True,
        )

        for section, value in (("test_plan", {}), ("run_mapping", None)):
            with self.subTest(section=section):
                missing_formal = _flat_config()
                missing_formal.pop("schema_version")
                missing_formal[section] = value
                self._assert_classification(
                    missing_formal,
                    status=ConfigurationVersionStatus.MISSING_LEGACY_DOCUMENT,
                    code="configuration.version.missing_legacy_document",
                    path="schema_version",
                    message=(
                        "配置缺少 schema_version，但包含正式运行段，无法判定为旧文档；"
                        "请按当前模板重新创建配置（写入版本 1.2）"
                    ),
                    saveable=False,
                )

        legacy_field = _flat_config()
        legacy_field.pop("schema_version")
        legacy_field["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH1"][
            "role"
        ] = "gate"
        legacy_path = (
            "instruments.power_supplies.DP8B1519.channels.CH1.role"
        )
        self._assert_classification(
            legacy_field,
            status=ConfigurationVersionStatus.MISSING_LEGACY_DOCUMENT,
            code="configuration.version.missing_legacy_field",
            path=legacy_path,
            message=(
                "配置没有 schema_version，但包含 1.0 遗留电源字段；"
                "请按当前模板重新创建配置（写入版本 1.2，"
                f"问题字段: {legacy_path}）"
            ),
            saveable=False,
        )

        legacy_name = _flat_config()
        legacy_name.pop("schema_version")
        entry = legacy_name["power_supply_assignment"]["dut_amplifier"]["supplies"][
            "carrier"
        ]
        entry.pop("supply_id")
        entry["name"] = "DP8B1519"
        name_path = (
            "power_supply_assignment.dut_amplifier.supplies.carrier.name"
        )
        self._assert_classification(
            legacy_name,
            status=ConfigurationVersionStatus.MISSING_LEGACY_DOCUMENT,
            code="configuration.version.missing_legacy_field",
            path=name_path,
            message=(
                "配置没有 schema_version，但包含 1.0 遗留电源字段；"
                "请按当前模板重新创建配置（写入版本 1.2，"
                f"问题字段: {name_path}）"
            ),
            saveable=False,
        )

        for unknown_version in ("abc", "1.x", 12):
            with self.subTest(unknown_version=unknown_version):
                unknown = _flat_config()
                unknown["schema_version"] = unknown_version
                self._assert_classification(
                    unknown,
                    status=ConfigurationVersionStatus.UNKNOWN,
                    code="configuration.version.unknown",
                    path="schema_version",
                    message=(
                        f"配置版本 {unknown_version!r} 不能由当前程序保存；"
                        "当前写入版本是 1.2"
                    ),
                    saveable=False,
                )

        for newer_version in ("1.3", "2.0", "1.2.0"):
            with self.subTest(newer_version=newer_version):
                newer = _flat_config()
                newer["schema_version"] = newer_version
                self._assert_classification(
                    newer,
                    status=ConfigurationVersionStatus.NEWER,
                    code="configuration.version.newer",
                    path="schema_version",
                    message=(
                        f"配置由更新版本写入（{newer_version}），请升级程序；"
                        "当前支持 1.2"
                    ),
                    saveable=False,
                )

    def test_formal_section_takes_precedence_over_legacy_fields(self):
        document = _flat_config()
        document.pop("schema_version")
        document["test_plan"] = None
        document["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH1"][
            "role"
        ] = "gate"
        self._assert_classification(
            document,
            status=ConfigurationVersionStatus.MISSING_LEGACY_DOCUMENT,
            code="configuration.version.missing_legacy_document",
            path="schema_version",
            message=(
                "配置缺少 schema_version，但包含正式运行段，无法判定为旧文档；"
                "请按当前模板重新创建配置（写入版本 1.2）"
            ),
            saveable=False,
        )

    def test_none_and_non_mapping_documents_follow_missing_version_rules(self):
        for document in (None, ["not", "a", "mapping"]):
            with self.subTest(document=document):
                self._assert_classification(
                    document,
                    status=ConfigurationVersionStatus.MISSING_NEW_DRAFT,
                    code="configuration.version.missing_new_draft",
                    path="schema_version",
                    message="配置缺少 schema_version（新草稿）；保存时写入 1.2",
                    saveable=True,
                )

        explicit_none = _flat_config()
        explicit_none["schema_version"] = None
        self._assert_classification(
            explicit_none,
            status=ConfigurationVersionStatus.MISSING_NEW_DRAFT,
            code="configuration.version.missing_new_draft",
            path="schema_version",
            message="配置缺少 schema_version（新草稿）；保存时写入 1.2",
            saveable=True,
        )
        explicit_none["run_mapping"] = {}
        self._assert_classification(
            explicit_none,
            status=ConfigurationVersionStatus.MISSING_LEGACY_DOCUMENT,
            code="configuration.version.missing_legacy_document",
            path="schema_version",
            message=(
                "配置缺少 schema_version，但包含正式运行段，无法判定为旧文档；"
                "请按当前模板重新创建配置（写入版本 1.2）"
            ),
            saveable=False,
        )

    def test_classification_result_is_frozen_and_exported(self):
        import application.configuration_authoring as authoring_module

        self.assertIn("classify_configuration_version", authoring_module.__all__)
        self.assertIn("ConfigurationVersionStatus", authoring_module.__all__)
        self.assertIn(
            "ConfigurationVersionClassification", authoring_module.__all__
        )
        result = classify_configuration_version(_flat_config())
        with self.assertRaises(FrozenInstanceError):
            result.status = ConfigurationVersionStatus.UNKNOWN

    def test_save_gate_and_block_reason_agree_with_classification(self):
        service = ConfigurationAuthoringService()
        documents = []
        current = _flat_config()
        current["schema_version"] = "1.2"
        documents.append(current)
        documents.append(_flat_config())
        retired = _flat_config()
        retired["schema_version"] = "1.0"
        documents.append(retired)
        missing_new_draft = _flat_config()
        missing_new_draft.pop("schema_version")
        documents.append(missing_new_draft)
        missing_formal = _flat_config()
        missing_formal.pop("schema_version")
        missing_formal["test_plan"] = {}
        documents.append(missing_formal)
        legacy_field = _flat_config()
        legacy_field.pop("schema_version")
        legacy_field["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH1"][
            "role"
        ] = "gate"
        documents.append(legacy_field)
        unknown = _flat_config()
        unknown["schema_version"] = "abc"
        documents.append(unknown)
        newer = _flat_config()
        newer["schema_version"] = "1.3"
        documents.append(newer)

        for document in documents:
            with self.subTest(version=document.get("schema_version")):
                classification = classify_configuration_version(document)
                editable = ConfigurationEditingDocument.from_mapping(document)
                block_reason = service.save_block_reason(editable)
                if classification.saveable:
                    self.assertIsNone(block_reason)
                    authored = service.author_document(editable)
                    self.assertEqual(
                        authored["schema_version"], OFFICIAL_SCHEMA_VERSION
                    )
                else:
                    self.assertEqual(block_reason, classification.message)
                    with self.assertRaises(
                        ConfigurationAuthoringError
                    ) as caught:
                        service.author_document(editable)
                    self.assertEqual(str(caught.exception), classification.message)
                    self.assertEqual(caught.exception.path, classification.path)

    def test_versionless_document_with_formal_sections_fails_at_schema_version(self):
        for section in ("test_plan", "run_mapping"):
            for value in ({}, None):
                with self.subTest(section=section, value=value):
                    document = _flat_config()
                    document.pop("schema_version")
                    document[section] = value
                    with self.assertRaises(
                        ConfigurationAuthoringError
                    ) as caught:
                        author_official_configuration(document)
                    self.assertEqual(caught.exception.path, "schema_version")
                    self.assertEqual(
                        caught.exception.path,
                        classify_configuration_version(document).path,
                    )
                    self.assertEqual(
                        str(caught.exception),
                        classify_configuration_version(document).message,
                    )

    def test_versionless_clean_draft_still_authors_as_current_version(self):
        flat = _flat_config()
        flat.pop("schema_version")
        classification = classify_configuration_version(flat)
        self.assertEqual(
            classification.status,
            ConfigurationVersionStatus.MISSING_NEW_DRAFT,
        )
        self.assertTrue(classification.saveable)

        authored = author_official_configuration(flat)
        self.assertEqual(authored["schema_version"], OFFICIAL_SCHEMA_VERSION)

        draft = ConfigurationDraft.from_document(
            flat, bindings=_bindings_for(flat)
        ).draft
        by_draft = ConfigurationAuthoringService().author(draft)
        self.assertEqual(by_draft["schema_version"], OFFICIAL_SCHEMA_VERSION)
        self.assertEqual(by_draft["test_plan"]["schema_version"], "1.2")
        self.assertEqual(by_draft["run_mapping"]["schema_version"], "1.2")

    def test_versionless_legacy_power_fields_fail_with_specific_paths(self):
        role_document = _flat_config()
        role_document.pop("schema_version")
        role_document["instruments"]["power_supplies"]["DP8B1519"]["channels"][
            "CH1"
        ]["role"] = "gate"
        with self.assertRaises(ConfigurationAuthoringError) as role_failure:
            author_official_configuration(role_document)
        self.assertEqual(
            role_failure.exception.path,
            "instruments.power_supplies.DP8B1519.channels.CH1.role",
        )

        name_document = _flat_config()
        name_document.pop("schema_version")
        entry = name_document["power_supply_assignment"]["dut_amplifier"][
            "supplies"
        ]["carrier"]
        entry.pop("supply_id")
        entry["name"] = "DP8B1519"
        with self.assertRaises(ConfigurationAuthoringError) as name_failure:
            author_official_configuration(name_document)
        self.assertEqual(
            name_failure.exception.path,
            "power_supply_assignment.dut_amplifier.supplies.carrier.name",
        )

    def test_classification_entry_is_unique_in_domain_and_application(self):
        definitions = []
        for package in ("domain", "application"):
            for path in sorted((ROOT / package).rglob("*.py")):
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if node.name == "classify_configuration_version":
                            definitions.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(
            definitions, ["application/configuration_authoring.py"]
        )

        presentation_definitions = []
        for path in sorted((ROOT / "presentation").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name == "classify_configuration_version":
                        presentation_definitions.append(
                            path.relative_to(ROOT).as_posix()
                        )
        self.assertEqual(presentation_definitions, [])


class GoldenConfigurationTests(unittest.TestCase):
    """1.2 正式文档基线：整个输出逐字节比较。

    输入以 1.1 规范编辑段为主（用户顺序、间隔、漏极与通道参数），另含一条 1.2 多段
    计划样例；期望值经步骤 2 / 步骤 5.4 评审后一次性生成，见
    ``tests/fixtures/configuration_authoring/README.md``。它冻结正式段的字段名、键序与
    透传行为：1.1 的标量扫描被重写成单段 ``power_scan_plans``，1.2 的多段列表保持
    原有顺序，旧标量不再出现在编辑段或正式段；1.0 输入的拒绝由本模块的版本门禁测试
    单独覆盖。
    """

    def test_authoring_reproduces_the_current_document(self):
        fixture = json.loads(GOLDEN_FIXTURE.read_text(encoding="utf-8"))

        self.assertTrue(fixture["cases"], "编写基线不能为空")
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                self.assertEqual(
                    author_official_configuration(case["input"]), case["expected"]
                )

    def test_fixture_records_the_contract_it_came_from(self):
        fixture = json.loads(GOLDEN_FIXTURE.read_text(encoding="utf-8"))

        self.assertIn("1.2", fixture["source"])
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                output = json.dumps(case["expected"], ensure_ascii=False)
                self.assertNotIn('"power_roles"', output)
                self.assertNotIn('"power_channels"', output)
                self.assertNotIn('"dut_power_channels"', output)


class PresentationFormalValidationBoundaryTests(unittest.TestCase):
    """页面只展示应用边界给出的正式校验结果，不自己导入 domain 正式模型。"""

    def test_form_state_delegates_formal_validation_to_the_application_service(self):
        source_path = ROOT / "presentation" / "qt" / "config_form_state.py"
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported_names = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }

        self.assertFalse(
            imported_names
            & {
                "RunConfiguration",
                "RunResourceMapping",
                "TestPlan",
                "validate_run_configuration",
                "validate_hardware_connections",
            },
            "页面不得绕过应用边界做正式运行校验",
        )
        self.assertIn("validate_document", source)


class RemovedCompatibilityShellTests(unittest.TestCase):
    """旧转发壳（``presentation.qt.configuration_authoring``）已随步骤 13 删除。"""

    def test_forwarding_shell_file_is_gone(self):
        shell = ROOT / "presentation" / "qt" / "configuration_authoring.py"

        self.assertFalse(shell.exists(), "兼容转发壳不得重新出现")
        self.assertFalse(
            hasattr(__import__("presentation.qt", fromlist=["qt"]), "configuration_authoring"),
            "旧模块不得通过包属性重新暴露",
        )


class AuthoringDocumentValidationTests(unittest.TestCase):
    """上电计划、漏极与分配引用由 domain 判定，应用边界只转成结构化问题。"""

    def _document_with(self, mutate) -> dict:
        flat = _flat_config()
        mutate(flat)
        return flat

    @staticmethod
    def _plan_document() -> dict:
        flat = _flat_config()
        flat["dut_config"]["drain_channel"] = {
            "supply_id": "DP8B1519",
            "channel": "CH2",
        }
        flat["power_supply_assignment"]["dut_amplifier"]["power_plan"] = {
            "power_sequence": [
                {"supply_id": "DP8B1519", "channel": "CH1"},
                {"supply_id": "DP8B1519", "channel": "CH2"},
            ],
            "inter_channel_delay_s": 2.0,
        }
        flat["power_supply_assignment"]["driver_amplifier"]["power_plan"] = {
            "power_sequence": [],
            "inter_channel_delay_s": 0.0,
        }
        return flat

    def test_role_free_channels_are_accepted_by_the_editing_check(self):
        """步骤 5 起通道角色不再是草稿字段：编辑文档没有 role 时不再报角色缺失。"""

        def clear_roles(flat):
            channels = flat["instruments"]["power_supplies"]["DP8B1519"]["channels"]
            for channel in channels.values():
                channel.pop("role", None)

        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(self._document_with(clear_roles))
        )

        self.assertTrue(result.valid, result.messages())
        self.assertNotIn(
            "configuration.power_plan",
            {issue.code for issue in result.errors},
        )

    def test_power_plan_and_drain_are_accepted(self):
        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(self._plan_document())
        )
        self.assertTrue(result.valid, result.messages())

    def test_plan_is_independent_of_legacy_supplies(self):
        document = self._plan_document()
        document["dut_config"]["drain_channel"] = {
            "supply_id": "DP8B1519",
            "channel": "CH1",
        }
        document["power_supply_assignment"]["dut_amplifier"]["power_plan"][
            "power_sequence"
        ] = [{"supply_id": "DP8B1519", "channel": "CH1"}]
        # 旧编辑段的固定分配表与计划不再需要相等。
        document["power_supply_assignment"]["dut_amplifier"]["supplies"] = {
            "carrier": {"supply_id": "DP8B1519", "channel": ["CH1", "CH2"]}
        }

        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(document)
        )

        self.assertTrue(result.valid, result.messages())

    def test_plan_route_must_reference_a_configured_channel(self):
        document = self._plan_document()
        document["power_supply_assignment"]["dut_amplifier"]["power_plan"][
            "power_sequence"
        ] = [
            {"supply_id": "DP8B1519", "channel": "CH1"},
            {"supply_id": "DP8B1519", "channel": "CH99"},
        ]

        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(document)
        )

        self.assertTrue(
            any("CH99" in issue.message for issue in result.errors),
            [issue.message for issue in result.errors],
        )

    def test_plan_must_declare_both_keys(self):
        for key in ("power_sequence", "inter_channel_delay_s"):
            with self.subTest(key=key):
                document = self._plan_document()
                document["power_supply_assignment"]["dut_amplifier"]["power_plan"].pop(key)

                result = ConfigurationAuthoringService().validate_document(
                    ConfigurationEditingDocument.from_mapping(document)
                )

                self.assertIn(
                    f"power_supply_assignment.dut_amplifier.power_plan.{key}",
                    {issue.path for issue in result.errors},
                )
                self.assertIn(
                    "configuration.power_plan", {issue.code for issue in result.errors}
                )

    def test_plan_rejects_duplicate_physical_routes(self):
        document = self._plan_document()
        duplicate = {"supply_id": "DP8B1519", "channel": "CH1"}
        document["power_supply_assignment"]["dut_amplifier"]["power_plan"][
            "power_sequence"
        ] = [duplicate, duplicate]

        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(document)
        )

        self.assertTrue(
            any("不能重复" in issue.message for issue in result.errors),
            [issue.message for issue in result.errors],
        )
        self.assertIn(
            "power_supply_assignment.dut_amplifier.power_plan.power_sequence",
            {issue.path for issue in result.errors},
        )

    def test_plan_rejects_out_of_range_delay(self):
        document = self._plan_document()
        document["power_supply_assignment"]["dut_amplifier"]["power_plan"][
            "inter_channel_delay_s"
        ] = 61

        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(document)
        )

        self.assertIn(
            "power_supply_assignment.dut_amplifier.power_plan.inter_channel_delay_s",
            {issue.path for issue in result.errors},
        )

    def test_drain_must_be_a_dut_channel_in_the_power_sequence(self):
        document = self._plan_document()
        document["dut_config"]["drain_channel"] = {
            "supply_id": "DP8B1519",
            "channel": "CH99",
        }
        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(document)
        )
        self.assertTrue(
            any(
                issue.path == "dut_config.drain_channel" and "上电顺序" in issue.message
                for issue in result.errors
            ),
            [f"{issue.path}: {issue.message}" for issue in result.errors],
        )

        document = self._plan_document()
        document["power_supply_assignment"]["dut_amplifier"]["power_plan"][
            "power_sequence"
        ] = [{"supply_id": "DP8B1519", "channel": "CH1"}]
        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(document)
        )
        self.assertTrue(
            any(
                issue.path == "dut_config.drain_channel"
                and "上电顺序" in issue.message
                for issue in result.errors
            ),
            [f"{issue.path}: {issue.message}" for issue in result.errors],
        )

    def test_cross_group_plan_routes_are_rejected(self):
        document = self._plan_document()
        document["driver_mode"] = {"enabled": True}
        document["instruments"]["power_supplies"]["DP8B0885"] = _second_supply()
        document["power_supply_assignment"]["driver_amplifier"] = {
            "power_supply_count": 1,
            "supplies": {"main": {"supply_id": "DP8B0885", "channel": ["CH1"]}},
            "power_plan": {
                "power_sequence": [{"supply_id": "DP8B1519", "channel": "CH1"}],
                "inter_channel_delay_s": 0.0,
            },
        }

        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(document)
        )

        self.assertTrue(
            any("不能同时用于 DUT 与驱动功放" in issue.message for issue in result.errors),
            [issue.message for issue in result.errors],
        )

    def test_empty_dut_plan_is_reported_by_run_validation(self):
        document = self._plan_document()
        document["dut_config"].pop("drain_channel", None)
        document["power_supply_assignment"]["dut_amplifier"]["power_plan"] = {
            "power_sequence": [],
            "inter_channel_delay_s": 0.0,
        }

        result = ConfigurationAuthoringService().validate_document(
            ConfigurationEditingDocument.from_mapping(document)
        )

        self.assertIn(
            "run_mapping.dut_power_plan.power_sequence",
            {issue.path for issue in result.errors},
        )
        self.assertIn(
            "configuration.run_validation",
            {issue.code for issue in result.errors},
        )



if __name__ == "__main__":
    unittest.main()
