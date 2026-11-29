import QtQuick
import QtQuick.Controls.Basic

// 配置表单里的一张卡片：与 Widgets 的 QGroupBox 同一外观。
//
// 14px 圆角（theme.radiusSoft）、白到极浅蓝的竖向渐变、冷蓝 1px 细边、底部 2px 承托边；
// 标题是主色浅底的小胶囊（QGroupBox::title），贴在卡片左上角。内容由调用方追加。
GroupBox {
    id: group
    required property var theme
    padding: 16
    topPadding: label.implicitHeight + padding + 7
    label: Label {
        id: titleLabel
        x: group.leftPadding
        y: 9
        text: group.title
        padding: 1
        leftPadding: 9
        rightPadding: 9
        color: group.theme.primary_pressed
        font.pointSize: group.theme.fontBody
        font.weight: Font.DemiBold
        background: Rectangle {
            color: group.theme.primary_soft
            border.width: 1
            border.color: group.theme.primary_soft_border
            radius: group.theme.radiusControl
        }
    }
    background: Item {
        Rectangle {
            id: face
            anchors.fill: parent
            radius: group.theme.radiusSoft
            border.width: 1
            border.color: group.theme.border
            gradient: Gradient {
                GradientStop { position: 0; color: group.theme.surface }
                GradientStop { position: 1; color: group.theme.surface_tint }
            }
        }
        Rectangle {
            anchors.left: face.left
            anchors.right: face.right
            anchors.bottom: face.bottom
            anchors.margins: 1
            height: 2
            radius: group.theme.radiusSoft - 1
            color: group.theme.card_shadow
        }
    }
}
