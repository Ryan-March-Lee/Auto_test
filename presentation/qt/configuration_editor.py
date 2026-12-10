"""两个配置页共享一份编辑草稿的装配器（步骤 13）。

``TestConfigurationPage`` 拥有测试参数、设备连接与运行入口，``PowerConfigurationPage``
拥有电源参数、上电计划与漏极。窗口把两个页面实例交给本模块，由它统一：

- 连接“设备绑定写回”这一跨页派生事件；
- 把同一份文档回填到两页、同期切换测试模式、汇总 dirty、统一标记保存成功；
- 在最终动作期间同时禁用两页。

回填由模块级 :func:`apply_config_to_pages` 完成：两页要么都接受新草稿，要么都回到
调用前的读数，不会停在“测试配置页已是新配置、电源页还是旧配置”的中间状态；运行快照的
回填也复用同一入口。

编辑器通过页面的读写接口，把测试配置和电源片段同步到同一个 ConfigurationViewModel。
配置读取、校验、共享草稿与持久化由 ConfigurationEditingController 执行；运行冻结仍由
ApplicationCoordinator 执行。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable, Iterable

from .config_projection import ConfigBackfillError

__all__ = ["ConfigurationEditor", "apply_config_to_pages"]


def apply_config_to_pages(
    pages: Iterable[Any],
    config: Any,
    *,
    log: Callable[[str], Any] | None = None,
) -> None:
    """把同一份编辑草稿确定性回填到多个配置页：全部成功或全部回滚。

    两个配置页共享一份草稿，回填不能停在“前一页已是新配置、后一页还是旧配置”的
    中间状态。调用前先拒绝非对象输入（否则会先回填第一页才失败），再为每页保存
    当前控件读数；任一页回填失败时，把已经回填的页恢复到调用前的读数，然后把失败
    继续抛给调用方。回滚失败不吞掉原异常，只额外记录，避免掩盖真正原因。
    """
    targets = [page for page in pages if page is not None]
    if not targets:
        return
    if not isinstance(config, dict):
        raise ConfigBackfillError(
            "冻结配置必须是 JSON 对象（dict），无法确定性地回填配置页"
        )
    # 快照失败时还没有任何页面被改写，直接抛出即可，界面仍是调用前的一致状态。
    snapshots = []
    for page in targets:
        capture = getattr(page, "capture_edit_state", None)
        restore = getattr(page, "restore_edit_state", page.apply_config)
        snapshots.append((restore, capture() if capture else page.build_config()))
    try:
        for page in targets:
            page.apply_config(config)
    except ConfigBackfillError:
        # 只把可识别的回填失败当成“应回滚”的事务结果；其它异常是程序缺陷，照常
        # 抛出，不能用回滚逻辑掩盖真正的失败原因。
        rollback_failures = []
        for page, (restore, snapshot) in zip(targets, snapshots):
            try:
                restore(snapshot)
            except ConfigBackfillError as failure:
                rollback_failures.append(f"{type(page).__name__}: {failure}")
        if rollback_failures and log is not None:
            log("配置页回填回滚失败: " + "；".join(rollback_failures))
        raise


class ConfigurationEditor:
    """把测试配置页与独立电源页装配成一份共享编辑状态。"""

    def __init__(
        self,
        test_config_page: Any,
        power_page: Any | None = None,
        *,
        log: Callable[[str], Any] | None = None,
    ) -> None:
        self.test_config_page = test_config_page
        self.power_page = power_page
        self._log = log
        self.read_only_reason: str | None = None
        self.finalizing = False
        self._updating = False
        self.view_model = getattr(test_config_page, "view_model", None)
        if self.view_model is not None:
            test_config_page.shared_editing = True
        self._connect()
        self.mark_clean()

    def pages(self) -> list[Any]:
        """当前存在的配置页（测试配置页在前）。"""
        return [
            page
            for page in (self.test_config_page, self.power_page)
            if page is not None
        ]

    def contains(self, widget: Any) -> bool:
        return widget is not None and widget in self.pages()

    def _connect(self) -> None:
        page, power = self.test_config_page, self.power_page
        if page is not None and power is not None:
            page.device_selection_finished.connect(self._refresh_power_bindings)
            power.validation_failed.connect(self._report_power_error)
            loaded = getattr(power, "configuration_loaded", None)
            if loaded is not None:
                loaded.connect(self.refresh)
        for target, name in ((page, "form_changed"), (power, "fragment_changed")):
            signal = getattr(target, name, None)
            if signal is not None:
                signal.connect(self.refresh)
        input_changed = getattr(power, "input_changed", None)
        if input_changed is not None:
            input_changed.connect(self.refresh)

    def _report_power_error(self, message: str) -> None:
        if self._log is not None:
            self._log(f"电源配置校验失败: {message}")
        show_error = getattr(self.test_config_page, "show_power_validation_error", None)
        if callable(show_error):
            show_error(message)

    def _refresh_power_bindings(self, result: Any = None, _message: str = "") -> None:
        """绑定整批写入后刷新电源页。"""
        power = self.power_page
        if power is None or (result is not None and not result.ok):
            return
        with self._batch():
            power.apply_device_bindings(getattr(self.test_config_page, "device_bindings", {}))
        self.refresh()

    # ---- 页面状态 -----------------------------------------------------------

    def apply_config(self, config: Any) -> None:
        try:
            with self._batch():
                apply_config_to_pages(self.pages(), config, log=self._log)
        except ConfigBackfillError:
            self.refresh()
            raise
        else:
            self.mark_clean()

    @contextmanager
    def _batch(self):
        was_updating = self._updating
        self._updating = True
        try:
            yield
        finally:
            self._updating = was_updating

    def build_config(self, base=None):
        page = self.test_config_page
        reading = page.read_configuration_form(base)
        config = reading.document
        if self.power_page is not None:
            config = self.power_page.build_config(config)
        self.view_model.set_input_errors(self.input_errors(edited_only=True))
        self.view_model.update_form(config, bindings=page.device_bindings)
        self.view_model.update_test_parameters(reading.test_parameters)
        return config

    def input_errors(self, *, edited_only: bool = False) -> dict[str, str]:
        errors = {}
        for page in self.pages():
            reader = getattr(page, "input_errors", None)
            if edited_only:
                reader = getattr(page, "edited_input_errors", reader)
            if callable(reader):
                errors.update(reader())
        return errors

    def refresh(self) -> None:
        if self.view_model is not None and not self._updating:
            self.build_config()

    def set_test_mode(self, enabled: bool) -> None:
        was_dirty = self.is_dirty()
        with self._batch():
            for page in self.pages():
                page.set_test_mode(enabled)
        self.refresh()
        if not was_dirty and self.view_model is not None:
            self.view_model.mark_clean()

    def is_dirty(self) -> bool:
        dirty = any(page.is_dirty() for page in self.pages())
        self.refresh()
        return dirty or (self.view_model is not None and self.view_model.dirty)

    def mark_clean(self) -> None:
        for page in self.pages():
            mark_clean = getattr(page, "mark_clean", None)
            if callable(mark_clean):
                mark_clean()
        self.refresh()
        if self.view_model is not None:
            self.view_model.mark_clean()

    def set_read_only(self, reason: str | None, *, simulation_reason: str | None = None) -> None:
        """两页一起切换只读；原因由协调器的 authoring 版本门禁给出。"""
        reason = (reason or "").strip() or None
        self.read_only_reason = reason
        for page in self.pages():
            setter = getattr(page, "set_read_only", None)
            if callable(setter):
                setter((reason or simulation_reason) if page is self.power_page else reason)
        setter = getattr(self.test_config_page, "set_simulation_mode", None)
        if callable(setter):
            setter(simulation_reason is not None, simulation_reason)

    def set_finalizing(self, active: bool) -> None:
        self.finalizing = bool(active)
        for page in self.pages():
            set_finalizing = getattr(page, "set_finalizing", None)
            if callable(set_finalizing):
                set_finalizing(active)
