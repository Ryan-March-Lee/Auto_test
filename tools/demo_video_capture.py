"""录制产品演示素材：驱动真实 Widgets 窗口走一遍「仿真运行」并逐帧抓图。

这不是重画界面，也不是回放录像：窗口、页面、动效、测量链路全部是产品自己的实现，
脚本只负责按剧本点击、等待和抓帧。录下来的画面因此和用户实际看到的界面一致，
界面改版后重跑一次即可。

剧本（每一段都写进 ``manifest.json`` 的阶段标签，供合成脚本挑镜头）：

1. 欢迎页（QML 宿主）：模式按钮悬停色块扫入；
2. 仪器配置（QML 宿主）：模拟扫描 → 发牌 → 翻牌 → 勾选；
3. 回到欢迎页加载内置 ``Mock`` 配置，配置页只读徽标显示「仿真运行」；
4. 本次运行的仪器排布与电源配置（加载快照时已自动还原）；
5. 「连接仪器」进入仿真运行：线损（两次接线确认）→ 驱动映射 → 主功放；
6. 停在工作台并展示结果画面（Widgets 历史结果页已随 H6 退役，脚本停留在当前结果页并记录 result 阶段）。

跑法::

    & $python tools/demo_video_capture.py --output artifacts/demo-video/run-01

输出目录里是 ``frames/*.jpg``（1920×1080，逐帧带真实时间戳）与 ``manifest.json``；
视频由 ``tools/demo_video_compose.py`` 合成。录制会临时打开一个无边框窗口，使用临时
数据根与仓库跟踪的 ``mock_data``，不接触真实 ``runs/``、``test_results/`` 与仪器。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.evidence_paths import output_argument

MOCK_CONFIG_FILE = PROJECT_ROOT / "config.mock.json"
#: 抓图尺寸：窗口客户区（1600×1000 是页面版式的设计基准，内容密度最高）；
#: 合成时按这个尺寸居中放进 1920×1080 画布。
WINDOW_SIZE = (1600, 1000)
DEFAULT_FPS = 30
#: 仿真读数之间的等待倍率。产品默认 50（只缩短休眠）；演示需要肉眼能看清曲线推进。
STAGE_PACE = {"cable": 6.0, "driver": 150.0, "amplifier": 130.0}


class DemoError(RuntimeError):
    """录制无法按剧本推进；消息直接给录制者看。"""


def _configure_qt() -> None:
    """抓图需要软件渲染的 Qt Quick 后端与原生 Windows 平台，和仓库既有采集脚本一致。"""
    os.environ.setdefault("QT_QUICK_BACKEND", "software")
    os.environ.pop("QT_QPA_PLATFORM", None)


def _mock_document() -> dict:
    return json.loads(MOCK_CONFIG_FILE.read_text(encoding="utf-8-sig"))


def _write_fixture(paths: Path) -> None:
    """把仓库跟踪的 Mock 模板写成当前配置，并从它派生本机设备表。"""
    from infrastructure.persistence.instrument_registry import (
        SCHEMA_VERSION,
        InstrumentRegistry,
    )

    document = _mock_document()
    paths.config_file.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    bindings = document["device_bindings"]
    entries = []
    for role in ("signal_generator", "spectrum_analyzer", "power_supply"):
        records = (
            bindings["power_supplies"].values()
            if role == "power_supply"
            else (bindings[role],)
        )
        for binding in records:
            entries.append(
                {
                    "vendor": binding["vendor"],
                    "model": binding["model"],
                    "full_code": binding["full_code"],
                    "label": binding.get("label", ""),
                    "role": role,
                    "status": "online",
                    "current_ip": binding["last_ip"],
                    "known_ips": [
                        {
                            "ip": binding["last_ip"],
                            "idn_port": binding["last_port"],
                            "visa_address": binding["visa_address"],
                        }
                    ],
                }
            )
    InstrumentRegistry(
        paths.instruments_file,
        {"schema_version": SCHEMA_VERSION, "instruments": entries},
    ).save()


def _snapshot(paths: Path):
    """保存一份显示名为 ``Mock`` 的快照：这是进入仿真运行的唯一入口。"""
    from infrastructure.persistence.configuration_snapshot_repository import (
        FileConfigurationSnapshotRepository,
    )

    return FileConfigurationSnapshotRepository(paths=paths).save("Mock", _mock_document())


def _auto_answer_dialogs(app) -> None:
    """接线确认、连接图等模态窗口停一会儿后自动确认；画面里它们照样出现。"""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QDialog

    state = {"dialog": None, "since": 0.0}

    def visible_dialog():
        for widget in app.topLevelWidgets():
            if isinstance(widget, QDialog) and widget.isVisible() and widget.isModal():
                return widget
        return None

    def tick():
        dialog = visible_dialog()
        if dialog is None:
            state["dialog"] = None
            return
        if dialog is not state["dialog"]:
            state["dialog"], state["since"] = dialog, time.monotonic()
            return
        if time.monotonic() - state["since"] >= 1.4:
            state["dialog"] = None
            dialog.accept()

    # 定时器挂在 QApplication 上：返回值被丢弃后，孤立的 QTimer 会被回收。
    timer = QTimer(app)
    timer.setInterval(80)
    timer.timeout.connect(tick)
    timer.start()


def _visible_dialog():
    """当前可见的模态窗口；抓图时把它叠进主窗口画面。"""
    from PySide6.QtWidgets import QApplication, QDialog

    for widget in QApplication.topLevelWidgets():
        if isinstance(widget, QDialog) and widget.isVisible() and widget.isModal():
            return widget
    return None


class Recorder:
    """按固定节流抓窗口画面，并把每帧的真实时间写进清单。

    抓一帧要 15ms 左右，随页面复杂度波动，所以不承诺严格等间隔：清单里存的是
    **实际**时间戳，合成时按时间重采样，慢帧不会被误读成动画变慢。JPEG 编码交给
    后台线程，抓图节奏只受 ``grab()`` 本身限制。
    """

    def __init__(self, window, output: Path, *, fps: int) -> None:
        from PySide6.QtCore import QPoint, QTimer
        from PySide6.QtGui import QColor, QPixmap, QPainter

        self._window = window
        self._output = output
        self._frames_dir = output / "frames"
        self._frames_dir.mkdir(parents=True, exist_ok=True)
        self._interval = 1.0 / max(1, fps)
        self._fps = fps
        self._QPoint = QPoint
        self._QColor = QColor
        self._QPixmap = QPixmap
        self._QPainter = QPainter
        self.frames: list[dict] = []
        self.phases: list[dict] = []
        self._phase = "start"
        self._started = time.monotonic()
        self._last = 0.0
        self._queue: queue.Queue = queue.Queue(maxsize=24)
        self._errors: list[str] = []
        self._overlays: dict[int, tuple] = {}
        self._writer = threading.Thread(target=self._write_loop, daemon=True)
        self._writer.start()
        self._timer = QTimer()
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self.phase("start")

    def phase(self, name: str) -> None:
        self._phase = name
        self.phases.append({"name": name, "t": round(time.monotonic() - self._started, 4)})

    def stop(self) -> None:
        self._timer.stop()
        self._queue.put(None)
        self._writer.join(timeout=60)
        if self._errors:
            raise DemoError("帧写入失败: " + "; ".join(self._errors[:3]))

    def _dialog_overlay(self, dialog):
        """模态对话框 + 一圈假模糊投影，每个对话框只渲染一次。

        逐帧做真实高斯模糊太贵；这里把对话框形状按网格偏移复制若干份半透明圆角矩形，
        叠出来的边界足够软。缓存按对话框对象身份取，弹窗生命周期内只算一次。
        """
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QColor, QPainter, QPixmap

        key = id(dialog)
        if key in self._overlays:
            return self._overlays[key]
        shot = dialog.grab()
        if shot.isNull():
            return None
        margin = 36
        canvas = QPixmap(shot.width() + 2 * margin, shot.height() + 2 * margin)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        painter.setPen(Qt.PenStyle.NoPen)
        for dx in range(-12, 13, 4):
            for dy in range(-12, 13, 4):
                if dx == 0 and dy == 0:
                    continue
                painter.setBrush(QColor(0, 0, 0, 4))
                painter.drawRoundedRect(
                    margin + dx, margin + dy + 6, shot.width(), shot.height(), 10, 10
                )
        painter.setBrush(QColor(0, 0, 0, 22))
        painter.drawRoundedRect(margin + 2, margin + 8, shot.width(), shot.height(), 10, 10)
        painter.drawPixmap(margin, margin, shot)
        painter.end()
        self._overlays[key] = (canvas, margin)
        return self._overlays[key]

    def _tick(self) -> None:
        now = time.monotonic()
        if now - self._last < self._interval:
            return
        self._last = now
        pixmap = self._window.grab()
        if pixmap.isNull():
            return
        dialog = _visible_dialog()
        if dialog is not None:
            overlay = self._dialog_overlay(dialog)
            if overlay is not None:
                canvas, margin = overlay
                point = dialog.mapTo(self._window, self._QPoint(0, 0))
                pixmap = self._QPixmap(pixmap)
                painter = self._QPainter(pixmap)
                painter.drawPixmap(point.x() - margin, point.y() - margin, canvas)
                painter.end()
        number = len(self.frames) + 1
        target = self._frames_dir / f"{number:05d}.jpg"
        self.frames.append(
            {"file": target.name, "t": round(now - self._started, 4), "phase": self._phase}
        )
        self._queue.put((target, pixmap.toImage()))

    def _write_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            target, image = item
            if not image.save(str(target), "JPEG", 92):
                self._errors.append(target.name)

    def write_manifest(self) -> None:
        duration = self.frames[-1]["t"] if self.frames else 0.0
        payload = {
            "width": self._window.width(),
            "height": self._window.height(),
            "requestedFps": self._fps,
            "capturedFps": round(len(self.frames) / duration, 2) if duration else 0.0,
            "duration": duration,
            "frames": self.frames,
            "phases": self.phases,
        }
        (self._output / "manifest.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )


def _hold(milliseconds: int) -> None:
    """保持画面若干毫秒；事件循环照常运行，抓图定时器与动画都在走。"""
    from PySide6.QtTest import QTest

    QTest.qWait(max(0, int(milliseconds)))


def _wait(predicate, *, timeout_s: float, what: str) -> None:
    from PySide6.QtTest import QTest

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        QTest.qWait(16)
    raise DemoError(f"等待超时：{what}")


def _hover_quick(host, item) -> None:
    """把鼠标移到 QML 欢迎页模式按钮中心，触发真实的悬停动效。"""
    from PySide6.QtCore import QPointF
    from PySide6.QtTest import QTest

    center = item.mapToScene(
        QPointF(item.width() / 2, item.height() / 2)
    ).toPoint()
    QTest.mouseMove(host, center)


def _away_quick(host) -> None:
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest

    QTest.mouseMove(host, QPoint(4, 4))


def _build_window(paths):
    from PySide6.QtCore import Qt
    from infrastructure.filesystem.paths import MockDataPathService
    from presentation.qt.main_window import MainWindow

    window = MainWindow(paths=paths, quick_configuration_wizard=False)
    window._confirm_exit = lambda: True
    # 仿真读数仍来自仓库跟踪的 mock_data；运行目录在临时根下的仿真作用域里。
    window.coordinator._mock_paths = MockDataPathService(PROJECT_ROOT)
    window.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
    window.resize(*WINDOW_SIZE)
    window.show()
    window.move(0, 0)
    if tuple(window.size().toTuple()) != WINDOW_SIZE:
        raise DemoError(
            f"窗口客户区被系统限制成 {window.size().toTuple()}，录制需要 {WINDOW_SIZE}"
        )
    return window


def _run_script(window, app, recorder: Recorder, snapshot, pace: dict, stage_pace: dict, stats: dict, verbose: bool = False) -> None:
    """演示剧本：每一步都只调用产品自己的入口。"""
    from presentation.qt.measurement_state import MeasurementStatus

    _auto_answer_dialogs(app)
    status = lambda: window.measurement_controller.state.status

    def report(phase: str, stats: dict) -> None:
        if verbose:
            print(
                f"[{phase}] 休眠 {stats['calls']} 次 / {stats['seconds']:.1f}s 原值，"
                f"倍率 {pace['value']:.1f}",
                flush=True,
            )

    # ---- 1. 欢迎页 -------------------------------------------------------
    recorder.phase("welcome")
    _hold(900)
    from presentation.qt.quick.host import QuickHost
    from tests.support.quick_controls import quick_control

    welcome_host = window.welcome_page.findChild(QuickHost)
    if welcome_host is None or welcome_host.status() != QuickHost.Status.Ready:
        raise DemoError("欢迎页 QML 宿主未就绪")
    button = quick_control(welcome_host, "welcomeWithDriver")
    _hover_quick(welcome_host, button)
    recorder.phase("welcome-hover")
    _hold(1300)
    _away_quick(welcome_host)
    recorder.phase("welcome")
    _hold(400)

    # ---- 2. 仪器配置（QML 宿主）：模拟扫描 → 发牌 → 翻牌 → 勾选 -----------
    window._enter_test_mode(True)
    recorder.phase("discovery")
    _hold(700)
    from presentation.qt.quick.host import QuickHost
    from tests.support.quick_controls import click_quick_control, quick_control

    discovery_host = window.connection_page.findChild(QuickHost)
    if discovery_host is None or discovery_host.status() != QuickHost.Status.Ready:
        raise DemoError("仪表配置 QML 宿主未就绪")
    scan = quick_control(discovery_host, "discoveryScan")
    _wait(lambda: scan.isEnabled(), timeout_s=10, what="发现页扫描按钮可点")
    click_quick_control(discovery_host, "discoveryScan")
    _hold(1000)
    recorder.phase("discovery-deal")
    discovery = window.connection_page.discovery
    _wait(lambda: bool(discovery.dealCards), timeout_s=20, what="发现页出现设备卡片")
    _hold(2600)
    select_all = quick_control(discovery_host, "discoverySelectAll")
    _wait(lambda: select_all.isEnabled(), timeout_s=10, what="发现页全选按钮可点")
    click_quick_control(discovery_host, "discoverySelectAll")
    _hold(1600)

    # ---- 3. 回欢迎页，加载 Mock 配置（仿真运行入口） ---------------------
    window._return_to_welcome()
    recorder.phase("welcome-again")
    _wait(lambda: window.view_stack.currentWidget() is window.welcome_page, timeout_s=10, what="回到欢迎页")
    _hold(600)
    with patch(
        "presentation.qt.configuration_snapshot_actions.choose_configuration_snapshot",
        return_value=snapshot,
    ):
        window.load_configuration_from_welcome()
    recorder.phase("config")
    _hold(2200)

    # ---- 4. 本次运行的仪器排布与电源配置（加载快照时已自动还原） ----------
    window.view_stack.setCurrentWidget(window.rack_page)
    window._sync_status_panel_visibility()
    recorder.phase("rack")
    _hold(2600)
    window.view_stack.setCurrentWidget(window.power_page)
    window._sync_status_panel_visibility()
    recorder.phase("power")
    _hold(3000)
    window.view_stack.setCurrentWidget(window.workspace_page)
    window._sync_status_panel_visibility()
    _hold(400)

    # ---- 5. 连接仪器 → 仿真运行 ------------------------------------------
    window._finalize_run()
    _wait(
        lambda: window.coordinator.prepared_run is not None,
        timeout_s=20,
        what="提交仿真运行",
    )
    recorder.phase("cable")
    _wait(lambda: window.tab_widget.currentWidget() is window.cable_loss_page, timeout_s=10, what="进入线损页")
    _hold(900)

    pace["value"] = stage_pace["cable"]
    stats.update(calls=0, seconds=0.0)
    window.cable_loss_page.start_measurement()
    _hold(1600)
    recorder.phase("cable-running")
    _wait(lambda: status() is MeasurementStatus.COMPLETED, timeout_s=120, what="线损测量完成")
    report("cable", stats)
    recorder.phase("cable-done")
    _hold(2200)

    window.tab_widget.setCurrentWidget(window.driver_mapping_page)
    recorder.phase("driver")
    _hold(900)
    pace["value"] = stage_pace["driver"]
    stats.update(calls=0, seconds=0.0)
    window.driver_mapping_page.start_measurement()
    _hold(1500)
    recorder.phase("driver-running")
    _wait(lambda: status() is MeasurementStatus.COMPLETED, timeout_s=180, what="驱动映射测量完成")
    report("driver", stats)
    recorder.phase("driver-done")
    _hold(2200)

    window.tab_widget.setCurrentWidget(window.amplifier_page)
    recorder.phase("amplifier")
    _hold(900)
    pace["value"] = stage_pace["amplifier"]
    stats.update(calls=0, seconds=0.0)
    window.amplifier_page.start_measurement()
    _hold(1600)
    recorder.phase("amplifier-running")
    _wait(lambda: status() is MeasurementStatus.COMPLETED, timeout_s=240, what="主功放测量完成")
    report("amplifier", stats)
    recorder.phase("amplifier-done")
    _hold(3200)

    # H6 已退役 Widgets 历史结果页；停留在当前结果画面并标记 result 阶段。
    recorder.phase("result")
    _hold(2200)
    recorder.phase("end")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=output_argument, required=True, help="录制输出目录")
    parser.add_argument("--fps", type=int, default=DEFAULT_FPS, help="抓帧目标帧率")
    parser.add_argument(
        "--speed",
        type=float,
        default=1.0,
        help="整体快慢倍率：大于 1 更快，小于 1 更慢（按阶段基准再乘这个倍率）",
    )
    parser.add_argument("--verbose", action="store_true", help="打印每阶段的休眠统计")
    args = parser.parse_args(argv)

    _configure_qt()
    from PySide6.QtWidgets import QApplication  # noqa: F401  (平台插件在导入时初始化)

    output = args.output.resolve()
    if output.exists():
        parser.error(f"请选择新的输出目录，目录已存在: {output}")
    output.mkdir(parents=True)

    from infrastructure.filesystem.paths import PathService
    from presentation.qt.main_window import build_application

    speed = max(0.1, float(args.speed))
    stage_pace = {name: value * speed for name, value in STAGE_PACE.items()}
    pace = {"value": stage_pace["cable"]}
    stats = {"calls": 0, "seconds": 0.0}

    def sleep_factory(_time_scale):
        def sleep(seconds):
            stats["calls"] += 1
            stats["seconds"] += float(seconds)
            time.sleep(float(seconds) / pace["value"])

        return sleep

    sleep_patch = patch(
        "presentation.qt.measurement_worker_factories.simulation_sleep_fn",
        side_effect=sleep_factory,
    )
    box_patches = [
        patch(f"presentation.qt.main_window.QMessageBox.{name}")
        for name in ("critical", "warning", "information")
    ]
    # 归档报告里的图表渲染是分钟级的位图合成，视频里看不到报告内容；与接线层用例
    # 一致地跳过图表渲染，CSV/HTML 交付产物本身照常生成。
    plot_patch = patch(
        "infrastructure.persistence.stage_artifact_repository._default_report_plots",
        return_value=({}, ()),
    )

    with TemporaryDirectory(
        prefix="demo-video-", ignore_cleanup_errors=True
    ) as temporary:
        paths = PathService(Path(temporary))
        _write_fixture(paths)
        snapshot = _snapshot(paths)
        for box in box_patches:
            box.start()
        plot_patch.start()
        sleep_patch.start()
        recorder = None
        try:
            app = build_application([], paths=paths)
            window = _build_window(paths)
            recorder = Recorder(window, output, fps=args.fps)
            started = time.monotonic()
            _run_script(window, app, recorder, snapshot, pace, stage_pace, stats, verbose=args.verbose)
            elapsed = time.monotonic() - started
            recorder.stop()
            recorder.write_manifest()
            print(
                f"录到 {len(recorder.frames)} 帧 / {elapsed:.1f}s：{output}",
                flush=True,
            )
            return _finish(window, output)
        except DemoError as error:
            if recorder is not None:
                recorder.stop()
                recorder.write_manifest()
                print(f"录制中断（已保留 {len(recorder.frames)} 帧）: {error}", flush=True)
            else:
                print(f"录制中断: {error}", flush=True)
            return 1
        finally:
            sleep_patch.stop()
            plot_patch.stop()
            for box in box_patches:
                box.stop()


def _finish(window, output: Path) -> int:
    """收尾：结束仿真会话并关闭窗口；失败只报告，不影响已录素材。"""
    try:
        window._return_to_welcome()
        window.close()
    except Exception as error:  # 收尾失败不该让整段素材作废
        print(f"收尾失败（素材已保留）: {error}", flush=True)
    logging.shutdown()
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    print(
        f"时长 {manifest['duration']:.1f}s，实测 {manifest['capturedFps']:.1f} fps，"
        f"{len(manifest['phases'])} 个阶段",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
