"""Interactive macOS 14.4+ check. Only the two windows of this process participate.

Run from the checkout with PYTHONPATH=. python3 tests/macos_window_check.py.
The fixture is an independent Cocoa window covered by HSD. Frame transport, Qt
rendering, pointer mapping and PID-directed native event delivery are real.
No Apple app, external device, permissions dialog or desktop capture is used.
"""
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

from hu_lab import desktop
from hu_lab.macos_carplay import WindowStream, library


class Target(QWidget):
    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint)
        self.setWindowTitle('CarPlay · Тестовое окно HSD')
        self.resize(880, 440)
        self.events = []
        self.moves = []

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), QColor('#101f31'))
        p.fillRect(0, 0, self.width(), 76, QColor('#172a40'))
        p.fillRect(0, 370, self.width(), 70, QColor('#172a40'))

        def text(x, y, value, size=16, color='#e8f4ff', bold=False):
            font = QFont('.AppleSystemUIFont')
            font.setPixelSize(size)
            font.setBold(bold)
            p.setFont(font)
            p.setPen(QColor(color))
            p.drawText(x, y, value)

        text(32, 46, 'Тестовое окно HSD', 24, bold=True)
        text(642, 45, 'Проверка без iPhone', 17, '#a2c6de')
        for x in range(22, 880, 22):
            for y in range(99, 365, 22):
                p.fillRect(x, y, 2, 2, QColor('#2b4359'))
        ends = [event for event in self.events if event[0] == 'up']
        p.setPen(QPen(QColor('#375672'), 2, Qt.DashLine))
        p.drawLine(220, 220, 660, 220)
        for x, number in ((220, 1), (660, 2)):
            done = len(ends) >= number
            color = QColor('#5de8bf' if done else '#74b6fa')
            p.setBrush(QColor('#153d42' if done else '#1a3551'))
            p.setPen(QPen(color, 2))
            p.drawEllipse(QPointF(x, 220), 46, 46)
            p.setBrush(color)
            p.drawEllipse(QPointF(x, 220), 10, 10)
            text(x - (37 if number == 1 else 67), 312,
                 'Касание' if number == 1 else 'Перетаскивание', 17, color.name(), True)
        if self.moves:
            p.setPen(QPen(QColor('#5de8bf'), 5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPolyline(self.moves)
        text(32, 412, 'ScreenCaptureKit', 16, '#a2c6de')
        text(230, 412, '880 × 440 pt', 16, '#a2c6de')
        text(610, 412, f'Получено жестов    {len(ends)} / 2', 18, '#5de8bf', True)

    def mousePressEvent(self, event):
        self.events.append(('down', event.position()))
        self.moves = [event.position()]
        self.update()

    def mouseMoveEvent(self, event):
        self.moves.append(event.position())
        self.update()

    def mouseReleaseEvent(self, event):
        self.events.append(('up', event.position()))
        self.moves.append(event.position())
        self.update()


def main():
    qt = QApplication([])
    assert qt.platformName() == 'cocoa'
    out = Path('build/carplay-check')
    out.mkdir(parents=True, exist_ok=True)
    apple = Path('/Applications/Xcode.app/Contents/Applications/DeviceHub.app')
    with tempfile.TemporaryDirectory() as tmp, \
            patch.object(desktop, 'list_usb_devices', return_value=[]), \
            patch('hu_lab.desktop_carplay.iphone_count', return_value=0), \
            patch('hu_lab.desktop_carplay.iphone_status', return_value='Проверка без iPhone'), \
            patch('hu_lab.desktop_carplay.find_simulator', return_value=apple), \
            patch('hu_lab.desktop_carplay.permissions', return_value=3), \
            patch.object(desktop, 'launch_simulator'), \
            patch.object(desktop, 'WindowStream', side_effect=lambda app: WindowStream(None)):
        target = Target()
        host = desktop.HeadUnitWindow(Path(tmp))
        host.resize(1180, 780)
        center = host.screen().availableGeometry().center()
        host.move(center.x() - 590, center.y() - 390)
        target.move(center.x() - 440, center.y() - 220)
        page = host.iphone_page
        view = page.view

        def wait(predicate, seconds=6):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                qt.processEvents()
                if predicate():
                    return
                time.sleep(.007)
            raise AssertionError((host.report().get('error'), page.stage, page.frames, target.events))

        def send(kind, u, v):
            box = view.target()
            pt = box.topLeft() + QPointF(box.width() * u, box.height() * v)
            button = Qt.NoButton if kind == QEvent.MouseMove else Qt.LeftButton
            down = Qt.NoButton if kind == QEvent.MouseButtonRelease else Qt.LeftButton
            qt.sendEvent(view, QMouseEvent(kind, pt, view.mapToGlobal(pt), button, down, Qt.NoModifier))
            qt.processEvents()

        press, move, release = QEvent.MouseButtonPress, QEvent.MouseMove, QEvent.MouseButtonRelease
        try:
            target.show()
            host.family.setCurrentIndex(host.family.findData('carplay'))
            host.show()
            host.raise_()
            wait(lambda: not host.busy and page.isVisible())
            host.grab().save(str(out / 'setup.png'))
            host.connect_button.click()
            wait(lambda: page.frames > 0 and view.isVisible())
            assert host.geometry().contains(target.geometry())
            assert library().hsd_own_window(int(target.winId())) == next(
                row[0] for row in page.stream.windows() if row[1] == target.windowTitle())
            assert view.image.pixelColor(10, 10).name() == '#172a40'
            print('Covered window, frame size:', view.image.size())
            send(press, .25, .5)
            send(release, .25, .5)
            wait(lambda: len(target.events) == 2)
            page.trim.click()
            send(press, .1, .1)
            send(move, .9, .9)
            send(release, .9, .9)
            assert abs(view.crop.width() - .8) < .001 and len(target.events) == 2
            host.resize(1130, 750)
            qt.processEvents()
            send(press, .1875, .5)
            for i in range(1, 13):
                send(move, .1875 + .625 * i / 12, .5)
            send(release, .8125, .5)
            wait(lambda: len(target.events) == 4)
            print('Input:', target.events)
            for (event, pt), (name, x) in zip(target.events, [('down',220),('up',220),('down',220),('up',660)]):
                assert name == event and abs(pt.x() - x) <= 1 and abs(pt.y() - 220) <= 1
            assert len(target.moves) > 3
            page.reset.click()
            assert view.crop == QRectF(0, 0, 1, 1)
            wait(lambda: view.image.pixelColor(int(view.image.width() * .75), int(view.image.height() * .515)).name() == '#5de8bf')
            assert host.grab().save(str(out / 'window.png'))
            print('Captured frames:', page.frames)
            host.disconnect_button.click()
            assert not page.stream and not page.capture_timer.isActive() and view.image is None
            host.connect_button.click()
            wait(lambda: page.frames > 0 and page.stage == 'DISPLAYING')
            target.close()
            wait(lambda: not page.stream, 8)
            assert not page.capture_timer.isActive() and view.image is None
            print('PASS: capture, covered source, tap, crop, resize, drag, reset, stop, reconnect and source loss')
        finally:
            host.close()
            target.close()
            qt.processEvents()


if __name__ == '__main__':
    main()
