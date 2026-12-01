pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 共享测量面：与 Widgets 的 ``measurement_surface.build_surface`` 同一外观。
//
// 每页最多两块面（左栏控制面、右侧结果面）：白到极浅蓝的竖向渐变、1px 冷蓝细边、
// 14px 圆角、底部 2px 承托边；面内边距 (16,14,16,14)、控件间距 10 —— 全部取自
// ``measurement_surface.SURFACE_MARGINS`` / ``SURFACE_SPACING``，与 Widgets 逐像素同源。
// 面标题用主色加粗小字（QLabel#measurementSurfaceTitle）。
Item {
    id: root
    required property var theme
    property string title: ""
    property bool measurementInsets: false
    property alias accessory: headerAccessory.data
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

    //: 竖向面：顶部是面标题（有标题时），下面紧接调用方追加的内容。
    ColumnLayout {
        id: surfaceContent
        anchors.fill: parent
        anchors.leftMargin: root.measurementInsets ? 17 : 16
        anchors.rightMargin: anchors.leftMargin
        anchors.topMargin: root.measurementInsets ? 15 : 14
        anchors.bottomMargin: root.measurementInsets ? 16 : 14
        spacing: 10

        Label {
            objectName: "measurementSurfaceTitle"
            Layout.fillWidth: true
            visible: root.title.length > 0
            text: root.title
            color: root.theme.primary_pressed
            font.pointSize: root.theme.fontSmall
            font.weight: Font.Bold
        }
    }
    Item {
        id: headerAccessory
        anchors.right: parent.right
        anchors.rightMargin: 17
        y: 7
        width: childrenRect.width
        height: childrenRect.height
    }
}
