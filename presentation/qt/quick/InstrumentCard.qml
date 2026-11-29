pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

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
    property real cardScale: 1
    signal activated()

    implicitWidth: 190
    implicitHeight: 252

    Rectangle {
        anchors.fill: parent
        anchors.margins: 1
        y: 2 * card.cardScale
        radius: parseFloat(card.theme.radius_card) * card.cardScale
        color: "#0F172A"
        opacity: 0.055
    }
    Rectangle {
        anchors.fill: parent
        radius: parseFloat(card.theme.radius_card) * card.cardScale
        color: card.selected ? card.theme.surface : card.theme.surface_alt
        border.color: card.theme.border
        border.width: 1
    }
    Column {
        anchors.fill: parent
        anchors.leftMargin: 11 * card.cardScale
        anchors.rightMargin: 11 * card.cardScale
        anchors.topMargin: 12 * card.cardScale
        anchors.bottomMargin: 10 * card.cardScale
        spacing: 0

        Text {
            width: parent.width
            height: 56 * card.cardScale
            text: card.code
            color: card.theme.text
            font.family: "Consolas"
            font.pointSize: 18 * card.cardScale
            font.bold: true
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            wrapMode: Text.WrapAnywhere
            elide: Text.ElideNone
        }
        Item {
            width: parent.width
            height: 104 * card.cardScale
            Image {
                anchors.fill: parent
                anchors.margins: 4 * card.cardScale
                source: card.picture
                fillMode: Image.PreserveAspectFit
                opacity: card.mutedPicture ? 0.55 : 1
            }
        }
        Text {
            width: parent.width
            height: card.status.length > 0 ? 16 * card.cardScale : 0
            visible: card.status.length > 0
            text: card.status
            color: card.theme.warning
            font.pointSize: 8.5 * card.cardScale
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        Item {
            width: 1
            height: Math.max(0, parent.height - 56 * card.cardScale - 104 * card.cardScale
                             - (card.status.length > 0 ? 16 * card.cardScale : 0) - 18 * card.cardScale
                             - (card.address.length > 0 ? 16 * card.cardScale : 0))
        }
        Text {
            width: parent.width
            height: 18 * card.cardScale
            text: [card.model, card.role].filter(Boolean).join("·")
            color: card.selected ? card.theme.text : card.theme.text_secondary
            font.pointSize: 10.5 * card.cardScale
            font.weight: Font.DemiBold
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        Text {
            width: parent.width
            height: card.address.length > 0 ? 16 * card.cardScale : 0
            visible: card.address.length > 0
            text: card.address
            color: card.theme.text_secondary
            font.pointSize: 8 * card.cardScale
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
