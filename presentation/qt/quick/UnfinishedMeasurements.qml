pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 「未完成测量」管理面板：只读浏览与加载、命名、单阶段删除、重新开始。
//
// 面板始终是"管理"语境：它列任务、选任务、看详情，不自动加载、不上电、不续测。
// 真正的续测提交仍在测量页的「继续测量」主按钮里；这里的安全确认与配置意图只是
// 为那次提交做准备。

Rectangle {
    id: root
    required property var resume
    required property var theme
    property bool startupBannerVisible: true
    property bool listSectionVisible: true
    property string renameDraft: ""

    signal requestStartupArchiveOpened()

    MeasurementDesign { id: design; theme: root.theme }

    implicitHeight: mainColumn.implicitHeight + 2 * design.space4
    color: design.surface
    radius: design.radiusCard
    border.width: 1
    border.color: design.border

    function scopeToken() {
        return root.resume !== null && root.resume !== undefined
            ? String(root.resume.confirmationScopeToken) : "";
    }

    // 会切换选中/投影的列表操作前先捕获此刻作用域；操作落定后若作用域变化、旧任务/旧代次
    // 的确认不可再被新任务主按钮消费，Python 端作废确认（QML 侧不能自行伪造作用域）。
    function invalidateConfirmationsIfScopeChanged(before) {
        var resume = root.resume;
        if (resume === null || resume === undefined)
            return;
        if (before === "" || String(resume.confirmationScopeToken) === before)
            return;
        if (resume.clear_confirmations)
            resume.clear_confirmations();
    }

    function refreshList() {
        var token = root.scopeToken();
        root.resume.refresh();
        root.invalidateConfirmationsIfScopeChanged(token);
    }

    function selectRow(sid) {
        var token = root.scopeToken();
        root.resume.selectTask(sid);
        root.invalidateConfirmationsIfScopeChanged(token);
    }

    function loadSelectedTask() {
        var token = root.scopeToken();
        root.resume.loadSelected();
        root.invalidateConfirmationsIfScopeChanged(token);
    }

    function loadRow(sid) {
        var token = root.scopeToken();
        root.resume.selectTask(sid);
        root.resume.loadTask(sid);
        root.invalidateConfirmationsIfScopeChanged(token);
    }

    function restartTask() {
        var token = root.scopeToken();
        root.resume.restartSelected();
        root.invalidateConfirmationsIfScopeChanged(token);
    }

    function currentItems() {
        if (root.resume === null || root.resume === undefined)
            return [];
        return root.resume.items;
    }

    function selectedId() {
        if (root.resume === null || root.resume === undefined)
            return "";
        return root.resume.selectedStageTaskId;
    }

    function selectedCanRename() {
        if (root.resume === null || root.resume === undefined)
            return false;
        if (root.resume.selectedStageTaskId.length > 0)
            return root.resume.canRenameSelected;
        return false;
    }

    function selectedCanDeleteValue() {
        if (root.resume === null || root.resume === undefined)
            return false;
        var items = root.resume.items;
        var sid = root.resume.selectedStageTaskId;
        if (sid.length === 0)
            return false;
        for (var i = 0; i < items.length; ++i) {
            if (items[i].stageTaskId === sid)
                return items[i].canDelete === true;
        }
        return false;
    }

    ColumnLayout {
        id: mainColumn
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.margins: design.space4
        spacing: design.space3

        RowLayout {
            Layout.fillWidth: true
            visible: root.listSectionVisible
            spacing: design.space2
            Label {
                Layout.fillWidth: true
                objectName: "unfinishedCategoryTitle"
                text: qsTr("未完成测量")
                color: design.text
                font.pointSize: design.fontSection
                font.weight: Font.DemiBold
            }
            WorkspaceButton {
                objectName: "refreshUnfinishedButton"
                ds: design
                size: "sm"
                variant: "ghost"
                text: qsTr("刷新列表")
                enabled: root.resume !== null && root.resume !== undefined
                onClicked: root.refreshList()
            }
        }

        // 启动只读提示：只提示「有存档可查看」，绝不自动加载或续测。
        Rectangle {
            Layout.fillWidth: true
            implicitHeight: startupBannerRow.implicitHeight + 2 * design.space3
            radius: design.radiusControl
            color: design.surfaceSunken
            border.width: 1
            border.color: design.accentBorder
            visible: root.startupBannerVisible && root.resume !== null
                && root.resume !== undefined && root.resume.startupPromptVisible

            RowLayout {
                id: startupBannerRow
                anchors.fill: parent
                anchors.margins: design.space3
                spacing: design.space2
                Label {
                    Layout.fillWidth: true
                    objectName: "unfinishedStartupPromptText"
                    text: root.resume !== null && root.resume !== undefined
                        ? root.resume.startupPrompt : ""
                    wrapMode: Text.Wrap
                    color: design.textSecondary
                    font.pointSize: design.fontCaption
                }
                WorkspaceButton {
                    objectName: "startupViewUnfinishedButton"
                    ds: design
                    size: "sm"
                    text: qsTr("查看存档")
                    onClicked: {
                        root.resume.viewStartupArchive();
                        root.requestStartupArchiveOpened();
                    }
                }
                WorkspaceButton {
                    objectName: "startupDismissUnfinishedButton"
                    ds: design
                    size: "sm"
                    variant: "ghost"
                    text: qsTr("暂不处理")
                    onClicked: root.resume.dismissStartupPrompt()
                }
            }
        }

        Label {
            Layout.fillWidth: true
            visible: root.listSectionVisible
            text: qsTr("只读浏览与加载：不取会话锁、不改写状态、不触发仪器上电；与校准输入、完整结果互斥分开。")
            wrapMode: Text.Wrap
            color: design.textMuted
            font.pointSize: design.fontCaption
        }

        // 列表表头
        RowLayout {
            Layout.fillWidth: true
            visible: root.listSectionVisible
            spacing: design.space2
            Label {
                Layout.preferredWidth: 1.5
                Layout.fillWidth: true
                text: qsTr("名称")
                color: design.textMuted
                font.weight: Font.DemiBold
                font.pointSize: design.fontCaption
            }
            Label {
                Layout.preferredWidth: 1.0
                Layout.fillWidth: true
                text: qsTr("测量类型")
                color: design.textMuted
                font.weight: Font.DemiBold
                font.pointSize: design.fontCaption
            }
            Label {
                Layout.preferredWidth: 1.0
                Layout.fillWidth: true
                text: qsTr("进度")
                color: design.textMuted
                font.weight: Font.DemiBold
                font.pointSize: design.fontCaption
            }
            Label {
                Layout.preferredWidth: 1.2
                Layout.fillWidth: true
                text: qsTr("中断原因/状态")
                color: design.textMuted
                font.weight: Font.DemiBold
                font.pointSize: design.fontCaption
            }
        }

        ListView {
            id: taskListView
            objectName: "unfinishedTaskList"
            visible: root.listSectionVisible
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(Math.max(count * 96, 40), 300)
            clip: true
            spacing: design.space1
            model: root.resume !== null && root.resume !== undefined ? root.resume.items : []
            ScrollBar.vertical: ScrollBar { }

            delegate: Rectangle {
                id: taskDelegate
                required property var modelData
                required property int index
                readonly property bool isSelected: root.selectedId() === taskDelegate.modelData.stageTaskId
                width: ListView.view ? ListView.view.width : taskListView.width
                height: rowContent.implicitHeight + design.space3
                radius: design.radiusControl
                color: taskDelegate.isSelected ? design.accentSoft : design.surface
                border.width: taskDelegate.isSelected ? 2 : 1
                border.color: taskDelegate.isSelected ? design.accent : design.border

                MouseArea {
                    anchors.fill: parent
                    onClicked: root.selectRow(taskDelegate.modelData.stageTaskId)
                }

                ColumnLayout {
                    id: rowContent
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.margins: design.space2
                    spacing: design.space1

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: design.space2
                        Label {
                            objectName: "unfinishedItemName_" + taskDelegate.index
                            Layout.preferredWidth: 1.5
                            Layout.fillWidth: true
                            text: taskDelegate.modelData.name
                            elide: Text.ElideRight
                            color: design.text
                            font.pointSize: design.fontBody
                            font.weight: Font.Medium
                        }
                        Label {
                            objectName: "unfinishedItemType_" + taskDelegate.index
                            Layout.preferredWidth: 1.0
                            Layout.fillWidth: true
                            text: taskDelegate.modelData.typeText
                            elide: Text.ElideRight
                            color: design.textSecondary
                            font.pointSize: design.fontCaption
                        }
                        Label {
                            objectName: "unfinishedItemProgress_" + taskDelegate.index
                            Layout.preferredWidth: 1.0
                            Layout.fillWidth: true
                            text: taskDelegate.modelData.progressText
                            elide: Text.ElideRight
                            color: design.textSecondary
                            font.pointSize: design.fontCaption
                        }
                        Label {
                            objectName: "unfinishedItemInterruption_" + taskDelegate.index
                            Layout.preferredWidth: 1.2
                            Layout.fillWidth: true
                            text: taskDelegate.modelData.interruptionReason
                                + " · " + taskDelegate.modelData.statusText
                            elide: Text.ElideRight
                            color: design.textMuted
                            font.pointSize: design.fontCaption
                        }
                    }
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: design.space2
                        Label {
                            Layout.fillWidth: true
                            text: taskDelegate.modelData.stageTaskId
                            color: design.textMuted
                            font.family: root.theme.font_mono
                            font.pointSize: design.fontCaption
                            elide: Text.ElideMiddle
                        }
                        WorkspaceButton {
                            objectName: "unfinishedRowLoad_" + taskDelegate.index
                            property string stageTaskIdValue: taskDelegate.modelData.stageTaskId
                            ds: design
                            size: "sm"
                            text: qsTr("加载")
                            onClicked: root.loadRow(taskDelegate.modelData.stageTaskId)
                        }
                        WorkspaceButton {
                            objectName: "unfinishedRowDelete_" + taskDelegate.index
                            property string stageTaskIdValue: taskDelegate.modelData.stageTaskId
                            property string disabledReason: taskDelegate.modelData.deleteDisabledReason
                            ds: design
                            size: "sm"
                            variant: "stop"
                            text: qsTr("删除")
                            enabled: taskDelegate.modelData.canDelete === true
                            onClicked: root.resume.requestDelete(taskDelegate.modelData.stageTaskId)
                        }
                    }
                    Label {
                        Layout.fillWidth: true
                        visible: text.length > 0
                        text: taskDelegate.modelData.canDelete === true
                            ? "" : taskDelegate.modelData.deleteDisabledReason
                        wrapMode: Text.Wrap
                        color: design.textMuted
                        font.pointSize: design.fontCaption
                    }
                }
            }

            Label {
                id: emptyHint
                objectName: "unfinishedEmptyLabel"
                anchors.centerIn: parent
                visible: taskListView.count === 0
                text: qsTr("当前没有未完成阶段任务存档")
                color: design.textMuted
                font.pointSize: design.fontCaption
            }
        }

        // 选中项操作行：命名、查看加载、阶段删除（绝无整运行删除按钮）
        Flow {
            Layout.fillWidth: true
            visible: root.listSectionVisible
            spacing: design.space2

            RowLayout {
                spacing: design.space1
                TextField {
                    id: renameField
                    objectName: "unfinishedRenameInput"
                    Layout.preferredWidth: 180
                    text: root.selectedId().length > 0 && root.resume !== null
                        ? (root.resume.selectedItem.displayName || "") : root.renameDraft
                    onTextChanged: root.renameDraft = text
                    placeholderText: qsTr("输入新名称")
                    font.pointSize: design.fontBody
                    color: design.text
                    background: Rectangle {
                        radius: design.radiusControl
                        color: design.surfaceSunken
                        border.width: 1
                        border.color: renameField.activeFocus ? design.accent : design.border
                    }
                }
                WorkspaceButton {
                    objectName: "unfinishedRenameButton"
                    ds: design
                    size: "sm"
                    text: qsTr("命名")
                    enabled: root.selectedCanRename() && renameField.text.trim().length > 0
                    onClicked: root.resume.renameTask(root.selectedId(), renameField.text)
                }
            }
            WorkspaceButton {
                objectName: "unfinishedLoadButton"
                ds: design
                size: "sm"
                variant: "primary"
                text: qsTr("查看并加载所选")
                enabled: root.selectedId().length > 0
                onClicked: root.loadSelectedTask()
            }
            WorkspaceButton {
                objectName: "unfinishedDeleteButton"
                property string disabledReason: {
                    if (root.resume === null || root.resume === undefined
                            || root.selectedId().length === 0)
                        return "";
                    return root.resume.selectedItem
                        ? (root.resume.selectedItem.deleteDisabledReason || "") : "";
                }
                ds: design
                size: "sm"
                variant: "stop"
                text: qsTr("删除所选阶段任务")
                enabled: root.selectedCanDeleteValue()
                onClicked: root.resume.requestDelete(root.selectedId())
            }
        }

        // 详情与恢复位置视图
        ColumnLayout {
            id: detailColumn
            objectName: "unfinishedDetailSection"
            Layout.fillWidth: true
            spacing: design.space1
            visible: root.listSectionVisible && root.resume !== null
                && root.resume !== undefined && root.resume.hasLoadedTask
            readonly property var detail: root.resume !== null && root.resume !== undefined
                ? root.resume.detail : ({})

            function confirmationValue(field) {
                return root.resume !== null && root.resume !== undefined
                    && root.resume.confirmationValue
                    ? root.resume.confirmationValue(field) : false;
            }

            readonly property string confirmationScopeToken: root.resume !== null
                && root.resume !== undefined ? String(root.resume.confirmationScopeToken) : ""

            function setConfirmation(field, value, scopeToken) {
                if (root.resume === null || root.resume === undefined)
                    return false;
                var token = scopeToken === undefined ? detailColumn.confirmationScopeToken
                    : String(scopeToken);
                if (root.resume.setScopedConfirmation)
                    return root.resume.setScopedConfirmation(token, field, value);
                return false;
            }

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 1
                color: design.hairline
            }

            Label {
                objectName: "unfinishedDetailTitle"
                visible: text.length > 0
                Layout.fillWidth: true
                text: detailColumn.detail.displayName
                    ? (detailColumn.detail.displayName + "（" + detailColumn.detail.stageTaskId + "）") : ""
                color: design.text
                font.weight: Font.DemiBold
                font.pointSize: design.fontBody
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailProgress"
                visible: text.length > 0
                Layout.fillWidth: true
                text: detailColumn.detail.progressText || ""
                color: design.textSecondary
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailSavedPosition"
                visible: text.length > 0
                Layout.fillWidth: true
                text: detailColumn.detail.savedPositionText || ""
                color: design.textSecondary
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailNextPosition"
                visible: text.length > 0
                Layout.fillWidth: true
                text: detailColumn.detail.nextPositionText || ""
                color: design.accentText
                font.weight: Font.Medium
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailPathFrequency"
                visible: text.length > 0
                Layout.fillWidth: true
                text: detailColumn.detail.pathAndFrequencyText || ""
                color: design.textSecondary
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailPowerPoint"
                visible: text.length > 0
                Layout.fillWidth: true
                text: detailColumn.detail.powerPointText || ""
                color: design.textSecondary
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailInterruption"
                visible: text.length > 0
                Layout.fillWidth: true
                text: detailColumn.detail.interruptionText || ""
                color: design.textSecondary
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailConfigSummary"
                visible: text.length > 0
                Layout.fillWidth: true
                text: detailColumn.detail.configSummary || ""
                color: design.textMuted
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailCalibrationSummary"
                visible: text.length > 0
                Layout.fillWidth: true
                text: detailColumn.detail.calibrationSummary || ""
                color: design.textMuted
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }

            // 已测曲线/表格预览（表格行逐项来自只读明细）
            ListView {
                id: resumeRowsView
                objectName: "unfinishedDetailRows"
                Layout.fillWidth: true
                Layout.preferredHeight: Math.min(contentHeight, 120)
                visible: count > 0
                clip: true
                model: detailColumn.detail.rows || []
                delegate: Label {
                    required property var modelData
                    text: (modelData || []).join("  |  ")
                    color: design.text
                    font.family: root.theme.font_mono
                    font.pointSize: design.fontCaption
                    elide: Text.ElideRight
                }
            }

            Label {
                objectName: "unfinishedResumeConfirmationHint"
                Layout.fillWidth: true
                text: qsTr("续测安全确认（请按实际状态勾选；由测量页「继续测量」主按钮提交一次）：")
                color: design.textSecondary
                font.pointSize: design.fontCaption
                wrapMode: Text.Wrap
            }
            GridLayout {
                Layout.fillWidth: true
                columns: 3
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
                        text: modelData[1]
                        Layout.fillWidth: true
                        Layout.minimumWidth: 0
                        implicitHeight: 28
                        padding: 0
                        spacing: design.space2
                        hoverEnabled: true
                        focusPolicy: Qt.StrongFocus
                        font.pointSize: design.fontCaption

                        function syncFromResume() {
                            var next = detailColumn.confirmationValue(confirmBox.modelData[0]);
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
                            detailColumn.setConfirmation(confirmBox.modelData[0], confirmBox.checked,
                                detailColumn.confirmationScopeToken);
                        }
                        Connections {
                            target: root.resume
                            function onVerification(field) {
                                if (field !== confirmBox.modelData[0])
                                    return;
                                confirmBox.syncFromResume();
                            }
                            function onConfirmationsReset() {
                                confirmBox.syncFromResume();
                            }
                            function onChanged() {
                                confirmBox.syncFromResume();
                            }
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
                    }
                }
            }

            // 配置意图与重开：只准备意图或经管理端口留档，不直接调用续测安全门。
            Flow {
                Layout.fillWidth: true
                spacing: design.space2
                WorkspaceButton {
                    objectName: "resumeRestoreConfigButton"
                    ds: design
                    size: "sm"
                    text: qsTr("准备恢复原配置")
                    variant: root.resume !== null && root.resume !== undefined
                        && root.resume.configAction === "restore_frozen" ? "primary" : "secondary"
                    enabled: root.resume !== null && root.resume !== undefined
                    onClicked: root.resume.chooseRestoreFrozen()
                }
                WorkspaceButton {
                    objectName: "resumeNewConfigTaskButton"
                    ds: design
                    size: "sm"
                    text: qsTr("准备按新配置另建任务")
                    variant: root.resume !== null && root.resume !== undefined
                        && root.resume.configAction === "new_task" ? "primary" : "secondary"
                    enabled: root.resume !== null && root.resume !== undefined
                    onClicked: root.resume.chooseNewConfig()
                }
                WorkspaceButton {
                    objectName: "resumeRestartButton"
                    ds: design
                    size: "sm"
                    variant: "ghost"
                    text: qsTr("重新开始")
                    enabled: root.resume !== null && root.resume !== undefined
                        && root.resume.canRestart
                    onClicked: root.restartTask()
                }
            }
        }

        Label {
            objectName: "unfinishedStatusMessage"
            visible: root.listSectionVisible || text.length > 0
            Layout.fillWidth: true
            text: root.resume !== null && root.resume !== undefined ? root.resume.statusMessage : ""
            color: design.textSecondary
            font.pointSize: design.fontCaption
            wrapMode: Text.Wrap
        }

        Label {
            objectName: "unfinishedResumeLastError"
            visible: root.resume !== null && root.resume !== undefined && text.length > 0
            Layout.fillWidth: true
            text: root.resume !== null && root.resume !== undefined ? root.resume.lastError : ""
            color: design.danger
            font.pointSize: design.fontCaption
            wrapMode: Text.Wrap
        }
    }

    // 单阶段删除确认层（本分类唯一删除确认框；绝不出现整运行删除承诺文案）
    Rectangle {
        id: deleteConfirmOverlay
        objectName: "unfinishedDeleteConfirmDialog"
        anchors.fill: parent
        z: 50
        visible: root.listSectionVisible && root.resume !== null && root.resume !== undefined
            && root.resume.confirmDeleteOpen
        color: design.surface
        radius: design.radiusCard
        border.width: 2
        border.color: design.accent

        MouseArea { anchors.fill: parent }

        ColumnLayout {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: design.space4
            spacing: design.space3

            Label {
                objectName: "unfinishedDeleteConfirmText"
                Layout.fillWidth: true
                text: root.resume !== null && root.resume !== undefined
                    ? root.resume.confirmDeleteText : ""
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: design.text
                font.pointSize: design.fontBody
            }
            RowLayout {
                spacing: design.space2
                WorkspaceButton {
                    objectName: "confirmDeleteStageTaskButton"
                    property string dialogKind: "stage_only"
                    ds: design
                    size: "sm"
                    variant: "danger"
                    text: qsTr("确认删除该阶段任务")
                    onClicked: root.resume.confirmDelete()
                }
                WorkspaceButton {
                    objectName: "cancelDeleteStageTaskButton"
                    ds: design
                    size: "sm"
                    text: qsTr("取消（不做任何改动）")
                    onClicked: root.resume.cancelDelete()
                }
            }
        }
    }
}
