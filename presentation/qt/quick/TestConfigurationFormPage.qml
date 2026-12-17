pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Layouts

// 测试配置页外壳：与 Widgets 一致——工具页也挂在测量工作台外壳里。
//
// Widgets 的测试配置是工作区的一个标签页，因此顶部仍是那条 52px 顶栏（阶段条不点亮
// 任何阶段，“配置”入口此时不可点），其下是 2px 进度发丝线，内容槽留 (16,0,12,12)。
// 页面正文（``TestConfigurationForm``）落在内容槽里，自身再留 4px 顶边距。
ColumnLayout {
    id: root
    required property var form
    required property var theme
    required property var workspace
    required property var wizard
    spacing: 0

    WorkspaceTopBar {
        Layout.fillWidth: true
        theme: root.theme
        railAdapter: root.workspace.rail
        railTheme: root.workspace.railTheme
        badgeAdapter: root.workspace.badge
        motionVisible: false
        //: Widgets 的工具页仍显示“配置”，只是它此时没有去处（禁用，灰底灰字）。
        configVisible: true
        configEnabled: false
    }
    WorkspaceProgress {
        Layout.fillWidth: true
        adapter: root.workspace.progress
    }
    Item {
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true
        TestConfigurationForm {
            anchors.fill: parent
            //: 与混合宿主一致：Widgets 页面根布局还留 4px 顶边距，独立窗口在这里补上。
            anchors.topMargin: 4
            anchors.leftMargin: 16
            anchors.rightMargin: 12
            anchors.bottomMargin: 12
            form: root.form
            theme: root.theme
        }
    }
}
