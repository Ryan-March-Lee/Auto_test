pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    property bool confirmation: true
    property int revision: -1
    function reportReady() {
        if (revision < 0) adapter.setImageReady(imageReady);
        else adapter.imageReady(revision, imageReady);
    }
    function finish(accepted: bool) {
        if (revision < 0) adapter.finish(accepted);
        else adapter.finish(revision, accepted);
    }
    readonly property bool imageReady: adapter.available && diagram.status === Image.Ready
        && diagram.sourceSize.width > 0 && diagram.sourceSize.height > 0
    onImageReadyChanged: reportReady()
    onRevisionChanged: reportReady()
    Component.onCompleted: reportReady()
    spacing: 12

    Image {
        id: diagram
        objectName: "wiringDiagram"
        Layout.fillWidth: true
        Layout.fillHeight: true
        visible: root.imageReady
        source: root.adapter.source
        fillMode: Image.PreserveAspectFit
        Accessible.name: qsTr("测量接线图")
    }
    Label {
        objectName: "wiringUnavailable"
        Layout.fillWidth: true
        Layout.fillHeight: true
        visible: !root.imageReady
        text: !root.adapter.available ? root.adapter.reason
            : diagram.status === Image.Loading ? qsTr("正在加载连接图…") : qsTr("无法显示连接图")
        textFormat: Text.PlainText
        wrapMode: Text.Wrap
        color: root.theme.danger
        verticalAlignment: Text.AlignVCenter
    }
    RowLayout {
        Layout.alignment: Qt.AlignRight
        MeasurementButton {
            theme: root.theme
            objectName: "rejectWiring"
            text: root.confirmation ? qsTr("取消") : qsTr("关闭")
            onClicked: root.finish(false)
        }
        MeasurementButton {
            theme: root.theme
            objectName: "acceptWiring"
            text: qsTr("我已正确连接")
            highlighted: true
            visible: root.confirmation
            enabled: root.imageReady
            onClicked: root.finish(true)
        }
    }
}
