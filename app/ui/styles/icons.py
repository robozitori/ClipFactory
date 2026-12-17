"""Small consistent line icons drawn with Qt; no external icon pack needed."""

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap


def navigation_icon(name: str, color: str = "#98a4b3", size: int = 18) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), 1.65, Qt.PenStyle.SolidLine,
               Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath()

    if name == "home":
        path.moveTo(2.5, 8); path.lineTo(9, 2.7); path.lineTo(15.5, 8)
        path.moveTo(4.5, 7.2); path.lineTo(4.5, 15); path.lineTo(13.5, 15); path.lineTo(13.5, 7.2)
        painter.drawPath(path)
        painter.drawLine(QPointF(7.4, 15), QPointF(7.4, 10.3))
        painter.drawLine(QPointF(10.6, 15), QPointF(10.6, 10.3))
    elif name == "sources":
        painter.drawRoundedRect(QRectF(2.4, 3, 13.2, 12), 2, 2)
        painter.drawLine(QPointF(5, 6), QPointF(13, 6))
        painter.drawLine(QPointF(5, 9), QPointF(13, 9))
        painter.drawLine(QPointF(5, 12), QPointF(10.5, 12))
    elif name == "clips":
        painter.drawEllipse(QRectF(2.4, 2.6, 4.8, 4.8))
        painter.drawEllipse(QRectF(2.4, 10.6, 4.8, 4.8))
        painter.drawLine(QPointF(6.5, 6), QPointF(15.3, 2.7))
        painter.drawLine(QPointF(6.5, 12), QPointF(15.3, 15.3))
        painter.drawLine(QPointF(7.1, 7.3), QPointF(15.3, 15.3))
        painter.drawLine(QPointF(7.1, 10.7), QPointF(15.3, 2.7))
    elif name == "montage":
        painter.drawRoundedRect(QRectF(2.5, 2.5, 13, 13), 2, 2)
        path.moveTo(5, 12.7); path.lineTo(7.8, 9.9); path.lineTo(9.7, 11.8); path.lineTo(13.4, 7.1)
        painter.drawPath(path)
        painter.drawEllipse(QRectF(5, 5, 1.1, 1.1))
    elif name == "finished":
        painter.drawEllipse(QRectF(2.5, 2.5, 13, 13))
        path.moveTo(5.8, 9); path.lineTo(8, 11.2); path.lineTo(12.5, 6.7)
        painter.drawPath(path)
    elif name == "settings":
        painter.drawEllipse(QRectF(6.2, 6.2, 5.6, 5.6))
        for angle in range(0, 360, 45):
            import math
            radians = math.radians(angle)
            x1, y1 = 9 + 4.2 * math.cos(radians), 9 + 4.2 * math.sin(radians)
            x2, y2 = 9 + 6.2 * math.cos(radians), 9 + 6.2 * math.sin(radians)
            painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))

    painter.end()
    return pixmap
