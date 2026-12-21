pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import ParityCard 1.0

// 仪表配置页：已退役的 Widgets 入口（H8a）之后唯一的 QML 发现视图。
//
// 版面自上而下，位置逐一取自旧 Widgets 页面的实际量测（1280×820 时）：
//
// - 页头：72 起是大标题（高 37），145 起是「扫描网段 / 扫描方式」一行（高 36），
//   199 是黄色说明，246 是「返回欢迎页」文字链接；
// - 结果区：未查找/查找中从 267 起；有结果时页头整块让位、结果区升到 32 起
//   （与 Widgets 的 ``_set_header_hidden`` 一致，卡片因此贴近页面顶部）；
// - 结果区内部：12px 内边距；卡片贴着上沿（卡片 190×252、间距 10、最多 6 列 2 行，
//   整组按行居中），状态行跟在内容下方 8px，动作行再跟 8px（全选 / 下一步
//   居中，46 高，返回贴右端）。
//
// “查找设备”卡片停在引导高度（``_CENTRE_LEAD`` 208，窗口矮时按 Widgets 的
// ``_apply_centre_lead`` 压缩到放得下）之后；扫描期间换成叠 7 张的等待牌堆，牌堆
// 以卡片矩形为圆心上下对称溢出（Widgets 的 ``_sync_wait_stack_geometry`` 同做法）。
//
// 仪器卡片与按钮分别用 DiscoveryDeviceCard.qml / ActionPill.qml，尺寸与时间轴共用
// 共享主题令牌与卡片模型。
Item {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true

    //: 发牌：结果卡片先由 ``CardDealPainted`` 从等待牌堆发出并逐张翻开，翻到哪张才
    //: 显示哪张真实卡片。返回时反过来先翻回背面、再飞回牌堆。
    property bool dealRunning: false
    property bool returnAnimation: false
    readonly property bool scanControlsVisible: !root.form.state.hasResults
        && !root.returnAnimation
    //: 发牌真正开始前的“等版面”状态：正常路径下委托随模型重置同步就位，发牌在结果
    //: 落位的同一轮事件里就接管；只有委托还没建好时 ``scheduleDeal`` 才会等一两次
    //: ``Qt.callLater``。这段等待也按“发牌中”处理——真实卡片、状态行与动作行先藏
    //: 起来，否则结果落位后的第一帧会先画出完整结果画面，下一次事件循环才被发牌
    //: 覆盖（首次进入时卡片委托与位图要现建，这一帧很长，看上去就是“发完牌的画面
    //: 闪一下又回到发牌”）。
    property bool dealPending: false
    property var dealVisibleCards: []
    property bool _hadResults: false
    property int _dealGeneration: 0

    Rectangle {
        anchors.fill: parent
        color: root.theme.canvas
    }

    // ---- 版面常量（旧 Widgets 页面与面板实际量测） -------------------------------
    //: 页头第一行（大标题）的顶边；标题高度就是文字自身的一行高（Widgets 的
    //: ``QLabel[role=pageTitle]`` 同样是字体一行高，见 ``theme.pageTitleLineHeight``）。
    readonly property int headerTop: 72
    readonly property real titleHeight: root.theme.pageTitleLineHeight
    //: 标题之后是 24 的固定留白与 12 的内容间距，扫描行因此停在标题下方 36；扫描行
    //: 高 36，黄字说明离扫描行 54（面板的 18 行距 + 提示行自身高度），返回链接再离
    //: 黄字 47，链接（高 14）之后 10 才是结果区顶边。这四段距离与 Widgets 面板的分段
    //: 同源（``_MODE_HINT_TOP_GAP`` / ``_RETURN_LINK_TOP_GAP`` 与 ``.ui`` 的留白）：
    //: 1280×820 下量到 145 / 199 / 246 / 283。
    readonly property int scanRowTop: root.headerTop + root.titleHeight + 36
    readonly property int scanRowHeight: 36
    readonly property int hintTop: root.scanRowTop + root.scanRowHeight + 18
    readonly property int linkTop: root.hintTop + 16 + 34
    readonly property int resultsTopIdle: root.linkTop + 14 + 10
    readonly property int resultsTopResults: 32
    readonly property int pageBottomMargin: 10
    readonly property int innerMargin: 12
    readonly property int innerSpacing: 8
    readonly property int gridMargin: 2
    readonly property int actionRowHeight: 46
    //: 状态行高度取 Widgets 的 ``status_label.fontMetrics().height()``（8.5pt → 14px）；
    //: 结果区自然高度与引导高度都由它参与，值取自 ``_status_line_height``。
    readonly property int statusLineHeight: 14
    readonly property int cardGap: 10
    readonly property int maxColumns: 6

    readonly property int statusHeight: root.form.state.scanning
        || root.form.state.status.length > 0 ? root.statusLineHeight : 0
    readonly property int resultsTop: root.form.state.hasResults
        ? root.resultsTopResults : root.resultsTopIdle
    //: 结果区自然高度：两行卡片 + 状态行 + 动作行 + 内边距与行距（Widgets 的
    //: ``_results_box_height(rows=2)`` 同口径），窗口矮时收进可用高度。
    readonly property int resultsNaturalHeight: 2 * root.innerMargin
        + 2 * root.cardHeight + root.cardGap + 2 * root.innerSpacing
        + root.statusLineHeight + root.actionRowHeight
    //: 发牌切换结果区之前，牌堆仍按未查找时的 resultsTop 定位。它的圆心需要从同一套
    //: idle 高度公式重建；结果落位后不能再 map 隐藏的 scanStage，因为 resultsTop 和
    //: centreLead 已按结果页布局重算，取到的会是跳过后的新位置。
    readonly property int scanResultsHeight: Math.max(root.innerMargin + root.cardHeight,
        Math.min(root.resultsNaturalHeight,
                 height - root.resultsTopIdle - root.pageBottomMargin))
    readonly property int resultsHeight: Math.max(root.innerMargin + root.cardHeight,
        Math.min(root.resultsNaturalHeight,
                 height - root.resultsTop - root.pageBottomMargin))

    // ---- 版心（Widgets 的 ``content_widget``：最大宽 ``theme.contentWidth`` 居中，
    //: 左右各留 16/12px 内边距；1280×820 时结果区因此落在 x=66、宽 1148） ------------
    readonly property real bandOuter: Math.min(root.width, root.theme.contentWidth)
    readonly property real bandX: (root.width - root.bandOuter) / 2 + 16
    readonly property real bandWidth: Math.max(0, root.bandOuter - 32)

    // ---- 卡片网格（共享列数与收窄规则） ----------------
    readonly property int cardWidthMax: root.theme.cardWidth
    readonly property int cardWidthMin: root.theme.cardMinWidth
    readonly property int cardHeight: root.theme.cardHeight
    readonly property int gridWidth: root.bandWidth - 2 * root.innerMargin
        - 2 * root.gridMargin
    readonly property int columnCount: Math.max(1, Math.min(root.maxColumns,
        Math.floor((root.gridWidth + root.cardGap) / (root.cardWidthMin + root.cardGap))))
    readonly property int usedColumns: Math.max(1,
        Math.min(root.columnCount, cardRepeater.count))
    readonly property int cardWidth: Math.max(root.cardWidthMin,
        Math.min(root.cardWidthMax, Math.floor((root.gridWidth
            - (root.usedColumns - 1) * root.cardGap) / root.usedColumns)))
    readonly property real cardScale: root.cardWidth / root.cardWidthMax
    readonly property int cardRows: Math.max(0,
        Math.ceil(cardRepeater.count / root.columnCount))
    //: 卡片区高度：左右留白 2px，外加实际行数（Widgets 的 ``_cards_area_height``）。
    readonly property int cardsAreaHeight: root.cardRows > 0
        ? 2 * root.gridMargin + root.cardRows * root.cardHeight
          + (root.cardRows - 1) * root.cardGap : 0
    readonly property int visibleCardsHeight: Math.min(root.cardsAreaHeight,
        Math.max(root.cardHeight, root.resultsHeight - root.innerMargin
                 - root.innerSpacing - root.statusHeight - root.innerSpacing
                 - root.actionRowHeight - root.innerMargin))

    // ---- 引导高度（Widgets 的 _apply_centre_lead 同一条公式） --------------------
    readonly property int centreChrome: 2 * root.innerMargin + root.actionRowHeight
        + root.statusLineHeight + 2 * root.innerSpacing
    readonly property int deckOverhang: Math.max(0,
        Math.round((root.theme.waitStackHeight - root.cardHeight) / 2))
    readonly property int scanCentreLead: Math.min(208, Math.max(0,
        root.scanResultsHeight - root.centreChrome - root.theme.scanCardHeadroom
        - (root.theme.waitStackHeight - root.deckOverhang)))
    readonly property int maxCentreLead: Math.max(0, root.resultsHeight
        - root.centreChrome - root.theme.scanCardHeadroom
        - (root.theme.waitStackHeight - root.deckOverhang))
    //: Widgets 的 ``_CENTRE_LEAD``：窗口够高时按钮压到结果卡片下沿之下。
    readonly property int centreLead: Math.min(208, root.maxCentreLead)
    //: 卡片（未查找）与牌堆（查找中）所在的矩形顶部：两者共用同一个圆心。
    readonly property int cardTop: root.innerMargin + root.centreLead
        + root.theme.scanCardHeadroom
    //: 状态行落在中间内容（含牌堆溢出部分）下方 8px：与 Widgets 的
    //: ``status_label`` 紧跟 ``centre_area`` 的位置一致。牌堆比卡片高，上下各溢出一截。
    readonly property int statusTop: root.cardTop + root.cardHeight
        + (root.form.state.scanning ? root.deckOverhang : 0) + root.innerSpacing
    readonly property int resultStatusTop: root.innerMargin + root.visibleCardsHeight
        + root.innerSpacing
    readonly property int actionsTop: (root.form.state.hasResults ? root.resultStatusTop
        : root.statusTop) + (root.statusHeight > 0 ? root.statusHeight + root.innerSpacing : 0)

    function cardItem(key) {
        for (let i = 0; i < cardRepeater.count; ++i) {
            const item = cardRepeater.itemAt(i);
            if (item && item.objectName === "discovered_" + key)
                return item;
        }
        return null;
    }
    function cardRect(key, destination) {
        const item = root.cardItem(key);
        if (item)
            return item.mapToItem(destination,
                                  Qt.rect(0, 0, item.width, item.height));
        return Qt.rect(root.width / 2 - root.cardWidth / 2,
                       root.resultsTop + root.cardTop, root.cardWidth, root.cardHeight);
    }

    // ---- 发牌 / 收牌 -------------------------------------------------------
    //: 卡片事实由 form.dealCards 给出（与卡片委托同源），落点取卡片此刻的真实矩形。
    function dealRecords() {
        const source = root.form.dealCards ?? [];
        const records = [];
        for (let i = 0; i < source.length; ++i) {
            const card = source[i];
            const rect = root.cardRect(card.key, dealLayer);
            records.push({
                key: card.key, code: card.code, model: card.model,
                role: card.role, address: card.address, status: card.status,
                detail: card.detail, picture: card.picture,
                selected: card.selected, selectable: card.selectable,
                x: rect.x, y: rect.y, width: rect.width, height: rect.height
            });
        }
        return records;
    }
    function stageCentre() {
        return Qt.point(root.width / 2, root.resultsTopIdle + root.innerMargin
                        + root.scanCentreLead + root.theme.scanCardHeadroom
                        + root.cardHeight / 2);
    }
    //: 卡片委托是否已经按最终版面就位：模型重置时 Repeater 会同步建好委托并算好
    //: 每张卡的矩形，``dealCards`` 里的每个 key 都能在这里找到对应的委托。
    function dealLayoutReady() {
        const cards = root.form.dealCards ?? [];
        if (cards.length === 0)
            return false;
        for (let i = 0; i < cards.length; ++i) {
            if (root.cardItem(cards[i].key) === null)
                return false;
        }
        return true;
    }
    function scheduleDeal() {
        if (!root.motionEnabled)
            return;
        const generation = ++root._dealGeneration;
        //: 委托就位时（正常路径：``_rows`` 与 ``dealCards`` 同一次模型重置）这一轮
        //: 就接管发牌，结果落位的同一帧里覆盖层已经在画牌堆，真实卡片不会露出。
        if (root.dealLayoutReady()) {
            root.beginDeal();
            return;
        }
        Qt.callLater(function() {
            if (generation !== root._dealGeneration || !root.motionEnabled)
                return;
            if (cardRepeater.count === 0) {
                Qt.callLater(function() {
                    if (generation === root._dealGeneration)
                        root.beginDeal();
                });
            } else {
                root.beginDeal();
            }
        });
    }
    function beginDeal() {
        if (!root.motionEnabled || root.dealRunning || root.returnAnimation) {
            root.dealPending = false;
            return;
        }
        const records = root.dealRecords();
        if (records.length === 0) {
            root.dealPending = false;
            return;
        }
        const centre = root.stageCentre();
        root.dealVisibleCards = [];
        root.dealPending = false;
        root.dealRunning = true;
        dealLayer.start(records, centre.x, centre.y);
    }
    function syncDealState() {
        const hasResults = root.form.state.hasResults && !root.form.state.scanning;
        if (hasResults && !root._hadResults) {
            root._hadResults = true;
            //: 同一轮事件里先把真实卡片藏起来：即使发牌要等委托就位（``dealPending``），
            //: 结果落位后的第一帧也不会闪出完整结果画面。
            if (root.motionEnabled && (root.form.dealCards ?? []).length > 0) {
                root.dealVisibleCards = [];
                root.dealPending = true;
            }
            root.scheduleDeal();
        } else if (!root.form.state.hasResults) {
            if (root._hadResults) {
                resultsSurface.cancelFlick();
                resultsSurface.contentY = resultsSurface.originY;
            }
            root._hadResults = false;
            root.dealPending = false;
        }
    }
    function cardOpacity(index) {
        if (!root.form.state.hasResults || root.form.state.scanning)
            return 0;
        if (root.dealPending || root.dealRunning)
            return root.dealVisibleCards[index] ? 1 : 0;
        return 1;
    }
    function requestClear() {
        // 发牌还没翻完时与 Widgets 一样直接清空，不播半截收牌。
        if (!root.motionEnabled || root.dealRunning || root.returnAnimation
                || !root.form.state.hasResults || root.form.state.scanning) {
            root._dealGeneration += 1;
            root.finishDeal();
            root.form.request("clear");
            return;
        }
        const records = root.dealRecords();
        root._dealGeneration += 1;
        // 清空结果会切回查找版面，必须先隐藏页头，避免标题透过收牌时的卡缝。
        root.returnAnimation = records.length > 0;
        root.form.request("clear");
        if (!root.returnAnimation)
            return;
        Qt.callLater(function() {
            if (!root.returnAnimation)
                return;
            const centre = root.stageCentre();
            dealLayer.startReturn(records, centre.x, centre.y,
                                  root.cardWidth, root.cardHeight);
        });
    }
    function finishDeal() {
        if (root.dealRunning || root.returnAnimation) {
            root.dealRunning = false;
            dealLayer.cancel();
        }
        root.dealVisibleCards = [];
        root.dealPending = false;
        root.returnAnimation = false;
        //: 发牌被取消/收起后流程也要离开 DEALING：否则 Quick 会停在“卡片还不能点”。
        if (root.form.dealFinished !== undefined)
            root.form.dealFinished();
    }
    onMotionEnabledChanged: {
        if (!root.motionEnabled) {
            root.finishDeal();
            if (root.form.finishPendingScan !== undefined)
                root.form.finishPendingScan();
        }
    }
    onVisibleChanged: {
        if (!visible) {
            resultsSurface.cancelFlick();
            resultsSurface.returnToBounds();
            root.finishDeal();
            if (root.form.finishPendingScan !== undefined)
                root.form.finishPendingScan();
        }
    }
    Connections {
        target: root.form
        ignoreUnknownSignals: true
        function onChanged() { root.syncDealState(); }
    }

    // ---- 页头：有结果时整块让位 ------------------------------------------------
    Label {
        id: titleLabel
        objectName: "discoveryTitle"
        x: root.bandX
        y: root.headerTop
        width: root.bandWidth
        height: root.titleHeight
        visible: root.scanControlsVisible
        text: qsTr("仪表配置")
        //: 页面标题字号来自 ``font_page_title``（28pt），与 Widgets 的
        //: ``QLabel[role="pageTitle"]`` 同值；字体族显式给出，避免 QML 默认字体不同。
        font.family: "Microsoft YaHei UI"
        font.pointSize: root.theme.fontPageTitle
        font.weight: Font.Bold
        color: root.theme.text
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        //: 查找中只淡出文字、保留高度：按钮与等待牌堆因此不会上下跳。
        opacity: root.form.state.scanning ? 0 : 1
        Behavior on opacity {
            enabled: root.motionEnabled
            NumberAnimation { duration: root.theme.motionDataMs }
        }
    }

    Row {
        id: scanRow
        anchors.horizontalCenter: parent.horizontalCenter
        y: root.scanRowTop
        height: root.scanRowHeight
        spacing: 8
        visible: root.scanControlsVisible
        opacity: root.form.state.scanning ? 0 : 1

        Label {
            anchors.verticalCenter: parent.verticalCenter
            text: qsTr("扫描网段:")
            color: root.theme.text
            //: QSS ``QLabel[role="fieldLabel"]``：12pt、600 字重、正文色。
            font.pointSize: root.theme.fontField
            font.weight: Font.DemiBold
        }
        ConfigField {
            objectName: "scanSubnetInput"
            //: 与 Widgets 的 ``subnet_edit.sizeHint()`` 同宽（160×36）：整行随后在页面
            //: 居中，因此“扫描网段/扫描方式”两个标签也落在 Widgets 的同一坐标上。
            //: 字号取 ``QWidget#deviceDiscoveryPanel QLineEdit`` 的 12pt（而不是通用 9.5）。
            width: 160
            height: parent.height
            theme: root.theme
            font.pointSize: root.theme.fontField
            //: Widgets 的 QLineEdit 除了 QSS 的 ``padding: 5px 9px``，还会给光标留一点
            //: 行内余量：实测文字起笔落在描边内侧 14px 处；QML 的 TextField 在 9 上还有
            //: 2px 默认偏移，因此补到 12 才落在同一个像素列。
            leftPadding: 12
            rightPadding: 9
            text: root.form.state.subnet
            enabled: root.form.state.ready && !root.form.state.scanning
            selectByMouse: true
            verticalAlignment: TextInput.AlignVCenter
            onTextEdited: root.form.editSubnet(text)
        }
        //: 与 Widgets 的 ``row.addSpacing(16)`` 同值：QBoxLayout 的 spacing 8 会再叠一层，
        //: 因此两段之间的实际间隔是 24（8 + 16），输入框与下拉框的落点因此一致。
        Item { width: 8; height: 1 }
        Label {
            anchors.verticalCenter: parent.verticalCenter
            text: qsTr("扫描方式:")
            color: root.theme.text
            font.pointSize: root.theme.fontField
            font.weight: Font.DemiBold
        }
        ConfigComboBox {
            objectName: "scanMode"
            width: 218
            height: parent.height
            //: Widgets 的 ``mode_combo`` 是 218×36（sizeHint 与固定尺寸同值），字号同样
            //: 取 12pt，右内边距留给 11px 的 chevron（QSS 的 ``padding: 5px 30px 5px 9px``）。
            theme: root.theme
            font.pointSize: root.theme.fontField
            //: Widgets 的 QComboBox 在 QSS 的 ``padding: 5px 30px 5px 9px`` 之外，文字还从
            //: 内容矩形起笔；QML 的 ComboBox 在 ``leftPadding`` 之上另有 1px 默认偏移，
            //: 因此写 10，两端文字才落在同一个像素列。
            leftPadding: 10
            rightPadding: 30
            model: root.form.modes
            currentIndex: root.form.state.mode
            enabled: root.form.state.ready && !root.form.state.scanning
            onActivated: index => root.form.chooseMode(index)
        }
    }

    Label {
        id: hintLabel
        objectName: "discoveryScanHint"
        x: root.bandX
        y: root.hintTop
        width: root.bandWidth
        visible: root.scanControlsVisible
        text: root.form.state.hint
        wrapMode: Text.Wrap
        horizontalAlignment: Text.AlignHCenter
        color: root.form.state.mode === 0 ? root.theme.warning
            : root.theme.text_secondary
        //: QSS ``QLabel[role="note"]`` 是正文 9.5pt（不是 8.5 的小字）。
        font.pointSize: root.theme.fontBody
        textFormat: Text.PlainText
        opacity: root.form.state.scanning ? 0 : 1
    }

    //: “返回欢迎页”是页头最下面的一行蓝色下划线小字（Widgets 的 link 变体）。
    //: 居中位置取整：Widgets 的布局把 640 中心两侧的半个像素进位到 613，这里同样
    //: 进到同一个像素列，文字抗锯齿才落在同一点。
    Text {
        id: welcomeLink
        objectName: "discoveryWelcome"
        x: Math.round((parent.width - width) / 2)
        y: root.linkTop
        text: qsTr("返回欢迎页")
        visible: root.scanControlsVisible
        color: hover.containsMouse ? root.theme.primary_pressed : root.theme.primary
        font.pointSize: root.theme.fontSmall
        font.underline: true
        opacity: root.form.state.scanning ? 0 : 1
        MouseArea {
            id: hover
            anchors.fill: parent
            anchors.margins: -4
            hoverEnabled: true
            cursorShape: root.form.state.editable ? Qt.PointingHandCursor : Qt.ArrowCursor
            enabled: root.form.state.editable && !root.form.state.scanning
                && root.form.state.registering !== true
            onClicked: root.form.request("welcome")
        }
    }

    // ---- 结果区（无外框：卡片与按钮直接落在页面底色上） -------------------------
    Item {
        id: resultsBox
        objectName: "discoveryResultsBox"
        x: root.bandX
        y: root.resultsTop
        width: root.bandWidth
        height: root.resultsHeight

        // 卡片区：贴着结果区上沿，按列居中；超过两行时在片区内部滚动。
        Flickable {
            id: resultsSurface
            objectName: "discoveryDevices"
            x: root.innerMargin + root.gridMargin
            y: root.innerMargin + root.gridMargin
            width: resultsBox.width - 2 * (root.innerMargin + root.gridMargin)
            height: Math.max(0, root.visibleCardsHeight - 2 * root.gridMargin)
            visible: root.form.state.hasResults
            contentWidth: width
            contentHeight: root.cardRows * root.cardHeight
                + Math.max(0, root.cardRows - 1) * root.cardGap
            interactive: contentHeight > height
            boundsBehavior: Flickable.StopAtBounds
            clip: true
            ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }

            Repeater {
                id: cardRepeater
                model: root.form
                delegate: Item {
                    id: cardWrapper
                    required property int index
                    required property string key
                    required property string code
                    required property string description
                    required property string address
                    required property string status
                    required property string detail
                    required property url picture
                    required property bool selectable
                    required property bool selected
                    required property bool registrable
                    required property string modelSupportStatus
                    required property string modelSupportReason
                    required property string modelSupportText
                    objectName: "discovered_" + key
                    readonly property int row: Math.floor(index / root.columnCount)
                    readonly property int column: index % root.columnCount
                    readonly property int itemsInRow: Math.min(root.columnCount,
                        cardRepeater.count - row * root.columnCount)
                    readonly property real rowWidth: itemsInRow * root.cardWidth
                        + (itemsInRow - 1) * root.cardGap
                    width: root.cardWidth
                    height: root.cardHeight
                    x: (resultsSurface.width - rowWidth) / 2
                        + column * (root.cardWidth + root.cardGap)
                    y: row * (root.cardHeight + root.cardGap)
                    //: 发牌翻到哪张才显示哪张（Widgets 的 ``card_revealed`` 同一条路径）；
                    //: 发牌结束或没有发牌时全部可见。
                    opacity: root.cardOpacity(cardWrapper.index)

                    DiscoveryDeviceCard {
                        anchors.fill: parent
                        theme: root.theme
                        cardScale: root.cardScale
                        code: cardWrapper.code
                        model: cardWrapper.description.split(" · ")[0] ?? ""
                        role: cardWrapper.description.split(" · ")
                            .slice(1).join(" · ")
                        address: cardWrapper.address
                        status: cardWrapper.status
                        detail: cardWrapper.detail
                        picture: cardWrapper.picture
                        selected: cardWrapper.selected
                        selectable: cardWrapper.selectable
                        registrable: cardWrapper.registrable
                        registerEnabled: root.form.state.registerAvailable === true
                        modelSupportStatus: cardWrapper.modelSupportStatus
                        modelSupportReason: cardWrapper.modelSupportReason
                        modelSupportText: cardWrapper.modelSupportText
                        cardEnabled: root.form.state.editable
                            && !root.form.state.scanning && !root.dealRunning
                            && !root.dealPending
                        onActivated: root.form.select(cardWrapper.key,
                                                      !cardWrapper.selected)
                        onRegisterRequested: root.form.openRegister(cardWrapper.key)
                    }
                }
            }
        }

        // “查找设备”卡片 / 扫描期间的等待牌堆：共用同一个圆心，两者互斥。
        Item {
            id: scanStage
            objectName: "discoveryScanStage"
            anchors.horizontalCenter: parent.horizontalCenter
            y: root.cardTop
            width: root.cardWidth
            height: root.cardHeight
            visible: root.scanControlsVisible

            ScanPrompt {
                //: 与 Widgets 一致：未查找时按钮是“查找设备”（discoveryScan），
                //: 扫描期间卡片收走，同一个名字落在下面的“停止扫描”上。
                objectName: root.form.state.scanning
                    ? "discoveryScanStart" : "discoveryScan"
                anchors.centerIn: parent
                theme: root.theme
                motionEnabled: root.motionEnabled
                visible: !root.form.state.scanning
                enabled: root.form.state.ready && root.form.state.registering !== true
                onClicked: root.form.request("scan")
            }
            //: 扫描期间的“停止扫描”：与 Widgets 一样占着“查找设备”卡片那一格
            //: （牌堆盖在它上面，牌面本身不接鼠标），点它就是取消这一轮查找。
            MeasurementButton {
                objectName: root.form.state.scanning
                    ? "discoveryScan" : "discoveryScanStop"
                theme: root.theme
                anchors.fill: parent
                text: qsTr("停止扫描")
                visible: root.form.state.scanning
                onClicked: root.form.request("stop")
            }
            Item {
                id: waitDeck
                objectName: "discoveryWaitDeck"
                anchors.centerIn: parent
                width: root.theme.waitStackWidth
                height: root.theme.waitStackHeight
                visible: root.form.state.scanning
                //: 等待牌堆走共享场景的同一套时间轴：牌堆的姿态由
                //: ``presentation.qt.scan_card_scene.wait_poses_at`` 给出，摊开、停顿、
                //: 捻牌、叠回的每一刻与共享绘制保持一致。QML 只推进“走到第几毫秒”。
                //:
                //: 这是“正在查找”的进度指示，不是装饰动效：Widgets 的牌堆也没有开关，
                //: 因此它照常播放。``clockRunning`` 只给宿主（截图、低动效环境）把画面
                //: 停在某一帧用的，不影响正常使用。
                property real elapsed: 0
                property bool clockRunning: true
                NumberAnimation on elapsed {
                    from: 0
                    to: root.theme.motionWaitCycleMs
                    duration: root.theme.motionWaitCycleMs
                    loops: Animation.Infinite
                    running: waitDeck.visible && waitDeck.clockRunning
                }
                WaitDeckPainted {
                    anchors.fill: parent
                    elapsedMs: waitDeck.elapsed
                }
            }
        }

        // 状态行：“正在查找设备 …”与失败原因/提示共用这一行。
        Label {
            objectName: "discoveryStatus"
            x: root.innerMargin
            width: resultsBox.width - 2 * root.innerMargin
            y: root.form.state.hasResults ? root.resultStatusTop : root.statusTop
            height: root.statusHeight
            visible: root.statusHeight > 0 && !root.dealRunning
                && !root.dealPending && !root.returnAnimation
            text: root.form.state.scanning
                ? (root.form.state.status.length > 0 ? root.form.state.status
                   : qsTr("正在查找设备 …"))
                : root.form.state.status
            //: 与 Widgets 的 ``QLabel[role="hint"]`` 同色：扫描中与结果/空态提示都是次要
            //: 文字色，不是警示色（基线里空态提示也因此是灰蓝，而不是橙色）。
            color: root.theme.text_secondary
            font.pointSize: root.theme.fontSmall
            wrapMode: Text.Wrap
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            textFormat: Text.PlainText
        }

        // ---- 动作行（不随卡片区滚动） ------------------------------------------
        Item {
            id: actionBar
            objectName: "discoveryActionsRow"
            x: root.innerMargin
            y: root.actionsTop
            width: resultsBox.width - 2 * root.innerMargin
            height: root.actionRowHeight
            //: Widgets 在发牌/翻牌期间把动作行与状态行一起藏起来，翻完最后一张才出现。
            opacity: root.dealRunning || root.dealPending ? 0 : 1
            enabled: !root.dealRunning && !root.dealPending

            ActionPill {
                id: selectAllPill
                objectName: "discoverySelectAll"
                theme: root.theme
                visible: root.form.state.selectable
                outline: true
                cardEnabled: root.form.state.editable
                    && !root.form.state.allSelected
                text: qsTr("全选")
                //: Widgets 的 ``QHBoxLayout`` 整组居中时把 .5 像素进位到整数；这里同样
                //: 取整，按钮的整数矩形才与 Widgets 落在同一个像素列（543 / 639）。
                x: Math.round((parent.width - (width + 10 + applyPill.width)) / 2)
                anchors.verticalCenter: parent.verticalCenter
                onClicked: root.form.request("all")
            }
            ActionPill {
                id: applyPill
                objectName: "discoveryApply"
                theme: root.theme
                visible: root.form.state.selectable
                cardEnabled: root.form.state.editable && root.form.state.selected
                text: qsTr("下一步")
                x: selectAllPill.x + selectAllPill.width + 10
                anchors.verticalCenter: parent.verticalCenter
                onClicked: root.form.request("apply")
            }
            MeasurementButton {
                objectName: "discoveryClear"
                theme: root.theme
                //: Widgets 的“返回”是 ``variant="ghost"`` 的蓝色文字按钮（``set_button_variant``），
                //: 因此这里同样声明 ghost，文字才与 Widgets 一样是主色蓝。
                ghost: true
                text: qsTr("返回")
                visible: root.form.state.hasResults
                enabled: root.form.state.editable
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                onClicked: root.requestClear()
            }
        }
    }

    // ---- 显式登记对话框：只通过 session 选角色、预览与确认 --------------------
    Loader {
        id: registerDialogLayer
        objectName: "discoveryRegisterDialogLayer"
        anchors.fill: parent
        z: 30
        active: root.form.registerDialogOpen === true
        sourceComponent: Item {
            anchors.fill: parent
            Rectangle {
                anchors.fill: parent
                color: "#66000000"
            }
            Rectangle {
                anchors.centerIn: parent
                width: Math.min(520, parent.width - 32)
                height: Math.min(360, parent.height - 32)
                color: root.theme.canvas
                radius: root.theme.radiusSoft
                border.width: 1
                border.color: root.theme.border_strong
                DiscoveryRegisterDialog {
                    objectName: "discoveryRegisterDialog"
                    anchors.fill: parent
                    form: root.form
                    theme: root.theme
                }
            }
        }
    }

    // ---- 发牌 / 收牌覆盖层：铺满页面，坐标与结果卡片同一套 ------------------
    //: 等待牌堆走完一整轮（牌堆复原）才让挂起的扫描结论落位；与共享场景的
    //: 等待周期 ``motionWaitCycleMs`` 保持同一条时间轴。
    Timer {
        id: waitCycleTimer
        interval: root.theme.motionWaitCycleMs
        repeat: true
        running: root.form.state.scanning
        onTriggered: {
            if (root.form.waitCycleFinished !== undefined)
                root.form.waitCycleFinished();
        }
    }
    CardDealPainted {
        id: dealLayer
        objectName: "discoveryDeal"
        anchors.fill: parent
        z: 20
        visible: root.dealRunning || root.returnAnimation
        onCardRevealed: function(index) {
            const next = root.dealVisibleCards.slice();
            next[index] = true;
            root.dealVisibleCards = next;
        }
        onFinished: {
            root.dealRunning = false;
            root.dealVisibleCards = [];
            root.returnAnimation = false;
            //: 与 ``CardDealPainted.finished`` 语义对应：翻完最后一张，流程才
            //: 进入可交互（收牌结束时流程已经在 IDLE，这里是一步空操作）。
            if (root.form.dealFinished !== undefined)
                root.form.dealFinished();
        }
    }
    //: 从排布页返回时结果还在：这是已有画面，不再重播一次发牌。
    Component.onCompleted: {
        root._hadResults = root.form.state.hasResults && !root.form.state.scanning;
    }
}
