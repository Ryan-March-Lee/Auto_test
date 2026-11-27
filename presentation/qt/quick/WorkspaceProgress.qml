import QtQuick

Rectangle {
    id: root
    required property var adapter
    objectName: "measurementProgressHairline"
    implicitHeight: 2
    height: 2
    color: adapter.active ? adapter.track : "transparent"
    Rectangle {
        height: parent.height
        width: parent.width * root.adapter.progress / 100
        color: root.adapter.fill
    }
}
