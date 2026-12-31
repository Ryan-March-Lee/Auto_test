pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 测量卡片：工作台里所有"面"的唯一实现。
//
// 卡片只负责三件事：白面 + 1px 冷灰边 + 圆角；可选的一行标题（左侧标题、右侧说明或
// 动作）；内容区的统一内边距与间距。分区靠留白与发丝线表达，卡片内不再套卡片——
// 嵌套的框会把层级切碎，读者分不清哪一层才是重点。
//
// 标题行下方有一条发丝线：标题因此是"这一面叫什么"，而不是又一块要读的内容。

Item {
    id: root
    required property var ds
    property string title: ""
    //: 标题行右侧的小字说明（来源、频点数量等）；为空时不占位。
    property string caption: ""
    property int padding: root.ds.space4
    property alias headerActions: actionsRow.data
    default property alias content: contentColumn.data

    implicitWidth: contentColumn.implicitWidth + 2 * root.padding
    implicitHeight: contentColumn.implicitHeight + 2 * root.padding

    Rectangle {
        anchors.fill: parent
        radius: root.ds.radiusCard
        color: root.ds.surface
        border.width: 1
        border.color: root.ds.border
    }

    ColumnLayout {
        id: contentColumn
        anchors.fill: parent
        anchors.margins: root.padding
        spacing: root.ds.space3

        RowLayout {
            objectName: "measurementSurfaceTitleRow"
            Layout.fillWidth: true
            visible: root.title.length > 0
            spacing: root.ds.space2

            Label {
                objectName: "measurementSurfaceTitle"
                text: root.title
                color: root.ds.text
                font.pointSize: root.ds.fontSection
                font.weight: Font.DemiBold
            }
            Item { Layout.fillWidth: true }
            Label {
                objectName: "measurementSurfaceCaption"
                visible: root.caption.length > 0
                text: root.caption
                color: root.ds.textMuted
                font.pointSize: root.ds.fontCaption
                elide: Text.ElideRight
                Layout.maximumWidth: root.width * 0.6
            }
            RowLayout {
                id: actionsRow
                spacing: root.ds.space1
                visible: children.length > 0
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 1
            color: root.ds.hairline
            visible: root.title.length > 0
        }
    }
}
