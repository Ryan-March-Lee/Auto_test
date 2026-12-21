"""发现共享内核模型直接测试：扫描模式、设备排序、标签、卡片辅助与网段解析。

``discovery_model`` 是 Widgets 面板与 QML 会话共用的结果投影（计划步骤 C1）。这里直接
对模块设门禁：它不导入 Qt/面板宿主，两端导入的是同一批对象（不是第二份实现），
并且排序、标签、状态文案与网段推导的输出与搬移前一致。
"""

import os
import subprocess
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from application.ports.device_discovery import (  # noqa: E402
    SCAN_MODE_NETWORK,
    SCAN_MODE_SIMULATED,
)
from domain.instruments.models import canonical_role  # noqa: E402

MODEL_NAMES = (
    "MODEL_SUPPORT_TEXT",
    "ROLE_LABELS",
    "SCAN_MODE_CHOICES",
    "card_display_order_key",
    "card_heading",
    "card_model",
    "card_status_text",
    "card_tooltip",
    "device_applicable",
    "device_heading",
    "device_registrable",
    "model_support_text",
    "order_devices_for_cards",
    "role_label",
    "subnet_from_address",
)


def _model():
    from presentation.qt import discovery_model

    return discovery_model


def _identity(model="", full_code="", key=""):
    return types.SimpleNamespace(model=model, full_code=full_code, device_key=key)


def _device(
    *,
    model="",
    full_code="",
    label=None,
    role=None,
    registered=True,
    identified=True,
    ip="192.168.1.10",
    port=5025,
):
    """与 ``DiscoveredDevice`` 同样口径的最小设备替身（只用共享模型读到的属性）。"""
    identity = _identity(model, full_code, f"vendor:{full_code}") if identified else None
    return types.SimpleNamespace(
        ip=ip,
        port=port,
        identity=identity,
        registered=registered,
        known_role=role,
        label=label,
        display_name=label or model or "未知设备",
        is_unidentified=identity is None,
        is_known=registered,
        has_identity=identity is not None,
        has_role=canonical_role(role) is not None,
    )


class DiscoveryModelImportTests(unittest.TestCase):
    """共享模型必须是纯 Python 表现层模块：没有 Qt，也没有面板宿主。"""

    def test_module_imports_without_qt_or_panel(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.discovery_model; "
                "print(sorted(m for m in sys.modules if m.startswith('PySide6')));"
                "print('instrument_discovery_module=' + str(any(m.endswith('discovery_panel') for m in sys.modules)));",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["[]", "instrument_discovery_module=False"])

    def test_public_surface_lists_every_shared_name(self):
        model = _model()
        self.assertEqual([name for name in MODEL_NAMES if name not in model.__all__], [])
        self.assertEqual([name for name in model.__all__ if name.startswith("_")], [])

    def test_quick_session_uses_the_same_shared_objects(self):
        model = _model()
        from presentation.qt.quick import discovery as quick_discovery
        from presentation.qt.quick import discovery_session

        self.assertIs(discovery_session.card_model, model.card_model)
        self.assertIs(discovery_session.subnet_from_address, model.subnet_from_address)
        self.assertIs(quick_discovery.SCAN_MODE_CHOICES, model.SCAN_MODE_CHOICES)
        self.assertEqual(model.role_label.__module__, "presentation.qt.discovery_model")


class DiscoveryModelModeTests(unittest.TestCase):
    def test_scan_mode_choices_keep_the_baseline_order(self):
        model = _model()
        self.assertEqual(
            list(model.SCAN_MODE_CHOICES),
            [
                (SCAN_MODE_SIMULATED, "模拟设备（离线演示）"),
                (SCAN_MODE_NETWORK, "真实网络扫描"),
            ],
        )

    def test_role_labels_are_the_display_words_only(self):
        model = _model()
        self.assertEqual(
            model.ROLE_LABELS,
            {"signal_generator": "信号发生器", "spectrum_analyzer": "频谱分析仪",
             "power_supply": "电源"},
        )

    def test_role_label_maps_known_roles_and_blank_for_others(self):
        model = _model()
        self.assertEqual(model.role_label("signal_generator"), "信号发生器")
        self.assertEqual(model.role_label("spectrum_analyzer"), "频谱分析仪")
        self.assertEqual(model.role_label("power_supply"), "电源")
        for value in (None, "", "unknown", "PS3", "Power_Supply"):
            with self.subTest(value=value):
                self.assertEqual(model.role_label(value), "")


class DiscoveryModelOrderTests(unittest.TestCase):
    """卡片顺序：信号源第一、频谱仪在已登记仪器最后、未登记最后，组内保持扫描顺序。"""

    def test_order_puts_signal_first_spectrum_last_and_unregistered_after(self):
        model = _model()
        devices = [
            _device(model="4082F", full_code="QZNI000866", role="spectrum_analyzer", ip="192.168.1.4"),
            _device(model="DP832A", full_code="DP8B214901519", label="DP8B1519",
                    role="power_supply", ip="192.168.1.6"),
            _device(model="SMW200A", full_code="105462", label="5462",
                    role="signal_generator", ip="192.168.1.2"),
            _device(model="DP832A", full_code="DP8B174400885", label="DP8B0885",
                    role="power_supply", ip="192.168.1.5"),
            _device(model="N9020A", full_code="MY51210133", registered=False, ip="192.168.1.9"),
        ]
        ordered = model.order_devices_for_cards(devices)
        self.assertEqual([device.ip for device in ordered],
                         ["192.168.1.2", "192.168.1.6", "192.168.1.5", "192.168.1.4", "192.168.1.9"])
        self.assertEqual(ordered, model.order_devices_for_cards(devices))

    def test_ordering_is_stable_inside_a_group(self):
        model = _model()
        supplies = [
            _device(model="DP832A", full_code=f"DP8B2149015{index}", role="power_supply",
                    ip=f"192.168.1.{10 + index}")
            for index in range(3)
        ]
        self.assertEqual(model.order_devices_for_cards(supplies), supplies)

    def test_display_order_key_groups(self):
        model = _model()
        self.assertEqual(model.card_display_order_key(
            _device(model="SMW200A", role="signal_generator")), 0)
        self.assertEqual(model.card_display_order_key(
            _device(model="DP832A", role="power_supply")), 1)
        # 已登记但没有角色的旧条目也落在中间一组，不会排到频谱仪之后。
        self.assertEqual(model.card_display_order_key(_device(model="X")), 1)
        self.assertEqual(model.card_display_order_key(
            _device(model="4082F", role="spectrum_analyzer")), 2)
        self.assertEqual(model.card_display_order_key(
            _device(model="N9020A", registered=False)), 3)
        self.assertEqual(model.card_display_order_key(
            _device(identified=False, registered=False)), 3)


class DiscoveryModelLabelTests(unittest.TestCase):
    """标签与卡片文案沿用设备表派生文本，界面不各自拼括号。"""

    def test_device_heading_formats(self):
        model = _model()
        self.assertEqual(
            model.device_heading(
                _device(model="DP832A", full_code="DP8B214901519", label="DP8B1519",
                        role="power_supply")),
            "DP832A（DP8B1519，电源）",
        )
        self.assertEqual(
            model.device_heading(
                _device(model="SMW200A", full_code="105462", label="5462",
                        role="signal_generator")),
            "SMW200A（5462，信号发生器）",
        )
        # 没有缩写码时只写型号（旧设备表），不凭空造短码。
        self.assertEqual(
            model.device_heading(_device(model="DP832A", full_code="DP8B214901519",
                                         role="power_supply")),
            "DP832A（电源）",
        )
        self.assertEqual(
            model.device_heading(_device(model="N9020A", full_code="MY1", registered=False)),
            "N9020A",
        )

    def test_card_heading_formats(self):
        model = _model()
        self.assertEqual(
            model.card_heading(_device(model="DP832A", full_code="DP8B214901519",
                                       label="DP8B1519", role="power_supply")),
            "DP832A（DP8B1519）",
        )
        # 还没有缩写设备码：标题用型号 + 完整设备码，两台同型号仍各有唯一标题。
        self.assertEqual(
            model.card_heading(_device(model="DP832A", full_code="DP8B214901519",
                                       role="power_supply")),
            "DP832A（DP8B214901519）",
        )
        self.assertEqual(
            model.card_heading(_device(model="N9020A", registered=False)), "N9020A")
        # 未登记、身份也读不出来（空型号）时退回兜底显示名。
        self.assertEqual(
            model.card_heading(_device(model="", registered=False, identified=False)),
            "未识别设备 #1")
        self.assertEqual(
            model.card_heading(_device(identified=False)),
            "未识别设备 #1")
        self.assertEqual(
            model.card_heading(_device(identified=False), visitor_index=3),
            "未识别设备 #3")
        self.assertEqual(
            model.card_heading(_device(identified=False), visitor_index=0),
            "未识别设备 #1")

    def test_card_model_and_status_text(self):
        model = _model()
        self.assertEqual(model.card_model(_device(model="SMW200A")), "SMW200A")
        self.assertEqual(model.card_model(_device(identified=False)), "")
        self.assertEqual(model.card_status_text(_device(identified=False)), "无法识别")
        self.assertEqual(
            model.card_status_text(_device(model="N9020A", registered=False)),
            "未登记 · 不能应用")
        self.assertEqual(
            model.card_status_text(_device(model="DP832A", registered=True)), "未分配角色 · 不能应用")
        self.assertEqual(
            model.card_status_text(_device(model="DP832A", role="power_supply")), "")

    def test_device_applicable_requires_identity_and_role(self):
        model = _model()
        self.assertTrue(model.device_applicable(
            _device(model="SMW200A", role="signal_generator")))
        self.assertTrue(model.device_applicable(
            _device(model="DP832A", role="power_supply")))
        self.assertFalse(model.device_applicable(
            _device(model="N9020A", registered=False)))
        self.assertFalse(model.device_applicable(_device(model="DP832A")))
        self.assertFalse(model.device_applicable(_device(identified=False, role="power_supply")))

    def test_device_registrable_depends_only_on_identity_registration_and_scan_source(self):
        model = _model()
        unregistered = _device(model="N9020A", registered=False)
        self.assertTrue(model.device_registrable(unregistered, simulated=False))
        self.assertFalse(model.device_registrable(unregistered, simulated=True))
        self.assertFalse(model.device_registrable(
            _device(model="N9020A", registered=False, identified=False), simulated=False))
        self.assertFalse(model.device_registrable(
            _device(model="N9020A", registered=True), simulated=False))
        # 资格不依赖 status/selectable/角色：缺角色仍是未登记可登记目标。
        self.assertFalse(model.device_applicable(unregistered))
        self.assertFalse(unregistered.is_known)

    def test_model_support_text_maps_exact_status_reason_pairs(self):
        model = _model()
        rows = (
            ("unsupported", "known_rule_rejection", "当前不支持"),
            ("undeclared", "rule_undeclared", "未声明"),
            ("undeclared", "identity_insufficient", "信息不足"),
            ("supported", "none", "型号规则已支持"),
        )
        for status, reason, expected in rows:
            with self.subTest(status=status, reason=reason):
                self.assertEqual(model.model_support_text(status, reason), expected)
                self.assertNotIn("可用", expected)
                self.assertNotIn("已连接", expected)
        self.assertEqual(model.model_support_text("", ""), "")
        self.assertEqual(model.model_support_text(None, None), "")


class DiscoveryModelSubnetTests(unittest.TestCase):
    def test_visa_address_becomes_a_24_bit_subnet(self):
        model = _model()
        self.assertEqual(
            model.subnet_from_address("TCPIP0::192.168.1.37::inst0::INSTR"),
            "192.168.1.0/24",
        )
        self.assertEqual(model.subnet_from_address("192.168.1.5"), "192.168.1.0/24")
        self.assertEqual(model.subnet_from_address("TCPIP0::10.0.5.7::5025::SOCKET"),
                         "10.0.5.0/24")

    def test_blank_or_broken_values_have_no_subnet(self):
        model = _model()
        for value in (None, "", "no address here", 42, "TCPIP0::inst0::INSTR",
                      "TCPIP0::192.168.1.999::INSTR"):
            with self.subTest(value=value):
                self.assertIsNone(model.subnet_from_address(value))


if __name__ == "__main__":
    unittest.main()
