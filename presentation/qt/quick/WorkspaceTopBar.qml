pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Layouts

// 工作台顶栏：与 Widgets 的 ``measurement_workspace._build_top_bar`` 同一条 52px 行。
//
// 白到极浅蓝的竖向渐变 + 底部 1px 冷蓝分隔线；左侧阶段条铺满剩余宽度，右侧 1px 分隔、
// 模式徽标、“动效”开关与“配置”工具入口，左右留 16px、间距 12px。
//
// 测试配置页也挂同一条顶栏（Widgets 的工具页同样在测量工作台外壳里显示阶段条，只是
// 不点亮任何阶段）：因此它是独立组件，页面只传入阶段条与徽标适配器。
Item {
    id: bar
    required property var theme
    property var railAdapter: null
    property var railTheme: null
    property var badgeAdapter: null
    property bool motionEnabled: true
    property bool motionVisible: false
    property bool configEnabled: true
    property bool measurementLayout: false
    //: Widgets 的工具页没有可见的动效开关，测试配置页因此隐藏它。
    property bool configVisible: true

    //: 与 Widgets 的入口控件同名，集成用例按它们定位（工具页两个按钮都隐藏）。
    property string motionObjectName: "workspaceMotion"
    property string configObjectName: "cableLossReturn"

    signal configureRequested()
    signal motionToggled()

    implicitHeight: 52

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
        anchors.leftMargin: 16
        anchors.rightMargin: 16
        spacing: 12

        Item {
            Layout.fillWidth: true
            Layout.fillHeight: true
            Loader {
                anchors.fill: parent
                active: bar.railAdapter !== null && bar.railTheme !== null
                sourceComponent: StageRail {
                    adapter: bar.railAdapter
                    theme: bar.railTheme
                }
            }
        }
        Rectangle {
            objectName: "workspaceTopBarDivider"
            Layout.preferredWidth: 1
            Layout.preferredHeight: 22
            color: bar.theme.border
        }
        RowLayout {
            spacing: bar.measurementLayout ? 8 : 12
            Layout.preferredWidth: bar.measurementLayout ? 170 : implicitWidth
            Layout.maximumWidth: bar.measurementLayout ? 170 : Number.POSITIVE_INFINITY
            Layout.fillWidth: false
            Loader {
                active: bar.badgeAdapter !== null
                sourceComponent: WorkspaceStatus { adapter: bar.badgeAdapter }
            }
            MeasurementButton {
                objectName: bar.motionObjectName
                visible: bar.motionVisible
                theme: bar.theme
                text: bar.motionEnabled ? qsTr("关闭动效") : qsTr("开启动效")
                onClicked: bar.motionToggled()
            }
            Item {
                visible: bar.measurementLayout
                Layout.fillWidth: true
            }
            // “配置”是工具动作，不是第五个阶段。
            MeasurementButton {
                objectName: bar.configObjectName
                Layout.preferredWidth: bar.measurementLayout ? 56 : implicitWidth
                Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
                visible: bar.configVisible
                theme: bar.theme
                ghost: true
                enabled: bar.configEnabled
                text: qsTr("配置")
                onClicked: bar.configureRequested()
            }
        }
    }
}
