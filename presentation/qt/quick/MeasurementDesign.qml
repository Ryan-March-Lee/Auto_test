import QtQuick

// 测量工作台的设计令牌：一张表给出颜色、圆角、间距、字号与时长。
//
// 测量工作台是整个应用里信息密度最高的一块：阶段、进度、曲线、读数、续测确认
// 同时在场。旧界面把每一块都做成"浅蓝卡片 + 主色标题条"，结果是没有层级——
// 处处强调等于处处不强调。这里的令牌把界面收敛成三种表面（画布 / 卡片 / 凹槽）、
// 三档文字、一枚强调色，并规定"强调色只留给当前阶段与唯一主操作"。
//
// 颜色尽量取 ``theme``（与配置向导同一份令牌），只有测量面自己需要的画布色、
// 阴影与发丝线在这里定义；组件只读 ``design.<名字>``，不再各自写十六进制。

QtObject {
    id: design
    required property var theme

    // ---- 表面：画布最深、卡片最亮、凹槽居中 --------------------------------
    readonly property color canvas: "#EDF1F7"
    readonly property color surface: "#FFFFFF"
    readonly property color surfaceSubtle: "#F8FAFD"
    readonly property color surfaceSunken: "#F2F5FA"
    readonly property color overlay: "#0B1220"

    // ---- 边线：卡片边、控件边、发丝线三档，越细越靠内 ----------------------
    readonly property color border: "#E1E7F0"
    readonly property color borderStrong: "#C8D3E2"
    readonly property color hairline: "#EDF1F6"

    // ---- 阴影：QML 没有 box-shadow，用两层极淡的描边叠出"浮起一格" ----------
    readonly property color shadowSoft: "#1410180F"
    readonly property color shadowDeep: "#0F172A14"

    // ---- 文字：与全局令牌同源，三档 ----------------------------------------
    readonly property color text: design.theme.text
    readonly property color textSecondary: design.theme.text_secondary
    readonly property color textMuted: design.theme.text_muted
    readonly property color textOnAccent: "#FFFFFF"

    // ---- 强调与语义：强调色只用于当前阶段与主操作 --------------------------
    readonly property color accent: design.theme.primary
    readonly property color accentHover: design.theme.primary_hover
    readonly property color accentPressed: design.theme.primary_pressed
    readonly property color accentSoft: design.theme.primary_soft
    readonly property color accentBorder: design.theme.primary_soft_border
    readonly property color accentText: design.theme.primary_pressed

    readonly property color success: design.theme.success
    readonly property color successSoft: design.theme.success_soft
    readonly property color warning: design.theme.warning
    readonly property color warningSoft: design.theme.warning_soft
    readonly property color danger: design.theme.danger
    readonly property color dangerSoft: design.theme.danger_soft
    readonly property color dangerPressed: design.theme.danger_pressed

    readonly property color disabledBg: design.theme.disabled_bg
    readonly property color disabledText: design.theme.disabled_text

    // ---- 圆角：卡片比控件更圆，胶囊留给标签与频点 --------------------------
    readonly property int radiusCard: 16
    readonly property int radiusControl: 10
    readonly property int radiusChip: 999

    // ---- 间距：4 的倍数；组件只从这里取值 ----------------------------------
    readonly property int space1: 4
    readonly property int space2: 8
    readonly property int space3: 12
    readonly property int space4: 16
    readonly property int space5: 20
    readonly property int space6: 24

    // ---- 字号：四档 + 读数专用的大号数字 -----------------------------------
    readonly property real fontDisplay: 22
    readonly property real fontTitle: design.theme.fontUiTitle
    readonly property real fontSection: design.theme.fontUiSection
    readonly property real fontBody: design.theme.fontUiBody
    readonly property real fontCaption: design.theme.fontUiSmall

    // ---- 版面：左栏固定宽，窄窗口收窄 --------------------------------------
    readonly property int sidebarWidth: 348
    readonly property int sidebarWidthCompact: 300
    readonly property int headerHeight: 64
    readonly property int statusBarHeight: 40

    // ---- 时长：全部沿用全局动效令牌，测量中不新增动画 -----------------------
    readonly property int motionRevealMs: design.theme.motionRevealMs
    readonly property int motionStageMs: design.theme.motionStageMs
    readonly property int motionDataMs: design.theme.motionDataMs
    readonly property int motionCompleteMs: design.theme.motionCompleteMs
    readonly property int motionBreathMs: design.theme.motionBreathMs
}
