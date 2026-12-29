"""A navigation-only HUD. It has no reference to the map or the media service."""
import struct

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QWidget


def turn_pixmap(blob):
    # Keep the original resolution for the detached HUD. Inspect PNG dimensions first.
    if (not isinstance(blob, bytes) or not 24 <= len(blob) <= 65535 or
            blob[:8] != b'\x89PNG\r\n\x1a\n' or blob[8:16] != b'\0\0\0\rIHDR'):
        return None
    width, height = struct.unpack('>II', blob[16:24])
    if not (1 <= width <= 512 and 1 <= height <= 512):
        return None
    image = QImage.fromData(blob, 'PNG')
    return None if image.isNull() else QPixmap.fromImage(image)


def _head(painter, x, y, angle):
    painter.save()
    painter.translate(x, y)
    painter.rotate(angle)
    painter.setBrush(painter.pen().color())
    painter.setPen(Qt.NoPen)
    painter.drawPolygon([QPointF(0, 0), QPointF(-21, 28), QPointF(21, 28)])
    painter.restore()


def maneuver_icon(turn, *, uturn_right=False, exit_number=None):
    """Draw once per maneuver, independent of OS font coverage and vehicle theme."""
    if turn not in range(1, 25) and turn not in (29, 30):
        return None
    pixmap = QPixmap(384, 384)
    pixmap.fill(Qt.transparent)
    with QPainter(pixmap) as p:
        p.setRenderHint(QPainter.Antialiasing)
        p.scale(pixmap.width() / 100, pixmap.height() / 100)
        p.setPen(QPen(QColor('#a1ffee'), 12, Qt.SolidLine, Qt.FlatCap, Qt.RoundJoin))
        # Draw turns to the right, reflecting the path for left turns.
        if turn in (6, 7, 8, 11, 13, 14, 18, 20) or (turn == 5 and not uturn_right):
            p.translate(100, 0)
            p.scale(-1, 1)
        if turn in (3, 7):
            p.drawPolyline([QPointF(21, 94), QPointF(21, 29), QPointF(73, 29)])
            _head(p, 95, 29, 90)
        elif turn in (4, 6):
            p.drawPolyline([QPointF(19, 94), QPointF(19, 16), QPointF(65, 62)])
            _head(p, 82, 79, 135)
        elif turn == 5:
            path = QPainterPath(QPointF(20, 93))
            path.lineTo(20, 40)
            path.cubicTo(20, 4, 72, 4, 72, 40)
            path.lineTo(72, 61)
            p.drawPath(path)
            _head(p, 72, 84, 180)
        elif turn in (9, 10):
            p.setPen(QPen(p.pen().color(), 9))
            p.drawLine(41, 90, 41, 71)
            p.drawArc(QRectF(11, 14, 60, 60), 45 * 16, 225 * 16)
            p.drawLine(62, 23, 71, 14)
            _head(p, 88, 1, 45)
            if turn == 10 and exit_number and 1 <= exit_number <= 99:
                font = QFont()
                font.setBold(True)
                font.setPixelSize(28)
                p.setFont(font)
                p.drawText(QRectF(17, 18, 48, 52), Qt.AlignCenter, str(exit_number))
        elif turn in (11, 12, 13, 14, 15, 16):
            p.drawPolyline([QPointF(32, 94), QPointF(32, 62), QPointF(49, 26)])
            _head(p, 59, 5, 25)
        elif turn in (2, 8, 18, 19, 20, 21):
            p.drawPolyline([QPointF(24, 94), QPointF(24, 60), QPointF(59, 25)])
            _head(p, 76, 8, 45)
        elif turn == 24:
            p.drawLine(23, 94, 23, 9)
            p.fillRect(23, 9, 59, 40, p.pen().color())
        elif turn == 23:
            p.drawEllipse(QPointF(50, 50), 29, 29)
            p.drawPoint(50, 50)
        else:
            p.drawLine(50, 94, 50, 27)
            _head(p, 50, 5, 0)
    return pixmap


class HudWindow(QWidget):
    """Keep the projection dark until a real maneuver arrives."""
    def __init__(self, parent):
        super().__init__(parent, Qt.Window)
        self.setWindowTitle('HUD · Манёвр · HSD')
        self.setMinimumSize(200, 96)
        self.resize(480, 200)
        self.icon = None
        self.distance = ''

    def set_guidance(self, icon, distance):
        distance = distance if icon is not None else ''
        if self.icon is icon and self.distance == distance:
            return
        self.icon = icon
        self.distance = distance
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.fillRect(self.rect(), Qt.black)
            if self.icon is None:
                return
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            font = self.font()
            font.setBold(True)
            font.setPixelSize(76)
            p.setFont(font)
            width = QFontMetricsF(font).horizontalAdvance(self.distance)
            total = 152 + (24 + width if self.distance else 0)
            scale = min(self.width() / (total + 40), self.height() / 192)
            p.translate((self.width() - total * scale) / 2, (self.height() - 152 * scale) / 2)
            p.scale(scale, scale)
            rect = QRectF(self.icon.rect())
            rect.setSize(rect.size().scaled(152, 152, Qt.KeepAspectRatio))
            rect.moveCenter(QPointF(76, 76))
            p.drawPixmap(rect, self.icon, QRectF(self.icon.rect()))
            p.setPen(Qt.white)
            p.drawText(QRectF(176, 0, width + 2, 152), Qt.AlignVCenter | Qt.AlignLeft, self.distance)
