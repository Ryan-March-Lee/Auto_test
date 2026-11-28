import QtQuick

Connections {
    required property var targetWindow
    required property var closeBinding
    property bool retryScheduled: false
    signal failed(string message)
    target: closeBinding

    function handleClosing(closeEvent) {
        if (closeBinding.consumePermission()) {
            retryScheduled = false
            return
        }

        closeEvent.accepted = false
        closeBinding.requestClose()
    }

    function onClosePermitted() {
        retryScheduled = true
        Qt.callLater(function() {
            if (retryScheduled)
                targetWindow.close()
        })
    }

    function onCloseFailed(message) {
        failed(message)
    }
}
