import QtQuick
import QtQuick.Controls.Basic

// 配置页下拉框：与 Widgets 的 QComboBox 同一外观。
//
// 白底、1px 冷蓝描边、8px 圆角、左 9px 右 30px 内边距、9.5pt 正文；右侧 11px 的
// ``chevron-down.svg``（禁用时用 muted 版本），外观取自 QSS 的 QComboBox 规则。
ComboBox {
    id: combo
    required property var theme
    implicitHeight: 32
    font.family: "Microsoft YaHei UI"
    font.pointSize: theme.fontBody
    padding: 0
    leftPadding: 9
    rightPadding: 30

    contentItem: Text {
        text: combo.displayText
        font: combo.font
        color: !combo.enabled ? combo.theme.disabled_text : combo.theme.text
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
    }

    indicator: Image {
        x: combo.width - width - 9
        y: (combo.height - height) / 2
        width: 11
        height: 11
        source: !combo.enabled ? Qt.resolvedUrl("../assets/chevron-down-muted.svg")
            : Qt.resolvedUrl("../assets/chevron-down.svg")
    }

    background: Rectangle {
        implicitHeight: 32
        radius: combo.theme.radiusControl
        color: !combo.enabled ? combo.theme.disabled_bg : combo.theme.surface
        border.width: combo.activeFocus ? 2 : 1
        border.color: !combo.enabled ? combo.theme.border
            : combo.activeFocus ? combo.theme.primary
            : combo.hovered ? combo.theme.text_muted : combo.theme.border_strong
    }
}
