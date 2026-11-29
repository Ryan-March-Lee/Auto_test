pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Rectangle {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true
    color: theme.canvas

    readonly property real designWidth: 1120
    readonly property real designHeight: 664
    readonly property real tileWidth: 170
    readonly property real tileHeight: 80
    readonly property real tileGap: 22
    readonly property real gridTop: 150
    readonly property real gridLeft: (designWidth - 3 * tileWidth - 2 * tileGap) / 2
    readonly property real arrowTop: 426
    readonly property real chainY: 530
    readonly property real cardTop: 404
    readonly property real chainLeft: 214
    readonly property real chainRight: 882
    readonly property real amplifierWidth: 88
    readonly property real amplifierHeight: 86
    readonly property real ampGap: (chainRight - chainLeft - 2 * amplifierWidth) / 3
    readonly property real driverX: chainLeft + ampGap
    readonly property real dutX: driverX + amplifierWidth + ampGap
    readonly property real soloDutX: (designWidth - amplifierWidth) / 2
    readonly property real sceneScale: Math.min(
        (width - 24) / designWidth,
        height / designHeight)
    readonly property real sceneWidth: designWidth * Math.max(0.1, sceneScale)
    readonly property real sceneHeight: designHeight * Math.max(0.1, sceneScale)
    property real introProgress: motionEnabled ? 0 : 1

    function instrumentRect(role: string, destination: Item): rect {
        const item = role === "signal_generator" ? signalCard : spectrumCard;
        return item.mapToItem(destination, Qt.rect(0, 0, item.width, item.height));
    }

    function cardRect(supply: string, destination: Item): rect {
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

    function dropSupply(supply: string, position: point) {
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

    component SupplyCard: Button {
        id: supplyCard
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
        contentItem: Text {
            text: supplyCard.text
            color: supplyCard.highlighted ? root.theme.primary_pressed : root.theme.text
            font.family: "Consolas"
            font.pixelSize: 16
            font.bold: true
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        background: Rectangle {
            radius: 8
            color: supplyCard.highlighted ? root.theme.primary_soft : root.theme.surface
            border.color: supplyCard.highlighted ? root.theme.primary : root.theme.border
            border.width: Math.max(1, root.sceneScale)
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
            enabled: supplyCard.enabled && supplyCard.visible && root.visible
            onGrabChanged: (transition, point) => {
                if (transition === PointerDevice.UngrabExclusive && enabled)
                    root.dropSupply(supplyCard.supply, point.scenePosition);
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
            text: "架位 " + (emptySlot.index + 1)
            visible: emptySlot.supply.length === 0 || root.form.state.selected.length > 0
            enabled: root.form.state.editable
            background: Rectangle { color: "transparent"; border.width: 0 }
            onClicked: root.form.placeSelected(emptySlot.index)
        }
        SupplyCard {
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
            text: "仪器排布"
            Layout.alignment: Qt.AlignHCenter
            font.pixelSize: 28
            font.bold: true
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
                opacity: 0.25 + 0.75 * root.introProgress
                property real s: root.sceneScale

                Item {
                    id: sceneContent
                    width: root.designWidth
                    height: root.designHeight
                    scale: scene.s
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
                        delegate: SupplyCard {
                            required property int index
                            required property string modelData
                            supply: modelData
                            x: (root.designWidth - root.form.tray.length * root.tileWidth
                                - Math.max(0, root.form.tray.length - 1) * root.tileGap) / 2
                                + index * (root.tileWidth + root.tileGap)
                            y: 44
                        }
                    }

                    Repeater {
                        id: slots
                        model: 9
                        delegate: EmptySlot {
                            x: root.gridLeft + (index % 3) * (root.tileWidth + root.tileGap)
                            y: root.gridTop + Math.floor(index / 3) * (root.tileHeight + 12)
                        }
                    }

                    Canvas {
                        id: arrow
                        x: (root.designWidth - 34) / 2
                        y: root.arrowTop
                        width: 34
                        height: 40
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

                    Image {
                        visible: root.form.state.cablePicture !== ""
                        source: root.form.state.cablePicture
                        x: root.chainLeft
                        y: root.chainY - 12
                        width: (root.form.state.driver ? root.driverX : root.soloDutX) - root.chainLeft
                        height: 24
                        fillMode: Image.Stretch
                    }
                    Image {
                        visible: root.form.state.driver && root.form.state.cablePicture !== ""
                        source: root.form.state.cablePicture
                        x: root.driverX + root.amplifierWidth
                        y: root.chainY - 12
                        width: root.dutX - root.driverX - root.amplifierWidth
                        height: 24
                        fillMode: Image.Stretch
                    }
                    Image {
                        visible: root.form.state.cablePicture !== ""
                        source: root.form.state.cablePicture
                        x: root.form.state.driver ? root.dutX + root.amplifierWidth : root.soloDutX + root.amplifierWidth
                        y: root.chainY - 12
                        width: root.chainRight - (root.form.state.driver ? root.dutX + root.amplifierWidth : root.soloDutX + root.amplifierWidth)
                        height: 24
                        fillMode: Image.Stretch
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
                                ctx.beginPath(); ctx.moveTo(1, 1); ctx.lineTo(1, height - 1);
                                ctx.lineTo(width - 1, height / 2); ctx.closePath();
                                ctx.fill(); ctx.stroke();
                            }
                        }
                        Text {
                            anchors.left: parent.left
                            width: parent.width * 0.67
                            height: parent.height
                            text: parent.label
                            color: root.theme.text
                            font.family: "Times New Roman"
                            font.pixelSize: 13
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

                    InstrumentCard {
                        id: signalCard
                        objectName: "rackSignalSource"
                        x: 24
                        y: root.cardTop
                        width: 190
                        height: 252
                        theme: root.theme
                        code: root.form.state.source || "信号源"
                        model: root.form.state.sourceModel
                        role: root.form.state.sourceRole || "信号发生器"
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
                        code: root.form.state.analyzer || "频谱仪"
                        model: root.form.state.analyzerModel
                        role: root.form.state.analyzerRole || "频谱分析仪"
                        address: root.form.state.analyzerAddress
                        picture: root.form.state.spectrumPicture
                        selected: true
                    }
                }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            MeasurementButton {
                objectName: "rackBack"
                theme: root.theme
                text: root.form.state.editable ? "上一步" : "返回欢迎页"
                onClicked: root.form.request("back")
            }
            Item { Layout.fillWidth: true }
            Label {
                text: root.form.state.placed + " / " + root.form.state.total + " 台电源已排布"
                color: root.theme.text_secondary
            }
            MeasurementButton {
                theme: root.theme
                text: "退回托盘"
                visible: root.form.state.editable
                enabled: root.form.state.selected.length > 0
                    && root.form.state.slots.indexOf(root.form.state.selected) >= 0
                onClicked: root.form.placeSelected(-1)
            }
            MeasurementButton {
                objectName: "rackNext"
                theme: root.theme
                text: "下一步"
                enabled: !root.form.state.editable || root.form.state.ready
                highlighted: true
                onClicked: root.form.request("next")
            }
        }
    }

    NumberAnimation {
        id: intro
        target: root
        property: "introProgress"
        from: 0
        to: 1
        duration: 700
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
        function onChanged() {
            arrow.requestPaint();
        }
    }
}
