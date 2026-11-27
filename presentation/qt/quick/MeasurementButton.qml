import QtQuick
import QtQuick.Controls.Basic

Button {
    id: control
    required property var theme
    hoverEnabled: true
    focusPolicy: Qt.StrongFocus
    Keys.onReturnPressed: function (event) {
        if (!event.isAutoRepeat) control.click();
    }
    Keys.onEnterPressed: function (event) {
        if (!event.isAutoRepeat) control.click();
    }

    contentItem: Text {
        text: control.text
        font: control.font
        color: !control.enabled ? control.theme.disabled_text
             : control.highlighted ? control.theme.surface : control.theme.text
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
    }
    background: Rectangle {
        implicitHeight: 32
        implicitWidth: 48
        radius: parseFloat(control.theme.radius_control)
        border.width: control.visualFocus ? 2 : 1
        border.color: control.visualFocus ? control.theme.primary : control.theme.border_strong
        color: {
            if (!control.enabled) return control.theme.disabled_bg;
            if (control.highlighted) {
                if (control.down) return control.theme.primary_pressed;
                return control.hovered ? control.theme.primary_hover : control.theme.primary;
            }
            if (control.down) return control.theme.primary_soft_border;
            return control.hovered ? control.theme.primary_soft : control.theme.surface;
        }
    }
}
