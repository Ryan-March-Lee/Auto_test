pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 工作台顶栏：一条 60px 的窄标题带。
//
// 白到极浅蓝的竖向渐变 + 底部 1px 冷蓝分隔线；左侧是主色竖条 + 工作台标题 + 模式
// 徽标，右侧是“动效”开关（默认隐藏）与“配置”入口，左右各留 20px。
//
// 阶段导航不再占用这条顶栏：测量工作台把阶段条放进左侧栏（StageRail 的纵向版），
// 顶栏因此只承担“当前是什么工作台”和工具入口。测试配置页也挂同一条顶栏。
Item {
    id: bar
    required property var theme
    property var badgeAdapter: null
    property bool motionEnabled: true
    property bool motionVisible: false
    property bool configEnabled: true
    //: 工具页没有可见的动效开关，测试配置页因此隐藏它。
    property bool configVisible: true
    //: 标题：工作台的用途，出现在主色竖条之后。
    property string title: qsTr("测量工作台")

    //: 与 Widgets 的入口控件同名，集成用例按它们定位（工具页两个按钮都隐藏）。
    property string motionObjectName: "workspaceMotion"
    property string configObjectName: "cableLossReturn"

    signal configureRequested()
    signal motionToggled()

    implicitHeight: 60

    Rectangle {
        anchors.fill: parent
        gradient: Gradient {
            GradientStop { position: 0; color: bar.theme.surface }
            GradientStop { position: 1; color: bar.theme.surface_tint }
        }
        Rectangle {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.bottom: parent.bottom
            height: 1
            color: bar.theme.border
        }
    }

    RowLayout {
        anchors.fill: parent
        anchors.leftMargin: 20
        anchors.rightMargin: 20
        spacing: 12

        Rectangle {
            Layout.preferredWidth: 3
            Layout.preferredHeight: 22
            Layout.alignment: Qt.AlignVCenter
            radius: 2
            color: bar.theme.primary
        }
        Label {
            objectName: "workspaceTitle"
            text: bar.title
            color: bar.theme.text
            font.pointSize: bar.theme.fontUiTitle
            font.weight: Font.DemiBold
            Layout.alignment: Qt.AlignVCenter
        }
        Loader {
            Layout.alignment: Qt.AlignVCenter
            active: bar.badgeAdapter !== null
            sourceComponent: WorkspaceStatus { adapter: bar.badgeAdapter }
        }
        Item { Layout.fillWidth: true }
        MeasurementButton {
            objectName: bar.motionObjectName
            Layout.alignment: Qt.AlignVCenter
            visible: bar.motionVisible
            theme: bar.theme
            text: bar.motionEnabled ? qsTr("关闭动效") : qsTr("开启动效")
            onClicked: bar.motionToggled()
        }
        Rectangle {
            objectName: "workspaceTopBarDivider"
            Layout.preferredWidth: 1
            Layout.preferredHeight: 22
            Layout.alignment: Qt.AlignVCenter
            visible: bar.motionVisible
            color: bar.theme.border
        }
        // “配置”是工具动作，不是第五个阶段。
        MeasurementButton {
            objectName: bar.configObjectName
            Layout.alignment: Qt.AlignVCenter
            visible: bar.configVisible
            theme: bar.theme
            ghost: true
            enabled: bar.configEnabled
            text: qsTr("配置")
            onClicked: bar.configureRequested()
        }
    }
}
