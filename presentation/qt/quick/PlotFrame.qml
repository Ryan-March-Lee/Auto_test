pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 曲线面：与 Widgets 的 plotPanel 同一张“白卡 + 细边 + 14px 圆角 + 底部 2px 承托边”。
//
// 图表本身由 Python 的 Matplotlib Agg 缓存帧经 QQuickImageProvider 提供（与 Widgets
// 入口共用同一份渲染），这里只负责：可选的上一个/下一个频点行、右上角的缩放按钮
// （+ / − / 复位，全部用次要按钮层级）与图片区域。
ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    property var plot: null
    property bool frequencyNavigation: false
    readonly property real plotHeight: frame.height
    readonly property real pixelRatio: Screen.devicePixelRatio
    readonly property bool viewportVisible: visible && Window.window !== null && Window.window.visible
    spacing: 4

    function publishViewport() {
        if (plot) plot.setViewport(viewportVisible, frame.width, frame.height, pixelRatio);
    }
    onViewportVisibleChanged: publishViewport()
    onPixelRatioChanged: publishViewport()
    Component.onCompleted: publishViewport()
    Component.onDestruction: if (plot) plot.setViewport(false, 0, 0, 1)

    Loader {
        Layout.fillWidth: true
        active: root.frequencyNavigation
        visible: active && root.adapter.frequencies.length > 0
        sourceComponent: RowLayout {
            spacing: 4
            MeasurementButton {
                objectName: "plotPreviousFrequency"
                theme: root.theme
                text: "◀"
                Accessible.name: qsTr("上一个频点")
                ToolTip.text: Accessible.name
                ToolTip.visible: hovered
                enabled: root.adapter.frequencyIndex > 0
                onClicked: root.adapter.previousFrequency()
            }
            FrequencyStrip {
                Layout.fillWidth: true
                theme: root.theme
                frequencies: root.adapter.frequencies
                selectedIndex: root.adapter.frequencyIndex
                onFrequencySelected: frequency => root.adapter.selectFrequency(frequency)
            }
            MeasurementButton {
                objectName: "plotNextFrequency"
                theme: root.theme
                text: "▶"
                Accessible.name: root.adapter.frequencyIndex < root.adapter.frequencies.length - 1
                    ? qsTr("下一个频点") : qsTr("回到自动跟随最新频点")
                ToolTip.text: Accessible.name
                ToolTip.visible: hovered
                enabled: root.adapter.frequencyIndex < root.adapter.frequencies.length - 1
                    || root.adapter.frequencyBrowsing
                onClicked: root.adapter.nextFrequency()
            }
        }
    }

    RowLayout {
        Layout.alignment: Qt.AlignRight
        spacing: 4
        MeasurementButton {
            objectName: "plotZoomOut"
            theme: root.theme
            text: "−"
            Accessible.name: qsTr("缩小图表")
            ToolTip.text: Accessible.name
            ToolTip.visible: hovered
            enabled: root.adapter.canReset
            onClicked: root.adapter.zoom(-1)
        }
        MeasurementButton {
            objectName: "plotZoomIn"
            theme: root.theme
            text: "+"
            Accessible.name: qsTr("放大图表")
            ToolTip.text: Accessible.name
            ToolTip.visible: hovered
            enabled: root.adapter.canZoom
            onClicked: root.adapter.zoom(1)
        }
        MeasurementButton {
            objectName: "plotZoomReset"
            theme: root.theme
            text: qsTr("复位")
            enabled: root.adapter.canReset
            onClicked: root.adapter.zoom(0)
        }
    }

    // 白卡：与 QSS 的 QWidget#plotPanel 同一外观（白底、1px 冷蓝边、14px 圆角、
    // 底部 2px 浅承托边）。
    Rectangle {
        id: frame
        Layout.fillWidth: true
        Layout.fillHeight: true
        radius: root.theme.radiusSoft
        border.width: 1
        border.color: root.theme.border
        color: root.theme.surface
        onWidthChanged: root.publishViewport()
        onHeightChanged: root.publishViewport()

        Rectangle {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.bottom: parent.bottom
            anchors.margins: 1
            height: 2
            radius: root.theme.radiusSoft - 1
            color: root.theme.card_shadow
        }
        Image {
            objectName: "plotFrame"
            anchors.fill: parent
            anchors.margins: 1
            source: root.adapter.source
            cache: false
            asynchronous: false
            fillMode: Image.PreserveAspectFit
            Accessible.name: qsTr("测量曲线")
        }
    }
}
