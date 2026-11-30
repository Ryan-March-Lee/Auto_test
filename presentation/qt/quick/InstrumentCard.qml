pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

// 设备卡片：与 Widgets 入口 ``device_cards.InstrumentCard`` 同一份卡片资产。
//
// 尺寸 ``theme.cardWidth`` × ``theme.cardHeight``（190×252）、``theme.radiusCard``（8px
// 圆角）、``theme.cardBorderWidth``（1px 细边）、内容边距 ``theme.cardContentMargin*`` 与行高
// （设备码 ``theme.cardCodeHeight``、仪器图 ``theme.cardPictureHeight``、地址
// ``theme.cardCardAddress``）全部取自 ``device_cards`` 的常量，QML 里不再自写一套：
//
// - 设备码：等宽 ``theme.fontCode`` 加粗，居中，长序列号折成两行；
// - 仪器图：PreserveAspectFit，未选中时去色变淡（``theme.cardPictureMutedOpacity``）；
// - 型号·角色：``theme.fontCardName`` 半粗，选中后转正文色；
// - 地址：``theme.fontCardAddress`` 灰色小字。
//
// 卡片背后那层轻投影与 Widgets 的卡片一致（向下 2px、深色 5.5% 不透明度）；
// 没有仪器图时显示“暂无图片”（Widgets 侧 ``InstrumentImage`` 的占位字）。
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
    //: 卡片是否可点：``enabled`` 是 QQuickItem 自带属性，这里用独立名字避免遮蔽。
    property bool cardEnabled: true
    //: 卡片整体缩放：结果区排不下 6 张时等比收窄（Widgets 侧 CARD_MIN_WIDTH…CARD_WIDTH）。
    property real cardScale: 1
    signal activated()

    readonly property real scaledWidth: card.theme.cardWidth * card.cardScale
    readonly property real scaledHeight: card.theme.cardHeight * card.cardScale
    implicitWidth: scaledWidth
    implicitHeight: scaledHeight
    //: 与 device_cards 的行高常量一致。
    readonly property real codeHeight: card.theme.cardCodeHeight * card.cardScale
    readonly property real statusHeight: card.status.length > 0
        ? card.theme.cardStatusLineHeight * card.cardScale : 0
    //: 状态说明出现时从图片高度里让出那一行（``device_cards.card_row_plan`` 的做法），
    //: 卡片总高因此不变，型号与地址不会被挤出卡面。
    readonly property real pictureHeight: card.theme.cardPictureHeight * card.cardScale
        - statusHeight
    readonly property real nameHeight: card.theme.cardCaptionHeight * card.cardScale
    readonly property real addressHeight: card.address.length > 0
        ? card.theme.cardAddressHeight * card.cardScale : 0
    readonly property real marginX: card.theme.cardContentMarginLeft * card.cardScale
    readonly property real marginTop: card.theme.cardContentMarginTop * card.cardScale
    readonly property real marginBottom: card.theme.cardContentMarginBottom * card.cardScale
    readonly property real rowGap: card.theme.cardContentSpacing * card.cardScale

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
        border.width: card.theme.cardBorderWidth
        border.color: card.hovered && !card.selected ? card.theme.border_strong
            : card.theme.border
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
                anchors.margins: card.theme.cardPictureMargin * card.cardScale
                source: card.picture
                fillMode: Image.PreserveAspectFit
                opacity: card.mutedPicture ? card.theme.cardPictureMutedOpacity : 1
                cache: false
                visible: card.picture.toString().length > 0
            }
            //: 没有仪器图时的占位字：与 Widgets 的 ``InstrumentImage`` 同文案同色。
            Text {
                anchors.fill: parent
                visible: card.picture.toString().length === 0
                text: qsTr("暂无图片")
                color: card.theme.text_muted
                font.pointSize: card.theme.fontBase * card.cardScale
                horizontalAlignment: Text.AlignHCenter
                verticalAlignment: Text.AlignVCenter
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
