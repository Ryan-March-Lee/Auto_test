pragma ComponentBehavior: Bound
import QtQuick
import ParityCard 1.0

Item {
    id: effect
    required property bool motionEnabled
    property var cards: []
    property real progress: 0
    //: 电源排布 → 电源配置：卡片用真实通道卡面展开，画布底色与 Widgets 同一条
    //: 时间轴；不再画一张与真实卡片无关的白底占位。
    property bool powerMorph: false
    property bool reverse: false
    property real rackScale: 1
    property int moveDuration: 700
    property int easingType: Easing.OutCubic
    readonly property bool running: motion.running
    objectName: "wizardCardTransition"
    visible: running
    z: 2
    signal finished()

    function finish() {
        const hadCards = cards.length > 0;
        cards = [];
        motion.stop();
        progress = 1;
        if (hadCards)
            finished();
    }
    function play(records, options) {
        finish();
        if (!motionEnabled || records.length === 0)
            return;
        const settings = options ?? {};
        powerMorph = settings.powerMorph ?? false;
        reverse = settings.reverse ?? false;
        rackScale = settings.rackScale ?? 1;
        moveDuration = settings.duration ?? 700;
        easingType = settings.easingType ?? Easing.OutCubic;
        cards = records;
        progress = 0;
        motion.start();
    }
    onMotionEnabledChanged: if (!motionEnabled) finish()
    onWidthChanged: finish()
    onHeightChanged: finish()

    NumberAnimation {
        id: motion
        objectName: "wizardCardFlightClock"
        target: effect
        property: "progress"
        from: 0
        to: 1
        duration: effect.moveDuration
        easing.type: effect.easingType
        onFinished: effect.finish()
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
    RackCardFlightPainted {
        anchors.fill: parent
        objectName: "wizardRackFlight"
        visible: !effect.powerMorph && effect.running
        progress: effect.progress
        cards: effect.powerMorph ? [] : effect.cards
        scene: ({ scale: effect.rackScale, reverse: effect.reverse })
    }
}
