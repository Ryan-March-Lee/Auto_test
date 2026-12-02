pragma ComponentBehavior: Bound
import QtQuick
import ParityCard 1.0

Item {
    id: effect
    required property var tokens
    required property bool motionEnabled
    property var cards: []
    property real progress: 0
    property bool backdrop: false
    //: 电源排布 → 电源配置：卡片用真实通道卡面展开，画布底色与 Widgets 同一条
    //: 时间轴；不再画一张与真实卡片无关的白底占位。
    property bool powerMorph: false
    property int moveDuration: 700
    property int easingType: Easing.OutCubic
    readonly property bool running: motion.running
    objectName: "wizardCardTransition"
    visible: running
    z: 2
    signal finished()

    function finish() {
        const hadCards = cards.length > 0;
        motion.stop();
        progress = 1;
        cards = [];
        if (hadCards)
            finished();
    }
    function play(records, options) {
        finish();
        if (!motionEnabled || records.length === 0)
            return;
        const settings = options ?? {};
        cards = records;
        backdrop = settings.backdrop ?? false;
        powerMorph = settings.powerMorph ?? false;
        moveDuration = settings.duration ?? 700;
        easingType = settings.easingType ?? Easing.OutCubic;
        progress = 0;
        motion.start();
    }
    onMotionEnabledChanged: if (!motionEnabled) finish()
    onWidthChanged: finish()
    onHeightChanged: finish()

    NumberAnimation {
        id: motion
        target: effect
        property: "progress"
        from: 0
        to: 1
        duration: effect.moveDuration
        easing.type: effect.easingType
        onFinished: effect.finish()
    }
    //: 电源卡片展开时，Widgets 覆盖层用画布底色盖住真实页面，后 40% 再露出。
    Rectangle {
        anchors.fill: parent
        visible: effect.backdrop && !effect.powerMorph && effect.running
        color: effect.tokens.canvas
        opacity: effect.progress <= 0.6
            ? 1 : Math.max(0, (1 - effect.progress) / 0.4)
    }
    //: 电源卡片：真实通道卡面从排布格位拉开到卡片墙格位，与 Widgets 的
    //: ``PowerCardMorphOverlay`` 共用 ``paint_power_card_morph``；没有白底占位。
    PowerCardMorphPainted {
        anchors.fill: parent
        objectName: "wizardPowerMorph"
        visible: effect.powerMorph && effect.running
        progress: effect.progress
        cards: effect.powerMorph ? effect.cards : []
    }
    Repeater {
        model: effect.powerMorph ? [] : effect.cards
        delegate: Rectangle {
            id: card
            required property var modelData
            readonly property real position: effect.progress
            x: modelData.from.x + (modelData.to.x - modelData.from.x) * position
            y: modelData.from.y + (modelData.to.y - modelData.from.y) * position
            width: modelData.from.width
                + (modelData.to.width - modelData.from.width) * position
            height: modelData.from.height
                + (modelData.to.height - modelData.from.height) * position
            radius: 6
            border.color: effect.tokens.primary
            color: position < 0.35 ? effect.tokens.primary_soft : effect.tokens.surface
            Image {
                anchors.fill: parent
                anchors.margins: 5
                source: card.modelData.picture ?? ""
                fillMode: Image.PreserveAspectFit
                visible: source.toString().length > 0
                opacity: Math.max(0, card.position)
            }
            Text {
                anchors.centerIn: parent
                color: effect.tokens.text
                text: card.modelData.label
                textFormat: Text.PlainText
                font.bold: true
                opacity: card.position
                style: Text.Outline
                styleColor: effect.tokens.surface
            }
        }
    }
}
