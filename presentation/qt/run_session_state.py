"""运行会话的内存状态对象。

这里只保存运行身份、待提交所有权与最终化标志，不持有配置草稿、仪器端口或
worker。待提交引用与 ``created_here`` 必须成对登记、成对清除；补偿失败时保留
两者，调用方可在现场清理完成后按同一份待提交身份重试。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass
class RunSessionState:
    """协调器内的运行会话状态；事务分支仍由协调器编排。"""

    _prepared_run: Any = None
    _background_run: Any = None
    _pending_run: Any = None
    _pending_run_created_here: bool = False
    _saved_configuration_pending: bool = False
    _reconnecting: bool = False
    _connection_cancelling: bool = False

    @property
    def prepared_run(self) -> Any:
        return self._prepared_run

    @prepared_run.setter
    def prepared_run(self, run: Any) -> None:
        self._prepared_run = run

    @property
    def background_run(self) -> Any:
        return self._background_run

    @background_run.setter
    def background_run(self, run: Any) -> None:
        self._background_run = run

    @property
    def pending_run(self) -> Any:
        return self._pending_run

    @property
    def pending_run_created_here(self) -> bool:
        return self._pending_run_created_here

    def register_pending(self, run: Any, *, created_here: bool) -> None:
        """原子登记待提交运行及其所有权，拒绝覆盖未决身份。"""
        if run is None:
            raise ValueError("待提交运行不能为空")
        if self._pending_run is not None:
            raise RuntimeError("已存在未提交的待提交运行，不能覆盖其身份或所有权")
        self._pending_run = run
        self._pending_run_created_here = bool(created_here)

    def set_pending_created_here(self, created_here: bool) -> None:
        """迁移期单独修正已登记 pending 的所有权；空 pending 只能保持无所有权。"""
        if self._pending_run is None:
            if created_here:
                raise RuntimeError("没有待提交运行，不能单独设置所有权")
            self._pending_run_created_here = False
            return
        self._pending_run_created_here = bool(created_here)

    def commit_pending(self) -> Any:
        """提交已登记的待提交运行；提交后不存在残留所有权。"""
        if self._pending_run is None:
            raise RuntimeError("没有待提交运行可以提交")
        run = self._pending_run
        self._prepared_run = run
        self._background_run = run
        self.clear_pending()
        return run

    def clear_pending(
        self, *, expected: Any = None, clear_background: bool = False
    ) -> bool:
        """清除待提交引用与所有权；可防止迟到补偿清除新的身份。

        未决补偿失败时不能调用本方法。``expected`` 用于身份校验，避免旧事务误清
        后来登记的另一次运行。清除后台候选只用于本次新建运行已被成功撤销的情况。
        """
        if expected is not None and self._pending_run is not expected:
            return False
        pending = self._pending_run
        self._pending_run = None
        self._pending_run_created_here = False
        if clear_background and pending is not None and self._background_run is pending:
            self._background_run = None
        return True

    @property
    def saved_configuration_pending(self) -> bool:
        return self._saved_configuration_pending

    @saved_configuration_pending.setter
    def saved_configuration_pending(self, pending: bool) -> None:
        self._saved_configuration_pending = bool(pending)

    @property
    def reconnecting(self) -> bool:
        return self._reconnecting

    @reconnecting.setter
    def reconnecting(self, active: bool) -> None:
        self._reconnecting = bool(active)

    @property
    def connection_cancelling(self) -> bool:
        return self._connection_cancelling

    @connection_cancelling.setter
    def connection_cancelling(self, cancelling: bool) -> None:
        self._connection_cancelling = bool(cancelling)

    def finish_reconnect(self) -> bool:
        """返回此前是否正在重连，并清除最终化重连标志。"""
        reconnecting = self._reconnecting
        self._reconnecting = False
        return reconnecting

    def capture_identity(self) -> dict[str, Any]:
        """记录会话身份快照，供仿真提交失败时原样恢复。"""
        return {
            "prepared_run": self._prepared_run,
            "background_run": self._background_run,
            "pending_run": self._pending_run,
            "pending_run_created_here": self._pending_run_created_here,
            "saved_configuration_pending": self._saved_configuration_pending,
            "reconnecting": self._reconnecting,
            "connection_cancelling": self._connection_cancelling,
        }

    def restore_identity(self, snapshot: Mapping[str, Any]) -> None:
        """恢复成对快照；只用于已经撤销本次资源的提交回滚。"""
        pending = snapshot.get("pending_run")
        created_here = bool(snapshot.get("pending_run_created_here", False))
        if pending is None:
            created_here = False
        self._prepared_run = snapshot.get("prepared_run")
        self._background_run = snapshot.get("background_run")
        self._pending_run = pending
        self._pending_run_created_here = created_here
        self._saved_configuration_pending = bool(
            snapshot.get("saved_configuration_pending", False)
        )
        self._reconnecting = bool(snapshot.get("reconnecting", False))
        self._connection_cancelling = bool(snapshot.get("connection_cancelling", False))

    def clear_identity(self) -> None:
        """安全放弃会话后清除全部内存身份与最终化标志，不触碰磁盘。"""
        self._prepared_run = None
        self._background_run = None
        self._pending_run = None
        self._pending_run_created_here = False
        self._saved_configuration_pending = False
        self._reconnecting = False
        self._connection_cancelling = False


__all__ = ["RunSessionState"]
