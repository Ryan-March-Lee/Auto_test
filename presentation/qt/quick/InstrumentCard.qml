pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import ParityCard 1.0

// 设备卡片：与 Widgets 入口 ``device_cards.InstrumentCard`` 同一份卡片资产。
//
// 卡面整块交给 ``CardFrontPainted``（``QQuickPaintedItem``）：它按同一份
// ``InstrumentCardData`` 调 ``card_assets.render_card_front``，行位置由
// ``device_cards.card_row_plan`` 一次算定，仪器图按“主体包围盒等比放入图片区”绘制、
// 未选中时去色变淡。QLML 侧因此不再维护第二套行高、字号与图片算法——这正是基线上
// 卡片正文偏高、仪器图偏小、未选中图仍是彩色的来源。
//
// 卡片尺寸 ``theme.cardWidth`` × ``theme.cardHeight``（190×252）来自 ``device_cards``；
// ``cardScale`` 只在结果区排不下时把整张卡片等比收窄，行位置仍由行计划按实际宽高算。
// Widgets 的卡片没有投影（样式表只有 1px 描边），这里也不再自己叠一层柔影。
Item {
    id: card
    required property var theme
    property string code: ""
    property string model: ""
    property string role: ""
    property string address: ""
    property string status: ""
    property string detail: ""
    property url picture: ""
    property bool selected: false
    property bool selectable: false
    property bool hovered: false
    //: 卡片是否可点：``enabled`` 是 QQuickItem 自带属性，这里用独立名字避免遮蔽。
    property bool cardEnabled: true
    //: 卡片整体缩放：结果区排不下 6 张时等比收窄（Widgets 侧 CARD_MIN_WIDTH…CARD_WIDTH）。
    property real cardScale: 1
    signal activated()

    readonly property real scaledWidth: card.theme.cardWidth * card.cardScale
    readonly property real scaledHeight: card.theme.cardHeight * card.cardScale
    implicitWidth: scaledWidth
    implicitHeight: scaledHeight

    CardFrontPainted {
        anchors.fill: parent
        code: card.code
        model: card.model
        role: card.role
        address: card.address
        status: card.status
        picture: card.picture
        selected: card.selected
        selectable: card.selectable
        hovered: card.hovered && card.cardEnabled
    }

    MouseArea {
        anchors.fill: parent
        enabled: card.cardEnabled && card.selectable
        hoverEnabled: true
        cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
        onEntered: card.hovered = true
        onExited: card.hovered = false
        onClicked: card.activated()
    }
    ToolTip.visible: card.hovered && card.detail.length > 0
    ToolTip.text: card.detail
}
