pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 曲线面：一条工具行 + 一块绘图区。
//
// 图表本身由 Python 的 Matplotlib Agg 缓存帧经 QQuickImageProvider 提供，这里只负责
// 三件事：把绘图区尺寸与像素比回报给绘图侧（视口）、工具行上的频点与缩放动作、
// 以及鼠标在曲线上的悬停读数与点击选频点。
//
// 工具行把频点浏览与缩放收在同一行：它们都是"看图"的动作，不该把绘图区切成几段。

ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    property var plot: null
    property bool frequencyNavigation: false
    property bool zoomControls: true
    property bool traceInteraction: false
    //: 「跟随实时」只在实时测量里成立；历史浏览没有"最新频点"可跟随。
    property bool followControls: true
    readonly property real plotHeight: frame.height
    readonly property real pixelRatio: Screen.devicePixelRatio
    readonly property bool viewportVisible: visible && Window.window !== null && Window.window.visible

    MeasurementDesign { id: design; theme: root.theme }

    spacing: design.space2

    function publishViewport() {
        if (plot) plot.setViewport(viewportVisible && frame.width > 0 && frame.height > 0,
                                   frame.width, frame.height, pixelRatio);
    }
    onViewportVisibleChanged: publishViewport()
    onPixelRatioChanged: publishViewport()
    Component.onCompleted: publishViewport()
    Component.onDestruction: if (plot) plot.setViewport(false, 0, 0, 1)

    // ---- 工具行：频点浏览在左，缩放在右 -------------------------------------
    RowLayout {
        Layout.fillWidth: true
        Layout.fillHeight: false
        visible: root.frequencyNavigation || root.zoomControls
        spacing: design.space2

        Loader {
            Layout.fillWidth: true
            active: root.frequencyNavigation
            visible: active && root.adapter.frequencies.length > 0
            sourceComponent: RowLayout {
                spacing: design.space1

                WorkspaceButton {
                    objectName: "plotPreviousFrequency"
                    ds: design
                    size: "sm"
                    square: true
                    variant: "ghost"
                    text: "◀"
                    tip: qsTr("上一个频点")
                    enabled: root.adapter.frequencyIndex > 0
                    onClicked: root.adapter.previousFrequency()
                }
                FrequencyStrip {
                    Layout.fillWidth: true
                    ds: design
                    frequencies: root.adapter.frequencies
                    selectedIndex: root.adapter.frequencyIndex
                    onFrequencySelected: frequency => root.adapter.selectFrequency(frequency)
                }
                WorkspaceButton {
                    objectName: "plotNextFrequency"
                    ds: design
                    size: "sm"
                    square: true
                    variant: "ghost"
                    text: "▶"
                    tip: root.adapter.frequencyIndex < root.adapter.frequencies.length - 1
                        ? qsTr("下一个频点") : qsTr("回到自动跟随最新频点")
                    enabled: root.adapter.frequencyIndex < root.adapter.frequencies.length - 1
                        || root.adapter.frequencyBrowsing
                    onClicked: root.adapter.nextFrequency()
                }
                WorkspaceButton {
                    objectName: "plotFollowLatest"
                    ds: design
                    size: "sm"
                    variant: root.adapter.frequencyBrowsing ? "secondary" : "ghost"
                    visible: root.followControls
                    //: 常驻但未浏览时不激活，避免按钮出现/消失让整行控件左右跳动。
                    enabled: root.adapter.frequencyBrowsing
                    text: qsTr("跟随实时")
                    onClicked: root.adapter.followLatest()
                }
                WorkspaceButton {
                    objectName: "plotResetWheelZoom"
                    ds: design
                    size: "sm"
                    variant: "ghost"
                    enabled: root.adapter.canReset
                    text: qsTr("复位缩放")
                    onClicked: root.adapter.zoom(0)
                }
            }
        }

        Item {
            Layout.fillWidth: true
            visible: !root.frequencyNavigation
        }

        Loader {
            Layout.alignment: Qt.AlignRight
            active: root.zoomControls
            visible: active
            sourceComponent: RowLayout {
                spacing: design.space1

                WorkspaceButton {
                    objectName: "plotZoomOut"
                    ds: design
                    size: "sm"
                    square: true
                    variant: "ghost"
                    text: "−"
                    tip: qsTr("缩小图表")
                    enabled: root.adapter.canReset
                    onClicked: root.adapter.zoom(-1)
                }
                WorkspaceButton {
                    objectName: "plotZoomIn"
                    ds: design
                    size: "sm"
                    square: true
                    variant: "ghost"
                    text: "+"
                    tip: qsTr("放大图表")
                    enabled: root.adapter.canZoom
                    onClicked: root.adapter.zoom(1)
                }
                WorkspaceButton {
                    objectName: "plotZoomReset"
                    ds: design
                    size: "sm"
                    variant: "ghost"
                    text: qsTr("复位")
                    enabled: root.adapter.canReset
                    onClicked: root.adapter.zoom(0)
                }
            }
        }
    }

    // ---- 绘图区 -------------------------------------------------------------
    Rectangle {
        id: frame
        objectName: "plotViewport"
        Layout.fillWidth: true
        Layout.fillHeight: true
        radius: design.radiusControl
        border.width: 1
        border.color: design.border
        color: design.surface
        onWidthChanged: root.publishViewport()
        onHeightChanged: root.publishViewport()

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
