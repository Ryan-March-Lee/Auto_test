pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import ParityButton 1.0

// 独立 QML 窗口的欢迎页：与 Widgets 入口 ``welcome_page.WelcomePage`` 同一版式。
//
// 背景图铺满整页（Stretch，与 Widgets 的 drawPixmap(rect) 一致），其上叠一层自上而下
// 变淡的黑色蒙版；标题、副标题与两个模式按钮按窗口尺寸整体缩放（参考尺寸
// ``theme.welcomeReferenceWidth`` × ``theme.welcomeReferenceHeight``，缩放夹在
// ``theme.welcomeScaleMin``–``theme.welcomeScaleMax``），与 Widgets 的
// REFERENCE_SIZE / SCALE_MIN / SCALE_MAX 同源。
//
// 模式按钮复刻 ``ModeChoiceButton``：白胶囊 + 从左侧涌入并放大的圆形色块
// （``theme.motionWelcomeFillMs``，cubic-bezier(0.4, 0, 0.2, 1)），文字扫过转白、箭头在
// ``theme.motionWelcomeForegroundMs`` 内由 45° 转到 90° 并从描边圆淡成实心白圆。
// 胶囊高度、左右内边距、内容间距、箭头尺寸与阴影留白全部取 ``theme.welcome*``。
Rectangle {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true
    color: theme.readout_body

    //: 与 Widgets 的版式基准一致：参考窗口与缩放上下限都来自主题。
    readonly property real referenceWidth: root.theme.welcomeReferenceWidth
    readonly property real referenceHeight: root.theme.welcomeReferenceHeight
    readonly property real layoutScale: Math.max(root.theme.welcomeScaleMin,
        Math.min(root.theme.welcomeScaleMax,
            Math.min(width / referenceWidth, height / referenceHeight)))
    readonly property real titlePointSize: root.theme.welcomeTitlePointSize
        * layoutScale
    readonly property real subtitlePointSize: root.theme.welcomeSubtitlePointSize
        * layoutScale
    readonly property real modePointSize: root.theme.welcomeModePointSize
        * layoutScale
    readonly property real loadPointSize: root.theme.welcomeLoadPointSize
        * layoutScale

    // ---- 模式按钮（胶囊 + 扫入色块 + 箭头旋转） -----------------------------
    //: 画面整块交给 ``ModeButtonPainted``（``QQuickPaintedItem``），它内部调用 Widgets 的
    //: ``welcome_page.paint_mode_button``：投影、胶囊、扫入色块、白描边、文字与箭头都由
    //: 同一份绘制代码画出来，尺寸也取自 ``mode_button_size``。这里只把两条动效进度
    //: （``sweep`` / ``foreground``）按 Widgets 的时长与缓动推进。
    component ModeButton: MeasurementButton {
        id: modeButton
        theme: root.theme
        property real sweep: 0
        property real foregroundProgress: 0

        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        padding: 0
        implicitWidth: paintedButton.implicitWidth
        implicitHeight: paintedButton.implicitHeight

        function animateHover() {
            const target = visible && hovered ? 1 : 0;
            sweepAnimation.stop();
            foregroundAnimation.stop();
            if (!root.motionEnabled || !visible) {
                sweep = target;
                foregroundProgress = target;
                return;
            }
            sweepAnimation.duration = Math.round(
                root.theme.motionWelcomeFillMs * Math.abs(sweep - target));
            foregroundAnimation.duration = Math.round(
                root.theme.motionWelcomeForegroundMs
                * Math.abs(foregroundProgress - target));
            sweepAnimation.to = target;
            sweepAnimation.start();
            foregroundAnimation.to = target;
            foregroundAnimation.start();
        }

        onHoveredChanged: animateHover()
        onVisibleChanged: if (!visible) animateHover()
        Connections {
            target: root
            function onMotionEnabledChanged() {
                if (!root.motionEnabled)
                    modeButton.animateHover();
            }
        }

        NumberAnimation {
            id: sweepAnimation
            target: modeButton
            property: "sweep"
            duration: 700
            easing.type: Easing.BezierSpline
            // cubic-bezier(0.4, 0, 0.2, 1) 控制点：与 Widgets 的 _sweep_curve 相同。
            easing.bezierCurve: [0.4, 0, 0.2, 1, 1, 1]
        }
        NumberAnimation {
            id: foregroundAnimation
            target: modeButton
            property: "foregroundProgress"
            duration: 300
            easing.type: Easing.Linear
        }

        //: 按钮就是这张卡片：按钮控件本身不画，``background`` 只放绘制项。
        background: ModeButtonPainted {
            id: paintedButton
            anchors.fill: parent
            text: modeButton.text
            layoutScale: root.layoutScale
            sweep: modeButton.sweep
            foreground: modeButton.foregroundProgress
            pressed: modeButton.pressed
            focusVisible: modeButton.visualFocus
        }
        contentItem: Item {}

        Keys.onReturnPressed: function (event) {
            if (!event.isAutoRepeat)
                modeButton.click();
        }
        Keys.onEnterPressed: function (event) {
            if (!event.isAutoRepeat)
                modeButton.click();
        }
    }

    Image {
        anchors.fill: parent
        source: root.form.background
        // Widgets 侧是 drawPixmap(整页矩形)，即拉伸铺满；PreserveAspectCrop 会裁掉一边。
        fillMode: Image.Stretch
        cache: false
    }
    // 蒙版：与 welcome_page._MASK_STOPS 同一组位置与不透明度，顶部最深、到底部透出原图。
    Rectangle {
        anchors.fill: parent
        gradient: Gradient {
            GradientStop { position: 0.0; color: "#82000000" }
            GradientStop { position: 0.28; color: "#60000000" }
            GradientStop { position: 0.55; color: "#28000000" }
            GradientStop { position: 0.78; color: "transparent" }
            GradientStop { position: 1.0; color: "transparent" }
        }
    }

    // 版式：左右 48、上 32、下 40 的页面边距；上方 2 份、下方 5 份弹性留白，
    // 标题与按钮因此落在画面偏上的天空区域（与 Widgets 的 addStretch(2)/addStretch(5) 一致）。
    //
    // 两段留白按剩余高度显式算：Qt Quick Layouts 的 verticalStretchFactor 分配出的
    // 比例与 QVBoxLayout 的 addStretch 不同（实测 2:5 会落成约 1:5），显式按 2/7、5/7
    // 切分才能与 Widgets 的标题位置逐像素一致。
    readonly property real contentHeight: Math.max(0, height - 32 - 40)
    readonly property real fixedHeight: titleLabel.implicitHeight + 6
        + subtitleLabel.implicitHeight + 28 + buttonRow.implicitHeight + 14
        + loadButton.implicitHeight
    readonly property real freeHeight: Math.max(0, contentHeight - fixedHeight)
    readonly property real topSpace: Math.round(freeHeight * 2 / 7)

    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 48
        anchors.topMargin: 32
        anchors.rightMargin: 48
        anchors.bottomMargin: 40
        spacing: 0

        Item {
            Layout.preferredHeight: root.topSpace
            Layout.minimumHeight: 0
        }
        Label {
            id: titleLabel
            objectName: "welcomeTitle"
            Layout.fillWidth: true
            text: qsTr("功放自动测试系统")
            font.family: "Microsoft YaHei UI"
            font.pointSize: root.titlePointSize
            font.weight: Font.Bold
            color: root.theme.surface
            horizontalAlignment: Text.AlignHCenter
            leftPadding: 18
            rightPadding: 18
            topPadding: 4
            bottomPadding: 4
        }
        Item { Layout.preferredHeight: 6; Layout.minimumHeight: 6 }
        Label {
            id: subtitleLabel
            objectName: "welcomeSubtitle"
            Layout.fillWidth: true
            text: qsTr("请选择本次测试模式")
            font.family: "Microsoft YaHei UI"
            font.pointSize: root.subtitlePointSize
            color: root.theme.readout_text
            horizontalAlignment: Text.AlignHCenter
            leftPadding: 18
            rightPadding: 18
        }
        Item { Layout.preferredHeight: 28; Layout.minimumHeight: 28 }
        RowLayout {
            id: buttonRow
            Layout.alignment: Qt.AlignHCenter
            spacing: 16
            ModeButton {
                objectName: "welcomeWithoutDriver"
                text: qsTr("无驱放测试")
                onClicked: root.form.chooseMode(false)
            }
            ModeButton {
                objectName: "welcomeWithDriver"
                text: qsTr("有驱放测试")
                onClicked: root.form.chooseMode(true)
            }
        }
        Item { Layout.preferredHeight: 14; Layout.minimumHeight: 14 }
        // “加载配置”链接：透明底白色下划线小字，比模式按钮更小，只作为次要入口。
        Button {
            id: loadButton
            objectName: "welcomeLoadSnapshot"
            Layout.alignment: Qt.AlignHCenter
            text: qsTr("加载配置")
            padding: 0
            hoverEnabled: true
            focusPolicy: Qt.StrongFocus
            font.family: "Microsoft YaHei UI"
            font.pointSize: root.loadPointSize
            font.underline: true
            implicitWidth: loadLabel.implicitWidth
            implicitHeight: loadLabel.implicitHeight
            contentItem: Text {
                id: loadLabel
                text: loadButton.text
                font: loadButton.font
                color: loadButton.down ? "#D6E6FF"
                     : loadButton.hovered ? "#E8F1FF" : "#FFFFFF"
                horizontalAlignment: Text.AlignHCenter
                verticalAlignment: Text.AlignVCenter
            }
            background: Rectangle {
                color: "transparent"
                radius: 3
                border.width: loadButton.visualFocus ? 1 : 0
                border.color: root.theme.readout_accent
            }
            Keys.onReturnPressed: function (event) {
                if (!event.isAutoRepeat)
                    loadButton.click();
            }
            Keys.onEnterPressed: function (event) {
                if (!event.isAutoRepeat)
                    loadButton.click();
            }
            onClicked: root.form.load()
        }
        Item {
            Layout.fillHeight: true
            Layout.preferredHeight: Math.max(0, root.freeHeight - root.topSpace)
            Layout.minimumHeight: 0
        }
    }
}
