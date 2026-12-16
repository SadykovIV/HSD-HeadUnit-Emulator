"""Keyboard-friendly controls and resolution-independent toolbar icons."""

from PySide6.QtCore import Qt, QPointF, QRectF
from PySide6.QtGui import QPainter, QPalette, QPen
from PySide6.QtWidgets import (QCheckBox, QComboBox, QLabel, QListView, QPushButton, QSpinBox,
                               QStyle, QStyledItemDelegate, QStyleOptionComboBox, QStyleOptionSpinBox,
                               QStylePainter)


class ChoiceBox(QComboBox):
    empty_text = ''

    def __init__(self):
        super().__init__()
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMaxVisibleItems(12)
        view = QListView(self)
        view.setUniformItemSizes(True)
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        view.setTextElideMode(Qt.ElideRight)
        view.setItemDelegate(QStyledItemDelegate(view))
        self.setView(view)

    def wheelEvent(self, event):
        if self.view().isVisible():
            super().wheelEvent(event)
        else:
            event.ignore()

    def showPopup(self):
        if not self.count():
            return
        view = self.view()
        width = max((self.fontMetrics().horizontalAdvance(self.itemText(i)) for i in range(self.count())), default=0)
        view.setMinimumWidth(min(width + 52, 620, self.screen().availableGeometry().width() - 24))
        super().showPopup()

    def paintEvent(self, event):
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        with QStylePainter(self) as painter:
            painter.drawComplexControl(QStyle.CC_ComboBox, option)
            if not self.isEditable():
                rect = self.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxEditField, self)
                text = self.currentText() if self.currentIndex() >= 0 else self.placeholderText() or self.empty_text
                option.currentText = self.fontMetrics().elidedText(text, Qt.ElideRight, max(0, rect.width()-4))
                painter.drawControl(QStyle.CE_ComboBoxLabel, option)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(self.palette().color(QPalette.Text), 1.5))
            x, y = self.width()-14, self.height()/2
            painter.drawPolyline([QPointF(x-4,y-2), QPointF(x,y+2), QPointF(x+4,y-2)])


class NumberBox(QSpinBox):
    def __init__(self, minimum, maximum, value, step=1):
        super().__init__()
        self.setRange(minimum, maximum)
        self.setSingleStep(step)
        self.setValue(value)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setKeyboardTracking(False)

    def paintEvent(self, event):
        super().paintEvent(event)
        option = QStyleOptionSpinBox()
        self.initStyleOption(option)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(self.palette().color(QPalette.Text), 1.5))
            for control, dy in ((QStyle.SC_SpinBoxUp, -2), (QStyle.SC_SpinBoxDown, 2)):
                rect = self.style().subControlRect(QStyle.CC_SpinBox, option, control, self)
                x, y = rect.center().toTuple()
                painter.drawPolyline([QPointF(x-4, y-dy/2), QPointF(x, y+dy), QPointF(x+4, y-dy/2)])

    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class CheckBox(QCheckBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.Antialiasing)
                painter.setPen(QPen(self.palette().color(QPalette.Window), 2))
                y = self.height()/2
                painter.drawPolyline([QPointF(4,y), QPointF(8,y+4), QPointF(14,y-4)])


class IconButton(QPushButton):
    """The same geometry in both themes and on hosts missing media glyphs."""
    def __init__(self, symbol, title, action):
        super().__init__()
        self.setObjectName('iconAction')
        self.setFixedSize(38, 34)
        self.set_symbol(symbol, title)
        self.clicked.connect(action)

    def set_symbol(self, symbol, title):
        if getattr(self, 'symbol', None) == symbol and self.accessibleName() == title:
            return
        self.symbol = symbol
        self.setAccessibleName(title)
        self.setToolTip(title)
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as p:
            color = self.palette().color(QPalette.ButtonText)
            p.setRenderHint(QPainter.Antialiasing)
            p.translate(self.width()/2 - 10, self.height()/2 - 10)
            p.setPen(QPen(color, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))

            def path(*points):
                p.drawPolyline([QPointF(x, y) for x, y in points])

            if self.symbol == 'back':
                path((16,10), (3,10), (9,4))
                path((3,10), (9,16))
            elif self.symbol == 'home':
                path((3,9), (10,3), (17,9), (17,17), (12,17), (12,12), (8,12), (8,17), (3,17), (3,9))
            elif self.symbol == 'refresh':
                p.drawArc(QRectF(3,3,14,14), 40*16, 280*16)
                path((15.5,2), (15.5,6), (11.5,6))
            elif self.symbol == 'full':
                for _ in range(4):
                    path((3,8), (3,3), (8,3))
                    p.translate(20,0)
                    p.rotate(90)
            elif self.symbol == 'camera':
                path((2,6), (6,6), (8,3), (12,3), (14,6), (18,6), (18,17), (2,17), (2,6))
                p.drawEllipse(QPointF(10,11), 3, 3)
            else:
                p.setPen(Qt.NoPen)
                p.setBrush(color)
                if self.symbol == 'stop':
                    p.drawRoundedRect(QRectF(4,4,12,12), 1.4, 1.4)
                elif self.symbol == 'pause':
                    for x in (5,12):
                        p.drawRoundedRect(QRectF(x,4,3,12), .6, .6)
                else:
                    if self.symbol == 'previous':
                        p.translate(20,0)
                        p.scale(-1,1)
                    if self.symbol in ('previous','next'):
                        p.drawRoundedRect(QRectF(14,4,2,12), .5, .5)
                        p.translate(-1,0)
                    p.drawPolygon([QPointF(5,3), QPointF(16,10), QPointF(5,17)])


def label(text, name=None, wrap=False):
    result = QLabel(text)
    result.setTextFormat(Qt.PlainText)
    if name:
        result.setObjectName(name)
    result.setWordWrap(wrap)
    return result


def button(text, callback, primary=False):
    result = QPushButton(text)
    result.clicked.connect(callback)
    if primary:
        result.setObjectName('primary')
    return result
