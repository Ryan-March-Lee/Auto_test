"""清理意图与尝试结果的持久化事实契约。

这些事件只记录观察事实，不执行仪器动作，也不替代 PG-01 的终态记账端口。同一
``operation_id`` 关联一次清理尝试所属的 run/stage；事件顺序固定为
``intent -> result``。阶段终态继续由 manifest（正常完成）与终态记账事件
（失败/取消）表达，清理端口不复制或改写该事实。

进程在意图后中断时，读取结果必须保持 ``CleanupState.UNKNOWN``，不能把“打算清理”
解释为“已经清理成功”。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Protocol, runtime_checkable

from .terminal_accounting import CleanupFacts, CleanupState


CLEANUP_EVENT_VERSION = 1


class CleanupEventKind(str, Enum):
    """一次清理尝试的两个持久化事实。"""

    INTENT = "intent"
    RESULT = "result"


@dataclass(frozen=True)
class CleanupEvent:
    """可序列化的清理事件；业务事实不得写入操作日志的固定封套。"""

    operation_id: str
    run_id: str
    stage: str
    kind: CleanupEventKind
    created_at: str
    cleanup: CleanupFacts = CleanupFacts.unknown()
    reason: str = ""
    record_version: int = CLEANUP_EVENT_VERSION

    def __post_init__(self) -> None:
        if self.record_version != CLEANUP_EVENT_VERSION:
            raise ValueError(f"不支持的清理事件版本: {self.record_version!r}")
        for field_name in ("operation_id", "run_id", "stage", "created_at"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"清理事件的 {field_name} 不能为空")
        if not isinstance(self.kind, CleanupEventKind):
            object.__setattr__(self, "kind", CleanupEventKind(self.kind))
        if not isinstance(self.cleanup, CleanupFacts):
            raise ValueError("清理事件的清理事实必须是 CleanupFacts")
        if not isinstance(self.reason, str):
            raise ValueError("清理事件原因必须是字符串")
        if self.kind is CleanupEventKind.INTENT:
            if self.cleanup.state is not CleanupState.UNKNOWN:
                raise ValueError("清理意图不能声明清理结果")
        elif self.cleanup.state is CleanupState.UNKNOWN:
            raise ValueError("清理结果必须包含已观察结果")

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_version": self.record_version,
            "operation_id": self.operation_id,
            "run_id": self.run_id,
            "stage": self.stage,
            "kind": self.kind.value,
            "created_at": self.created_at,
            "cleanup": self.cleanup.to_dict(),
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CleanupEvent":
        if not isinstance(value, Mapping):
            raise ValueError("清理事件必须是 JSON 对象")
        raw_cleanup = value.get("cleanup", {})
        if not isinstance(raw_cleanup, Mapping):
            raise ValueError("清理事件的 cleanup 必须是 JSON 对象")
        return cls(
            record_version=value.get("record_version", CLEANUP_EVENT_VERSION),
            operation_id=value.get("operation_id"),
            run_id=value.get("run_id"),
            stage=value.get("stage"),
            kind=value.get("kind"),
            created_at=value.get("created_at"),
            cleanup=CleanupFacts.from_dict(raw_cleanup),
            reason=value.get("reason", ""),
        )


@dataclass(frozen=True)
class CleanupLifecycle:
    """重启后可读取的一次清理尝试；没有结果时始终为未知。"""

    operation_id: str
    run_id: str
    stage: str
    events: tuple[CleanupEvent, ...]

    @property
    def intent(self) -> CleanupEvent:
        return self.events[0]

    @property
    def cleanup(self) -> CleanupFacts:
        results = [event.cleanup for event in self.events if event.kind is CleanupEventKind.RESULT]
        return results[-1] if results else CleanupFacts.unknown()

    @property
    def cleanup_unknown(self) -> bool:
        return self.cleanup.state is CleanupState.UNKNOWN

    @classmethod
    def from_events(cls, events: tuple[CleanupEvent, ...]) -> "CleanupLifecycle":
        if not events:
            raise ValueError("清理生命周期至少需要一条意图事件")
        first = events[0]
        if first.kind is not CleanupEventKind.INTENT:
            raise ValueError("清理生命周期必须以意图事件开始")
        identity = (first.operation_id, first.run_id, first.stage)
        if any((event.operation_id, event.run_id, event.stage) != identity for event in events):
            raise ValueError("清理事件的 run/stage/operation 身份不一致，需人工核查")
        if any(
            later.created_at <= earlier.created_at
            for earlier, later in zip(events, events[1:])
        ):
            raise ValueError("清理事件时间顺序无效，需人工核查")
        intents = [event for event in events if event.kind is CleanupEventKind.INTENT]
        results = [event for event in events if event.kind is CleanupEventKind.RESULT]
        if len(intents) != 1:
            raise ValueError("一次清理生命周期只能有一个意图，需人工核查")
        if len(results) > 1:
            raise ValueError("一次清理生命周期只能有一个尝试结果，需人工核查")
        return cls(first.operation_id, first.run_id, first.stage, events)


@runtime_checkable
class CleanupEventPort(Protocol):
    """不可变清理事件持久化边界；写入失败不得被解释为清理成功。"""

    def record_cleanup_intent(self, event: CleanupEvent) -> CleanupEvent:
        """在清理动作前记录意图；相同事实幂等，互斥事实拒绝覆盖。"""

    def record_cleanup_result(self, event: CleanupEvent) -> CleanupEvent:
        """在清理动作结束后记录结果；没有意图时拒绝写入。"""

    def get_cleanup(self, run_id: str, operation_id: str) -> CleanupLifecycle:
        """读取同一操作的生命周期；缺失意图时显式失败，不补造事实。"""

    def list_cleanup(
        self, *, run_id: str, stage: str | None = None
    ) -> tuple[CleanupLifecycle, ...]:
        """重启读取全部清理生命周期；损坏或顺序冲突必须显式失败。"""


__all__ = [
    "CLEANUP_EVENT_VERSION",
    "CleanupEvent",
    "CleanupEventKind",
    "CleanupEventPort",
    "CleanupLifecycle",
]
