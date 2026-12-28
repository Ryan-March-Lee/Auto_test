pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// S3.3「未完成测量」分类面板：
// - 只读列表/加载/启动提示（不自动上电、不自动续测）；
// - 命名/删除/重新开始只经 ResumeSession 转交 S1.4e 管理端口；
// - 删除仅针对目标 stage_task_id：确认前显示明确范围文案，取消零改动，
//   不在本分类提供任何整运行容器删除按钮或确认框。
Rectangle {
    id: root
    required property var resume
    required property var theme
    property bool startupBannerVisible: true
    property bool listSectionVisible: true
    property string renameDraft: ""

    signal requestStartupArchiveOpened()

    implicitHeight: mainColumn.implicitHeight + 24
    color: root.theme.surface
    radius: root.theme.radiusCard
    border.width: 1
    border.color: root.theme.border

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
        anchors.margins: 12
        spacing: 8

        RowLayout {
            Layout.fillWidth: true
            visible: root.listSectionVisible
            spacing: 8
            Label {
                Layout.fillWidth: true
                objectName: "unfinishedCategoryTitle"
                text: qsTr("未完成测量")
                color: root.theme.text
                font.pointSize: root.theme.fontSection
                font.weight: Font.DemiBold
            }
            MeasurementButton {
                objectName: "refreshUnfinishedButton"
                theme: root.theme
                text: qsTr("刷新列表")
                enabled: root.resume !== null && root.resume !== undefined
                onClicked: root.resume.refresh()
            }
        }

        // 启动只读提示：只提示「有存档可查看」，绝不自动加载或续测。
        Rectangle {
            Layout.fillWidth: true
            implicitHeight: startupBannerRow.implicitHeight + 14
            radius: root.theme.radiusControl
            color: root.theme.surface_sunken
            border.width: 1
            border.color: root.theme.primary_soft_border
            visible: root.startupBannerVisible && root.resume !== null && root.resume !== undefined && root.resume.startupPromptVisible

            RowLayout {
                id: startupBannerRow
                anchors.fill: parent
                anchors.margins: 7
                spacing: 8
                Label {
                    Layout.fillWidth: true
                    objectName: "unfinishedStartupPromptText"
                    text: root.resume !== null && root.resume !== undefined ? root.resume.startupPrompt : ""
                    wrapMode: Text.Wrap
                    color: root.theme.text_secondary
                    font.pointSize: root.theme.fontSmall
                }
                MeasurementButton {
                    objectName: "startupViewUnfinishedButton"
                    theme: root.theme
                    text: qsTr("查看存档")
                    onClicked: {
                        root.resume.viewStartupArchive();
                        root.requestStartupArchiveOpened();
                    }
                }
                MeasurementButton {
                    objectName: "startupDismissUnfinishedButton"
                    theme: root.theme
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
            color: root.theme.text_muted
            font.pointSize: root.theme.fontSmall
        }

        // 列表表头
        RowLayout {
            Layout.fillWidth: true
            visible: root.listSectionVisible
            spacing: 8
            Label {
                Layout.preferredWidth: 1.5
                Layout.fillWidth: true
                text: qsTr("名称")
                color: root.theme.header_text
                font.weight: Font.DemiBold
                font.pointSize: root.theme.fontSmall
            }
            Label {
                Layout.preferredWidth: 1.0
                Layout.fillWidth: true
                text: qsTr("测量类型")
                color: root.theme.header_text
                font.weight: Font.DemiBold
                font.pointSize: root.theme.fontSmall
            }
            Label {
                Layout.preferredWidth: 1.0
                Layout.fillWidth: true
                text: qsTr("进度")
                color: root.theme.header_text
                font.weight: Font.DemiBold
                font.pointSize: root.theme.fontSmall
            }
            Label {
                Layout.preferredWidth: 1.2
                Layout.fillWidth: true
                text: qsTr("中断原因/状态")
                color: root.theme.header_text
                font.weight: Font.DemiBold
                font.pointSize: root.theme.fontSmall
            }
        }

        ListView {
            id: taskListView
            objectName: "unfinishedTaskList"
            visible: root.listSectionVisible
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(Math.max(count * 96, 40), 300)
            clip: true
            spacing: 4
            model: root.resume !== null && root.resume !== undefined ? root.resume.items : []
            ScrollBar.vertical: ScrollBar { }

            delegate: Rectangle {
                id: taskDelegate
                required property var modelData
                required property int index
                readonly property bool isSelected: root.selectedId() === taskDelegate.modelData.stageTaskId
                width: ListView.view ? ListView.view.width : taskListView.width
                height: rowContent.implicitHeight + 12
                radius: root.theme.radiusControl
                color: taskDelegate.isSelected ? root.theme.primary_soft : root.theme.surface
                border.width: taskDelegate.isSelected ? 2 : 1
                border.color: taskDelegate.isSelected ? root.theme.primary : root.theme.border

                MouseArea {
                    anchors.fill: parent
                    onClicked: root.resume.selectTask(taskDelegate.modelData.stageTaskId)
                }

                ColumnLayout {
                    id: rowContent
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.margins: 6
                    spacing: 2

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 8
                        Label {
                            objectName: "unfinishedItemName_" + taskDelegate.index
                            Layout.preferredWidth: 1.5
                            Layout.fillWidth: true
                            text: taskDelegate.modelData.name
                            elide: Text.ElideRight
                            color: root.theme.text
                            font.pointSize: root.theme.fontBody
                            font.weight: Font.Medium
                        }
                        Label {
                            objectName: "unfinishedItemType_" + taskDelegate.index
                            Layout.preferredWidth: 1.0
                            Layout.fillWidth: true
                            text: taskDelegate.modelData.typeText
                            elide: Text.ElideRight
                            color: root.theme.text_secondary
                            font.pointSize: root.theme.fontSmall
                        }
                        Label {
                            objectName: "unfinishedItemProgress_" + taskDelegate.index
                            Layout.preferredWidth: 1.0
                            Layout.fillWidth: true
                            text: taskDelegate.modelData.progressText
                            elide: Text.ElideRight
                            color: root.theme.text_secondary
                            font.pointSize: root.theme.fontSmall
                        }
                        Label {
                            objectName: "unfinishedItemInterruption_" + taskDelegate.index
                            Layout.preferredWidth: 1.2
                            Layout.fillWidth: true
                            text: taskDelegate.modelData.interruptionReason + " · " + taskDelegate.modelData.statusText
                            elide: Text.ElideRight
                            color: root.theme.text_muted
                            font.pointSize: root.theme.fontSmall
                        }
                    }
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 8
                        Label {
                            Layout.fillWidth: true
                            text: taskDelegate.modelData.stageTaskId
                            color: root.theme.text_muted
                            font.family: root.theme.font_mono
                            font.pointSize: root.theme.fontSmall
                            elide: Text.ElideMiddle
                        }
                        MeasurementButton {
                            objectName: "unfinishedRowLoad_" + taskDelegate.index
                            property string stageTaskIdValue: taskDelegate.modelData.stageTaskId
                            theme: root.theme
                            text: qsTr("加载")
                            onClicked: {
                                root.resume.selectTask(taskDelegate.modelData.stageTaskId);
                                root.resume.loadTask(taskDelegate.modelData.stageTaskId);
                            }
                        }
                        MeasurementButton {
                            objectName: "unfinishedRowDelete_" + taskDelegate.index
                            property string stageTaskIdValue: taskDelegate.modelData.stageTaskId
                            property string disabledReason: taskDelegate.modelData.deleteDisabledReason
                            theme: root.theme
                            text: qsTr("删除")
                            enabled: taskDelegate.modelData.canDelete === true
                            onClicked: root.resume.requestDelete(taskDelegate.modelData.stageTaskId)
                        }
                    }
                    Label {
                        Layout.fillWidth: true
                        visible: text.length > 0
                        text: taskDelegate.modelData.canDelete === true ? "" : taskDelegate.modelData.deleteDisabledReason
                        wrapMode: Text.Wrap
                        color: root.theme.text_muted
                        font.pointSize: root.theme.fontSmall
                    }
                }
            }

            Label {
                id: emptyHint
                objectName: "unfinishedEmptyLabel"
                anchors.centerIn: parent
                visible: taskListView.count === 0
                text: qsTr("当前没有未完成阶段任务存档")
                color: root.theme.text_muted
                font.pointSize: root.theme.fontSmall
            }
        }

        // 选中项操作行：命名、查看加载、阶段删除（绝无整运行删除按钮）
        Flow {
            Layout.fillWidth: true
            visible: root.listSectionVisible
            spacing: 8

            RowLayout {
                spacing: 6
                TextField {
                    id: renameField
                    objectName: "unfinishedRenameInput"
                    Layout.preferredWidth: 160
                    text: root.selectedId().length > 0 && root.resume !== null ? (root.resume.selectedItem.displayName || "") : root.renameDraft
                    onTextChanged: root.renameDraft = text
                    placeholderText: qsTr("输入新名称")
                    font.pointSize: root.theme.fontBody
                }
                MeasurementButton {
                    objectName: "unfinishedRenameButton"
                    theme: root.theme
                    text: qsTr("命名")
                    enabled: root.selectedCanRename() && renameField.text.trim().length > 0
                    onClicked: root.resume.renameTask(root.selectedId(), renameField.text)
                }
            }
            MeasurementButton {
                objectName: "unfinishedLoadButton"
                theme: root.theme
                text: qsTr("查看并加载所选")
                enabled: root.selectedId().length > 0
                onClicked: root.resume.loadSelected()
            }
            MeasurementButton {
                objectName: "unfinishedDeleteButton"
                property string disabledReason: {
                    if (root.resume === null || root.resume === undefined || root.selectedId().length === 0)
                        return "";
                    return root.resume.selectedItem ? (root.resume.selectedItem.deleteDisabledReason || "") : "";
                }
                theme: root.theme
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
            spacing: 4
            visible: root.listSectionVisible && root.resume !== null && root.resume !== undefined && root.resume.hasLoadedTask
            readonly property var detail: root.resume !== null && root.resume !== undefined ? root.resume.detail : ({})
            readonly property string loadedSid: root.resume !== null && root.resume !== undefined
                ? String(root.resume.loadedStageTaskId || "") : ""
            readonly property string selectedSid: root.resume !== null && root.resume !== undefined
                ? String(root.resume.selectedStageTaskId || "") : ""
            // 任务/尝试/选择隔离键：切换加载目标、重载同任务（loadGeneration 递增）、清空加载、
            // 列表选择变化（选择≠加载）或分类显示切换都会显式复位全部 11 项确认。
            property string confirmationScopeKey: loadedSid
                + "|sel:" + selectedSid
                + "|gen:" + String(root.resume !== null && root.resume !== undefined ? root.resume.loadGeneration : 0)
                + "|has:" + (root.resume !== null && root.resume !== undefined && root.resume.hasLoadedTask ? "1" : "0")
                + "|list:" + (root.listSectionVisible ? "1" : "0")
            onConfirmationScopeKeyChanged: resetResumeConfirmations()

            Connections {
                target: root.resume
                function onConfirmationsReset() {
                    detailColumn.resetResumeConfirmations();
                }
            }

            function resetResumeConfirmations() {
                unfinishedConfirmInstrumentConnection.checked = false;
                unfinishedConfirmWiring.checked = false;
                unfinishedConfirmPower.checked = false;
                unfinishedConfirmConfiguration.checked = false;
                unfinishedConfirmCalibration.checked = false;
                unfinishedConfirmCommunication.checked = false;
                unfinishedConfirmProtectionCleared.checked = false;
                unfinishedConfirmDeviceActualSafety.checked = false;
                unfinishedConfirmDut.checked = false;
                unfinishedConfirmOriginalDataApplicable.checked = false;
                unfinishedConfirmPath2Wiring.checked = false;
            }

            function isConfirmationScopeCurrent() {
                if (root.resume === null || root.resume === undefined || !root.resume.hasLoadedTask)
                    return false;
                if (loadedSid.length === 0 || String(detail.stageTaskId || "") !== loadedSid)
                    return false;
                // 选择≠加载：仅选中其他列表行而尚未加载时，不得把旧加载任务的勾选带入继续请求。
                if (selectedSid.length > 0 && selectedSid !== loadedSid)
                    return false;
                return true;
            }

            function resumeConfirmationMap() {
                if (!isConfirmationScopeCurrent()) {
                    resetResumeConfirmations();
                    return {
                        "instrument_connection_verified": false,
                        "wiring_confirmed": false,
                        "power_confirmed": false,
                        "configuration_confirmed": false,
                        "calibration_confirmed": false,
                        "communication_recovered": false,
                        "protection_cause_cleared": false,
                        "device_actual_safety_confirmed": false,
                        "dut_confirmed": false,
                        "original_data_applicable": false,
                        "path2_confirmed": false
                    };
                }
                return {
                    "instrument_connection_verified": unfinishedConfirmInstrumentConnection.checked,
                    "wiring_confirmed": unfinishedConfirmWiring.checked,
                    "power_confirmed": unfinishedConfirmPower.checked,
                    "configuration_confirmed": unfinishedConfirmConfiguration.checked,
                    "calibration_confirmed": unfinishedConfirmCalibration.checked,
                    "communication_recovered": unfinishedConfirmCommunication.checked,
                    "protection_cause_cleared": unfinishedConfirmProtectionCleared.checked,
                    "device_actual_safety_confirmed": unfinishedConfirmDeviceActualSafety.checked,
                    "dut_confirmed": unfinishedConfirmDut.checked,
                    "original_data_applicable": unfinishedConfirmOriginalDataApplicable.checked,
                    "path2_confirmed": unfinishedConfirmPath2Wiring.checked
                };
            }

            Label {
                objectName: "unfinishedDetailTitle"
                Layout.fillWidth: true
                text: detailColumn.detail.displayName ? (detailColumn.detail.displayName + "（" + detailColumn.detail.stageTaskId + "）") : ""
                color: root.theme.text
                font.weight: Font.DemiBold
                font.pointSize: root.theme.fontBody
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailProgress"
                Layout.fillWidth: true
                text: detailColumn.detail.progressText || ""
                color: root.theme.text_secondary
                font.pointSize: root.theme.fontBody
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailSavedPosition"
                Layout.fillWidth: true
                text: detailColumn.detail.savedPositionText || ""
                color: root.theme.text
                font.pointSize: root.theme.fontBody
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailNextPosition"
                Layout.fillWidth: true
                text: detailColumn.detail.nextPositionText || ""
                color: root.theme.primary
                font.weight: Font.Medium
                font.pointSize: root.theme.fontBody
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailPathFrequency"
                Layout.fillWidth: true
                text: detailColumn.detail.pathAndFrequencyText || ""
                color: root.theme.text_secondary
                font.pointSize: root.theme.fontSmall
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailPowerPoint"
                Layout.fillWidth: true
                text: detailColumn.detail.powerPointText || ""
                color: root.theme.text_secondary
                font.pointSize: root.theme.fontSmall
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailInterruption"
                Layout.fillWidth: true
                text: detailColumn.detail.interruptionText || ""
                color: root.theme.text_secondary
                font.pointSize: root.theme.fontSmall
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailConfigSummary"
                Layout.fillWidth: true
                text: detailColumn.detail.configSummary || ""
                color: root.theme.text_muted
                font.pointSize: root.theme.fontSmall
                wrapMode: Text.Wrap
            }
            Label {
                objectName: "unfinishedDetailCalibrationSummary"
                Layout.fillWidth: true
                text: detailColumn.detail.calibrationSummary || ""
                color: root.theme.text_muted
                font.pointSize: root.theme.fontSmall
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
                    color: root.theme.text
                    font.family: root.theme.font_mono
                    font.pointSize: root.theme.fontSmall
                    elide: Text.ElideRight
                }
            }

            // 操作者现场安全确认输入：默认全部未勾选，只把操作者实际勾选项传给 S3.2 安全门。
            Label {
                objectName: "unfinishedResumeConfirmationHint"
                Layout.fillWidth: true
                text: qsTr("续测安全确认（未勾全将被安全门拒绝并保留存档）：")
                color: root.theme.text_secondary
                font.pointSize: root.theme.fontSmall
                wrapMode: Text.Wrap
            }
            GridLayout {
                Layout.fillWidth: true
                columns: 3
                columnSpacing: 10
                rowSpacing: 2

                CheckBox {
                    id: unfinishedConfirmInstrumentConnection
                    objectName: "unfinishedConfirmInstrumentConnection"
                    property string confirmationField: "instrument_connection_verified"
                    text: qsTr("仪器连接已核实")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: unfinishedConfirmWiring
                    objectName: "unfinishedConfirmWiring"
                    property string confirmationField: "wiring_confirmed"
                    text: qsTr("现场接线已确认")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: unfinishedConfirmPower
                    objectName: "unfinishedConfirmPower"
                    property string confirmationField: "power_confirmed"
                    text: qsTr("供电状态已确认")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: unfinishedConfirmConfiguration
                    objectName: "unfinishedConfirmConfiguration"
                    property string confirmationField: "configuration_confirmed"
                    text: qsTr("冻结配置已核对")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: unfinishedConfirmCalibration
                    objectName: "unfinishedConfirmCalibration"
                    property string confirmationField: "calibration_confirmed"
                    text: qsTr("校准数据已核对")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: unfinishedConfirmCommunication
                    objectName: "unfinishedConfirmCommunication"
                    property string confirmationField: "communication_recovered"
                    text: qsTr("仪器通信已恢复")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: unfinishedConfirmProtectionCleared
                    objectName: "unfinishedConfirmProtectionCleared"
                    property string confirmationField: "protection_cause_cleared"
                    text: qsTr("保护原因已排除")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: unfinishedConfirmDeviceActualSafety
                    objectName: "unfinishedConfirmDeviceActualSafety"
                    property string confirmationField: "device_actual_safety_confirmed"
                    text: qsTr("设备实际安全状态确认")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: unfinishedConfirmDut
                    objectName: "unfinishedConfirmDut"
                    property string confirmationField: "dut_confirmed"
                    text: qsTr("被测件状态已确认")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: unfinishedConfirmOriginalDataApplicable
                    objectName: "unfinishedConfirmOriginalDataApplicable"
                    property string confirmationField: "original_data_applicable"
                    text: qsTr("原测数据仍适用")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
                CheckBox {
                    id: unfinishedConfirmPath2Wiring
                    objectName: "unfinishedConfirmPath2Wiring"
                    property string confirmationField: "path2_confirmed"
                    text: qsTr("路径 2 接线已确认")
                    checked: false
                    font.pointSize: root.theme.fontSmall
                    Layout.fillWidth: true
                }
            }

            // 继续入口：主继续 + 配置变化分支均携带当前确认面板的勾选值进入 S3.2 安全门
            Flow {
                Layout.fillWidth: true
                spacing: 8
                MeasurementButton {
                    objectName: "unfinishedContinueMeasurementButton"
                    theme: root.theme
                    text: qsTr("继续测量")
                    highlighted: root.resume === null || root.resume === undefined || root.resume.configAction === ""
                    enabled: root.resume !== null && root.resume !== undefined && root.resume.hasLoadedTask
                    onClicked: root.resume.continueMeasurementWithConfirmations(detailColumn.resumeConfirmationMap())
                }
                MeasurementButton {
                    objectName: "resumeRestoreConfigButton"
                    theme: root.theme
                    text: qsTr("恢复原配置继续")
                    highlighted: root.resume !== null && root.resume !== undefined && root.resume.configAction === "restore_frozen"
                    enabled: root.resume !== null && root.resume !== undefined
                    onClicked: root.resume.restoreOriginalConfigAndContinue(detailColumn.resumeConfirmationMap())
                }
                MeasurementButton {
                    objectName: "resumeNewConfigTaskButton"
                    theme: root.theme
                    text: qsTr("按新配置另建任务")
                    highlighted: root.resume !== null && root.resume !== undefined && root.resume.configAction === "new_task"
                    enabled: root.resume !== null && root.resume !== undefined
                    onClicked: root.resume.continueWithNewConfigTask(detailColumn.resumeConfirmationMap())
                }
                MeasurementButton {
                    objectName: "resumeRestartButton"
                    theme: root.theme
                    text: qsTr("重新开始")
                    enabled: root.resume !== null && root.resume !== undefined && root.resume.canRestart
                    onClicked: root.resume.restartSelected()
                }
            }
        }

        Label {
            objectName: "unfinishedStatusMessage"
            visible: root.listSectionVisible || text.length > 0
            Layout.fillWidth: true
            text: root.resume !== null && root.resume !== undefined ? root.resume.statusMessage : ""
            color: root.theme.text_secondary
            font.pointSize: root.theme.fontSmall
            wrapMode: Text.Wrap
        }

        Label {
            objectName: "unfinishedResumeLastError"
            visible: root.resume !== null && root.resume !== undefined && text.length > 0
            Layout.fillWidth: true
            text: root.resume !== null && root.resume !== undefined ? root.resume.lastError : ""
            color: root.theme.danger
            font.pointSize: root.theme.fontSmall
            wrapMode: Text.Wrap
        }
    }

    // 单阶段删除确认层（本分类唯一删除确认框；绝不出现整运行删除承诺文案）
    Rectangle {
        id: deleteConfirmOverlay
        objectName: "unfinishedDeleteConfirmDialog"
        anchors.fill: parent
        z: 50
        visible: root.listSectionVisible && root.resume !== null && root.resume !== undefined && root.resume.confirmDeleteOpen
        color: root.theme.surface
        radius: root.theme.radiusCard
        border.width: 2
        border.color: root.theme.primary

        MouseArea { anchors.fill: parent }

        ColumnLayout {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: 12
            spacing: 8

            Label {
                objectName: "unfinishedDeleteConfirmText"
                Layout.fillWidth: true
                text: root.resume !== null && root.resume !== undefined ? root.resume.confirmDeleteText : ""
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: root.theme.text
                font.pointSize: root.theme.fontBody
            }
            RowLayout {
                spacing: 10
                MeasurementButton {
                    objectName: "confirmDeleteStageTaskButton"
                    property string dialogKind: "stage_only"
                    theme: root.theme
                    text: qsTr("确认删除该阶段任务")
                    highlighted: true
                    onClicked: root.resume.confirmDelete()
                }
                MeasurementButton {
                    objectName: "cancelDeleteStageTaskButton"
                    theme: root.theme
                    text: qsTr("取消（不做任何改动）")
                    onClicked: root.resume.cancelDelete()
                }
            }
        }
    }
}
