pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 共享测量面：工作台里所有内容卡片（测量阶段 / 测量控制 / 测量结果 / 结果浏览）的唯一实现。
//
// 白到极浅蓝的竖向渐变、1px 冷蓝细边、14px 圆角、底部 2px 承托边；面内边距
// (18,16,18,16)、控件间距 12。标题行由一枚主色竖条、加粗的界面小标题与可选的
// 右侧说明组成，层级清楚但不抢内容。
Item {
    id: root
    required property var theme
    property string title: ""
    //: 标题行右侧的小字说明（如频点数量、来源），为空时不占位。
    property string caption: ""
    property bool measurementInsets: false
    default property alias content: surfaceContent.data

    implicitWidth: surfaceContent.implicitWidth + surfaceContent.anchors.leftMargin + surfaceContent.anchors.rightMargin
    implicitHeight: surfaceContent.implicitHeight + surfaceContent.anchors.topMargin + surfaceContent.anchors.bottomMargin

    Rectangle {
        anchors.fill: parent
        radius: root.theme.radiusSoft
        border.width: 1
        border.color: root.theme.border
        gradient: Gradient {
            GradientStop { position: 0; color: root.theme.surface }
            GradientStop { position: 1; color: root.theme.surface_tint }
        }
        Rectangle {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.bottom: parent.bottom
            anchors.margins: 1
            height: 2
            radius: root.theme.radiusSoft - 1
            color: root.theme.card_shadow
        }
    }

    ColumnLayout {
        id: surfaceContent
        anchors.fill: parent
        anchors.leftMargin: root.measurementInsets ? 16 : 14
        anchors.rightMargin: anchors.leftMargin
        anchors.topMargin: root.measurementInsets ? 14 : 12
        anchors.bottomMargin: anchors.topMargin
        spacing: 10

        RowLayout {
            objectName: "measurementSurfaceTitleRow"
            Layout.fillWidth: true
            visible: root.title.length > 0
            spacing: 8
            Rectangle {
                Layout.preferredWidth: 4
                Layout.preferredHeight: 18
                Layout.alignment: Qt.AlignVCenter
                radius: 2
                color: root.theme.primary
            }
            Label {
                objectName: "measurementSurfaceTitle"
                text: root.title
                color: root.theme.primary_pressed
                font.pointSize: root.theme.fontUiSection
                font.weight: Font.DemiBold
            }
            Item { Layout.fillWidth: true }
            Label {
                objectName: "measurementSurfaceCaption"
                visible: root.caption.length > 0
                text: root.caption
                color: root.theme.text_muted
                font.pointSize: root.theme.fontUiSmall
            }
        }
    }
}
