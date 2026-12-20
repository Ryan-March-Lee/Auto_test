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
    property string transitionKind: ""
    property var transitionTarget: null
    property string priorPage: "welcome"
    property bool pendingPowerMorph: false
    property bool rackEntryMotion: false
    property bool rackReturning: false
    // Keep visited forms alive within this session, as the Widgets page stack does.
    property bool discoveryVisited: false
    property bool powerVisited: false
    property bool testVisited: false

    function returnFromRack() {
        if (rackReturning)
            return;
        if (!wizard.motionEnabled || !rackForm.state.editable
                || discoveryForm.selectedCards.length === 0) {
            rackForm.request("back");
            return;
        }
        root.settlePendingTransition();
        cardTransition.finish();
        rackReturning = true;
        const source = rackView.item;
        const target = discoveryView.item;
        if (!source || !target) {
            rackReturning = false;
            rackForm.request("back");
            return;
        }
        transitionKind = "rackReturn";
        cardTransition.play(discoveryForm.selectedCards.map(card => {
            const from = root.cardRect("rack", source, card);
            const to = root.cardRect("discovery", target, card);
            return root.flightRecord(card, from, to, to);
        }), {duration: tokens.rackTransitionMs, reverse: true, rackScale: source.sceneScale});
    }

    function flightRecord(card, from, to, discoveryRect) {
        return { label: card.label, role: card.role, roleLabel: card.roleLabel ?? "",
            model: card.model ?? "", address: card.address ?? "", status: card.status ?? "",
            selectable: card.selectable ?? false, picture: card.picture ?? "",
            supply: card.supply ?? "", device: card.device ?? ({}),
            from: from, to: to, discoveryRect: discoveryRect };
    }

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
        // A page change requested outside the flight must win over its pending Back.
        if (rackReturning) {
            rackReturning = false;
            transitionKind = "";
        }
        cardTransition.finish();
        ++transitionGeneration;
        pendingCards = [];
        transitionKind = "";
        transitionTarget = null;
        pendingPowerMorph = false;
        rackEntryMotion = false;
        const rackDiscovery = previous === "discovery" && next === "rack";
        const rackPower = previous === "rack" && next === "power";
        if (!wizard.motionEnabled || (!rackDiscovery && !rackPower))
            return;
        const source = pageItem(previous);
        if (!source)
            return;
        transitionKind = rackDiscovery ? "rack" : "power";
        pendingPowerMorph = transitionKind === "power";
        const cards = rackDiscovery ? discoveryForm.selectedCards
            : rackForm.state.slots.filter(Boolean).map(supply => ({
                label: supply, role: "power_supply", supply: supply,
                device: root.powerForm.devices[supply] ?? ({})
            }));
        pendingCards = cards.map(card => ({card: card, from: cardRect(previous, source, card)}));
        rackEntryMotion = rackDiscovery && pendingCards.length > 0;
    }

    function finishPageChange() {
        if (pendingCards.length === 0)
            return;
        const generation = transitionGeneration;
        const kind = root.transitionKind;
        Qt.callLater(function() {
            if (generation !== root.transitionGeneration)
                return;
            const next = root.wizard.page;
            const target = root.pageItem(next);
            const cards = root.pendingCards;
            root.pendingCards = [];
            root.pendingPowerMorph = false;
            if (target) {
                if (kind === "power" && typeof target.beginCardIntro === "function")
                    target.beginCardIntro();
                root.transitionTarget = target;
                cardTransition.play(cards.map(entry => root.flightRecord(
                    entry.card, entry.from, root.cardRect(next, target, entry.card), entry.from)), {
                    duration: kind === "power"
                        ? root.tokens.powerCardMorphMs : root.tokens.rackTransitionMs,
                    easingType: kind === "power"
                        ? Easing.InOutCubic : Easing.OutCubic,
                    powerMorph: kind === "power",
                    rackScale: kind === "rack" ? target.sceneScale : 1
                });
            } else {
                root.completeTransition();
            }
        });
    }

    function settlePendingTransition() {
        // A disabled animation can arrive before the queued overlay has started.
        if (root.pendingCards.length === 0)
            return;
        ++root.transitionGeneration;
        root.pendingCards = [];
        root.pendingPowerMorph = false;
        root.transitionTarget = root.pageItem(root.wizard.page);
        root.completeTransition();
    }

    function completeTransition() {
        root.rackEntryMotion = false;
        const target = root.transitionTarget;
        const kind = root.transitionKind;
        root.transitionTarget = null;
        root.transitionKind = "";
        if (kind === "rackReturn" && root.rackReturning) {
            root.rackForm.request("back");
            root.rackReturning = false;
        }
        if (kind === "rack" && target)
            target.completeFlight();
        if (kind === "power" && target
                && typeof target.completeCardIntro === "function")
            target.completeCardIntro();
    }

    Connections {
        target: root.wizard
        ignoreUnknownSignals: true
        function onPageLeaving(previous, next) {
            if (next === "welcome") {
                root.discoveryVisited = false;
                root.powerVisited = false;
                root.testVisited = false;
            } else {
                if (previous === "discovery") root.discoveryVisited = true;
                if (previous === "power") root.powerVisited = true;
                if (previous === "test") root.testVisited = true;
            }
            root.priorPage = previous;
            root.captureCards(previous, next);
        }
        function onPageChanged() { root.finishPageChange(); }
        function onMotionChanged() {
            if (!root.wizard.motionEnabled)
                root.settlePendingTransition();
        }
    }
    WizardCardTransition {
        id: cardTransition
        anchors.fill: parent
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
        active: root.wizard.page === "discovery" || root.discoveryVisited || root.rackReturning
        visible: root.wizard.page === "discovery"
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
            externalFlight: true
            flightProgress: cardTransition.progress
            returning: root.rackReturning
            onBackRequested: root.returnFromRack()
        }
    }
    Loader {
        id: powerView
        anchors.fill: parent
        active: root.wizard.page === "power" || root.powerVisited
        visible: root.wizard.page === "power"
        sourceComponent: PowerConfigurationForm {
            form: root.powerForm
            theme: root.tokens
            motionEnabled: root.wizard.motionEnabled
            expectCardIntro: root.pendingPowerMorph
            resetScrollOnEntry: root.priorPage === "rack"
        }
    }
    Loader {
        anchors.fill: parent
        active: root.wizard.page === "test" || root.testVisited
        visible: root.wizard.page === "test"
        sourceComponent: TestConfigurationFormPage {
            form: root.testForm
            theme: root.tokens
            workspace: root.workspaceForm
            wizard: root.wizard
        }
    }
    Loader {
        anchors.fill: parent
        active: root.workspaceForm !== null && root.workspaceForm.active
        sourceComponent: WorkspaceSurface {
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
            && (root.wizard.page !== "rack" || root.wizard.motionEnabled)
            && (root.workspaceForm === null || !root.workspaceForm.active)
        text: root.wizard.motionEnabled ? "关闭动效" : "开启动效"
        onClicked: root.wizard.motionEnabled = !root.wizard.motionEnabled
    }
    Label {
        objectName: "wizardMessage"
        anchors.top: configurationRebuildPrompt.visible ? configurationRebuildPrompt.bottom : parent.top
        anchors.topMargin: configurationRebuildPrompt.visible ? 8 : 0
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
    Rectangle {
        id: configurationRebuildPrompt
        objectName: "configurationRebuildPrompt"
        visible: root.wizard.configurationRebuildRequired
        anchors.top: parent.top
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.topMargin: 12
        width: Math.min(parent.width - 24, 720)
        height: rebuildColumn.implicitHeight + 24
        z: 20
        radius: root.tokens.radiusControl
        color: root.tokens.surface
        border.width: 1
        border.color: root.tokens.border_strong
        ColumnLayout {
            id: rebuildColumn
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: 12
            spacing: 8
            Label {
                objectName: "configurationRebuildText"
                Layout.fillWidth: true
                text: "配置版本 1.0 已停止支持，当前配置只读；可按当前模板重新创建（重建前会备份原文件到 config_backups/）。"
                color: root.tokens.text
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
            }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                MeasurementButton {
                    objectName: "configurationRebuildButton"
                    theme: root.tokens
                    highlighted: true
                    text: "按当前模板重新创建"
                    onClicked: root.wizard.rebuildConfigurationFromTemplate()
                }
            }
        }
    }
    MeasurementButton {
        objectName: "migrationEntryButton"
        anchors.top: parent.top
        anchors.left: parent.left
        anchors.margins: 12
        z: 20
        theme: root.tokens
        text: "配置升级预览"
        visible: root.wizard.migrationPending
        enabled: root.wizard.migrationPending
        onClicked: root.wizard.requestConfigurationMigrationPreview()
    }
    Dialog {
        objectName: "configurationMigrationDialog"
        anchors.centerIn: Overlay.overlay
        width: Math.min(640, root.width - 24)
        height: Math.min(560, root.height - 24)
        modal: true
        focus: true
        visible: root.wizard.migrationPending
        closePolicy: Popup.NoAutoClose
        title: "配置升级预览"
        contentItem: ColumnLayout {
            spacing: 8
            Label {
                objectName: "migrationSummaryText"
                Layout.fillWidth: true
                text: root.wizard.migrationSummary
                color: root.tokens.text
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
            }
            Label {
                objectName: "migrationPreservedText"
                Layout.fillWidth: true
                text: "保留字段：" + root.wizard.migrationPreservedText
                color: root.tokens.text
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
            }
            Label {
                objectName: "migrationChangesText"
                Layout.fillWidth: true
                Layout.maximumHeight: 160
                text: root.wizard.migrationChangesText
                color: root.tokens.text
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
            }
            CheckBox {
                id: migrationPowerReferenceConfirm
                objectName: "migrationPowerReferenceConfirm"
                visible: root.wizard.migrationNeedsPowerReferenceConfirm
                text: "确认迁移后的功率参考为 DUT 输入"
                palette.text: root.tokens.text
            }
            Label {
                objectName: "migrationConfirmationText"
                Layout.fillWidth: true
                visible: root.wizard.migrationNeedsPowerReferenceConfirm
                text: root.wizard.migrationConfirmationText
                color: root.tokens.text
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
            }
            TextField {
                id: migrationMaxInputPowerField
                objectName: "migrationMaxInputPowerField"
                visible: root.wizard.migrationNeedsMaxInputPower
                placeholderText: "驱动最大输入功率（dBm）"
                selectByMouse: true
                palette.text: root.tokens.text
            }
            Label {
                objectName: "migrationCompletionText"
                Layout.fillWidth: true
                visible: root.wizard.migrationNeedsMaxInputPower
                text: root.wizard.migrationCompletionText
                color: root.tokens.text
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
            }
            Label {
                objectName: "migrationMessageText"
                Layout.fillWidth: true
                text: root.wizard.migrationMessage
                visible: text.length > 0
                color: root.tokens.text
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
            }
            Label {
                objectName: "migrationIssuesText"
                Layout.fillWidth: true
                text: root.wizard.migrationIssuesText
                visible: text.length > 0
                color: root.tokens.text
                wrapMode: Text.Wrap
                textFormat: Text.PlainText
            }
            Item { Layout.fillHeight: true }
        }
        footer: RowLayout {
            Item { Layout.fillWidth: true }
            MeasurementButton {
                objectName: "migrationCancelButton"
                theme: root.tokens
                text: "取消"
                onClicked: root.wizard.cancelConfigurationMigration()
            }
            MeasurementButton {
                objectName: "migrationConfirmButton"
                theme: root.tokens
                highlighted: true
                text: "确认升级"
                onClicked: root.wizard.confirmConfigurationMigration(
                    root.wizard.migrationNeedsPowerReferenceConfirm
                        ? migrationPowerReferenceConfirm.checked : false,
                    root.wizard.migrationNeedsMaxInputPower
                        ? migrationMaxInputPowerField.text : "")
            }
        }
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
