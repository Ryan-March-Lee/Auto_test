"""Capture the production power configuration page at fixed states and animation times.

The phase-1 power sign-off needs the same conditions as the rack and measurement
pages: paired Widgets/QML screenshots, critical rectangles, four business states
(empty, bound, direct drive, read-only) and the role-reel / Cal. / card-expand
frames.  The module is imported by the child process that
``tools/capture_qml_widget_baseline.py`` builds, so it must not import Qt widgets
that the QML side does not already load.

The frame values are driven by the declared progress of each animation (700 ms
``OutExpo`` reel, 240 ms ``OutCubic`` calibration, 520 ms ``InOutCubic`` card
expand) so both frontends render the same progress at the same elapsed time.
"""

import copy
from time import monotonic

from PySide6.QtCore import QCoreApplication, QEasingCurve, QEvent, QObject, QPoint, QPointF, QRectF
from PySide6.QtTest import QTest

from tests.support.quick_controls import click_quick_control, quick_control

SUPPLIES = ("DP8B1519", "DP8B0885")
CHANNELS = ("CH1", "CH2")
REEL_MS = 700
CALIBRATION_MS = 240
MORPH_MS = 520
FRAME_TIMES = {
    "reel": (0, 100, 350, REEL_MS),
    "calibration": (0, 100, CALIBRATION_MS),
    "expand": (0, 180, 300, MORPH_MS),
}


def _eased(curve, elapsed_ms, duration_ms):
    return curve.valueForProgress(min(1.0, max(0.0, elapsed_ms / duration_ms)))


def capture_power_states(frontend, window, wizard, output, pump, run_discovery,
                         continue_from_discovery):
    qml = frontend == "qml"
    page = None if qml else window.power_page
    states, frames = {}, {}

    def control(name):
        return quick_control(window, name)

    def rect(item):
        if qml:
            return item.mapRectToScene(QRectF(0, 0, item.width(), item.height()))
        return QRectF(item.mapTo(window, QPoint()), item.size())

    def suppress_stale_overlays():
        """Deliver deferred deletions after a finished card morph.

        The capture harness pumps ``processEvents`` instead of running an event
        loop, which does not deliver ``DeferredDelete``.  Without this the
        overlay stays visible at its old target rectangles and paints stale
        cards over the current wall.
        """
        for _ in range(3):
            QCoreApplication.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
            pump(2)

    def grab(name):
        pump(5)
        path = output / f"power-{name}-{frontend}.png"
        image = window.grabWindow() if qml else window.grab()
        if image.isNull() or not image.save(str(path)):
            raise RuntimeError(f"Could not save {path}")
        return path.name

    def supplies():
        if qml:
            return tuple(wizard.power.supplies)
        return tuple(page.power_config_widgets)

    def coordinator():
        return wizard.coordinator if qml else window.coordinator

    def geometry(current):
        result = {}
        if qml:
            result["title"] = rect(control("powerTitle"))
            result["back"] = rect(control("powerBack"))
            result["next"] = rect(control("powerNext"))
            result["actions"] = rect(control("powerActions"))
            result["wall"] = rect(control("powerScrollView"))
            for name in ("powerReadOnlyNotice",):
                item = control(name)
                if item.isVisible():
                    result[name] = rect(item)
            for supply in current:
                result[supply] = rect(control(f"powerCard_{supply}"))
                for channel in CHANNELS:
                    result[f"{supply}.{channel}.role"] = rect(
                        control(f"{supply}_{channel}_role"))
                    result[f"{supply}.{channel}.calibration"] = rect(
                        control(f"{supply}_{channel}_calibration"))
                    for kind in ("voltage", "current"):
                        result[f"{supply}.{channel}.{kind}Input"] = rect(
                            control(f"{supply}_{channel}_{kind}Input"))
                        result[f"{supply}.{channel}.{kind}Protection"] = rect(
                            control(f"{supply}_{channel}_{kind}Protection"))
                    result[f"{supply}.{channel}.order"] = rect(
                        control(f"{supply}_{channel}_order"))
                    result[f"{supply}.{channel}.delay"] = rect(
                        control(f"{supply}_{channel}_power_on_delayInput"))
        else:
            result["title"] = rect(page.title_label)
            result["back"] = rect(page.back_btn)
            result["next"] = rect(page.next_btn)
            result["actions"] = rect(page._footer_row)
            result["wall"] = rect(page._scroll)
            if page.read_only_notice.isVisible():
                result["powerReadOnlyNotice"] = rect(page.read_only_notice)
            for supply in current:
                card = page.card_wall.supply_card(supply)
                if card is None:
                    raise RuntimeError(f"Widgets power card missing: {supply}")
                result[supply] = rect(card)
                for channel in CHANNELS:
                    result[f"{supply}.{channel}.role"] = rect(
                        card.channel_mode_selector(channel))
                    result[f"{supply}.{channel}.calibration"] = rect(
                        card.calibration_toggle(channel))
                    for kind in ("voltage", "current"):
                        result[f"{supply}.{channel}.{kind}Input"] = rect(
                            card.value_field(channel, kind))
                        result[f"{supply}.{channel}.{kind}Protection"] = rect(
                            card.protection_check(channel, kind))
                    result[f"{supply}.{channel}.order"] = rect(
                        card.order_combo(channel))
                    result[f"{supply}.{channel}.delay"] = rect(
                        card.delay_field(channel))
        return {key: list(bounds.getRect()) for key, bounds in result.items()}

    def facts():
        if qml:
            return {
                "readOnly": bool(wizard.power.state["readOnly"]),
                "driver": bool(wizard.power.state["driver"]),
                "nextEnabled": bool(control("powerNext").isEnabled()),
                "backVisible": bool(control("powerBack").isVisible()),
                "noticeText": str(control("powerReadOnlyNotice").property("text") or ""),
            }
        return {
            "readOnly": bool(page.read_only_notice.isVisible()),
            "driver": bool(page.test_mode_enabled),
            "nextEnabled": bool(page.next_btn.isEnabled()),
            "backVisible": bool(page.back_btn.isVisible()),
            "noticeText": str(page.read_only_notice.text() or ""),
        }

    def record_state(name, current):
        states[name] = {
            "file": grab(name),
            "supplies": list(current),
            "facts": facts(),
            "rectangles": geometry(current),
        }

    def apply_config(document):
        if qml:
            wizard.power.apply_config(document)
        else:
            page.apply_config(document)
        pump(10)

    def return_to_welcome():
        if qml:
            wizard.returnToWelcome()
        else:
            window._return_to_welcome()
        pump(10)

    def set_slots():
        assignments = {"DP8B1519": 0, "DP8B0885": 1}
        if qml:
            for supply in SUPPLIES:
                wizard.rack.place(supply, -1)
            for supply, index in assignments.items():
                wizard.rack.place(supply, index)
            actual = wizard.rack.slots()
        else:
            window.rack_page.set_slot_assignments(assignments)
            actual = window.rack_page.slot_assignments()
        if actual != assignments:
            raise RuntimeError(f"Unexpected rack slots: {actual}")

    def settle_transition():
        pump()
        if not qml:
            return
        overlay = control("wizardCardTransition")
        deadline = monotonic() + 5
        while overlay.property("running") and monotonic() < deadline:
            QTest.qWait(20)
        if overlay.isVisible():
            raise RuntimeError(f"Wizard transition still visible on {wizard.page}")

    def open_power():
        if qml:
            wizard.rack.request("next")
            settle_transition()
            if wizard.page != "power":
                raise RuntimeError(f"QML rack next did not reach power: {wizard.page}")
        else:
            window.rack_page.request_next()
            window.rack_page.finish_transition()
            window.power_page.finish_card_morph()
            if window.view_stack.currentWidget() is not window.power_page:
                raise RuntimeError("Widgets rack next did not reach power")
        pump(10)
        suppress_stale_overlays()

    def channel_item(supply, channel):
        button = control(f"{supply}_{channel}_role")
        node = button
        while node is not None:
            if (node.property("reelPosition") is not None
                    and node.property("calibrationProgress") is not None):
                return node
            node = node.parent()
        raise RuntimeError(f"Cannot resolve the QML channel item for {supply}/{channel}")

    def set_reel(supply, channel, value):
        if qml:
            item = channel_item(supply, channel)
            item.setProperty("animateNext", False)
            item.setProperty("reelPosition", value)
        else:
            card = page.card_wall.supply_card(supply)
            card._set_reel_position(channel, value)

    def set_calibration(supply, channel, value):
        if qml:
            item = channel_item(supply, channel)
            item.setProperty("animateNext", False)
            item.setProperty("calibrationProgress", value)
        else:
            card = page.card_wall.supply_card(supply)
            card._calibration_progress[channel] = float(value)
            card.update()

    def capture_reel():
        curve = QEasingCurve(QEasingCurve.Type.OutExpo)
        for elapsed in FRAME_TIMES["reel"]:
            value = _eased(curve, elapsed, REEL_MS)
            set_reel("DP8B1519", "CH1", value)
            frames[f"reel-{elapsed:03}"] = {
                "file": grab(f"reel-{elapsed:03}"), "elapsedMs": elapsed,
                "progress": round(value, 4),
                "expectReelPosition": round(float(value % 3), 4),
            }
        set_reel("DP8B1519", "CH1", 0.0)

    def capture_calibration():
        curve = QEasingCurve(QEasingCurve.Type.OutCubic)
        for elapsed in FRAME_TIMES["calibration"]:
            value = _eased(curve, elapsed, CALIBRATION_MS)
            set_calibration("DP8B1519", "CH1", value)
            frames[f"calibration-{elapsed:03}"] = {
                "file": grab(f"calibration-{elapsed:03}"), "elapsedMs": elapsed,
                "progress": round(value, 4),
            }
        set_calibration("DP8B1519", "CH1", 0.0)

    def start_expand():
        if qml:
            wizard.motionEnabled = True
            pump()
            wizard.power.request("back")
            pump(10)
            if wizard.page != "rack":
                raise RuntimeError(f"QML power back did not reach rack: {wizard.page}")
            wizard.rack.request("next")
            pump(10)
            overlay = control("wizardCardTransition")
            if not overlay.property("running") or not overlay.property("powerMorph"):
                raise RuntimeError("QML power card expand did not start")
            clock = overlay.findChild(QObject, "wizardCardFlightClock")
            if clock is None or not clock.setProperty("paused", True):
                raise RuntimeError("Cannot pause the QML power morph clock")
            if not clock.property("paused"):
                raise RuntimeError("QML power morph clock did not pause")
            if overlay.property("moveDuration") != MORPH_MS:
                raise RuntimeError(
                    f"Unexpected QML power morph duration: {overlay.property('moveDuration')}")
            return overlay
        page.back_btn.click()
        pump(10)
        if window.view_stack.currentWidget() is not window.rack_page:
            raise RuntimeError("Widgets power back did not reach rack")
        window.rack_page.request_next()
        window.rack_page.finish_transition()
        pump(10)
        if window.view_stack.currentWidget() is not window.power_page:
            raise RuntimeError("Widgets rack next did not reach power")
        if not page.card_morph_running():
            raise RuntimeError("Widgets power card expand did not start")
        overlay = page._card_morph
        overlay._animation.stop()
        return overlay

    def expand_progress(overlay, value):
        if qml:
            overlay.setProperty("progress", value)
        else:
            overlay._on_value(value)

    def capture_expand():
        curve = QEasingCurve(QEasingCurve.Type.InOutCubic)
        overlay = start_expand()
        for elapsed in FRAME_TIMES["expand"]:
            value = _eased(curve, elapsed, MORPH_MS)
            expand_progress(overlay, value)
            frames[f"expand-{elapsed:03}"] = {
                "file": grab(f"expand-{elapsed:03}"), "elapsedMs": elapsed,
                "progress": round(value, 4),
            }
        if qml:
            wizard.motionEnabled = False
            pump(10)
            wizard.motionEnabled = True
            if wizard.page != "power":
                raise RuntimeError(f"QML expand interruption did not settle on power: {wizard.page}")
        else:
            page.finish_card_morph()
        pump(10)
        suppress_stale_overlays()
        frames["expand-end"] = {"file": grab("expand-end"), "elapsedMs": MORPH_MS,
                                "progress": 1.0}

    # 1. Bound: both supplies, every channel OFF.
    suppress_stale_overlays()
    current = supplies()
    if set(current) != set(SUPPLIES):
        raise RuntimeError(f"Unexpected bound supplies: {current}")
    record_state("bound", current)

    # 2. Empty: no bound power supply in either the instruments or the bindings.
    document = coordinator().config
    empty = copy.deepcopy(document)
    instruments = empty.setdefault("instruments", {})
    if isinstance(instruments, dict):
        instruments["power_supplies"] = {}
    bindings = empty.get("device_bindings")
    if isinstance(bindings, dict):
        bindings["power_supplies"] = {}
    apply_config(empty)
    if supplies():
        raise RuntimeError(f"Empty power state kept supplies: {supplies()}")
    suppress_stale_overlays()
    record_state("empty", ())

    def channel_mode(supply, channel):
        if qml:
            return wizard.power.devices[supply]["channels"][channel]["mode"]
        return page.card_wall.supply_card(supply).channel_mode(channel)

    def frames_document():
        """Same business state on both ends for the animation frames.

        Both power plans are cleared and the drain route is dropped, so every
        channel starts OFF (order "-") with calibration off while the configured
        numeric values stay visible.
        """
        document = copy.deepcopy(coordinator().config)
        assignment = document.get("power_supply_assignment")
        if isinstance(assignment, dict):
            for group in ("driver_amplifier", "dut_amplifier"):
                block = assignment.get(group)
                plan = block.get("power_plan") if isinstance(block, dict) else None
                if isinstance(plan, dict):
                    plan["power_sequence"] = []
        dut = document.get("dut_config")
        if isinstance(dut, dict):
            dut["drain_channel"] = []
        return document

    apply_config(frames_document())
    pump(10)

    def reset_channels_off():
        """Verify every channel starts OFF before the animation frames."""
        if qml:
            for supply in SUPPLIES:
                for channel in CHANNELS:
                    item = channel_item(supply, channel)
                    item.setProperty("animateNext", False)
                    item.setProperty("reelPosition", 0)
                    item.setProperty("calibrationProgress", 0)
            modes = {supply: {channel: wizard.power.devices[supply]["channels"][channel]["mode"]
                              for channel in CHANNELS} for supply in SUPPLIES}
        else:
            for supply in SUPPLIES:
                card = page.card_wall.supply_card(supply)
                for channel in CHANNELS:
                    card._set_reel_position(channel, 0.0)
                    card._calibration_progress[channel] = 0.0
                card.update()
            modes = {supply: {channel: page.card_wall.supply_card(supply).channel_mode(channel)
                              for channel in CHANNELS} for supply in SUPPLIES}
        pump(5)
        wrong = {supply: channels for supply, channels in modes.items()
                 if any(mode != "off" for mode in channels.values())}
        if wrong:
            raise RuntimeError(f"Animation frames did not start with channels OFF: {wrong}")

    def calibration_document():
        """DUT route for DP8B1519 CH1 so the Cal. frames run on an active channel."""
        document = frames_document()
        assignment = document.get("power_supply_assignment")
        block = assignment.get("dut_amplifier") if isinstance(assignment, dict) else None
        plan = block.get("power_plan") if isinstance(block, dict) else None
        if not isinstance(plan, dict):
            raise RuntimeError("Fixture has no DUT power plan")
        plan["power_sequence"] = [{"supply_id": "DP8B1519", "channel": "CH1"}]
        return document

    # 3. Role-reel frames start from every channel OFF.
    reset_channels_off()
    capture_reel()

    # 4. Cal. frames run on the DUT channel that owns the toggle.
    apply_config(calibration_document())
    pump(10)
    if channel_mode("DP8B1519", "CH1") != "dut":
        raise RuntimeError("DUT route did not activate DP8B1519 CH1")
    capture_calibration()

    # 5. Card expand frames.
    capture_expand()

    # 6. Direct drive: no driver amplifier, so the reel only offers OFF/DUT.
    return_to_welcome()
    if qml:
        # The static-state evidence keeps motion disabled (as the baseline capture does);
        # an enabled wizard would hold scan results until the wait/deal gate finishes.
        wizard.motionEnabled = False
        pump(10)
    run_discovery(False)
    continue_from_discovery()
    set_slots()
    open_power()
    if set(supplies()) != set(SUPPLIES):
        raise RuntimeError(f"Unexpected direct-drive supplies: {supplies()}")
    record_state("direct-drive", supplies())

    # 7. Read-only: a saved Mock snapshot loaded through the production path.
    return_to_welcome()
    snapshot, = coordinator().configuration_snapshots.list()
    if qml:
        wizard.load_snapshot(snapshot)
        pump(10)
        click_quick_control(window, "configurationBack")
        pump(10)
        if wizard.page != "power":
            raise RuntimeError(f"QML snapshot did not reach power: {wizard.page}")
    else:
        from unittest.mock import patch
        with patch("presentation.qt.configuration_snapshot_actions.choose_configuration_snapshot",
                   return_value=snapshot):
            window.load_configuration_from_welcome()
        window._return_to_power_configuration()
        pump(10)
        if window.view_stack.currentWidget() is not window.power_page:
            raise RuntimeError("Widgets snapshot did not reach power")
    if not supplies():
        raise RuntimeError("Read-only snapshot unexpectedly has no power supply")
    suppress_stale_overlays()
    if not qml:
        overlays = [child for child in page.findChildren(QObject)
                    if child.objectName() == "powerCardMorphOverlay"]
        if page.card_morph_running() or overlays:
            raise RuntimeError(
                "Widgets read-only state still has a card morph overlay: morph=%r overlays=%r "
                "paint=%r intro=%r" % (page.card_morph_running(),
                                        [item.isVisible() for item in overlays],
                                        page.card_wall.paint_enabled(),
                                        page.intro_visible()))
    record_state("read-only", supplies())
    return {"states": states, "frames": frames,
            "reelMs": REEL_MS, "calibrationMs": CALIBRATION_MS,
            "expandMs": MORPH_MS, "frameTimes": FRAME_TIMES}


def compare_power_states(widgets, qml):
    comparisons = {}
    problems = []
    for name, reference in widgets["powerParity"]["states"].items():
        candidate = qml["powerParity"]["states"][name]
        if sorted(reference["supplies"]) != sorted(candidate["supplies"]):
            problems.append(
                f"{name}: supplies differ: {sorted(reference['supplies'])} / "
                f"{sorted(candidate['supplies'])}")
        for field in ("facts",):
            if reference[field] != candidate[field]:
                problems.append(f"{name}: {field} differs: {reference[field]} / {candidate[field]}")
        left, right = reference["rectangles"], candidate["rectangles"]
        only_left = sorted(set(left) - set(right))
        only_right = sorted(set(right) - set(left))
        if only_left or only_right:
            problems.append(f"{name}: rectangle keys differ: only Widgets {only_left}; "
                            f"only QML {only_right}")
        common = sorted(set(left) & set(right))
        deltas = {key: [round(b - a, 3) for a, b in zip(left[key], right[key])]
                  for key in common}
        largest = max((abs(delta) for rect_ in deltas.values() for delta in rect_), default=0)
        over = {key: deltas[key] for key in common
                if max(abs(delta) for delta in deltas[key]) > 2}
        comparisons[name] = {"deltas": deltas, "maximumDelta": largest,
                             "withinTwoPixels": largest <= 2,
                             "onlyWidgets": only_left, "onlyQml": only_right}
        if largest > 2:
            problems.append(
                f"{name}: maximum rectangle delta {largest} exceeds 2 logical pixels: {over}")
    for key, reference in widgets["powerParity"]["frames"].items():
        if key not in qml["powerParity"]["frames"]:
            problems.append(f"frame missing on QML: {key}")
            continue
        candidate = qml["powerParity"]["frames"][key]
        if reference["progress"] != candidate["progress"]:
            problems.append(
                f"{key}: progress differs: {reference['progress']} / {candidate['progress']}")
    if problems:
        raise RuntimeError("Power parity mismatch: " + " | ".join(problems))
    return comparisons

