pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

// 频点胶片条：一条可横向滚动的频点带（与 Widgets 的 FrequencyFilmstrip 同一语义）。
//
// 已测频点用浅凹底 + 细边 + 次级文字；当前频点用主色浅底、主色描边与主色加粗文字。
// 选中项变化时把那一枚滚进可视区域，切换频点后不必手动找。
Flickable {
    id: strip
    objectName: "measurementFrequencies"
    required property var theme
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
        spacing: 4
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
                leftPadding: 11
                rightPadding: 11
                implicitHeight: 26
                implicitWidth: contentItem.implicitWidth + 2 * 11
                hoverEnabled: true
                focusPolicy: Qt.StrongFocus
                font.family: strip.theme.font_mono
                font.pointSize: strip.theme.fontUiSmall
                font.weight: current ? Font.Bold : Font.Normal
                Accessible.description: current ? qsTr("当前频点") : qsTr("已测频点")
                onClicked: strip.frequencySelected(modelData)
                contentItem: Text {
                    text: chip.text
                    font: chip.font
                    color: chip.current ? strip.theme.primary_pressed
                         : chip.hovered ? strip.theme.text : strip.theme.text_secondary
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                }
                background: Rectangle {
                    id: chipFace
                    radius: 999
                    color: chip.current ? strip.theme.primary_soft
                         : strip.theme.surface_sunken
                    border.width: 1
                    border.color: chip.current ? strip.theme.primary
                         : chip.hovered ? strip.theme.border_strong : strip.theme.border
                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: 2
                        radius: 999
                        color: "transparent"
                        border.width: chip.visualFocus ? 1 : 0
                        border.color: strip.theme.primary
                    }
                }
            }
        }
    }
}
