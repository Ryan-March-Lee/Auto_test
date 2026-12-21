pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import ParityCard 1.0

// 设备卡片：使用共享 ``InstrumentCardData`` 与卡片资产渲染。
//
// 卡面整块交给 ``CardFrontPainted``（``QQuickPaintedItem``）：它按同一份
// ``instrument_card_model.InstrumentCardData`` 调 ``card_assets.render_card_front``，
// 行位置由 ``instrument_card_model.card_row_plan`` 一次算定，仪器图按“主体包围盒等比
// 放入图片区”绘制、未选中时去色变淡。
//
// 卡片尺寸 ``theme.cardWidth`` × ``theme.cardHeight``（190×252）来自共享模型；
// ``cardScale`` 只在结果区排不下时把整张卡片等比收窄，行位置仍由行计划按实际宽高算。
// 卡片没有投影（样式表只有 1px 描边），这里也不再自己叠一层柔影。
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
    //: 显式登记资格、型号投影与入口状态：角色来自 S3 DTO 的逐值投影。
    property bool registrable: false
    property bool registerEnabled: true
    property string modelSupportStatus: ""
    property string modelSupportReason: ""
    property string modelSupportText: ""
    //: 卡片是否可点：``enabled`` 是 QQuickItem 自带属性，这里用独立名字避免遮蔽。
    property bool cardEnabled: true
    //: 卡片整体缩放：结果区排不下 6 张时等比收窄（Widgets 侧 CARD_MIN_WIDTH…CARD_WIDTH）。
    property real cardScale: 1
    signal activated()
    signal registerRequested()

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

    Text {
        objectName: "modelSupportLabel"
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: registerButton.top
        anchors.bottomMargin: 4
        anchors.leftMargin: 10
        anchors.rightMargin: 10
        visible: card.modelSupportText.length > 0
        text: card.modelSupportText
        horizontalAlignment: Text.AlignHCenter
        elide: Text.ElideRight
        color: card.theme.text_secondary
        font.family: "Microsoft YaHei UI"
        font.pointSize: card.theme.fontSmall
        z: 2
    }

    MeasurementButton {
        id: registerButton
        objectName: "registerDeviceButton"
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: parent.bottom
        anchors.bottomMargin: 10
        width: Math.min(parent.width - 24, 96)
        height: 26
        visible: card.registrable
        enabled: card.registrable && card.cardEnabled && card.registerEnabled
        theme: card.theme
        text: qsTr("登记设备")
        onClicked: card.registerRequested()
        z: 3
    }

    ToolTip.visible: card.hovered && card.detail.length > 0
    ToolTip.text: card.detail
}
