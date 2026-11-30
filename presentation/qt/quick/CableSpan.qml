pragma ComponentBehavior: Bound
import QtQuick

// 一段射频线：与 Widgets 的 ``rack_overview_page._paint_cable`` 同一画法。
//
// 整张 ``assets/cable.png`` 不能直接拉伸：图里两端的金色接头会被拉成细线。Widgets
// 先按不透明像素包围盒裁掉透明留白，再把裁出的内容切成左接头 / 线身 / 右接头三份：
// 两端各按 24px 高度等比贴，只有中间那一段横向拉伸。这里用三条 ``Image`` 按同样的
// ``sourceRect``（由 ``rack_session.cable_geometry`` 算出）落点画出来。
Item {
    id: span
    property url picture
    //: 裁切后的源矩形：``{left, top, width, height}``（原图像素）。
    property var source
    property real cableHeight: 24
    //: 接头占源内容宽度的比例（Widgets 的 ``connector = source.width() * 0.18``）。
    property real connectorFraction: 0.18

    readonly property real sourceLeft: span.source ? span.source.left : 0
    readonly property real sourceTop: span.source ? span.source.top : 0
    readonly property real sourceWidth: span.source ? span.source.width : 0
    readonly property real sourceHeight: span.source ? span.source.height : 1
    readonly property real pieceWidth: span.sourceHeight <= 0 ? 0
        : Math.min(span.sourceWidth * span.connectorFraction
                   * span.cableHeight / span.sourceHeight, span.width / 2)

    Image {
        x: 0
        y: (span.height - span.cableHeight) / 2
        width: span.pieceWidth
        height: span.cableHeight
        source: span.picture
        sourceClipRect: Qt.rect(span.sourceLeft, span.sourceTop,
                                span.sourceWidth * span.connectorFraction,
                                span.sourceHeight)
        fillMode: Image.Stretch
        cache: false
    }
    Image {
        x: span.pieceWidth
        y: (span.height - span.cableHeight) / 2
        width: Math.max(0, span.width - 2 * span.pieceWidth)
        height: span.cableHeight
        source: span.picture
        sourceClipRect: Qt.rect(
            span.sourceLeft + span.sourceWidth * span.connectorFraction,
            span.sourceTop,
            span.sourceWidth * (1 - 2 * span.connectorFraction),
            span.sourceHeight)
        fillMode: Image.Stretch
        cache: false
    }
    Image {
        x: span.width - span.pieceWidth
        y: (span.height - span.cableHeight) / 2
        width: span.pieceWidth
        height: span.cableHeight
        source: span.picture
        sourceClipRect: Qt.rect(
            span.sourceLeft + span.sourceWidth * (1 - span.connectorFraction),
            span.sourceTop,
            span.sourceWidth * span.connectorFraction,
            span.sourceHeight)
        fillMode: Image.Stretch
        cache: false
    }
}
