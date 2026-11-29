pragma ComponentBehavior: Bound
import QtQuick

Item {
    id: effect
    required property var tokens
    required property bool motionEnabled
    property var cards: []
    property real progress: 0
    readonly property bool running: motion.running
    objectName: "wizardCardTransition"
    visible: running
    z: 2

    function finish() {
        motion.stop();
        progress = 1;
        cards = [];
    }
    function play(records) {
        finish();
        if (!motionEnabled || records.length === 0)
            return;
        cards = records;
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
        duration: Math.min(740, 420 + 40 * (effect.cards.length - 1))
        onFinished: effect.finish()
    }
    Repeater {
        model: effect.cards
        delegate: Rectangle {
            id: card
            required property var modelData
            required property int index
            readonly property real t: Math.max(0, Math.min(1, (effect.progress - index * 0.035) / 0.72))
            readonly property real position: 1 - Math.pow(1 - t, 3)
            x: modelData.from.x + (modelData.to.x - modelData.from.x) * position
            y: modelData.from.y + (modelData.to.y - modelData.from.y) * position
            width: modelData.from.width + (modelData.to.width - modelData.from.width) * position
            height: modelData.from.height + (modelData.to.height - modelData.from.height) * position
            rotation: modelData.tilt * Math.sin(Math.PI * t)
            opacity: Math.min(1, (1 - effect.progress) * 7)
            radius: 6
            border.color: effect.tokens.primary
            color: t < 0.35 ? effect.tokens.primary_soft : effect.tokens.surface
            Image {
                anchors.fill: parent
                anchors.margins: 5
                source: card.modelData.picture ?? ""
                fillMode: Image.PreserveAspectFit
                visible: source.toString().length > 0
                opacity: Math.max(0, card.t)
            }
            Text {
                anchors.centerIn: parent
                color: effect.tokens.text
                text: card.modelData.label
                textFormat: Text.PlainText
                font.bold: true
                opacity: card.t
                style: Text.Outline
                styleColor: effect.tokens.surface
            }
        }
    }
}
