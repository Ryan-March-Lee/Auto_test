import QtQuick
import QtQuick.Dialogs

Item {
    id: root
    required property var adapter
    property string title: ""

    Connections {
        target: root.adapter
        function onRequested(title, directory) { root.open(title, directory); }
    }

    FileDialog {
        id: picker
        title: root.title
        fileMode: FileDialog.OpenFile
        nameFilters: ["JSON 文件 (*.json)"]
        onAccepted: root.adapter.selectedFile(selectedFile)
        onRejected: root.adapter.cancel()
    }

    function open(title, directory) {
        root.title = title
        picker.currentFolder = directory
        picker.open()
    }
}
