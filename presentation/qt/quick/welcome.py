"""Welcome screen intents for the existing configuration wizard."""

from PySide6.QtCore import QObject, Property, QUrl, Slot

from ..theme import WELCOME_BACKGROUND_FILE


class WelcomeBinding(QObject):
    def __init__(self, page, parent):
        super().__init__(parent)
        self._page = page

    @Property(QUrl, constant=True)
    def background(self):
        return QUrl.fromLocalFile(str(WELCOME_BACKGROUND_FILE))

    @Slot(bool)
    def chooseMode(self, driver):
        if self._page.isVisible():
            self._page.mode_selected.emit(driver)

    @Slot()
    def load(self):
        if self._page.isVisible():
            self._page.load_config_requested.emit()
