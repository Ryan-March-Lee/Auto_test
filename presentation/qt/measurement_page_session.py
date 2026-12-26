"""双端测量页面会话的状态契约（PG-05 E1）。

本模块定义 Widgets 页面与独立 QML 页面共用的**页面会话状态**：待确认、提交中、
运行、待路径 2、停止与关闭。测量的业务状态仍由
:mod:`presentation.qt.measurement_state` 的 ``MeasurementStatus`` /
``MeasurementViewState`` 与 controller 唯一拥有；本模块只把 controller 的只读快照
投影成页面可消费的相位、可用性与计数，**不新建第二套测量状态机**。

三层边界（E1 定型，E2 起逐页接入）：

1. 共享会话（本模块）：状态、事件、可观察输出与动作门禁。纯 Python，不导入 Qt，
   不持有页面、控件、worker、端口或 QML 协议，也不需要页面实例即可构造。
2. Quick 适配器（``presentation/qt/quick/measurement_session_adapter.py``）：把同一
   快照映射成 QML 控件属性载荷（``ControlAdapter.publish`` 的参数）。
3. 视图（Widgets 三个测量页与 Quick ``measurement_session.py``）：只保留表格、读数、
   图表与弹窗绑定。页面专属输入（会话是否就绪、阶段门禁、驱动模式）由视图作为参数
   传入，共享会话不了解页面专属 UI。

事件输入（双端同一组，``SESSION_EVENT_INPUTS`` 给出名称与入口）：

- controller 状态快照：``observe``；
- 页面按下“开始”：``request_start``；
- 接线确认返回（接受/取消）：``confirm_start``；
- 启动提交结果（controller 是否接受）：``finish_submission``；
- 停止请求：``request_stop``；
- 路径 2 提示打开：``prompt_path2``；
- 路径 2 确认返回：``confirm_path2``；
- 取消待确认 / 取消路径 2 提示：``cancel_confirmation`` / ``cancel_path2``；
- 页面关闭：``close``。

可观察输出（``SESSION_OBSERVABLE_OUTPUTS`` 与 ``SESSION_CONTROL_OUTPUTS``）：

- 相位 ``PagePhase``（``MeasurementStatus`` 的投影，不是第二种测量状态）；
- controller ``status``、是否属于本页 ``own_run``、是否活动 ``is_active``；
- 待确认 ``confirmation_pending``、待路径 2 ``path2_pending``、关闭 ``closed``；
- 结果快照 ``result``（直接取 controller ``view_state.result``，不读文件）；
- 计数 ``start_commits`` / ``stop_requests`` / ``path2_prompts``（双端对照的事实）；
- 控制面 ``PageControlState``（``start`` / ``stop`` / ``load`` / ``status`` /
  ``confirming``）与动作门禁 ``action_allowed``。

相位优先级固定为：关闭 → 停止中 → 待确认 → 提交中 → 待路径 2（仅线损） → 运行 →
空闲。观测到活动测量时，待确认立即失效（沿用页面既有行为）。

启动确认令牌（E3 定型，``StartConfirmationToken``）：

- ``request_start`` 可携带 controller、运行身份（``run_id``）与原始启动请求，会话
  据此生成令牌；不带身份的调用仍只建“纯状态待确认”（E1 用例沿用的最小形态）。
- ``confirm_start`` 收到异步确认结果时校验：令牌属于本会话、仍是当前令牌、
  controller 与运行身份未变、``revalidate`` 重做 preflight 得到的请求与令牌记录的
  原始请求相同（``prepared_run`` 同一对象且请求相等）。任一项不成立都清掉待确认
  并返回 ``False``，视图不得提交 controller。
- 关闭页面、观测到活动测量、取消确认与再次 ``request_start`` 都会使旧令牌失效；
  令牌只在创建它的会话实例内有效，不跨会话复用。

启动提交与事件暂存（E4 定型，``commit_launch`` / ``defer_launch_event``）：

- controller 的启动调用可能**同步**发出首点、归档终态（完成/停止/失败）与归档事件，
  此时页面还不知道启动是否被接受。视图在每个事件入口先调用
  :meth:`MeasurementPageSession.defer_launch_event`；返回 ``True`` 表示事件已暂存，
  本次不再处理。
- :meth:`MeasurementPageSession.commit_launch` 执行启动命令并收敛暂存：只有明确
  返回 ``False`` 才算拒绝。接受时先替换旧结果（``replace_results``），再按原顺序
  重放全部事件；拒绝时保留已有显示，只重放 ``error_feedback`` 声明的错误反馈处理器。
- 重放只消费一次，且重放期间事件按正常路径立即处理（不再二次暂存）；同一会话不可
  重入启动提交。可选的 ``before_replay`` 钩子让页面把启动命令包进归档门面，先发布
  “已接受启动”的归档事实，再重放同步终态，归档结果与结果快照因而同序。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping

from .measurement_controls import state_is_active
from .measurement_state import (
    MeasurementKind,
    MeasurementResultReference,
    MeasurementStatus,
)

#: 双端一致的页面会话事件输入：事件名 → 会话入口。
SESSION_EVENT_INPUTS: Mapping[str, str] = MappingProxyType(
    {
        "controller_state": "observe",
        "start_requested": "request_start",
        "confirmation_result": "confirm_start",
        "submission_result": "finish_submission",
        "stop_requested": "request_stop",
        "path2_prompt": "prompt_path2",
        "path2_confirmation": "confirm_path2",
        "confirmation_cancelled": "cancel_confirmation",
        "path2_cancelled": "cancel_path2",
        "page_closed": "close",
    }
)

#: ``PageSessionSnapshot`` 对外可观察的字段名。
SESSION_OBSERVABLE_OUTPUTS = (
    "kind",
    "phase",
    "status",
    "own_run",
    "is_active",
    "confirmation_pending",
    "path2_pending",
    "closed",
    "result",
    "start_commits",
    "start_confirmations",
    "stop_requests",
    "path2_prompts",
)

#: ``PageControlState`` 对外可观察的字段名（QML 控制面与 Widgets 按钮共用）。
SESSION_CONTROL_OUTPUTS = ("start", "stop", "load", "status", "confirming")

#: 页面动作名；与 ``MeasurementAction`` 的 start/stop 同值，load/diagram 不属于测量动作。
PAGE_ACTIONS = ("start", "stop", "load", "diagram")


class PagePhase(str, Enum):
    """页面会话相位。

    这是 ``MeasurementStatus`` 与页面编排标志（待确认、提交中、关闭、路径 2）的
    **投影**，用于双端对照与视图渲染；测量的权威状态始终是 controller 发布的
    ``MeasurementStatus``，本枚举不参与状态转换，也不被写回 controller。
    """

    IDLE = "idle"
    CONFIRMING = "confirming"
    SUBMITTING = "submitting"
    RUNNING = "running"
    WAITING_PATH2 = "waiting_path2"
    STOPPING = "stopping"
    CLOSED = "closed"


@dataclass(frozen=True)
class PageSessionSnapshot:
    """一次页面会话的不可变快照；双端对照与视图都只读这个结构。"""

    kind: MeasurementKind
    phase: PagePhase
    status: MeasurementStatus
    own_run: bool
    is_active: bool
    confirmation_pending: bool
    path2_pending: bool
    closed: bool
    result: MeasurementResultReference | None
    start_commits: int
    start_confirmations: int
    stop_requests: int
    path2_prompts: int

    def __post_init__(self) -> None:
        if not isinstance(self.kind, MeasurementKind):
            raise TypeError("kind 必须是 MeasurementKind")
        if not isinstance(self.phase, PagePhase):
            raise TypeError("phase 必须是 PagePhase")
        if not isinstance(self.status, MeasurementStatus):
            raise TypeError("status 必须是 MeasurementStatus")
        for name in ("own_run", "is_active", "confirmation_pending",
                     "path2_pending", "closed"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} 必须是 bool")
        if self.result is not None and not isinstance(
            self.result, MeasurementResultReference
        ):
            raise TypeError("result 必须是 MeasurementResultReference 或 None")
        for name in ("start_commits", "start_confirmations", "stop_requests",
                     "path2_prompts"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool):
                raise TypeError(f"{name} 必须是 int")
            if value < 0:
                raise ValueError(f"{name} 不能为负")


@dataclass(frozen=True)
class PageControlState:
    """页面控制面的可用性结论；只描述按钮与状态文案来源，不改变测量业务。"""

    start: bool
    stop: bool
    load: bool
    status: MeasurementStatus
    confirming: bool

    def __post_init__(self) -> None:
        for name in ("start", "stop", "load", "confirming"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} 必须是 bool")
        if not isinstance(self.status, MeasurementStatus):
            raise TypeError("status 必须是 MeasurementStatus")


#: 区分“调用方没有给出这个事实”与“给出的是 None”。
_UNSET: Any = object()


@dataclass(frozen=True)
class StartConfirmationToken:
    """一次启动接线确认的身份令牌（E3 定型）。

    令牌记录确认返回时必须仍然成立的三项事实：发起确认时的 controller、当时的
    运行身份（``run_id``）与原始启动请求。视图只负责弹窗并把令牌原样交回，**不**
    自己比较这些字段；失效规则全部集中在
    :meth:`MeasurementPageSession.confirm_start`，双端因此只有一份实现。

    令牌绑定创建它的会话实例（``session``），``confirm_start`` 拒绝来自其它会话的
    令牌；同一会话内，再次 ``request_start`` 会给新令牌，旧令牌随即失效。
    """

    session: "MeasurementPageSession"
    controller: Any
    run_id: str | None
    request: Any

    def __post_init__(self) -> None:
        if not isinstance(self.session, MeasurementPageSession):
            raise TypeError("session 必须是 MeasurementPageSession")
        if self.controller is None:
            raise ValueError("controller 不能为空")
        if self.run_id is not None and not isinstance(self.run_id, str):
            raise TypeError("run_id 必须是字符串或 None")
        if self.request is None:
            raise ValueError("request 不能为空")


class MeasurementPageSession:
    """Widgets 页面与 Quick 适配器共用的页面会话状态对象。

    会话不持有 controller、worker、端口或页面：controller 状态由视图用
    :meth:`observe` 送入。事件方法返回布尔结论表示“这次事件是否被会话接受”，
    视图据此决定是否继续打开弹窗、提交 controller 或停止运行。
    """

    def __init__(self, kind: MeasurementKind) -> None:
        if not isinstance(kind, MeasurementKind):
            raise TypeError("kind 必须是 MeasurementKind")
        self._kind = kind
        self._observed_kind: MeasurementKind | None = None
        self._status = MeasurementStatus.IDLE
        self._is_active = False
        self._result: MeasurementResultReference | None = None
        self._confirmation_pending = False
        self._confirmation_token: StartConfirmationToken | None = None
        self._submitting = False
        self._path2_pending = False
        self._closed = False
        self._start_commits = 0
        self._start_confirmations = 0
        self._stop_requests = 0
        self._path2_prompts = 0
        self._launch_events: list[tuple[Any, tuple[Any, ...]]] | None = None
        self._launch_error_feedback: tuple[Any, ...] = ()
        self._resume_stage_task_id: str | None = None

    # ---- 只读事实 ----

    @property
    def kind(self) -> MeasurementKind:
        return self._kind

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def confirmation_token(self) -> StartConfirmationToken | None:
        """当前待确认的令牌；没有待确认（或未携带身份）时为 ``None``。"""
        return self._confirmation_token

    def snapshot(self) -> PageSessionSnapshot:
        """返回当前会话快照；调用方不得据快照反推或改写 controller 状态。"""
        return PageSessionSnapshot(
            kind=self._kind,
            phase=self._phase(),
            status=self._status,
            own_run=self._observed_kind is None or self._observed_kind is self._kind,
            is_active=self._is_active,
            confirmation_pending=self._confirmation_pending,
            path2_pending=self._path2_pending,
            closed=self._closed,
            result=self._result,
            start_commits=self._start_commits,
            start_confirmations=self._start_confirmations,
            stop_requests=self._stop_requests,
            path2_prompts=self._path2_prompts,
        )

    def _phase(self) -> PagePhase:
        if self._closed:
            return PagePhase.CLOSED
        if self._status is MeasurementStatus.STOPPING:
            return PagePhase.STOPPING
        if self._confirmation_pending:
            return PagePhase.CONFIRMING
        if self._submitting:
            return PagePhase.SUBMITTING
        if self._kind is MeasurementKind.CABLE_LOSS and (
            self._status is MeasurementStatus.WAITING_FOR_CONTINUE
        ):
            return PagePhase.WAITING_PATH2
        if self._is_active:
            return PagePhase.RUNNING
        return PagePhase.IDLE

    # ---- 事件输入 ----

    def observe(self, state: Any) -> None:
        """接收 controller 的只读状态快照。

        状态与活动判据沿用 :func:`presentation.qt.measurement_controls.state_is_active`
        ，避免页面各自推导“进行中”。观测到活动测量时，已失效的待确认与路径 2 提示
        立即清除，但已提交的运行事实保持不变。
        """
        kind = getattr(state, "kind", None)
        if kind is not None and not isinstance(kind, MeasurementKind):
            raise TypeError("state.kind 必须是 MeasurementKind 或 None")
        status = getattr(state, "status", MeasurementStatus.IDLE)
        if not isinstance(status, MeasurementStatus):
            raise TypeError("state.status 必须是 MeasurementStatus")
        active = state_is_active(state)
        self._observed_kind = kind
        self._status = status
        self._is_active = active
        view = getattr(state, "view_state", None)
        self._result = getattr(view, "result", None)
        if active and self._confirmation_pending:
            self._clear_confirmation()
        if self._path2_pending and status is not MeasurementStatus.WAITING_FOR_CONTINUE:
            self._path2_pending = False

    def _clear_confirmation(self) -> None:
        """作废待确认与令牌；只有本模块的失效规则调用它。"""
        self._confirmation_pending = False
        self._confirmation_token = None

    def request_start(
        self,
        *,
        controller: Any = _UNSET,
        run_id: Any = _UNSET,
        request: Any = _UNSET,
    ) -> bool:
        """页面按下“开始”：只有空闲且没有待确认/提交时才进入待确认。

        ``controller`` / ``run_id`` / ``request`` 必须同时给出，或全部省略。给出时
        生成 :class:`StartConfirmationToken` 记录本次确认的身份；省略时只建立
        “纯状态待确认”，供状态机用例使用（生产视图一律携带身份）。
        """
        if (
            self._closed
            or self._confirmation_pending
            or self._submitting
            or self._is_active
        ):
            return False
        provided = (controller, run_id, request)
        if all(value is _UNSET for value in provided):
            self._confirmation_token = None
        else:
            if any(value is _UNSET for value in provided):
                raise TypeError("controller/run_id/request 必须同时给出或全部省略")
            self._confirmation_token = StartConfirmationToken(
                self, controller, run_id, request
            )
        self._confirmation_pending = True
        return True

    def cancel_confirmation(self) -> bool:
        """接线确认被取消或页面主动作废；没有待确认时是幂等 no-op。"""
        if not self._confirmation_pending:
            return False
        self._clear_confirmation()
        return True

    @staticmethod
    def _same_start_request(current: Any, original: Any) -> bool:
        """确认令牌的请求比对：``prepared_run`` 必须是同一对象，请求本身相等。

        请求是冻结的 ``StartMeasurementRequest``；``prepared_run`` 用身份比较，
        因为“重新读取到同一个运行对象”才算同一场运行，等值的新对象不算。
        """
        if current is None or original is None:
            return False
        if current is original:
            return True
        if type(current) is not type(original):
            return False
        prepared = getattr(current, "prepared_run", _UNSET)
        if prepared is not getattr(original, "prepared_run", _UNSET):
            return False
        return bool(current == original)

    def confirm_start(
        self,
        accepted: bool,
        *,
        token: Any = _UNSET,
        controller: Any = _UNSET,
        run_id: Any = _UNSET,
        revalidate: Any = None,
    ) -> bool:
        """接线确认返回；返回 ``True`` 时调用方应提交 controller。

        确认令牌存在时，``token``、``controller``、``run_id`` 与可调用的
        ``revalidate`` 都必须给出：controller/运行身份要与令牌一致，
        ``revalidate`` 要重做一次 preflight 并返回当前请求（或 ``None`` 表示失败），
        其请求必须与令牌记录的原始请求相同。取消、关闭、迟到、重复、换 controller、
        换运行、请求变化与重做 preflight 失败都不会启动。
        """
        if not isinstance(accepted, bool):
            raise TypeError("accepted 必须是 bool")
        current_token = self._confirmation_token
        if current_token is None:
            if token is not _UNSET:
                return False
        else:
            if token is _UNSET:
                return False
            if not isinstance(token, StartConfirmationToken):
                return False
            if token.session is not self:
                return False
            if token is not current_token:
                # 已被更新的一次 request_start 取代：本次返回迟到的确认，不碰当前待确认。
                return False
            if controller is _UNSET or controller is not current_token.controller:
                self._clear_confirmation()
                return False
            if run_id is _UNSET or run_id != current_token.run_id:
                self._clear_confirmation()
                return False
            if not callable(revalidate):
                raise TypeError("携带确认令牌的确认必须给出可调用的 revalidate")
        if not self._confirmation_pending:
            return False
        if not accepted:
            self._clear_confirmation()
            return False
        if self._closed:
            self._clear_confirmation()
            return False
        if revalidate is not None:
            if not callable(revalidate):
                raise TypeError("revalidate 必须是可调用对象")
            current = revalidate()
            if current_token is not None and not self._same_start_request(
                current, current_token.request
            ):
                self._clear_confirmation()
                return False
        self._clear_confirmation()
        self._submitting = True
        self._start_confirmations += 1
        return True

    def finish_submission(self, accepted: bool) -> bool:
        """启动提交结果；只有提交中才计数，controller 接受才累计启动提交次数。"""
        if not isinstance(accepted, bool):
            raise TypeError("accepted 必须是 bool")
        if not self._submitting:
            return False
        self._submitting = False
        if accepted:
            self._start_commits += 1
        return accepted

    # ---- 启动提交与事件暂存（E4）----

    def defer_launch_event(self, receive: Any, *args: Any) -> bool:
        """启动提交尚未返回时暂存一个事件；返回 ``True`` 表示本次已暂存。

        视图在每个事件入口先调用它：``True`` 时直接返回，事件由
        :meth:`commit_launch` 在启动结论确定后按原顺序重放；没有进行中的启动提交时
        返回 ``False``，事件按正常路径立即处理。暂存不改变事件参数与处理器顺序。
        """
        if not callable(receive):
            raise TypeError("receive 必须是可调用对象")
        if self._launch_events is None:
            return False
        self._launch_events.append((receive, args))
        return True

    def _replay_launch_events(self, *, accepted: bool) -> int:
        """消费暂存事件一次：接受时全部重放，拒绝时只重放错误反馈处理器。"""
        events, self._launch_events = self._launch_events, None
        feedback, self._launch_error_feedback = self._launch_error_feedback, ()
        if not events:
            return 0
        replayed = 0
        for receive, args in events:
            if accepted or any(receive == handler for handler in feedback):
                receive(*args)
                replayed += 1
        return replayed

    def commit_launch(
        self,
        launch: Any,
        *,
        replace_results: Any,
        error_feedback: tuple[Any, ...] = (),
        before_replay: Any = None,
    ) -> Any:
        """执行一次启动提交并收敛事件暂存、结果替换与重放（E4 定型）。

        ``launch`` 把启动命令交给 controller，只有明确返回 ``False`` 才算拒绝（生产
        ``MeasurementStartDecision.launch`` 返回 ``bool``，与 ``_archival_try_start``
        的判据一致）。``replace_results`` 在启动被接受后、重放前调用一次，替换旧结果；
        拒绝时不调用，已有显示保持不变。``error_feedback`` 是拒绝时仍需送达的错误
        反馈处理器（按相等比较，支持绑定方法）。

        ``before_replay`` 可选：把它包住的启动命令交给页面的归档门面并返回接受结论，
        使“已接受启动”的归档事实先于同步终态事件发布。省略时启动命令直接执行。
        """
        if not callable(launch):
            raise TypeError("launch 必须是可调用对象")
        if not callable(replace_results):
            raise TypeError("replace_results 必须是可调用对象")
        if not isinstance(error_feedback, tuple) or any(
            not callable(handler) for handler in error_feedback
        ):
            raise TypeError("error_feedback 必须是可调用对象的元组")
        if before_replay is not None and not callable(before_replay):
            raise TypeError("before_replay 必须是可调用对象或 None")
        if self._launch_events is not None:
            raise RuntimeError("启动提交不可重入")
        self._launch_events = []
        self._launch_error_feedback = error_feedback
        try:
            def run() -> Any:
                accepted = launch()
                if accepted is not False:
                    replace_results()
                else:
                    self._replay_launch_events(accepted=False)
                return accepted

            accepted = run() if before_replay is None else before_replay(run)
            self._replay_launch_events(accepted=accepted is not False)
            return accepted
        finally:
            self._launch_events = None
            self._launch_error_feedback = ()

    def request_stop(self) -> bool:
        """停止请求：只在运行态且不在停止中也未在弹窗流程时被接受。"""
        if (
            self._closed
            or self._status
            not in {
                MeasurementStatus.PREPARING,
                MeasurementStatus.RUNNING,
                MeasurementStatus.WAITING_FOR_CONTINUE,
            }
            or self._confirmation_pending
            or self._submitting
        ):
            return False
        self._path2_pending = False
        self._stop_requests += 1
        return True

    def prompt_path2(self) -> bool:
        """线损第二步的路径 2 提示：只在线损等待继续时打开一次。"""
        if (
            self._closed
            or self._kind is not MeasurementKind.CABLE_LOSS
            or self._status is not MeasurementStatus.WAITING_FOR_CONTINUE
            or self._confirmation_pending
            or self._submitting
            or self._path2_pending
        ):
            return False
        self._path2_pending = True
        self._path2_prompts += 1
        return True

    def confirm_path2(self, accepted: bool) -> bool:
        """路径 2 确认返回；状态已离开“等待继续”或会话关闭时确认失效。"""
        if not isinstance(accepted, bool):
            raise TypeError("accepted 必须是 bool")
        if not self._path2_pending:
            return False
        self._path2_pending = False
        return bool(
            accepted
            and not self._closed
            and self._status is MeasurementStatus.WAITING_FOR_CONTINUE
        )

    def cancel_path2(self) -> bool:
        """作废路径 2 提示（换运行、换 worker 或页面失焦时由视图调用）。"""
        if not self._path2_pending:
            return False
        self._path2_pending = False
        return True

    # ---- 未完成阶段任务加载投影（不替代 controller 运行状态机） -------------

    @property
    def resume_stage_task_id(self) -> str | None:
        """当前页面已加载的未完成阶段任务标识；未加载时为 ``None``。"""
        return self._resume_stage_task_id

    @property
    def resume_loaded(self) -> bool:
        return self._resume_stage_task_id is not None and not self._closed

    @property
    def start_text(self) -> str:
        """主按钮文案：加载未完成阶段任务后显示「继续测量」，否则「开始测试」。"""
        from .measurement_controls import start_button_text

        return start_button_text(self.resume_loaded)

    def attach_resume_task(self, stage_task_id: str) -> bool:
        """绑定已只读加载的 ``stage_task_id``；不启动测量、不触碰 controller。

        活动测量中拒绝覆盖；空闲时绑定并清除旧的启动待确认状态。
        """
        if self._closed or self._is_active:
            return False
        if not isinstance(stage_task_id, str) or not stage_task_id.strip():
            raise ValueError("stage_task_id 必须是非空字符串")
        self._resume_stage_task_id = stage_task_id.strip()
        self._clear_confirmation()
        self._submitting = False
        return True

    def clear_resume_task(self) -> None:
        """清除页面未完成加载标记（恢复正常「开始测试」文案）。"""
        self._resume_stage_task_id = None

    def close(self) -> None:
        """页面关闭：清掉弹窗流程并固定为 ``CLOSED`` 相位；关闭不可逆。"""
        self._closed = True
        self._clear_confirmation()
        self._submitting = False
        self._path2_pending = False
        self._resume_stage_task_id = None


def control_state(
    snapshot: PageSessionSnapshot,
    *,
    start_enabled: bool,
    stop_enabled: bool,
    ready: bool = True,
    stage_blocked: bool = False,
    terminal_as_idle: bool = False,
) -> PageControlState:
    """把会话快照与页面专属输入合成为按钮可用性。

    ``start_enabled`` / ``stop_enabled`` 来自既有
    :class:`presentation.qt.measurement_controls.MeasurementControlPresenter`（本模块
    不重复“当前是不是本页活动测量”的判据）；``ready`` 与 ``stage_blocked`` 是页面
    会话事实（连接就绪、阶段开始门禁）。Widgets 页与 Quick 页的按钮组合不同，因此
    只写会话状态，不写控件。
    """
    for name, value in (
        ("start_enabled", start_enabled),
        ("stop_enabled", stop_enabled),
        ("ready", ready),
        ("stage_blocked", stage_blocked),
        ("terminal_as_idle", terminal_as_idle),
    ):
        if not isinstance(value, bool):
            raise TypeError(f"{name} 必须是 bool")
    if not isinstance(snapshot, PageSessionSnapshot):
        raise TypeError("snapshot 必须是 PageSessionSnapshot")
    idle = snapshot.phase is PagePhase.IDLE
    status = snapshot.status
    if terminal_as_idle and status.is_terminal:
        status = MeasurementStatus.IDLE
    return PageControlState(
        start=bool(
            not snapshot.closed and idle and start_enabled and ready
            and not stage_blocked
        ),
        stop=bool(
            not snapshot.closed and stop_enabled
            and snapshot.status is not MeasurementStatus.STOPPING
        ),
        load=bool(not snapshot.closed and idle),
        status=status,
        confirming=snapshot.phase is PagePhase.CONFIRMING,
    )


def action_allowed(
    snapshot: PageSessionSnapshot,
    control: PageControlState,
    action: str,
    *,
    stage_matches: bool = True,
    dialog_blocked: bool = False,
) -> bool:
    """动作门禁：双端按下开始/停止/加载/连接图时是否应当处理。

    动作名固定为 ``PAGE_ACTIONS``；未知动作按契约错误拒绝。``stage_matches`` 与
    ``dialog_blocked`` 是页面专属输入（当前工作台阶段、是否有模态弹窗），共享会话
    只把它们合成为同一结论。
    """
    if not isinstance(snapshot, PageSessionSnapshot):
        raise TypeError("snapshot 必须是 PageSessionSnapshot")
    if not isinstance(control, PageControlState):
        raise TypeError("control 必须是 PageControlState")
    if not isinstance(action, str):
        raise TypeError("action 必须是字符串")
    if not isinstance(stage_matches, bool) or not isinstance(dialog_blocked, bool):
        raise TypeError("stage_matches/dialog_blocked 必须是 bool")
    if action not in PAGE_ACTIONS:
        raise ValueError(f"未知的页面动作: {action!r}")
    if snapshot.closed or not stage_matches or dialog_blocked:
        return False
    if action == "start":
        return control.start
    if action == "stop":
        return control.stop
    if action == "load":
        return control.load
    return True


__all__ = [
    "PAGE_ACTIONS",
    "SESSION_CONTROL_OUTPUTS",
    "SESSION_EVENT_INPUTS",
    "SESSION_OBSERVABLE_OUTPUTS",
    "MeasurementPageSession",
    "PageControlState",
    "PagePhase",
    "PageSessionSnapshot",
    "StartConfirmationToken",
    "action_allowed",
    "control_state",
]
