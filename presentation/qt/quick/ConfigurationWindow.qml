pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

ApplicationWindow {
    id: root
    required property var wizard
    required property var welcomeForm
    required property var discoveryForm
    required property var rackForm
    required property var testForm
    required property var powerForm
    required property var snapshotForm
    required property var snapshotNameForm
    required property var tokens
    required property var closeBinding
    required property var workspaceForm
    objectName: "configurationWindow"
    title: "PA自动测试系统 v1.0"
    visible: false
    color: tokens.canvas

    onClosing: function(closeEvent) { closeHandler.handleClosing(closeEvent); }
    WindowCloseHandler {
        id: closeHandler
        targetWindow: root
        closeBinding: root.closeBinding
        onFailed: message => root.wizard.reportCloseError(message)
    }

    property var pendingCards: []
    property int transitionGeneration: 0
    property string transitionSource: ""
    property string transitionKind: ""
    property var transitionTarget: null
    property string priorPage: "welcome"
    property bool pendingPowerMorph: false
    property bool rackEntryMotion: false

    function pageItem(page: string): var {
        if (page === "discovery") return discoveryView.item;
        if (page === "rack") return rackView.item;
        if (page === "power") return powerView.item;
        return null;
    }

    function cardRect(page: string, item: var, card: var): rect {
        if (page === "discovery")
            return item.cardRect(card.key, cardTransition);
        if (page === "rack" && card.role !== "power_supply")
            return item.instrumentRect(card.role, cardTransition);
        return item.cardRect(card.supply, cardTransition);
    }

    function captureCards(previous: string, next: string) {
        cardTransition.finish();
        ++transitionGeneration;
        pendingCards = [];
        transitionKind = "";
        transitionTarget = null;
        pendingPowerMorph = false;
        rackEntryMotion = false;
        const rackDiscovery = previous === "discovery" && next === "rack"
                           || previous === "rack" && next === "discovery";
        const rackPower = previous === "rack" && next === "power";
        if (!wizard.motionEnabled || (!rackDiscovery && !rackPower))
            return;
        const source = pageItem(previous);
        if (!source)
            return;
        transitionKind = rackDiscovery
            ? (previous === "rack" ? "rackReturn" : "rack")
            : "power";
        pendingPowerMorph = transitionKind === "power";
        rackEntryMotion = transitionKind === "rack";
        const cards = rackDiscovery ? discoveryForm.selectedCards
            : rackForm.state.slots.filter(Boolean).map(supply => ({
                label: supply, role: "power_supply", supply: supply,
                device: root.powerForm.devices[supply] ?? ({})
            }));
        transitionSource = previous;
        pendingCards = cards.map(card => ({card: card, from: cardRect(previous, source, card)}));
    }

    function finishPageChange() {
        if (pendingCards.length === 0)
            return;
        const generation = transitionGeneration;
        const kind = root.transitionKind;
        Qt.callLater(function() {
            if (generation !== root.transitionGeneration || !root.wizard.motionEnabled)
                return;
            const next = root.wizard.page;
            const target = root.pageItem(next);
            if (target) {
                if (kind === "power" && typeof target.beginCardIntro === "function")
                    target.beginCardIntro();
                root.transitionTarget = target;
                cardTransition.play(root.pendingCards.map(entry => ({
                    label: entry.card.label,
                    role: entry.card.role,
                    picture: entry.card.picture ?? "",
                    supply: entry.card.supply ?? "",
                    device: entry.card.device ?? ({}),
                    from: entry.from,
                    to: root.cardRect(next, target, entry.card)
                })), {
                    duration: kind === "power"
                        ? root.tokens.powerCardMorphMs : root.tokens.rackTransitionMs,
                    easingType: kind === "power"
                        ? Easing.InOutCubic : Easing.OutCubic,
                    backdrop: kind === "power",
                    powerMorph: kind === "power"
                });
            }
            root.pendingCards = [];
            root.pendingPowerMorph = false;
        });
    }

    function completeTransition() {
        root.rackEntryMotion = false;
        const target = root.transitionTarget;
        const kind = root.transitionKind;
        root.transitionTarget = null;
        root.transitionKind = "";
        if (kind === "power" && target
                && typeof target.completeCardIntro === "function")
            target.completeCardIntro();
    }

    Connections {
        target: root.wizard
        ignoreUnknownSignals: true
        function onPageLeaving(previous, next) {
            root.priorPage = previous;
            root.captureCards(previous, next);
        }
        function onPageChanged() { root.finishPageChange(); }
    }
    WizardCardTransition {
        id: cardTransition
        anchors.fill: parent
        tokens: root.tokens
        motionEnabled: root.wizard.motionEnabled
        onFinished: root.completeTransition()
    }

    Welcome {
        anchors.fill: parent
        visible: root.wizard.page === "welcome"
        form: root.welcomeForm
        theme: root.tokens
        motionEnabled: root.wizard.motionEnabled
    }
    Loader {
        id: discoveryView
        anchors.fill: parent
        active: root.wizard.page === "discovery"
        sourceComponent: DeviceDiscovery {
            form: root.discoveryForm
            theme: root.tokens
            motionEnabled: root.wizard.motionEnabled
        }
    }
    Loader {
        id: rackView
        anchors.fill: parent
        active: root.wizard.page === "rack"
        sourceComponent: RackOverview {
            form: root.rackForm
            theme: root.tokens
            motionEnabled: root.wizard.motionEnabled
            restoreOnly: root.priorPage === "power"
            entryMotion: root.rackEntryMotion
        }
    }
    Loader {
        id: powerView
        anchors.fill: parent
        active: root.wizard.page === "power"
        sourceComponent: PowerConfigurationForm {
            form: root.powerForm
            theme: root.tokens
            motionEnabled: root.wizard.motionEnabled
            expectCardIntro: root.pendingPowerMorph
        }
    }
    Loader {
        anchors.fill: parent
        active: root.wizard.page === "test"
        sourceComponent: TestConfigurationPage {
            form: root.testForm
            theme: root.tokens
            workspace: root.workspaceForm
            wizard: root.wizard
        }
    }
    Loader {
        anchors.fill: parent
        active: root.workspaceForm !== null && root.workspaceForm.active
        sourceComponent: MeasurementWorkspace {
            workspace: root.workspaceForm
            theme: root.tokens
            wizard: root.wizard
        }
    }
    Loader {
        active: root.workspaceForm !== null
        sourceComponent: MeasurementDialogs {
            workspace: root.workspaceForm
            theme: root.tokens
            windowWidth: root.width
            windowHeight: root.height
        }
    }
    MeasurementButton {
        objectName: "wizardMotion"
        anchors.top: parent.top
        anchors.right: parent.right
        anchors.margins: 12
        theme: root.tokens
        //: 欢迎页保持整页背景；工作台另有顶栏。只在后续向导页面显示悬浮开关。
        visible: root.wizard.page !== "welcome" && root.wizard.page !== "test"
            && (root.workspaceForm === null || !root.workspaceForm.active)
        text: root.wizard.motionEnabled ? "关闭动效" : "开启动效"
        onClicked: root.wizard.motionEnabled = !root.wizard.motionEnabled
    }
    Label {
        objectName: "wizardMessage"
        anchors.top: parent.top
        anchors.horizontalCenter: parent.horizontalCenter
        width: Math.min(parent.width - 24, 560)
        text: root.wizard.message
        visible: text.length > 0 && (root.workspaceForm === null || !root.workspaceForm.active)
        wrapMode: Text.Wrap
        textFormat: Text.PlainText
        padding: 10
        color: root.tokens.text
        background: Rectangle { color: root.tokens.surface }
    }
    Popup {
        id: snapshotPicker
        anchors.centerIn: Overlay.overlay
        width: Math.min(560, root.width - 24)
        height: Math.min(400, root.height - 24)
        padding: 0
        modal: true
        focus: true
        visible: root.wizard.snapshotPickerOpen
        closePolicy: Popup.CloseOnEscape
        onClosed: root.wizard.dismissSnapshotPicker()
        contentItem: ConfigurationSnapshotPicker { form: root.snapshotForm; theme: root.tokens }
    }
    Popup {
        anchors.centerIn: Overlay.overlay
        width: Math.min(440, root.width - 24)
        height: 130
        padding: 0
        modal: true
        focus: true
        visible: root.wizard.snapshotNameOpen
        closePolicy: Popup.CloseOnEscape
        onClosed: root.wizard.dismissSnapshotName()
        contentItem: Loader {
            active: root.wizard.snapshotNameOpen
            sourceComponent: ConfigurationSnapshotName { form: root.snapshotNameForm; theme: root.tokens }
        }
    }
    Dialog {
        objectName: "wizardCloseConfirmation"
        anchors.centerIn: Overlay.overlay
        title: "退出"
        modal: true
        visible: root.wizard.closeConfirmationOpen
        onAccepted: root.wizard.confirmClose(true)
        onRejected: root.wizard.confirmClose(false)
        Label {
            text: "当前操作尚未结束，确定停止并退出吗？"
            color: root.tokens.text
        }
        footer: RowLayout {
            Item { Layout.fillWidth: true }
            MeasurementButton {
                objectName: "confirmWizardClose"
                theme: root.tokens
                text: "退出"
                onClicked: root.wizard.confirmClose(true)
            }
            MeasurementButton {
                objectName: "cancelWizardClose"
                theme: root.tokens
                text: "取消"
                onClicked: root.wizard.confirmClose(false)
            }
        }
    }
}
