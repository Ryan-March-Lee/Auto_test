pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import QtQuick.Window

ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    property var plot: null
    readonly property real plotHeight: frame.height
    readonly property real pixelRatio: Screen.devicePixelRatio
    readonly property bool viewportVisible: visible && Window.window !== null && Window.window.visible
    spacing: 2

    function publishViewport() {
        if (plot) plot.setViewport(viewportVisible, frame.width, frame.height, pixelRatio);
    }
    onViewportVisibleChanged: publishViewport()
    onPixelRatioChanged: publishViewport()
    Component.onCompleted: publishViewport()
    Component.onDestruction: if (plot) plot.setViewport(false, 0, 0, 1)

    RowLayout {
        Layout.alignment: Qt.AlignRight
        spacing: 4

        Button {
            objectName: "plotZoomIn"
            text: "+"
            Accessible.name: qsTr("放大图表")
            ToolTip.text: Accessible.name
            ToolTip.visible: hovered
            enabled: root.adapter.canZoom
            onClicked: root.adapter.zoom(1)
        }
        Button {
            text: "−"
            Accessible.name: qsTr("缩小图表")
            ToolTip.text: Accessible.name
            ToolTip.visible: hovered
            enabled: root.adapter.canReset
            onClicked: root.adapter.zoom(-1)
        }
        Button {
            objectName: "plotZoomReset"
            text: qsTr("复位")
            enabled: root.adapter.canReset
            onClicked: root.adapter.zoom(0)
        }
    }

    Rectangle {
        id: frame
        Layout.fillWidth: true
        Layout.fillHeight: true
        color: root.theme.surface
        onWidthChanged: root.publishViewport()
        onHeightChanged: root.publishViewport()

        Image {
            objectName: "plotFrame"
            anchors.fill: parent
            source: root.adapter.source
            cache: false
            asynchronous: false
            fillMode: Image.PreserveAspectFit
            Accessible.name: qsTr("测量曲线")
        }
    }
}
