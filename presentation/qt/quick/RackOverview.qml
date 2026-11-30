pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 仪器排布页：与 Widgets 入口 ``rack_overview_page`` 共用同一套设计坐标与时长。
//
// 设计画布 ``theme.rackDesignWidth`` × ``theme.rackDesignHeight``（1120×664）等比缩放居中：
// 顶部电源托盘（170×80 卡片、22 间距）、3×3 架位九宫格（格位 170×80、横间距 22、
// 纵间距 12）、向下箭头、信号链路（两段功放三角 + 射频线图片）与左右两张仪器卡片
// （190×252）。数值全部来自 ``theme.rack*``（即 ``rack_overview_page`` 的常量），
// 因此两个入口的画布比例、卡片位置与入场时长（700ms）一致。
//
// 画布所在的格子就是 Widgets 的 ``rackOverviewBoardSlot``：标题行 37、间距 10、
// 动作行 32，所以缩放比例与 Widgets 的 ``_transform`` 逐像素相同。
Rectangle {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true
    color: theme.canvas

    //: 页面版心与 Widgets 的列布局一致：居中的 1180 宽内容列 + 左右 24、上 12、下 16、
    //: 行距 10（``rack_overview_page.build_ui`` 与 ``PAGE_CONTENT_MAX_WIDTH``）。
    readonly property int contentMarginLeft: 24
    readonly property int contentMarginTop: 12
    readonly property int contentMarginBottom: 16
    readonly property int contentSpacing: 10
    //: 标题行高度取页面标题字号那一行高：Widgets 的 ``rackOverviewHeader`` 正是
    //: ``QLabel[role=pageTitle]`` 的 sizeHint（字体一行高），画布格子的顶边与那一行下沿对齐。
    readonly property real headerHeight: root.theme.pageTitleLineHeight
    readonly property int actionsHeight: 32
    readonly property real contentWidth: Math.min(root.theme.contentWidth, width)
    readonly property real contentLeft: (width - root.contentWidth) / 2
    //: 设计画布所在格子的位置：版心中线 + 标题行 + 行距（与 Widgets 的
    //: ``rackOverviewBoardSlot`` 同位置）。
    readonly property int boardTop: root.contentMarginTop + root.headerHeight
        + root.contentSpacing
    readonly property int boardHeight: height - root.boardTop
        - root.actionsHeight - root.contentSpacing - root.contentMarginBottom
    readonly property real boardLeft: root.contentLeft + root.contentMarginLeft
    readonly property real boardWidth: root.contentWidth - 2 * root.contentMarginLeft
    //: Widgets 的画布铺满整列内容（含左右 24 边距），设计画布在其中等比居中。
    readonly property real sceneScale: Math.max(0.1, Math.min(
        root.boardWidth / root.theme.rackDesignWidth,
        Math.max(1, root.boardHeight) / root.theme.rackDesignHeight))
    readonly property real sceneWidth: root.theme.rackDesignWidth * root.sceneScale
    readonly property real sceneHeight: root.theme.rackDesignHeight * root.sceneScale
    readonly property real sceneLeft: root.boardLeft + (root.boardWidth - root.sceneWidth) / 2
    readonly property real sceneTop: root.boardTop
        + (root.boardHeight - root.sceneHeight) / 2
    //: 入场进度：与 rack_overview_page 的 _TRANSITION_MS（700ms）同一时长。
    property real introProgress: motionEnabled ? 0 : 1
    //: 拖动的电源：拖到哪儿就跟到哪儿，松手时落进格位或退回托盘。
    property string dragging: ""
    property real dragX: 0
    property real dragY: 0

    //: 设计坐标 → 页面静止坐标（不含入场上滑）。Widgets 的过渡读的是卡片静止位置，
    //: 所以这里按画布公式直接算，再映射到目标 item。
    function restingRect(x, y, width, height, destination) {
        const scale = root.sceneScale;
        const point = root.mapToItem(destination, Qt.point(
            root.sceneLeft + x * scale, root.sceneTop + y * scale));
        return Qt.rect(point.x, point.y, width * scale, height * scale);
    }

    function instrumentRect(role, destination) {
        const margin = root.theme.rackCardMargin;
        const x = role === "signal_generator" ? margin
            : root.theme.rackDesignWidth - margin - root.theme.cardWidth;
        return root.restingRect(x, root.theme.rackCardTop,
                                root.theme.cardWidth, root.theme.cardHeight,
                                destination);
    }

    function cardRect(supply, destination) {
        const index = root.form.state.slots.indexOf(supply);
        if (index >= 0) {
            const rect = root.slotRect(index);
            return root.restingRect(rect.x, rect.y,
                                    root.theme.rackTileWidth, root.theme.rackTileHeight,
                                    destination);
        }
        const layout = root.trayLayout();
        for (let i = 0; i < layout.length; ++i) {
            const entry = layout[i];
            if (entry.supply === supply)
                return root.restingRect(entry.x, entry.y,
                                        root.theme.rackTileWidth, root.theme.rackTileHeight,
                                        destination);
        }
        return root.restingRect(0, root.theme.rackTrayTop,
                                root.theme.rackTileWidth, root.theme.rackTileHeight,
                                destination);
    }

    function dropSupply(supply, design) {
        const tileW = root.theme.rackTileWidth;
        const tileH = root.theme.rackTileHeight;
        for (let i = 0; i < root.theme.rackSlotCount; ++i) {
            const rect = root.slotRect(i);
            if (design.x >= rect.x && design.x <= rect.x + tileW
                    && design.y >= rect.y && design.y <= rect.y + tileH) {
                root.form.place(supply, i);
                return;
            }
        }
        const bandTop = root.theme.rackTrayTop - 4;
        if (design.x >= 8 && design.x <= root.theme.rackDesignWidth - 8
                && design.y >= bandTop
                && design.y <= bandTop + (root.theme.rackGridTop - bandTop)) {
            root.form.place(supply, -1);
        }
    }

    function slotRect(index) {
        const column = index % root.theme.rackSlotColumns;
        const row = Math.floor(index / root.theme.rackSlotColumns);
        return {
            x: root.theme.rackGridLeft
                + column * (root.theme.rackTileWidth + root.theme.rackTileGap),
            y: root.theme.rackGridTop
                + row * (root.theme.rackTileHeight + root.theme.rackSlotVerticalGap)
        };
    }

    function trayLayout() {
        const tray = root.form.tray;
        if (!tray || tray.length === 0)
            return [];
        const total = tray.length * root.theme.rackTileWidth
            + (tray.length - 1) * root.theme.rackTileGap;
        const left = (root.theme.rackDesignWidth - total) / 2;
        const positions = [];
        for (let i = 0; i < tray.length; ++i) {
            positions.push({
                supply: tray[i],
                x: left + i * (root.theme.rackTileWidth + root.theme.rackTileGap),
                y: root.theme.rackTrayTop
            });
        }
        return positions;
    }

    //: 电源在画布上的设计坐标：格位优先，其次托盘；两处都没有时为空。
    function tileRect(supply) {
        const index = root.form.state.slots.indexOf(supply);
        if (index >= 0) {
            const rect = root.slotRect(index);
            return { x: rect.x, y: rect.y };
        }
        const layout = root.trayLayout();
        for (let i = 0; i < layout.length; ++i) {
            if (layout[i].supply === supply)
                return { x: layout[i].x, y: layout[i].y };
        }
        return null;
    }

    // ---- 电源卡片：托盘与格位共用同一张卡面（白底、1px 边、等宽设备码） ----------
    component SupplyTile: Rectangle {
        id: tile
        required property string supply
        property int slotIndex: -1
        property bool highlighted: false
        property bool dragging: false
        objectName: (slotIndex < 0 ? "tray_" : "slot_") + supply
        width: root.theme.rackTileWidth
        height: root.theme.rackTileHeight
        radius: root.theme.radiusCard
        color: tile.highlighted ? root.theme.primary_soft : root.theme.surface
        border.width: 1
        border.color: tile.highlighted ? root.theme.primary : root.theme.border
        z: tile.dragging ? 4 : 1
        //: 只读快照里卡片整块不可用（Widgets 的 ``setEnabled(False)``），
        //: 集成用例据此检查 ``slot_<设备码>`` 的可用状态。
        enabled: root.form.state.editable

        Text {
            anchors.fill: parent
            anchors.leftMargin: 10
            anchors.rightMargin: 10
            text: tile.supply
            color: root.theme.text
            font.family: root.theme.font_mono
            font.pointSize: root.theme.fontCode
            font.bold: true
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        MouseArea {
            anchors.fill: parent
            enabled: root.form.state.editable
            cursorShape: Qt.PointingHandCursor
            property var design: null
            onPressed: mouse => {
                design = tile.mapToItem(sceneContent, mouse.x, mouse.y);
                tile.dragging = true;
                root.dragging = tile.supply;
                root.dragX = design.x;
                root.dragY = design.y;
            }
            onPositionChanged: mouse => {
                if (!root.dragging) return;
                design = tile.mapToItem(sceneContent, mouse.x, mouse.y);
                root.dragX = design.x;
                root.dragY = design.y;
            }
            onReleased: mouse => {
                tile.dragging = false;
                root.dragging = "";
                root.dropSupply(tile.supply,
                    tile.mapToItem(sceneContent, mouse.x, mouse.y));
            }
            onCanceled: {
                tile.dragging = false;
                root.dragging = "";
            }
            onClicked: {
                if (tile.slotIndex >= 0 && root.form.state.selected.length > 0
                        && root.form.state.selected !== tile.supply)
                    root.form.placeSelected(tile.slotIndex);
                else
                    root.form.select(tile.supply);
            }
        }
    }

    // ---- 标题行（与 Widgets 的 rackOverviewHeader 同高，入场结束后淡入） ----------
    Label {
        objectName: "rackTitle"
        x: (root.width - width) / 2
        y: root.contentMarginTop
        height: root.headerHeight
        text: qsTr("仪器排布")
        font.pointSize: root.theme.fontPageTitle
        font.weight: Font.Bold
        color: root.theme.text
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        opacity: root.introProgress
    }

    // ---- 画布：设计坐标先等比缩放，再居中到画布格子里 -------------------------
    Item {
        id: scene
        objectName: "rackBoard"
        x: root.sceneLeft
        y: root.sceneTop
        width: root.sceneWidth
        height: root.sceneHeight
        //: 入场只淡入，不整体位移：Widgets 的“整组上滑”是画布里的一次绘制偏移，
        //: 卡片控件本身仍在静止位置（过渡动画读的正是这个静止矩形）。QML 的卡片是
        //: 真实 item，位移会连带改变它们的矩形，因此这里保持静止、只做透明度。
        opacity: 0.25 + 0.75 * root.introProgress

        Item {
            id: sceneContent
            width: root.theme.rackDesignWidth
            height: root.theme.rackDesignHeight
            scale: root.sceneScale
            transformOrigin: Item.TopLeft

            // ---- 托盘：一条淡色带 + 虚线框（Widgets 的 ``_tray_band``） ----------
            Rectangle {
                id: tray
                objectName: "rackTray"
                x: 8
                y: root.theme.rackTrayTop - 4
                width: root.theme.rackDesignWidth - 16
                height: root.theme.rackGridTop - root.theme.rackTrayTop
                radius: root.theme.radiusCard
                color: "transparent"
                border.width: root.dragging.length > 0 ? 2 : 0
                border.color: root.theme.primary
            }

            // ---- 3×3 格位：虚线圆角框（Widgets 的 ``_paint_empty_slot``） --------
            Repeater {
                id: slots
                model: root.theme.rackSlotCount
                delegate: Item {
                    id: slotItem
                    required property int index
                    readonly property string supply:
                        root.form.state.slots[index] ?? ""
                    readonly property var rect: root.slotRect(slotItem.index)
                    objectName: "rackSlot" + slotItem.index
                    x: slotItem.rect.x
                    y: slotItem.rect.y
                    width: root.theme.rackTileWidth
                    height: root.theme.rackTileHeight

                    Canvas {
                        id: slotCanvas
                        anchors.fill: parent
                        onPaint: {
                            const ctx = getContext("2d");
                            ctx.reset();
                            if (slotItem.supply.length > 0)
                                return;
                            if (root.form.state.selected.length > 0) {
                                ctx.fillStyle = root.theme.primary_soft;
                                ctx.strokeStyle = root.theme.primary;
                            } else {
                                ctx.strokeStyle = root.theme.text;
                            }
                            ctx.lineWidth = 2;
                            if (root.form.state.selected.length === 0)
                                ctx.setLineDash([5, 4]);
                            ctx.beginPath();
                            ctx.roundedRect(1, 1, width - 2, height - 2,
                                            root.theme.radiusCard,
                                            root.theme.radiusCard);
                            if (root.form.state.selected.length > 0)
                                ctx.fill();
                            ctx.stroke();
                        }
                        Connections {
                            target: root.form
                            function onChanged() { slotCanvas.requestPaint(); }
                        }
                    }
                    //: 空位上的“架位 N”字样：与 Widgets 的格位提示同一位置。
                    Text {
                        anchors.centerIn: parent
                        visible: false
                        text: qsTr("架位 ") + (slotItem.index + 1)
                        color: root.theme.text
                        font.pointSize: root.theme.fontBody
                    }
                    MouseArea {
                        anchors.fill: parent
                        enabled: root.form.state.editable
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.form.placeSelected(slotItem.index)
                    }
                }
            }

            // ---- 托盘里的电源卡片：放走一台后其余自动收拢居中 -------------------
            Repeater {
                id: trayCards
                model: root.trayLayout()
                delegate: SupplyTile {
                    required property var modelData
                    supply: modelData.supply
                    x: modelData.x
                    y: modelData.y
                    highlighted: root.form.state.selected === modelData.supply
                    dragging: root.dragging === modelData.supply
                }
            }
            // ---- 格位里的电源卡片 ----------------------------------------------
            Repeater {
                model: root.form.state.slots
                delegate: SupplyTile {
                    required property int index
                    required property string modelData
                    readonly property var rect: root.slotRect(index)
                    supply: modelData
                    slotIndex: index
                    objectName: modelData.length > 0 ? "slot_" + modelData : ""
                    visible: modelData.length > 0
                    x: rect.x
                    y: rect.y
                    highlighted: root.form.state.selected === modelData
                    dragging: root.dragging === modelData
                }
            }
            //: 拖动中的卡片跟着指针走：Widgets 用 0.9 的缩放预览。
            SupplyTile {
                readonly property var tile: root.tileRect(root.dragging)
                supply: root.dragging
                visible: root.dragging.length > 0
                x: root.dragX
                    - root.theme.rackTileWidth / 2
                y: root.dragY
                    - root.theme.rackTileHeight / 2
                width: root.theme.rackTileWidth * 0.9
                height: root.theme.rackTileHeight * 0.9
                opacity: 0.9
                z: 6
            }

            // ---- 向下箭头（Widgets 的 ``_paint_arrow``） -------------------------
            Canvas {
                id: arrow
                x: (root.theme.rackDesignWidth - root.theme.rackArrowWidth) / 2
                y: root.theme.rackArrowTop
                width: root.theme.rackArrowWidth
                height: root.theme.rackArrowHeight
                onPaint: {
                    const ctx = getContext("2d");
                    ctx.reset();
                    const shaft = 6;
                    const headTop = height * 0.45;
                    const centre = width / 2;
                    ctx.fillStyle = root.theme.text;
                    ctx.beginPath();
                    ctx.moveTo(centre - shaft, 0);
                    ctx.lineTo(centre + shaft, 0);
                    ctx.lineTo(centre + shaft, headTop);
                    ctx.lineTo(width, headTop);
                    ctx.lineTo(centre, height);
                    ctx.lineTo(0, headTop);
                    ctx.lineTo(centre - shaft, headTop);
                    ctx.closePath();
                    ctx.fill();
                }
                onWidthChanged: requestPaint()
                onHeightChanged: requestPaint()
            }

            // ---- 信号链路：射频线图片 + 功放三角 --------------------------------
            //: 每段线都按 Widgets 的三段贴法：两端接头等比、中间线身拉伸（见 CableSpan）。
            CableSpan {
                objectName: "rackCable1"
                visible: root.form.state.cablePicture !== ""
                picture: root.form.state.cablePicture
                source: root.form.state.cableSource
                x: root.theme.rackChainLeft
                y: root.theme.rackChainY - height / 2
                width: (root.form.state.driver ? root.driverX : root.soloDutX)
                    - root.theme.rackChainLeft
                height: 24
            }
            CableSpan {
                objectName: "rackCable2"
                visible: root.form.state.driver
                    && root.form.state.cablePicture !== ""
                picture: root.form.state.cablePicture
                source: root.form.state.cableSource
                x: root.driverX + root.theme.rackAmplifierWidth
                y: root.theme.rackChainY - height / 2
                width: root.dutX - root.driverX - root.theme.rackAmplifierWidth
                height: 24
            }
            CableSpan {
                objectName: "rackCable3"
                visible: root.form.state.cablePicture !== ""
                picture: root.form.state.cablePicture
                source: root.form.state.cableSource
                x: root.form.state.driver
                    ? root.dutX + root.theme.rackAmplifierWidth
                    : root.soloDutX + root.theme.rackAmplifierWidth
                y: root.theme.rackChainY - height / 2
                width: root.theme.rackChainRight
                    - (root.form.state.driver
                       ? root.dutX + root.theme.rackAmplifierWidth
                       : root.soloDutX + root.theme.rackAmplifierWidth)
                height: 24
            }

            //: 功放三角：白底、2.4px 正文色描边，Inside 放标签（Widgets 的
            //: ``_paint_amplifier`` 与 ``_amplifier_text_rect``）。
            component AmplifierShape: Item {
                id: amplifier
                required property string label
                width: root.theme.rackAmplifierWidth
                height: root.theme.rackAmplifierHeight
                Canvas {
                    anchors.fill: parent
                    onPaint: {
                        const ctx = getContext("2d");
                        ctx.reset();
                        ctx.fillStyle = root.theme.surface;
                        ctx.strokeStyle = root.theme.text;
                        ctx.lineWidth = 2.4;
                        ctx.lineJoin = "round";
                        ctx.beginPath();
                        ctx.moveTo(1, 1);
                        ctx.lineTo(1, height - 1);
                        ctx.lineTo(width - 1, height / 2);
                        ctx.closePath();
                        ctx.fill();
                        ctx.stroke();
                    }
                    onWidthChanged: requestPaint()
                    onHeightChanged: requestPaint()
                }
                Text {
                    anchors.left: parent.left
                    width: parent.width * 0.67
                    height: parent.height
                    text: amplifier.label
                    color: root.theme.text
                    //: 与 rack_overview_page 的 _AMP_FONT_FAMILIES / 13pt 一致。
                    font.family: "Times New Roman"
                    font.pointSize: root.theme.rackAmplifierPointSize
                    font.bold: true
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                }
            }
            AmplifierShape {
                objectName: "rackDriver"
                visible: root.form.state.driver
                x: root.driverX
                y: root.theme.rackChainY - root.theme.rackAmplifierHeight / 2
                label: "Driver"
            }
            AmplifierShape {
                objectName: "rackDut"
                x: root.form.state.driver ? root.dutX : root.soloDutX
                y: root.theme.rackChainY - root.theme.rackAmplifierHeight / 2
                label: "DUT"
            }

            // ---- 左右两张仪器卡片：与设备发现页同一份卡片资产 --------------------
            //: Widgets 只给“这次真的被选中的仪器”画侧卡（``_signal`` / ``_spectrum`` 为
            //: ``None`` 时整张不画）。因此这里也按绑定标签判断：只选电源时没有侧卡。
            InstrumentCard {
                id: signalCard
                objectName: "rackSignalSource"
                visible: root.form.state.source.length > 0
                x: root.theme.rackCardMargin
                y: root.theme.rackCardTop
                width: root.theme.cardWidth
                height: root.theme.cardHeight
                theme: root.theme
                code: root.form.state.source
                model: root.form.state.sourceModel
                role: root.form.state.sourceRole
                address: root.form.state.sourceAddress
                picture: root.form.state.signalPicture
                selected: true
                cardEnabled: false
            }
            InstrumentCard {
                id: spectrumCard
                objectName: "rackSpectrumAnalyzer"
                visible: root.form.state.analyzer.length > 0
                x: root.theme.rackDesignWidth - root.theme.rackCardMargin
                    - root.theme.cardWidth
                y: root.theme.rackCardTop
                width: root.theme.cardWidth
                height: root.theme.cardHeight
                theme: root.theme
                code: root.form.state.analyzer
                model: root.form.state.analyzerModel
                role: root.form.state.analyzerRole
                address: root.form.state.analyzerAddress
                picture: root.form.state.spectrumPicture
                selected: true
                cardEnabled: false
            }
        }
    }

    //: 链路几何：两段功放居中排布，与 Widgets 的 ``_DRIVER_RECT`` / ``_DUT_RECT``
    //: / ``_SOLO_DUT_RECT`` 同一公式。
    readonly property real chainSpan: (root.theme.rackDesignWidth
        - 2 * root.theme.rackCardMargin - 2 * root.theme.cardWidth)
        - 2 * root.theme.rackAmplifierWidth
    readonly property real ampGap: root.chainSpan / 3
    readonly property real driverX: (root.theme.rackCardMargin
        + root.theme.cardWidth) + root.ampGap
    readonly property real dutX: root.driverX + root.theme.rackAmplifierWidth
        + root.ampGap
    readonly property real soloDutX: (root.theme.rackDesignWidth
        - root.theme.rackAmplifierWidth) / 2

    // ---- 底部动作行：与 Widgets 的 rackOverviewActions 同高 ------------------
    RowLayout {
        objectName: "rackOverviewActions"
        x: root.boardLeft
        y: root.height - root.contentMarginBottom - root.actionsHeight
        width: root.boardWidth
        height: root.actionsHeight
        spacing: 10

        MeasurementButton {
            objectName: "rackBack"
            theme: root.theme
            text: qsTr("上一步")
            onClicked: root.form.request("back")
        }
        Item { Layout.fillWidth: true }
        Label {
            objectName: "rackProgress"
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

    //: 入场与返回共用一条 700ms / OutCubic 的时间轴（与 rack_overview_page 一致）。
    NumberAnimation {
        id: intro
        target: root
        property: "introProgress"
        from: 0
        to: 1
        duration: root.theme.rackTransitionMs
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
}
