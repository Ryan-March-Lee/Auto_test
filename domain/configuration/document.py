"""组合配置文档（``RunConfiguration``）的数据模型。

归属：domain。只依赖同包 plan/mapping 模块，
不依赖基础设施、VISA 或 Qt。
"""

from __future__ import annotations

from dataclasses import dataclass

from domain.configuration.mapping import RunResourceMapping
from domain.configuration.plan import TestPlan


@dataclass(frozen=True)
class RunConfiguration:
    test_plan: TestPlan
    run_mapping: RunResourceMapping
