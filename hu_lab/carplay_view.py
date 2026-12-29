"""One display surface for the selected Apple window. Coordinates use the full source."""
from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .macos_carplay import DOWN, DRAG, UP


class CarPlayView(QWidget):
    pointer = Signal(int, float, float)
    crop_changed = Signal()

    def __init__(self):
        super().__init__()
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName('Экран CarPlay')
        self.image = self.last = self.anchor = self.end = None
        self.crop = QRectF(0, 0, 1, 1)
        self.selecting = False

    def display(self, image):
        self.image = image
        self.update()

    def release(self):
        if self.last is not None:
            position, self.last = self.last, None
            self.pointer.emit(UP, *position)

    def select(self, on):
        self.release()
        self.selecting = on
        self.anchor = self.end = None
        self.setCursor(Qt.CrossCursor if on else Qt.ArrowCursor)
        if on:
            self.setFocus()
        self.crop_changed.emit()
        self.update()

    def reset_crop(self):
        self.crop = QRectF(0, 0, 1, 1)
        self.select(False)

    def trim_title(self, top):
        if 0 < top < .4 and not self.selecting and self.last is None:
            self.crop = QRectF(0, top, 1, 1 - top)
            self.crop_changed.emit()
            self.update()

    def source(self):
        return QRectF(self.crop.x() * self.image.width(), self.crop.y() * self.image.height(),
                      self.crop.width() * self.image.width(), self.crop.height() * self.image.height())

    def target(self):
        if self.image is None or self.image.isNull():
            return QRectF()
        size = self.source().size()
        size.scale(self.width(), self.height(), Qt.KeepAspectRatio)
        return QRectF((self.width() - size.width()) / 2, (self.height() - size.height()) / 2,
                      size.width(), size.height())

    def coordinates(self, point):
        box = self.target()
        if box.isEmpty():
            return None
        u = min(1, max(0, (point.x() - box.x()) / box.width()))
        v = min(1, max(0, (point.y() - box.y()) / box.height()))
        return (self.crop.x() + u * self.crop.width(), self.crop.y() + v * self.crop.height())

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor('#0a1018'))
        if self.image is None:
            return
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.drawImage(self.target(), self.image, self.source())
        if self.selecting and self.anchor is not None:
            rect = QRectF(self.anchor, self.end).normalized().intersected(self.target())
            painter.fillRect(rect, QColor(53, 195, 234, 48))
            painter.setPen(QPen(QColor('#50dbff'), 2))
            painter.drawRect(rect)

    def mousePressEvent(self, event):
        point = event.position()
        if event.button() != Qt.LeftButton or not self.target().contains(point):
            return
        if self.selecting:
            self.anchor = self.end = point
        else:
            self.last = self.coordinates(point)
            self.pointer.emit(DOWN, *self.last)

    def mouseMoveEvent(self, event):
        if self.anchor is not None:
            self.end = event.position()
            self.update()
        elif self.last is not None:
            self.last = self.coordinates(event.position()) or self.last
            self.pointer.emit(DRAG, *self.last)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        if self.anchor is not None:
            rect = QRectF(self.anchor, event.position()).normalized().intersected(self.target())
            if min(rect.width(), rect.height()) >= 40:
                x, y = self.coordinates(rect.topLeft())
                right, bottom = self.coordinates(rect.bottomRight())
                self.crop = QRectF(x, y, right - x, bottom - y)
            self.select(False)
        elif self.last is not None:
            self.last = self.coordinates(event.position()) or self.last
            self.release()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and self.selecting:
            self.select(False)
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event):
        # A foreign AppKit view can require activation during a drag. Qt retains
        # the mouse grab until release even while key focus is with the other app.
        if event.reason() != Qt.ActiveWindowFocusReason:
            self.release()
        super().focusOutEvent(event)
