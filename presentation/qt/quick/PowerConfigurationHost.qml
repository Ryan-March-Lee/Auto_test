pragma ComponentBehavior: Bound
import QtQuick
import ParityCard 1.0

// 电源配置步骤的混合窗口宿主视图：把共享的 PowerConfigurationForm 与
// WizardCardTransition 组合起来，排布页的电源卡片以同一张通道卡面展开到卡片墙。
Item {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true
    property var morphRequest: ({})
    property bool morphPending: false
    property bool morphActive: false
    property int morphToken: 0
    readonly property bool introReady: page.introReady
    readonly property bool cardIntroActive: page.cardIntroActive
    objectName: "powerConfigurationHostView"

    function playMorph(request) {
        const starts = request && request.starts ? request.starts : ({})
        const token = request && request.token ? request.token : 0
        root.morphToken = token
        root.morphPending = true
        root.morphActive = false
        page.beginCardIntro()
        Qt.callLater(function() {
            if (!root.morphPending || root.morphToken !== token)
                return
            const supplies = root.form.supplies
            const cards = []
            for (let i = 0; i < supplies.length; ++i) {
                const supply = supplies[i]
                const start = starts[supply]
                if (!start)
                    continue
                const target = page.cardRect(supply, cardTransition)
                if (!target || target.width <= 0 || target.height <= 0)
                    continue
                const device = root.form.devices[supply] ?? ({})
                cards.push({
                    supply: supply,
                    label: device.label || supply,
                    device: device,
                    from: start,
                    to: target
                })
            }
            if (cards.length === 0) {
                root.finishMorphNow()
                return
            }
            root.morphPending = false
            root.morphActive = true
            cardTransition.play(cards, {
                powerMorph: true,
                duration: root.theme.powerCardMorphMs,
                easingType: Easing.InOutCubic
            })
            if (!cardTransition.running) {
                root.morphActive = false
                if (typeof root.form.morphFinished === "function")
                    root.form.morphFinished()
            }
        })
    }
    function finishMorphNow() {
        const wasRunning = root.morphPending || root.morphActive
        root.morphPending = false
        root.morphActive = false
        cardTransition.finish()
        page.settleCardIntro()
        if (wasRunning && typeof root.form.morphFinished === "function")
            root.form.morphFinished()
    }
    function settleIntro() {
        page.settleCardIntro()
    }
    function cardRect(supply) {
        return page.cardRect(supply, cardTransition)
    }
    onMorphRequestChanged: {
        if (root.morphRequest && root.morphRequest.starts)
            root.playMorph(root.morphRequest)
    }
    onMotionEnabledChanged: if (!root.motionEnabled) finishMorphNow()
    onWidthChanged: if (root.morphActive || root.morphPending) finishMorphNow()
    onHeightChanged: if (root.morphActive || root.morphPending) finishMorphNow()

    PowerConfigurationForm {
        id: page
        anchors.fill: parent
        form: root.form
        theme: root.theme
        motionEnabled: root.motionEnabled
        expectCardIntro: false
        resetScrollOnEntry: false
    }
    WizardCardTransition {
        id: cardTransition
        anchors.fill: parent
        objectName: "powerCardTransition"
        motionEnabled: root.motionEnabled
        onFinished: {
            const wasRunning = root.morphActive || root.morphPending
            root.morphPending = false
            root.morphActive = false
            page.completeCardIntro()
            if (wasRunning && typeof root.form.morphFinished === "function")
                root.form.morphFinished()
        }
    }
}
