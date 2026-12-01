pragma ComponentBehavior: Bound
import QtQuick

// Qt Quick counterpart of readout_surface.paint_readout_surface.
Canvas {
    id: glass
    required property var theme
    onWidthChanged: requestPaint()
    onHeightChanged: requestPaint()
    onPaint: {
        const ctx = getContext("2d");
        ctx.reset();
        if (width <= 1 || height <= 1)
            return;
        ctx.beginPath();
        ctx.roundedRect(0.5, 0.5, width - 1, height - 1, 8, 8);
        const gradient = ctx.createLinearGradient(0, 0, 0, height);
        gradient.addColorStop(0, theme.readout_body);
        gradient.addColorStop(1, theme.readout_body_bottom);
        ctx.fillStyle = gradient;
        ctx.fill();
        ctx.strokeStyle = theme.readout_border;
        ctx.stroke();
        ctx.save();
        ctx.clip();
        const gridColor = Qt.darker(theme.readout_grid, 1);
        ctx.strokeStyle = Qt.rgba(gridColor.r, gridColor.g, gridColor.b, 8 / 255);
        ctx.beginPath();
        for (let x = 0; x < width; x += 22) {
            ctx.moveTo(x + 0.5, 0);
            ctx.lineTo(x + 0.5, height);
        }
        for (let y = 0; y < height; y += 22) {
            ctx.moveTo(0, y + 0.5);
            ctx.lineTo(width, y + 0.5);
        }
        ctx.stroke();
        ctx.strokeStyle = Qt.rgba(gridColor.r, gridColor.g, gridColor.b, 20 / 255);
        ctx.beginPath();
        ctx.moveTo(10.5, 1.5);
        ctx.lineTo(width - 10.5, 1.5);
        ctx.stroke();
        ctx.restore();
    }
}
