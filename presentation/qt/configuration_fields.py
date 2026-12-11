"""测试配置字段描述与输入范围的单一来源。

本模块只保存与界面无关的数据：频率/DUT 参数标签、功率扫描计划的字段标签，以及
功率与步长的输入范围。Widgets 配置页、功率计划行控件和独立 QML 编辑会话都从这里
读取同一份取值，避免各写一遍后出现文案或边界不一致。

同一字段有两套措辞，各自对应不同用途，都不在这里之外重复：

- :data:`TEST_FIELDS` / :data:`SCAN_FIELDS` 是校验报错里的称呼（例如
  ``DUT 最大输入功率 (dBm) 需要输入有效数值``）。
- :data:`TEST_FIELD_LABELS` / :data:`SCAN_FIELD_LABELS` 是表单上实际显示的标签
  （例如 ``DUT最大输入功率 (dBm)``，DUT 与“最大”之间没有空格）。

两套措辞的差异是既有界面的一部分，纯抽取不改可见文字，因此各自保留原文。

本模块不依赖 Qt：字段描述和范围是业务输入契约的展示映射，不是控件实现。Widgets
的 ``NumericTextField`` 与 Quick 的 :class:`NumberField` 继续各自把范围适配成输入
体验，实际配置提交仍走现有表单服务。
"""

#: 频率与 DUT 参数区的字段标签；顺序就是表单显示顺序。
TEST_FIELDS = (
    ("freq_start", "起始频率 (GHz)"),
    ("freq_step", "步长 (GHz)"),
    ("freq_stop", "终止频率 (GHz)"),
    ("freq_extra", "增补 (GHz)"),
    ("max_input_power", "DUT 最大输入功率 (dBm)"),
    ("driver_gain", "驱动功放预估增益 (dB)"),
    ("driver_max_input_power", "驱放最大输入功率 (dBm)"),
)

#: DUT 功率扫描计划每一段的字段标签；顺序与行编辑器的输入顺序一致。
SCAN_FIELDS = (
    ("start_power", "起始功率 (dBm)"),
    ("step", "步长 (dB)"),
    ("stop_power", "终止功率 (dBm)"),
)

#: 表单上显示的频率/DUT 参数标签，与 :data:`TEST_FIELDS` 同键、同序。
TEST_FIELD_LABELS = (
    ("freq_start", "起始频率 (GHz)"),
    ("freq_step", "步长 (GHz)"),
    ("freq_stop", "终止频率 (GHz)"),
    ("freq_extra", "增补 (GHz)"),
    ("max_input_power", "DUT最大输入功率 (dBm)"),
    ("driver_gain", "驱动功放预估增益 (dB)"),
    ("driver_max_input_power", "驱放最大输入功率 (dBm)"),
)

#: 表单上显示的功率扫描计划标签，与 :data:`SCAN_FIELDS` 同键、同序。
SCAN_FIELD_LABELS = (
    ("start_power", "起始功率 (dBm)"),
    ("step", "步长 (dB)"),
    ("stop_power", "终止功率 (dBm)"),
)

#: DUT 输入功率扫描的输入范围（dBm）与步长范围（dB）。
#:
#: 功率计划行与配置页原有的单计划控件共用这一份取值，范围只改一处；控件只提供输入
#: 体验（钳制与显示精度），DUT 上限等业务上限仍由上层校验。
POWER_RANGE_DBM = (-50.0, 50.0)
POWER_STEP_RANGE_DB = (0.1, 5.0)


def form_field_labels() -> dict[str, str]:
    """表单一次读取的全部可见标签：频率/DUT 参数区与每个扫描计划行共用。"""
    return {**dict(TEST_FIELD_LABELS), **dict(SCAN_FIELD_LABELS)}

__all__ = [
    "POWER_RANGE_DBM",
    "POWER_STEP_RANGE_DB",
    "SCAN_FIELDS",
    "SCAN_FIELD_LABELS",
    "TEST_FIELDS",
    "TEST_FIELD_LABELS",
    "form_field_labels",
]
