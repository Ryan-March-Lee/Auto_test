pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

// 频点胶片条：一条可横向滚动的频点带。
//
// 已测频点用浅凹底 + 细边 + 次级文字；当前频点用主色浅底、主色描边与主色加粗文字。
// 选中项变化时把那一枚滚进可视区域，切换频点后不必手动找。

Flickable {
    id: strip
    objectName: "measurementFrequencies"
    required property var ds
    required property var frequencies
    required property int selectedIndex
    signal frequencySelected(real frequency)

    flickableDirection: Flickable.HorizontalFlick
    boundsBehavior: Flickable.StopAtBounds
    clip: true
    implicitHeight: row.implicitHeight
    contentWidth: row.width
    contentHeight: row.height

    function revealSelection() {
        const button = chips.itemAt(selectedIndex);
        if (!visible || width <= 0 || !button)
            return;
        if (button.x < contentX)
            contentX = button.x;
        else if (button.x + button.width > contentX + width)
            contentX = Math.max(0, button.x + button.width - width);
    }

    onSelectedIndexChanged: Qt.callLater(revealSelection)
    onContentWidthChanged: Qt.callLater(revealSelection)
    onWidthChanged: Qt.callLater(revealSelection)
    onVisibleChanged: Qt.callLater(revealSelection)

    ScrollBar.horizontal: ScrollBar { policy: ScrollBar.AsNeeded }

    Row {
        id: row
        spacing: strip.ds.space1
        onPositioningComplete: strip.revealSelection()
        Repeater {
            id: chips
            model: strip.frequencies
            delegate: Button {
                id: chip
                required property int index
                required property real modelData
                objectName: "measurementFrequency" + modelData
                readonly property bool current: index === strip.selectedIndex
                highlighted: current
                text: modelData + qsTr(" GHz")
                padding: 0
                leftPadding: 10
                rightPadding: 10
                implicitHeight: 26
                implicitWidth: contentItem.implicitWidth + 2 * 10
                hoverEnabled: true
                focusPolicy: Qt.StrongFocus
                font.family: strip.ds.theme.font_mono
                font.pointSize: strip.ds.fontCaption
                font.weight: current ? Font.Bold : Font.Normal
                Accessible.description: current ? qsTr("当前频点") : qsTr("已测频点")
                onClicked: strip.frequencySelected(modelData)
                contentItem: Text {
                    text: chip.text
                    font: chip.font
                    color: chip.current ? strip.ds.accentText
                         : chip.hovered ? strip.ds.text : strip.ds.textSecondary
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                }
                background: Rectangle {
                    id: chipFace
                    radius: strip.ds.radiusChip
                    color: chip.current ? strip.ds.accentSoft : strip.ds.surfaceSunken
                    border.width: 1
                    border.color: chip.current ? strip.ds.accent
                         : chip.hovered ? strip.ds.borderStrong : strip.ds.border
                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: 2
                        radius: strip.ds.radiusChip
                        color: "transparent"
                        border.width: chip.visualFocus ? 1 : 0
                        border.color: strip.ds.accent
                    }
                }
            }
        }
    }
}
