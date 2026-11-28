pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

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
            delegate: MeasurementButton {
                required property int index
                required property real modelData
                objectName: "measurementFrequency" + modelData
                theme: strip.theme
                text: modelData + " GHz"
                highlighted: index === strip.selectedIndex
                Accessible.description: highlighted ? qsTr("当前频点") : qsTr("已测频点")
                onClicked: strip.frequencySelected(modelData)
            }
        }
    }
}
