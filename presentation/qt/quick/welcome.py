"""Welcome screen intents for the existing configuration wizard."""

from PySide6.QtCore import QObject, Property, QUrl, Signal, Slot

from ..theme import WELCOME_BACKGROUND_FILE


class WelcomeBinding(QObject):
    modeSelected = Signal(bool)
    loadRequested = Signal()

    def __init__(self, page, parent):
        super().__init__(parent)
        self._active = page.isVisible if page is not None else lambda: True
        if page is not None:
            self.modeSelected.connect(page.mode_selected.emit)
            self.loadRequested.connect(page.load_config_requested.emit)

    @Property(QUrl, constant=True)
    def background(self):
        return QUrl.fromLocalFile(str(WELCOME_BACKGROUND_FILE))

    @Slot(bool)
    def chooseMode(self, driver):
        if self._active():
            self.modeSelected.emit(driver)

    @Slot()
    def load(self):
        if self._active():
            self.loadRequested.emit()
