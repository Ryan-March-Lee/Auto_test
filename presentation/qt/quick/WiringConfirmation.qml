pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    readonly property bool imageReady: adapter.available && diagram.status === Image.Ready
        && diagram.sourceSize.width > 0 && diagram.sourceSize.height > 0
    onImageReadyChanged: adapter.setImageReady(imageReady)
    Component.onCompleted: adapter.setImageReady(imageReady)
    spacing: 12

    Image {
        id: diagram
        objectName: "wiringDiagram"
        Layout.fillWidth: true
        Layout.fillHeight: true
        visible: root.imageReady
        source: root.adapter.source
        fillMode: Image.PreserveAspectFit
        Accessible.name: qsTr("线损测量接线图")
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
            text: qsTr("取消")
            onClicked: root.adapter.finish(false)
        }
        MeasurementButton {
            theme: root.theme
            objectName: "acceptWiring"
            text: qsTr("我已正确连接")
            highlighted: true
            enabled: root.imageReady
            onClicked: root.adapter.finish(true)
        }
    }
}
