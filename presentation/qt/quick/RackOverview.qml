pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import ParityCard 1.0

// 仪器排布页：QML 独立向导与混合窗口共用同一套设计坐标与时长。
//
// 设计画布 ``theme.rackDesignWidth`` × ``theme.rackDesignHeight``（1120×664）等比缩放居中：
// 顶部电源托盘（170×80 卡片、22 间距）、3×3 架位九宫格（格位 170×80、横间距 22、
// 纵间距 12）、向下箭头、信号链路（两段功放三角 + 射频线图片）与左右两张仪器卡片
// （190×252）。数值全部来自 ``theme.rack*``（与 ``rack_paint`` 常量同值登记），
// 因此两个入口的画布比例、卡片位置与入场时长（700ms）一致。
//
// 画布所在格子的标题行 37、间距 10、动作行 32，比例与共享 ``rack_paint`` 的
// ``_transform`` 逐像素相同。
Rectangle {
    id: root
    objectName: "rackOverviewRoot"
    required property var form
    required property var theme
    property bool motionEnabled: true
    //: 从电源配置页返回：页面保持静止终态，不重播从发现页飞入的入场。
    property bool restoreOnly: false
    //: 本次显示是否播放从发现页飞入的入场；由窗口按切页方向给出。
    property bool entryMotion: true
    property bool externalFlight: false
    property real flightProgress: 0
    property bool returning: false
    signal backRequested()
    color: theme.canvas

    //: 页面版心：居中的 1180 宽内容列 + 左右 24、上 12、下 16、
    //: 行距 10（``rack_paint`` 与 ``PAGE_CONTENT_MAX_WIDTH``）。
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
    //: 入场进度：与 ``rack_paint`` 的入场时长同一参数（700ms）。
    property real introProgress: motionEnabled && !restoreOnly ? 0 : 1
    //: 只在首次进入本页时播一次入场；窗口最小化/隐藏后恢复不重播。
    property bool introPlayed: false
    //: 标题行在卡片动画完全停下后才开始淡入（Widgets 的 160ms OutCubic）。
    property real headerProgress: motionEnabled && !restoreOnly ? 0 : 1
    //: 去电源配置页时除电源卡片外的淡出进度（Widgets 的 260ms OutCubic）。
    property real finishProgress: 0
    property bool leavingNext: false
    readonly property bool introRunning: intro.running || hostEntryFlight
        || (externalFlight && entryMotion)
    readonly property bool showTiles: root.introProgress >= 0.999
        && !root.introRunning && !root.returning
    readonly property real middleShift:
        (root.returning ? root.flightProgress : 1 - root.introProgress)
        * root.theme.rackGroupSlide
    readonly property real chromeOpacity: 1 - root.finishProgress
    readonly property rect boardRect: Qt.rect(boardLeft, boardTop, boardWidth, boardHeight)
    //: 拖动的电源：拖到哪儿就跟到哪儿，松手时落进格位或退回托盘。
    property string dragging: ""
    property real dragX: 0
    property real dragY: 0
    //: 混合宿主入场/返程动画的卡片事实与起止点（本地坐标），由 Python 宿主注入。
    property var hostEntryCards: []
    property var hostReturnCards: []
    property bool hostEntryFlight: false
    function hostFlightRecords(cards, returning) {
        const records = [];
        for (let i = 0; i < cards.length; ++i) {
            const card = cards[i];
            const rackRect = card.role === "power_supply"
                ? root.cardRect(card.supply, hostCardTransition)
                : root.instrumentRect(card.role, hostCardTransition);
            const discoveryRect = Qt.rect(card.start.x, card.start.y,
                                          card.start.width, card.start.height);
            records.push(Object.assign({}, card, {
                from: returning ? rackRect : discoveryRect,
                to: returning ? discoveryRect : rackRect,
                discoveryRect: discoveryRect
            }));
        }
        return records;
    }
    function beginHostReturn() {
        if (root.returning || root.leavingNext)
            return;
        if (root.hostEntryFlight) {
            // 入场动画还没播完时先落定最终版面，再从那里反向飞回选择页。
            root.hostEntryFlight = false;
            if (hostCardTransition.running)
                hostCardTransition.finish();
            root.introProgress = 1;
        }
        const cards = root.hostReturnCards ?? [];
        if (!root.motionEnabled || cards.length === 0) {
            root.form.backNow();
            return;
        }
        const records = root.hostFlightRecords(cards, true);
        if (records.length === 0) {
            root.form.backNow();
            return;
        }
        root.returning = true;
        root.flightProgress = 0;
        hostCardTransition.play(records, {
            duration: root.theme.rackTransitionMs,
            reverse: true,
            rackScale: root.sceneScale
        });
    }
    function completeHostEntry() {
        if (!root.hostEntryFlight)
            return;
        root.hostEntryFlight = false;
        root.introProgress = 1;
        root.startHeaderFade();
    }
    function finishHostEntry() {
        if (!root.hostEntryFlight)
            return;
        if (hostCardTransition.running)
            hostCardTransition.finish();
        else
            root.completeHostEntry();
    }
    function completeHostReturn() {
        if (!root.returning)
            return;
        root.returning = false;
        root.flightProgress = 0;
        root.form.backNow();
    }
    function finishHostReturn() {
        if (!root.returning)
            return;
        if (hostCardTransition.running)
            hostCardTransition.finish();
        else
            root.completeHostReturn();
    }
    readonly property int dropTarget: root.dragging.length > 0
        ? root.targetAt(Qt.point(root.dragX, root.dragY)) : -2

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

    function targetAt(design) {
        const tileW = root.theme.rackTileWidth;
        const tileH = root.theme.rackTileHeight;
        for (let i = 0; i < root.theme.rackSlotCount; ++i) {
            const rect = root.slotRect(i);
            if (design.x >= rect.x && design.x <= rect.x + tileW
                    && design.y >= rect.y && design.y <= rect.y + tileH)
                return i;
        }
        const bandTop = root.theme.rackTrayTop - 4;
        if (design.x >= 8 && design.x <= root.theme.rackDesignWidth - 8
                && design.y >= bandTop
                && design.y <= root.theme.rackGridTop - 8)
            return -1;
        return -2;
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

    function finishIntro() {
        intro.stop();
        root.introPlayed = true;
        root.introProgress = 1;
        root.headerProgress = 1;
    }
    function startIntroIfNeeded() {
        if (root.introPlayed) {
            root.introProgress = 1;
            root.headerProgress = 1;
            return;
        }
        root.introPlayed = true;
        let allowed = root.entryMotion;
        if (root.form && root.form.entryPending !== undefined)
            allowed = allowed && root.form.entryPending;
        if (allowed && root.form && typeof root.form.consumeEntry === "function")
            root.form.consumeEntry();
        if (!root.motionEnabled || root.restoreOnly || !allowed) {
            root.introProgress = 1;
            root.headerProgress = 1;
            return;
        }
        intro.stop();
        headerFade.stop();
        root.introProgress = 0;
        root.headerProgress = 0;
        if (!root.externalFlight && (root.hostEntryCards ?? []).length > 0) {
            const records = root.hostFlightRecords(root.hostEntryCards, false);
            if (records.length > 0) {
                root.hostEntryFlight = true;
                hostCardTransition.play(records, {
                    duration: root.theme.rackTransitionMs,
                    reverse: false,
                    rackScale: root.sceneScale
                });
                return;
            }
        }
        if (!root.externalFlight)
            intro.start();
    }
    function requestEntryMotion() {
        root.introPlayed = false;
        root.entryMotion = true;
        root.startIntroIfNeeded();
    }
    Connections {
        target: root.form
        ignoreUnknownSignals: true
        function onEntryRequested() { root.requestEntryMotion() }
    }
    function startHeaderFade() {
        if (!root.motionEnabled || root.restoreOnly) {
            root.headerProgress = 1;
            return;
        }
        headerFade.restart();
    }
    function startNext() {
        if (root.leavingNext || root.finishProgress > 0)
            return;
        if (root.introRunning) {
            root.finishIntro();
            return;
        }
        if (!root.showTiles) {
            root.finishIntro();
            return;
        }
        if (!root.motionEnabled || root.form.state.total === 0) {
            root.form.request("next");
            return;
        }
        root.leavingNext = true;
        finishFade.restart();
    }

    function completeFlight() {
        root.introProgress = 1;
        if (!root.returning)
            root.startHeaderFade();
    }

    // ---- 电源卡片：托盘与格位共用同一张卡面（白底、1px 边、等宽设备码） ----------
    component SupplyTile: Item {
        id: tile
        required property string supply
        property int slotIndex: -1
        property bool highlighted: false
        property bool dragging: false
        objectName: (slotIndex < 0 ? "tray_" : "slot_") + supply
        width: root.theme.rackTileWidth
        height: root.theme.rackTileHeight
        z: tile.dragging ? 4 : 1
        //: 只读快照里卡片整块不可用（Widgets 的 ``setEnabled(False)``），
        //: 集成用例据此检查 ``slot_<设备码>`` 的可用状态。
        enabled: root.form.state.editable !== false && root.showTiles && !root.leavingNext
        activeFocusOnTab: enabled && visible && !tile.dragging
        Accessible.role: Accessible.Button
        Accessible.name: supply
        Accessible.onPressAction: tile.activate()
        Keys.onSpacePressed: tile.activate()
        Keys.onReturnPressed: tile.activate()
        function activate() {
            if (!tile.enabled)
                return;
            if (tile.slotIndex >= 0 && root.form.state.selected.length > 0
                    && root.form.state.selected !== tile.supply)
                root.form.placeSelected(tile.slotIndex);
            else
                root.form.select(tile.supply);
        }

        RackMarkPainted {
            anchors.fill: parent
            anchors.margins: -2
            mark: ({kind: "tile", label: tile.supply,
                    highlighted: tile.highlighted || tile.activeFocus})
        }
        MouseArea {
            anchors.fill: parent
            cursorShape: pressed ? Qt.ClosedHandCursor : Qt.OpenHandCursor
            property point origin
            onPressed: mouse => {
                origin = Qt.point(mouse.x, mouse.y);
            }
            onPositionChanged: mouse => {
                if (!pressed || (!root.dragging && root.sceneScale
                        * (Math.abs(mouse.x - origin.x) + Math.abs(mouse.y - origin.y))
                        < root.form.dragDistance))
                    return;
                const design = tile.mapToItem(sceneContent, mouse.x, mouse.y);
                root.dragX = design.x;
                root.dragY = design.y;
                root.dragging = tile.supply;
            }
            onReleased: mouse => {
                if (!root.dragging) {
                    if (containsMouse)
                        tile.activate();
                    return;
                }
                const target = root.targetAt(tile.mapToItem(sceneContent, mouse.x, mouse.y));
                root.dragging = "";
                if (target >= -1)
                    root.form.place(tile.supply, target);
            }
            onCanceled: root.dragging = ""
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
        opacity: root.returning ? 0 : root.headerProgress * root.chromeOpacity
    }

    // ---- 画布：设计坐标先等比缩放，再居中到画布格子里 -------------------------
    Item {
        id: scene
        objectName: "rackBoard"
        x: root.sceneLeft
        y: root.sceneTop
        width: root.sceneWidth
        height: root.sceneHeight
        //: 入场只做“中间示意图整组上滑”：Widgets 的 ``_paint_middle`` 把托盘、九宫格、
        //: 箭头与链路整体下移，卡片本身由配置窗口的覆盖层带进来。这里只改中间组件的
        //: y，导览卡片在入场结束前保持隐藏。
        opacity: 1

        Item {
            id: sceneContent
            width: root.theme.rackDesignWidth
            height: root.theme.rackDesignHeight
            scale: root.sceneScale
            transformOrigin: Item.TopLeft

            // ---- 托盘：一条淡色带 + 虚线框（Widgets 的 ``_tray_band``） ----------
            Item {
                id: tray
                objectName: "rackTray"
                x: 8
                y: root.theme.rackTrayTop - 4 + root.middleShift
                width: root.theme.rackDesignWidth - 16
                height: root.theme.rackGridTop - root.theme.rackTrayTop - 4
                opacity: root.chromeOpacity
                enabled: root.showTiles && !root.leavingNext
                RackMarkPainted {
                    anchors.fill: parent
                    anchors.margins: -2
                    visible: root.dropTarget === -1
                    mark: ({kind: "tray"})
                }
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
                    y: slotItem.rect.y + root.middleShift
                    width: root.theme.rackTileWidth
                    height: root.theme.rackTileHeight
                    opacity: root.chromeOpacity
                    enabled: root.showTiles && !root.leavingNext && root.form.state.editable !== false
                    activeFocusOnTab: enabled && slotItem.supply.length === 0
                    Accessible.role: Accessible.Button
                    Accessible.name: qsTr("架位 %1").arg(slotItem.index + 1)
                    Accessible.onPressAction: if (enabled) root.form.placeSelected(slotItem.index)
                    Keys.onSpacePressed: root.form.placeSelected(slotItem.index)
                    Keys.onReturnPressed: root.form.placeSelected(slotItem.index)

                    RackMarkPainted {
                        anchors.fill: parent
                        anchors.margins: -2
                        visible: slotItem.supply.length === 0 || !root.showTiles
                        mark: ({kind: "slot", highlighted: root.dropTarget === slotItem.index
                                || (root.dropTarget === -2 && (slotItem.activeFocus
                                || root.form.state.selected.length > 0))})
                    }
                    MouseArea {
                        anchors.fill: parent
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
                    visible: root.showTiles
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
                    visible: modelData.length > 0 && root.showTiles
                    x: rect.x
                    y: rect.y
                    highlighted: root.form.state.selected === modelData
                    dragging: root.dragging === modelData
                }
            }
            //: 拖动中的卡片跟着指针走：Widgets 用 0.9 的缩放预览。
            SupplyTile {
                supply: root.dragging
                visible: root.dragging.length > 0
                enabled: false
                objectName: "rackDragPreview"
                x: root.dragX
                    - root.theme.rackTileWidth / 2
                y: root.dragY
                    - root.theme.rackTileHeight / 2
                scale: 0.9
                z: 6
            }

            // ---- 向下箭头（Widgets 的 ``_paint_arrow``） -------------------------
            Canvas {
                id: arrow
                objectName: "rackArrow"
                x: (root.theme.rackDesignWidth - root.theme.rackArrowWidth) / 2
                y: root.theme.rackArrowTop + root.middleShift
                width: root.theme.rackArrowWidth
                height: root.theme.rackArrowHeight
                opacity: root.chromeOpacity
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
                y: root.theme.rackChainY - height / 2 + root.middleShift
                width: (root.form.state.driver ? root.driverX : root.soloDutX)
                    - root.theme.rackChainLeft
                height: 24
                opacity: root.chromeOpacity
            }
            CableSpan {
                objectName: "rackCable2"
                visible: root.form.state.driver
                    && root.form.state.cablePicture !== ""
                picture: root.form.state.cablePicture
                source: root.form.state.cableSource
                x: root.driverX + root.theme.rackAmplifierWidth
                y: root.theme.rackChainY - height / 2 + root.middleShift
                width: root.dutX - root.driverX - root.theme.rackAmplifierWidth
                height: 24
                opacity: root.chromeOpacity
            }
            CableSpan {
                objectName: "rackCable3"
                visible: root.form.state.cablePicture !== ""
                picture: root.form.state.cablePicture
                source: root.form.state.cableSource
                x: root.form.state.driver
                    ? root.dutX + root.theme.rackAmplifierWidth
                    : root.soloDutX + root.theme.rackAmplifierWidth
                y: root.theme.rackChainY - height / 2 + root.middleShift
                width: root.theme.rackChainRight
                    - (root.form.state.driver
                       ? root.dutX + root.theme.rackAmplifierWidth
                       : root.soloDutX + root.theme.rackAmplifierWidth)
                height: 24
                opacity: root.chromeOpacity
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
                    //: 与 ``rack_paint`` 的功放字体族 / 13pt 一致。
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
                    + root.middleShift
                label: "Driver"
                opacity: root.chromeOpacity
            }
            AmplifierShape {
                objectName: "rackDut"
                x: root.form.state.driver ? root.dutX : root.soloDutX
                y: root.theme.rackChainY - root.theme.rackAmplifierHeight / 2
                    + root.middleShift
                label: "DUT"
                opacity: root.chromeOpacity
            }

            // ---- 左右两张仪器卡片：与设备发现页同一份卡片资产 --------------------
            //: Widgets 只给“这次真的被选中的仪器”画侧卡（``_signal`` / ``_spectrum`` 为
            //: ``None`` 时整张不画）。因此这里也按绑定标签判断：只选电源时没有侧卡。
            DiscoveryDeviceCard {
                id: signalCard
                objectName: "rackSignalSource"
                visible: root.form.state.source.length > 0 && root.showTiles
                opacity: root.chromeOpacity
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
                selectable: true
                cardEnabled: false
            }
            DiscoveryDeviceCard {
                id: spectrumCard
                objectName: "rackSpectrumAnalyzer"
                visible: root.form.state.analyzer.length > 0 && root.showTiles
                opacity: root.chromeOpacity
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
                selectable: true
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
        opacity: root.chromeOpacity

        MeasurementButton {
            objectName: "rackBack"
            theme: root.theme
            text: qsTr("上一步")
            enabled: !root.leavingNext && !root.returning
            onClicked: {
                if (root.externalFlight)
                    root.backRequested();
                else
                    root.form.request("back");
            }
        }
        Item { Layout.fillWidth: true }
        MeasurementButton {
            objectName: "rackEmptyTray"
            theme: root.theme
            text: qsTr("退回托盘")
            visible: enabled
            enabled: !root.leavingNext && !root.introRunning && root.showTiles
                && root.form.state.selected.length > 0
                && root.form.state.slots.indexOf(root.form.state.selected) >= 0
            onClicked: root.form.placeSelected(-1)
        }
        MeasurementButton {
            objectName: "rackNext"
            theme: root.theme
            text: qsTr("下一步")
            Accessible.description: qsTr("%1 / %2 台电源已排布")
                .arg(root.form.state.placed).arg(root.form.state.total)
            enabled: !root.leavingNext && !root.introRunning && root.showTiles
                && (!root.form.state.editable || root.form.state.ready)
            highlighted: true
            onClicked: root.startNext()
        }
    }

    //: 入场与返回共用一条 700ms / OutCubic 的时间轴（与 ``rack_paint`` 一致）。
    WizardCardTransition {
        id: hostCardTransition
        objectName: "rackHostCardTransition"
        anchors.fill: parent
        z: 3
        motionEnabled: root.motionEnabled
        onFinished: {
            if (root.hostEntryFlight)
                root.completeHostEntry();
            else if (root.returning)
                root.completeHostReturn();
        }
        onProgressChanged: {
            if (root.hostEntryFlight)
                root.introProgress = hostCardTransition.progress;
            else if (!root.externalFlight && root.returning)
                root.flightProgress = hostCardTransition.progress;
        }
    }
    NumberAnimation {
        id: intro
        target: root
        property: "introProgress"
        from: 0
        to: 1
        duration: root.theme.rackTransitionMs
        easing.type: Easing.OutCubic
        onFinished: root.startHeaderFade()
    }
    //: 标题行在卡片完全落位后才淡入，时长与 Widgets 的 _HEADER_FADE_IN_MS 一致。
    NumberAnimation {
        id: headerFade
        target: root
        property: "headerProgress"
        from: 0
        to: 1
        duration: root.theme.rackHeaderFadeInMs
        easing.type: Easing.OutCubic
    }
    //: 去电源配置页：先淡出除电源卡片外的全部内容，再切页播放卡片展开。
    NumberAnimation {
        id: finishFade
        objectName: "rackFinishClock"
        target: root
        property: "finishProgress"
        from: 0
        to: 1
        duration: root.theme.rackFinishMs
        easing.type: Easing.OutCubic
        onFinished: {
            root.leavingNext = false;
            root.form.request("next");
        }
    }
    onVisibleChanged: {
        if (!visible) {
            if (root.introRunning) {
                intro.stop();
                root.introProgress = 1;
            }
            headerFade.stop();
            finishFade.stop();
            root.headerProgress = 1;
            root.dragging = "";
            root.leavingNext = false;
            root.finishProgress = 0;
        }
    }
    onMotionEnabledChanged: {
        if (!root.motionEnabled) {
            const advance = root.leavingNext;
            intro.stop();
            headerFade.stop();
            finishFade.stop();
            root.leavingNext = false;
            root.introPlayed = true;
            root.introProgress = 1;
            root.headerProgress = 1;
            root.finishProgress = 0;
            if (advance)
                root.form.request("next");
        }
    }
    Component.onCompleted: root.startIntroIfNeeded()
    onFlightProgressChanged: {
        if (root.entryMotion && root.externalFlight)
            root.introProgress = root.flightProgress;
    }
}
