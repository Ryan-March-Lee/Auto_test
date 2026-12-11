"""驱动映射失败诊断快照的纯构造逻辑。

本模块只回答一个问题：一次搜索失败的现场该记录成什么。输入是频点、目标、硬件可设
的功率边界、已经测得的探测轨迹、无进展时尝试过的候选与失败原因，输出是可以直接落盘
的文档，以及调用方能够自由修改的副本。它不打开仪器、不发布事件、不写文件，也不决定
何时保存——硬件动作、取消检查点、日志与 ``results/driver_mapping_diagnostics.json``
的落盘编排仍由 :class:`application.measurements.driver_mapping.DriverPowerMappingUseCase`
负责。

快照语义保持迁移前不变：

- 字段集合与顺序固定，``error`` 原样保存服务给出的失败说明，追加的
  ``stage_error`` / ``cleanup`` 由落盘方补在文档末尾；
- ``probes`` 按测量发生顺序逐行展开，``probe_index`` 从 1 开始，``used`` 如实反映
  命中分配，已分配的读数不会因为失败而回溯清空；
- ``candidate_source_powers_dbm`` 只在“无有效进展”时保留候选，测量上限失败时为空。

诊断快照不是正式测量结果：它不进入阶段结果仓储，只作为失败现场的可追溯记录。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from application.measurements.driver_mapping_search import DriverMappingProbe

__all__ = [
    "DriverMappingDiagnosticContext",
    "build_failure_snapshot",
    "copy_failure_snapshot",
]


@dataclass(frozen=True)
class DriverMappingDiagnosticContext:
    """一次驱动映射搜索失败的现场边界：身份、频点、目标与功率可设范围。

    这些量都在构造服务时确定，不随探测轨迹变化，因此与 ``probes`` 分开传入，避免
    快照构造重复读取服务字段。
    """

    measurement_type: str
    run_id: str
    frequency_ghz: float
    target_dbm: float
    source_power_min_dbm: float
    source_power_max_dbm: float
    driver_gain_estimate_db: float
    attenuator_db: float


def build_failure_snapshot(
    context: DriverMappingDiagnosticContext,
    *,
    probes: Sequence[DriverMappingProbe],
    candidates: Sequence[float],
    reason: str,
) -> dict[str, Any]:
    """按固定字段顺序构造失败现场文档，并对输入序列做防御性复制。

    ``probes`` 的每一行都是新字典，``candidates`` 也是新列表：调用方之后继续搜索或
    修改自己的集合，都不会改写已经记录下来的现场。
    """
    return {
        "measurement_type": context.measurement_type,
        "run_id": context.run_id,
        "frequency_ghz": context.frequency_ghz,
        "target_dbm": context.target_dbm,
        "source_power_min_dbm": context.source_power_min_dbm,
        "source_power_max_dbm": context.source_power_max_dbm,
        "driver_gain_estimate_db": context.driver_gain_estimate_db,
        "attenuator_db": context.attenuator_db,
        "candidate_source_powers_dbm": list(candidates),
        "probes": [
            {
                "probe_index": index,
                "source_set_dbm": probe.source_power.dbm,
                "analyzer_raw_dbm": probe.raw_power.dbm,
                "driver_output_dbm": probe.output_power.dbm,
                "gain_db": probe.output_power.dbm - probe.source_power.dbm,
                "used": probe.used,
            }
            for index, probe in enumerate(probes, start=1)
        ],
        "error": reason,
    }


def copy_failure_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """返回与内部状态完全脱离的文档副本，嵌套列表和探测行也一并复制。

    服务把最近一次快照保存在实例上，用例随后向副本补写 ``stage_error`` 与 ``cleanup``。
    若对外交出同一份嵌套对象，调用方一次误改就会污染后续读取和重试；因此对外只发
    副本，顶层字段与 ``probes`` / ``candidate_source_powers_dbm`` 都不共享。
    """
    return copy.deepcopy(dict(snapshot))
