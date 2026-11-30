pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic

// 仪表配置页：与 Widgets 入口 ``instrument_setup_page`` 同一版式与动效。
//
// 版面自上而下，位置逐一取自 Widgets 页面的实际量测（1280×820 时）：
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
// 仪器卡片与按钮分别用 InstrumentCard.qml / ActionPill.qml，尺寸与时间轴和
// Widgets 的 ``device_cards.InstrumentCard`` / ``action_button`` 同源。
Item {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true

    Rectangle {
        anchors.fill: parent
        color: root.theme.canvas
    }

    // ---- 版面常量（instrument_setup_page.ui + 面板实际量测） --------------------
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
    readonly property int resultsHeight: Math.max(root.innerMargin + root.cardHeight,
        Math.min(root.resultsNaturalHeight,
                 height - root.resultsTop - root.pageBottomMargin))

    // ---- 版心（Widgets 的 ``content_widget``：最大宽 ``theme.contentWidth`` 居中，
    //: 左右各留 16/12px 内边距；1280×820 时结果区因此落在 x=66、宽 1148） ------------
    readonly property real bandOuter: Math.min(root.width, root.theme.contentWidth)
    readonly property real bandX: (root.width - root.bandOuter) / 2 + 16
    readonly property real bandWidth: Math.max(0, root.bandOuter - 32)

    // ---- 卡片网格（instrument_discovery_panel 的列数与收窄规则） ----------------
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
    readonly property int actionsTop: root.form.state.hasResults
        ? root.innerMargin + root.visibleCardsHeight + root.innerSpacing
          + (root.statusHeight > 0 ? root.statusHeight + root.innerSpacing : 0)
        : root.statusTop + (root.statusHeight > 0
                            ? root.statusHeight + root.innerSpacing : 0)

    function cardRect(key, destination) {
        for (let i = 0; i < cardRepeater.count; ++i) {
            const item = cardRepeater.itemAt(i);
            if (item && item.objectName === "discovered_" + key)
                return item.mapToItem(destination,
                                      Qt.rect(0, 0, item.width, item.height));
        }
        return Qt.rect(root.width / 2 - root.cardWidth / 2,
                       root.resultsTop + root.cardTop, root.cardWidth, root.cardHeight);
    }

    // ---- 页头：有结果时整块让位 ------------------------------------------------
    Label {
        id: titleLabel
        x: root.bandX
        y: root.headerTop
        width: root.bandWidth
        height: root.titleHeight
        visible: !root.form.state.hasResults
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
        visible: !root.form.state.hasResults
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
            leftPadding: 9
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
            leftPadding: 9
            rightPadding: 30
            model: root.form.modes
            currentIndex: root.form.state.mode
            enabled: root.form.state.ready && !root.form.state.scanning
            onActivated: index => root.form.chooseMode(index)
        }
    }

    Label {
        id: hintLabel
        x: root.bandX
        y: root.hintTop
        width: root.bandWidth
        visible: !root.form.state.hasResults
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
    Text {
        id: welcomeLink
        objectName: "discoveryWelcome"
        anchors.horizontalCenter: parent.horizontalCenter
        y: root.linkTop
        text: qsTr("返回欢迎页")
        visible: !root.form.state.hasResults
        color: hover.containsMouse ? root.theme.primary_pressed : root.theme.primary
        font.pointSize: root.theme.fontSmall
        font.underline: true
        opacity: root.form.state.scanning ? 0 : 1
        MouseArea {
            id: hover
            anchors.fill: parent
            anchors.margins: -4
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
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
                    //: 卡片按 Widgets 的发牌 / 翻牌节奏淡入：与 ``DEAL_FLY_MS`` 同档。
                    opacity: root.form.state.hasResults
                        && !root.form.state.scanning ? 1 : 0
                    Behavior on opacity {
                        enabled: root.motionEnabled
                        NumberAnimation {
                            duration: root.theme.motionDealFlyMs
                            easing.type: Easing.OutCubic
                        }
                    }

                    InstrumentCard {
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
                        cardEnabled: root.form.state.editable
                            && !root.form.state.scanning
                        mutedPicture: cardWrapper.selectable && !cardWrapper.selected
                        onActivated: root.form.select(cardWrapper.key,
                                                      !cardWrapper.selected)
                    }
                }
            }
        }

        // “查找设备”卡片 / 扫描期间的等待牌堆：共用同一个圆心，两者互斥。
        Item {
            id: scanStage
            anchors.horizontalCenter: parent.horizontalCenter
            y: root.cardTop
            width: root.cardWidth
            height: root.cardHeight
            visible: !root.form.state.hasResults

            ScanPromptCard {
                //: 与 Widgets 一致：未查找时按钮是“查找设备”（discoveryScan），
                //: 扫描期间卡片收走，同一个名字落在下面的“停止扫描”上。
                objectName: root.form.state.scanning
                    ? "discoveryScanStart" : "discoveryScan"
                anchors.centerIn: parent
                theme: root.theme
                motionEnabled: root.motionEnabled
                visible: !root.form.state.scanning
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
                readonly property int cardCount: root.theme.waitStackCards
                readonly property int middle: Math.floor(cardCount / 2)
                //: 与 Widgets 的 ScanWaitStack 同一套时间轴：摊开
                //: ``motionWaitFanMs``、停 ``motionWaitHoldMs``、叠回同长，再停
                //: ``motionWaitPauseMs``。
                property real spread: 0
                SequentialAnimation on spread {
                    running: waitDeck.visible && root.motionEnabled
                    loops: Animation.Infinite
                    NumberAnimation {
                        to: 1
                        duration: root.theme.motionWaitFanMs
                        easing.type: Easing.InOutCubic
                    }
                    PauseAnimation { duration: root.theme.motionWaitHoldMs }
                    NumberAnimation {
                        to: 0
                        duration: root.theme.motionWaitFanMs
                        easing.type: Easing.InOutCubic
                    }
                    PauseAnimation { duration: root.theme.motionWaitPauseMs }
                    onStopped: waitDeck.spread = 0
                }
                Repeater {
                    model: waitDeck.cardCount
                    delegate: Item {
                        id: deckCard
                        required property int index
                        //: 最上面那张是完整光子卡面（index 0 最后落笔），其余是牌背。
                        readonly property bool topmost: deckCard.index === 0
                        //: Widgets 的 ``WAIT_FAN_PIVOT``：卡绕下方 260px 的转轴转，
                        //: 因此左右错开、上沿略低，像手里摊开的一把牌。
                        readonly property real angle:
                            (waitDeck.middle - deckCard.index)
                            * root.theme.waitFanStepDeg * waitDeck.spread
                        width: root.cardWidth
                        height: root.cardHeight
                        x: (parent.width - width) / 2
                            + root.theme.waitFanPivot * Math.sin(angle * Math.PI / 180)
                        y: (parent.height - height) / 2
                            + root.theme.waitFanPivot
                              * (1 - Math.cos(angle * Math.PI / 180))
                        rotation: deckCard.angle
                        //: Widgets 按 index 0..6 从最上面到最底下叠放：越靠后越暗
                        //: （``_WAIT_DIM`` = 0/20/36/52/66/78/90）。
                        z: waitDeck.cardCount - deckCard.index
                        //: 牌背：同样的深色卡面 + 压暗，不再是浅蓝色块。
                        Rectangle {
                            anchors.fill: parent
                            radius: root.theme.radiusCard
                            color: root.theme.photonFaceStart
                            border.width: 1
                            border.color: "transparent"
                            opacity: 1
                            Rectangle {
                                anchors.fill: parent
                                radius: root.theme.radiusCard
                                color: Qt.rgba(0, 0, 0, [0, 20, 36, 52, 66, 78, 90][
                                    Math.min(deckCard.index, 6)] / 255)
                            }
                            //: 里圈一道亮边勾出卡片轮廓（Widgets 的 1.4px 白 30% 边）。
                            Rectangle {
                                anchors.fill: parent
                                anchors.margins: 1
                                radius: root.theme.radiusCard - 1
                                color: "transparent"
                                border.width: 1.4
                                border.color: Qt.rgba(1, 1, 1, 0.30)
                            }
                            //: 贴边一道暗缝：两张深色卡叠在一起时把上面那张的轮廓压出来。
                            Rectangle {
                                anchors.fill: parent
                                radius: root.theme.radiusCard
                                color: "transparent"
                                border.width: 2
                                border.color: Qt.rgba(0, 0, 0, 120 / 255)
                            }
                        }
                        PhotonCard {
                            anchors.fill: parent
                            visible: deckCard.topmost
                            theme: root.theme
                            particlePhase: (deckCard.index * 0.13) % 1
                            //: 牌面只负责画：鼠标要穿透到下面那一格“停止扫描”按钮。
                            enabled: false
                        }
                    }
                }
            }
        }

        // 状态行：“正在查找设备 …”与失败原因/提示共用这一行。
        Label {
            objectName: "discoveryStatus"
            x: root.innerMargin
            width: resultsBox.width - 2 * root.innerMargin
            y: root.statusTop
            height: root.statusHeight
            visible: root.statusHeight > 0
            text: root.form.state.scanning
                ? (root.form.state.status.length > 0 ? root.form.state.status
                   : qsTr("正在查找设备 …"))
                : root.form.state.status
            color: root.form.state.scanning ? root.theme.text_secondary
                : root.theme.warning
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

            ActionPill {
                id: selectAllPill
                objectName: "discoverySelectAll"
                theme: root.theme
                visible: root.form.state.selectable
                outline: true
                cardEnabled: root.form.state.editable
                    && !root.form.state.allSelected
                text: qsTr("全选")
                x: (parent.width - (width + 10 + applyPill.width)) / 2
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
                text: qsTr("返回")
                visible: root.form.state.hasResults
                background: Rectangle { color: "transparent" }
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                onClicked: root.form.request("clear")
            }
        }
    }
}
