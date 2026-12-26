pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量控制：状态行 + 2×2 动作按钮，与 Widgets 的 measurement_controls 同一组动作。
//
// 按钮层级与 QSS 一致：开始用主操作（highlighted），停止/加载/查看连接图用次要；
// 2×2 网格等宽等高，与左栏 288 宽的控制面正好排成两列。
ColumnLayout {
    id: root
    required property var adapter
    required property var theme
    property string loadToolTip: ""
    // 默认关闭的分类展开属性（支持独立 QML 组件测试直接开启）。
    property bool expandLoadCategories: false
    property bool showResumeCategory: false
    readonly property var resumeSession: root.adapter && root.adapter.resumeSession
        ? root.adapter.resumeSession : null
    readonly property bool unfinishedOpen: root.showResumeCategory || root.expandLoadCategories
    spacing: 8

    // 启动只读提示：发现未完成存档时提示可查看，不自动加载或续测。
    UnfinishedMeasurements {
        id: startupBannerPanel
        Layout.fillWidth: true
        visible: root.resumeSession !== null && root.resumeSession.startupPromptVisible && !root.showResumeCategory
        resume: root.resumeSession
        theme: root.theme
        listSectionVisible: false
        startupBannerVisible: true
        onRequestStartupArchiveOpened: root.showResumeCategory = true
    }

    Label {
        Layout.fillWidth: true
        objectName: "cableMeasurementStatus"
        text: root.adapter.statusText
        color: root.theme.text_secondary
        font.pointSize: root.theme.fontBody
        wrapMode: Text.Wrap
    }
    GridLayout {
        Layout.fillWidth: true
        columns: 2
        uniformCellWidths: true
        columnSpacing: 8
        rowSpacing: 8

        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            objectName: "startCableLoss"
            text: root.adapter.startText
            highlighted: true
            square: true
            enabled: root.adapter.canStart
            onClicked: root.adapter.request("start")
        }
        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            objectName: "stopCableLoss"
            text: root.adapter.stopText
            square: true
            enabled: root.adapter.canStop
            onClicked: root.adapter.request("stop")
        }
        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            objectName: "loadCableLoss"
            text: root.adapter.loadText
            square: true
            readonly property string loadTip: root.loadToolTip
            ToolTip.text: loadTip
            ToolTip.visible: hovered && root.loadToolTip.length > 0
            ToolTip.delay: 500
            enabled: root.adapter.canLoad
            onClicked: root.adapter.request("load")
        }
        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            objectName: "viewCableDiagram"
            text: root.adapter.diagramText
            square: true
            onClicked: root.adapter.request("diagram")
        }
    }

    // 「加载数据」分类入口行：校准输入、完整结果与「未完成测量」三类互斥分开。
    MeasurementButton {
        objectName: "loadCategorySelectorButton"
        theme: root.theme
        Layout.fillWidth: true
        text: root.unfinishedOpen ? qsTr("收起未完成测量分类") : qsTr("加载数据分类：校准 / 完整 / 未完成测量")
        enabled: root.resumeSession !== null
        onClicked: {
            if (root.showResumeCategory) {
                root.showResumeCategory = false;
                root.expandLoadCategories = false;
            } else {
                root.expandLoadCategories = true;
                root.showResumeCategory = true;
            }
            if (root.showResumeCategory && root.resumeSession !== null)
                root.resumeSession.refresh();
        }
    }

    UnfinishedMeasurements {
        id: fullResumePanel
        Layout.fillWidth: true
        visible: root.unfinishedOpen && root.resumeSession !== null
        resume: root.resumeSession
        theme: root.theme
        listSectionVisible: true
        startupBannerVisible: true
    }
}
