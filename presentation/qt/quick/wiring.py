"""One asynchronous connection-diagram dialog for an independent window."""

from PySide6.QtCore import QObject, Property, Signal, Slot

from ..connection_diagram_model import dialog_size
from .plot import FrameProvider
from .wiring_render import render_wiring


class Wiring(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self._provider = FrameProvider()
        self._revision = 0
        self._open = False
        self._ready = False
        self._title = ""
        self._reason = ""
        self._preferred_height = 280
        self._confirm = None
        coordinator = getattr(parent, "coordinator", None)
        installer = getattr(getattr(coordinator, "gui_data_service", None), "resume_ports_installer", None)
        if callable(installer):
            installer(coordinator)

    def register_provider(self, engine):
        engine.addImageProvider("measurement-wiring", self._provider)

    dialogOpen = Property(bool, lambda self: self._open, notify=changed)
    revision = Property(int, lambda self: self._revision, notify=changed)
    available = Property(bool, lambda self: self._open and not self._reason, notify=changed)
    reason = Property(str, lambda self: self._reason, notify=changed)
    title = Property(str, lambda self: self._title, notify=changed)
    confirmation = Property(bool, lambda self: self._confirm is not None, notify=changed)
    preferredHeight = Property(int, lambda self: self._preferred_height, notify=changed)

    @Property(str, notify=changed)
    def source(self):
        return f"image://measurement-wiring/{self._revision}" if self.available else ""

    def open(self, diagram, title, confirm=None):
        if self._open:
            return False
        figure, frame, reason = render_wiring(diagram)
        if reason and confirm is not None:
            self.parent().wizard.report_warning("无法打开接线确认", reason)
            return False
        if frame is not None:
            self._provider.frame = frame
        self._revision += 1
        self._ready = False
        self._title = title
        self._preferred_height = dialog_size(figure)[1]
        self._reason = reason or ""
        self._confirm = confirm
        self._open = True
        self.changed.emit()
        return True

    def invalidate(self):
        self._confirm = None
        self._ready = False
        if self._open:
            self._open = False
            self.changed.emit()

    @Slot(int, bool)
    def imageReady(self, revision, ready):
        if self._open and revision == self._revision:
            self._ready = ready and self.available

    @Slot(int, bool)
    def finish(self, revision, accepted):
        if not self._open or revision != self._revision or (accepted and not self._ready):
            return
        callback = self._confirm
        if accepted and (self.parent().closing or self.parent().wizard.closeConfirmationOpen):
            return
        self.invalidate()
        if callback is not None:
            callback(accepted)
