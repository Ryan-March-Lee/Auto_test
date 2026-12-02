"""Capture the production rack page at fixed states and animation times."""

from unittest.mock import patch

from PySide6.QtCore import QEasingCurve, QObject, QPoint, QPointF, QRectF

from presentation.qt import rack_overview_page as rack_page
from tests.support.quick_controls import click_quick_control, quick_control


def capture_rack_states(frontend, window, wizard, output, pump, run_discovery, continue_from_discovery):
    qml = frontend == "qml"
    rack = window.rack_page if not qml else None
    states, frames = {}, {}

    def control(name):
        return quick_control(window, name)

    def rect(item):
        if qml:
            return item.mapRectToScene(QRectF(0, 0, item.width(), item.height()))
        return QRectF(item.mapTo(window, QPoint()), item.size())

    def grab(name):
        pump(5)
        path = output / f"rack-{name}-{frontend}.png"
        image = window.grabWindow() if qml else window.grab()
        if image.isNull() or not image.save(str(path)):
            raise RuntimeError(f"Could not save {path}")
        return path.name

    def geometry(slots, supplies):
        if qml:
            root = control("rackOverviewRoot")
            result = {
                "title": rect(control("rackTitle")), "back": rect(control("rackBack")),
                "next": rect(control("rackNext")), "actions": rect(control("rackOverviewActions")),
                "viewport": root.mapRectToScene(root.property("boardRect")),
                "signal": rect(control("rackSignalSource")),
                "spectrum": rect(control("rackSpectrumAnalyzer")),
                "arrow": rect(control("rackArrow")),
                "dut": rect(control("rackDut")), "tray": rect(control("rackTray")),
            }
            if control("rackDriver").isVisible():
                result["driver"] = rect(control("rackDriver"))
            result.update({f"slot{i}": rect(control(f"rackSlot{i}")) for i in range(9)})
            result.update({supply: rect(control(("slot_" if supply in slots else "tray_") + supply))
                           for supply in supplies})
        else:
            board = rack.board
            scale, offset = board._transform()
            offset += QPointF(board.mapTo(window, QPoint()))

            def design(bounds):
                return QRectF(offset + bounds.topLeft() * scale, bounds.size() * scale)

            module = rack_page
            result = {"title": rect(rack.title_label), "back": rect(rack.back_btn),
                      "next": rect(rack.next_btn), "actions": rect(rack._actions_row),
                      "viewport": rect(rack._board_slot), "tray": design(board._tray_band())}
            side = QRectF(module._CARD_MARGIN, module._CARD_TOP, module.CARD_WIDTH, module.CARD_HEIGHT)
            result.update(signal=design(side), spectrum=design(side.translated(
                module._DESIGN_WIDTH - 2 * module._CARD_MARGIN - module.CARD_WIDTH, 0)))
            result.update({f"slot{i}": design(bounds) for i, bounds in enumerate(board._slot_rects())})
            result.update({label.lower(): design(bounds) for label, bounds in board._amplifiers()})
            result["arrow"] = design(QRectF(module._CENTER_X - module._ARROW_WIDTH / 2,
                                           module._ARROW_TOP, module._ARROW_WIDTH, module._ARROW_HEIGHT))
            result.update({supply: design(board._tile_rect(supply)) for supply in rack.power_supply_ids()})
        return {key: list(bounds.getRect()) for key, bounds in result.items()}

    def record_state(name, slots, supplies):
        enabled = control("rackNext").isEnabled() if qml else rack.next_btn.isEnabled()
        states[name] = {"file": grab(name), "slots": slots, "nextEnabled": enabled,
                        "rectangles": geometry(slots, supplies)}

    def capture_state(name, slots):
        supplies = ("DP8B1519", "DP8B0885")
        if qml:
            for supply in supplies:
                wizard.rack.place(supply, -1)
            for supply, slot in slots.items():
                wizard.rack.place(supply, slot)
            actual = wizard.rack.slots()
        else:
            rack.set_slot_assignments(slots)
            actual = rack.slot_assignments()
        enabled = control("rackNext").isEnabled() if qml else rack.next_btn.isEnabled()
        if actual != slots or enabled != (len(slots) == 2):
            raise RuntimeError(f"Unexpected rack state: {actual}, next={enabled}")
        record_state(name, actual, supplies)

    capture_state("tray", {})
    capture_state("partial", {"DP8B1519": 4})
    capture_state("placed", {"DP8B1519": 0, "DP8B0885": 1})

    def capture_flight(direction):
        duration = rack_page._TRANSITION_MS
        if qml:
            overlay = control("wizardCardTransition")
            clock = overlay.findChild(QObject, "wizardCardFlightClock")
            if not overlay.property("running") or overlay.property("moveDuration") != duration:
                raise RuntimeError(f"QML {direction} flight did not start")
            clock.setProperty("paused", True)
            if not clock.property("paused"):
                raise RuntimeError("Cannot pause the QML flight clock")
        else:
            animation = rack.board._animation
            if not rack.transition_running() or animation.duration() != duration:
                raise RuntimeError(f"Widgets {direction} flight did not start")
            animation.pause()
        easing = QEasingCurve(QEasingCurve.Type.OutCubic)
        for ms in (0, 160, 350, 600):
            progress = easing.valueForProgress(ms / duration)
            if qml:
                overlay.setProperty("progress", progress)
            else:
                animation.setCurrentTime(ms)
            frames[f"{direction}-{ms:03}"] = {
                "file": grab(f"{direction}-{ms:03}"), "elapsedMs": ms, "progress": progress,
            }
        if qml:
            wizard.motionEnabled = False
        else:
            rack.finish_transition()
        pump(10)
        frames[f"{direction}-end"] = {"file": grab(f"{direction}-end"),
                                       "elapsedMs": duration, "progress": 1}

    if qml:
        wizard.motionEnabled = True
        click_quick_control(window, "rackBack")
    else:
        rack.back_btn.click()
    capture_flight("return")
    if qml:
        if wizard.page != "discovery":
            raise RuntimeError("QML return did not settle on discovery")
        wizard.motionEnabled = True
        click_quick_control(window, "discoveryApply")
    else:
        if window.view_stack.currentWidget() is not window.connection_page:
            raise RuntimeError("Widgets return did not settle on discovery")
        window.connection_page.request_next()
    pump(10)
    capture_flight("entry")
    capture_state("placed", {"DP8B1519": 0, "DP8B0885": 1})

    if qml:
        wizard.motionEnabled = True
        click_quick_control(window, "rackNext")
        root = control("rackOverviewRoot")
        clock = root.findChild(QObject, "rackFinishClock")
        if not root.property("leavingNext") or not clock.setProperty("paused", True):
            raise RuntimeError("QML rack fade did not start or could not be paused")
    else:
        rack.next_btn.click()
        clock = rack._next_animation
        if not rack.next_transition_running():
            raise RuntimeError("Widgets rack fade did not start")
        clock.pause()
    duration = rack_page._FINISH_MS
    easing = QEasingCurve(QEasingCurve.Type.OutCubic)
    for ms in (0, 100, 200):
        progress = easing.valueForProgress(ms / duration)
        if qml:
            root.setProperty("finishProgress", progress)
        else:
            clock.setCurrentTime(ms)
        frames[f"next-{ms:03}"] = {"file": grab(f"next-{ms:03}"),
                                     "elapsedMs": ms, "progress": progress}
    if qml:
        wizard.motionEnabled = False
        if wizard.page != "power" or control("wizardCardTransition").property("running"):
            raise RuntimeError("QML fade interruption did not settle on power")
    else:
        rack.finish_transition()
        window.power_page.finish_card_morph()
        if window.view_stack.currentWidget() is not window.power_page:
            raise RuntimeError("Widgets fade interruption did not settle on power")
    frames["next-end"] = {"file": grab("next-end"), "elapsedMs": duration, "progress": 1}

    if qml:
        wizard.returnToWelcome()
    else:
        window._return_to_welcome()
    run_discovery(False)
    continue_from_discovery()
    capture_state("direct-drive", {"DP8B1519": 0, "DP8B0885": 1})
    if "driver" in states["direct-drive"]["rectangles"]:
        raise RuntimeError(f"Unexpected Driver in the direct-drive {frontend} rack")

    if qml:
        wizard.returnToWelcome()
        snapshot, = wizard.coordinator.configuration_snapshots.list()
        wizard.load_snapshot(snapshot)
        click_quick_control(window, "configurationBack")
        click_quick_control(window, "powerBack")
        if wizard.page != "rack" or wizard.rack.state["editable"]:
            raise RuntimeError("QML Mock snapshot did not produce a read-only rack")
        slots = wizard.rack.slots()
    else:
        window._return_to_welcome()
        snapshot, = window.coordinator.configuration_snapshots.list()
        with patch("presentation.qt.configuration_snapshot_actions.choose_configuration_snapshot",
                   return_value=snapshot):
            window.load_configuration_from_welcome()
        window._return_to_power_configuration()
        window.power_page.back_btn.click()
        if window.view_stack.currentWidget() is not rack or not window.coordinator.is_mock_mode():
            raise RuntimeError("Widgets Mock snapshot did not reach the rack")
        slots = rack.slot_assignments()
    record_state("mock-snapshot", slots, slots)
    return {"states": states, "frames": frames, "flightDurationMs": rack_page._TRANSITION_MS}


def compare_rack_states(widgets, qml):
    comparisons = {}
    for name, reference in widgets["rackParity"]["states"].items():
        candidate = qml["rackParity"]["states"][name]
        for field in ("slots", "nextEnabled"):
            if reference[field] != candidate[field]:
                raise RuntimeError(f"Rack {field} differs in {name}")
        left, right = reference["rectangles"], candidate["rectangles"]
        if left.keys() != right.keys():
            raise RuntimeError(f"Rack geometry keys differ: {left.keys()} / {right.keys()}")
        deltas = {key: [round(b - a, 3) for a, b in zip(left[key], right[key])] for key in left}
        largest = max(abs(delta) for rect in deltas.values() for delta in rect)
        comparisons[name] = {"deltas": deltas, "maximumDelta": largest, "withinTwoPixels": largest <= 2}
    return comparisons
