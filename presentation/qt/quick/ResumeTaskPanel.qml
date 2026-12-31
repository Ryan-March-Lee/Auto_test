pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 续测准备：加载了一条未完成阶段任务之后，控制卡里多出来的这一段。
//
// 它回答四个问题，顺序即阅读顺序：这是哪个任务、测到哪了、接下来从哪继续、以及
// 继续之前必须核实什么。安全确认清单与「继续测量」主按钮同住控制卡——勾选和提交是
// 同一个动作的两步，不该被曲线挤到屏幕另一头。
//
// 本段不画自己的卡片：它就是控制卡的一段，用一条发丝线与上方的动作分开。面板始终
// 存在、只在 ``session.resumeLoaded`` 时可见；不可见时复选框仍然跟随共享会话复位，
// 因此跨阶段加载后旧勾选一定清空。

Item {
    id: root
    objectName: "resumeLoadedBanner"
    required property var session
    required property var theme
    property bool motionEnabled: false

    MeasurementDesign { id: design; theme: root.theme }

    readonly property var resume: root.session ? root.session.resumeSession : null
    readonly property var detail: root.session ? (root.session.resumeDetail || ({})) : ({})
    readonly property bool loaded: root.session ? root.session.resumeLoaded === true : false
    readonly property string scopeToken: root.resume ? String(root.resume.confirmationScopeToken) : ""
    readonly property int confirmedCount: {
        const map = root.resume ? root.resume.confirmationMap : ({});
        let total = 0;
        for (const key in map) {
            if (map[key] === true)
                total += 1;
        }
        return total;
    }
    //: 与 ResumeSession.confirmationScopeToken 同源的当前作用域；勾选时捕获此刻值，
    //: 由 Python 端比对加载代次 + 任务身份，旧任务/旧代次的勾选被拒绝。
    readonly property string confirmationEpoch: String(root.session ? root.session.resumeLoadEpoch : 0)
        + "|" + String(root.resume ? root.resume.loadGeneration : 0)
        + "|" + String(root.resume ? root.resume.loadedStageTaskId : "")
        + "|" + root.scopeToken

    visible: root.loaded
    implicitHeight: panel.implicitHeight

    function confirmationValue(field) {
        return root.resume && root.resume.confirmationValue
            ? root.resume.confirmationValue(field) : false;
    }

    function setConfirmation(field, value, token) {
        if (!root.resume)
            return false;
        const scope = token === undefined ? root.scopeToken : String(token);
        if (root.resume.setScopedConfirmation)
            return root.resume.setScopedConfirmation(scope, field, value);
        return false;
    }

    function chooseConfigAction(action) {
        if (!root.resume)
            return;
        if (action === "restore_frozen")
            root.resume.chooseRestoreFrozen();
        else if (action === "new_task")
            root.resume.chooseNewConfig();
    }

    ColumnLayout {
        id: panel
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        spacing: design.space3

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 1
            color: design.hairline
        }

        // ---- 任务是谁、测到哪了 --------------------------------------------
        RowLayout {
            Layout.fillWidth: true
            spacing: design.space2

            Rectangle {
                Layout.preferredWidth: 8
                Layout.preferredHeight: 8
                Layout.alignment: Qt.AlignVCenter
                radius: 4
                color: design.accent
            }
            Label {
                Layout.fillWidth: true
                text: qsTr("续测准备")
                color: design.text
                font.pointSize: design.fontSection
                font.weight: Font.DemiBold
            }
            Label {
                visible: text.length > 0
                text: qsTr("已确认 %1/11").arg(root.confirmedCount)
                color: root.confirmedCount === 11 ? design.success : design.textSecondary
                font.pointSize: design.fontCaption
                font.weight: Font.DemiBold
                padding: 3
                leftPadding: 9
                rightPadding: 9
                background: Rectangle {
                    radius: design.radiusChip
                    color: root.confirmedCount === 11 ? design.successSoft : design.surfaceSunken
                    border.width: 1
                    border.color: root.confirmedCount === 11 ? design.success : design.border
                }
            }
        }

        ColumnLayout {
            Layout.fillWidth: true
            spacing: 2

            Label {
                Layout.fillWidth: true
                text: root.detail.displayName || ""
                color: design.text
                font.pointSize: design.fontBody
                font.weight: Font.DemiBold
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "resumeLoadedBannerTitle"
                visible: text.length > 0
                Layout.fillWidth: true
                text: (root.detail.progressText || "") + "  " + (root.detail.deliveryLabel || "")
                color: design.textSecondary
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 6
            radius: 3
            color: design.surfaceSunken
            Rectangle {
                height: parent.height
                radius: parent.radius
                width: parent.width * Math.max(0, Math.min(100, root.detail.progressPercent || 0)) / 100
                color: design.accent
            }
        }

        // ---- 从哪里继续 -----------------------------------------------------
        ColumnLayout {
            Layout.fillWidth: true
            spacing: design.space1

            Label {
                objectName: "resumeLoadedSavedPosition"
                visible: text.length > 0
                Layout.fillWidth: true
                text: root.detail.savedPositionText || ""
                color: design.textSecondary
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "resumeLoadedNextPosition"
                visible: text.length > 0
                Layout.fillWidth: true
                text: root.detail.nextPositionText || ""
                color: design.accentText
                font.pointSize: design.fontCaption
                font.weight: Font.Medium
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "resumeLoadedInterruption"
                visible: text.length > 0
                Layout.fillWidth: true
                text: root.detail.interruptionText || ""
                color: design.textSecondary
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "resumeLoadedPowerPoint"
                Layout.fillWidth: true
                text: (root.detail.pathAndFrequencyText || "") + "；" + (root.detail.powerPointText || "")
                color: design.textMuted
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 1
            color: design.hairline
        }

        // ---- 配置意图：只准备意图，真正的提交仍由主按钮完成 ------------------
        RowLayout {
            Layout.fillWidth: true
            spacing: design.space2

            WorkspaceButton {
                objectName: "resumeRestoreFrozenButton"
                Layout.fillWidth: true
                ds: design
                size: "sm"
                text: qsTr("准备恢复原配置")
                variant: root.resume && root.resume.configAction === "restore_frozen" ? "primary" : "secondary"
                onClicked: root.chooseConfigAction("restore_frozen")
            }
            WorkspaceButton {
                objectName: "resumeNewConfigTaskFromBannerButton"
                Layout.fillWidth: true
                ds: design
                size: "sm"
                text: qsTr("准备按新配置另建任务")
                variant: root.resume && root.resume.configAction === "new_task" ? "primary" : "secondary"
                onClicked: root.chooseConfigAction("new_task")
            }
        }
        WorkspaceButton {
            objectName: "resumeRestartFromBannerButton"
            Layout.fillWidth: true
            ds: design
            size: "sm"
            variant: "ghost"
            text: qsTr("重新开始（另建新任务，进度归零）")
            onClicked: root.session.restart_loaded_resume_task()
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 1
            color: design.hairline
        }

        // ---- 安全确认清单 ---------------------------------------------------
        Label {
            objectName: "resumeConfirmationHint"
            Layout.fillWidth: true
            text: qsTr("按实际状态逐项勾选；全部确认后由「继续测量」主按钮提交一次。")
            color: design.textSecondary
            font.pointSize: design.fontCaption
            wrapMode: Text.Wrap
        }

        GridLayout {
            Layout.fillWidth: true
            columns: 2
            columnSpacing: design.space2
            rowSpacing: 2

            Repeater {
                model: [
                    ["instrument_connection_verified", qsTr("仪器连接已核实")],
                    ["wiring_confirmed", qsTr("现场接线已确认")],
                    ["power_confirmed", qsTr("供电状态已确认")],
                    ["configuration_confirmed", qsTr("冻结配置已核对")],
                    ["calibration_confirmed", qsTr("校准数据已核对")],
                    ["communication_recovered", qsTr("仪器通信已恢复")],
                    ["protection_cause_cleared", qsTr("保护原因已排除")],
                    ["device_actual_safety_confirmed", qsTr("设备实际安全状态确认")],
                    ["dut_confirmed", qsTr("被测件状态已确认")],
                    ["original_data_applicable", qsTr("原测数据仍适用")],
                    ["path2_confirmed", qsTr("路径 2 接线已确认")]
                ]
                delegate: CheckBox {
                    id: confirmBox
                    required property var modelData
                    objectName: "resumeConfirm_" + modelData[0]
                    property bool syncing: false

                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    implicitHeight: 28
                    padding: 0
                    spacing: design.space2
                    hoverEnabled: true
                    focusPolicy: Qt.StrongFocus
                    text: modelData[1]
                    Accessible.name: confirmBox.text
                    Accessible.description: confirmBox.checked ? qsTr("已确认") : qsTr("未确认")

                    function syncFromResume() {
                        const next = root.confirmationValue(confirmBox.modelData[0]);
                        if (confirmBox.checked === next)
                            return;
                        confirmBox.syncing = true;
                        confirmBox.checked = next;
                        confirmBox.syncing = false;
                    }

                    Component.onCompleted: confirmBox.syncFromResume()

                    onToggled: {
                        if (confirmBox.syncing)
                            return;
                        root.setConfirmation(confirmBox.modelData[0], confirmBox.checked,
                            root.scopeToken);
                    }
                    Keys.onReturnPressed: function (event) {
                        if (!event.isAutoRepeat)
                            confirmBox.click();
                    }
                    Keys.onEnterPressed: function (event) {
                        if (!event.isAutoRepeat)
                            confirmBox.click();
                    }

                    Connections {
                        target: root.resume
                        function onVerification(field) {
                            if (field === confirmBox.modelData[0])
                                confirmBox.syncFromResume();
                        }
                        function onConfirmationsReset() { confirmBox.syncFromResume(); }
                        function onChanged() { confirmBox.syncFromResume(); }
                    }
                    Connections {
                        target: root
                        function onConfirmationEpochChanged() { confirmBox.syncFromResume(); }
                    }

                    indicator: Item {
                        implicitWidth: 0
                        implicitHeight: 0
                    }

                    contentItem: RowLayout {
                        spacing: design.space2
                        Rectangle {
                            Layout.preferredWidth: 16
                            Layout.preferredHeight: 16
                            Layout.alignment: Qt.AlignVCenter
                            radius: 5
                            color: confirmBox.checked ? design.accent : design.surface
                            border.width: 1
                            border.color: confirmBox.checked ? design.accent
                                : confirmBox.hovered ? design.accent : design.borderStrong
                            Text {
                                anchors.centerIn: parent
                                text: "✓"
                                color: design.textOnAccent
                                font.pointSize: design.fontCaption
                                font.weight: Font.Bold
                                visible: confirmBox.checked
                            }
                        }
                        Text {
                            Layout.fillWidth: true
                            text: confirmBox.text
                            color: confirmBox.checked ? design.text : design.textSecondary
                            font.pointSize: design.fontCaption
                            elide: Text.ElideRight
                            verticalAlignment: Text.AlignVCenter
                        }
                    }

                    background: Rectangle {
                        radius: design.radiusControl - 2
                        color: confirmBox.down ? design.surfaceSunken
                            : confirmBox.hovered ? design.surfaceSubtle : "transparent"
                        border.width: confirmBox.visualFocus ? 1 : 0
                        border.color: design.accent
                    }
                }
            }
        }

        Label {
            objectName: "resumeConfirmationStatusLabel"
            Layout.fillWidth: true
            visible: text.length > 0
            text: root.session ? (root.session.resumeStatusMessage || "") : ""
            color: root.session && root.session.resumeLastError.length > 0 ? design.danger : design.textSecondary
            font.pointSize: design.fontCaption
            wrapMode: Text.Wrap
        }
    }
}
