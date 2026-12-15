"""把 ``demo_video_capture.py`` 录下的真实画面编排成一支 60 秒演示视频。

录制给的是「素材」：每帧带真实时间戳和阶段标签。这里负责「剪辑」——镜头表、
镜头缩放（Ken Burns）、字幕、转场、顶栏进度与片尾卡片，最后交给 ffmpeg 编码。
所有画面仍然来自产品真实窗口，没有一帧是重画的界面。

镜头表按**阶段标签 + 相对秒数**定位（``("welcome", 0.3, 2.9)``），因此重录一遍素材
不用改剪辑：只要阶段顺序不变，时间点会自动跟着走。

跑法::

    # 1) 只渲染静帧预览，先看构图
    & $python tools/demo_video_compose.py --input artifacts/demo-video/run-03 \\
        --output artifacts/demo-video/run-03-preview --preview 3.0 9.5 24.0

    # 2) 渲染全部帧并编码
    & $python tools/demo_video_compose.py --input artifacts/demo-video/run-03 \\
        --output artifacts/demo-video/run-03-video --ffmpeg C:\\path\\to\\ffmpeg.exe

``--output`` 下会生成 ``render/*.jpg``（1920×1080）与 ``demo.mp4``。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.evidence_paths import output_argument

CANVAS = (1920, 1080)
OUTPUT_FPS = 30
#: 应用窗口在画布上的位置：源画面 1600×1000 等比缩到 1504×940。
PANEL = {"x": 208, "y": 40, "w": 1504, "h": 940, "radius": 14}
#: 镜头之间的交叉淡化时长；切到片头/片尾卡片时用纯淡入淡出。
FADE = 0.35
#: 整体时长微调：镜头表按成片观感标定，这里再统一放慢一点，凑到一分钟上下。
STRETCH = 1.04
ACCENT = "#10B981"
INK = "#E7EDF7"
MUTED = "#93A4BF"
BACKGROUND_TOP = "#0A1120"
BACKGROUND_BOTTOM = "#17233C"

#: 镜头表：duration 是成片时长，src 是素材区间（阶段标签, 起点偏移, 终点偏移）。
SHOTS: tuple[dict, ...] = (
    {
        "kind": "title",
        "duration": 2.4,
        "title": "功放自动测试系统",
        "sub": "POWER AMPLIFIER AUTO TEST",
    },
    {
        "kind": "app",
        "duration": 3.8,
        "src": ("welcome", 0.3, 2.9),
        "eyebrow": "01 · 启动",
        "title": "一次运行，从发现仪器到测试报告",
        "sub": "内置 Mock 配置，整条链路可复现",
        "zoom": ((0.50, 0.47, 1.05), (0.50, 0.47, 1.00)),
    },
    {
        "kind": "app",
        "duration": 6.2,
        "src": ("discovery", 0.7, 6.9),
        "eyebrow": "02 · 发现",
        "title": "自动发现机架上的仪器",
        "sub": "模拟数据 · 6 台设备逐一确认身份",
        "zoom": ((0.50, 0.23, 1.32), (0.50, 0.19, 1.24)),
    },
    {
        "kind": "app",
        "duration": 2.8,
        "src": ("config", 0.1, 2.4),
        "eyebrow": "03 · 配置",
        "title": "一份配置决定整条测量链",
        "sub": "频点、功率扫描、压缩点与仪器绑定",
        "zoom": ((0.50, 0.50, 1.02), (0.50, 0.50, 1.00)),
    },
    {
        "kind": "app",
        "duration": 2.6,
        "src": ("rack", 0.2, 2.4),
        "eyebrow": "04 · 排布",
        "title": "仪器排布与信号链路",
        "sub": "信号源 → Driver → DUT → 频谱仪",
        "zoom": ((0.50, 0.42, 1.10), (0.50, 0.42, 1.16)),
    },
    {
        "kind": "app",
        "duration": 3.2,
        "src": ("power", 0.2, 3.2),
        "eyebrow": "05 · 电源",
        "title": "3 台电源，12 路通道",
        "sub": "电压、限流、保护与上电顺序",
        "zoom": ((0.50, 0.18, 1.30), (0.50, 0.18, 1.38)),
    },
    {
        "kind": "app",
        "duration": 6.4,
        "src": ("cable", 0.5, 8.5),
        "eyebrow": "06 · 线损",
        "title": "线损：11 个频点 × 4 条链路",
        "sub": "两段接线确认后自动扫描",
        "zoom": ((0.50, 0.50, 1.00), (0.50, 0.50, 1.01)),
    },
    {
        "kind": "app",
        "duration": 8.2,
        "src": ("driver-running", -1.4, 9.6),
        "eyebrow": "07 · 驱动映射",
        "title": "功率扫描建立增益曲线",
        "sub": "每个频点 18 个扫描点，结果自动归档",
        "zoom": ((0.50, 0.50, 1.00), (0.50, 0.50, 1.01)),
    },
    {
        "kind": "app",
        "duration": 9.4,
        "src": ("amplifier-running", -1.4, 12.6),
        "eyebrow": "08 · 主功放",
        "title": "输出功率、增益、效率、DC 功耗",
        "sub": "四张曲线同屏推进，压缩点自动判定",
        "zoom": ((0.50, 0.50, 1.01), (0.50, 0.50, 1.00)),
    },
    {
        "kind": "app",
        "duration": 4.6,
        "src": ("amplifier-done", 0.1, 5.2),
        "eyebrow": "09 · 结果",
        "title": "阶段结果自动归档",
        "sub": "CSV 与测试报告写入本次运行目录",
        "zoom": ((0.50, 0.50, 1.00), (0.50, 0.50, 1.01)),
    },
    {
        "kind": "stats",
        "duration": 3.4,
        "title": "一次运行，三个阶段",
        "stats": (("3", "测量阶段"), ("11", "频点"), ("1", "测试报告")),
    },
    {
        "kind": "title",
        "duration": 3.4,
        "title": "PA 自动测试系统",
        "sub": "演示数据来自内置 Mock 数据包，未连接真实仪器",
    },
)


class ComposeError(RuntimeError):
    """镜头表或素材对不上；消息直接给剪辑者看。"""


def _load_manifest(source: Path) -> dict:
    manifest_file = source / "manifest.json"
    if not manifest_file.is_file():
        raise ComposeError(f"缺少录制清单: {manifest_file}")
    return json.loads(manifest_file.read_text(encoding="utf-8"))


def _anchors(manifest: dict) -> dict[str, float]:
    """阶段起点；同一阶段可能被重复标记（例如欢迎页来回一次），只取第一次。"""
    anchors: dict[str, float] = {}
    for item in manifest["phases"]:
        anchors.setdefault(item["name"], float(item["t"]))
    return anchors


def _source_span(shot: dict, anchors: dict[str, float]) -> tuple[float, float]:
    phase, start_offset, end_offset = shot["src"]
    if phase not in anchors:
        raise ComposeError(f"素材里没有阶段 {phase}")
    start = anchors[phase] + float(start_offset)
    return max(0.0, start), max(start + 0.2, anchors[phase] + float(end_offset))


def _nearest_frame(frames: list[dict], t: float) -> dict:
    """按时间取素材帧；帧率不均匀时取最近的一帧，而不是按下标外推。"""
    return min(frames, key=lambda item: abs(item["t"] - t))


def _frames_between(frames: list[dict], start: float, end: float) -> list[dict]:
    return [item for item in frames if start <= item["t"] <= end]


def _ease(progress: float) -> float:
    progress = max(0.0, min(1.0, progress))
    return progress * progress * (3.0 - 2.0 * progress)


class Compositor:
    def __init__(self, source: Path, manifest: dict) -> None:
        self.source = source
        self.manifest = manifest
        self.anchors = _anchors(manifest)
        self.frames = manifest["frames"]
        self.width = int(manifest["width"])
        self.height = int(manifest["height"])
        # 先算每条镜头的成片区间，再算素材区间。
        self.spans: list[dict] = []
        cursor = 0.0
        for shot in SHOTS:
            span = {
                **shot,
                "start": cursor,
                "end": cursor + float(shot["duration"]) * STRETCH,
            }
            if shot["kind"] == "app":
                span["src_start"], span["src_end"] = _source_span(shot, self.anchors)
                if not _frames_between(self.frames, span["src_start"], span["src_end"]):
                    raise ComposeError(f"镜头 {shot.get('title')} 的素材区间不在录制范围内")
            cursor = span["end"]
            self.spans.append(span)
        self.duration = cursor

    @lru_cache(maxsize=12)
    def _image(self, path: str):
        from PySide6.QtGui import QImage

        image = QImage(path)
        if image.isNull():
            raise ComposeError(f"无法读取素材帧: {path}")
        return image

    def source_frame(self, shot: dict, progress: float):
        t = shot["src_start"] + progress * (shot["src_end"] - shot["src_start"])
        frame = _nearest_frame(self.frames, t)
        return self._image(str(self.source / "frames" / frame["file"]))

    # ---- 绘制 ---------------------------------------------------------------

    def _background(self, painter) -> None:
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QColor, QLinearGradient, QRadialGradient

        gradient = QLinearGradient(0, 0, 0, CANVAS[1])
        gradient.setColorAt(0.0, QColor(BACKGROUND_TOP))
        gradient.setColorAt(1.0, QColor(BACKGROUND_BOTTOM))
        painter.fillRect(0, 0, *CANVAS, gradient)
        glow = QRadialGradient(QPointF(CANVAS[0] / 2, CANVAS[1] / 2), CANVAS[1] * 0.95)
        glow.setColorAt(0.0, QColor(34, 78, 126, 110))
        glow.setColorAt(1.0, QColor(10, 17, 32, 0))
        painter.fillRect(0, 0, *CANVAS, glow)

    def _panel_rect(self):
        from PySide6.QtCore import QRectF

        return QRectF(PANEL["x"], PANEL["y"], PANEL["w"], PANEL["h"])

    def _draw_app(self, painter, shot: dict, progress: float) -> None:
        from PySide6.QtCore import QRectF, Qt
        from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen

        image = self.source_frame(shot, progress)
        eased = _ease(progress)
        start, end = shot.get("zoom", ((0.5, 0.5, 1.0), (0.5, 0.5, 1.0)))
        scale = start[2] + (end[2] - start[2]) * eased
        cx = start[0] + (end[0] - start[0]) * eased
        cy = start[1] + (end[1] - start[1]) * eased
        crop_w = self.width / scale
        crop_h = self.height / scale
        crop = QRectF(
            max(0.0, min(self.width - crop_w, cx * self.width - crop_w / 2)),
            max(0.0, min(self.height - crop_h, cy * self.height - crop_h / 2)),
            crop_w,
            crop_h,
        )
        rect = self._panel_rect()
        radius = PANEL["radius"]

        # 投影：几层半透明圆角矩形，避免额外引入模糊实现。
        painter.setPen(Qt.PenStyle.NoPen)
        for step, alpha in ((26, 26), (18, 30), (10, 34)):
            painter.setBrush(QColor(0, 0, 0, alpha))
            painter.drawRoundedRect(
                rect.adjusted(-step, -step + 14, step, step + 14),
                radius + step,
                radius + step,
            )

        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)
        painter.save()
        painter.setClipPath(path)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawImage(rect, image, crop)
        painter.restore()

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 28), 1.0))
        painter.drawPath(path)

    def _draw_bar(self, painter, index: int, total_progress: float) -> None:
        from PySide6.QtCore import QRectF, Qt
        from PySide6.QtGui import QColor, QFont

        font = QFont("Microsoft YaHei", 9)
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.6)
        painter.setFont(font)
        painter.setPen(QColor(MUTED))
        painter.drawText(
            QRectF(40, 8, 700, 24),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            "PA 自动测试系统 · 演示",
        )
        painter.drawText(
            QRectF(CANVAS[0] - 520, 8, 480, 24),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            "仿真运行 · 数据来自内置 Mock 数据包",
        )
        # 进度线压在画面最下沿：它是整片进度，不抢镜头内容。
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 16))
        painter.drawRect(QRectF(0, CANVAS[1] - 3, CANVAS[0], 3))
        painter.setBrush(QColor(ACCENT))
        painter.drawRect(
            QRectF(0, CANVAS[1] - 3, CANVAS[0] * total_progress, 3)
        )

    def _caption_alpha(self, shot: dict, progress: float) -> float:
        fade_in = 0.35
        elapsed = progress * shot["duration"]
        remaining = shot["duration"] - elapsed
        return max(0.0, min(1.0, min(elapsed / fade_in, remaining / 0.3)))

    def _draw_caption(self, painter, shot: dict, progress: float) -> None:
        from PySide6.QtCore import QRectF, Qt
        from PySide6.QtGui import QColor, QFont

        alpha = self._caption_alpha(shot, progress)
        if alpha <= 0.0:
            return
        eyebrow_font = QFont("Microsoft YaHei", 9)
        eyebrow_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.4)
        title_font = QFont("Microsoft YaHei", 16)
        title_font.setWeight(QFont.Weight.DemiBold)
        sub_font = QFont("Microsoft YaHei", 9)

        painter.setFont(eyebrow_font)
        painter.setPen(QColor(ACCENT))
        painter.setOpacity(alpha)
        painter.drawText(
            QRectF(0, 990, CANVAS[0], 18),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            shot["eyebrow"],
        )
        painter.setFont(title_font)
        painter.setPen(QColor(INK))
        painter.drawText(
            QRectF(0, 1006, CANVAS[0], 32),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            shot["title"],
        )
        painter.setFont(sub_font)
        painter.setPen(QColor(MUTED))
        painter.drawText(
            QRectF(0, 1042, CANVAS[0], 20),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            shot["sub"],
        )
        painter.setOpacity(1.0)

    def _draw_title_card(self, painter, shot: dict, progress: float) -> None:
        from PySide6.QtCore import QRectF, Qt
        from PySide6.QtGui import QColor, QFont

        alpha = min(1.0, progress * shot["duration"] / 0.6)
        painter.setOpacity(alpha)
        title_font = QFont("Microsoft YaHei", 40)
        title_font.setWeight(QFont.Weight.Bold)
        sub_font = QFont("Microsoft YaHei", 12)
        sub_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 2.0)
        painter.setFont(title_font)
        painter.setPen(QColor(INK))
        painter.drawText(
            QRectF(0, 414, CANVAS[0], 70),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            shot["title"],
        )
        line_w = 72 * min(1.0, progress * shot["duration"] / 0.5)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(ACCENT))
        painter.drawRect(QRectF(CANVAS[0] / 2 - line_w / 2, 502, line_w, 3))
        painter.setFont(sub_font)
        painter.setPen(QColor(MUTED))
        painter.drawText(
            QRectF(0, 526, CANVAS[0], 30),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            shot["sub"],
        )
        painter.setOpacity(1.0)

    def _draw_stats_card(self, painter, shot: dict, progress: float) -> None:
        from PySide6.QtCore import QRectF, Qt
        from PySide6.QtGui import QColor, QFont

        alpha = min(1.0, progress * shot["duration"] / 0.5)
        painter.setOpacity(alpha)
        title_font = QFont("Microsoft YaHei", 28)
        title_font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(title_font)
        painter.setPen(QColor(INK))
        painter.drawText(
            QRectF(0, 352, CANVAS[0], 54),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            shot["title"],
        )
        rule_w = 640 * min(1.0, progress * shot["duration"] / 0.9)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 26))
        painter.drawRect(QRectF(CANVAS[0] / 2 - rule_w / 2, 436, rule_w, 1))
        number_font = QFont("Microsoft YaHei", 50)
        number_font.setWeight(QFont.Weight.Bold)
        label_font = QFont("Microsoft YaHei", 11)
        columns = len(shot["stats"])
        gap = 320
        origin = CANVAS[0] / 2 - (columns - 1) * gap / 2
        for index, (number, label) in enumerate(shot["stats"]):
            x = origin + index * gap
            painter.setFont(number_font)
            painter.setPen(QColor(ACCENT))
            painter.drawText(
                QRectF(x - 150, 468, 300, 80),
                int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
                number,
            )
            painter.setFont(label_font)
            painter.setPen(QColor(MUTED))
            painter.drawText(
                QRectF(x - 150, 552, 300, 26),
                int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
                label,
            )
        painter.setOpacity(1.0)

    def render_shot(self, shot: dict, progress: float):
        from PySide6.QtGui import QImage, QPainter

        image = QImage(*CANVAS, QImage.Format.Format_RGB32)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        self._background(painter)
        if shot["kind"] == "app":
            self._draw_app(painter, shot, progress)
            self._draw_caption(painter, shot, progress)
        elif shot["kind"] == "title":
            self._draw_title_card(painter, shot, progress)
        else:
            self._draw_stats_card(painter, shot, progress)
        painter.end()
        return image

    def render(self, t: float):
        """成片时间 ``t`` 的画面；镜头交界处做交叉淡化。"""
        from PySide6.QtGui import QImage, QPainter

        index = next(
            (i for i, span in enumerate(self.spans) if span["start"] <= t < span["end"]),
            len(self.spans) - 1,
        )
        span = self.spans[index]
        progress = (t - span["start"]) / max(1e-6, span["end"] - span["start"])
        image = self.render_shot(span, progress)
        if index > 0 and t - span["start"] < FADE:
            previous = self.spans[index - 1]
            alpha = (t - span["start"]) / FADE
            before = self.render_shot(previous, 1.0)
            painter = QPainter(image)
            painter.setOpacity(1.0 - alpha)
            painter.drawImage(0, 0, before)
            painter.end()
        total = min(1.0, t / max(1e-6, self.duration))
        painter = QPainter(image)
        self._draw_bar(painter, index, total)
        painter.end()
        return image


def _render_all(compositor: "Compositor", output: Path, ffmpeg: str | None) -> int:
    frames_dir = output / "render"
    frames_dir.mkdir(parents=True, exist_ok=True)
    count = int(round(compositor.duration * OUTPUT_FPS))
    for index in range(count):
        image = compositor.render(index / OUTPUT_FPS)
        target = frames_dir / f"{index:04d}.jpg"
        if not image.save(str(target), "JPEG", 95):
            raise ComposeError(f"无法保存成片帧 {target}")
        if index % 60 == 0:
            print(f"  渲染 {index}/{count}", flush=True)
    print(f"渲染完成：{count} 帧 / {compositor.duration:.1f}s → {frames_dir}", flush=True)
    if ffmpeg is None:
        return 0
    video = output / "demo.mp4"
    command = [
        ffmpeg, "-y", "-framerate", str(OUTPUT_FPS),
        "-i", str(frames_dir / "%04d.jpg"),
        "-c:v", "libx264", "-preset", "medium", "-crf", "17",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(video),
    ]
    completed = subprocess.run(command, capture_output=True, text=True)
    if completed.returncode:
        raise ComposeError(f"ffmpeg 编码失败:\n{completed.stderr[-2000:]}")
    print(f"视频已生成：{video}（{video.stat().st_size / 1e6:.1f} MB）", flush=True)
    return 0


def _find_ffmpeg() -> str | None:
    """先看 PATH，再看 winget 安装目录；找不到就只渲染帧。"""
    import os
    import shutil

    found = shutil.which("ffmpeg")
    if found:
        return found
    local_app_data = Path(os.environ.get("LOCALAPPDATA", ""))
    packages = local_app_data / "Microsoft" / "WinGet" / "Packages"
    if not packages.is_dir():
        return None
    for package in packages.glob("Gyan.FFmpeg*"):
        for exe in package.rglob("ffmpeg.exe"):
            return str(exe)
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="录制目录（含 manifest.json）")
    parser.add_argument("--output", type=output_argument, required=True, help="成片输出目录")
    parser.add_argument("--ffmpeg", help="ffmpeg 可执行文件；省略时只渲染帧不编码")
    parser.add_argument(
        "--preview",
        type=float,
        nargs="*",
        help="只渲染这些时间点（秒）的静帧到 <output>/preview，用于检查构图",
    )
    args = parser.parse_args(argv)

    os_qt()
    source = args.input.resolve()
    output = args.output.resolve()
    if output == source or source in output.parents:
        parser.error(f"输出目录不能位于录制输入目录中: {output}")
    if output.exists():
        parser.error(f"请选择新的输出目录，目录已存在: {output}")
    output.mkdir(parents=True)
    manifest = _load_manifest(source)
    compositor = Compositor(source, manifest)
    print(
        f"素材 {len(manifest['frames'])} 帧 / {manifest['duration']:.1f}s；"
        f"成片 {compositor.duration:.1f}s / {len(SHOTS)} 个镜头",
        flush=True,
    )

    if args.preview is not None:
        preview_dir = output / "preview"
        preview_dir.mkdir(parents=True, exist_ok=True)
        times = args.preview or [
            (span["start"] + span["end"]) / 2 for span in compositor.spans
        ]
        for t in times:
            image = compositor.render(min(t, compositor.duration - 0.01))
            target = preview_dir / f"at-{t:05.1f}s.jpg"
            image.save(str(target), "JPEG", 95)
            print(f"  预览 {t:.1f}s → {target.name}", flush=True)
        return 0

    return _render_all(compositor, output, args.ffmpeg or _find_ffmpeg())


def os_qt() -> None:
    """渲染只需要 Qt 与字体数据库，不需要打开窗口。

    不强制 ``offscreen``：离屏平台的字体引擎给不出中文字形，字幕会变成方块；
    这里用本机桌面平台创建 ``QGuiApplication``，只画图不建窗口。
    """
    import os

    from PySide6.QtGui import QGuiApplication

    os.environ.pop("QT_QPA_PLATFORM", None)
    if QGuiApplication.instance() is None:
        QGuiApplication([])


if __name__ == "__main__":
    raise SystemExit(main())
