pragma ComponentBehavior: Bound
import QtQuick

Item {
    id: effect
    required property var tokens
    required property bool motionEnabled
    property var cards: []
    property real progress: 0
    property bool backdrop: false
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
        visible: effect.backdrop && effect.running
        color: effect.tokens.canvas
        opacity: effect.progress <= 0.6
            ? 1 : Math.max(0, (1 - effect.progress) / 0.4)
    }
    Repeater {
        model: effect.cards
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
