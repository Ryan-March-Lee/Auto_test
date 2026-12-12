"""设备发现的流程状态机：双端共用的阶段、转移与结果消费规则。

流程位置：Widgets 的 :class:`presentation.qt.instrument_discovery_panel.InstrumentDiscoveryPanel`
与独立 QML 的 ``quick/discovery_session.py`` 共用这一份状态机。它只接收扫描与动画事件，
输出当前阶段和允许的操作；控件布局、动画调度、卡片与线程仍留在各自的界面侧。

边界：

- 不导入 QtWidgets，也不导入任何面板或 Quick 宿主：本模块可以被独立路径直接引用。
- 结果只在这里挂起一份，消费方通过 :meth:`DiscoveryFlow.take_outcome` 取走；
  调用方不再另存一份“待落位结论”。
- “结果至少等等待牌堆完整走完一轮”这条产品规则由 :data:`WAIT_FOR_FULL_CYCLE` 与
  :data:`presentation.qt.scan_card_scene.WAIT_CYCLE_MS` 一起表达，且只在这里判定；
  面板与 Quick 不再各自比较时长。
"""

from __future__ import annotations

from enum import Enum
from time import monotonic
from typing import Any, Callable

from .scan_card_scene import WAIT_CYCLE_MS


class DiscoveryPhase(str, Enum):
    """发现页的流程状态：页面只在一个地方决定“现在在哪一步”。

    ``boxState`` 只描述结果区长什么样；它不能区分“扫描线程还在跑”和“结果已挂起、
    等待牌堆收拢”，也不能区分“正在发牌”和“翻牌完成可交互”。这里把完整流程显式
    写成枚举，转移只经过 :meth:`DiscoveryFlow.set_phase`：

    - ``IDLE``：还没查找，或本次结果为空 / 失败 / 已取消；
    - ``SCANNING``：扫描线程正在执行，等待牌堆播放；
    - ``RESULT_PENDING``：扫描已有结论，等这一轮等待动画收拢（显式策略
      :data:`WAIT_FOR_FULL_CYCLE`）；
    - ``DEALING``：发牌/翻牌覆盖层正在播放，真实卡片隐藏且不可点；
    - ``INTERACTIVE``：翻牌完成，真实卡片可交互；
    - ``CLOSED``：页面正在关闭，不再保证控件可用性。
    """

    IDLE = "idle"
    SCANNING = "scanning"
    RESULT_PENDING = "result-pending"
    DEALING = "dealing"
    INTERACTIVE = "interactive"
    CLOSED = "closed"


#: 允许的状态转移：状态机自己拒绝没定义过的跳转，而不是悄悄停在两个状态之间。
#: ``IDLE`` 可以从任何未关闭状态回来（清空结果、空结果、失败、取消），
#: ``CLOSED`` 是终态，之后不再有转移。
PHASE_TRANSITIONS: dict[DiscoveryPhase, frozenset[DiscoveryPhase]] = {
    DiscoveryPhase.IDLE: frozenset({DiscoveryPhase.SCANNING, DiscoveryPhase.CLOSED}),
    DiscoveryPhase.SCANNING: frozenset(
        {DiscoveryPhase.RESULT_PENDING, DiscoveryPhase.IDLE, DiscoveryPhase.CLOSED}
    ),
    DiscoveryPhase.RESULT_PENDING: frozenset(
        {DiscoveryPhase.DEALING, DiscoveryPhase.IDLE, DiscoveryPhase.CLOSED}
    ),
    DiscoveryPhase.DEALING: frozenset(
        {DiscoveryPhase.INTERACTIVE, DiscoveryPhase.IDLE, DiscoveryPhase.CLOSED}
    ),
    DiscoveryPhase.INTERACTIVE: frozenset(
        {DiscoveryPhase.IDLE, DiscoveryPhase.SCANNING, DiscoveryPhase.CLOSED}
    ),
    DiscoveryPhase.CLOSED: frozenset(),
}

#: 结果消费策略：等待牌堆是扫描期间独立的 loading 动效，不是发牌的一部分。
#: 结果到达时不打断正在摊开 / 收拢的那一轮，牌堆复原（``cycle_finished``）之后才消费；
#: 这是状态机里的显式策略，不散落在多个回调中。改成 ``False`` 时扫描结论一到就直接
#: 进入发牌或空结果，不再等牌堆收拢（产品的“完整一轮”要求因此可以单独关闭）。
WAIT_FOR_FULL_CYCLE = True

_MotionPolicy = bool | Callable[[], bool]
_ChangeListener = Callable[[DiscoveryPhase, DiscoveryPhase, "str | None"], None]


class DiscoveryFlow:
    """一次发现的流程快照：事件进，阶段与允许操作出。

    事件：:meth:`begin_scan`、:meth:`hold`、:meth:`wait_cycle_completed`、
    :meth:`finish_wait`、:meth:`set_phase`、:meth:`reset`、:meth:`close`。

    快照：:attr:`phase`、:attr:`pending`、:attr:`is_waiting`、:attr:`is_interactive`、
    :attr:`can_scan`、:attr:`can_cancel`、:attr:`can_back`。

    ``motion_enabled`` 与 ``wait_for_full_cycle`` 可以是布尔值，也可以是每次判定时读取的
    回调（例如面板的 ``quick_view`` 可在挂载后改变）。``WAIT_FOR_FULL_CYCLE`` 未显式
    覆盖时读取模块常量，因此测试可以直接关闭产品策略。

    ``on_change(previous, phase, outcome)`` 在每次阶段提交（包括同阶段重入）后调用，
    调用方用它渲染、写日志与发信号；流程本身不接触控件。
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = monotonic,
        motion_enabled: _MotionPolicy = True,
        wait_for_full_cycle: _MotionPolicy | None = None,
        on_change: _ChangeListener | None = None,
    ) -> None:
        self._clock = clock
        self._motion_enabled = motion_enabled
        self._wait_for_full_cycle = wait_for_full_cycle
        self._on_change = on_change
        self._phase = DiscoveryPhase.IDLE
        self._pending: tuple[str, Any] | None = None
        self._scan_started_at = 0.0
        self._wait_cycle_seen = False

    # ---------- 快照 ----------

    @property
    def phase(self) -> DiscoveryPhase:
        """发现页的流程状态；日志与测试按它复现一次查找。"""
        return self._phase

    @property
    def pending(self) -> tuple[str, Any] | None:
        """挂起的扫描结论（``kind``, ``payload``）；没有时 ``None``。

        结论只在这里保存一份；消费方通过 :meth:`take_outcome` 取走，不能另存副本。
        """
        return self._pending

    @property
    def is_waiting(self) -> bool:
        """等待牌堆是否还在播放：扫描线程在跑，或结论已拿到、仍在等一轮收拢。"""
        return self._phase in (DiscoveryPhase.SCANNING, DiscoveryPhase.RESULT_PENDING)

    @property
    def is_interactive(self) -> bool:
        """真实卡片是否已经可以交互（翻牌完成）。"""
        return self._phase is DiscoveryPhase.INTERACTIVE

    @property
    def can_scan(self) -> bool:
        """现在是否允许开始一次新查找（阶段与挂起结论都已就绪）。"""
        return self._pending is None and self._phase in (
            DiscoveryPhase.IDLE,
            DiscoveryPhase.INTERACTIVE,
        )

    @property
    def can_cancel(self) -> bool:
        """现在是否允许取消正在进行的查找。"""
        return self._phase in (DiscoveryPhase.SCANNING, DiscoveryPhase.RESULT_PENDING)

    @property
    def can_back(self) -> bool:
        """现在是否允许离开结果区（清空或收牌）。"""
        return self._pending is None and self._phase in (
            DiscoveryPhase.IDLE,
            DiscoveryPhase.DEALING,
            DiscoveryPhase.INTERACTIVE,
        )

    # ---------- 事件 ----------

    def set_phase(self, phase: DiscoveryPhase, *, outcome: str | None = None) -> None:
        """提交一个阶段：唯一的转移入口，没定义过的跳转直接报错。"""
        if not isinstance(phase, DiscoveryPhase):
            raise ValueError(f"未知的发现页状态: {phase!r}")
        previous = self._phase
        if phase is not previous and phase not in PHASE_TRANSITIONS[previous]:
            raise ValueError(
                f"发现页状态不能从 {previous.value} 进入 {phase.value}"
            )
        self._phase = phase
        self._notify(previous, phase, outcome)

    def begin_scan(self) -> None:
        """开始一次新查找：清掉上一份挂起结论与等待周期，进入 ``SCANNING``。"""
        self._pending = None
        self._wait_cycle_seen = False
        self._scan_started_at = float(self._clock())
        self.set_phase(DiscoveryPhase.SCANNING, outcome="scan-started")

    def hold(self, kind: str, payload: Any, *, outcome: str | None = None) -> bool:
        """挂起扫描结论并进入 ``RESULT_PENDING``；返回现在是否允许直接落位。"""
        self._pending = (str(kind), payload)
        # 结论到达之前的周期不属于这一份结论：结果必须等到它到达之后的那一轮走完。
        self._wait_cycle_seen = False
        self.set_phase(
            DiscoveryPhase.RESULT_PENDING,
            outcome=str(kind) if outcome is None else outcome,
        )
        return self.can_land()

    def wait_cycle_completed(self) -> bool:
        """等待牌堆走完一整轮（牌堆复原）；返回挂起结论现在是否允许落位。

        扫描期间也会收到周期事件，但结论还没到达时不能把“已经看过一轮”记在下一份
        结论上：结论必须等它到达之后的那一轮复原再落位。没有挂起结论时只返回 ``False``。
        """
        if self._pending is None:
            return False
        self._wait_cycle_seen = True
        return self.can_land()

    def finish_wait(self) -> bool:
        """动效关闭或页面离开：不再等牌堆周期，返回挂起结论现在是否允许落位。"""
        if self._pending is None:
            return False
        self._wait_cycle_seen = True
        return self.can_land()

    def can_land(self) -> bool:
        """挂起结论现在是否允许落位；没有挂起结论时恒为 ``False``。

        ``WAIT_CYCLE_MS`` 只在这里消费：动效关闭、策略关闭、已经看过一整轮，或本次
        扫描本身已经超过一轮时允许落位；否则继续等牌堆复原。
        """
        if self._pending is None:
            return False
        if not self._resolve(self._motion_enabled):
            return True
        if not self._resolve_policy():
            return True
        if self._wait_cycle_seen:
            return True
        elapsed = float(self._clock()) - self._scan_started_at
        return elapsed >= WAIT_CYCLE_MS / 1000.0

    def take_outcome(self) -> tuple[str, Any] | None:
        """取走挂起结论；之后同一份结论不会再被消费。"""
        pending = self._pending
        self._pending = None
        return pending

    def reset(self, *, outcome: str = "results-cleared") -> None:
        """清空本次结果与挂起结论，回到 ``IDLE``。"""
        self._pending = None
        self._wait_cycle_seen = False
        self._scan_started_at = 0.0
        self.set_phase(DiscoveryPhase.IDLE, outcome=outcome)

    def close(self, *, outcome: str | None = None) -> None:
        """页面关闭：丢弃挂起结论并进入终态 ``CLOSED``。"""
        self._pending = None
        self._wait_cycle_seen = False
        self.set_phase(DiscoveryPhase.CLOSED, outcome=outcome)

    # ---------- 内部 ----------

    def _resolve(self, value: _MotionPolicy) -> bool:
        return bool(value() if callable(value) else value)

    def _resolve_policy(self) -> bool:
        if self._wait_for_full_cycle is None:
            return bool(WAIT_FOR_FULL_CYCLE)
        return self._resolve(self._wait_for_full_cycle)

    def _notify(
        self,
        previous: DiscoveryPhase,
        phase: DiscoveryPhase,
        outcome: str | None,
    ) -> None:
        if self._on_change is not None:
            self._on_change(previous, phase, outcome)


__all__ = [
    "DiscoveryFlow",
    "DiscoveryPhase",
    "PHASE_TRANSITIONS",
    "WAIT_FOR_FULL_CYCLE",
]
