pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 曲线面：可选的频点行、可选的缩放操作和双端共用的 Agg 绘图区。
//
// 图表本身由 Python 的 Matplotlib Agg 缓存帧经 QQuickImageProvider 提供（与 Widgets
// 入口共用同一份渲染），这里只负责：可选的上一个/下一个频点行、可选的右上角缩放按钮
// （+ / − / 复位，全部用次要按钮层级）与图片区域。
ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    property var plot: null
    property bool frequencyNavigation: false
    property bool zoomControls: true
    property bool traceInteraction: false
    readonly property real plotHeight: frame.height
    readonly property real pixelRatio: Screen.devicePixelRatio
    readonly property bool viewportVisible: visible && Window.window !== null && Window.window.visible
    spacing: 4

    function publishViewport() {
        if (plot) plot.setViewport(viewportVisible && frame.width > 0 && frame.height > 0,
                                   frame.width, frame.height, pixelRatio);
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
            MeasurementButton {
                objectName: "plotFollowLatest"
                //: 常驻但未浏览时不激活，避免按钮出现/消失让整行控件左右跳动。
                enabled: root.adapter.frequencyBrowsing
                theme: root.theme
                text: qsTr("跟随实时")
                onClicked: root.adapter.followLatest()
            }
            MeasurementButton {
                objectName: "plotResetWheelZoom"
                enabled: root.adapter.canReset
                theme: root.theme
                text: qsTr("复位缩放")
                onClicked: root.adapter.zoom(0)
            }
        }
    }

    Loader {
        Layout.alignment: Qt.AlignRight
        active: root.zoomControls
        visible: active
        sourceComponent: RowLayout {
            spacing: 4
            MeasurementButton {
                objectName: "plotZoomOut"
                theme: root.theme
                text: "−"
                square: true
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
                square: true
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
                square: true
                Layout.preferredWidth: 56
                enabled: root.adapter.canReset
                onClicked: root.adapter.zoom(0)
            }
        }
    }

    // 白底细边与底部承托边。
    Rectangle {
        id: frame
        objectName: "plotViewport"
        Layout.fillWidth: true
        Layout.fillHeight: true
        radius: 0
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
            color: root.theme.card_shadow
        }
        Image {
            id: image
            objectName: "plotFrame"
            anchors.fill: parent
            anchors.margins: 1
            source: root.adapter.source
            cache: false
            asynchronous: false
            fillMode: Image.PreserveAspectFit
            Accessible.name: qsTr("测量曲线")

            MouseArea {
                id: pointer
                objectName: "plotPointer"
                anchors.fill: parent
                enabled: root.traceInteraction && root.plot !== null
                acceptedButtons: Qt.LeftButton
                hoverEnabled: enabled
                cursorShape: hoverTrace ? Qt.PointingHandCursor : Qt.ArrowCursor

                function imageX(x) {
                    return (x - (width - image.paintedWidth) / 2) / image.paintedWidth;
                }
                function imageY(y) {
                    return (y - (height - image.paintedHeight) / 2) / image.paintedHeight;
                }
                readonly property real hitRadius: 10
                function hitX() { return hitRadius / image.paintedWidth; }
                function hitY() { return hitRadius / image.paintedHeight; }
                readonly property bool traceReady: enabled && image.source.toString()
                    && image.paintedWidth > 0 && image.paintedHeight > 0

                readonly property bool hoverTrace: traceReady && containsMouse
                    && root.plot.traceAt(imageX(mouseX), imageY(mouseY), hitX(), hitY())

                onWheel: wheel => {
                    const delta = wheel.angleDelta.y || wheel.pixelDelta.y;
                    wheel.accepted = traceReady
                        && root.plot.zoomAt(imageX(wheel.x), imageY(wheel.y), delta);
                }

                onClicked: mouse => {
                    if (!traceReady)
                        return;
                    const frequency = root.plot.pickAt(imageX(mouse.x), imageY(mouse.y),
                                                       hitX(), hitY());
                    if (frequency >= 0)
                        root.adapter.selectFrequency(frequency);
                }

                readonly property string pointText: {
                    if (!traceReady || !containsMouse)
                        return "";
                    return root.plot.pointAt(imageX(mouseX), imageY(mouseY), hitX(), hitY());
                }

                Rectangle {
                    id: pointTip
                    visible: pointer.pointText !== ""
                    x: Math.max(0, Math.min(pointer.mouseX + 12, pointer.width - width))
                    y: pointer.mouseY + height + 12 <= pointer.height
                        ? pointer.mouseY + 12 : Math.max(0, pointer.mouseY - height - 12)
                    width: pointLabel.implicitWidth + 16
                    height: pointLabel.implicitHeight + 12
                    radius: 6
                    color: root.theme.tooltip_bg
                    border.color: root.theme.tooltip_border

                    Label {
                        id: pointLabel
                        anchors.centerIn: parent
                        color: root.theme.tooltip_text
                        text: pointer.pointText
                    }
                }
            }
        }
    }
}
