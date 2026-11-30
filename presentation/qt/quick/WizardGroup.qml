import QtQuick
import QtQuick.Layouts

// 配置页的卡片：与 Widgets 的 ``QGroupBox``（QSS ``QGroupBox`` 规则）同一外观。
//
// 白到极浅蓝的竖向渐变、1px 冷蓝细边、14px 圆角、底部 2px 承托边；标题是主色浅底的
// 小胶囊，距卡片左边 13px、上边 10px，1px 主色浅边、8px 圆角、9.5pt 半粗主色深字。
// 内容从卡片左 24px、上 44px 开始（QSS padding 14 + 布局边距 9 + 1px 细边），下边留 23px，
// 数值都按 1280×820 的 Widgets 页面量得。
Rectangle {
    id: card
    required property var theme
    property string title: ""
    default property alias content: column.data

    implicitWidth: column.implicitWidth + 48
    implicitHeight: column.implicitHeight + 44 + 23 + 1
    radius: theme.radiusSoft
    border.width: 1
    border.color: theme.border
    gradient: Gradient {
        GradientStop { position: 0; color: card.theme.surface }
        GradientStop { position: 1; color: card.theme.surface_tint }
    }

    //: 底部 2px 承托边：QSS 的 border-bottom 在 Rectangle 上画不出来，单独铺一条。
    Rectangle {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.leftMargin: 1
        anchors.rightMargin: 1
        anchors.bottomMargin: 1
        height: 2
        radius: card.theme.radiusSoft - 1
        color: card.theme.card_shadow
    }

    Rectangle {
        id: pill
        x: 13
        y: 10
        width: pillText.implicitWidth + 20
        height: 20
        radius: card.theme.radiusControl
        color: card.theme.primary_soft
        border.width: 1
        border.color: card.theme.primary_soft_border
        visible: card.title.length > 0

        Text {
            id: pillText
            anchors.centerIn: parent
            text: card.title
            color: card.theme.primary_pressed
            font.family: "Microsoft YaHei UI"
            font.pointSize: card.theme.fontBody
            font.weight: Font.DemiBold
        }
    }

    ColumnLayout {
        id: column
        x: 24
        y: 44
        width: card.width - 48
        spacing: 8
    }
}
