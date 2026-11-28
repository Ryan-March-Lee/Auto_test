"""Local Qt Quick window loader for the independent wizard assembly."""

from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow

from ..window_geometry import fit_window_to_screen

CONFIGURATION_WINDOW = Path(__file__).resolve().with_name("ConfigurationWindow.qml")


def load_application_window(initial_properties: dict, *, source=CONFIGURATION_WINDOW, plots=()):
    """Return the owning engine and its hidden (already positioned) root window."""
    engine = QQmlApplicationEngine()
    for plot in plots:
        plot.register_provider(engine)
    diagnostics = []

    def capture(errors):
        diagnostics.extend(error.toString() for error in errors)

    engine.warnings.connect(capture)
    try:
        engine.setInitialProperties(initial_properties)
        url = QUrl.fromLocalFile(str(Path(source).resolve()))
        engine.load(url)
        roots = engine.rootObjects()
        if len(roots) != 1 or not isinstance(roots[0], QQuickWindow):
            detail = "\n".join(diagnostics) or "expected one ApplicationWindow"
            raise RuntimeError(f"Unable to load {url.toLocalFile()}:\n{detail}")
    finally:
        engine.warnings.disconnect(capture)
    window = roots[0]
    fit_window_to_screen(window)
    return engine, window
