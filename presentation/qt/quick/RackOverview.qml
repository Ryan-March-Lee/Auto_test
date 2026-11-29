pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 仪器排布页：与 Widgets 入口 ``rack_overview_page`` 共用同一套设计坐标与时长。
//
// 设计画布 1120×664 等比缩放居中：顶部电源托盘（170×80 卡片、22 间距）、3×3 架位九宫格
// （格位 170×80、横间距 22、纵间距 12）、向下箭头、信号链路（两段功放三角 + 射频线）
// 与左右两张仪器卡片（190×252）。数值全部来自 ``rack_overview_page`` 的常量，因此两个
// 入口的画布比例、卡片位置与入场时长（700ms）一致。
Rectangle {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true
    color: theme.canvas

    //: 与 rack_overview_page 的设计画布常量一致。
    readonly property real designWidth: 1120
    readonly property real designHeight: 664
    readonly property real tileWidth: 170
    readonly property real tileHeight: 80
    readonly property real tileGap: 22
    readonly property real slotVerticalGap: 12
    readonly property real trayTop: 44
    readonly property real gridTop: trayTop + tileHeight + 26
    readonly property real gridLeft: (designWidth - 3 * tileWidth - 2 * tileGap) / 2
    readonly property real arrowWidth: 34
    readonly property real arrowHeight: 40
    readonly property real arrowTop: gridTop + 3 * tileHeight + 2 * slotVerticalGap + 16
    readonly property real cardMargin: 24
    readonly property real cardTop: designHeight - 8 - 252
    readonly property real chainY: cardTop + 252 / 2
    readonly property real chainLeft: cardMargin + 190
    readonly property real chainRight: designWidth - cardMargin - 190
    readonly property real amplifierWidth: 88
    readonly property real amplifierHeight: 86
    readonly property real ampGap: (chainRight - chainLeft - 2 * amplifierWidth) / 3
    readonly property real driverX: chainLeft + ampGap
    readonly property real dutX: driverX + amplifierWidth + ampGap
    readonly property real soloDutX: (designWidth - amplifierWidth) / 2
    //: 画布缩放取“可用区域”的宽高比：宽取页面宽度（去掉左右 24），高取场景宿主的
    //: 实际高度（页面高度里减掉标题行与动作行）。与 Widgets 的 _transform 同一公式，
    //: 场景因此完整落在宿主里，托盘与格位不会被裁到看不见的地方。
    readonly property real sceneScale: Math.max(0.1, Math.min(
        (width - 48) / designWidth,
        Math.max(1, sceneHost.height) / designHeight))
    readonly property real sceneWidth: designWidth * sceneScale
    readonly property real sceneHeight: designHeight * sceneScale
    //: 入场进度：与 rack_overview_page 的 _TRANSITION_MS（700ms）同一时长。
    property real introProgress: motionEnabled ? 0 : 1
    //: 整组上滑的起点（rack_overview_page 的 _GROUP_SLIDE）：入场时整组自下而上滑入。
    readonly property real groupSlide: designHeight - gridTop + 24
    readonly property real slideOffset: (1 - introProgress) * groupSlide

    function instrumentRect(role, destination) {
        const item = role === "signal_generator" ? signalCard : spectrumCard;
        return item.mapToItem(destination, Qt.rect(0, 0, item.width, item.height));
    }

    function cardRect(supply, destination) {
        const trayIndex = root.form.tray.indexOf(supply);
        if (trayIndex >= 0) {
            const trayCard = trayCards.itemAt(trayIndex);
            if (trayCard)
                return trayCard.mapToItem(destination, Qt.rect(0, 0, trayCard.width, trayCard.height));
        }
        const index = root.form.state.slots.indexOf(supply);
        const slot = index < 0 ? null : slots.itemAt(index);
        return slot ? slot.mapToItem(destination, Qt.rect(5 * root.sceneScale,
                                                            5 * root.sceneScale,
                                                            slot.width - 10 * root.sceneScale,
                                                            slot.height - 10 * root.sceneScale))
                    : Qt.rect(root.width / 2 - 66, root.height / 2 - 16, 132, 32);
    }

    function dropSupply(supply, position) {
        const trayPoint = tray.mapFromItem(null, position);
        if (tray.contains(trayPoint)) {
            form.place(supply, -1);
            return;
        }
        for (let i = 0; i < slots.count; ++i) {
            const slot = slots.itemAt(i);
            if (slot && slot.contains(slot.mapFromItem(null, position))) {
                form.place(supply, i);
                return;
            }
        }
    }

    //: 电源托盘卡片 / 架位卡片：170×80、8px 圆角、Consolas 加粗设备码。
    //: 与 rack_overview_page 的 _paint_tile 同一张卡面：白底、1px 冷蓝边、选中转浅主色。
    component SupplyTile: Button {
        id: tile
        required property string supply
        property int slotIndex: -1
        objectName: (slotIndex < 0 ? "tray_" : "slot_") + supply
        width: root.tileWidth
        height: root.tileHeight
        enabled: root.form.state.editable
        highlighted: root.form.state.selected === supply
        text: supply
        padding: 0
        hoverEnabled: true
        font.family: root.theme.font_mono
        font.pointSize: root.theme.fontCode
        contentItem: Text {
            text: tile.text
            color: tile.highlighted ? root.theme.primary_pressed : root.theme.text
            font.family: tile.font.family
            font.pointSize: tile.font.pointSize
            font.bold: true
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        background: Rectangle {
            anchors.fill: parent
            anchors.margins: 5
            radius: root.theme.radiusCard
            color: tile.highlighted ? root.theme.primary_soft : root.theme.surface
            border.width: 1
            border.color: tile.highlighted ? root.theme.primary
                : tile.hovered ? root.theme.border_strong : root.theme.border
        }
        onClicked: {
            const selected = root.form.state.selected;
            if (slotIndex >= 0 && selected && selected !== supply)
                root.form.placeSelected(slotIndex);
            else
                root.form.select(supply);
        }
        DragHandler {
            id: drag
            target: null
            enabled: tile.enabled && tile.visible && root.visible
            onGrabChanged: (transition, point) => {
                if (transition === PointerDevice.UngrabExclusive && enabled)
                    root.dropSupply(tile.supply, point.scenePosition);
            }
        }
        z: drag.active ? 4 : 1
        transform: Translate {
            x: drag.active ? drag.activeTranslation.x : 0
            y: drag.active ? drag.activeTranslation.y : 0
        }
    }

    component EmptySlot: Item {
        id: emptySlot
        required property int index
        readonly property string supply: root.form.state.slots[index] ?? ""
        objectName: "rackSlot" + index
        width: root.tileWidth
        height: root.tileHeight

        Canvas {
            id: slotCanvas
            anchors.fill: parent
            onPaint: {
                const ctx = getContext("2d");
                ctx.reset();
                ctx.setLineDash([5, 4]);
                ctx.lineWidth = 2;
                ctx.strokeStyle = root.form.state.selected.length > 0
                    ? root.theme.primary : root.theme.text;
                ctx.roundedRect(1, 1, width - 2, height - 2, 8, 8);
                ctx.stroke();
            }
            Connections {
                target: root.form
                function onChanged() { slotCanvas.requestPaint(); }
            }
        }
        MeasurementButton {
            anchors.fill: parent
            objectName: "rackSlot" + emptySlot.index
            theme: root.theme
            text: qsTr("架位 ") + (emptySlot.index + 1)
            visible: emptySlot.supply.length === 0 || root.form.state.selected.length > 0
            enabled: root.form.state.editable
            background: Rectangle { color: "transparent"; border.width: 0 }
            onClicked: root.form.placeSelected(emptySlot.index)
        }
        SupplyTile {
            supply: emptySlot.supply
            slotIndex: emptySlot.index
            visible: emptySlot.supply.length > 0
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24
        anchors.rightMargin: 24
        anchors.topMargin: 12
        anchors.bottomMargin: 16
        spacing: 10

        Label {
            text: qsTr("仪器排布")
            Layout.alignment: Qt.AlignHCenter
            font.pointSize: root.theme.fontPageTitle
            font.weight: Font.Bold
            color: root.theme.text
        }
        Item {
            id: sceneHost
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true

            Item {
                id: scene
                width: root.sceneWidth
                height: root.sceneHeight
                x: (sceneHost.width - width) / 2
                y: (sceneHost.height - height) / 2
                //: 入场：整张画布从 0.25 透明度淡入（与 rack_overview_page 的整组入场一致）。
                opacity: 0.25 + 0.75 * root.introProgress

                Item {
                    id: sceneContent
                    width: root.designWidth
                    height: root.designHeight
                    scale: root.sceneScale
                    transformOrigin: Item.TopLeft

                    Item {
                        id: tray
                        objectName: "rackTray"
                        x: 8
                        y: 40
                        width: root.designWidth - 16
                        height: 110
                    }
                    Repeater {
                        id: trayCards
                        model: root.form.tray
                        delegate: SupplyTile {
                            required property int index
                            required property string modelData
                            supply: modelData
                            x: (root.designWidth - root.form.tray.length * root.tileWidth
                                - Math.max(0, root.form.tray.length - 1) * root.tileGap) / 2
                                + index * (root.tileWidth + root.tileGap)
                            y: 44
                            z: 3 + index
                        }
                    }

                    Repeater {
                        id: slots
                        model: 9
                        delegate: EmptySlot {
                            x: root.gridLeft + (index % 3) * (root.tileWidth + root.tileGap)
                            y: root.gridTop + Math.floor(index / 3) * (root.tileHeight
                                + root.slotVerticalGap)
                        }
                    }

                    Canvas {
                        id: arrow
                        x: (root.designWidth - root.arrowWidth) / 2
                        y: root.arrowTop
                        width: root.arrowWidth
                        height: root.arrowHeight
                        onPaint: {
                            const ctx = getContext("2d");
                            ctx.reset();
                            ctx.fillStyle = root.theme.text;
                            ctx.beginPath();
                            ctx.moveTo(12, 0); ctx.lineTo(22, 0); ctx.lineTo(22, 20);
                            ctx.lineTo(34, 20); ctx.lineTo(17, 40); ctx.lineTo(0, 20);
                            ctx.lineTo(12, 20); ctx.closePath(); ctx.fill();
                        }
                    }

                    // ---- 信号链路：三根射频线与两段功放三角 ---------------------
                    Image {
                        visible: root.form.state.cablePicture !== ""
                        source: root.form.state.cablePicture
                        x: root.chainLeft
                        y: root.chainY - 12
                        width: (root.form.state.driver ? root.driverX : root.soloDutX) - root.chainLeft
                        height: 24
                        fillMode: Image.Stretch
                        cache: false
                    }
                    Image {
                        visible: root.form.state.driver && root.form.state.cablePicture !== ""
                        source: root.form.state.cablePicture
                        x: root.driverX + root.amplifierWidth
                        y: root.chainY - 12
                        width: root.dutX - root.driverX - root.amplifierWidth
                        height: 24
                        fillMode: Image.Stretch
                        cache: false
                    }
                    Image {
                        visible: root.form.state.cablePicture !== ""
                        source: root.form.state.cablePicture
                        x: root.form.state.driver ? root.dutX + root.amplifierWidth
                            : root.soloDutX + root.amplifierWidth
                        y: root.chainY - 12
                        width: root.chainRight - (root.form.state.driver ? root.dutX + root.amplifierWidth
                            : root.soloDutX + root.amplifierWidth)
                        height: 24
                        fillMode: Image.Stretch
                        cache: false
                    }

                    component AmplifierShape: Item {
                        required property string label
                        width: root.amplifierWidth
                        height: root.amplifierHeight
                        Canvas {
                            anchors.fill: parent
                            onPaint: {
                                const ctx = getContext("2d");
                                ctx.reset();
                                ctx.lineWidth = 2.4;
                                ctx.strokeStyle = root.theme.text;
                                ctx.fillStyle = root.theme.surface;
                                ctx.beginPath();
                                ctx.moveTo(1, 1);
                                ctx.lineTo(1, height - 1);
                                ctx.lineTo(width - 1, height / 2);
                                ctx.closePath();
                                ctx.fill();
                                ctx.stroke();
                            }
                        }
                        Text {
                            anchors.left: parent.left
                            width: parent.width * 0.67
                            height: parent.height
                            text: parent.label
                            color: root.theme.text
                            //: 与 rack_overview_page 的 _AMP_FONT_FAMILIES / 13pt 一致。
                            font.family: "Times New Roman"
                            font.pointSize: 13
                            font.bold: true
                            horizontalAlignment: Text.AlignHCenter
                            verticalAlignment: Text.AlignVCenter
                        }
                    }
                    AmplifierShape {
                        visible: root.form.state.driver
                        x: root.driverX
                        y: root.chainY - root.amplifierHeight / 2
                        label: "Driver"
                    }
                    AmplifierShape {
                        x: root.form.state.driver ? root.dutX : root.soloDutX
                        y: root.chainY - root.amplifierHeight / 2
                        label: "DUT"
                    }

                    // ---- 左右两张仪器卡片：与设备发现页同一份卡片资产 --------------
                    InstrumentCard {
                        id: signalCard
                        objectName: "rackSignalSource"
                        x: 24
                        y: root.cardTop
                        width: 190
                        height: 252
                        theme: root.theme
                        code: root.form.state.source
                        model: root.form.state.sourceModel
                        role: root.form.state.sourceRole
                        address: root.form.state.sourceAddress
                        picture: root.form.state.signalPicture
                        selected: true
                    }
                    InstrumentCard {
                        id: spectrumCard
                        objectName: "rackSpectrumAnalyzer"
                        x: root.designWidth - 24 - 190
                        y: root.cardTop
                        width: 190
                        height: 252
                        theme: root.theme
                        code: root.form.state.analyzer
                        model: root.form.state.analyzerModel
                        role: root.form.state.analyzerRole
                        address: root.form.state.analyzerAddress
                        picture: root.form.state.spectrumPicture
                        selected: true
                    }
                }
            }
        }

        // ---- 底部动作行 -----------------------------------------------------
        RowLayout {
            Layout.fillWidth: true
            spacing: 10
            MeasurementButton {
                objectName: "rackBack"
                theme: root.theme
                text: root.form.state.editable ? qsTr("上一步") : qsTr("返回欢迎页")
                onClicked: root.form.request("back")
            }
            Item { Layout.fillWidth: true }
            Label {
                text: root.form.state.placed + " / " + root.form.state.total
                    + qsTr(" 台电源已排布")
                color: root.theme.text_secondary
                font.pointSize: root.theme.fontSmall
            }
            MeasurementButton {
                objectName: "rackEmptyTray"
                theme: root.theme
                text: qsTr("退回托盘")
                visible: root.form.state.editable
                enabled: root.form.state.selected.length > 0
                    && root.form.state.slots.indexOf(root.form.state.selected) >= 0
                onClicked: root.form.placeSelected(-1)
            }
            MeasurementButton {
                objectName: "rackNext"
                theme: root.theme
                text: qsTr("下一步")
                enabled: !root.form.state.editable || root.form.state.ready
                highlighted: true
                onClicked: root.form.request("next")
            }
        }
    }

    //: 入场与返回共用一条 700ms / OutCubic 的时间轴（与 rack_overview_page 一致）。
    NumberAnimation {
        id: intro
        target: root
        property: "introProgress"
        from: 0
        to: 1
        duration: root.theme.motionCardIntroMs
        easing.type: Easing.OutCubic
    }
    onVisibleChanged: {
        if (visible && motionEnabled) {
            intro.stop();
            introProgress = 0;
            intro.start();
        } else if (!motionEnabled) {
            intro.stop();
            introProgress = 1;
        }
    }
    Component.onCompleted: {
        if (!motionEnabled)
            introProgress = 1;
        else
            intro.start();
    }
    Connections {
        target: root.form
        function onChanged() { arrow.requestPaint(); }
    }
}
