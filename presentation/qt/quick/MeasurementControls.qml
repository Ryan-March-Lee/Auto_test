pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量控制：状态行 + 2×2 动作按钮，与共享的控制适配器一一对应。
//
// 动作层级不变：开始（highlighted）、停止/加载/查看连接图（次要）。状态行用一枚
// 语义色圆点 + 状态文字，按钮更大并带引导字形，2×2 网格等宽等高，在 352px 宽的
// 侧栏里正好排成两列。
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
    //: 状态圆点：正在测量用主色，就绪用成功色，其余回到中性边色。
    readonly property color stateColor: root.adapter.canStop ? root.theme.primary
        : root.adapter.canStart ? root.theme.success : root.theme.border_strong
    spacing: 12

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

    RowLayout {
        Layout.fillWidth: true
        spacing: 10
        Rectangle {
            Layout.preferredWidth: 10
            Layout.preferredHeight: 10
            Layout.alignment: Qt.AlignVCenter
            radius: 5
            color: root.stateColor
        }
        Label {
            Layout.fillWidth: true
            objectName: "cableMeasurementStatus"
            text: root.adapter.statusText
            textFormat: Text.PlainText
            color: root.theme.text
            font.pointSize: root.theme.fontUiBody
            wrapMode: Text.Wrap
        }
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
            Layout.preferredHeight: 40
            objectName: "startCableLoss"
            text: root.adapter.startText
            glyph: "▶"
            highlighted: true
            enabled: root.adapter.canStart
            onClicked: root.adapter.request("start")
        }
        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            Layout.preferredHeight: 40
            objectName: "stopCableLoss"
            text: root.adapter.stopText
            glyph: "■"
            enabled: root.adapter.canStop
            onClicked: root.adapter.request("stop")
        }
        MeasurementButton {
            theme: root.theme
            Layout.fillWidth: true
            Layout.preferredHeight: 40
            objectName: "loadCableLoss"
            text: root.adapter.loadText
            glyph: "↓"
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
            Layout.preferredHeight: 40
            objectName: "viewCableDiagram"
            text: root.adapter.diagramText
            glyph: "⇄"
            onClicked: root.adapter.request("diagram")
        }
    }

    // 「加载数据」分类入口行：校准输入、完整结果与「未完成测量」三类互斥分开。
    MeasurementButton {
        objectName: "loadCategorySelectorButton"
        theme: root.theme
        Layout.fillWidth: true
        glyph: root.unfinishedOpen ? "▴" : "▾"
        ghost: true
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
