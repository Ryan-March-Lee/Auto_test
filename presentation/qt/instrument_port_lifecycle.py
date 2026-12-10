"""仪器端口所有权、未决清理与阶段结算。

:class:`InstrumentPortManager` 唯一持有当前仪器端口和清理失败后的未决清单，按对象
身份去重，并在失败时保留引用供重试。管理器只返回清理事实，不决定运行状态、pending
补偿或 worker 生命周期；这些事务编排仍由协调器负责。同模块的无状态工具可独立解释
单次关闭、阶段结算与错误描述结果。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any


class InstrumentPortManager:
    """当前端口与未决清理清单的唯一所有者；只报告事实，不编排运行事务。"""

    def __init__(self, *, log: Callable[[str], Any]) -> None:
        if not callable(log):
            raise TypeError("仪器端口管理器必须显式注入日志回调")
        self._log = log
        self._instrument_ctrl: Any = None
        self._unreleased_ports: list[Any] = []
        # 端口与创建它的冻结运行身份成对保存；恢复不能验证另一套设备。
        self._port_runs: list[tuple[Any, Any]] = []
        # 同一对象被登记为不同运行的来源时，身份不可判定；恢复必须拒绝它。
        self._conflicting_ports: list[Any] = []

    @property
    def current_port(self) -> Any:
        return self._instrument_ctrl

    @current_port.setter
    def current_port(self, port: Any) -> None:
        """迁移期兼容直接赋值；生产交接使用 :meth:`install_port`。"""
        if self._instrument_ctrl is not None and self._instrument_ctrl is not port:
            self._forget_port_run(self._instrument_ctrl)
        self._instrument_ctrl = port
        if port is not None:
            self._bind_port_run(port, None)

    def install_port(self, port: Any, *, run: Any = None) -> bool:
        """接管端口及其运行来源；已有当前端口时拒绝覆盖。"""
        if port is None or self._instrument_ctrl is not None:
            return False
        self._instrument_ctrl = port
        self._bind_port_run(port, run)
        return True

    def _bind_port_run(self, port: Any, run: Any) -> None:
        if any(existing is port for existing in self._conflicting_ports):
            return
        for index, (existing, bound_run) in enumerate(self._port_runs):
            if existing is not port:
                continue
            if run is not None and bound_run is not None and bound_run is not run:
                # 同一个端口对象不可能同时由两次运行创建：来源冲突按“不明”处理。
                # 绝不能按最后一次调用者覆盖，否则恢复会替另一份运行作安全证明。
                self._conflicting_ports.append(port)
                self._port_runs[index] = (port, None)
                self._log(
                    "同一端口对象出现不同冻结运行来源；按来源不明处理，"
                    "请人工确认设备身份"
                )
            elif run is not None and bound_run is None:
                self._port_runs[index] = (port, run)
            return
        self._port_runs.append((port, run))

    def port_run(self, port: Any) -> Any:
        """返回端口对应的冻结运行身份；未知或来源冲突时返回 None。"""
        if any(existing is port for existing in self._conflicting_ports):
            return None
        for existing, run in self._port_runs:
            if existing is port:
                return run
        return None

    def recovery_run_candidate(self) -> tuple[Any, bool]:
        """返回未决端口共同对应的运行；来源未知或混杂时拒绝恢复。"""
        runs = [self.port_run(port) for port in self._unreleased_ports]
        if not runs or any(run is None for run in runs):
            return None, False
        first = runs[0]
        return first, all(run is first for run in runs)

    def take_current_port(self) -> Any:
        """取走当前端口引用；调用方在关闭结果确认前必须继续持有它。"""
        port = self._instrument_ctrl
        self._instrument_ctrl = None
        return port

    def settle_current_port(self) -> bool | None:
        """返回阶段是否可复用；``None`` 表示调用方必须完整关闭当前端口。

        管理器不解除测量 controller 的引用，也不决定关闭后的运行状态，只保留当前
        端口供协调器按原有顺序解除引用并执行完整关闭。
        """
        port = self._instrument_ctrl
        if port is None:
            return True
        errors = settle_instrument_stage(port)
        if errors is None:
            self._log("仪器端口没有阶段结算入口；按完整关闭处理，下一阶段需要重新连接")
            return None
        if errors:
            self._log("阶段结束安全清理失败: " + describe_cleanup_errors(errors))
            return None
        self._log("阶段完成，仪器端口已确认安全并保留供下一阶段复用")
        return True

    def close_port(
        self, port: Any, *, failure_message: str = "仪器清理失败", run: Any = None
    ) -> bool:
        """关闭端口；失败时按对象身份及其运行来源登记。"""
        errors = close_instrument_port(port)
        if not errors:
            self.forget_unreleased_port(port)
            return True
        self._log(f"{failure_message}: {describe_cleanup_errors(errors)}")
        self.remember_unreleased_port(port, run=run)
        return False

    def remember_unreleased_port(self, port: Any, *, run: Any = None) -> None:
        """按对象身份收管未确认关闭的端口，并保留其冻结运行来源。"""
        if port is None:
            return
        self._bind_port_run(port, run)
        if not any(existing is port for existing in self._unreleased_ports):
            self._unreleased_ports.append(port)

    def forget_unreleased_port(self, port: Any) -> None:
        """移除同一对象身份的未决记录。"""
        self._unreleased_ports = [
            existing for existing in self._unreleased_ports if existing is not port
        ]
        self._forget_port_run(port)

    def _forget_port_run(self, port: Any) -> None:
        self._port_runs = [item for item in self._port_runs if item[0] is not port]
        self._conflicting_ports = [
            existing for existing in self._conflicting_ports if existing is not port
        ]

    @property
    def unreleased_ports(self) -> tuple[Any, ...]:
        """未决清单快照；外部不能绕过管理器增删引用。"""
        return tuple(self._unreleased_ports)

    def replace_unreleased_ports(self, ports: Iterable[Any]) -> None:
        """迁移期兼容整体赋值；保留仍存在端口的已知来源并按身份去重。"""
        retained = tuple(ports)
        self._unreleased_ports = []
        self._port_runs = [item for item in self._port_runs if any(item[0] is port for port in retained)]
        self._conflicting_ports = [
            existing
            for existing in self._conflicting_ports
            if any(existing is port for port in retained)
        ]
        for port in retained:
            self.remember_unreleased_port(port)

    def has_unreleased_ports(self) -> bool:
        return bool(self._unreleased_ports)

    def unreleased_port_count(self) -> int:
        return len(self._unreleased_ports)

    def retry_unreleased_ports(self) -> bool:
        """重试未决清理；只返回是否全部完成，不修改运行或 pending 状态。"""
        remaining = []
        for port in tuple(self._unreleased_ports):
            retry = getattr(port, "retry_held_power_shutdown", None)
            try:
                if retry is not None:
                    retry()
                errors = close_instrument_port(port)
            except (RuntimeError, OSError, ValueError) as error:
                errors = (error,)
            if errors:
                remaining.append(port)
                self._log("未决仪器清理仍失败: " + describe_cleanup_errors(errors))
            else:
                self._forget_port_run(port)
        self._unreleased_ports = remaining
        return not remaining

    def release_stale_ports_after_recovery(self, recovered_run: Any) -> bool:
        """只清除本次恢复验证过的同一运行端口；未知或其他运行继续阻断。

        同一冻结运行的新会话已确认安全后，旧 transport 的释放失败不再重新判为
        未知；但它绝不能替另一份运行或来源不明的端口作安全证明。
        """
        if recovered_run is None:
            return False
        remaining = []
        for port in tuple(self._unreleased_ports):
            if self.port_run(port) is not recovered_run:
                remaining.append(port)
                continue
            errors = close_instrument_port(port)
            if errors:
                self._log("恢复后释放旧仪器会话未确认: " + describe_cleanup_errors(errors))
            self._forget_port_run(port)
        self._unreleased_ports = remaining
        return not remaining


def close_instrument_port(port: Any) -> tuple[BaseException, ...]:
    """关闭仪器端口并返回**未能完成的清理错误**。

    空元组表示已确认释放。设备适配器的 ``close_all()`` 会返回逐项错误而不是保证
    抛出，因此只判断异常会把“RF 未确认关闭 / 电源仍在输出”当成成功，这里必须
    把返回值一并收敛成错误元组；调用方据此决定是否保留端口引用以便重试。
    """
    if port is None:
        return ()
    close_all = getattr(port, "close_all", None)
    if close_all is not None:
        try:
            return _cleanup_errors(close_all(close_rf=True))
        except Exception as failure:  # noqa: BLE001 - 清理异常必须进入记录，不能让界面崩溃
            return (failure,)
    safe_shutdown = getattr(port, "safe_shutdown", None)
    if safe_shutdown is not None:
        try:
            return _cleanup_errors(safe_shutdown())
        except Exception as failure:  # noqa: BLE001 - 同上
            return (failure,)
    # 没有关闭入口：没有已知资源需要释放，但也如实返回“无需释放”。
    return ()


def settle_instrument_stage(port: Any) -> tuple[BaseException, ...] | None:
    """把成功结束的阶段端口带回可复用状态。

    返回空元组表示已确认可以复用；非空元组表示阶段结算失败；``None`` 表示端口
    没有阶段结算入口——无法确认输出已经关闭，调用方必须按完整关闭处理，绝不能把
    “没有报错”当成可以复用。
    """
    if port is None:
        return ()
    end_stage = getattr(port, "end_stage", None)
    if not callable(end_stage):
        return None
    try:
        end_stage()
    except Exception as failure:  # noqa: BLE001 - 结算失败必须进入关闭流程，不能从 Qt 槽抛出
        return (failure,)
    return ()


def _cleanup_errors(result: Any) -> tuple[BaseException, ...]:
    """把 ``close_all()`` 的返回值收敛成错误元组（``None`` 视为无错误）。"""
    if result is None:
        return ()
    if isinstance(result, BaseException):
        return (result,)
    try:
        items = tuple(result)
    except TypeError:
        return (RuntimeError(f"端口关闭返回了无法判定的结果: {result!r}"),)
    errors: list[BaseException] = []
    for item in items:
        if item is None:
            continue
        errors.append(item if isinstance(item, BaseException) else RuntimeError(str(item)))
    return tuple(errors)


def describe_cleanup_errors(errors: Iterable[BaseException]) -> str:
    """把清理错误列表写成一行可读文本，供日志与界面提示使用。"""
    parts = []
    for error in errors:
        detail = str(error)
        parts.append(
            f"{type(error).__name__}: {detail}" if detail else type(error).__name__
        )
    return "；".join(parts)


__all__ = [
    "InstrumentPortManager",
    "close_instrument_port",
    "describe_cleanup_errors",
    "settle_instrument_stage",
]
