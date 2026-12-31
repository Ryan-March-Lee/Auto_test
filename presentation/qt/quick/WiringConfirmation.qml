pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 接线确认：共享接线渲染器生成的图像与确认动作。
//
// 连接图由 Python 侧用 Matplotlib 渲染成位图（与 Widgets 共用 build_diagram），这里只负责
// PreserveAspectFit 铺满、加载失败时用警示红说明原因，底部“取消/关闭”与“我已正确连接”
// （主操作，只有图真的加载出来后可用）。

ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    property bool confirmation: true
    property int revision: -1

    MeasurementDesign { id: design; theme: root.theme }

    function reportReady() {
        if (revision < 0) adapter.setImageReady(imageReady);
        else adapter.imageReady(revision, imageReady);
    }
    function finish(accepted) {
        if (revision < 0) adapter.finish(accepted);
        else adapter.finish(revision, accepted);
    }
    readonly property bool imageReady: adapter.available && diagram.status === Image.Ready
        && diagram.sourceSize.width > 0 && diagram.sourceSize.height > 0
    //: 浮层每次打开都把键盘焦点放在第一个动作上：Widgets 原生对话框的初始焦点
    //: 也在取消/关闭按钮，Enter 直接触发它。可见性随浮层开关变化，可重复触发。
    onVisibleChanged: if (visible) rejectButton.forceActiveFocus()
    onImageReadyChanged: reportReady()
    onRevisionChanged: reportReady()
    Component.onCompleted: reportReady()
    spacing: design.space3

    Rectangle {
        Layout.fillWidth: true
        Layout.fillHeight: true
        radius: design.radiusControl
        color: design.surfaceSubtle
        border.width: 1
        border.color: design.border

        Image {
            id: diagram
            objectName: "wiringDiagram"
            anchors.fill: parent
            anchors.margins: design.space2
            visible: root.imageReady
            source: root.adapter.source
            fillMode: Image.PreserveAspectFit
            cache: false
            Accessible.name: qsTr("测量接线图")
        }
        Label {
            objectName: "wiringUnavailable"
            anchors.fill: parent
            anchors.margins: design.space4
            visible: !root.imageReady
            text: !root.adapter.available ? root.adapter.reason
                : diagram.status === Image.Loading ? qsTr("正在加载连接图…") : qsTr("无法显示连接图")
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: design.danger
            font.pointSize: design.fontBody
            verticalAlignment: Text.AlignVCenter
            horizontalAlignment: Text.AlignHCenter
        }
    }

    RowLayout {
        Layout.alignment: Qt.AlignRight
        spacing: design.space2
        WorkspaceButton {
            id: rejectButton
            objectName: "rejectWiring"
            ds: design
            size: "md"
            //: 查看态只有关闭动作，Widgets 把该按钮作为主操作；确认态的取消是次要操作。
            variant: root.confirmation ? "secondary" : "primary"
            text: root.confirmation ? qsTr("取消") : qsTr("关闭")
            onClicked: root.finish(false)
        }
        WorkspaceButton {
            objectName: "acceptWiring"
            ds: design
            size: "md"
            variant: "primary"
            text: qsTr("我已正确连接")
            visible: root.confirmation
            enabled: root.imageReady
            onClicked: root.finish(true)
        }
    }
}
