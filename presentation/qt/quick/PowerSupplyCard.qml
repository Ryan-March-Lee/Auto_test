pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

Item {
    id: card
    required property var theme
    required property var form
    required property string supply
    required property var device
    property real scaleFactor: 1
    property bool motionEnabled: true
    readonly property int logicalWidth: 440
    readonly property int logicalHeight: 186
    width: logicalWidth * scaleFactor
    height: logicalHeight * scaleFactor

    function modeLabel(mode) {
        if (mode === "dut") return "DUT";
        if (mode === "driver") return "Driver";
        return "OFF";
    }

    Rectangle {
        anchors.fill: parent
        anchors.margins: -2 * card.scaleFactor
        y: 3 * card.scaleFactor
        radius: 14 * card.scaleFactor
        color: "#0F172A"
        opacity: 0.12
    }
    Rectangle {
        anchors.fill: parent
        radius: 12 * card.scaleFactor
        color: card.theme.surface
        border.color: card.theme.border
        border.width: Math.max(1, card.scaleFactor)
    }

    Repeater {
        model: ["CH1", "CH2"]
        delegate: Item {
            id: channel
            required property string modelData
            readonly property bool isLeft: modelData === "CH1"
            readonly property var settings: card.device.channels[modelData]
            readonly property bool active: settings.enabled
            readonly property real originX: isLeft ? 0 : 220 * card.scaleFactor
            property real reelPosition: settings.mode === "dut" ? 1 : settings.mode === "driver" ? 2 : 0
            Behavior on reelPosition {
                enabled: card.motionEnabled
                NumberAnimation { duration: 700; easing.type: Easing.OutExpo }
            }
            x: originX
            width: 220 * card.scaleFactor
            height: card.height

            Rectangle {
                x: 5 * card.scaleFactor
                y: 5 * card.scaleFactor
                width: 215 * card.scaleFactor
                height: 176 * card.scaleFactor
                radius: 10 * card.scaleFactor
                color: !channel.active ? card.theme.disabled_bg
                    : channel.isLeft ? card.theme.channel_warm : card.theme.channel_cool
                border.color: !channel.active ? card.theme.border : "transparent"
                gradient: Gradient {
                    GradientStop {
                        position: 0
                        color: !channel.active ? card.theme.disabled_bg
                            : channel.isLeft ? "#FFF9EB" : "#EEF6FF"
                    }
                    GradientStop {
                        position: 1
                        color: !channel.active ? card.theme.disabled_bg
                            : channel.isLeft ? card.theme.channel_warm : card.theme.channel_cool
                    }
                }
            }
            Rectangle {
                x: channel.isLeft ? 215 * card.scaleFactor : 0
                width: 5 * card.scaleFactor
                height: card.height
                color: card.theme.surface
            }
            Rectangle {
                x: (channel.isLeft ? 12 : 124) * card.scaleFactor
                y: 12 * card.scaleFactor
                width: 84 * card.scaleFactor
                height: 40 * card.scaleFactor
                radius: 11 * card.scaleFactor
                gradient: Gradient {
                    GradientStop { position: 0; color: "#252525" }
                    GradientStop { position: 1; color: "#0A0A0A" }
                }
                border.color: "#343434"
                Rectangle {
                    x: 9 * card.scaleFactor
                    anchors.verticalCenter: parent.verticalCenter
                    width: 4 * card.scaleFactor
                    height: 4 * card.scaleFactor
                    radius: width / 2
                    color: "#FF3E3E"
                }
                Item {
                    anchors.fill: parent
                    clip: true
                    Repeater {
                        model: ["OFF", "DUT", "Driver"]
                        delegate: Text {
                            required property int index
                            required property string modelData
                            readonly property real distance: Math.abs(index - channel.reelPosition)
                            x: 8 * card.scaleFactor
                            y: parent.height / 2
                                + (index - channel.reelPosition) * (parent.height / 3)
                                - parent.height / 6
                            width: parent.width - 16 * card.scaleFactor
                            height: parent.height / 3
                            text: modelData
                            color: distance < 0.5 ? "#FFFFFF" : "#7A7A7A"
                            font.pixelSize: (distance < 0.5 ? 12 : 8) * card.scaleFactor
                            font.bold: distance < 0.5
                            horizontalAlignment: Text.AlignHCenter
                            verticalAlignment: Text.AlignVCenter
                            opacity: Math.max(0.4, 1 - distance * 0.3)
                        }
                    }
                }
                Button {
                    objectName: card.supply + "_" + channel.modelData + "_role"
                    property string currentValue: channel.settings.mode
                    anchors.fill: parent
                    Accessible.name: channel.modelData + " 供电角色 " + card.modeLabel(channel.settings.mode)
                    enabled: card.form.state.editable && (card.device.bound || channel.active)
                    background: Rectangle { color: "transparent" }
                    onClicked: {
                        const modes = card.form.state.driver ? ["off", "dut", "driver"] : ["off", "dut"];
                        const index = modes.indexOf(channel.settings.mode);
                        card.form.role(card.supply, channel.modelData, modes[(index + 1) % modes.length]);
                    }
                    Keys.onPressed: event => {
                        if (event.key === Qt.Key_Home) {
                            card.form.role(card.supply, channel.modelData, "off");
                            event.accepted = true;
                        }
                    }
                }
            }
            Button {
                objectName: card.supply + "_" + channel.modelData + "_calibration"
                x: (channel.isLeft ? 104 : 80) * card.scaleFactor
                y: 21 * card.scaleFactor
                width: 36 * card.scaleFactor
                height: 22 * card.scaleFactor
                text: "Cal."
                font.family: "Consolas"
                font.pixelSize: 8.5 * card.scaleFactor
                font.bold: true
                enabled: card.form.state.editable && channel.active
                background: Rectangle {
                    radius: 11 * card.scaleFactor
                    color: channel.settings.calibration ? (channel.isLeft ? card.theme.warning : card.theme.primary) : card.theme.surface
                    border.color: channel.settings.calibration ? "transparent" : card.theme.border_strong
                    Behavior on color {
                        enabled: card.motionEnabled
                        ColorAnimation { duration: 240; easing.type: Easing.OutCubic }
                    }
                }
                scale: channel.settings.calibration ? 1.04 : 1
                Behavior on scale {
                    enabled: card.motionEnabled
                    NumberAnimation { duration: 240; easing.type: Easing.OutCubic }
                }
                contentItem: Text {
                    text: "Cal."
                    font.family: "Consolas"
                    font.pixelSize: 8.5 * card.scaleFactor
                    font.bold: true
                    color: channel.settings.calibration ? card.theme.surface : card.theme.text_secondary
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                }
                onClicked: card.form.toggle(card.supply, channel.modelData, "calibration", !channel.settings.calibration)
                ToolTip.visible: hovered
                ToolTip.text: channel.modelData + " 效率计算通道"
            }

            Repeater {
                model: ["voltage", "current"]
                delegate: Item {
                    id: valueCell
                    required property string modelData
                    required property int index
                    readonly property real cellX: 14 + index * 105
                    x: cellX * card.scaleFactor
                    y: 72 * card.scaleFactor
                    width: 91 * card.scaleFactor
                    height: 34 * card.scaleFactor
                    Text {
                        x: 0
                        width: 24 * card.scaleFactor
                        height: parent.height
                        text: valueCell.modelData === "voltage" ? "VS" : "IS"
                        color: card.theme.text
                        font.family: "Consolas"
                        font.pixelSize: 10 * card.scaleFactor
                        font.bold: true
                        verticalAlignment: Text.AlignVCenter
                    }
                    TextField {
                        objectName: card.supply + "_" + channel.modelData + "_" + valueCell.modelData + "Input"
                        x: 28 * card.scaleFactor
                        y: 2 * card.scaleFactor
                        width: 63 * card.scaleFactor
                        height: 30 * card.scaleFactor
                        text: channel.settings[valueCell.modelData] ?? "0"
                        enabled: card.form.state.editable && channel.active
                        selectByMouse: true
                        horizontalAlignment: TextInput.AlignHCenter
                        font.family: "Consolas"
                        font.pixelSize: 11 * card.scaleFactor
                        onTextEdited: card.form.edit(card.supply, channel.modelData, valueCell.modelData, text)
                        background: Rectangle {
                            radius: 4 * card.scaleFactor
                            color: parent.enabled ? card.theme.surface : card.theme.disabled_bg
                            border.color: channel.settings[valueCell.modelData + "Invalid"] ? card.theme.danger
                                : parent.activeFocus ? card.theme.primary : card.theme.border_strong
                        }
                    }
                }
            }

            Repeater {
                model: ["voltage", "current"]
                delegate: CheckBox {
                    id: protection
                    required property string modelData
                    required property int index
                    objectName: card.supply + "_" + channel.modelData + "_" + modelData + "Protection"
                    x: (14 + index * 105) * card.scaleFactor
                    y: 104 * card.scaleFactor
                    width: 98 * card.scaleFactor
                    height: 27 * card.scaleFactor
                    text: "10%保护"
                    font.pixelSize: 8.5 * card.scaleFactor
                    checked: channel.settings[modelData + "Protection"]
                    enabled: card.form.state.editable && channel.active
                    onToggled: card.form.toggle(card.supply, channel.modelData, modelData, checked)
                    ToolTip.visible: hovered
                    ToolTip.text: channel.modelData + (modelData === "voltage" ? " 电压" : " 电流") + "保护"
                }
            }

            Text {
                x: 14 * card.scaleFactor
                y: 149 * card.scaleFactor
                width: 24 * card.scaleFactor
                height: 28 * card.scaleFactor
                text: "序"
                color: card.theme.text_secondary
                font.pixelSize: 9 * card.scaleFactor
                verticalAlignment: Text.AlignVCenter
            }
            ComboBox {
                objectName: card.supply + "_" + channel.modelData + "_order"
                x: 42 * card.scaleFactor
                y: 149 * card.scaleFactor
                width: 67 * card.scaleFactor
                height: 28 * card.scaleFactor
                model: channel.settings.orders
                currentIndex: channel.settings.order
                enabled: card.form.state.editable && channel.active && count > 0
                font.pixelSize: 9 * card.scaleFactor
                onActivated: index => card.form.order(card.supply, channel.modelData, index)
            }
            Text {
                x: 119 * card.scaleFactor
                y: 149 * card.scaleFactor
                width: 24 * card.scaleFactor
                height: 28 * card.scaleFactor
                text: "间"
                color: card.theme.text_secondary
                font.pixelSize: 9 * card.scaleFactor
                verticalAlignment: Text.AlignVCenter
            }
            TextField {
                objectName: card.supply + "_" + channel.modelData + "_power_on_delayInput"
                x: 147 * card.scaleFactor
                y: 149 * card.scaleFactor
                width: 63 * card.scaleFactor
                height: 28 * card.scaleFactor
                text: channel.settings.power_on_delay ?? "2"
                enabled: card.form.state.editable && channel.active
                selectByMouse: true
                horizontalAlignment: TextInput.AlignHCenter
                font.family: "Consolas"
                font.pixelSize: 9 * card.scaleFactor
                onTextEdited: card.form.edit(card.supply, channel.modelData, "power_on_delay", text)
                background: Rectangle {
                    radius: 4 * card.scaleFactor
                    color: parent.enabled ? card.theme.surface : card.theme.disabled_bg
                    border.color: channel.settings.power_on_delayInvalid ? card.theme.danger
                        : parent.activeFocus ? card.theme.primary : card.theme.border_strong
                }
            }
        }
    }
    Rectangle {
        x: 146 * card.scaleFactor
        y: 8 * card.scaleFactor
        width: 148 * card.scaleFactor
        height: 46 * card.scaleFactor
        radius: 12 * card.scaleFactor
        color: card.theme.surface
        border.color: card.theme.border
        Text {
            anchors.fill: parent
            anchors.margins: 3 * card.scaleFactor
            text: card.device.label || card.supply
            color: card.theme.text
            font.family: "Consolas"
            font.pixelSize: 16 * card.scaleFactor
            font.bold: true
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
    }
}
