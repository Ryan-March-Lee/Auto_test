pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 仪表配置页：与 Widgets 入口 ``instrument_setup_page`` 同一版式与动效。
//
// 版面自上而下：页头（居中大标题 + 扫描网段/扫描方式一行 + 提示 + “返回欢迎页”链接）、
// 结果区（“查找设备”卡片按钮或等待牌堆、仪器卡片、状态行）、底部动作行（全选 /
// 应用设备并继续居中，清除结果贴右端）。页头在查找中淡出文字但保留高度，有结果后
// 整块让位（与 Widgets 的 _set_header_hidden 一致）。
//
// 仪器卡片用与 Widgets 同一份卡片资产（InstrumentCard.qml：190×252、8px 圆角、1px 边），
// 按列数居中排布、最多两行，多了在卡片区内部滚动。
Item {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true

    Rectangle {
        anchors.fill: parent
        color: root.theme.canvas
    }

    //: 与 device_cards.CARD_WIDTH / CARD_HEIGHT / CARD_MIN_WIDTH 同一份卡片尺寸。
    readonly property int cardWidth: 190
    readonly property int cardHeight: 252
    readonly property int cardMinWidth: 160
    readonly property int cardGap: 10
    readonly property int maxColumns: 6
    readonly property int contentWidth: Math.min(theme.contentWidth, width - 32)
    readonly property int columnCount: Math.max(1, Math.min(root.maxColumns,
        Math.floor((contentWidth + cardGap) / (cardMinWidth + cardGap))))
    readonly property real cardScale: Math.min(1,
        Math.max(cardMinWidth, (contentWidth - cardGap * (columnCount - 1)) / columnCount) / cardWidth)
    readonly property int rowHeight: Math.round(cardHeight * cardScale)
    readonly property int resultRows: Math.max(0, Math.ceil(cardRepeater.count / columnCount))
    //: 卡片区最多按两行算（与 Widgets 的 _RESULTS_BOX_ROWS 一致），多了在内部滚动。
    readonly property int visibleRows: Math.min(2, Math.max(1, resultRows))
    readonly property int cardsHeight: visibleRows * rowHeight + (visibleRows - 1) * cardGap
    //: 页头文字在查找中淡出（高度保留），有结果后整块让位。
    readonly property real headerOpacity: root.form.state.scanning ? 0
        : root.form.state.hasResults ? 0 : 1

    function cardRect(key, destination) {
        for (let i = 0; i < cardRepeater.count; ++i) {
            const card = cardRepeater.itemAt(i);
            if (card && card.objectName === "discovered_" + key)
                return card.mapToItem(destination, Qt.rect(0, 0, card.width, card.height));
        }
        return Qt.rect(root.width / 2 - cardWidth / 2, root.height / 2 - cardHeight / 2,
                       cardWidth, cardHeight);
    }

    ColumnLayout {
        id: pageLayout
        anchors.fill: parent
        anchors.leftMargin: 16
        anchors.rightMargin: 16
        anchors.topMargin: 8
        anchors.bottomMargin: 8
        spacing: 0

        // ---- 页头 -----------------------------------------------------------
        ColumnLayout {
            Layout.fillWidth: true
            Layout.maximumWidth: root.contentWidth
            Layout.alignment: Qt.AlignHCenter
            visible: !root.form.state.hasResults
            spacing: 0
            opacity: root.headerOpacity
            //: 页头文字淡出时只关掉输入（网段 / 扫描方式自带 enabled 绑定），“返回欢迎页”
            //: 仍要能点：扫描中可以退出，与 Widgets 的返回链接一致。

            Label {
                Layout.alignment: Qt.AlignHCenter
                Layout.topMargin: 8
                text: qsTr("仪表配置")
                font.pointSize: root.theme.fontPageTitle
                font.weight: Font.Bold
                color: root.theme.text
            }
            //: 标题与扫描区之间的固定留白（.ui 的 titleSpacer = 24）。
            Item { Layout.preferredHeight: 24 }

            RowLayout {
                Layout.alignment: Qt.AlignHCenter
                spacing: 8
                Label {
                    text: qsTr("扫描网段:")
                    color: root.theme.text
                    font.pointSize: root.theme.fontField
                    font.weight: Font.DemiBold
                }
                TextField {
                    objectName: "scanSubnetInput"
                    Layout.preferredWidth: 200
                    Layout.preferredHeight: 32
                    text: root.form.state.subnet
                    enabled: root.form.state.ready && !root.form.state.scanning
                    selectByMouse: true
                    font.pointSize: root.theme.fontField
                    onTextEdited: root.form.editSubnet(text)
                    background: Rectangle {
                        radius: root.theme.radiusControl
                        color: root.theme.surface_sunken
                        border.width: parent.activeFocus ? 2 : 1
                        border.color: parent.activeFocus ? root.theme.primary
                            : root.theme.border
                    }
                }
                Item { Layout.preferredWidth: 8 }
                Label {
                    text: qsTr("扫描方式:")
                    color: root.theme.text
                    font.pointSize: root.theme.fontField
                    font.weight: Font.DemiBold
                }
                ComboBox {
                    objectName: "scanMode"
                    Layout.preferredWidth: 190
                    model: root.form.modes
                    currentIndex: root.form.state.mode
                    enabled: root.form.state.ready && !root.form.state.scanning
                    onActivated: index => root.form.chooseMode(index)
                }
            }
            Item { Layout.preferredHeight: 18 }
            Label {
                Layout.alignment: Qt.AlignHCenter
                Layout.maximumWidth: parent.width
                text: root.form.state.hint
                wrapMode: Text.Wrap
                horizontalAlignment: Text.AlignHCenter
                //: 模拟模式用警示色，真实扫描用次级文字色（与 mode_hint 的 tone 一致）。
                color: root.form.state.mode === 0 ? root.theme.warning : root.theme.text_secondary
                font.pointSize: root.theme.fontBody
                textFormat: Text.PlainText
            }
            Item { Layout.preferredHeight: 34 }
            // “返回欢迎页”是扫描提示正下方的一行蓝色下划线小字（.ui 的 link variant）。
            Button {
                id: welcomeLink
                objectName: "discoveryWelcome"
                Layout.alignment: Qt.AlignHCenter
                text: qsTr("返回欢迎页")
                flat: true
                padding: 0
                hoverEnabled: true
                focusPolicy: Qt.StrongFocus
                font.pointSize: root.theme.fontSmall
                font.weight: Font.Medium
                font.underline: true
                //: 文字链接也要有 24px 的可点区域：只按字形高度时它只有十几像素高。
                implicitHeight: Math.max(24, welcomeLabel.implicitHeight)
                contentItem: Text {
                    id: welcomeLabel
                    text: welcomeLink.text
                    font: welcomeLink.font
                    color: welcomeLink.down ? root.theme.primary_pressed
                         : welcomeLink.hovered ? root.theme.primary_hover : root.theme.primary
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                }
                background: Rectangle { color: "transparent" }
                onClicked: root.form.request("welcome")
            }
        }

        // ---- 结果区 ---------------------------------------------------------
        Item {
            id: resultsArea
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.topMargin: root.form.state.hasResults ? 0 : 8

            // 仪器卡片：按列数居中排布，最多两行在结果区里，多了在卡片区内部滚动。
            Flickable {
                id: resultsSurface
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                width: parent.width
                height: root.form.state.hasResults ? root.cardsHeight : 0
                visible: root.form.state.hasResults
                contentWidth: width
                contentHeight: cardGrid.height
                interactive: cardGrid.height > height
                boundsBehavior: Flickable.StopAtBounds
                clip: true
                ScrollBar.vertical: ScrollBar { }

                Item {
                    id: cardGrid
                    objectName: "discoveryDevices"
                    width: resultsSurface.width
                    height: root.resultRows > 0 ? root.resultRows * root.rowHeight
                        + (root.resultRows - 1) * root.cardGap : 0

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
                            readonly property real rowWidth: itemsInRow * root.cardWidth * root.cardScale
                                + (itemsInRow - 1) * root.cardGap
                            readonly property real rowLeft: (cardGrid.width - rowWidth) / 2
                            readonly property real finalX: rowLeft + column
                                * (root.cardWidth * root.cardScale + root.cardGap)
                            readonly property real finalY: row * (root.rowHeight + root.cardGap)
                            width: root.cardWidth * root.cardScale
                            height: root.rowHeight
                            x: finalX
                            y: finalY
                            //: 卡片按 Widgets 的发牌 / 翻牌节奏淡入（关闭动效时时长近似为 0）。
                            opacity: root.form.state.scanning ? 0 : 1
                            Behavior on opacity {
                                enabled: root.motionEnabled
                                NumberAnimation {
                                    duration: root.theme.motionDataMs
                                    easing.type: Easing.OutCubic
                                }
                            }

                            InstrumentCard {
                                anchors.fill: parent
                                theme: root.theme
                                cardScale: root.cardScale
                                code: cardWrapper.code
                                model: cardWrapper.description.split(" · ")[0] ?? ""
                                role: cardWrapper.description.split(" · ").slice(1).join(" · ")
                                address: cardWrapper.address
                                status: cardWrapper.status
                                detail: cardWrapper.detail
                                picture: cardWrapper.picture
                                selected: cardWrapper.selected
                                selectable: cardWrapper.selectable
                                enabled: root.form.state.editable && !root.form.state.scanning
                                mutedPicture: cardWrapper.selectable && !cardWrapper.selected
                                onActivated: root.form.select(cardWrapper.key, !cardWrapper.selected)
                            }
                        }
                    }
                }
            }

            // “查找设备”卡片按钮 / 扫描期间的等待牌堆：同一个位置，两者互斥。
            Item {
                id: scanStage
                anchors.horizontalCenter: parent.horizontalCenter
                anchors.top: parent.top
                anchors.topMargin: root.form.state.hasResults ? 0 : 16
                //: 卡片与牌堆按可用高度等比收窄：窗口矮时整块牌堆仍完整落在结果区里，
                //: “停止扫描”不会被裁到窗口外。
                readonly property real desiredHeight: root.form.state.scanning
                    ? 340 : root.cardHeight
                readonly property real fitScale: Math.min(1, Math.max(0.45,
                    (parent.height - 32) / desiredHeight))
                width: 420 * fitScale
                height: desiredHeight * fitScale
                visible: !root.form.state.hasResults

                ScanPromptCard {
                    //: 与 Widgets 一致：未查找时按钮是“查找设备”（discoveryScan），扫描期间
                    //: 卡片收走，同一个名字落在下面的“停止扫描”上。
                    objectName: root.form.state.scanning ? "discoveryScanStart" : "discoveryScan"
                    anchors.centerIn: parent
                    theme: root.theme
                    motionEnabled: root.motionEnabled
                    visible: !root.form.state.scanning
                    scale: scanStage.fitScale
                    onClicked: root.form.request("scan")
                }
                //: 扫描期间的“停止扫描”：压在牌堆下方，可点即取消。
                MeasurementButton {
                    objectName: root.form.state.scanning ? "discoveryScan" : "discoveryScanStop"
                    theme: root.theme
                    anchors.horizontalCenter: parent.horizontalCenter
                    anchors.bottom: parent.bottom
                    anchors.bottomMargin: 4
                    text: qsTr("停止扫描")
                    visible: root.form.state.scanning
                    //: 牌堆是后声明的兄弟项，不给按钮抬高一层就会被牌面盖住。
                    z: 2
                    onClicked: root.form.request("stop")
                }
                Item {
                    id: waitDeck
                    objectName: "discoveryWaitDeck"
                    anchors.centerIn: parent
                    width: 420
                    height: 340
                    visible: root.form.state.scanning
                    //: 与 Widgets 的 ScanWaitStack 同一套时间轴：摊开 520ms、停 720ms、
                    //: 叠回 520ms、再停 380ms（一轮 2140ms）。
                    property real spread: 0
                    SequentialAnimation on spread {
                        running: waitDeck.visible && root.motionEnabled
                        loops: Animation.Infinite
                        NumberAnimation {
                            to: 1
                            duration: 520
                            easing.type: Easing.InOutCubic
                        }
                        PauseAnimation { duration: 720 }
                        NumberAnimation {
                            to: 0
                            duration: 520
                            easing.type: Easing.InOutCubic
                        }
                        PauseAnimation { duration: 380 }
                        onStopped: waitDeck.spread = 0
                    }
                    Repeater {
                        model: 7
                        delegate: Rectangle {
                            required property int index
                            width: root.cardWidth
                            height: root.cardHeight
                            x: (parent.width - width) / 2 + (index - 3) * 28 * waitDeck.spread
                            y: (parent.height - height) / 2
                                + Math.abs(index - 3) * 5 * waitDeck.spread
                            transformOrigin: Item.Bottom
                            //: 扇形每张 5.2°（Widgets 的 WAIT_FAN_STEP_DEG）。
                            rotation: (index - 3) * 5.2 * waitDeck.spread
                            radius: root.theme.radiusCard
                            //: 牌背取 Widgets 同一组绿色光子色：顶部深绿、其余靛蓝压暗。
                            border.width: 1
                            border.color: index === 6 ? "#1F8B75" : "#526070"
                            color: index === 6 ? "#101827" : (index % 2 ? "#F6FAFF" : "#E9F1FB")
                            opacity: 1 - index * 0.06
                            z: index
                        }
                    }
                }
            }
        }

        // 扫描状态行：紧贴牌堆下方；“正在查找设备 …”与失败原因共用这一行。
        Label {
            Layout.alignment: Qt.AlignHCenter
            Layout.maximumWidth: root.contentWidth
            Layout.topMargin: 6
            visible: root.form.state.scanning || root.form.state.status.length > 0
            text: root.form.state.scanning
                ? (root.form.state.status.length > 0 ? root.form.state.status
                   : qsTr("正在查找设备 …"))
                : root.form.state.status
            color: root.form.state.scanning ? root.theme.text_secondary : root.theme.warning
            font.pointSize: root.theme.fontSmall
            wrapMode: Text.Wrap
            horizontalAlignment: Text.AlignHCenter
            textFormat: Text.PlainText
        }

        // ---- 结果区动作行（常驻版面，不随卡片区滚动） --------------------------
        Item {
            id: actionBar
            Layout.fillWidth: true
            Layout.preferredHeight: 42
            Layout.topMargin: 8

            MeasurementButton {
                id: selectAll
                objectName: "discoverySelectAll"
                theme: root.theme
                text: qsTr("全选")
                visible: root.form.state.selectable
                enabled: root.form.state.editable && !root.form.state.allSelected
                anchors.verticalCenter: parent.verticalCenter
                // 与 Widgets 一致：居中的动作组是“全选 + 应用设备并继续”。
                x: (parent.width - (width + 10 + applyButton.width)) / 2
                onClicked: root.form.request("all")
            }
            MeasurementButton {
                id: applyButton
                objectName: "discoveryApply"
                theme: root.theme
                text: qsTr("应用设备并继续")
                visible: root.form.state.selectable
                enabled: root.form.state.editable && root.form.state.selected
                anchors.verticalCenter: parent.verticalCenter
                x: selectAll.x + selectAll.width + 10
                highlighted: true
                onClicked: root.form.request("apply")
            }
            MeasurementButton {
                objectName: "discoveryClear"
                theme: root.theme
                text: qsTr("清除结果")
                visible: root.form.state.hasResults
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                onClicked: root.form.request("clear")
            }
        }
    }
}
