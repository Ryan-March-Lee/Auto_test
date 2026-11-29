pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

// 设备卡片：与 Widgets 入口 ``device_cards.InstrumentCard`` 同一份卡片资产。
//
// 尺寸 190×252、8px 圆角、1px 细边、内容边距 (10,12,10,10) 与行高（设备码 56、仪器图
// 104、型号 18、地址 16）全部取自 ``device_cards`` 的常量，QML 里不再自写一套：
//
// - 设备码：等宽 18pt 加粗，居中，长序列号折成两行；
// - 仪器图：PreserveAspectFit，未选中时去色变淡（见 mutedPicture）；
// - 型号·角色：10.5pt 半粗，选中后转正文色；
// - 地址：8pt 灰色小字。
//
// 卡片背后那层轻投影与 Widgets 的卡片一致（向下 2px、深色 5.5% 不透明度）。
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
    property bool mutedPicture: false
    property bool hovered: false
    //: 卡片整体缩放：结果区排不下 6 张时等比收窄（Widgets 侧 CARD_MIN_WIDTH…CARD_WIDTH）。
    property real cardScale: 1
    signal activated()

    //: 与 device_cards.CARD_WIDTH / CARD_HEIGHT 一致。
    implicitWidth: 190
    implicitHeight: 252
    //: 与 device_cards 的行高常量一致。
    readonly property real codeHeight: 56 * card.cardScale
    readonly property real statusHeight: card.status.length > 0 ? 16 * card.cardScale : 0
    //: 状态说明出现时从图片高度里让出那一行（``device_cards.card_row_plan`` 的做法），
    //: 卡片总高因此不变，型号与地址不会被挤出卡面。
    readonly property real pictureHeight: 104 * card.cardScale - statusHeight
    readonly property real nameHeight: 18 * card.cardScale
    readonly property real addressHeight: card.address.length > 0 ? 16 * card.cardScale : 0
    readonly property real marginX: 10 * card.cardScale
    readonly property real marginTop: 12 * card.cardScale
    readonly property real marginBottom: 10 * card.cardScale
    readonly property real rowGap: 8 * card.cardScale

    // 投影：只画在卡片内部下沿，与 QSS 的 border-bottom 承托边同一语言。
    Rectangle {
        anchors.fill: face
        anchors.margins: -1 * card.cardScale
        y: 2 * card.cardScale
        radius: card.theme.radiusCard * card.cardScale + card.cardScale
        color: "#0F172A"
        opacity: 0.055
    }
    Rectangle {
        id: face
        anchors.fill: parent
        radius: card.theme.radiusCard * card.cardScale
        color: card.selected ? card.theme.surface : card.theme.surface_alt
        border.width: 1
        border.color: card.hovered && !card.selected ? card.theme.border_strong : card.theme.border
    }

    Column {
        anchors.fill: parent
        anchors.leftMargin: card.marginX
        anchors.rightMargin: card.marginX
        anchors.topMargin: card.marginTop
        anchors.bottomMargin: card.marginBottom
        spacing: card.rowGap

        Text {
            width: parent.width
            height: card.codeHeight
            text: card.code
            color: card.theme.text
            font.family: card.theme.font_mono
            font.pointSize: card.theme.fontCode * card.cardScale
            font.bold: true
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            wrapMode: Text.WrapAnywhere
            elide: Text.ElideNone
        }
        Item {
            width: parent.width
            height: card.pictureHeight
            Image {
                anchors.fill: parent
                anchors.margins: 4 * card.cardScale
                source: card.picture
                fillMode: Image.PreserveAspectFit
                opacity: card.mutedPicture ? 0.55 : 1
                cache: false
            }
        }
        Text {
            width: parent.width
            height: card.statusHeight
            visible: card.status.length > 0
            text: card.status
            color: card.theme.warning
            font.pointSize: card.theme.fontSmall * card.cardScale
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        // 弹性留白：与 Widgets 的行计划留下的那一段一致，型号与地址因此贴住卡片下沿。
        Item { width: 1; height: 0 }
        Text {
            width: parent.width
            height: card.nameHeight
            text: [card.model, card.role].filter(Boolean).join("·")
            color: card.selected ? card.theme.text : card.theme.text_secondary
            font.pointSize: card.theme.fontCardName * card.cardScale
            font.weight: Font.DemiBold
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        Text {
            width: parent.width
            height: card.addressHeight
            visible: card.address.length > 0
            text: card.address
            color: card.theme.text_secondary
            font.pointSize: card.theme.fontCardAddress * card.cardScale
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
    }

    MouseArea {
        anchors.fill: parent
        enabled: card.enabled && card.selectable
        hoverEnabled: true
        cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
        onEntered: card.hovered = true
        onExited: card.hovered = false
        onClicked: card.activated()
    }
    ToolTip.visible: hovered && detail.length > 0
    ToolTip.text: detail
}
