"""Window-side routing from the Qt Quick result picker to stage loaders."""

from ..stage_result_selection import (
    load_amplifier_cable_loss,
    load_amplifier_driver_mapping,
    load_cable_loss_result,
    load_driver_mapping_cable_loss,
)
from PySide6.QtGui import QGuiApplication


class StageResultSelectionBinding:
    def _bind_stage_start_guards(self):
        """把当前运行的 manifest 门禁接入 Widgets 页面启动 Facade。"""
        for page in (self.cable_loss_page, self.driver_mapping_page, self.amplifier_page):
            setter = getattr(
                getattr(page, "_start_facade", None), "set_stage_start_reason_provider", None
            )
            if callable(setter):
                setter(self.coordinator.measurement_session.measurement_stage_start_reason)

    def _load_cable_loss_result(self):
        _open_result_picker(self,
            "选择线损测量结果", "cable_loss_results_dir",
            lambda path=None: load_cable_loss_result(self, path),
        )

    def _load_driver_mapping_cable_loss(self):
        _open_result_picker(self,
            "选择驱动映射使用的线损测量结果", "cable_loss_results_dir",
            lambda path=None: load_driver_mapping_cable_loss(self, path),
        )

    def _load_amplifier_cable_loss(self):
        _open_result_picker(self,
            "选择主功放使用的线损测量结果", "cable_loss_results_dir",
            lambda path=None: load_amplifier_cable_loss(self, path),
        )

    def _load_amplifier_driver_mapping(self):
        _open_result_picker(self,
            "选择主功放使用的驱动映射结果", "driver_mapping_results_dir",
            lambda path=None: load_amplifier_driver_mapping(self, path),
        )



def _open_result_picker(window, title, directory_name, loader):
    coordinator = getattr(window, "coordinator", None)
    picker = getattr(window, "stage_result_picker", None)
    if coordinator is None or picker is None or QGuiApplication.platformName() == "offscreen":
        loader()
        return
    directory = getattr(coordinator.measurement_session.current_result_paths(), directory_name)
    window._pending_stage_result_loader = loader
    picker.open(title, directory)


def dispatch_selected_result(window, path):
    loader, window._pending_stage_result_loader = window._pending_stage_result_loader, None
    if loader is not None:
        loader(path)
