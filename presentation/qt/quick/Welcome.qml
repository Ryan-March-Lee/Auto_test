pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// 独立 QML 窗口的欢迎页：与 Widgets 入口 ``welcome_page.WelcomePage`` 同一版式。
//
// 背景图铺满整页（Stretch，与 Widgets 的 drawPixmap(rect) 一致），其上叠一层自上而下
// 变淡的黑色蒙版；标题、副标题与两个模式按钮按窗口尺寸整体缩放（参考尺寸 1600×1000，
// 缩放夹在 0.6–1.5），与 Widgets 的 REFERENCE_SIZE / SCALE_MIN / SCALE_MAX 同源。
//
// 模式按钮复刻 ``ModeChoiceButton``：白胶囊 + 从左侧涌入并放大的圆形色块（700ms，
// cubic-bezier(0.4, 0, 0.2, 1)），文字扫过转白、箭头 300ms 内由 45° 转到 90° 并从描边圆
// 淡成实心白圆。两个进度值分别推进色块与前景，颜色全部来自 quick_theme。
Rectangle {
    id: root
    required property var form
    required property var theme
    property bool motionEnabled: true
    color: theme.readout_body

    //: 与 Widgets 的版式基准一致：参考窗口 1600×1000，缩放夹在 0.6–1.5。
    readonly property real referenceWidth: 1600
    readonly property real referenceHeight: 1000
    readonly property real layoutScale: Math.max(0.6, Math.min(1.5,
        Math.min(width / referenceWidth, height / referenceHeight)))
    readonly property real titlePointSize: 56 * layoutScale
    readonly property real subtitlePointSize: 13 * layoutScale
    readonly property real modePointSize: 13 * layoutScale
    readonly property real loadPointSize: 11 * layoutScale

    // ---- 模式按钮（胶囊 + 扫入色块 + 箭头旋转） -----------------------------
    //: 底子是页面统一的 MeasurementButton（同一套字体、焦点与键盘处理），背景与
    //: 内容整体换成为欢迎页自绘的胶囊 + 色块 + 箭头。
    component ModeButton: MeasurementButton {
        id: modeButton
        theme: root.theme
        property real sweep: 0
        property real foregroundProgress: 0
        readonly property color restText: root.theme.primary_pressed
        readonly property real pillHeight: 52 * root.layoutScale
        readonly property real pillPaddingX: 26 * root.layoutScale
        readonly property real contentGap: 12 * root.layoutScale
        readonly property real arrowSize: 32 * root.layoutScale
        //: 投影画在控件矩形内部：Widgets 侧 SHADOW_MARGIN=18，两边一致。
        readonly property real shadowMargin: 18

        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        padding: 0
        font.family: "Microsoft YaHei UI"
        font.pointSize: root.modePointSize
        font.weight: Font.DemiBold
        implicitWidth: 2 * pillPaddingX + label.implicitWidth + contentGap
            + arrowSize + 2 * shadowMargin
        implicitHeight: pillHeight + 2 * shadowMargin

        function animateHover() {
            const target = visible && hovered ? 1 : 0;
            sweepAnimation.stop();
            foregroundAnimation.stop();
            if (!root.motionEnabled || !visible) {
                sweep = target;
                foregroundProgress = target;
                return;
            }
            sweepAnimation.duration = Math.round(700 * Math.abs(sweep - target));
            foregroundAnimation.duration =
                Math.round(300 * Math.abs(foregroundProgress - target));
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

        background: Item {
            id: buttonSurface
            //: 胶囊在控件里的内缩：与阴影留白同宽。
            readonly property real inset: modeButton.shadowMargin

            Rectangle {
                id: pill
                anchors.fill: parent
                anchors.margins: buttonSurface.inset
                radius: height / 2
                color: "#F9FAFB"
                border.color: "#F9FAFB"
                border.width: Math.max(1, 2 * root.layoutScale)

                Canvas {
                    id: sweepSurface
                    anchors.fill: parent
                    readonly property real progress: modeButton.sweep
                    readonly property color fillColor: modeButton.down
                        ? root.theme.accent_pressed : root.theme.accent
                    onProgressChanged: requestPaint()
                    onFillColorChanged: requestPaint()
                    onPaint: {
                        const ctx = getContext("2d");
                        ctx.reset();
                        const inset = pill.border.width;
                        const radius = height / 2 - inset;
                        if (progress <= 0 || radius <= 0 || width <= height)
                            return;
                        ctx.beginPath();
                        ctx.arc(height / 2, height / 2, radius, Math.PI / 2, Math.PI * 1.5);
                        ctx.arc(width - height / 2, height / 2, radius, -Math.PI / 2, Math.PI / 2);
                        ctx.closePath();
                        ctx.clip();
                        ctx.beginPath();
                        ctx.arc(width * (progress - 0.5), height / 2,
                                width * (1 + 0.5 * progress) / 2, 0, Math.PI * 2);
                        ctx.fillStyle = fillColor;
                        ctx.fill();
                    }
                }
            }
            Rectangle {
                anchors.fill: pill
                anchors.margins: -3
                radius: pill.height / 2 + 3
                color: "transparent"
                border.width: modeButton.visualFocus ? 2 : 0
                border.color: modeButton.visualFocus ? root.theme.primary : "transparent"
            }
        }

        contentItem: RowLayout {
            anchors.centerIn: parent
            spacing: modeButton.contentGap
            Text {
                id: label
                text: modeButton.text
                font: modeButton.font
                color: Qt.rgba(
                    modeButton.restText.r * (1 - modeButton.sweep) + modeButton.sweep,
                    modeButton.restText.g * (1 - modeButton.sweep) + modeButton.sweep,
                    modeButton.restText.b * (1 - modeButton.sweep) + modeButton.sweep,
                    1
                )
                verticalAlignment: Text.AlignVCenter
            }
            Item {
                Layout.preferredWidth: modeButton.arrowSize
                Layout.preferredHeight: modeButton.arrowSize
                Rectangle {
                    anchors.fill: parent
                    radius: width / 2
                    color: Qt.rgba(1, 1, 1, modeButton.foregroundProgress)
                    border.color: Qt.rgba(0.216, 0.255, 0.318,
                                           1 - modeButton.foregroundProgress)
                    border.width: Math.max(1, root.layoutScale)
                }
                Canvas {
                    anchors.fill: parent
                    rotation: 45 + 45 * modeButton.foregroundProgress
                    onPaint: {
                        const context = getContext("2d");
                        context.clearRect(0, 0, width, height);
                        context.strokeStyle = "#1F2937";
                        context.lineWidth = Math.max(1, 2 * root.layoutScale);
                        context.lineCap = "round";
                        context.lineJoin = "round";
                        context.beginPath();
                        context.moveTo(width * 0.37, height * 0.45);
                        context.lineTo(width * 0.5, height * 0.31);
                        context.lineTo(width * 0.63, height * 0.45);
                        context.moveTo(width * 0.5, height * 0.31);
                        context.lineTo(width * 0.5, height * 0.69);
                        context.stroke();
                    }
                }
            }
        }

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
            Layout.alignment: Qt.AlignHCenter
            text: qsTr("功放自动测试系统")
            font.family: "Microsoft YaHei UI"
            font.pointSize: root.titlePointSize
            font.weight: Font.Bold
            color: root.theme.surface
            leftPadding: 18
            rightPadding: 18
            topPadding: 4
            bottomPadding: 4
        }
        Item { Layout.preferredHeight: 6; Layout.minimumHeight: 6 }
        Label {
            id: subtitleLabel
            Layout.alignment: Qt.AlignHCenter
            text: qsTr("请选择本次测试模式")
            font.family: "Microsoft YaHei UI"
            font.pointSize: root.subtitlePointSize
            color: root.theme.readout_text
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
            implicitWidth: loadLabel.implicitWidth + 2
            implicitHeight: loadLabel.implicitHeight + 2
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
