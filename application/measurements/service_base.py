"""测量服务共用的能力校验、取消等待、事件发布与清理记录基类。

PG-04 E5：三个正式测量服务原先共享同一模块内的 ``_Service`` 与一组注入校验
辅助函数。这里把“构造期依赖校验（运行 ID、稳定延时、设备能力、事件输出、睡眠
函数、结果仓储）+ 取消等待 + 事件发布 + 结构化清理记录”收敛到唯一基类，各服务
模块只保留自己的硬件动作、算法和结果装配。

边界：

- 基类属于 application（包含用例编排），不下沉到 domain，纯计算仍留在
  :mod:`domain.measurement.calculations`；
- 设备依赖是 :class:`application.ports.measurement_instrument.MeasurementInstrumentPort`，
  能力不足在构造期抛 :class:`InstrumentCapabilityError`；
- 清理通过 :class:`application.ports.measurement_session.MeasurementSessionPort`，
  失败时保存 ``CleanupRecord`` 事实后原样抛出，不把异常当成已释放。
"""

from __future__ import annotations

import time
from collections.abc import Mapping as MappingABC
from typing import Any, Callable, Mapping, Protocol
from uuid import uuid4

from application.dto.measurement_events import MessageEvent, ProgressEvent
from application.ports.cancellation import CancellationToken
from application.ports.cleanup_events import CleanupEventPort
from application.ports.measurement_events import EventSink
from application.ports.measurement_instrument import (
    SIGNAL_MEASUREMENT_CAPABILITIES,
    MeasurementInstrumentPort,
    require_measurement_capabilities,
)
from application.ports.measurement_session import (
    CleanupRecord,
    MeasurementSessionBinding,
    MeasurementSessionPort,
    SafetyCleanupError,
    SafetyCleanupPort,
)
from application.measurements.timing import settle_delay_seconds
from domain.measurement.values import CableLossTable


# 三个阶段共用的单音扫描跨度；测量端口以 MHz 接收。
DEFAULT_MEASUREMENT_SPAN_MHZ = 0.3


class ResultRepository(Protocol):
    """可选的结果仓储注入。

    ``None`` 表示调用方负责持久化，服务只返回原始负载；提供该对象时，服务在
    构造阶段校验它可写入，并把保存动作固定在构造结果里。
    """

    def save(self, result: Any) -> Any:
        """Persist a service result and return the repository-specific value."""


def _publish(sink: EventSink | None, event: Any) -> None:
    if sink is not None:
        sink.publish(event)


def _require_event_sink(sink: EventSink | None) -> EventSink | None:
    """校验可选事件输出；缺陷在构造时暴露，而不是测量途中。"""
    if sink is None:
        return None
    if not callable(getattr(sink, "publish", None)):
        raise TypeError("event_sink 必须提供 publish(event) 方法")
    return sink


_SYSTEM_SLEEP = time.sleep
_LEGACY_CANCELLATION_POLL_S = 0.1


def _require_sleep_fn(sleep: Callable[[float], None] | None) -> Callable[[float], None]:
    if sleep is None:
        return time.sleep
    if not callable(sleep):
        raise TypeError("sleep_fn 必须是可调用对象")
    return sleep


def _require_result_saver(
    repository: ResultRepository | Callable[[Any], Any] | None,
) -> Callable[[Any], Any] | None:
    """把显式注入的结果仓储解析为单一写入函数。"""
    if repository is None:
        return None
    save = getattr(repository, "save", None)
    if callable(save):
        return save
    if callable(repository):
        return repository
    raise TypeError("result_repository 必须提供 save(result) 方法或本身可调用")


def _require_checkpoint(checkpoint: Any) -> Any:
    """Validate optional per-point checkpoint injection (S2.1)."""
    if checkpoint is None:
        return None
    if not callable(getattr(checkpoint, "commit_point", None)):
        raise TypeError("checkpoint must provide commit_point(...)")
    return checkpoint


def _loss_table(loss_data: Any) -> CableLossTable:
    """把线损输入文档（``{"cable_losses": {频率键: {...}}}``）解析为值对象表。

    解析发生在测量服务构造阶段：缺频率、未知线缆字段或非数值会在任何设备动作之前
    失败，不再等到扫描中途查表才暴露。
    """
    if not isinstance(loss_data, MappingABC):
        raise TypeError("线损输入必须是 Mapping")
    cable_losses = loss_data.get("cable_losses")
    if not isinstance(cable_losses, MappingABC):
        raise TypeError("线损输入缺少 cable_losses 子对象")
    return CableLossTable.from_mapping(cable_losses, source="线损输入")


def _mapping_config(config: Any) -> Mapping[str, Any]:
    """历史配置形状的服务（线损/驱动映射）仍以映射为输入契约。"""
    if not isinstance(config, MappingABC):
        raise TypeError("测量服务配置必须是 Mapping")
    return config


class _Service:
    """测量服务基类。

    ``run_id`` 是必需的运行标识：技术债步骤 4 已删除旧入口的默认运行 ID 兜底，
    测量事件与结果登记都必须携带真实运行 ID，不再有隐式兜底。

    设备依赖是显式的 :class:`application.ports.measurement_instrument.MeasurementInstrumentPort`：构造
    阶段按 ``required_capabilities`` 校验能力，缺失时抛
    ``InstrumentCapabilityError``；服务不再通过 ``getattr`` 猜测缺失的可选属性。

    依赖边界：

    - 安全清理端口在 :class:`MeasurementSessionBinding` 构造时校验 ``cleanup()``；
    - 结果持久化由提交通路决定：正式用例负责写入运行目录/仓储，服务收到
      ``result_repository=None`` 时只返回原始负载；提供仓储时保存动作在构造阶段
      一次解析，测量中途不再猜测；
    - 运行 ID、配置、事件输出、睡眠函数、取消令牌和稳定延时都在构造阶段校验，
      无效依赖不会等到硬件动作之后才暴露。

    ``config`` 由各服务按自己的输入契约解释：线损/驱动映射仍是历史映射，主功放
    使用正式输入模型 :class:`AmplifierMeasurementInputs`（技术债步骤 8）。

    ``checkpoint`` (S2.1) is an optional per-point commit adapter injection
    (``None`` by default, keeping legacy construction unchanged). Cleanup never
    waits on checkpoint storage or database locks.
    """

    measurement_type = "measurement"
    default_settle_delay_s: float

    def __init__(self, config: Any, instrument: MeasurementInstrumentPort, *, run_id: str,
                 safety_cleanup: SafetyCleanupPort,
                 event_sink: EventSink | None = None, cancellation_token: CancellationToken | None = None,
                 result_repository: ResultRepository | Callable[[Any], Any] | None = None,
                 sleep_fn: Callable[[float], None] | None = None,
                 settle_delay_s: float,
                 owns_measurement_port: bool = True,
                 cleanup_events: CleanupEventPort | None = None,
                 checkpoint: Any | None = None):
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("测量服务必须提供有效运行 ID")
        if isinstance(settle_delay_s, bool) or not isinstance(settle_delay_s, (int, float)):
            raise TypeError("settle_delay_s 必须是数值")
        self.settle_delay_s = settle_delay_seconds(
            settle_delay_s, default=self.default_settle_delay_s, stage=self.measurement_type
        )
        if cancellation_token is not None and not callable(
            getattr(cancellation_token, "raise_if_cancelled", None)
        ):
            raise TypeError("cancellation_token 必须提供 raise_if_cancelled() 方法")
        self.config = config
        self.run_id = run_id
        # 服务只依赖测量会话协议：设备端口与安全清理端口在同一生命周期边界内，
        # 具体设备 flow 由组装层适配，application 不感知。
        self.inst_ctrl: MeasurementInstrumentPort = require_measurement_capabilities(
            instrument,
            requirement=type(self).__name__,
            capabilities=self.required_capabilities(config),
        )
        self.session: MeasurementSessionPort = MeasurementSessionBinding(
            instrument=self.inst_ctrl, safety_cleanup=safety_cleanup
        )
        self.event_sink = _require_event_sink(event_sink)
        self.checkpoint = _require_checkpoint(checkpoint)
        self.cleanup_events = cleanup_events
        # 一次阶段执行的最终清理与取消/失败终态共享身份；正常完成只保留清理事件。
        # 线损路径 2 等待期间继续复用同一服务，因此身份不能按每次 run() 调用重新生成。
        self.cleanup_operation_id = uuid4().hex
        self.cancellation_token = cancellation_token or CancellationToken()
        self.result_repository = result_repository
        self._save_result = _require_result_saver(result_repository)
        self.sleep_fn = _require_sleep_fn(sleep_fn)
        self.owns_measurement_port = owns_measurement_port
        self.last_cleanup_record: CleanupRecord | None = None
        self.last_cleanup_error: BaseException | None = None

    @classmethod
    def required_capabilities(cls, config: Any) -> tuple[str, ...]:
        """返回本服务实际使用的设备能力；子类按测量类型追加。"""
        return SIGNAL_MEASUREMENT_CAPABILITIES

    def _check_cancelled(self) -> None:
        self.cancellation_token.raise_if_cancelled()

    def _wait_or_cancel(self, seconds: float) -> None:
        """等待稳定，并在返回到采样前再次检查停止请求。"""
        self._check_cancelled()
        cancellable_wait = getattr(self.sleep_fn, "wait_cancellable", None)
        if isinstance(self.cancellation_token, CancellationToken) and callable(cancellable_wait):
            # 仿真/倍率等待保留自己的时钟，同时把休眠交给令牌的 Event，停止立即可唤醒。
            cancellable_wait(seconds, self.cancellation_token)
        elif self.sleep_fn is not _SYSTEM_SLEEP:
            # 兼容旧的一参数测试时钟：它必须及时返回，不能自己无限阻塞。
            self.sleep_fn(seconds)
        elif isinstance(self.cancellation_token, CancellationToken):
            self.cancellation_token.wait(seconds)
        else:
            # 兼容仅提供 raise_if_cancelled() 的旧注入令牌。
            deadline = time.monotonic() + seconds
            while (remaining := deadline - time.monotonic()) > 0:
                _SYSTEM_SLEEP(min(remaining, _LEGACY_CANCELLATION_POLL_S))
                self._check_cancelled()
        self._check_cancelled()

    def _message(self, message: str) -> None:
        _publish(self.event_sink, MessageEvent(self.run_id, message=message))

    def _progress(self, fraction: float, stage: str) -> None:
        _publish(self.event_sink, ProgressEvent(self.run_id, fraction=fraction, stage=stage))

    def _save(self, result: Any) -> Any:
        if self._save_result is None:
            return result
        return self._save_result(result)

    def _commit_checkpoint(
        self,
        point: Any,
        *,
        markers: Any,
        scan_round: Any,
        cancelled: bool = False,
        **kwargs: Any,
    ) -> Any | None:
        """Delegate one point to the optional checkpoint adapter.

        Returns None when no checkpoint adapter is injected. Passes ``cancelled``
        when the service cancellation token is already cancelled so cancelled
        points never commit; progress and realtime events remain the adapter's
        store-committed facts only.
        """
        if self.checkpoint is None:
            return None
        token_cancelled = bool(
            getattr(self.cancellation_token, "is_cancelled", False)
        )
        return self.checkpoint.commit_point(
            point,
            markers=markers,
            scan_round=scan_round,
            cancelled=cancelled or token_cancelled,
            **kwargs,
        )

    def request_safety_shutdown(self, failure: Any | None = None) -> None:
        """Request stop on the cancellation token without touching checkpoint DB."""
        reason = "checkpoint_storage_failure"
        if failure is not None and getattr(failure, "error", None) is not None:
            reason = f"{reason}: {type(failure.error).__name__}"
        request_stop = getattr(self.cancellation_token, "request_stop", None)
        if callable(request_stop):
            request_stop(reason=reason)

    def _cleanup(self, power_cleanup: Callable[[], None] | None = None) -> CleanupRecord:
        """执行安全清理并保存结构化记录；失败记录同样保留在服务上。

        Never reads checkpoint state, acquires adapter commit locks, or waits on
        checkpoint database transactions; safety cleanup stays on its own path.
        """
        self.last_cleanup_record = None
        self.last_cleanup_error = None
        try:
            record = self.session.cleanup(
                power_cleanup=power_cleanup,
                release_resources=self.owns_measurement_port,
            )
        except SafetyCleanupError as error:
            self.last_cleanup_record = error.record
            self.last_cleanup_error = error
            raise
        except Exception as error:
            self.last_cleanup_error = error
            raise
        if not isinstance(record, CleanupRecord):
            error = TypeError("安全清理端口必须返回 CleanupRecord")
            self.last_cleanup_error = error
            raise error
        self.last_cleanup_record = record
        return record
