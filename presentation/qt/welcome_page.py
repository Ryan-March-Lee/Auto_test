"""启动欢迎页与测试模式选择。"""

from functools import lru_cache

from PySide6.QtCore import (
    QEasingCurve,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPixmap,
)
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .theme import FONT_FAMILIES, WELCOME_BACKGROUND_FILE
from .test_mode import apply_test_mode
from .welcome_paint import (
    FILL_DURATION,
    FOREGROUND_DURATION,
    LOAD_LINK_POINT_SIZE,
    MODE_BUTTON_POINT_SIZE,
    REFERENCE_SIZE,
    SCALE_MAX,
    SCALE_MIN,
    SUBTITLE_POINT_SIZE,
    TITLE_POINT_SIZE,
    _mode_button_font,
    _mode_button_pill,
    _mode_button_shadow_paths,
    _sweep_circle,
    mode_button_size,
    mode_button_text_width,
    paint_mode_button,
)


@lru_cache(maxsize=1)
def _welcome_background() -> QPixmap:
    """欢迎页背景图；只解码一次，缩放交给绘制时完成。"""
    return QPixmap(str(WELCOME_BACKGROUND_FILE))


class ModeChoiceButton(QPushButton):
    """欢迎页的模式选择按钮：白色胶囊 + 从左侧涌入并放大的圆形色块。

    复现某按钮动效：静止时按钮是一枚白胶囊，右侧一个描边圆里放着 45° 的上箭头；悬停时
    与按钮等宽的圆形色块从左侧画布外滑入并放大到 1.5 倍，被胶囊的裁剪收成一块扫过去的
    色块（700ms）；文字随着色块扫过之处转白，箭头从 45° 转到 90°、描边圆淡成实心白圆
    （300ms，线性）。

    QSS 表达不了这段效果（伪元素、``transition`` 与 ``transform`` 都不在样式表能力里），
    所以按钮整块自绘：``paintEvent`` 依次画投影、胶囊底、圆形色块、白描边、文字与箭头，
    数值由 ``QVariantAnimation`` 推进。颜色仍取自 :data:`theme.TOKENS`，与全局主题同源。

    胶囊与字号按 :meth:`set_scale` 给出的比例整体缩放（由 :class:`WelcomePage` 按窗口
    尺寸算出），于是窗口化与全屏下按钮和标题的相对大小一致；四周画阴影的留白固定不变。
    """

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("welcomeChoice")
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        #: 当前缩放：1 表示按设计基准尺寸绘制。
        self._scale = 1.0
        self._font = _mode_button_font(MODE_BUTTON_POINT_SIZE)

        #: 色块扫入进度与前景（文字/箭头）进度，各自一条时间轴。
        self._fill = 0.0
        self._foreground = 0.0
        #: 焦点框只在键盘走到这里时画：鼠标点出来的焦点不该在胶囊外留一圈蓝线。
        self._focus_visible = False
        self._shadow_paths: list[QPainterPath] = []

        self._fill_animation = QVariantAnimation(self)
        self._fill_animation.setEasingCurve(self._sweep_curve())
        self._fill_animation.valueChanged.connect(self._set_fill)

        self._foreground_animation = QVariantAnimation(self)
        self._foreground_animation.setEasingCurve(QEasingCurve.Type.Linear)
        self._foreground_animation.valueChanged.connect(self._set_foreground)

    @staticmethod
    def _sweep_curve() -> QEasingCurve:
        """原效果里 ``transition-all`` 的默认缓动 ``cubic-bezier(0.4, 0, 0.2, 1)``。"""
        curve = QEasingCurve(QEasingCurve.Type.BezierSpline)
        curve.addCubicBezierSegment(
            QPointF(0.4, 0.0), QPointF(0.2, 1.0), QPointF(1.0, 1.0)
        )
        return curve

    # ---- 尺寸 ---------------------------------------------------------------

    def set_scale(self, scale: float) -> None:
        """按窗口尺寸等比缩放胶囊与字号；留白固定，投影轮廓下次布局时重建。"""
        scale = max(0.1, float(scale))
        if abs(scale - self._scale) < 1e-3:
            return
        self._scale = scale
        self._font = _mode_button_font(MODE_BUTTON_POINT_SIZE * scale)
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt 覆盖方法
        return mode_button_size(self.text(), self._scale)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt 覆盖方法
        return self.sizeHint()

    def _text_width(self) -> float:
        """文字宽度（见 :func:`mode_button_text_width`）。"""
        return mode_button_text_width(self.text(), self._scale)

    def _pill_rect(self) -> QRectF:
        """胶囊本体在控件里的矩形（见 :func:`_mode_button_pill`）。"""
        return _mode_button_pill(QRectF(self.rect()))

    # ---- 动画 ---------------------------------------------------------------

    def _set_fill(self, value: float) -> None:
        self._fill = float(value)
        self.update()

    def _set_foreground(self, value: float) -> None:
        self._foreground = float(value)
        self.update()

    @staticmethod
    def _start(
        animation: QVariantAnimation, current: float, target: float, duration: int
    ) -> None:
        """从当前进度走到目标进度；剩余距离越短用时越短，中途折返不会重新走满。"""
        animation.stop()
        distance = abs(target - current)
        if distance < 1e-4:
            return
        animation.setDuration(max(1, round(duration * distance)))
        animation.setStartValue(current)
        animation.setEndValue(target)
        animation.start()

    def _animate_to(self, target: float) -> None:
        self._start(self._fill_animation, self._fill, target, FILL_DURATION)
        self._start(
            self._foreground_animation, self._foreground, target, FOREGROUND_DURATION
        )

    def enterEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        self._animate_to(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        self._animate_to(0.0)
        super().leaveEvent(event)

    def focusInEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        """只有 Tab/快捷键走过来的焦点才画焦点框（与网页的 ``:focus-visible`` 同理）。"""
        self._focus_visible = event.reason() not in (
            Qt.FocusReason.MouseFocusReason,
            Qt.FocusReason.ActiveWindowFocusReason,
            Qt.FocusReason.PopupFocusReason,
            Qt.FocusReason.OtherFocusReason,
        )
        self.update()
        super().focusInEvent(event)

    def focusOutEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        self._focus_visible = False
        self.update()
        super().focusOutEvent(event)

    def hideEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        """页面切走时立刻回到静止态，避免带着半块色块再回到欢迎页。"""
        self._fill_animation.stop()
        self._foreground_animation.stop()
        self._fill = 0.0
        self._foreground = 0.0
        super().hideEvent(event)

    # ---- 绘制 ---------------------------------------------------------------

    def resizeEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        super().resizeEvent(event)
        self._rebuild_shadow()

    def _rebuild_shadow(self) -> None:
        """预算投影轮廓（见 :func:`_mode_button_shadow_paths`）：同一尺寸只算一次。"""
        pill = self._pill_rect()
        self._shadow_paths = list(
            _mode_button_shadow_paths(
                (pill.x(), pill.y(), pill.width(), pill.height())
            )
        )

    def paintEvent(self, event):  # noqa: N802 - Qt 覆盖方法
        """整块交给 :func:`paint_mode_button`：QML 的绘制项调用同一个函数。"""
        painter = QPainter(self)
        paint_mode_button(
            painter,
            QRectF(self.rect()),
            self.text(),
            scale=self._scale,
            sweep=self._fill,
            foreground=self._foreground,
            pressed=self.isDown(),
            focus_visible=self._focus_visible,
            shadow_paths=self._shadow_paths,
        )

    def _sweep_circle(self, pill: QRectF) -> QPainterPath:
        """色块当前占据的圆形区域（见 :func:`_sweep_circle`）。"""
        return _sweep_circle(pill, self._fill)


class WelcomePage(QWidget):
    """每次启动首先展示的测试模式入口。

    整页只有背景图、标题与两个模式按钮：背景图由本页自绘铺满，标题与按钮摆在图中
    偏上的天空区域，避免压住下方的仪器场景；图上再叠一层自上而下变淡的黑色蒙版，
    让白字在明暗不定的照片底上依然醒目。两个按钮的悬停动效见
    :class:`ModeChoiceButton`。

    版式按 :data:`REFERENCE_SIZE` 设计，文字与按钮随窗口尺寸整体缩放（见
    :meth:`_layout_scale`）：全屏与窗口化都保持同一版面比例，窗口变小时字不会显得
    顶破画面，变大时也不会缩成一小团。
    """

    mode_selected = Signal(bool)
    #: 用户点击模式按钮下方的“加载配置”链接；选择已保存配置与切页由窗口完成。
    load_config_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("welcomePage")
        #: 当前缩放，由 :meth:`_apply_scale` 按窗口尺寸维护。
        self._scale = 0.0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(48, 32, 48, 40)
        layout.setSpacing(0)
        layout.addStretch(2)

        title = QLabel("功放自动测试系统")
        title.setObjectName("welcomeTitle")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)

        subtitle = QLabel("请选择本次测试模式")
        subtitle.setObjectName("welcomeSubtitle")
        subtitle.setAlignment(Qt.AlignCenter)
        layout.addSpacing(6)
        layout.addWidget(subtitle)
        layout.addSpacing(28)

        no_driver = ModeChoiceButton("无驱放测试")
        with_driver = ModeChoiceButton("有驱放测试")
        no_driver.clicked.connect(lambda: self.mode_selected.emit(False))
        with_driver.clicked.connect(lambda: self.mode_selected.emit(True))

        buttons = QHBoxLayout()
        buttons.setSpacing(16)
        buttons.addStretch(1)
        buttons.addWidget(no_driver)
        buttons.addWidget(with_driver)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        # 模式按钮不是唯一入口：已保存配置可以直接从这里加载。链接是透明的白色
        # 下划线小字，紧跟在按钮行下面并保持居中；具体外观在 theme.py 的
        # ``QPushButton#welcomeLoadConfig`` 里，字号随窗口缩放。
        load_link = QPushButton("加载配置")
        load_link.setObjectName("welcomeLoadConfig")
        load_link.setFlat(True)
        load_link.setCursor(Qt.PointingHandCursor)
        load_link.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        link_font = QFont()
        link_font.setFamilies(list(FONT_FAMILIES))
        link_font.setWeight(QFont.Normal)
        link_font.setUnderline(True)
        load_link.setFont(link_font)
        load_link.clicked.connect(self.load_config_requested.emit)

        link_row = QHBoxLayout()
        link_row.setSpacing(0)
        link_row.addStretch(1)
        link_row.addWidget(load_link)
        link_row.addStretch(1)
        layout.addSpacing(14)
        layout.addLayout(link_row)

        layout.addStretch(5)

        self._title = title
        self._subtitle = subtitle
        self._buttons = (no_driver, with_driver)
        self._load_link = load_link
        # 构造时窗口还没有实际尺寸，先按缩放 1 落一遍字号，避免露出样式表的通用字号。
        self._apply_scale(force=True)

    def use_quick_view(self) -> None:
        from .quick.configuration_form import mount_form
        from .quick.welcome import WelcomeBinding

        layout = self.layout()
        while layout.count():
            layout.takeAt(0)
        for widget in (self._title, self._subtitle, *self._buttons, self._load_link):
            widget.hide()
        layout.setContentsMargins(0, 0, 0, 0)
        host, self._quick_view = mount_form(self, "Welcome.qml", WelcomeBinding)
        layout.addWidget(host)

    # ---- 随窗口缩放 ---------------------------------------------------------

    def _layout_scale(self) -> float:
        """当前窗口相对设计基准的缩放：取宽高两个比例中较小的一个，再夹到上下限内。"""
        if self.width() <= 0 or self.height() <= 0:
            return 1.0
        ratio = min(
            self.width() / max(1, REFERENCE_SIZE.width()),
            self.height() / max(1, REFERENCE_SIZE.height()),
        )
        return max(SCALE_MIN, min(SCALE_MAX, ratio))

    def _apply_scale(self, force: bool = False) -> None:
        """按当前窗口尺寸更新标题、副标题与模式按钮的字号（及按钮胶囊）。"""
        scale = self._layout_scale()
        if not force and abs(scale - self._scale) < 0.005:
            return
        self._scale = scale
        self._apply_font_size(self._title, TITLE_POINT_SIZE * scale)
        self._apply_font_size(self._subtitle, SUBTITLE_POINT_SIZE * scale)
        self._apply_font_size(self._load_link, LOAD_LINK_POINT_SIZE * scale)
        for button in self._buttons:
            button.set_scale(scale)

    @staticmethod
    def _apply_font_size(widget: QWidget, point_size: float) -> None:
        """把字号写进控件自己的样式表。

        全局样式表里的 ``QWidget { font-size }`` 会盖掉 ``setFont``，而控件自己的
        样式表优先于应用样式表，因此这里是唯一能让字号随窗口变化、又不失其他规则的
        写法；``QLabel#welcomeTitle`` 与 ``QPushButton#welcomeLoadConfig`` 的颜色、
        字重、下划线与内边距仍然照旧生效。
        """
        widget.setStyleSheet(f"font-size: {point_size:.1f}pt;")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_scale()

    def paintEvent(self, event):
        """背景图 + 覆盖其上的黑色渐变蒙版。

        样式表的 ``background-image`` 在这里不可靠：页面里放了按钮（子控件），且页面上方
        有 ``addStretch`` 时，Qt 只在按钮与边距附近画这层背景，中间大片区域退回窗口底色
        （实测如此，与布局参数组合有关）。自绘则不受布局结构影响。

        蒙版自上而下逐渐变淡（顶部最深），标题与按钮所在的偏上区域因此有足够对比度，
        下方的仪器与桌面保留原图亮度；子控件在这些之后再叠上去，不受蒙版影响。
        """
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.palette().window())
        background = _welcome_background()
        if not background.isNull():
            painter.drawPixmap(self.rect(), background, background.rect())
        mask = QLinearGradient(0.0, 0.0, 0.0, float(self.height()))
        for stop, alpha in _MASK_STOPS:
            mask.setColorAt(stop, QColor(0, 0, 0, alpha))
        painter.fillRect(self.rect(), QBrush(mask))


#: 蒙版沿页面高度（相对位置, 黑色不透明度 0..255）：顶部最深，到底部完全透出原图。
_MASK_STOPS = ((0.0, 130), (0.28, 96), (0.55, 40), (0.78, 0), (1.0, 0))


__all__ = ["ModeChoiceButton", "WelcomePage"]
