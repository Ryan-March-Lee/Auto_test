"""Qt Quick bindings shared by the welcome page and configuration hosts."""

from PySide6.QtCore import Qt

from .host import QuickHost


def mount_form(page, component, adapter):
    host = QuickHost(page)
    host.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    binding = adapter(page, host)
    # 主题由 QuickHost 统一注入（quick_theme），这里不再各传一份只有颜色令牌的字典。
    host.load_component(component, {"form": binding})
    return host, binding
