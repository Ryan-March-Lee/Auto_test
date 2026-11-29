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

    Item {
        Layout.fillWidth: true
        Layout.preferredHeight: 52
        Rectangle {
            anchors.fill: parent
            gradient: Gradient {
                GradientStop { position: 0; color: root.theme.surface }
                GradientStop { position: 1; color: root.theme.surface_tint }
            }
            Rectangle {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                height: 1
                color: root.theme.border
            }
        }
        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 16
            anchors.rightMargin: 16
            spacing: 12
            StageRail {
                Layout.fillWidth: true
                Layout.preferredHeight: implicitHeight
                adapter: root.workspace.rail
                theme: root.workspace.railTheme
            }
            Rectangle {
                Layout.preferredWidth: 1
                Layout.preferredHeight: 22
                color: root.theme.border
            }
            WorkspaceStatus { adapter: root.workspace.badge }
            MeasurementButton {
                objectName: "workspaceMotion"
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
    }
    WorkspaceProgress {
        Layout.fillWidth: true
        adapter: root.workspace.progress
    }
    Item {
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true

        Rectangle {
            anchors.fill: parent
            color: root.theme.canvas
        }

        Item {
            id: stageContent
            objectName: "measurementStageContent"
            width: parent.width
            height: parent.height
            Loader {
                anchors.fill: parent
                anchors.leftMargin: 16
                anchors.rightMargin: 12
                anchors.topMargin: 4
                anchors.bottomMargin: 12
                active: root.workspace.stage === "visualization"
                sourceComponent: HistoryWorkspace { history: root.workspace.history; theme: root.theme }
            }
            Loader {
                anchors.fill: parent
                anchors.leftMargin: 16
                anchors.rightMargin: 12
                anchors.topMargin: 4
                anchors.bottomMargin: 12
                active: root.workspace.stage === "cable_loss"
                sourceComponent: MeasurementStagePage { session: root.workspace.cableLossSession }
            }
            Loader {
                anchors.fill: parent
                anchors.leftMargin: 16
                anchors.rightMargin: 12
                anchors.topMargin: 4
                anchors.bottomMargin: 12
                active: root.workspace.stage === "driver_mapping"
                sourceComponent: MeasurementStagePage { session: root.workspace.driverMappingSession }
            }
            Loader {
                anchors.fill: parent
                anchors.leftMargin: 16
                anchors.rightMargin: 12
                anchors.topMargin: 4
                anchors.bottomMargin: 12
                active: root.workspace.stage === "amplifier"
                sourceComponent: MeasurementStagePage { session: root.workspace.amplifierSession }
            }
        }
    }
    component MeasurementStagePage: RowLayout {
        id: measurementStage
        required property var session
        spacing: 12
        ColumnLayout {
            Layout.preferredWidth: 288
            Layout.maximumWidth: 288
            Layout.alignment: Qt.AlignTop
            spacing: 12
            RunConsole {
                Layout.fillWidth: true
                facts: measurementStage.session.console
                theme: root.theme
            }
            MeasurementSurface {
                Layout.fillWidth: true
                theme: root.theme
                title: qsTr("测量控制")
                MeasurementControls {
                    Layout.fillWidth: true
                    adapter: measurementStage.session.controls
                    theme: root.theme
                }
            }
            Label {
                objectName: "measurementArchival"
                Layout.fillWidth: true
                text: measurementStage.session.archivalText
                textFormat: Text.PlainText
                visible: text.length > 0
                wrapMode: Text.Wrap
                color: root.theme.text_secondary
                padding: 8
                background: Rectangle {
                    color: root.theme.warning_soft
                    border.color: root.theme.warning
                    radius: parseFloat(root.theme.radius_control)
                }
            }
            Repeater {
                model: measurementStage.session.calibrationSources ?? []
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
            StatusLine {
                Layout.fillWidth: true
                adapter: root.workspace.status
            }
        }
        MeasurementSurface {
            Layout.fillWidth: true
            Layout.fillHeight: true
            title: qsTr("测量结果")
            theme: root.theme
            MeasurementResults {
                Layout.fillWidth: true
                Layout.fillHeight: true
                session: measurementStage.session
                theme: root.theme
            }
        }
    }
    ParallelAnimation {
        id: reveal
        NumberAnimation {
            target: stageContent
            property: "opacity"
            to: 1
            duration: root.workspace.railTheme.revealMs
            alwaysRunToEnd: true
            easing.type: Easing.OutCubic
        }
        NumberAnimation {
            target: stageContent
            property: "x"
            to: 0
            duration: root.workspace.railTheme.revealMs
            alwaysRunToEnd: true
            easing.type: Easing.OutCubic
        }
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
                stageContent.x = root.workspace.railTheme.revealSlidePx * direction;
                stageContent.opacity = 0;
                reveal.start();
            }
        }
    }
}
