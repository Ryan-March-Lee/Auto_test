"""设备发现的展示卡片：一台仪器一张圆角卡片。

卡片结构（自上而下）：

- 设备码缩写：第一行，加粗放大的等宽字，只写缩写设备码本身（如 ``DP8B1519``、
  ``5462``；设备表还没有缩写码时退回完整设备码，见 :func:`device_code`），现场对机时
  一眼看清——卡片里字号最大、最先读到的是“这是哪一台”；
- 图片区：仪器实拍图直接摆在本色卡片上（不加底板、不描边）。照片的留白各不相同
  （有的图仪器几乎顶到边，有的只占六成），所以缩放的对象是**仪器主体的包围盒**而不是
  整张画布：先找出主体边界，再把这一块等比放进图片区（不裁切仪器），几张图的“视觉
  体积”因此对齐；
- 型号与角色（如 ``DP832A·电源``、``SMW200A·信号发生器``）：型号下面的一行小字，
  用间隔号连起来，一眼看出这台仪器的型号和它在本次测试里承担的角色；
- 地址：最下面一行的灰色小字，只写本次扫描得到的 IP（如 ``192.168.1.102``）。地址会
  漂移，所以不参与身份，只作连接信息。

卡片只负责显示与选中状态，不知道扫描结果的数据结构：选择、应用与校验仍由
:class:`presentation.qt.instrument_discovery_panel.InstrumentDiscoveryPanel` 负责。

**选中状态只用底色、文字色与仪器图表达**：未选中的可勾选卡片是灰底、型号·角色灰字、
仪器图去色变淡；选中后换成白底黑字与彩色原图，两种状态的边框都是 1px（见
:func:`card_border_width`）。不可应用的卡片沿用未选中的灰底灰字，但它不参与选中，
仪器图保持彩色原样。

**卡片内容是一份纯数据**（:class:`InstrumentCardData`）：面板从扫描结果算出“第一行写
什么、图片用哪张、状态说明是什么”，把这份数据同时交给真实卡片
（:class:`InstrumentCard`）和之后的动画资产；卡片与动画因此读同一份内容，动画不必回头
读扫描结果 DTO 或问卡片控件要文字。

卡片尺寸（:data:`CARD_WIDTH` × :data:`CARD_HEIGHT`，必要时缩到
:data:`CARD_MIN_WIDTH`）与圆角（:data:`presentation.qt.theme.CARD_RADIUS`）是设备发现页的
唯一定义：“查找设备”那张卡片按钮（:mod:`presentation.qt.scan_card`）按它取大小与圆角，
因此按钮与仪器卡片始终同形同大；结果区在窄窗口里会把卡片等比收窄到能一行排下 6 张，
宽窗口里则恢复 :data:`CARD_WIDTH`。
图片按“角色 / 型号关键字”在 ``assets/instrument_pic/`` 里查找，找不到时留空；
图片只解码一次并缓存（照片单张最大 4.7 MB，重复解码会明显拖慢一次扫描后的刷新）。

**卡片内部几何也只有这一份**：内容边距、间距、设备码/图片/地址行高与图片内缩以
:data:`CARD_CONTENT_MARGINS`、:data:`CARD_CONTENT_SPACING`、:data:`CARD_CODE_HEIGHT`、
:data:`CARD_PICTURE_HEIGHT`、:data:`CARD_ADDRESS_HEIGHT`、:data:`CARD_PICTURE_MARGIN`
给出，行位置由 :func:`card_row_plan` 一次算定（也提供 :func:`card_inner_rect`、
:func:`card_code_rect`、:func:`card_picture_rect`、:func:`card_address_rect` 这几个
单行查询）。真实卡片按这份行计划钉住每一行的高度，动画正面
（:mod:`presentation.qt.card_assets`）按同一份行计划画字；图片按“仪器主体放大”的规则
由 :func:`picture_target_rect` 统一计算，因此资产不必截取控件也能与真实卡片同形。
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QFrame, QLabel, QSizePolicy, QVBoxLayout, QWidget

from .instrument_card_model import (
    CARD_ADDRESS_HEIGHT,
    CARD_BORDER_WIDTH,
    CARD_CODE_HEIGHT,
    CARD_CONTENT_MARGINS,
    CARD_CONTENT_SPACING,
    CARD_HEIGHT,
    CARD_PICTURE_HEIGHT,
    CARD_PICTURE_MUTED_OPACITY,
    CARD_WIDTH,
    InstrumentCardData,
    InstrumentPicture,
    card_border_width,
    card_row_plan,
    instrument_picture,
    picture_target_rect,
)
from .theme import TOKENS, set_tone

__all__ = ["InstrumentCard", "InstrumentCardData", "InstrumentImage"]


class InstrumentImage(QWidget):
    """图片区：按仪器主体等比放入卡片，不裁切仪器，也不垫底板描边。

    缩放的是主体包围盒而不是整张照片：留白多少不再影响仪器在卡片上的视觉大小。
    """

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._picture = InstrumentPicture(QPixmap(), QRectF())
        self._muted = False
        self.setFixedHeight(CARD_PICTURE_HEIGHT)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.setAttribute(Qt.WA_StyledBackground, True)

    def set_picture(self, path: Path | None) -> None:
        self._picture = instrument_picture(path)
        self.update()

    def set_muted(self, muted: bool) -> None:
        """去色并变淡（未选中卡片）；选中后由卡片调回彩色原图。"""
        muted = bool(muted)
        if muted == self._muted:
            return
        self._muted = muted
        self.update()

    def is_muted(self) -> bool:
        return self._muted

    def has_picture(self) -> bool:
        return not self._picture.is_empty()

    def sizeHint(self) -> QSize:
        return QSize(CARD_WIDTH, CARD_PICTURE_HEIGHT)

    def source_rect(self) -> QRectF:
        """要从原图里取的那一块（原图像素坐标）：仪器主体，没有图片时为空。"""
        return self._picture.source_rect()

    def picture_rect(self) -> QRectF:
        """仪器图实际画出的矩形（图片区坐标）：只由主体决定，与照片留白无关。"""
        return picture_target_rect(self.source_rect(), QRectF(self.rect()))

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        # 图片直接画在卡片本色上：底板与描边都由样式表关掉，这里只画仪器图；
        # 只画主体那一块，等比缩放并居中。未选中时先换成去色版并降低不透明度，
        # 选中后恢复彩色原图（与动画正面用同一份去色位图、同一个不透明度）。
        picture = self._picture.display_pixmap(self._muted)
        if picture.isNull():
            # 没有对应图片时不画任何图形，只留一行淡字，避免看起来像加载失败。
            # 颜色取界面里的浅灰令牌：动画正面（presentation.qt.card_assets）用同一个值，
            # 两边因此不会一边是令牌色、一边是调色板派生出来的另一种灰。
            painter.setPen(QColor(TOKENS["text_muted"]))
            painter.drawText(self.rect(), Qt.AlignCenter, "暂无图片")
            return
        destination = self.picture_rect()
        source = self.source_rect()
        if destination.isEmpty() or source.isEmpty():
            return
        if self._muted:
            painter.setOpacity(CARD_PICTURE_MUTED_OPACITY)
        painter.drawPixmap(destination, picture, source)


class _ElidedLabel(QLabel):
    """单行标签：放不下时右侧省略，``text()`` 仍返回完整文字。

    卡片只有 170px 宽，``未知设备 (N9020A)`` 这类名字放不下时直接裁掉看起来像排版错误；
    省略号既保持卡片整齐，又不丢信息（完整内容见悬浮提示）。
    """

    def __init__(self, text: str = "", parent: Any = None) -> None:
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        rect = self.contentsRect()
        text = self.fontMetrics().elidedText(
            self.text(), Qt.ElideRight, max(0, rect.width())
        )
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.drawText(rect, int(self.alignment()), text)




class InstrumentCard(QFrame):
    """一张设备卡片：第一行是加粗放大的设备码缩写，图片其次，下面是型号·角色与地址。

    卡片由 :class:`InstrumentCardData` 构建：凡是卡片上出现的文字与图片都来自那份数据，
    卡片不解析扫描结果，也不替面板决定“写什么”。卡片是可选控件：可以勾选的选择显示为
    “点击切换选中”的整块卡片（``checkable=True``），不能应用的设备（无法识别、未登记、
    未分配角色）只显示带警示色的状态说明，不可选中。
    """

    activated = Signal(object)

    def __init__(
        self,
        data: InstrumentCardData,
        *,
        tag: Any = None,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("instrumentCard")
        self.setFrameShape(QFrame.NoFrame)
        self.setProperty("checked", False)
        self.setProperty("enabled-state", data.checkable)
        # 行计划要等所有标签都在位之后才能应用；``setFixedSize`` 会在构造途中触发一次
        # ``resizeEvent``，那时子控件还不存在。
        self._row_plan_ready = False
        self.setFixedWidth(CARD_WIDTH)
        self.setFixedHeight(CARD_HEIGHT)
        # 尺寸固定：卡片高度不随卡片区拉伸，也不被父窗口压成一条。
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self._checkable = bool(data.checkable)
        self._checked = bool(data.checked) and self._checkable
        # 卡片此刻显示的内容：选中状态以卡片实际能显示出来的为准（不能应用的卡片
        # 不会因为数据里勾着就真的选中），所以这里存一份规整后的快照。
        self._data = replace(data, checked=self._checked)
        self.tag = tag
        if self._checkable:
            self.setCursor(Qt.PointingHandCursor)
        if data.tooltip:
            self.setToolTip(data.tooltip)

        layout = QVBoxLayout(self)
        # 上下留白比左右多一点：第一行设备码不贴卡片上沿，卡片上部因此不显得挤。
        # 每行高度由 :func:`card_row_plan` 钉住（见 :meth:`_apply_row_plan`），这里的
        # 弹性留白只能吃掉行计划剩下的那一段。
        layout.setContentsMargins(*CARD_CONTENT_MARGINS)
        layout.setSpacing(CARD_CONTENT_SPACING)

        # 第一行：缩写设备码——只写码本身（型号在最下面一行），现场对机时一眼看清；
        # 这是卡片里字号最大、最加粗的一行。
        self.code_label = QLabel(data.code, self)
        self.code_label.setObjectName("instrumentCardCode")
        self.code_label.setMargin(2)
        # 设备码整段都要能读到：允许折成两行，而不是截断；单行时在两行高度里居中。
        self.code_label.setAlignment(Qt.AlignHCenter | Qt.AlignVCenter)
        self.code_label.setWordWrap(True)
        self.code_label.setFixedHeight(CARD_CODE_HEIGHT)
        layout.addWidget(self.code_label)

        # 第二行：仪器图，直接贴在卡片本色上。
        self.image = InstrumentImage(self)
        self.image.setObjectName("instrumentCardImage")
        self.image.set_picture(data.picture_path)
        layout.addWidget(self.image)

        # 状态说明（不能应用的原因）紧跟在图片下：下面留给型号·角色与地址。
        # 状态说明始终存在（可应用的卡片文字为空）：卡片等高，状态出现/消失不会跳动。
        self.status_label = QLabel(data.status, self)
        self.status_label.setObjectName("instrumentCardStatus")
        self.status_label.setWordWrap(True)
        self.status_label.setVisible(bool(data.status))
        set_tone(self.status_label, "warning")
        layout.addWidget(self.status_label)

        layout.addStretch(1)

        # 型号·角色：比设备码小一号的一行，写“型号·角色”（如 ``DP832A·电源``）。
        self.name_label = _ElidedLabel(data.caption(), self)
        self.name_label.setObjectName("instrumentCardName")
        self.name_label.setAlignment(Qt.AlignCenter)
        self.name_label.setTextInteractionFlags(Qt.NoTextInteraction)
        layout.addWidget(self.name_label)

        # 最下面一行：本次扫描得到的 IP，灰色小字。地址会漂移，只是连接信息。
        self.address_label = _ElidedLabel(data.address, self)
        self.address_label.setObjectName("instrumentCardAddress")
        self.address_label.setAlignment(Qt.AlignCenter)
        self.address_label.setFixedHeight(CARD_ADDRESS_HEIGHT)
        self.address_label.setTextInteractionFlags(Qt.NoTextInteraction)
        self.address_label.setVisible(bool(data.address))
        layout.addWidget(self.address_label)
        self._bind_tooltips()
        self._apply_check_state()
        self._row_plan_ready = True
        self._apply_row_plan()

    # ---------- 行位置 ----------

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_row_plan()

    def changeEvent(self, event) -> None:
        # 样式表重新应用时 Qt 会按边框粗细改动控件的内容边距：行位置要重新对齐一次。
        super().changeEvent(event)
        if event.type() == QEvent.StyleChange:
            self._apply_row_plan()

    def _apply_row_plan(self) -> None:
        """把每一行钉在 :func:`card_row_plan` 给出的位置上。

        行高全部固定之后，竖直布局里只剩计划预留的那段弹性留白，真实卡片的行位置因此
        与动画正面逐像素同源：动画不必截取控件，也不会因为标签自己的折行结果与资产算法
        不同而错开。宽度变化（结果区会把卡片收窄到 :data:`CARD_MIN_WIDTH`）时状态说明
        会重新折行，所以这里也随 ``resizeEvent`` 重算。

        布局边距按“计划的内容区减去控件自己的内容边距”反算：Qt 只在第一次应用样式表时
        按边框粗细设置内容边距，之后重新应用样式表不会改它；直接套用会让行位置与行计划
        差 1px。
        """
        if not getattr(self, "_row_plan_ready", False):
            return
        plan = card_row_plan(self._data, self.width(), self.height())
        layout = self.layout()
        if layout is not None:
            margins = self.contentsMargins()
            layout.setContentsMargins(
                int(plan.inner.left()) - margins.left(),
                int(plan.inner.top()) - margins.top(),
                self.width() - int(plan.inner.right()) - margins.right(),
                self.height() - int(plan.inner.bottom()) - margins.bottom(),
            )
        self.code_label.setFixedHeight(max(1, int(plan.code.height())))
        self.image.setFixedHeight(max(1, int(plan.picture.height())))
        self.name_label.setFixedHeight(max(1, int(plan.caption.height())))
        if not plan.status.isEmpty():
            self.status_label.setFixedHeight(int(plan.status.height()))
        if not plan.address.isEmpty():
            self.address_label.setFixedHeight(int(plan.address.height()))

    # ---------- 内容 ----------

    @property
    def data(self) -> InstrumentCardData:
        """这张卡片此刻显示的内容（只读快照）。

        选中与状态说明变化时由 :meth:`set_checked` / :meth:`set_status` 一起更新，
        所以 ``card.data`` 始终等于卡片上写着的、选中的东西；面板把这份快照交给
        动画资产，动画不必回头读扫描结果或向控件要文字。
        """
        return self._data

    def _bind_tooltips(self) -> None:
        base = self.toolTip()
        for label in (
            self.name_label,
            self.code_label,
            self.status_label,
            self.address_label,
        ):
            label.setToolTip(base)

    # ---------- 选中状态 ----------

    @property
    def checkable(self) -> bool:
        return self._checkable

    def is_checked(self) -> bool:
        return self._checked

    def set_checked(self, checked: bool, *, emit: bool = False) -> None:
        """切换选中状态；``emit=False`` 用于批量设置（如“全选”），不触发“用户点击”。"""
        if not self._checkable:
            return
        checked = bool(checked)
        if checked == self._checked:
            return
        self._checked = checked
        self._data = replace(self._data, checked=checked)
        self._apply_check_state()
        # 重新应用样式表可能改动控件的内容边距：行位置再对齐一次（行计划本身不随选中变化，
        # 见 :func:`card_border_width`）。
        self._apply_row_plan()
        if emit:
            self.activated.emit(self)

    def toggle(self) -> None:
        self.set_checked(not self._checked, emit=True)

    def _apply_check_state(self) -> None:
        self.setProperty("checked", self._checked)
        # 型号·角色的文字色也跟着选中走。Qt 不会在父控件的动态属性变化时重算子控件的
        # 后代选择器，所以这里把同一个属性也写在标签上，并单独重装它的样式。
        self.name_label.setProperty("checked", self._checked)
        # 未选中的可勾选卡片把仪器图去色变淡，选中后恢复彩色；不可应用的卡片保持原图。
        self.image.set_muted(self._checkable and not self._checked)
        for widget in (self, self.name_label):
            style = widget.style()
            if style is not None:
                style.unpolish(widget)
                style.polish(widget)
        self.update()

    def set_status(self, text: str) -> None:
        """更新卡片上的状态说明（例如“未登记 · 不能应用”）；空串表示不显示。"""
        self.status_label.setText(text)
        self.status_label.setVisible(bool(text))
        self.status_label.setToolTip(self.toolTip())
        if text != self._data.status:
            self._data = replace(self._data, status=text)
        # 状态说明有没有、折几行都会改变行位置：行计划跟着数据重算一次。
        self._apply_row_plan()

    # ---------- 事件 ----------

    def mouseReleaseEvent(self, event) -> None:
        if (
            self._checkable
            and event.button() == Qt.LeftButton
            and self.rect().contains(event.position().toPoint())
        ):
            self.toggle()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if self._checkable and event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
            self.toggle()
            event.accept()
            return
        super().keyPressEvent(event)


