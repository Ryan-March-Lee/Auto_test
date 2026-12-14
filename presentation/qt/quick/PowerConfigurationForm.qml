pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 电源配置页：与 Widgets 入口 ``power_configuration_page`` 同一版式与卡片资产。
//
// 版心宽 ``theme.contentWidth``、左右 24 / 上 12 / 下 16 的页边距，页首只有居中大标题
// （pageTitle 28pt）；卡片墙按九宫格（每行 3 张）居中排布电源通道卡片，卡片尺寸 440×186、
// 间距 22（与 ``power_card_wall._CARD_GAP`` 一致），整体按可用宽度等比收窄。
Rectangle {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true
    color: theme.canvas

    //: 排布页的电源卡片展开完成后，标题与底部导航再淡入（Widgets 的 180ms
    //: ``_INTRO_FADE_MS``）。卡片展开期间卡面墙先藏起来，覆盖层落位后再交给真实卡片。
    property real introProgress: 1
    property bool cardIntroActive: false
    //: 从排布页切进来时，覆盖层马上接管卡片；页面第一帧就不要先闪出标题与卡片墙。
    property bool expectCardIntro: false
    property bool resetScrollOnEntry: false
    readonly property bool introReady: root.introProgress >= 1 - 1e-6

    function resetScroll() {
        const flickable = scroller.contentItem as Flickable;
        if (flickable) {
            flickable.cancelFlick();
            flickable.contentY = flickable.originY;
        }
    }
    function beginCardIntro() {
        if (!root.motionEnabled) {
            root.cardIntroActive = false;
            root.introProgress = 1;
            return;
        }
        root.resetScroll();
        introFade.stop();
        root.cardIntroActive = true;
        root.introProgress = 0;
    }
    function completeCardIntro() {
        root.cardIntroActive = false;
        if (!root.motionEnabled) {
            introFade.stop();
            root.introProgress = 1;
            return;
        }
        if (root.introReady)
            return;
        introFade.restart();
    }
    onVisibleChanged: {
        if (!visible) {
            introFade.stop();
            root.cardIntroActive = false;
            root.introProgress = 1;
        } else {
            if (root.expectCardIntro && root.motionEnabled)
                root.beginCardIntro();
            else if (root.resetScrollOnEntry)
                root.resetScroll();
        }
    }
    onMotionEnabledChanged: {
        if (!root.motionEnabled) {
            introFade.stop();
            root.cardIntroActive = false;
            root.introProgress = 1;
        }
    }
    NumberAnimation {
        id: introFade
        target: root
        property: "introProgress"
        from: 0
        to: 1
        duration: root.theme.powerIntroFadeMs
        easing.type: Easing.OutCubic
    }

    //: 与 power_card_model.py 的 POWER_CARD_WIDTH / POWER_CARD_HEIGHT、
    //: power_card_wall._CARD_GAP / _SIDE_MARGIN / _SHADOW_PAD 一致。
    readonly property int cardWidth: root.theme.powerCardWidth
    readonly property int cardHeight: root.theme.powerCardHeight
    readonly property int cardGap: root.theme.powerCardGap
    readonly property int cardColumns: root.theme.powerCardColumns
    //: 卡片墙两侧留白与每张卡片外圈的投影余量（Widgets 的 ``_SIDE_MARGIN`` /
    //: ``_SHADOW_PAD``），QML 墙面的缩窄比例因此与 Widgets 相同。
    readonly property int wallSideMargin: 16
    readonly property int wallShadowPad: 8

    readonly property int occupiedCount: root.form.supplies.length
    readonly property int minRow: root._minSlotRow()
    readonly property int maxRow: root._maxSlotRow()
    readonly property int minColumn: root._minSlotColumn()
    readonly property int maxColumn: root._maxSlotColumn()
    readonly property int columns: Math.max(1, maxColumn - minColumn + 1)
    readonly property int rows: Math.max(1, maxRow - minRow + 1)
    //: 卡片墙的实际宽度：Widgets 的 ``PowerCardWall`` 铺满滚动区内容（体列右侧只留 4px）。
    readonly property real wallWidth: Math.max(1, scroller.availableWidth - 4)
    //: 缩窄比例：Widgets 的 ``power_card_wall._layout_for_width`` 同一公式
    //: （墙面宽度扣掉两侧留白与列间距，再按自然宽度取 min(1.0, …)）。
    readonly property real cardScale: Math.min(1,
        Math.max(0.35, (root.wallWidth
                        - 2 * root.wallSideMargin
                        - (root.columns - 1) * root.cardGap)
                       / (root.columns * root.cardWidth)))

    function _slotFor(supply, fallback) {
        const slot = root.form.devices[supply]?.slot;
        return typeof slot === "number" && slot > 0 ? slot - 1 : fallback;
    }
    function _minSlotRow() {
        let value = root.cardColumns - 1;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.min(value, Math.floor(root._slotFor(root.form.supplies[i], i) / root.cardColumns));
        return root.form.supplies.length ? value : 0;
    }
    function _maxSlotRow() {
        let value = 0;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.max(value, Math.floor(root._slotFor(root.form.supplies[i], i) / root.cardColumns));
        return value;
    }
    function _minSlotColumn() {
        let value = root.cardColumns - 1;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.min(value, root._slotFor(root.form.supplies[i], i) % root.cardColumns);
        return root.form.supplies.length ? value : 0;
    }
    function _maxSlotColumn() {
        let value = 0;
        for (let i = 0; i < root.form.supplies.length; ++i)
            value = Math.max(value, root._slotFor(root.form.supplies[i], i) % root.cardColumns);
        return value;
    }
    function cardRect(supply, destination) {
        const card = supplyCards.itemAt(root.form.supplies.indexOf(supply));
        return card ? card.mapToItem(destination, Qt.rect(0, 0, card.width, card.height))
                    : Qt.rect(root.width / 2 - 100, root.height / 2 - 50, 200, 100);
    }

    //: Widgets 的版心：内容列最宽 ``theme.contentWidth``（1180）并在页面里居中，
    //: 列内再留 24 / 12 / 24 / 16 的边距；页面 1280 宽时内容落在 74..1206。
    Item {
        id: contentColumn
        anchors.centerIn: parent
        width: Math.min(root.theme.contentWidth, root.width)
        height: parent.height

    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24
        anchors.rightMargin: 24
        anchors.topMargin: 12
        anchors.bottomMargin: 16
        spacing: 10

        Label {
            text: qsTr("电源配置")
            objectName: "powerTitle"
            Layout.alignment: Qt.AlignHCenter
            font.pointSize: root.theme.fontPageTitle
            font.weight: Font.Bold
            color: root.theme.text
            opacity: root.introProgress
        }
        ScrollView {
            id: scroller
            objectName: "powerScrollView"
            Layout.fillWidth: true
            Layout.fillHeight: true
            contentWidth: availableWidth
            contentHeight: scrollContent.height
            clip: true
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            //: 只读提示在滚动内容里、卡片墙上方，与 Widgets 的 ``read_only_notice``
            //: 同处（Widgets 把它放在 ``inner`` 布局内，卡片墙之前）。
            Column {
                id: scrollContent
                width: root.wallWidth
                spacing: 12

                Label {
                    objectName: "powerReadOnlyNotice"
                    width: parent.width
                    //: QLabel 的一行行高比本 Label 的隐式高度大 2 个逻辑像素（字体度量差）；
                    //: 补上这 2px，只读态下卡片墙的布局像素才与 Widgets 一致。
                    height: implicitHeight + 2
                    //: 独立向导的会话给出原因原文，混合宿主给出已带前缀的文本；
                    //: 视图统一成 Widgets 的「当前配置只读：<原因>」，两条入口显示一致。
                    readonly property string readOnlyReason:
                        root.form.state.readOnly.replace("当前配置只读：", "")
                    text: readOnlyReason.length > 0
                        ? qsTr("当前配置只读：") + readOnlyReason : ""
                    visible: text.length > 0
                    wrapMode: Text.Wrap
                    color: root.theme.warning
                    font.pointSize: root.theme.fontSmall
                    textFormat: Text.PlainText
                }

                Item {
                    id: cardWall
                    //: 卡片展开期间覆盖层接管画面；真实卡片墙等覆盖层落位后再出现，
                    //: 与 Widgets 的 ``set_paint_enabled(False)`` 一致。
                    opacity: root.cardIntroActive ? 0 : 1
                    enabled: !root.cardIntroActive
                    //: 墙面铺满滚动区（右侧让出 4px，与 Widgets 的 ``inner.setContentsMargins(0,0,4,0)``
                    //: 一致）；缩放比例与卡片位置都按这条宽度算。
                    width: root.wallWidth
                    x: 0
                    height: 2 * root.wallShadowPad
                        + root.rows * (root.cardHeight * root.cardScale)
                        + (root.rows - 1) * root.cardGap

                    //: 每张卡片外圈那层柔和投影由卡片自己的两层轮廓画，不另设占位。

                    Repeater {
                        id: supplyCards
                        model: root.form.supplies
                        delegate: Item {
                            id: wrapper
                            required property int index
                            required property string modelData
                            objectName: "powerCard_" + modelData
                            readonly property int slot: root._slotFor(modelData, index)
                            readonly property int row:
                                Math.floor(slot / root.cardColumns) - root.minRow
                            readonly property int column:
                                slot % root.cardColumns - root.minColumn
                            readonly property var device: root.form.devices[modelData]
                            width: root.cardWidth * root.cardScale
                            height: root.cardHeight * root.cardScale
                            x: (cardWall.width - root.columns * width
                                - (root.columns - 1) * root.cardGap) / 2
                                + column * (width + root.cardGap)
                            y: root.wallShadowPad + row * (height + root.cardGap)

                            //: 投影：与 Widgets 的 ``_paint_card_shadow`` 同一组三层轮廓
                            //: （外扩 1.5 / 3 / 4.5，下移 1 / 2 / 3，透明度 0.05 / 0.04 / 0.03）。
                            Repeater {
                                model: [
                                    {grow: 1.5, drop: 1.0, alpha: 0.05},
                                    {grow: 3.0, drop: 2.0, alpha: 0.04},
                                    {grow: 4.5, drop: 3.0, alpha: 0.03}
                                ]
                                delegate: Rectangle {
                                    required property var modelData
                                    x: -modelData.grow * root.cardScale
                                    y: (-modelData.grow + modelData.drop) * root.cardScale
                                    width: wrapper.width + 2 * modelData.grow * root.cardScale
                                    height: wrapper.height + 2 * modelData.grow * root.cardScale
                                    radius: (root.theme.powerCardRadius + modelData.grow)
                                        * root.cardScale
                                    color: "#0F172A"
                                    opacity: modelData.alpha
                                }
                            }

                            PowerSupplyCard {
                                anchors.fill: parent
                                theme: root.theme
                                form: root.form
                                supply: wrapper.modelData
                                device: wrapper.device
                                scaleFactor: root.cardScale
                                motionEnabled: root.motionEnabled
                            }
                        }
                    }
                }
            }
        }
        Label {
            Layout.fillWidth: true
            text: root.form.state.error
            visible: text.length > 0
            wrapMode: Text.Wrap
            color: root.theme.danger
            font.pointSize: root.theme.fontSmall
            textFormat: Text.PlainText
        }
        RowLayout {
            Layout.fillWidth: true
            objectName: "powerActions"
            spacing: 10
            opacity: root.introProgress
            MeasurementButton {
                objectName: "powerBack"
                theme: root.theme
                text: root.form.state.backText ?? qsTr("上一步")
                visible: root.form.state.back
                enabled: root.introReady && root.form.state.navigable
                onClicked: root.form.request("back")
            }
            Item { Layout.fillWidth: true }
            MeasurementButton {
                objectName: "powerNext"
                theme: root.theme
                text: qsTr("下一步")
                highlighted: true
                enabled: root.introReady && root.form.state.navigable && !root.cardIntroActive
                onClicked: root.form.request("next")
            }
        }
    }
    }
}
