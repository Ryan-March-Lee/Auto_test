"""Independent wizard composition; not a launcher entry point."""

import logging

from PySide6.QtCore import QObject, Property, Signal, Slot

from ..application_coordinator import ApplicationCoordinator
from ..composition import build_configuration_snapshot_repository, build_mock_data_paths, default_paths
from ..test_mode import apply_test_mode
from ..theme import PAGE_CONTENT_MAX_WIDTH, TOKENS
from .application_window import load_application_window
from .welcome import WelcomeBinding

_LOG = logging.getLogger(__name__)
WIZARD_THEME = {**TOKENS, "contentWidth": PAGE_CONTENT_MAX_WIDTH}


class ConfigurationWizard(QObject):
    pageChanged = Signal()
    motionChanged = Signal()
    sessionReset = Signal()

    def __init__(self, coordinator):
        super().__init__()
        self.coordinator = coordinator
        self.welcome = WelcomeBinding(None, self)
        self.welcome.modeSelected.connect(self.start_session)
        self._page = "welcome"
        self._motion_enabled = True

    @Property(str, notify=pageChanged)
    def page(self):
        return self._page

    def show_page(self, page):
        if page != self._page:
            self._page = page
            self.pageChanged.emit()

    @Property(bool, notify=motionChanged)
    def motionEnabled(self):
        return self._motion_enabled

    @motionEnabled.setter
    def motionEnabled(self, enabled):
        if enabled != self._motion_enabled:
            self._motion_enabled = enabled
            self.motionChanged.emit()

    def reset_measurement_projection(self):
        self.coordinator.clear_realtime_data()
        self.sessionReset.emit()

    @Slot(bool)
    def start_session(self, driver_enabled):
        if self._page != "welcome":
            return
        coordinator = self.coordinator
        config = apply_test_mode(dict(coordinator.load_configuration()), driver_enabled)
        coordinator.config = config
        self.reset_measurement_projection()
        coordinator.begin_device_selection()
        self.show_page("discovery")

    @Slot()
    def returnToWelcome(self):
        if self._page != "welcome" and self.coordinator.abandon_current_session():
            self.reset_measurement_projection()
            self.show_page("welcome")


def build_configuration_window(*, paths=None, config_path=None):
    paths = paths or default_paths()
    coordinator = ApplicationCoordinator(
        paths=paths, config_path=config_path,
        log=_LOG.info, warn=lambda title, message: _LOG.warning("%s: %s", title, message),
        error=_LOG.error,
        configuration_snapshots=build_configuration_snapshot_repository(paths),
        mock_paths=build_mock_data_paths(paths),
    )
    wizard = ConfigurationWizard(coordinator)
    engine, window = load_application_window({
        "wizard": wizard, "welcomeForm": wizard.welcome, "tokens": WIZARD_THEME,
    })
    return engine, window, wizard
