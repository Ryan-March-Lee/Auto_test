pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

// 电源通道卡片：共享的电源配置卡片视图。
//
// 卡片 ``theme.powerCardWidth`` × ``theme.powerCardHeight``（440×186）、圆角 12；
// 左右各半张（220 宽），通道色块内缩 ``theme.powerPanelInset``（5）、中央留
// ``theme.powerPanelGap``（10）白缝、圆角 10；色块顶部一条 2px 强调线
// （左通道琥珀、右通道蓝），贴缝一侧 8px 内阴影。
//
// 每半张自上而下：角色滚筒 84×40（贴本通道外侧上角、内缩 12）与 ``Cal.`` 36×22
// （贴向卡面中央、间距 8）；工作值行（``VS`` / ``IS`` + 63×30 数值框，行首 14、
// 行高 34、格宽 91、格距 10）；保护勾选行（14px 方块 + 「10%保护」，紧贴工作值行）；
// 顺序 / 间隔行（``theme.powerSettingTop``，控件 63×28）。
//
// 顶部正中是 148×46 的设备码铭牌，压住左右两半的分界线。所有尺寸都来自
// ``theme.power*``（数值来源是 ``power_card_model`` 与 ``power_card_paint``
// 的布局常量），QML 里不写第二套数字。
Item {
    id: card
    required property var theme
    required property var form
    required property string supply
    required property var device
    property real scaleFactor: 1
    property bool motionEnabled: true

    readonly property real cardWidth: card.theme.powerCardWidth
    readonly property real cardHeight: card.theme.powerCardHeight
    readonly property real halfWidth: card.theme.powerHalfWidth
    width: card.cardWidth * card.scaleFactor
    height: card.cardHeight * card.scaleFactor
    HoverHandler {
        id: identityHover
    }
    ToolTip.visible: identityHover.hovered
        && String(card.device.identity ?? "").length > 0
    ToolTip.delay: 400
    ToolTip.text: card.device.identity ?? ""

    function modeLabel(mode) {
        if (mode === "dut") return "DUT";
        if (mode === "driver") return "Driver";
        return "OFF";
    }

    //: 数值框显示两位小数（Widgets 画的是 ``f"{value:.2f}"``）；表单传的是字符串。
    function fixed2(value) {
        const number = Number(value);
        return isFinite(number) ? number.toFixed(2) : String(value ?? "");
    }

    // ---- 卡片本体与投影 -------------------------------------------------------
    Rectangle {
        anchors.fill: parent
        anchors.margins: -2 * card.scaleFactor
        y: 3 * card.scaleFactor
        radius: (card.theme.powerCardRadius + 2) * card.scaleFactor
        color: "#0F172A"
        opacity: 0.12
    }
    Rectangle {
        anchors.fill: parent
        radius: card.theme.powerCardRadius * card.scaleFactor
        color: card.theme.surface
        border.width: Math.max(1, card.scaleFactor)
        border.color: card.theme.border
    }

    Repeater {
        model: ["CH1", "CH2"]
        delegate: Item {
            id: channel
            required property string modelData
            readonly property bool isLeft: modelData === "CH1"
            readonly property var settings: card.device.channels[modelData]
            readonly property bool active: settings.enabled
            //: 连续档位：0=OFF、1=DUT、2=Driver；换档时 700ms 向上滚动（与 Widgets
            //: 的 ``_reel_animations`` 同一条时长）。程序化回填与计划同步直接落位。
            property string mode: settings.mode
            property real reelPosition: 0
            property int reelTarget: 0
            property bool animateNext: false
            property bool calibrationMarked: settings.calibration
            property real calibrationProgress: 0
            readonly property bool selectorHovered: roleButton.hovered
            readonly property bool selectorPressed: roleButton.down
            readonly property bool strikeDriver: !card.form.state.driver

            function modeIndex(value) {
                return value === "dut" ? 1 : value === "driver" ? 2 : 0;
            }
            function mixColor(start, end, amount) {
                const ratio = Math.max(0, Math.min(1, amount));
                return Qt.rgba(
                    start.r + (end.r - start.r) * ratio,
                    start.g + (end.g - start.g) * ratio,
                    start.b + (end.b - start.b) * ratio,
                    start.a + (end.a - start.a) * ratio);
            }
            function startReel(target) {
                const count = 3;
                const current = channel.reelPosition;
                const at = current % count;
                const delta = ((target - at) % count + count) % count;
                channel.reelTarget = target;
                if (delta < 1e-6) {
                    reelAnimation.stop();
                    channel.reelPosition = target;
                    return;
                }
                reelAnimation.stop();
                reelAnimation.from = current;
                reelAnimation.to = current + delta;
                reelAnimation.start();
            }
            onModeChanged: {
                const target = channel.modeIndex(channel.mode);
                if (channel.animateNext && card.motionEnabled)
                    channel.startReel(target);
                else {
                    reelAnimation.stop();
                    channel.reelPosition = target;
                }
            }
            onCalibrationMarkedChanged: {
                channel.calibrationProgress = channel.calibrationMarked ? 1 : 0;
            }
            Component.onCompleted: {
                channel.reelPosition = channel.modeIndex(channel.mode);
                channel.calibrationProgress = channel.calibrationMarked ? 1 : 0;
            }

            Timer {
                id: animateNextReset
                interval: 0
                repeat: false
                onTriggered: channel.animateNext = false
            }
            NumberAnimation {
                id: reelAnimation
                target: channel
                property: "reelPosition"
                duration: 700
                easing.type: Easing.OutExpo
                onFinished: channel.reelPosition = channel.reelTarget
            }
            Behavior on calibrationProgress {
                enabled: card.motionEnabled && channel.animateNext
                NumberAnimation { duration: 240; easing.type: Easing.OutCubic }
            }

            x: channel.isLeft ? 0 : card.halfWidth * card.scaleFactor
            width: card.halfWidth * card.scaleFactor
            height: card.height

            //: 通道色块：内缩 5、横向让出中央白缝的一半。
            Rectangle {
                id: panel
                x: card.theme.powerPanelInset * card.scaleFactor
                y: card.theme.powerPanelInset * card.scaleFactor
                width: (card.halfWidth - card.theme.powerPanelInset
                        - card.theme.powerPanelGap / 2) * card.scaleFactor
                height: (card.cardHeight - 2 * card.theme.powerPanelInset)
                    * card.scaleFactor
                radius: card.theme.powerPanelRadius * card.scaleFactor
                gradient: Gradient {
                    GradientStop {
                        position: 0
                        color: !channel.active ? card.theme.disabled_bg
                            : channel.isLeft ? "#FFF9EB" : "#EEF6FF"
                    }
                    GradientStop {
                        position: 0.55
                        color: !channel.active ? card.theme.disabled_bg
                            : channel.isLeft ? card.theme.channel_warm
                            : card.theme.channel_cool
                    }
                    GradientStop {
                        position: 1
                        color: !channel.active ? card.theme.disabled_bg
                            : channel.isLeft ? card.theme.channel_warm
                            : card.theme.channel_cool
                    }
                }
                //: 顶部强调线：关闭时降到 border_strong。
                Rectangle {
                    anchors.left: parent.left
                    anchors.right: parent.right
                    height: 2 * card.scaleFactor
                    radius: card.theme.powerPanelRadius * card.scaleFactor
                    color: !channel.active ? card.theme.border_strong
                        : channel.isLeft ? card.theme.warning : card.theme.primary
                }
                //: 贴缝一侧的内阴影：白缝看起来把两块色块切开。
                Rectangle {
                    width: 8 * card.scaleFactor
                    height: parent.height
                    x: channel.isLeft ? parent.width - width : 0
                    gradient: Gradient {
                        orientation: Gradient.Horizontal
                        GradientStop {
                            position: channel.isLeft ? 0 : 1
                            color: Qt.rgba(0, 0, 0, 0)
                        }
                        GradientStop {
                            position: channel.isLeft ? 1 : 0
                            color: Qt.rgba(0, 0, 0, channel.active ? 0.10 : 0.06)
                        }
                    }
                }
            }

            // ---- 角色滚筒：深色槽体 + 竖直滚动的 OFF / DUT / Driver -------------
            Item {
                id: selector
                x: (channel.isLeft ? card.theme.powerSelectorInsetX
                    : card.halfWidth - card.theme.powerSelectorInsetX
                      - card.theme.powerSelectorWidth) * card.scaleFactor
                y: card.theme.powerSelectorTop * card.scaleFactor
                width: card.theme.powerSelectorWidth * card.scaleFactor
                height: card.theme.powerSelectorHeight * card.scaleFactor

                Rectangle {
                    anchors.fill: parent
                    radius: card.theme.powerSelectorRadius * card.scaleFactor
                    border.width: 1.4
                    border.color: channel.selectorHovered
                        ? card.theme.mode_selector_border_hover
                        : card.theme.mode_selector_border
                    gradient: Gradient {
                        GradientStop { position: 0; color: "#1F1F1F" }
                        GradientStop {
                            position: 0.45
                            color: card.theme.mode_selector_body
                        }
                        GradientStop {
                            position: 1
                            color: card.theme.mode_selector_body_bottom
                        }
                    }
                }
                //: 上下边缘的暗角：档位进出槽体时逐渐没入黑暗。
                Rectangle {
                    anchors.fill: parent
                    radius: card.theme.powerSelectorRadius * card.scaleFactor
                    gradient: Gradient {
                        GradientStop { position: 0; color: Qt.rgba(0, 0, 0, 0.84) }
                        GradientStop { position: 0.18; color: Qt.rgba(0, 0, 0, 0) }
                        GradientStop { position: 0.82; color: Qt.rgba(0, 0, 0, 0) }
                        GradientStop { position: 1; color: Qt.rgba(0, 0, 0, 0.84) }
                    }
                }
                //: 红色指示点：与 Widgets 的 ``mode_selector_accent`` 同一颜色。
                Rectangle {
                    x: 9 * card.scaleFactor
                    anchors.verticalCenter: parent.verticalCenter
                    width: 4 * card.scaleFactor
                    height: 4 * card.scaleFactor
                    radius: width / 2
                    color: card.theme.mode_selector_accent
                }
                Item {
                    id: labelLayer
                    anchors.fill: parent
                    y: channel.selectorPressed ? 0.8 * card.scaleFactor : 0
                    clip: true
                    Repeater {
                        model: 7
                        delegate: Text {
                            id: reelLabel
                            required property int index
                            readonly property int step: index - 2
                            readonly property real offset: step - channel.reelPosition
                            readonly property real distance: Math.abs(offset)
                            readonly property real emphasis:
                                Math.max(0, 1 - distance)
                            readonly property bool current: emphasis > 0.55
                            readonly property string label:
                                ["OFF", "DUT", "Driver"][((step % 3) + 3) % 3]
                            readonly property bool strike:
                                label === "Driver" && channel.strikeDriver
                            visible: distance <= 2.25
                            x: (parent.width - width) / 2 + 1 * card.scaleFactor
                            y: parent.height / 2 + offset * (parent.height / 3)
                                - parent.height / 6
                            width: parent.width - 22 * card.scaleFactor
                            height: parent.height / 3
                            text: label
                            color: current ? card.theme.mode_selector_text
                                : card.theme.mode_selector_text_idle
                            //: 当前档 9pt 黑体、邻档 6pt 半粗（Widgets 的
                            //: ``_selector_label_font`` 用的是磅值，不是像素）。
                            font.family: card.theme.font_stack
                            font.pointSize: (current ? 9 : 6) * card.scaleFactor
                            font.weight: current ? Font.Black : Font.DemiBold
                            font.letterSpacing: -0.2 * card.scaleFactor
                            horizontalAlignment: Text.AlignHCenter
                            verticalAlignment: Text.AlignVCenter
                            opacity: (0.10 + 0.90 * Math.pow(emphasis, 1.45))
                                * (strike ? 0.28 : 1)
                            transform: Scale {
                                origin.x: reelLabel.width / 2
                                origin.y: reelLabel.height / 2
                                xScale: 1 - 0.08 * Math.min(reelLabel.distance, 2)
                                yScale: 1 - 0.20 * Math.min(reelLabel.distance, 2)
                            }
                            Rectangle {
                                visible: reelLabel.strike
                                anchors.verticalCenter: parent.verticalCenter
                                x: parent.width * 0.14
                                width: parent.width * 0.72
                                height: Math.max(1, card.scaleFactor)
                                color: card.theme.mode_selector_text_idle
                                opacity: 0.75
                            }
                        }
                    }
                }
                Button {
                    id: roleButton
                    objectName: card.supply + "_" + channel.modelData + "_role"
                    property string currentValue: channel.settings.mode
                    readonly property real reelPosition: channel.reelPosition
                    readonly property string reelMode: channel.mode
                    anchors.fill: parent
                    Accessible.name: channel.modelData + " 供电角色 "
                        + card.modeLabel(channel.settings.mode)
                    enabled: card.form.state.editable
                        && (card.device.bound || channel.active)
                    background: Rectangle { color: "transparent" }
                    onClicked: {
                        const modes = card.form.state.driver
                            ? ["off", "dut", "driver"] : ["off", "dut"];
                        const index = modes.indexOf(channel.settings.mode);
                        channel.animateNext = true;
                        animateNextReset.restart();
                        card.form.role(card.supply, channel.modelData,
                            modes[(index + 1) % modes.length]);
                    }
                    Keys.onPressed: event => {
                        if (event.key === Qt.Key_Home) {
                            channel.animateNext = true;
                            animateNextReset.restart();
                            card.form.role(card.supply, channel.modelData, "off");
                            event.accepted = true;
                        }
                    }
                }
            }

            // ---- Cal. 效率计算标记：白底细边小开关，标记后填色并发光 -------------
            Button {
                id: calibration
                objectName: card.supply + "_" + channel.modelData + "_calibration"
                readonly property real calibrationValue: channel.calibrationProgress
                readonly property color accent: channel.isLeft
                    ? card.theme.warning : card.theme.primary
                //: ``mixColor`` 按分量混合，两个端点必须是 ``color`` 值；写字面串
                //: ``"#FFFFFF"`` 时取不到分量，``Qt.rgba`` 会得到透明黑。
                readonly property color pureWhite: Qt.rgba(1, 1, 1, 1)
                readonly property color idleFill: channel.active
                    ? card.theme.surface : card.theme.surface_alt
                readonly property color activeFill: channel.active
                    ? accent : card.theme.border_strong
                readonly property color hoverFill:
                    channel.mixColor(idleFill, accent, 0.12)
                readonly property color idleText: (calibration.hovered && channel.active)
                    ? accent
                    : channel.active ? card.theme.text_muted
                    : card.theme.disabled_text
                readonly property color activeText: channel.active
                    ? "#FFFFFF" : card.theme.surface
                readonly property color idleBorder:
                    (calibration.hovered && channel.active)
                    ? accent : card.theme.border_strong
                readonly property color activeBorder:
                    channel.mixColor(accent, calibration.pureWhite, 0.28)
                readonly property color fill:
                    calibration.down && calibrationValue < 0.5
                    ? hoverFill : idleFill
                readonly property color fillTop: channel.mixColor(
                    fill, Qt.lighter(activeFill, 1.12), calibrationValue)
                readonly property color fillBottom: channel.mixColor(
                    fill, Qt.darker(activeFill, 1.12), calibrationValue)
                readonly property color borderColor: channel.mixColor(
                    idleBorder, activeBorder, calibrationValue)
                readonly property color textColor: channel.mixColor(
                    idleText, activeText, calibrationValue)
                readonly property real borderWidth: 1 + 0.3
                    * (channel.active ? calibrationValue : 0)
                readonly property real pulse: calibrationValue > 0
                    && calibrationValue < 1
                    ? Math.sin(Math.PI * calibrationValue) : 0
                readonly property real motionScale: (1 + 0.05 * pulse)
                    * (calibration.down ? 0.97 : 1)
                x: (channel.isLeft
                    ? card.theme.powerSelectorInsetX + card.theme.powerSelectorWidth
                      + card.theme.powerCalibrationGap
                    : card.halfWidth - card.theme.powerSelectorInsetX
                      - card.theme.powerSelectorWidth
                      - card.theme.powerCalibrationGap
                      - card.theme.powerCalibrationWidth) * card.scaleFactor
                y: (card.theme.powerSelectorTop
                    + (card.theme.powerSelectorHeight
                       - card.theme.powerCalibrationHeight) / 2) * card.scaleFactor
                width: card.theme.powerCalibrationWidth * card.scaleFactor
                height: card.theme.powerCalibrationHeight * card.scaleFactor
                text: "Cal."
                enabled: card.form.state.editable && channel.active
                scale: motionScale
                background: Item {
                    //: 外圈辉光只随标记进度出现，越接近启用越亮。
                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: -1.4 * card.scaleFactor
                        radius: (card.theme.powerCalibrationRadius
                            + 1.4) * card.scaleFactor
                        color: calibration.accent
                        opacity: channel.active ? 0.20 * calibration.calibrationValue : 0
                    }
                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: -2.8 * card.scaleFactor
                        radius: (card.theme.powerCalibrationRadius
                            + 2.8) * card.scaleFactor
                        color: calibration.accent
                        opacity: channel.active ? 0.12 * calibration.calibrationValue : 0
                    }
                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: -4.2 * card.scaleFactor
                        radius: (card.theme.powerCalibrationRadius
                            + 4.2) * card.scaleFactor
                        color: calibration.accent
                        opacity: channel.active ? 0.06 * calibration.calibrationValue : 0
                    }
                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: calibration.borderWidth / 2
                            * card.scaleFactor
                        radius: (card.theme.powerCalibrationRadius
                            - calibration.borderWidth / 2) * card.scaleFactor
                        gradient: Gradient {
                            GradientStop { position: 0; color: calibration.fillTop }
                            GradientStop { position: 1; color: calibration.fillBottom }
                        }
                        border.width: calibration.borderWidth * card.scaleFactor
                        border.color: calibration.borderColor
                    }
                    Rectangle {
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.top: parent.top
                        anchors.margins: 1.2 * card.scaleFactor
                        height: Math.max(1, card.scaleFactor)
                        color: "#FFFFFF"
                        opacity: channel.active
                            ? 0.30 * calibration.calibrationValue : 0
                        visible: calibration.calibrationValue > 0.01
                    }
                }
                contentItem: Text {
                    text: "Cal."
                    font.family: card.theme.font_mono
                    font.pointSize: 8.5 * card.scaleFactor
                    font.bold: true
                    color: calibration.textColor
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                }
                onClicked: {
                    channel.animateNext = true;
                    animateNextReset.restart();
                    card.form.toggle(card.supply, channel.modelData,
                        "calibration", !channel.settings.calibration);
                }
                ToolTip.visible: hovered
                ToolTip.text: channel.modelData + " 效率计算通道"
            }

            // ---- 工作值行：VS / IS 标签 + 数值框 ---------------------------------
            Repeater {
                model: ["voltage", "current"]
                delegate: Item {
                    id: valueCell
                    required property string modelData
                    required property int index
                    readonly property real cellX: card.theme.powerPadding
                        + index * (card.theme.powerCellWidth
                                   + card.theme.powerCellGap)
                    x: valueCell.cellX * card.scaleFactor
                    y: card.theme.powerGridTop * card.scaleFactor
                    width: card.theme.powerCellWidth * card.scaleFactor
                    height: card.theme.powerRowHeight * card.scaleFactor
                    Text {
                        width: card.theme.powerLabelWidth * card.scaleFactor
                        height: parent.height
                        text: valueCell.modelData === "voltage" ? "VS" : "IS"
                        color: channel.active ? card.theme.text
                            : card.theme.disabled_text
                        font.family: card.theme.font_mono
                        font.pointSize: 10 * card.scaleFactor
                        font.bold: true
                        horizontalAlignment: Text.AlignHCenter
                        verticalAlignment: Text.AlignVCenter
                    }
                    TextField {
                        id: valueField
                        objectName: card.supply + "_" + channel.modelData + "_"
                            + valueCell.modelData + "Input"
                        x: (card.theme.powerLabelWidth + card.theme.powerLabelGap)
                            * card.scaleFactor
                        y: (card.theme.powerRowHeight - card.theme.powerBoxHeight)
                            / 2 * card.scaleFactor
                        width: card.theme.powerBoxWidth * card.scaleFactor
                        height: card.theme.powerBoxHeight * card.scaleFactor
                        //: 编辑中按用户输入的原样显示（Widgets 的数值框也是这样，输入到一半的
                        //: “12.”、“-” 不会被重排成两位小数）；失焦后再补成 ``50.00`` 的样式。
                        readonly property bool editing: valueField.activeFocus
                        text: valueField.editing
                            ? String(channel.settings[valueCell.modelData] ?? "")
                            : card.fixed2(channel.settings[valueCell.modelData] ?? "0")
                        enabled: card.form.state.editable && channel.active
                        selectByMouse: true
                        horizontalAlignment: TextInput.AlignHCenter
                        font.family: card.theme.font_mono
                        font.pointSize: 12 * card.scaleFactor
                        font.bold: true
                        onTextEdited: card.form.edit(card.supply, channel.modelData,
                            valueCell.modelData, text)
                        background: Rectangle {
                            radius: 6 * card.scaleFactor
                            color: parent.enabled ? card.theme.surface
                                : card.theme.surface_alt
                            border.width: parent.enabled ? 1.5 : 1
                            border.color: channel.settings[
                                    valueCell.modelData + "Invalid"]
                                ? card.theme.danger
                                : !channel.active ? card.theme.border_strong
                                : parent.activeFocus ? card.theme.primary
                                : channel.isLeft ? card.theme.warning
                                : card.theme.primary
                        }
                    }
                }
            }

            // ---- 保护勾选行：14px 方块 + 「10%保护」 -----------------------------
            Repeater {
                model: ["voltage", "current"]
                delegate: Item {
                    id: protection
                    required property string modelData
                    required property int index
                    readonly property real cellX: card.theme.powerPadding
                        + index * (card.theme.powerCellWidth
                                   + card.theme.powerCellGap)
                    readonly property bool checked:
                        channel.settings[modelData + "Protection"]
                    objectName: card.supply + "_" + channel.modelData + "_"
                        + modelData + "Protection"
                    x: protection.cellX * card.scaleFactor
                    y: (card.theme.powerGridTop + card.theme.powerRowHeight
                        + card.theme.powerProtectionGap) * card.scaleFactor
                    width: card.theme.powerCellWidth * card.scaleFactor
                    height: card.theme.powerProtectionRowHeight * card.scaleFactor
                    MouseArea {
                        id: protectionHit
                        anchors.fill: parent
                        enabled: card.form.state.editable && channel.active
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: card.form.toggle(card.supply, channel.modelData,
                            protection.modelData, !protection.checked)
                    }
                    //: 勾选方块：勾选时填满通道强调色，未勾选只画描边。
                    Rectangle {
                        x: (card.theme.powerLabelWidth
                            - card.theme.powerIndicatorSize) / 2 * card.scaleFactor
                        anchors.verticalCenter: parent.verticalCenter
                        width: card.theme.powerIndicatorSize * card.scaleFactor
                        height: card.theme.powerIndicatorSize * card.scaleFactor
                        radius: 3 * card.scaleFactor
                        color: !protection.checked
                            ? (channel.active ? card.theme.surface
                                              : card.theme.surface_alt)
                            : channel.active
                              ? (channel.isLeft ? card.theme.warning
                                                : card.theme.primary)
                              : card.theme.border_strong
                        border.width: protection.checked ? 0
                            : (channel.active ? 1.5 : 1)
                        border.color: protection.checked
                            ? (channel.active
                               ? (channel.isLeft ? card.theme.warning
                                                 : card.theme.primary)
                               : card.theme.border_strong)
                            : (protectionHit.containsMouse && channel.active
                               ? (channel.isLeft ? card.theme.warning
                                                 : card.theme.primary)
                               : card.theme.border_strong)
                        Canvas {
                            anchors.fill: parent
                            visible: protection.checked
                            onPaint: {
                                const ctx = getContext("2d");
                                ctx.reset();
                                ctx.strokeStyle = "#FFFFFF";
                                ctx.lineWidth = 1.9;
                                ctx.lineCap = "round";
                                ctx.lineJoin = "round";
                                ctx.beginPath();
                                ctx.moveTo(width * 0.26, height * 0.52);
                                ctx.lineTo(width * 0.43, height * 0.70);
                                ctx.lineTo(width * 0.75, height * 0.33);
                                ctx.stroke();
                            }
                        }
                    }
                    Text {
                        anchors.left: parent.left
                        anchors.leftMargin: (card.theme.powerLabelWidth
                            + card.theme.powerLabelGap) * card.scaleFactor
                        anchors.right: parent.right
                        height: parent.height
                        text: "10%保护"
                        color: channel.active ? card.theme.text
                            : card.theme.disabled_text
                        font.family: card.theme.font_stack
                        font.pointSize: 9 * card.scaleFactor
                        font.weight: Font.DemiBold
                        verticalAlignment: Text.AlignVCenter
                    }
                }
            }

            // ---- 顺序 / 间隔行 --------------------------------------------------
            Text {
                id: orderLabel
                x: card.theme.powerPadding * card.scaleFactor
                y: card.theme.powerSettingTop * card.scaleFactor
                width: card.theme.powerLabelWidth * card.scaleFactor
                height: card.theme.powerSettingRowHeight * card.scaleFactor
                text: qsTr("顺序")
                color: channel.active ? card.theme.text : card.theme.disabled_text
                font.family: card.theme.font_stack
                font.pointSize: 9 * card.scaleFactor
                font.weight: Font.DemiBold
                horizontalAlignment: Text.AlignHCenter
                verticalAlignment: Text.AlignVCenter
            }
            ComboBox {
                id: orderCombo
                objectName: card.supply + "_" + channel.modelData + "_order"
                x: (card.theme.powerPadding + card.theme.powerLabelWidth
                    + card.theme.powerLabelGap) * card.scaleFactor
                y: (card.theme.powerSettingTop
                    + (card.theme.powerSettingRowHeight
                       - card.theme.powerSettingBoxHeight) / 2) * card.scaleFactor
                width: card.theme.powerBoxWidth * card.scaleFactor
                height: card.theme.powerSettingBoxHeight * card.scaleFactor
                model: channel.settings.orders
                currentIndex: channel.settings.order
                enabled: card.form.state.editable && channel.active && count > 0
                font.family: card.theme.font_mono
                font.pointSize: 12 * card.scaleFactor
                font.bold: true
                //: 与 Widgets 的 ``_paint_power_setting`` 同一张框：1.5px 通道强调色边、
                //: 白底、6px 圆角、居中的值；不可用时整块降到 surface_alt 与灰字。
                background: Rectangle {
                    radius: 6 * card.scaleFactor
                    color: orderCombo.enabled ? card.theme.surface
                        : card.theme.surface_alt
                    border.width: orderCombo.enabled ? 1.5 : 1
                    border.color: !channel.active ? card.theme.border_strong
                        : orderCombo.activeFocus ? card.theme.primary
                        : channel.isLeft ? card.theme.warning : card.theme.primary
                }
                contentItem: Text {
                    leftPadding: 0
                    rightPadding: 0
                    //: 没有可选档位时 Widgets 显示 ``—``（``_apply_power_setting`` 的占位项）。
                    text: orderCombo.count > 0 ? orderCombo.displayText : "—"
                    font: orderCombo.font
                    color: orderCombo.enabled ? card.theme.text
                        : card.theme.disabled_text
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                    elide: Text.ElideRight
                }
                indicator: Image {
                    x: orderCombo.width - width - 6 * card.scaleFactor
                    y: (orderCombo.height - height) / 2
                    width: 9 * card.scaleFactor
                    height: 9 * card.scaleFactor
                    //: 与 Widgets 的 QSS ``down-arrow`` 同一张图（chevron-down.svg），
                    //: 禁用时换成灰版，字形不会因为字体缺少符号而变成方块。
                    source: orderCombo.enabled
                        ? Qt.resolvedUrl("../assets/chevron-down.svg")
                        : Qt.resolvedUrl("../assets/chevron-down-muted.svg")
                    fillMode: Image.PreserveAspectFit
                }
                onActivated: index => card.form.order(card.supply, channel.modelData,
                    index)
            }
            Text {
                id: delayLabel
                x: (card.theme.powerPadding + card.theme.powerCellWidth
                    + card.theme.powerCellGap) * card.scaleFactor
                y: card.theme.powerSettingTop * card.scaleFactor
                width: card.theme.powerLabelWidth * card.scaleFactor
                height: card.theme.powerSettingRowHeight * card.scaleFactor
                text: qsTr("间隔")
                color: channel.active ? card.theme.text : card.theme.disabled_text
                font.family: card.theme.font_stack
                font.pointSize: 9 * card.scaleFactor
                font.weight: Font.DemiBold
                horizontalAlignment: Text.AlignHCenter
                verticalAlignment: Text.AlignVCenter
            }
            TextField {
                id: delayField
                objectName: card.supply + "_" + channel.modelData
                    + "_power_on_delayInput"
                x: (card.theme.powerPadding + card.theme.powerCellWidth
                    + card.theme.powerCellGap + card.theme.powerLabelWidth
                    + card.theme.powerLabelGap) * card.scaleFactor
                y: (card.theme.powerSettingTop
                    + (card.theme.powerSettingRowHeight
                       - card.theme.powerSettingBoxHeight) / 2) * card.scaleFactor
                width: card.theme.powerBoxWidth * card.scaleFactor
                height: card.theme.powerSettingBoxHeight * card.scaleFactor
                //: 与数值框同样处理：编辑中保留用户输入的原样，失焦后才补两位小数。
                readonly property bool editing: delayField.activeFocus
                text: delayField.editing
                    ? String(channel.settings.power_on_delay ?? "")
                    : card.fixed2(channel.settings.power_on_delay ?? "2")
                enabled: card.form.state.editable && channel.active
                selectByMouse: true
                horizontalAlignment: TextInput.AlignHCenter
                font.family: card.theme.font_mono
                font.pointSize: 12 * card.scaleFactor
                font.bold: true
                onTextEdited: card.form.edit(card.supply, channel.modelData,
                    "power_on_delay", text)
                background: Rectangle {
                    radius: 6 * card.scaleFactor
                    color: parent.enabled ? card.theme.surface
                        : card.theme.surface_alt
                    border.width: parent.enabled ? 1.5 : 1
                    border.color: channel.settings.power_on_delayInvalid
                        ? card.theme.danger
                        : !channel.active ? card.theme.border_strong
                        : parent.activeFocus ? card.theme.primary
                        : channel.isLeft ? card.theme.warning : card.theme.primary
                }
            }
        }
    }

    // ---- 设备码铭牌：顶部正中 148×46，压住左右两半的分界线 --------------------
    Rectangle {
        x: (card.cardWidth - card.theme.powerTitleWidth) / 2 * card.scaleFactor
        y: card.theme.powerTitleTop * card.scaleFactor
        width: card.theme.powerTitleWidth * card.scaleFactor
        height: card.theme.powerTitleHeight * card.scaleFactor
        radius: card.theme.powerCardRadius * card.scaleFactor
        color: card.theme.surface
        border.width: 1
        border.color: card.theme.border
        Text {
            anchors.fill: parent
            anchors.leftMargin: 10 * card.scaleFactor
            anchors.rightMargin: 10 * card.scaleFactor
            text: card.device.label || card.supply
            color: card.theme.text
            font.family: card.theme.font_mono
            font.pointSize: card.theme.fontCode * card.scaleFactor
            font.bold: true
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
    }
}
