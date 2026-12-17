"""电源卡片纯数据模型（``presentation.qt.power_card_model``）的直接用例。

B1 把通道数据、卡片数据、通道角色与尺寸常量从 ``power_card`` 控件模块迁到只依赖
纯 Python 的模型模块；本文件直接测试这些入口，并在子进程里确认导入模型不会连带
加载 Qt Widgets 或控件模块（Quick 消费者因此可以脱离 Widgets 闭包）。

```powershell
& $python -m unittest tests.ui.test_power_card_model -v
```
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

from application.dto.amplifier_inputs import (
    DEFAULT_POWER_ON_DELAY_S,
    MAX_INTER_CHANNEL_DELAY_S,
)
from presentation.qt.power_card_model import (
    CHANNEL_MODE_LABELS,
    CHANNEL_MODES,
    CHANNEL_NAMES,
    POWER_CARD_HEIGHT,
    POWER_CARD_RADIUS,
    POWER_CARD_WIDTH,
    PROTECTION_KINDS,
    PowerChannelData,
    PowerSupplyCardData,
    VALUE_DECIMALS,
    VALUE_KINDS,
    VALUE_LIMITS,
)

ROOT = Path(__file__).resolve().parents[2]

# 子进程探针：只导入模型，回传被连带加载的禁止模块名。
_IMPORT_PROBE = textwrap.dedent(
    """
    import sys

    sys.path.insert(0, sys.argv[1])
    import presentation.qt.power_card_model  # noqa: F401

    forbidden = [
        name
        for name in (
            "PySide6.QtWidgets",
            "presentation.qt.power_card_paint",
            "presentation.qt.power_configuration_host",
        )
        if name in sys.modules
    ]
    qt_binding = sorted(name for name in sys.modules if name.startswith("PySide6"))
    print(";".join(forbidden))
    print("|".join(qt_binding))
    """
)


def _card(
    *,
    code: str = "DP8B1519",
    ch1: PowerChannelData | None = None,
    ch2: PowerChannelData | None = None,
    **fields: object,
) -> PowerSupplyCardData:
    return PowerSupplyCardData(
        code=code,
        channels=(
            ch1 if ch1 is not None else PowerChannelData("CH1"),
            ch2 if ch2 is not None else PowerChannelData("CH2"),
        ),
        **fields,
    )


class ConstantTests(unittest.TestCase):
    """通道角色、尺寸与工作值常量只有这一份定义。"""

    def test_channel_constants_match_the_card_face(self):
        self.assertEqual(CHANNEL_NAMES, ("CH1", "CH2"))
        self.assertEqual(CHANNEL_MODES, ("off", "dut", "driver"))
        self.assertEqual(
            CHANNEL_MODE_LABELS,
            {"off": "OFF", "driver": "Driver", "dut": "DUT"},
        )
        self.assertEqual(VALUE_KINDS, ("voltage", "current"))
        self.assertEqual(PROTECTION_KINDS, ("voltage", "current"))

    def test_card_geometry_constants_stay_pure_numbers(self):
        self.assertEqual(POWER_CARD_WIDTH, 440)
        self.assertEqual(POWER_CARD_HEIGHT, 186)
        self.assertEqual(POWER_CARD_RADIUS, 12.0)
        for value in (POWER_CARD_WIDTH, POWER_CARD_HEIGHT, POWER_CARD_RADIUS):
            self.assertNotIsInstance(value, bool)
            self.assertIsInstance(value, (int, float))

    def test_a5_value_range_constants_keep_their_contract(self):
        self.assertEqual(VALUE_LIMITS, {"voltage": (0.0, 50.0), "current": (0.0, 10.0)})
        self.assertEqual(VALUE_DECIMALS, 2)


class ChannelDataTests(unittest.TestCase):
    """通道快照：角色与开关只有一份真值，非法值在构造期失败。"""

    def test_defaults_describe_an_enabled_driver_channel(self):
        channel = PowerChannelData("CH1")

        self.assertEqual(channel.mode, "driver")
        self.assertTrue(channel.enabled)
        self.assertEqual(channel.voltage_set, 0.0)
        self.assertEqual(channel.current_set, 0.0)
        self.assertFalse(channel.voltage_protection_enabled)
        self.assertFalse(channel.current_protection_enabled)
        self.assertFalse(channel.efficiency_calibration_enabled)
        self.assertEqual(channel.power_delay_s, DEFAULT_POWER_ON_DELAY_S)

    def test_disabled_and_off_states_are_the_same_truth(self):
        self.assertEqual(PowerChannelData("CH1", enabled=False).mode, "off")
        self.assertFalse(PowerChannelData("CH1", enabled=False).enabled)
        self.assertEqual(PowerChannelData("CH1", mode="off").mode, "off")
        self.assertFalse(PowerChannelData("CH1", mode="off").enabled)
        self.assertEqual(PowerChannelData("CH2", mode="dut").mode, "dut")

    def test_unknown_channel_or_role_is_rejected(self):
        with self.assertRaises(ValueError):
            PowerChannelData("CH3")
        with self.assertRaises(ValueError):
            PowerChannelData("CH1", mode="standby")

    def test_flags_must_be_bools(self):
        for field in (
            "enabled",
            "voltage_protection_enabled",
            "current_protection_enabled",
            "efficiency_calibration_enabled",
        ):
            with self.subTest(field=field):
                with self.assertRaises(TypeError):
                    PowerChannelData("CH1", **{field: 1})

    def test_values_are_finite_and_non_negative(self):
        with self.assertRaises(TypeError):
            PowerChannelData("CH1", voltage_set=True)
        with self.assertRaises(TypeError):
            PowerChannelData("CH1", voltage_set="12")
        with self.assertRaises(ValueError):
            PowerChannelData("CH1", current_set=-0.1)
        with self.assertRaises(ValueError):
            PowerChannelData("CH1", current_set=float("nan"))

    def test_power_order_must_fit_the_plan(self):
        channel = PowerChannelData("CH1", power_order=2, power_order_count=2)
        self.assertEqual(channel.power_order, 2)
        for count in (-1, 1.5, True):
            with self.subTest(count=count):
                with self.assertRaises(ValueError):
                    PowerChannelData("CH1", power_order_count=count)
        with self.assertRaises(ValueError):
            PowerChannelData("CH1", power_order=0, power_order_count=2)
        with self.assertRaises(ValueError):
            PowerChannelData("CH1", power_order=3, power_order_count=2)

    def test_power_delay_is_capped_by_the_plan_limit(self):
        channel = PowerChannelData("CH1", power_delay_s=MAX_INTER_CHANNEL_DELAY_S)
        self.assertEqual(channel.power_delay_s, float(MAX_INTER_CHANNEL_DELAY_S))
        with self.assertRaises(ValueError):
            PowerChannelData("CH1", power_delay_s=MAX_INTER_CHANNEL_DELAY_S + 0.1)

    def test_protection_lookup_rejects_unknown_kinds(self):
        channel = PowerChannelData("CH1", voltage_protection_enabled=True)

        self.assertTrue(channel.protection_enabled("voltage"))
        self.assertFalse(channel.protection_enabled("current"))
        with self.assertRaises(KeyError):
            channel.protection_enabled("power")

    def test_snapshot_updates_return_new_objects(self):
        channel = PowerChannelData("CH1")
        marked = channel.with_mode("dut")

        self.assertEqual(marked.mode, "dut")
        self.assertEqual(channel.mode, "driver")
        self.assertEqual(channel.with_protection("current", True).current_protection_enabled, True)
        self.assertEqual(channel.with_protection("current", True).voltage_protection_enabled, False)
        self.assertEqual(channel.with_value("voltage", 5.5).voltage_set, 5.5)
        self.assertEqual(channel.with_value("voltage", 5.5).current_set, 0.0)
        self.assertTrue(channel.with_efficiency_calibration(True).efficiency_calibration_enabled)
        ordered = PowerChannelData("CH1", power_order_count=2)
        self.assertEqual(ordered.with_power_order(1).power_order, 1)
        self.assertEqual(channel.with_power_delay(3.0).power_delay_s, 3.0)
        role = channel.with_power_role(2, 3, 1.5)
        self.assertEqual((role.power_order, role.power_order_count, role.power_delay_s), (2, 3, 1.5))

    def test_snapshot_updates_keep_validating(self):
        channel = PowerChannelData("CH1")

        with self.assertRaises(KeyError):
            channel.with_value("power", 1.0)
        with self.assertRaises(TypeError):
            channel.with_protection("voltage", 1)
        with self.assertRaises(TypeError):
            channel.with_efficiency_calibration("yes")
        with self.assertRaises(ValueError):
            channel.with_mode("standby")
        with self.assertRaises(ValueError):
            channel.with_power_delay(-1.0)


class CardDataTests(unittest.TestCase):
    """一张卡片固定两个通道，构造时按 CH1/CH2 规整成左右顺序。"""

    def test_channels_are_normalized_to_the_card_order(self):
        card = _card(ch1=PowerChannelData("CH2"), ch2=PowerChannelData("CH1"))

        self.assertEqual([item.channel for item in card.channels], list(CHANNEL_NAMES))
        self.assertEqual(card.channel("CH1").channel, "CH1")

    def test_card_requires_exactly_one_of_each_channel(self):
        for channels in (
            (PowerChannelData("CH1"),),
            (PowerChannelData("CH1"), PowerChannelData("CH1")),
            (PowerChannelData("CH1"), PowerChannelData("CH2"), PowerChannelData("CH2")),
        ):
            with self.subTest(count=len(channels)):
                with self.assertRaises(ValueError):
                    PowerSupplyCardData(code="DP8B1519", channels=channels)
        with self.assertRaises(TypeError):
            PowerSupplyCardData(
                code="DP8B1519",
                channels=(PowerChannelData("CH1"), "CH2"),
            )

    def test_code_and_identity_details_are_stripped(self):
        card = _card(code="  DP8B1519  ", model="", full_code=None)

        self.assertEqual(card.code, "DP8B1519")
        self.assertIsNone(card.model)
        self.assertIsNone(card.full_code)
        with self.assertRaises(TypeError):
            _card(code=1)
        with self.assertRaises(TypeError):
            _card(model=2)

    def test_channel_lookup_rejects_unknown_names(self):
        card = _card()

        with self.assertRaises(KeyError):
            card.channel("CH3")

    def test_channel_updates_preserve_the_other_channel(self):
        card = _card(ch1=PowerChannelData("CH1", voltage_set=1.0))
        updated = card.with_channel_mode("CH2", "dut")

        self.assertEqual(updated.channel("CH2").mode, "dut")
        self.assertEqual(updated.channel("CH1").voltage_set, 1.0)
        self.assertEqual(card.channel("CH2").mode, "driver")
        with self.assertRaises(ValueError):
            card.with_channel_mode("CH2", "standby")
        with self.assertRaises(KeyError):
            card.with_channel_mode("CH3", "dut")

    def test_channel_power_value_and_protection_updates(self):
        card = _card()
        powered = card.with_channel_power("CH1", 1, 2, 2.5)
        self.assertEqual(powered.channel("CH1").power_order, 1)
        self.assertEqual(powered.channel("CH1").power_delay_s, 2.5)
        with self.assertRaises(ValueError):
            card.with_channel_power("CH1", 3, 2, 2.0)

        valued = card.with_channel_value("CH2", "current", 4.0)
        self.assertEqual(valued.channel("CH2").current_set, 4.0)
        self.assertEqual(valued.channel("CH1").current_set, 0.0)

        protected = card.with_channel_protection("CH1", "voltage", True)
        self.assertTrue(protected.channel_protection("CH1", "voltage"))
        self.assertFalse(protected.channel_protection("CH2", "voltage"))
        with self.assertRaises(TypeError):
            card.with_channel_protection("CH1", "voltage", 1)

    def test_channel_efficiency_calibration_updates(self):
        card = _card()
        marked = card.with_channel_efficiency_calibration("CH2", True)

        self.assertTrue(marked.channel_efficiency_calibration("CH2"))
        self.assertFalse(marked.channel_efficiency_calibration("CH1"))
        with self.assertRaises(TypeError):
            card.with_channel_efficiency_calibration("CH1", 1)


class QtFreeImportTests(unittest.TestCase):
    """模型是 Qt-free 表现层模块：导入它不得拉进 Qt Widgets 或控件模块。"""

    def test_model_import_does_not_load_qt_widgets_or_the_control_module(self):
        completed = subprocess.run(
            [sys.executable, "-c", _IMPORT_PROBE, str(ROOT)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            f"子进程导入失败：{completed.stderr.strip()}",
        )
        forbidden, qt_binding = completed.stdout.splitlines()[:2]
        self.assertEqual(
            forbidden,
            "",
            "导入 power_card_model 连带加载了禁止模块: " + forbidden,
        )
        self.assertEqual(
            qt_binding,
            "",
            "模型模块必须是纯 Python，不得导入任何 PySide6 模块: " + qt_binding,
        )


if __name__ == "__main__":
    unittest.main()
