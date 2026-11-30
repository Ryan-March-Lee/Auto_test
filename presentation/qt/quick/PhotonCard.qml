pragma ComponentBehavior: Bound
import QtQuick

// 光子卡面：与 Widgets 的 ``photon_card`` 同一张深色资产。
//
// “查找设备”的按钮卡面、等待牌堆最上面那张牌、发牌时背面朝上的仪器卡片共用这一张卡：
//
// - 45° 近黑渐变（``theme.photonFaceStart`` → ``theme.photonFaceEnd``）与四边内阴影，
//   再压一层很淡的提亮；
// - 卡面正中一团青绿→天蓝柔光，外面三团青绿光斑（左上、右侧、底部偏左）；
// - 四角靛蓝角标，每道角标带一圈外发光；
// - 六个小亮点向外飘散（``theme.photonParticlePeriodMs`` 一轮），位移最远
//   ``theme.photonParticleTravel``。
//
// 数值与颜色全取 ``theme.photon*``，与 Widgets 侧 ``photon_card`` 常量逐项同源。
Item {
    id: face
    required property var theme
    //: 粒子相位（0–1）：等待牌堆与发牌牌背的不同时刻。
    property real particlePhase: 0
    property bool particlesEnabled: true
    //: 卡面圆角：由调用方按自己的尺寸给（默认取卡片圆角）。
    property real radius: face.theme.radiusCard
    //: 六个粒子的位置与飘散方向：与 ``photon_card.PARTICLES`` 同一组数。
    readonly property var particleSpecs: [
        {x: 0.20, y: 0.40, dx: 1, dy: -1},
        {x: 0.80, y: 0.60, dx: -1, dy: -1},
        {x: 0.40, y: 0.20, dx: 0.5, dy: 1},
        {x: 0.60, y: 0.80, dx: -0.5, dy: 1},
        {x: 0.60, y: 0.30, dx: 1, dy: 0.5},
        {x: 0.40, y: 0.70, dx: -1, dy: 0.5}
    ]
    readonly property real particleWave: {
        const phase = face.particlePhase % 1;
        return phase < 0.5 ? phase * 2 : (1 - phase) * 2;
    }
    readonly property real particleTravel: face.theme.photonParticleTravel
        * (face.particlePhase % 1)
    clip: true

    Rectangle {
        id: background
        anchors.centerIn: parent
        rotation: 45
        //: 45° 渐变在正方形里要放大到对角线长度，才能盖住整张卡片。
        readonly property real diagonal:
            Math.sqrt(face.width * face.width + face.height * face.height) * 1.02
        width: diagonal
        height: diagonal
        gradient: Gradient {
            GradientStop { position: 0; color: face.theme.photonFaceStart }
            GradientStop { position: 1; color: face.theme.photonFaceEnd }
        }
    }
    //: ``inset 0 0 20px rgba(0, 0, 0, 0.2)``：沿四边往里画四圈很淡的暗色。
    Repeater {
        model: 4
        delegate: Rectangle {
            required property int index
            readonly property real inset: 1 + index * 4
            anchors.fill: parent
            anchors.margins: inset
            radius: Math.max(1, face.radius - inset)
            color: "transparent"
            border.width: 4
            border.color: Qt.rgba(0, 0, 0, 10 / 255)
        }
    }
    Rectangle {
        anchors.fill: parent
        color: Qt.rgba(1, 1, 1, 0.02)
    }

    //: 卡面自己的一团青绿→天蓝柔光 + 三团青绿光斑：用 Canvas 画径向渐变
    //: （Rectangle 的 ``gradient`` 只支持线性，画不出晕开的色斑）。
    Canvas {
        anchors.fill: parent
        readonly property real blobRadius: face.theme.photonBlobSize / 2 * 1.3
        onPaint: {
            const ctx = getContext("2d");
            ctx.reset();
            const center = { x: width / 2, y: height / 2 };
            const reach = 0.75 * Math.sqrt(width * width + height * height);
            let glow = ctx.createRadialGradient(center.x, center.y, 0,
                                                center.x, center.y, reach);
            glow.addColorStop(0, "rgba(0,255,170,0.08)");
            glow.addColorStop(0.5, "rgba(0,162,255,0.04)");
            glow.addColorStop(1, "rgba(0,162,255,0)");
            ctx.fillStyle = glow;
            ctx.beginPath();
            ctx.arc(center.x, center.y, reach, 0, Math.PI * 2);
            ctx.fill();
            const blobs = [
                { x: 30, y: 30 },
                { x: width - 20, y: height / 2 },
                { x: width * 0.30 + face.theme.photonBlobSize / 2, y: height - 30 }
            ];
            for (const blob of blobs) {
                const gradient = ctx.createRadialGradient(
                    blob.x, blob.y, 0, blob.x, blob.y, blobRadius);
                gradient.addColorStop(0, "rgba(0,255,170,0.3)");
                gradient.addColorStop(0.7, "rgba(0,255,170,0)");
                ctx.fillStyle = gradient;
                ctx.beginPath();
                ctx.arc(blob.x, blob.y, blobRadius, 0, Math.PI * 2);
                ctx.fill();
            }
        }
        onWidthChanged: requestPaint()
        onHeightChanged: requestPaint()
    }

    //: 四角直角角标：靛蓝描边 + 一圈外发光。
    Canvas {
        anchors.fill: parent
        onPaint: {
            const ctx = getContext("2d");
            ctx.reset();
            const size = 15;
            const gap = 10;
            const left = gap;
            const right = width - gap;
            const top = gap;
            const bottom = height - gap;
            const strokes = [
                [[left, top], [left + size, top]],
                [[left, top], [left, top + size]],
                [[right - size, top], [right, top]],
                [[right, top], [right, top + size]],
                [[left, bottom], [left + size, bottom]],
                [[left, bottom - size], [left, bottom]],
                [[right - size, bottom], [right, bottom]],
                [[right, bottom - size], [right, bottom]]
            ];
            ctx.lineCap = "butt";
            for (const pass of [{ color: "rgba(92,103,255,0.35)", width: 5 },
                                { color: "rgba(92,103,255,0.8)",
                                  width: face.theme.photonCornerStroke }]) {
                ctx.strokeStyle = pass.color;
                ctx.lineWidth = pass.width;
                for (const [start, end] of strokes) {
                    ctx.beginPath();
                    ctx.moveTo(start[0], start[1]);
                    ctx.lineTo(end[0], end[1]);
                    ctx.stroke();
                }
            }
        }
    }

    //: 六个小亮点向外飘散：透明度走 ``0 → 1 → 0``，位移最远 30px。
    Repeater {
        model: face.particleSpecs
        delegate: Rectangle {
            required property var modelData
            readonly property real half: face.theme.photonParticleSize / 2
            x: face.width * modelData.x + modelData.dx * face.particleTravel
            y: face.height * modelData.y + modelData.dy * face.particleTravel
            width: face.theme.photonParticleSize
            height: face.theme.photonParticleSize
            radius: half
            color: face.theme.photonAccent
            opacity: face.particlesEnabled ? face.particleWave : 0
        }
    }
}
