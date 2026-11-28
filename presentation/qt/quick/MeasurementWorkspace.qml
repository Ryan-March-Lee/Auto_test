pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ColumnLayout {
    id: root
    required property var workspace
    required property var theme
    required property var wizard
    objectName: "measurementWorkspace"
    spacing: 0

    RowLayout {
        Layout.fillWidth: true
        Layout.leftMargin: 12
        Layout.rightMargin: 12
        StageRail {
            Layout.fillWidth: true
            Layout.preferredHeight: implicitHeight
            adapter: root.workspace.rail
            theme: root.workspace.railTheme
        }
        WorkspaceStatus { adapter: root.workspace.badge }
        MeasurementButton {
            theme: root.theme
            text: root.wizard.motionEnabled ? qsTr("关闭动效") : qsTr("开启动效")
            onClicked: root.wizard.motionEnabled = !root.wizard.motionEnabled
        }
        MeasurementButton {
            objectName: "cableLossReturn"
            theme: root.theme
            text: qsTr("配置")
            onClicked: root.workspace.returnToConfiguration()
        }
    }
    WorkspaceProgress {
        Layout.fillWidth: true
        adapter: root.workspace.progress
    }
    Item {
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true

        Item {
            id: stageContent
            objectName: "measurementStageContent"
            width: parent.width
            height: parent.height
            Loader {
                anchors.fill: parent
                anchors.margins: 12
                active: root.workspace.stage === "visualization"
                sourceComponent: HistoryWorkspace { history: root.workspace.history; theme: root.theme }
            }
            Repeater {
                model: root.workspace.sessions
                delegate: Loader {
                    id: stageLoader
                    required property var modelData
                    anchors.fill: parent
                    anchors.margins: 12
                    active: root.workspace.stage === modelData.key
                    sourceComponent: RowLayout {
                        ColumnLayout {
                            Layout.preferredWidth: 260
                            Layout.alignment: Qt.AlignTop
                            RunConsole {
                                Layout.fillWidth: true
                                facts: stageLoader.modelData.console
                                theme: root.theme
                            }
                            MeasurementControls {
                                Layout.fillWidth: true
                                adapter: stageLoader.modelData.controls
                                theme: root.theme
                            }
                            Label {
                                objectName: "measurementArchival"
                                Layout.fillWidth: true
                                text: stageLoader.modelData.archivalText
                                textFormat: Text.PlainText
                                visible: text.length > 0
                                wrapMode: Text.Wrap
                                color: root.theme.text_secondary
                            }
                            Repeater {
                                model: stageLoader.modelData.calibrationSources ?? []
                                delegate: Label {
                                    required property string modelData
                                    required property int index
                                    objectName: "measurementCalibrationSource" + index
                                    Layout.fillWidth: true
                                    text: modelData
                                    textFormat: Text.PlainText
                                    wrapMode: Text.WrapAnywhere
                                    color: root.theme.text_secondary
                                }
                            }
                        }
                        MeasurementResults {
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            session: stageLoader.modelData
                            theme: root.theme
                        }
                    }
                }
            }
        }
    }
    StatusLine {
        Layout.fillWidth: true
        Layout.margins: 12
        adapter: root.workspace.status
    }
    ParallelAnimation {
        id: reveal
        NumberAnimation { target: stageContent; property: "opacity"; to: 1; duration: 160 }
        NumberAnimation { target: stageContent; property: "x"; to: 0; duration: 160; easing.type: Easing.OutCubic }
    }
    function finishReveal() {
        reveal.stop();
        stageContent.opacity = 1;
        stageContent.x = 0;
    }
    Connections {
        target: root.workspace
        function onChanged() {
            if (!root.workspace.canAnimate) root.finishReveal();
        }
        function onStageChanged(direction) {
            root.finishReveal();
            if (direction !== 0 && root.visible) {
                stageContent.x = 10 * direction;
                stageContent.opacity = 0.75;
                reveal.start();
            }
        }
    }
}
