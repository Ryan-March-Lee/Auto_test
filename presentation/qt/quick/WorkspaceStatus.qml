import QtQuick
import QtQuick.Controls.Basic

// 模式徽标：顶栏右端的浅主色胶囊（与 QSS 的 QLabel#appModeBadge 同一外观）。
//
// 9pt 加粗文字、主色深字、浅主色底、主色浅边、11px 圆角、左右 11px 内边距；
// 颜色由 Python 适配器给出（与样式表令牌同源）。
Item {
    id: root
    required property var adapter
    implicitWidth: badge.implicitWidth
    implicitHeight: 36
    Label {
        id: badge
        objectName: "workspaceModeBadge"
        anchors.verticalCenter: parent.verticalCenter
        text: root.adapter.text
        padding: 3
        leftPadding: 13
        rightPadding: 13
        color: root.adapter.textColor
        font.pointSize: 10
        font.weight: Font.DemiBold
        background: Rectangle {
            objectName: "workspaceModeBadgeBackground"
            color: root.adapter.backgroundColor
            border.width: 1
            border.color: root.adapter.borderColor
            radius: 11
        }
    }
}
