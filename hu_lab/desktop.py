"""Cross-platform HeadUnit desktop application. Audio playback uses a dedicated Qt thread."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import sys
import threading
import time
import uuid

from PySide6.QtCore import Qt, QEvent, QPointF, QRectF, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QDesktopServices, QIcon, QImage, QEventPoint, QInputDevice, QKeySequence, QPainter, QPalette, QPen, QPixmap, QTransform
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QInputDialog, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSlider,
    QSpinBox, QSplitter, QTabBar, QStackedWidget, QVBoxLayout, QWidget)
from .desktop_audio import DesktopAudioPlayer
from .desktop_cluster import ClusterPage
from . import __version__ as VERSION
from .desktop_session import DesktopConfig, create_client, list_usb_devices
from .modern import VERSIONS
from .receiver import FAMILIES, MODES
from .receiver_discovery import interfaces
from .wireless import discover_phones
from .desktop_demo import DemoPeer
from .desktop_input import DesktopInputArbiter, DesktopTouchInput, contact_limit
from .macos_touch import MacOSTrackpad
from .desktop_theme import stylesheet
from .keyboard_input import HIDKeyboard, qt_keyboard_command
from .geometry import Rect, ViewportTransform
from .touch import two_pointer_gesture
from .usb import USBError, USBIdentity
from .windows_driver_setup import inspect_setup, apply_setup
from .frame_wake import FrameWake
from .macos_activity import UserInitiatedActivity

DESKTOP_PROFILE = 'honda-v2'


def _windows_driver_ui():
    return sys.platform == 'win32'

def _usb_label(identity):
    if not identity:
        return 'не определено'
    ports = '.'.join(map(str, identity['ports']))
    return f"{identity['vid']:04x}:{identity['pid']:04x} (порт {identity['bus']}:{ports}, адрес {identity['address']})"


def _owner_hint(owner):
    if owner == 'HSD HeadUnit Emulator':
        return 'Порт USB занят другим сеансом HSD HeadUnit Emulator. Нажмите «Отключить» в его окне.'
    if owner.rsplit(', ', 1)[-1] == 'livi-helperd':
        return 'Интерфейс CarLife занят LIVI (livi-helperd). Завершите LIVI через ⌘Q.'
    return f'Интерфейс CarLife занят: {owner}. Освободите USB-подключение в этом приложении.'


class _ConnectionAttemptFailed(Exception):
    """Carry the failed attempt's own report from the connection worker to Qt."""
    def __init__(self, report):
        self.report = report
        detail = report['connection_failure']
        stage = detail['stage']
        message = report['error']
        protocol = FAMILIES.get(report.get('profile'), 'CarLife')
        issue = detail.get('selection_reason')
        if detail.get('claim_owner'):
            message = _owner_hint(detail['claim_owner']) + ' Затем нажмите «Подключить».'
        elif report['platform'] == 'darwin' and stage == 'accessory_claim' and detail.get('code') in (-3, -6):
            message = ('macOS не дала доступ к интерфейсу CarLife. Проверьте доступ к USB-аксессуарам '
                       'и закройте другие программы проекции, затем нажмите «Подключить».')
        elif detail.get('reason') == 'cancelled':
            message = 'Подключение отменено.'
        elif issue == 'adb_only':
            message = (f'Через WinUSB доступен только ADB. Для {protocol} нужен отдельный '
                       'интерфейс аксессуара 0 с драйвером WinUSB.')
        elif issue in ('no_winusb', 'no_verified_accessory'):
            message = (f'Windows не предоставила доступный WinUSB-интерфейс {protocol} с нужными '
                       'каналами. Подробности — в отчёте этой попытки.')
        elif issue == 'cannot_open':
            message = 'Не удалось открыть интерфейс WinUSB выбранного устройства. Код Windows — в отчёте.'
        elif issue == 'device_changed':
            message = 'Выбранное USB-устройство изменилось. Обновите список и выберите его заново.'
        elif issue in ('ambiguous', 'enumeration_failed'):
            message = 'Windows не смогла подтвердить принадлежность интерфейса выбранному устройству. Обновите список.'
        elif stage == 'post_aoa_wait' and detail.get('aoa_control_complete'):
            message = 'После запроса перехода в AOA аксессуар не обнаружен на выбранном порту. Обновите список USB.'
        elif detail.get('reason') == 'enumeration_changed':
            message = 'Выбранное USB-устройство изменилось или недоступно. Обновите список и выберите его заново.'
        elif stage in ('preflight_discovery', 'preflight_selection', 'native_discovery'):
            message = 'Не удалось найти выбранное USB-устройство. Обновите список и проверьте выбранный порт.'
        elif stage == 'aoa_control':
            message = 'Не удалось завершить запрос переключения в AOA. Проверьте USB-подключение и обновите список.'
        elif detail.get('operation') and detail.get('attempted_identity'):
            step = {
                'preflight_normal_open': 'до перехода в AOA', 'native_normal_open': 'до перехода в AOA',
                'preflight_accessory_open': 'в режиме AOA', 'native_accessory_open': 'в режиме AOA',
                'post_aoa_accessory_open': 'после перехода в AOA', 'accessory_claim': 'при захвате интерфейса AOA',
            }.get(stage, '')
            target = detail['attempted_identity']
            device = f"{target['vid']:04x}:{target['pid']:04x}"
            code = detail.get('name') or detail.get('code')
            message = f'USB {device}: ошибка {step} ({code}). Обновите список устройств.'
            if report['platform'] == 'win32' and detail.get('code') in (-3, -5, -12):
                message += ' Проверьте драйвер этого интерфейса в диспетчере устройств Windows.'
        selection = (detail.get('windows_selection') or {}).get('target') or detail.get('selected_identity') or {}
        if issue in ('adb_only', 'no_winusb', 'no_verified_accessory') and selection.get('pid') == 0x2d01:
            message += ' Откройте «Приборка и HUD» → «Настроить WinUSB…».'
        elif issue in ('no_winusb', 'no_verified_accessory') and selection.get('pid') == 0x2d00:
            message += ' Откройте «Драйверы USB» → «Папка Drivers» для настройки аксессуара 18D1:2D00.'
        super().__init__(message)



class ChoiceBox(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(self.palette().color(QPalette.Text), 1.5))
        x, y = self.width()-14, self.height()/2
        painter.drawPolyline([QPointF(x-4,y-2), QPointF(x,y+2), QPointF(x+4,y-2)])


class CheckBox(QCheckBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(self.palette().color(QPalette.Window), 2))
            y = self.height()/2
            painter.drawPolyline([QPointF(4,y), QPointF(8,y+4), QPointF(14,y-4)])


def label(text, name=None, wrap=False):
    result = QLabel(text)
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


class AudioIngress:
    """Fence reader callbacks before disconnect/reset on the UI thread."""
    def __init__(self, audio):
        self.audio = audio
        self.lock = threading.Lock()
        self.enabled = True

    def submit(self, packet):
        with self.lock:
            if self.enabled:
                self.audio.submit(packet)

    def close(self):
        with self.lock:
            self.enabled = False


class VideoSurface(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.image = None
        self.transform = None
        self.index = 0
        self.generation = -1
        self.pressed = False
        self.touch_input = DesktopTouchInput()
        self.input_arbiter = DesktopInputArbiter()
        self.trackpad = MacOSTrackpad()
        self.native_cancelled = False
        self.input_source = None
        self.wheel_finish = QTimer(self)
        self.wheel_finish.setSingleShot(True)
        self.wheel_finish.timeout.connect(self.finish_contacts)
        self.setAttribute(Qt.WA_AcceptTouchEvents)
        # Receive the final surviving finger as well as the initial single
        # finger. The arbiter starts indirect input only when a second arrives.
        self.setAttribute(Qt.WA_TouchPadAcceptSingleTouchEvents)
        self.setAttribute(Qt.WA_InputMethodEnabled)
        self.setMinimumSize(480, 270)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)

    def clear(self):
        self.cancel('video_cleared')
        self.image = self.transform = None
        self.index = 0
        self.generation = -1
        self.pressed = False
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        empty_background = '#edf2f8' if self.owner.theme_variant == 'light' else '#080e14'
        painter.fillRect(self.rect(), QColor('#080e14' if self.image is not None else empty_background))
        client = self.owner.client
        if self.image is not None and client and self.generation == client.decoder_generation:
            self.transform = ViewportTransform(self.image.width(), self.image.height(),
                Rect(0, 0, self.width(), self.height()), self.owner.fit.currentData(),
                self.owner.rotation.currentData(), backing_scale=self.devicePixelRatioF())
            painter.setClipRect(self.rect())
            painter.setTransform(QTransform(*self.transform.affine))
            painter.drawImage(QRectF(0, 0, self.image.width(), self.image.height()), self.image)
            points = self.touch_input.pointers
            if points:
                painter.setPen(QColor('#4da4ff'))
                painter.setBrush(QColor(77, 164, 255, 60))
                for point in points:
                    painter.drawEllipse(QPointF(point.x, point.y), 10, 10)
                if len(points) == 2:
                    painter.drawLine(QPointF(points[0].x, points[0].y), QPointF(points[1].x, points[1].y))
            painter.end()
            client.mark_presented(self.index, time.monotonic_ns())
        else:
            self.transform = None
            self.paint_preview(painter)
            painter.end()

    def paint_preview(self, painter):
        owner = self.owner
        dark = owner.theme_variant == 'dark'
        primary, muted, accent, panel, border = (
            ('#eef6ff', '#a2b5cb', '#73ded0', '#132331', '#315265') if dark else
            ('#183249', '#4b657d', '#117a80', '#ffffff', '#b5cddc'))
        painter.setRenderHint(QPainter.Antialiasing)
        width, height = owner.width.value(), owner.height.value()
        if owner.rotation.currentData() in (90, 270):
            width, height = height, width
        center = self.width()/2
        scale = min((self.width() - 60) / width, 460 / width, max(36, self.height() * .43) / height)
        w, h = width * scale, height * scale
        middle = self.height()/2 - 36
        frame = QRectF(center-w/2, middle-h/2, w, h)
        painter.setPen(QColor(border))
        painter.setBrush(QColor(panel))
        painter.drawRoundedRect(frame, 12, 12)
        painter.setClipRect(frame.adjusted(6, 6, -6, -6))
        painter.setOpacity(.38)
        for i in range(-9, 10):
            for j in range(-6, 7):
                painter.drawPoint(QPointF(center + i*24, middle + j*24))
        painter.setOpacity(1.)
        painter.setClipping(False)
        def line(y, text, size, color, bold=False):
            font = painter.font()
            font.setPixelSize(size)
            font.setBold(bold)
            painter.setFont(font)
            painter.setPen(QColor(color))
            text = painter.fontMetrics().elidedText(text, Qt.ElideRight, max(0, self.width()-36))
            painter.drawText(QRectF(8, y-15, self.width()-16, 30), Qt.AlignCenter, text)
        if w > 108 and h > 42:
            line(middle, f'{width} × {height}', 22 if w > 200 else 13, primary, True)
        painter.setBrush(QColor(accent))
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(QRectF(center-min(26,w/5), frame.bottom()-8, min(52,w*2/5), 3), 1.5, 1.5)
        line(frame.top()-24, owner.unit_name.text().strip() or 'HSD HeadUnit', 15, accent, True)
        line(frame.bottom()+28, owner.preview_title(), 18, primary, True)
        text = getattr(owner.client, 'detail', '') or owner.preview_step()
        line(frame.bottom()+57, text, 14, muted)
        pin = getattr(owner.client, 'pairing_hint', '')
        if pin:
            line(frame.bottom()+84, pin, 16, accent, True)

    def cancel(self, reason):
        self.input_arbiter.cancel()
        if self.input_source == 'native_zoom':
            self.native_cancelled = True
        self._cancel_remote(reason)

    def _cancel_remote(self, reason):
        """Release protocol contacts without forgetting physical ownership."""
        self.wheel_finish.stop()
        self.owner.gesture_frames.clear()
        if self.touch_input.active:
            self.owner.invoke(lambda: self.touch_input.cancel(reason), quiet=True)
        if self.owner.client and self.owner.client.pending_touch:
            self.owner.invoke(lambda: self.owner.client.cancel_touch(reason), quiet=True)
        self.pressed = False
        self.input_source = None
        self.update()

    def mapped_point(self, position):
        client = self.owner.client
        if not client or self.owner.busy or client.session.state != 'STREAMING' or not self.transform or self.generation != client.decoder_generation:
            return None
        result = self.transform.view_to_video(position.x(), position.y())
        return result if result and client.input_content_contains(*result) else None

    def point(self, event):
        return self.mapped_point(event.position())

    def visible_video_bounds(self):
        """Video-pixel bounds visible through fit/crop and all four rotations."""
        if self.transform is None:
            return None
        viewport, image = self.transform.viewport, self.transform.rectangle
        left, top = max(viewport.x, image.x), max(viewport.y, image.y)
        right = min(viewport.x + viewport.width, image.x + image.width)
        bottom = min(viewport.y + viewport.height, image.y + image.height)
        if right <= left or bottom <= top:
            return None
        # Right/bottom edges are exclusive in ViewportTransform. Use points
        # just inside them, then the same pixel quantization as pointer input.
        epsilon = min(1e-5, (right - left) / 4, (bottom - top) / 4)
        points = [self.transform.view_to_video(x, y)
                  for x in (left + epsilon, right - epsilon)
                  for y in (top + epsilon, bottom - epsilon)]
        if any(point is None for point in points):
            return None
        xs, ys = zip(*points)
        return Rect(min(xs), min(ys), max(xs) - min(xs) + 1, max(ys) - min(ys) + 1)

    def finish_contacts(self):
        self.wheel_finish.stop()
        self.owner.invoke(self.touch_input.finish, quiet=True)
        self.input_source = None
        self.pressed = False
        self.update()

    def begin_pinch(self, point, source):
        self.owner.cancel_typing()
        self._cancel_remote('new_' + source)
        success = self.owner.invoke(lambda: self.touch_input.begin_pinch(
            self.owner.client, *point, self.generation, source=source,
            bounds=self.visible_video_bounds()), quiet=True)
        if success: self.input_source = source
        self.update()
        return success

    def normalized_trackpad_point(self, x, y):
        """Map the whole pad to visible MD content, including display rotation."""
        client = self.owner.client
        bounds = self.visible_video_bounds()
        if client is None or bounds is None:
            return None
        content = self.touch_input._content(client)
        left, top = max(bounds.x, content.x), max(bounds.y, content.y)
        right = min(bounds.x + bounds.width, content.x + content.width) - 1
        bottom = min(bounds.y + bounds.height, content.y + content.height) - 1
        if right < left or bottom < top:
            return None
        corners = [self.transform.video_to_view(px, py)
                   for px in (math.ceil(left), math.floor(right))
                   for py in (math.ceil(top), math.floor(bottom))]
        xs, ys = zip(*corners)
        return self.mapped_point(QPointF(min(xs) + x * (max(xs) - min(xs)),
                                        min(ys) + y * (max(ys) - min(ys))))

    def touch_event(self, event):
        kind = event.type()
        if kind == QEvent.TouchCancel:
            self.cancel('qt_touch_cancel')
            return
        device = event.pointingDevice()
        indirect = device is not None and device.type() == QInputDevice.DeviceType.TouchPad
        native = (self.trackpad.read(event.timestamp()) if indirect and
                  QApplication.platformName() == 'cocoa' else None)
        if native is not None and native.cancelled:
            self.cancel('trackpad_cancel')
            return
        if native is not None:
            active, lifted = native.contacts, native.released
            source = 'trackpad'
            mapper = lambda item: self.normalized_trackpad_point(item[1], item[2])
        else:
            active, lifted = [], []
            for point in event.points():
                target = lifted if kind == QEvent.TouchEnd or point.state() == QEventPoint.State.Released else active
                target.append((point.id(), point.position()))
            source = 'qt_trackpad' if indirect else 'qt_touch'
            mapper = lambda item: self.mapped_point(item[1])
        client = self.owner.client
        maximum = contact_limit(client.touch_profile) if client else 0
        action = self.input_arbiter.contacts(len(active), maximum, indirect=indirect)
        if action == 'ignore':
            return
        if action == 'cancel':
            self._cancel_remote('touch_contact_limit')
            return
        if self.input_source not in ('trackpad', 'qt_trackpad', 'qt_touch'):
            if not active:
                return
            self.setFocus()
            self.owner.cancel_typing()
            self._cancel_remote('touch_begin')
            self.input_source = source
        elif self.input_source != source:
            # Do not mix AppKit identity values and Qt point IDs midway through
            # an interaction if a native event could not be verified.
            self.cancel('touch_source_changed')
            return
        values, released = [], []
        for rows, output in ((active, values), (lifted, released)):
            for item in rows:
                mapped = mapper(item)
                if mapped is None:
                    self.cancel('touch_outside_video')
                    return
                output.append((item[0], *mapped))
        success = self.owner.invoke(lambda: self.touch_input.contacts(
            client, values, self.generation, source=source, released=released), quiet=True)
        if not success:
            self.cancel('touch_send_failed')
        elif not values:
            self.input_source = None
        self.update()

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.WindowDeactivate, QEvent.Hide):
            self.cancel('surface_inactive')
        if (kind == QEvent.ShortcutOverride and self.owner.keyboard_ready()
                and not event.matches(QKeySequence.Quit)):
            # Let the subsequent key press reach Android while the projection
            # owns focus, instead of triggering e.g. local disconnect/save.
            event.accept()
            return True
        if (kind == QEvent.KeyPress and event.key() in (Qt.Key_Tab, Qt.Key_Backtab)
                and self.owner.keyboard_ready()):
            # QWidget normally consumes Tab for local focus traversal. When
            # typing into the projected device, it belongs to Android instead.
            if self.owner.keyboard_event(event):
                event.accept()
                return True
        if kind in (QEvent.TouchBegin, QEvent.TouchUpdate, QEvent.TouchEnd, QEvent.TouchCancel):
            self.touch_event(event)
            event.accept()
            return True
        if kind == QEvent.NativeGesture:
            gesture = event.gestureType()
            if gesture == Qt.NativeGestureType.EndNativeGesture:
                if self.input_source == 'native_zoom': self.finish_contacts()
                self.native_cancelled = False
            elif gesture == Qt.NativeGestureType.BeginNativeGesture:
                self.native_cancelled = self.input_arbiter.blocks_native_gesture
            elif gesture == Qt.NativeGestureType.ZoomNativeGesture:
                if self.input_arbiter.blocks_native_gesture or self.native_cancelled:
                    self.native_cancelled = True
                    event.accept()
                    return True
                point = self.point(event)
                if point is not None:
                    self.setFocus()
                    if self.input_source != 'native_zoom' or not self.touch_input.pinching:
                        if not self.begin_pinch(point, 'native_zoom'):
                            event.accept()
                            return True
                    self.owner.invoke(lambda: self.touch_input.scale_pinch(max(.05, 1 + event.value())), quiet=True)
                    self.update()
                elif self.input_source == 'native_zoom':
                    self.cancel('native_zoom_outside_video')
            event.accept()
            return True
        return super().event(event)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        if event.source() != Qt.MouseEventSource.MouseEventNotSynthesized:
            event.accept()
            return
        if not self.input_arbiter.pointer('down'):
            event.accept()
            return
        self.setFocus()
        self.owner.cancel_typing()
        self._cancel_remote('new_mouse_press')
        point = self.point(event)
        if point:
            if event.modifiers() & Qt.AltModifier:
                self.pressed = self.begin_pinch(point, 'alt_mouse')
            else:
                self.pressed = self.owner.invoke(lambda: self.owner.client.touch(0, *point), quiet=True)
            event.accept()
        if not self.pressed:
            self.input_arbiter.cancel()

    def mouseDoubleClickEvent(self, event):
        self.mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.pressed and self.input_arbiter.pointer('move'):
            point = self.point(event)
            if point:
                if self.input_source == 'alt_mouse':
                    self.owner.invoke(lambda: self.touch_input.drag_pinch(*point), quiet=True)
                    self.update()
                else:
                    self.owner.invoke(lambda: self.owner.client.touch(2, *point), quiet=True)
            else:
                self.cancel('pointer_outside_video')

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or event.source() != Qt.MouseEventSource.MouseEventNotSynthesized:
            return
        accepted = self.input_arbiter.pointer('up')
        if self.pressed and accepted:
            if self.input_source == 'alt_mouse':
                point = self.point(event)
                if point is None:
                    self.cancel('release_outside_video')
                else:
                    self.owner.invoke(lambda: self.touch_input.drag_pinch(*point), quiet=True)
                    self.finish_contacts()
                return
            point = self.point(event)
            if point:
                self.owner.invoke(lambda: self.owner.client.touch(1, *point), quiet=True)
                self.pressed = False
            else:
                self.cancel('release_outside_video')

    def wheelEvent(self, event):
        if event.modifiers() & (Qt.ControlModifier | Qt.MetaModifier):
            if self.input_arbiter.blocks_native_gesture:
                event.accept()
                return
            point = self.point(event)
            if point:
                self.setFocus()
                if self.input_source != 'wheel_zoom' or not self.touch_input.pinching:
                    if not self.begin_pinch(point, 'wheel_zoom'):
                        event.accept()
                        return
                delta = event.angleDelta().y() / 120 if event.angleDelta().y() else event.pixelDelta().y() / 80
                factor = math.exp(max(-1, min(1, delta * .16)))
                self.owner.invoke(lambda: self.touch_input.scale_pinch(factor), quiet=True)
                self.wheel_finish.start(180)
                self.update()
            event.accept()
        else:
            super().wheelEvent(event)

    def keyPressEvent(self, event):
        if self.owner.keyboard_event(event):
            event.accept()
        else:
            super().keyPressEvent(event)

    def inputMethodEvent(self, event):
        if event.replacementStart() or event.replacementLength():
            self.owner.show_error('Замена ранее введённого текста через IME недоступна. Используйте выделение и клавишу удаления на устройстве.')
            event.accept()
            return
        if event.commitString():
            self.owner.send_text(event.commitString())
        event.accept()

    def inputMethodQuery(self, query):
        if query == Qt.ImEnabled:
            return self.owner.keyboard_ready()
        if query == Qt.ImSurroundingText:
            return ''  # The desktop cannot read the focused Android editor.
        return super().inputMethodQuery(query)

    def focusOutEvent(self, event):
        self.owner.cancel_typing()
        self.cancel('focus_lost')
        super().focusOutEvent(event)

    def resizeEvent(self, event):
        self.cancel('viewport_resize')
        super().resizeEvent(event)


class HeadUnitWindow(QMainWindow):
    claim_waiting = Signal(object, str)

    def __init__(self, data_dir):
        super().__init__()
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.client = self.demo = None
        self.keyboard = None
        self.keyboard_start_future = None
        self.keyboard_start_requested = False
        self.last_keyboard_status = None
        self.ingress = None
        self.last_run = None
        self.last_report = None
        self.history = []
        self.busy = False
        self.usb_connect_cancel = None
        self.claim_waiting.connect(self.show_claim_wait)
        self.closing = False
        self.last_state = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='headunit-control')
        self.pending = []
        self.gesture_frames = []
        self.gesture_due = 0
        self.audio = DesktopAudioPlayer()
        self.activity = UserInitiatedActivity('HSD HeadUnit projection session')
        self.setWindowTitle(f'HSD HeadUnit Emulator {VERSION}')
        self.resize(1360, 900)
        self.setMinimumSize(1060, 680)
        self.theme_variant = 'dark'
        self.setStyleSheet(stylesheet('dark'))
        icon_path = Path(__file__).parent / 'assets/carlife-icon.png'
        if icon_path.is_file(): self.setWindowIcon(QIcon(str(icon_path)))
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.header = QWidget()
        self.header.setObjectName('header')
        head = QVBoxLayout(self.header)
        head.setContentsMargins(20, 12, 20, 12)
        head.setSpacing(12)
        bar = QHBoxLayout()
        head.addLayout(bar)
        bar.setSpacing(10)
        badge = label('CL', 'badge')
        badge.setAlignment(Qt.AlignCenter)
        badge.setFixedSize(38, 38)
        if icon_path.is_file():
            badge.setObjectName('productIcon')
            badge.setPixmap(QPixmap(str(icon_path)))
            badge.setScaledContents(True)
        bar.addWidget(badge)
        titles = QVBoxLayout()
        titles.setSpacing(3)
        titles.addWidget(label('HSD HeadUnit Emulator', 'brand'))
        system = 'macOS arm64' if sys.platform == 'darwin' else 'Windows x64' if sys.platform == 'win32' else platform.system()
        titles.addWidget(label(f'{VERSION} · {system}', 'muted'))
        bar.addLayout(titles)
        bar.addStretch()
        self.units = {}
        self.unit_list = ChoiceBox()
        self.unit_list.setMinimumWidth(178)
        self.unit_list.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.unit_list.setAccessibleName('Сохранённые головные устройства')
        self.unit_list.addItem('Свой набор', None)
        self.unit_list.activated.connect(self.select_unit)
        bar.addWidget(label('Моё ГУ', 'muted'))
        bar.addWidget(self.unit_list)
        self.quick_setup = button('Настроить ГУ', lambda: self.tabs.setCurrentIndex(self.display_index))
        bar.addWidget(self.quick_setup)
        self.demo_button = button('Демо без телефона', self.preview_demo)
        self.before_demo = None
        bar.addWidget(self.demo_button)
        bar = QHBoxLayout()
        bar.setSpacing(10)
        head.addLayout(bar)
        self.family = ChoiceBox()
        for value, title in FAMILIES.items():
            self.family.addItem(title + (' · стенд' if value == 'carplay' else ''), value)
        self.family.setAccessibleName('Протокол проекции')
        self.family.setToolTip('Протокол проекции телефона')
        bar.addWidget(self.family)
        self.transport = ChoiceBox()
        for text, value in [('USB', 'usb'), ('Wi-Fi', 'wifi'), ('TCP', 'tcp'), ('Демо', 'demo')]:
            self.transport.addItem(text, value)
        self.transport.setMinimumWidth(126)
        self.transport.setAccessibleName('Способ подключения')
        self.transport.setToolTip('Способ подключения')
        bar.addWidget(self.transport)
        self.usb_group = QWidget()
        usb_bar = QHBoxLayout(self.usb_group)
        usb_bar.setContentsMargins(0, 0, 0, 0)
        self.usb_devices = ChoiceBox()
        self.usb_devices.setMinimumWidth(240)
        self.usb_devices.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.usb_devices.setToolTip('Устройство CarLife. При подключении режим AOA включается автоматически.')
        self.usb_devices.activated.connect(self.usb_selection_activated)
        usb_bar.addWidget(self.usb_devices, 1)
        self.scan_button = button('↻', self.refresh_usb)
        self.scan_button.setFixedWidth(38)
        self.scan_button.setToolTip('Обновить список USB-устройств')
        usb_bar.addWidget(self.scan_button)
        bar.addWidget(self.usb_group, 1)
        self.tcp_group = QWidget()
        tcp_bar = QHBoxLayout(self.tcp_group)
        tcp_bar.setContentsMargins(0, 0, 0, 0)
        self.host = QLineEdit('127.0.0.1')
        self.host.setPlaceholderText('IP или имя хоста')
        self.port = QSpinBox(); self.port.setRange(1, 65535); self.port.setValue(7240)
        self.port.setFixedWidth(90)
        tcp_bar.addWidget(self.host, 1); tcp_bar.addWidget(self.port)
        bar.addWidget(self.tcp_group, 1)
        self.wifi_group = QWidget()
        wifi_bar = QHBoxLayout(self.wifi_group)
        wifi_bar.setContentsMargins(0, 0, 0, 0)
        self.wifi_host = ChoiceBox()
        self.wifi_host.setEditable(True)
        self.wifi_host.setInsertPolicy(QComboBox.NoInsert)
        self.wifi_host.lineEdit().setPlaceholderText('IP телефона в сети Wi-Fi')
        self.wifi_host.setMinimumWidth(180)
        self.wifi_host.setToolTip('Выберите найденный телефон или введите его IP. Порты CarLife определяются автоматически.')
        wifi_bar.addWidget(self.wifi_host, 1)
        self.wifi_scan = button('Найти', self.refresh_wifi)
        self.wifi_scan.setToolTip('Искать телефоны CarLife в общей сети в течение 5 секунд')
        wifi_bar.addWidget(self.wifi_scan)
        bar.addWidget(self.wifi_group, 1)
        self.local_interface = ChoiceBox()
        self.local_interface.setAccessibleName('Сетевой интерфейс компьютера')
        self.local_interface.setToolTip('Локальный адрес компьютера. Для HiCar выберите USB-сеть телефона.')
        self.local_group = QWidget()
        local_layout = QHBoxLayout(self.local_group)
        local_layout.setContentsMargins(0, 0, 0, 0)
        self.local_interface.setMinimumWidth(152)
        self.local_interface.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.listen_port = QSpinBox()
        self.listen_port.setRange(1, 65535)
        self.listen_port.setToolTip('Порт компьютера')
        self.listen_port.setAccessibleName('Порт компьютера')
        self.peer_ip = QLineEdit()
        self.peer_ip.setMaximumWidth(170)
        self.peer_ip.setPlaceholderText('IPv4 отправителя')
        local_layout.addWidget(self.local_interface, 1)
        local_layout.addWidget(self.listen_port)
        local_layout.addWidget(self.peer_ip)
        local_layout.addWidget(button('↻', self.refresh_interfaces))
        bar.addWidget(self.local_group, 1)
        self.demo_header = label('Встроенное устройство · без USB', 'muted')
        bar.addWidget(self.demo_header, 1)
        self.connect_button = button('Подключить', self.connect_session, True)
        self.disconnect_button = button('Отключить', self.disconnect_session)
        for action in (self.connect_button, self.disconnect_button):
            action.setMinimumWidth(150)
            bar.addWidget(action)
        layout.addWidget(self.header)
        self.wifi_hint = label('Wi-Fi: подключите компьютер и телефон к одной сети или точке доступа телефона. '
            'В HeadSwap выберите Wi-Fi и нажмите «Подключить», затем найдите телефон здесь.', 'muted', wrap=True)
        self.wifi_hint.setContentsMargins(18, 6, 18, 6)
        layout.addWidget(self.wifi_hint)

        navigation = QHBoxLayout()
        navigation.setContentsMargins(18, 10, 18, 10)
        navigation.setSpacing(12)
        self.tabs = QTabBar()
        self.tabs.setExpanding(False)
        self.tabs.setDrawBase(False)
        self.tabs.addTab('Экран')
        navigation.addWidget(self.tabs)
        navigation.addStretch()
        self.driver_shortcut = button('Драйверы USB', self.show_windows_drivers)
        navigation.addWidget(self.driver_shortcut)
        self.sound_enabled = CheckBox('Звук')
        self.sound_enabled.setChecked(True)
        self.sound_enabled.setFixedWidth(80)
        navigation.addWidget(self.sound_enabled)
        self.header_volume = QSlider(Qt.Horizontal)
        self.header_volume.setRange(0, 100); self.header_volume.setValue(70)
        self.header_volume.setFixedWidth(90)
        navigation.addWidget(self.header_volume)
        self.header_volume_label = label('70%', 'muted')
        self.header_volume_label.setFixedWidth(32)
        navigation.addWidget(self.header_volume_label)
        layout.addLayout(navigation)
        self.error_label = label('', 'error', True)
        self.error_label.setTextFormat(Qt.PlainText)
        self.error_label.hide()
        layout.addWidget(self.error_label)

        self.body = QStackedWidget()
        self.splitter = QSplitter()
        stage = QWidget()
        stage_layout = QVBoxLayout(stage)
        stage_layout.setContentsMargins(24, 8, 24, 16)
        stage_layout.setSpacing(12)
        self.video = VideoSurface(self)
        self.video.setObjectName('video')
        stage_layout.addWidget(self.video, 1)
        controls = QHBoxLayout()
        self.stream_buttons = []
        for text, action in [('⌂  Домой','home'), ('←  Назад','back'), ('◀◀','previous'), ('▶','play'), ('■','stop'), ('▶▶','next')]:
            b = button(text, lambda checked=False, a=action: self.control(a))
            b.setToolTip({'play':'Воспроизведение','stop':'Остановка','previous':'Предыдущий трек','next':'Следующий трек'}.get(action, text))
            b.setProperty('hardKey', action)
            controls.addWidget(b)
            self.stream_buttons.append(b)
        controls.addStretch()
        self.pause_button = button('Пауза видео', self.toggle_pause)
        controls.addWidget(self.pause_button)
        controls.addWidget(button('Снимок', self.screenshot))
        controls.addWidget(button('⛶', self.fullscreen))
        stage_layout.addLayout(controls)
        self.stats = label('Подключите устройство в верхней панели', 'muted')
        self.stats.setAlignment(Qt.AlignCenter)
        stage_layout.addWidget(self.stats)
        self.splitter.addWidget(stage)
        self.inspector = QStackedWidget()
        self.inspector.setObjectName('inspector')
        self.inspector.setMinimumWidth(325)
        self.inspector.setMaximumWidth(420)
        self.splitter.addWidget(self.inspector)
        self.splitter.setSizes([1000, 340])
        self.hud_tab()
        self.display_tab()
        self.input_tab()
        self.audio_tab()
        self.body.addWidget(self.splitter)

        diagnostics = QWidget()
        details = QVBoxLayout(diagnostics)
        details.setContentsMargins(24, 12, 24, 20)
        details.addWidget(label('Диагностика сессии', 'brand'))
        self.notice = label('Выберите устройство и нажмите «Подключить».', 'notice', True)
        details.addWidget(self.notice)
        actions = QHBoxLayout()
        actions.addWidget(button('Экспорт отчёта', self.export_report))
        actions.addWidget(button('Папка сессии', self.open_run))
        actions.addStretch()
        details.addLayout(actions)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1000)
        details.addWidget(self.log, 1)
        details.addWidget(label('USB AOA · H.264 · MEDIA / TTS / VR · журнал и снимки сохраняются в папке сессии', 'muted', True))
        self.body.addWidget(diagnostics)
        self.diagnostics = diagnostics
        self.tabs.addTab('Диагностика')
        layout.addWidget(self.body, 1)
        self.state = label('●  Отключено', 'footer')
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 18, 0)
        footer.addWidget(self.state, 1)
        self.sound_summary = label('', 'muted')
        self.sound_summary.setContentsMargins(0, 0, 14, 0)
        footer.addWidget(self.sound_summary)
        footer.addWidget(label('Тема', 'muted'))
        self.theme = ChoiceBox()
        for title, value in [('Тёмная', 'dark'), ('Светлая', 'light'), ('Системная', 'system')]:
            self.theme.addItem(title, value)
        self.theme.setFixedWidth(132)
        self.theme.setAccessibleName('Тема приложения')
        footer.addWidget(self.theme)
        layout.addLayout(footer)
        self.setCentralWidget(root)
        self.frame_wake = FrameWake(self.refresh_frame, self)
        self.tabs.currentChanged.connect(self.tab_changed)
        self.family.currentIndexChanged.connect(self.family_changed)
        self.transport.currentIndexChanged.connect(self.transport_changed)
        self.header_volume.valueChanged.connect(self.volume.setValue)
        self.volume.valueChanged.connect(self.header_volume.setValue)
        self.sound_enabled.toggled.connect(lambda enabled: self.muted.setChecked(not enabled))
        self.muted.toggled.connect(lambda muted: self.sound_enabled.setChecked(not muted))
        self.theme.currentIndexChanged.connect(self.apply_theme)
        QApplication.instance().styleHints().colorSchemeChanged.connect(self.apply_theme)
        self.setup_menu()
        self.last_endpoint = None
        self.saved_output = None
        self.refresh_interfaces()
        self.load_settings()
        self.watch_unit_changes()
        self.apply_theme()
        self.refresh_audio()
        from PySide6.QtMultimedia import QMediaDevices
        self.media_devices = QMediaDevices(self)
        self.media_devices.audioOutputsChanged.connect(self.refresh_audio)
        self.transport_changed()
        self.tab_changed(0)
        self.refresh_buttons()
        self.metrics_time = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(33)
        self.log_event('Готово. Выберите протокол проекции и способ подключения.')
        QTimer.singleShot(0, self.refresh_usb)

    def apply_theme(self, *_):
        choice = self.theme.currentData()
        if choice == 'system':
            choice = 'dark' if QApplication.instance().styleHints().colorScheme() == Qt.ColorScheme.Dark else 'light'
        self.theme_variant = choice
        palette = QPalette()
        colors = ({'Window':'#f4f6f9', 'WindowText':'#202b3b', 'Base':'#ffffff', 'AlternateBase':'#edf2f8',
                   'Text':'#202b3b', 'Button':'#ffffff', 'ButtonText':'#202b3b', 'Highlight':'#167d95',
                   'HighlightedText':'#ffffff', 'ToolTipBase':'#ffffff', 'ToolTipText':'#202b3b'} if choice == 'light' else
                  {'Window':'#10151e', 'WindowText':'#e8edf5', 'Base':'#101823', 'AlternateBase':'#192231',
                   'Text':'#e8edf5', 'Button':'#253145', 'ButtonText':'#e8edf5', 'Highlight':'#367d80',
                   'HighlightedText':'#ffffff', 'ToolTipBase':'#151d29', 'ToolTipText':'#e8edf5'})
        for role, color in colors.items():
            palette.setColor(getattr(QPalette.ColorRole, role), QColor(color))
        self.setPalette(palette)
        self.setStyleSheet(stylesheet(choice))
        self.video.update()
        if hasattr(self.client, 'set_night_mode'):
            self.invoke(lambda: self.client.set_night_mode(choice == 'dark'))

    def tab_changed(self, index):
        self.cancel_typing()
        self.video.cancel('tab_changed')
        self.body.setCurrentWidget(self.diagnostics if index == self.tabs.count() - 1 else self.splitter)
        self.inspector.setVisible(1 <= index <= self.inspector.count())
        if 1 <= index <= self.inspector.count():
            self.inspector.setCurrentIndex(index - 1)
        if index == self.hud_tab_index:
            self.refresh_cluster()

    def preview_demo(self):
        if self.client or self.busy or self.closing:
            return
        self.before_demo = self.unit_settings(), self.unit_list.currentData()
        self.tabs.setCurrentIndex(0)
        self.start_cluster_demo()

    def start_cluster_demo(self):
        if self.closing or self.busy or self.client:
            return
        self.family.setCurrentIndex(self.family.findData('carlife'))
        self.transport.setCurrentIndex(self.transport.findData('demo'))
        self.connect_session()

    def refresh_cluster(self):
        cluster = getattr(self.client.session, 'cluster', None) if self.client else None
        self.cluster.refresh(cluster, demo=self.demo is not None)
        self.cluster.demo_button.setEnabled(not self.busy and not self.client and not self.closing)

    def tab(self, title):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 16, 16, 12)
        layout.setSpacing(12)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(page)
        self.inspector.addWidget(area)
        self.tabs.addTab(title)
        return layout

    def hud_tab(self):
        layout = self.tab('Приборка и HUD')
        self.hud_tab_index = self.tabs.count() - 1
        self.cluster = ClusterPage(self.start_cluster_demo)
        layout.addWidget(self.cluster)
        protocol_box = self.carlife_options = QGroupBox('Протокол CarLife')
        form = QFormLayout(protocol_box)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.protocol_profile = ChoiceBox()
        self.protocol_profile.addItem('CarLife 2.0 · Honda', DESKTOP_PROFILE)
        for key, (major, minor) in VERSIONS.items():
            self.protocol_profile.addItem(f'CarLife {major}.{minor} · с авторизацией', key)
        form.addRow('Версия ГУ', self.protocol_profile)
        self.oem_channel = QLineEdit()
        self.oem_channel.setPlaceholderText('Если выдан Baidu')
        self.oem_channel.setMaxLength(128)
        self.cuid = QLineEdit(uuid.uuid4().hex)
        self.cuid.setMaxLength(128)
        self.cuid.setToolTip('Идентификатор этой установки. Можно указать CUID своего ГУ.')
        form.addRow('Канал OEM', self.oem_channel)
        form.addRow('CUID', self.cuid)
        self.require_encryption = CheckBox('Требовать шифрование RSA/AES')
        form.addRow(self.require_encryption)
        registration_row = QWidget()
        row = QHBoxLayout(registration_row)
        row.setContentsMargins(0, 0, 0, 0)
        self.registration_file = QLineEdit()
        self.registration_file.setPlaceholderText('Необязательно')
        self.registration_file.setClearButtonEnabled(True)
        row.addWidget(self.registration_file)
        row.addWidget(button('Обзор…', self.choose_registration))
        form.addRow('Файл активации OEM', registration_row)
        def update_identity_fields():
            modern = self.protocol_profile.currentData() in VERSIONS
            for field in (self.oem_channel, self.cuid, self.require_encryption, registration_row):
                form.setRowVisible(field, modern)
        self.protocol_profile.currentIndexChanged.connect(update_identity_fields)
        update_identity_fields()
        self.protocol_box = protocol_box
        self.driver_group = QGroupBox('Драйвер Windows')
        driver_box = QVBoxLayout(self.driver_group)
        self.driver_status = label('', 'muted', True)
        driver_box.addWidget(self.driver_status)
        self.driver_button = button('Настроить WinUSB…', self.setup_windows_driver)
        driver_box.addWidget(self.driver_button)
        self.driver_files = button('Папка Drivers', self.open_driver_files)
        driver_box.addWidget(self.driver_files)
        layout.addWidget(self.driver_group)
        self.demo_group = QGroupBox('Встроенный тест')
        box = QVBoxLayout(self.demo_group)
        box.addWidget(label('Локальный видеопоток и звук для проверки приложения без устройства.', 'muted', True))
        self.demo_tone = CheckBox('Тестовый тон 440 Гц')
        self.demo_tone.toggled.connect(self.set_demo_tone)
        box.addWidget(self.demo_tone)
        self.demo_group.setVisible(False)
        self.reconnect_button = button('Переподключить', self.reconnect_session)
        layout.addWidget(self.reconnect_button)
        layout.addStretch()

    def choose_registration(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Регистрация вашего ГУ', '', 'CarLife OEM (*.json)')
        if path:
            self.registration_file.setText(path)

    def display_tab(self):
        layout = self.tab('Параметры ГУ')
        self.display_index = self.tabs.count() - 1
        layout.addWidget(label('Головное устройство', 'brand'))
        self.unit_name = QLineEdit('HSD HeadUnit')
        self.unit_name.setMaxLength(48)
        self.unit_name.setPlaceholderText('Название ГУ')
        self.unit_name.setToolTip('Название для предпросмотра и протоколов с поддержкой имени устройства')
        self.unit_name.setAccessibleName('Название ГУ')
        layout.addWidget(self.unit_name)
        actions = QHBoxLayout()
        actions.addWidget(button('Сохранить ГУ…', self.save_unit))
        self.remove_unit = button('Удалить', self.delete_unit)
        self.remove_unit.setEnabled(False)
        actions.addWidget(self.remove_unit)
        layout.addLayout(actions)
        layout.addWidget(label('Разрешение экрана', 'muted'))
        presets = ChoiceBox()
        for w, h in ((1280,720), (800,480), (1024,600), (1024,768), (1280,480),
                     (1280,800), (1920,720), (1920,1080), (2560,1440), (720,1280)):
            common = math.gcd(w, h)
            presets.addItem(f'{w} × {h}   ·   {w//common}:{h//common}', (w, h))
        presets.addItem('Свой размер', None)
        self.presets = presets
        layout.addWidget(presets)
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.width = QSpinBox(); self.width.setRange(160,4096); self.width.setSingleStep(2); self.width.setValue(1280)
        self.height = QSpinBox(); self.height.setRange(120,4096); self.height.setSingleStep(2); self.height.setValue(720)
        self.fps = QSpinBox(); self.fps.setRange(1,60); self.fps.setValue(30)
        form.addRow('Ширина, px', self.width); form.addRow('Высота, px', self.height); form.addRow('Частота, fps', self.fps)
        self.dpi = QSpinBox()
        self.dpi.setRange(80, 640)
        self.dpi.setValue(160)
        self.dpi.setSingleStep(10)
        form.addRow('Плотность, DPI', self.dpi)
        self.display_form = form
        layout.addLayout(form)
        self.mode_info = label('', 'muted', True)
        layout.addWidget(self.mode_info)
        presets.currentIndexChanged.connect(self.preset_changed)
        self.fallback = CheckBox('Принять режим от устройства')
        self.fallback.setToolTip('Разрешить размер и частоту кадров, предложенные MD при согласовании потока.')
        self.fallback.setChecked(True)
        layout.addWidget(self.fallback)
        self.apply_button = button('Применить и переподключить', self.reconnect_session, True)
        layout.addWidget(self.apply_button)
        layout.addWidget(self.protocol_box)
        layout.addWidget(self.demo_group)
        box = QGroupBox('Отображение')
        form = QFormLayout(box)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.fit = ChoiceBox(); self.fit.addItem('Вписать целиком', 'fit'); self.fit.addItem('Заполнить с обрезкой', 'crop')
        self.rotation = ChoiceBox()
        for n in (0,90,180,270): self.rotation.addItem(f'{n}°',n)
        form.addRow('Масштаб', self.fit); form.addRow('Поворот', self.rotation)
        self.fit.currentIndexChanged.connect(self.viewport_changed)
        self.rotation.currentIndexChanged.connect(self.viewport_changed)
        layout.addWidget(box)
        self.touch_profile = ChoiceBox()
        self.touch_profile.addItem('Один указатель', 'legacy-single')
        self.touch_profile.addItem('Мультитач · 2 касания', 'legacy-dual')
        self.touch_profile.addItem('Мультитач · Action3', 'action3-multi')
        self.touch_profile.setCurrentIndex(1)
        self.touch_label = label('Профиль касаний', 'muted')
        layout.addWidget(self.touch_label)
        layout.addWidget(self.touch_profile)
        gestures = QHBoxLayout()
        self.pinch_in = button('Масштаб −', lambda: self.gesture('pinch-in'))
        self.pinch_out = button('Масштаб +', lambda: self.gesture('pinch-out'))
        gestures.addWidget(self.pinch_in); gestures.addWidget(self.pinch_out)
        layout.addLayout(gestures)
        self.gesture_hint = label('Сведите пальцы на трекпаде или экране. Для мыши используйте Alt и перетаскивание либо Ctrl и колесо.', 'muted', True)
        layout.addWidget(self.gesture_hint)
        self.reset_button = button('Запросить перезапуск видео', lambda: self.invoke(lambda: self.client.reset()))
        layout.addWidget(self.reset_button)
        layout.addStretch()

    def input_tab(self):
        layout = self.tab('Ввод')
        layout.addWidget(label('Клавиатура и текст', 'brand'))
        self.hid_enabled = CheckBox('Клавиатура по USB')
        self.hid_enabled.setChecked(True)
        self.hid_enabled.setToolTip('Применяется при подключении. Текст передаётся как нажатия физической USB-клавиатуры.')
        layout.addWidget(self.hid_enabled)
        layout.addWidget(label('Раскладка на Android', 'muted'))
        self.keyboard_layout = ChoiceBox()
        self.keyboard_layout.addItem('English (US)', 'us')
        self.keyboard_layout.addItem('Русская (ЙЦУКЕН)', 'ru')
        layout.addWidget(self.keyboard_layout)
        layout.addWidget(label('Выберите такую же раскладку физической клавиатуры на Android. Caps Lock должен быть выключен.', 'muted', True))
        self.keyboard_status = label('Клавиатура доступна при подключении по USB AOA 2.0.', 'notice', True)
        layout.addWidget(self.keyboard_status)
        self.text_input = QPlainTextEdit()
        self.text_input.setObjectName('inputText')
        self.text_input.setPlaceholderText('Текст для активного поля на Android')
        self.text_input.setFixedHeight(110)
        self.text_input.setTabChangesFocus(True)
        layout.addWidget(self.text_input)
        self.send_text_button = button('Отправить текст', self.send_editor_text, True)
        self.paste_button = button('Вставить текст из буфера', self.paste_clipboard)
        self.cancel_typing_button = button('Остановить ввод', self.cancel_typing)
        layout.addWidget(self.send_text_button)
        layout.addWidget(self.paste_button)
        layout.addWidget(self.cancel_typing_button)
        layout.addWidget(label('Щёлкните по полю на экране устройства и печатайте. Ctrl/Cmd + V вставляет текст из буфера компьютера. Текст и буфер Android обратно не считываются.', 'muted', True))
        layout.addWidget(label('Для TCP доступны стрелки, Enter, Esc, Home и мультимедийные клавиши. Текст требует USB AOA 2.0.', 'muted', True))
        layout.addStretch()

    def keyboard_ready(self):
        return bool(self.keyboard and self.keyboard.snapshot()['available'] and self.client and
                    self.client.session.state == 'STREAMING' and not self.busy and
                    not self.client.stopped and not self.client.halt.is_set())

    def send_text(self, text):
        if not self.keyboard_ready():
            self.show_error('Ввод текста доступен при активном подключении USB и готовой клавиатуре AOA 2.0.')
            return False
        if not text:
            return False
        self.video.cancel('keyboard_text')
        return self.invoke(lambda: self.keyboard.submit_text(text, self.keyboard_layout.currentData()), quiet=True)

    def send_editor_text(self):
        if self.send_text(self.text_input.toPlainText()):
            self.log_event('Текст поставлен в очередь ввода; содержимое не записывается в журнал.')

    def paste_clipboard(self):
        # This is the only clipboard read: an explicit user click or paste key.
        # Even unsupported sessions leave the host clipboard untouched/unread.
        if not self.keyboard_ready():
            self.show_error('Вставка текста требует активной USB-клавиатуры AOA 2.0.')
            return
        text = QApplication.clipboard().text()
        if text:
            self.send_text(text)
        else:
            self.show_error('В буфере обмена нет текста.')

    def cancel_typing(self):
        if self.keyboard: self.keyboard.cancel_pending()

    def keyboard_event(self, event):
        if not self.client or self.busy or self.client.session.state != 'STREAMING':
            return False
        try:
            command = qt_keyboard_command(event, self.keyboard_layout.currentData())
            if command.kind == 'paste':
                self.paste_clipboard()
            elif command.kind == 'ignore':
                return False
            elif self.keyboard_ready() and command.kind == 'key':
                self.video.cancel('keyboard_key')
                self.keyboard.submit_key(command.usage, command.modifiers)
            elif self.keyboard_ready() and command.kind == 'text':
                self.send_text(command.text)
            elif command.hard_key:
                self.control(command.hard_key)
            elif command.kind in ('key', 'text'):
                self.show_error('Для этой клавиши требуется готовая USB-клавиатура AOA 2.0. Откройте вкладку «Ввод».')
            else:
                return False
        except Exception as error:
            self.show_error(error)
        return True

    def update_keyboard_status(self):
        if not self.keyboard:
            self.keyboard_status.setText('Клавиатура доступна при подключении по USB AOA 2.0.')
        else:
            status = self.keyboard.snapshot()
            if status['available']:
                text = f'USB-клавиатура готова · отправлено {status["sent_keys"]} · в очереди {status["pending_keys"]}'
            elif status['status'] in ('idle', 'starting') and self.client and self.client.backend == 'DIRECT_USB_AOA':
                text = ('USB-клавиатура подключается…' if self.keyboard_start_requested else
                        'USB-клавиатура ожидает запуска CarLife.')
            elif status['status'] == 'failed':
                text = 'USB-клавиатура недоступна: ' + str(status['error'] or status['reason'])
            elif self.client and self.client.backend != 'DIRECT_USB_AOA':
                text = 'TCP / демо: клавиши навигации CarLife доступны. Для текста подключите устройство по USB AOA 2.0.'
            else:
                text = 'USB-клавиатура недоступна: ' + str(status['reason'] or status['status'])
            self.keyboard_status.setText(text)
            if status['status'] != self.last_keyboard_status:
                self.last_keyboard_status = status['status']
                self.log_event('Клавиатура: ' + text)
        ready = self.keyboard_ready()
        self.send_text_button.setEnabled(ready)
        self.paste_button.setEnabled(ready)
        self.cancel_typing_button.setEnabled(bool(self.keyboard and self.keyboard.snapshot()['pending_keys']))

    def audio_tab(self):
        layout = self.tab('Звук')
        layout.addWidget(label('Звук на компьютере', 'brand'))
        layout.addWidget(label('Устройство вывода', 'muted'))
        self.output_device = ChoiceBox()
        self.output_device.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.output_device.setMinimumContentsLength(12)
        self.output_device.currentIndexChanged.connect(self.output_changed)
        layout.addWidget(self.output_device)
        layout.addWidget(button('Обновить аудиоустройства', self.refresh_audio))
        tone_button = button('Проверить динамики', self.check_speakers)
        tone_button.setToolTip('Воспроизвести короткий тестовый тон на компьютере.')
        layout.addWidget(tone_button)
        self.tone_result = label('', 'muted', True)
        self.tone_result.hide()
        layout.addWidget(self.tone_result)
        self.volume_label = label('Громкость 70%')
        layout.addWidget(self.volume_label)
        self.volume = QSlider(Qt.Horizontal); self.volume.setRange(0,100); self.volume.setValue(70)
        self.volume.valueChanged.connect(self.volume_changed)
        layout.addWidget(self.volume)
        self.muted = CheckBox('Выключить звук')
        self.muted.toggled.connect(lambda value: self.audio.set_muted(value))
        layout.addWidget(self.muted)
        self.capture = CheckBox('Сохранять PCM в WAV • до 8 MiB')
        layout.addWidget(self.capture)
        layout.addWidget(label('Запись WAV доступна в CarLife со следующего подключения. Микрофон выключен.', 'muted', True))
        self.audio_hint = label('', 'muted', True)
        layout.addWidget(self.audio_hint)
        self.audio_status = label('Ожидание звука', 'notice', True)
        layout.addWidget(self.audio_status)
        layout.addWidget(label('Регулятор меняет громкость только в эмуляторе.', 'muted', True))
        layout.addStretch()

    def setup_menu(self):
        menu = self.menuBar().addMenu('Сессия')
        for text, shortcut, fn in [('Подключить','Ctrl+Return',self.connect_session),('Отключить','Ctrl+D',self.disconnect_session),('Сохранить снимок','Ctrl+S',self.screenshot),('Полный экран','Ctrl+Meta+F',self.fullscreen)]:
            action = QAction(text, self); action.setShortcut(QKeySequence(shortcut)); action.triggered.connect(fn); menu.addAction(action)
        quit_action = QAction('Завершить',self); quit_action.setShortcut(QKeySequence.Quit); quit_action.triggered.connect(self.close); menu.addAction(quit_action)

    def log_event(self, text):
        self.log.appendPlainText(f'{datetime.now().strftime("%H:%M:%S")}  {text}')

    def show_error(self, error):
        text = str(error)
        self.error_label.setText(text); self.error_label.show()
        self.log_event('Ошибка: ' + text)

    def show_claim_wait(self, attempt, owner):
        if attempt is self.usb_connect_cancel and not attempt.is_set():
            message = _owner_hint(owner) + ' Ожидаю освобождения интерфейса…'
            self.error_label.setText(message)
            self.error_label.show()
            self.state.setText('●  Ожидание USB')
            self.log_event(message)

    def invoke(self, fn, quiet=False):
        try:
            fn()
            if not quiet: self.log_event('Команда отправлена')
            return True
        except Exception as error:
            self.show_error(error)
            return False

    def submit(self, work, done, on_error=None):
        self.busy = True
        self.refresh_buttons()
        self.pending.append((self.executor.submit(work), done, on_error))

    def refresh_interfaces(self):
        previous = self.local_interface.currentData()
        self.local_interface.clear()
        entries = sorted(interfaces(), key=lambda row: row[0].startswith('127.'))
        for address, prefix, name in entries:
            if 1 <= prefix <= 32:
                self.local_interface.addItem(f'{name} · {address}', address)
                self.local_interface.setItemData(self.local_interface.count()-1, prefix, Qt.UserRole+1)
        if self.local_interface.findData(previous) >= 0:
            self.local_interface.setCurrentIndex(self.local_interface.findData(previous))

    def family_changed(self):
        family = self.family.currentData()
        current = self.transport.currentData()
        labels = {'usb':'USB', 'wifi':'Wi-Fi', 'tcp':'TCP', 'demo':'Демо', 'ncm':'USB NCM', 'listen':'TCP · стенд'}
        if family == 'aa':
            labels.update(listen='Wi-Fi · ждать HSD', tcp='Wi-Fi · к телефону')
        self.transport.blockSignals(True)
        self.transport.clear()
        for mode in MODES[family]:
            self.transport.addItem(labels[mode], mode)
        if current in MODES[family] and family == 'carlife':
            self.transport.setCurrentIndex(self.transport.findData(current))
        self.transport.blockSignals(False)
        self.carlife_options.setVisible(family == 'carlife')
        self.transport_changed()

    def transport_changed(self):
        if not hasattr(self, 'tcp_group'): return
        kind = self.transport.currentData()
        self.usb_group.setVisible(kind == 'usb')
        self.tcp_group.setVisible(kind == 'tcp')
        family = self.family.currentData()
        listen = family != 'carlife' and kind in ('listen', 'wifi', 'ncm')
        self.local_group.setVisible(listen)
        self.listen_port.setVisible(kind == 'listen')
        self.peer_ip.setVisible(family == 'carplay')
        self.display_form.setRowVisible(self.dpi, family in ('aa', 'iccoa'))
        single = family in ('carplay', 'hicar')
        self.touch_label.setText('Касания · один указатель' if single else 'Профиль касаний')
        for widget in (self.touch_profile, self.gesture_hint, self.pinch_in, self.pinch_out):
            widget.setVisible(not single)
        self.touch_profile.setEnabled(not single and not self.client and not self.busy)
        self.reset_button.setVisible(family == 'carlife')
        self.fallback.setVisible(family == 'carlife')
        self.wifi_group.setVisible(kind == 'wifi' and family == 'carlife')
        if self.last_endpoint != (family, kind):
            if kind == 'listen':
                self.listen_port.setValue({'aa':5288, 'iccoa':57209, 'carplay':7000}[family])
            if kind == 'tcp':
                self.port.setValue(5277 if family == 'aa' else 7240)
            self.last_endpoint = (family, kind)
        if kind == 'usb':
            hint = f'Откройте {FAMILIES[family]} в HSD. Выберите телефон и разрешите доступ к USB-аксессуару.'
        elif kind == 'demo':
            hint = 'Проверьте размер экрана, управление и приборку без телефона. Тестовый тон включается в параметрах ГУ.'
        elif kind == 'tcp':
            hint = ('В HSD запустите сервер Android Auto и укажите здесь IP телефона и порт.' if family == 'aa'
                    else 'Укажите адрес и порт тестового сервера CarLife. Для обычного подключения по сети выберите Wi-Fi.')
        else:
            hint = {
                'carlife': 'Подключите телефон и компьютер к одной сети. Запустите Wi-Fi в HSD и нажмите «Найти».',
                'carbit': 'Выберите адрес компьютера, нажмите «Подключить» и запустите CarbitLink по Wi-Fi в HSD.',
                'hicar': 'Включите USB NCM на телефоне. Выберите адрес USB-сети компьютера и запустите HiCar USB в HSD.',
                'aa': 'Выберите адрес компьютера и нажмите «Ждать HSD». В Android Auto на телефоне укажите этот адрес и порт ГУ.',
                'erya': 'Выберите адрес компьютера в общей сети и откройте Car-Link / CarAuto по Wi-Fi в HSD.',
                'iccoa': 'Стенд ICCOA с готовым IP-соединением. Для обычного HSD выберите USB. Bluetooth-сопряжения здесь нет.',
                'carplay': 'Стенд AirPlay после iAP2. Выберите адрес компьютера и введите IP отправителя. Обычный HSD требует аппаратный аксессуар.'
            }[family]
        self.wifi_hint.setText(hint)
        self.wifi_hint.setVisible(not self.client)
        self.connect_button.setText('Запустить демо' if kind == 'demo' else 'Ждать HSD' if kind == 'listen' else 'Подключить')
        self.audio_hint.setText('В CarbitLink HSD передаёт только изображение. Используйте динамик телефона или Bluetooth.'
            if family == 'carbit' else 'Для проверки звука включите тестовый тон в параметрах ГУ.'
            if kind == 'demo' else 'Выберите в HSD вывод звука через проекцию и запустите музыку на телефоне.')
        self.usb_devices.setToolTip(f'Устройство {FAMILIES[family]}. Подключение включает AOA.')
        self.hid_enabled.setEnabled(family == 'carlife')
        self.capture.setEnabled(family == 'carlife')
        self.fallback.setEnabled(family == 'carlife')
        self.demo_group.setVisible(kind == 'demo')
        self.demo_header.setVisible(kind == 'demo')
        self.update_preview()
        if hasattr(self, 'driver_group'):
            available = _windows_driver_ui() and kind in ('usb', 'ncm')
            self.driver_shortcut.setVisible(available)
            self.driver_group.setVisible(available)
            self.driver_button.setVisible(kind == 'usb')
            if kind == 'ncm':
                self.driver_files.setText('Инструкция по USB NCM')
                self.driver_status.setText('Для HiCar включите USB NCM на телефоне. Windows 11 использует '
                                           'сетевой драйвер UsbNcm. Обновите список адресов и выберите USB-сеть.')
            elif kind == 'usb':
                self.driver_files.setText('Папка Drivers')
                self.driver_status.setText(f'Для {FAMILIES[family]} по USB нужен WinUSB. Если после перехода в AOA '
                                           'виден только ADB, проверьте интерфейс аксессуара. В папке Drivers есть '
                                           'Zadig и инструкция для ручной установки без интернета.')

    def show_windows_drivers(self):
        self.tabs.setCurrentIndex(self.hud_tab_index)
        self.inspector.currentWidget().ensureWidgetVisible(self.driver_group)

    def open_driver_files(self):
        drivers = Path(__file__).resolve().parents[1] / 'Drivers'
        target = drivers / 'README.ru.txt' if self.transport.currentData() == 'ncm' else drivers
        if not target.exists() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
            self.driver_status.setText('Распакуйте Windows ZIP целиком. Папка Drivers должна находиться рядом с HSDHeadUnitEmulator.exe.')

    def refresh_wifi(self):
        if self.busy or self.client or self.closing:
            return
        self.error_label.hide()
        previous = self.wifi_host.currentText().strip()
        self.log_event('Wi-Fi: поиск телефонов CarLife…')
        def done(phones):
            self.wifi_host.clear()
            for phone in phones:
                self.wifi_host.addItem(phone.host)
            if previous and (not phones or any(phone.host == previous for phone in phones)):
                self.wifi_host.setEditText(previous)
            self.log_event(f'Wi-Fi: найдено телефонов {len(phones)}')
            if not phones:
                self.show_error('Телефон не найден. Включите Wi-Fi-подключение в HeadSwap. '
                    'Если сеть блокирует обнаружение, введите IP телефона вручную; проверьте брандмауэр и изоляцию клиентов Wi-Fi.')
        self.submit(discover_phones, done)

    def _confirm_driver_setup(self, plan):
        dialog = QMessageBox(self)
        dialog.setWindowTitle('Настройка WinUSB')
        dialog.setIcon(QMessageBox.Icon.Question)
        register = plan.action == 'register'
        protocol = self.family.currentText()
        dialog.setText(f'Зарегистрировать интерфейс {protocol}?' if register else
                       f'Назначить системный драйвер Microsoft WinUSB интерфейсу {protocol}?')
        dialog.setInformativeText(f'Устройство: 18D1:2D01, порт {plan.identity.physical_key}.\n'
                                  f'Интерфейс: {plan.target.hardware_id}.\n\n'
                                  + ('WinUSB уже назначен. Будет зарегистрирован путь доступа для приложений.'
                                     if register else 'Текущий драйвер этого интерфейса может быть заменён.')
                                  + ' Windows может запросить права администратора для помощника.')
        install = dialog.addButton('Зарегистрировать' if register else 'Назначить WinUSB',
                                   QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton('Отмена', QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        return dialog.clickedButton() is install

    def setup_windows_driver(self):
        if not _windows_driver_ui() or self.busy or self.client or self.closing or self.transport.currentData() != 'usb':
            return
        protocol = self.family.currentText()
        def note(text):
            self.driver_status.setText(text)
            self.log_event('WinUSB: ' + text)
        def failure(error):
            note(str(error))
        def finished(outcome):
            note({'ready':f'Интерфейс {protocol} проверен. Можно нажать «Подключить».',
                  'cancelled':'Настройка отменена.',
                  'reboot':'Windows запросила перезагрузку. После неё снова проверьте интерфейс.',
                  'reconnect':'Доступ к каналам ещё не подтверждён. Переподключите телефон и повторите проверку.'
                 }.get(outcome,'Настройка не подтверждена. Проверьте состояние интерфейса.'))
            if self.closing:
                self.close()
            elif outcome not in ('cancelled','reboot'):
                self.refresh_usb()
        def checked(plan):
            if self.closing:
                self.close()
            elif plan.action == 'ready':
                note(f'Интерфейс {protocol} уже доступен через WinUSB. Ничего устанавливать не нужно.')
            elif self._confirm_driver_setup(plan) and not self.closing:
                note('Ожидание ответа Windows…')
                self.submit(lambda: apply_setup(plan), finished, on_error=failure)
            else:
                note('Настройка отменена. Драйверы не изменены.')
        item = self.usb_devices.currentData()
        if not item:
            note('Сначала выберите телефон в списке USB.')
            return
        if (item['vid'], item['pid']) == (0x18d1, 0x2d00):
            note('Выбран USB-аксессуар 18D1:2D00 с одной функцией. Нажмите «Подключить». '
                 'Если WinUSB недоступен, откройте папку Drivers и следуйте инструкции для 2D00.')
            return
        identity = USBIdentity(**{**item, 'ports':tuple(item['ports'])})
        self.error_label.hide()
        note('Проверка выбранного устройства…')
        self.submit(lambda: inspect_setup(identity), checked, on_error=failure)

    def preview_title(self):
        return f'{self.family.currentText()}   ·   {self.transport.currentText()}'

    def preview_step(self):
        if self.transport.currentData() == 'demo':
            return 'Нажмите «Запустить демо» для проверки без телефона'
        if self.transport.currentData() == 'usb' and not self.usb_devices.currentData():
            return 'Подключите телефон кабелем и обновите список USB'
        return 'Настройте ГУ и нажмите «' + self.connect_button.text() + '»'

    def update_preview(self):
        dims = (self.width.value(), self.height.value())
        index = next((i for i in range(self.presets.count())
                      if self.presets.itemData(i) == dims), self.presets.count()-1)
        self.presets.blockSignals(True)
        self.presets.setCurrentIndex(index)
        self.presets.blockSignals(False)
        family = self.family.currentData()
        if family == 'aa':
            from .aa_receiver import display
            try:
                _, w, h = display(DesktopConfig(width=dims[0], height=dims[1]))
                tip = f'Android Auto передаёт {w} × {h}, {60 if self.fps.value() > 30 else 30} кадр/с. Свободные поля задают размер рабочей области.'
            except ValueError as exc:
                tip = str(exc)
        elif family == 'iccoa':
            tip = 'Плотность и размер передаются в HSD при подключении.'
        else:
            tip = 'Размер и частота согласуются при подключении. Плотность интерфейса задаётся в HSD.'
        self.mode_info.setText(tip)
        if not self.client:
            dpi = f'   ·   {self.dpi.value()} DPI' if family in ('aa', 'iccoa') else ''
            touch = 'Один указатель' if family in ('carplay', 'hicar') else self.touch_profile.currentText()
            self.stats.setText(f'{dims[0]} × {dims[1]}   ·   {self.fps.value()} кадр/с{dpi}   ·   {touch}')
        self.video.update()

    def preset_changed(self):
        dimensions = self.presets.currentData()
        if dimensions:
            self.width.setValue(dimensions[0]); self.height.setValue(dimensions[1])

    def viewport_changed(self):
        if hasattr(self, 'video'):
            self.video.cancel('viewport_transform_changed')
            self.video.transform = None
            self.video.update()

    def usb_selection_activated(self, index):
        # A deliberate picker selection can adopt a replacement phone on the
        # same port. Automatic list refreshes must keep the verified serial.
        item = self.usb_devices.itemData(index)
        if item and item.get('serial_sha256'):
            self.usb_devices.setItemData(index, dict(item, serial_sha256=''))

    def refresh_usb(self):
        if self.busy or self.client: return
        def done(devices):
            previous = self.usb_devices.currentData() or getattr(self, 'last_usb_selection', None)
            self.last_usb_selection = previous
            self.usb_devices.clear()
            for item in devices:
                suffix = ' • AOA' if item.get('desktop_supported') else ' • требуется AOA'
                self.usb_devices.addItem(item['label']+suffix,item['identity'])
            if not self.usb_devices.count(): self.usb_devices.addItem('USB-устройств не найдено',None)
            if previous:
                matched = False
                for n in range(self.usb_devices.count()):
                    item = self.usb_devices.itemData(n)
                    # AOA recovery changes address and VID/PID. Keep the
                    # operator's physical port selected, never another device
                    # merely because it sorted first. This only updates the
                    # picker; the next explicit connect revalidates identity.
                    if item and (item == previous or (previous.get('ports') and
                            (item.get('bus'), tuple(item.get('ports', ()))) ==
                            (previous.get('bus'), tuple(previous['ports'])))):
                        if previous.get('serial_sha256'):
                            self.usb_devices.setItemData(n, dict(item, serial_sha256=previous['serial_sha256']))
                        self.usb_devices.setCurrentIndex(n)
                        matched = True
                        break
                if not matched:
                    self.usb_devices.insertItem(0, 'Выбранное устройство переподключается • обновите список', None)
                    self.usb_devices.setCurrentIndex(0)
            self.log_event(f'USB: устройств {len(devices)}, готовых AOA: {sum(bool(d.get("desktop_supported")) for d in devices)}')
        self.submit(list_usb_devices, done)

    def check_speakers(self):
        self.tone_result.show()
        if self.muted.isChecked() or not self.volume.value():
            self.tone_result.setText('Включите звук и увеличьте громкость эмулятора.')
            return
        start = self.audio.snapshot()['lanes']['VR']['written_bytes']
        self.tone_result.setText('Проверка выхода…')
        self.invoke(self.audio.test_tone, quiet=True)
        def finish():
            if self.closing:
                return
            lane = self.audio.snapshot()['lanes']['VR']
            if lane['written_bytes'] > start:
                self.tone_result.setText('Сигнал передан. Если его не слышно, проверьте микшер и выбранный выход.')
            else:
                self.tone_result.setText(lane.get('output_error') or 'Сигнал не выведен. Проверьте устройство вывода.')
        QTimer.singleShot(800, self, finish)

    def refresh_audio(self):
        previous = self.output_device.currentData() or self.saved_output
        self.output_device.blockSignals(True)
        self.output_device.clear()
        self.output_device.addItem('Системное устройство по умолчанию', None)
        for item in self.audio.available_outputs():
            self.output_device.addItem(item['name'],item['id'])
        if previous:
            if self.output_device.findData(previous) < 0:
                self.output_device.addItem('Выбранный выход отключён', previous)
            for n in range(self.output_device.count()):
                if self.output_device.itemData(n) == previous: self.output_device.setCurrentIndex(n)
        self.output_device.blockSignals(False)
        self.audio.set_output_device(self.output_device.currentData())
        self.audio.set_volume(self.volume.value()/100)

    def set_demo_tone(self, enabled):
        if self.demo:
            self.demo.tone = enabled

    def output_changed(self):
        self.saved_output = self.output_device.currentData()
        self.invoke(lambda: self.audio.set_output_device(self.output_device.currentData()))

    def volume_changed(self, value):
        self.volume_label.setText(f'Громкость {value}%')
        self.header_volume_label.setText(f'{value}%')
        self.audio.set_volume(value/100)

    def configuration(self):
        from .usb import USBIdentity
        ident = self.usb_devices.currentData()
        kind = self.transport.currentData()
        if kind == 'usb' and not ident:
            raise ValueError('Подключите телефон и обновите список USB.')
        if self.width.value() % 2 or self.height.value() % 2:
            raise ValueError('Для H.264 выберите чётные ширину и высоту.')
        family = self.family.currentData()
        listen = family != 'carlife' and kind in ('listen', 'wifi', 'ncm')
        if listen and not self.local_interface.currentData():
            raise ValueError('Выберите сетевой интерфейс компьютера')
        return DesktopConfig(transport='tcp' if kind == 'demo' else kind,
            profile=self.protocol_profile.currentData() if family == 'carlife' else family, oem_channel=self.oem_channel.text().strip(),
            cuid=self.cuid.text().strip(), night_mode=self.theme_variant == 'dark',
            require_encryption=self.require_encryption.isChecked(), registration_file=self.registration_file.text().strip(),
            host=self.local_interface.currentData() if listen else self.wifi_host.currentText().strip() if kind == 'wifi' else self.host.text().strip(),
            prefix_length=self.local_interface.currentData(Qt.UserRole+1) if listen else 24,
            port=self.listen_port.value() if kind == 'listen' else 7240 if kind == 'wifi' else self.port.value(),
            peer_ip=self.peer_ip.text().strip() if family == 'carplay' else None,
            identity_dir=self.data_dir / 'identity', dpi=self.dpi.value(),
            unit_name=self.unit_name.text().strip() or 'HSD HeadUnit',
            usb_identity=USBIdentity(**{**ident,'ports':tuple(ident['ports'])}) if kind == 'usb' else None,
            width=self.width.value(),height=self.height.value(),fps=self.fps.value(),
            touch_profile='legacy-single' if family in ('carplay', 'hicar') else self.touch_profile.currentData(),audio_capture=self.capture.isChecked(),
            allow_mode_fallback=self.fallback.isChecked(),aoa_start=kind == 'usb')

    def connect_session(self):
        if self.busy or self.client or self.closing: return
        started_at = datetime.now(timezone.utc)
        started = time.monotonic()
        kind = self.transport.currentData()
        configuration_error = None
        try: config = self.configuration()
        except Exception as error:
            config, configuration_error = None, error
        self.error_label.hide()
        ingress = None
        if config is not None:
            try:
                self.save_settings()
            except OSError as error:
                self.show_error(f'Настройки не сохранены: {error}')
            self.audio.reset()
            activity = self.activity.start()
            if activity['status'] == 'failed':
                self.log_event('Защита от App Nap недоступна: ' + str(activity['error']))
            ingress = AudioIngress(self.audio)
        self.ingress = ingress
        demo_mode = kind == 'demo'
        tone = self.demo_tone.isChecked()
        hid_enabled = self.hid_enabled.isChecked()
        self.last_run = self.data_dir / 'sessions' / started_at.strftime('%Y%m%dT%H%M%S.%fZ')
        output = self.last_run
        selected = None
        item = self.usb_devices.currentData() if kind == 'usb' else None
        if item:
            try:
                selected = dict(bus=item['bus'], ports=list(item['ports']), vid=item['vid'], pid=item['pid'],
                                address=item['address'], vid_pid=f"{item['vid']:04x}:{item['pid']:04x}")
            except (KeyError, TypeError, ValueError):
                pass  # No complete picker identity to report; do not guess one.
        attempt = dict(application='HSD HeadUnit Emulator', version=VERSION, platform=sys.platform,
                       architecture=platform.machine(), attempt_id=output.name, session_id=None,
                       state='CONNECTING', started_at=started_at.isoformat(), error=None, demo=demo_mode,
                       transport=kind, profile=self.protocol_profile.currentData() if self.family.currentData() == 'carlife' else self.family.currentData(),
                       backend='DIRECT_USB_AOA' if kind == 'usb' else 'TCP6_WIFI' if kind == 'wifi' else 'TCP_STREAM',
                       selected_identity=selected, decoded_frames=0)
        if self.family.currentData() != 'carlife':
            attempt['backend'] = self.family.currentData().upper() + '_' + kind.upper()
        self.last_report = attempt
        cancel = threading.Event() if kind == 'usb' and configuration_error is None else None
        self.usb_connect_cancel = cancel
        self.log_event('Подключение…')
        self.state.setText('●  Подключение…')
        def work():
            from dataclasses import replace
            peer = None
            client = None
            keyboard = None
            stage = 'configuration'
            try:
                if configuration_error is not None:
                    raise configuration_error
                stage = 'create_client'
                if demo_mode:
                    peer = DemoPeer(tone=tone, touch_profile=config.touch_profile)
                    local_config = replace(config, host='127.0.0.1',port=peer.port)
                else: local_config = config
                claim_options = {}
                if cancel is not None:
                    claim_options.update(cancel=cancel, on_claim_wait=lambda owner: self.claim_waiting.emit(cancel, owner))
                client = create_client(local_config, output, audio_sink=ingress,
                                       on_frame_available=self.frame_wake.notify, **claim_options)
                stage = 'start_client'
                client.start()
                stage = 'start_keyboard'
                if local_config.profile in FAMILIES:
                    keyboard = HIDKeyboard(unavailable_reason='В этом протоколе эмулятор передаёт касания')
                else:
                    keyboard = HIDKeyboard.for_client(client) if hid_enabled else HIDKeyboard(unavailable_reason='USB-клавиатура отключена в настройках')
                # Optional HID must not issue control requests while Android
                # is opening the accessory and negotiating the CarLife stream.
                if not hid_enabled or client.backend != 'DIRECT_USB_AOA':
                    keyboard.start()
                return client, peer, keyboard
            except Exception as error:
                detail = dict(getattr(error, 'connection_failure', None) or {})
                if isinstance(error, InterruptedError) and cancel and cancel.is_set():
                    detail['reason'] = 'cancelled'
                detail.setdefault('stage', stage)
                detail.setdefault('selected_identity', selected)
                detail.setdefault('attempted_identity', None)
                detail.setdefault('reason', 'usb_error' if isinstance(error, USBError) else 'connection_error')
                detail['message'] = str(error)
                for field in ('operation', 'code', 'name'):
                    detail.setdefault(field, getattr(error, field, None) if isinstance(error, USBError) else None)
                detail.setdefault('aoa_control_complete', None)  # Unknown unless the transport observed it.
                cleanup_errors = []
                report = dict(attempt, state='CONNECTION_FAILED', session_id=client.session_id if client else output.name,
                              error=str(error) or type(error).__name__, error_type=type(error).__name__, connection_failure=detail,
                              failed_at=datetime.now(timezone.utc).isoformat(),
                              elapsed_ms=round((time.monotonic()-started)*1000, 3),
                              desktop_cleanup_errors=cleanup_errors)
                def clean(name, fn):
                    try:
                        return fn()
                    except Exception as problem:
                        cleanup_errors.append(f'{name}: {problem}')
                if ingress:
                    clean('Audio input', ingress.close)
                if keyboard:
                    stopped = clean('Keyboard', keyboard.close)
                    if stopped and (stopped.get('worker_alive') or stopped.get('cleanup_errors')):
                        cleanup_errors.append('Keyboard: ' + str(stopped.get('cleanup_errors') or 'worker did not stop'))
                if peer:
                    clean('Demo shutdown', peer.begin_close)
                if client:
                    # start() can fail before any worker exists. Its core
                    # summary must not describe that acquisition as a clean stop.
                    if client.sock is None and not client.error:
                        client.error = report['error']
                        client.session.state = 'ERROR'
                    clean('Client', client.stop)
                    report['decoded_frames'] = client.decoded_frames
                if peer:
                    clean('Demo', peer.close)
                clean('Activity', self.activity.close)
                def save_failure():
                    output.mkdir(parents=True, exist_ok=True)
                    (output/'desktop-summary.json').write_text(
                        json.dumps(report, indent=2, ensure_ascii=False)+'\n', encoding='utf-8')
                clean('Report', save_failure)
                raise _ConnectionAttemptFailed(report) from error
        def done(result):
            self.usb_connect_cancel = None
            self.error_label.hide()
            self.client, self.demo, self.keyboard = result
            self.keyboard_start_future = None
            self.keyboard_start_requested = False
            self.last_keyboard_status = None
            self.update_keyboard_status()
            if config.transport == 'usb':
                usb_info = getattr(self.client.sock, 'evidence', {})
                identity = usb_info.get('identity')
                if identity:
                    self.usb_devices.setItemData(self.usb_devices.currentIndex(), identity)
                    self.usb_devices.setItemText(self.usb_devices.currentIndex(),
                        f'{identity["vid"]:04x}:{identity["pid"]:04x} • AOA')
                win = usb_info.get('windows_selection')
                if win and win.get('verified'):
                    self.log_event(f"WinUSB: выбран интерфейс {win['verified']['number']}, "
                                   f"IN 0x{win['expected_in']:02x}, OUT 0x{win['expected_out']:02x}")
            self.last_state = None
            self.video.clear()
            self.notice.setText(('ДЕМО • локальный H.264 + PCM, синтетический MD' if demo_mode else
                f'{config.transport.upper()} • {config.profile} • {config.width} × {config.height} / {config.fps} fps') + ' • мышь управляет экраном')
            self.log_event(f'Сессия: {output.name}')
            if self.closing or (cancel and cancel.is_set()): self.disconnect_session()
        def failed(error):
            self.usb_connect_cancel = None
            if isinstance(error, _ConnectionAttemptFailed):
                report = self.last_report = error.report
                self.history.append({'session_id':report['session_id'], 'error':report['error'], 'demo':report['demo']})
                detail = report['connection_failure']
                self.log_event(f"Попытка {report['attempt_id']} • этап: {detail['stage']} • {report['elapsed_ms']:.0f} мс")
                if kind == 'usb':
                    self.log_event(f"USB: выбрано {_usb_label(detail['selected_identity'])}; попытка: {_usb_label(detail['attempted_identity'])}")
                    selection = detail.get('windows_selection')
                    if selection and selection.get('target'):
                        self.log_event(f"Поиск интерфейса 0: {_usb_label(selection['target'])}; результат: {detail.get('selection_reason')}")
                    if detail.get('observed_identity'):
                        self.log_event(f"Теперь на порту: {_usb_label(detail['observed_identity'])}")
                self.log_event(f"Причина: {report['error']} (код: {detail.get('code')})" if detail.get('code') is not None
                               else f"Причина: {report['error']}")
                for issue in report['desktop_cleanup_errors']:
                    self.log_event('Завершение попытки: ' + issue)
                self.ingress = None
                if detail.get('reason') == 'cancelled':
                    self.error_label.hide()
                    self.state.setText('●  Отключено')
            if config is not None and kind == 'usb' and not self.closing and not cancel.is_set():
                self.refresh_usb()
        self.submit(work,done,on_error=failed)

    def start_keyboard_when_ready(self):
        client, keyboard = self.client, self.keyboard
        if (self.keyboard_start_requested or not client or not keyboard or
                client.backend != 'DIRECT_USB_AOA' or client.session.state != 'STREAMING' or
                client.halt.is_set() or client.stopped or self.closing or
                keyboard.snapshot()['status'] != 'idle'):
            return
        self.keyboard_start_requested = True
        def work():
            if not client.halt.is_set() and not client.stopped:
                return keyboard.start()
        # The same single worker serializes startup with disconnect/close, but
        # HID initialization does not mark the video/UI busy.
        self.keyboard_start_future = self.executor.submit(work)

    def disconnect_session(self, after=None):
        if isinstance(after,bool): after = None
        if self.usb_connect_cancel is not None and self.busy:
            self.usb_connect_cancel.set()
            self.state.setText('●  Отмена подключения…')
            self.refresh_buttons()
            return
        if self.busy: return
        if not self.client:
            if after: after()
            elif self.closing: self.close()
            return
        client, peer, keyboard = self.client, self.demo, self.keyboard
        self.video.cancel('disconnect')
        self.gesture_frames.clear()
        playback = self.audio.snapshot()
        if self.ingress:
            self.ingress.close()
        self.audio.reset()
        self.state.setText('●  Отключение…')
        def work():
            cleanup_errors = []
            if keyboard:
                try:
                    stopped_keyboard = keyboard.close()
                    if stopped_keyboard.get('worker_alive') or stopped_keyboard.get('cleanup_errors'):
                        cleanup_errors.append('Keyboard: ' + str(stopped_keyboard.get('cleanup_errors') or 'worker did not stop'))
                except Exception as error:
                    cleanup_errors.append(f'Keyboard stop: {error}')
            try:
                if peer: peer.begin_close()
                client.stop()
            except Exception as error:
                cleanup_errors.append(f'Stop: {error}')
            finally:
                try:
                    if peer: peer.close()
                finally:
                    self.activity.close()
            try:
                report = client.summary()
            except Exception as error:
                cleanup_errors.append(f'Summary: {error}')
                report = {'session_id':client.session_id,'error':client.error,
                          'decoded_frames':client.decoded_frames,'state':client.session.state}
            report.update(desktop_audio=playback, demo=peer is not None, demo_error=peer.error if peer else None,
                          frame_wake=self.frame_wake.snapshot(), macos_activity=self.activity.snapshot(),
                          keyboard=keyboard.snapshot() if keyboard else None)
            report['desktop_cleanup_errors'] = cleanup_errors
            try:
                (client.output_dir/'desktop-summary.json').write_text(json.dumps(report,indent=2,ensure_ascii=False)+'\n', encoding='utf-8')
            except Exception as error:
                cleanup_errors.append(f'Report: {error}')
            return report
        def done(report):
            self.last_report = report
            self.history.append({'session_id':report['session_id'],'error':report['error'],'demo':report['demo']})
            self.client = self.demo = None
            self.refresh_cluster()
            self.keyboard = None
            self.keyboard_start_future = None
            self.keyboard_start_requested = False
            self.last_keyboard_status = None
            self.update_keyboard_status()
            self.activity.close()
            self.ingress = None
            self.video.clear()
            self.state.setText('●  Отключено')
            if self.before_demo and peer and not after:
                settings, name = self.before_demo
                self.before_demo = None
                self.apply_settings(settings)
                self.list_units(name)
            self.update_preview()
            self.log_event(f'Отключено. Кадров: {report["decoded_frames"]}; отчёт сохранён.')
            if report['error']:
                usb = report.get('transport') or {}
                if isinstance(usb, dict) and usb.get('first_handshake_write_timeout') and usb.get('entry') == 'ALREADY_ACCESSORY':
                    self.show_error('Интерфейс USB открыт, но телефон не принял первый пакет CarLife. '
                                    'Откройте HeadSwap. Если до этого работал Android Auto, закройте его приложение '
                                    'на компьютере, один раз переподключите кабель и нажмите «Подключить».')
                else:
                    self.show_error(report['error'])
            if report.get('desktop_cleanup_errors'):
                self.show_error('; '.join(report['desktop_cleanup_errors']))
            if after: after()
            elif report['error'] and client.backend == 'DIRECT_USB_AOA' and not self.closing:
                self.refresh_usb()
            elif self.closing: self.close()
        self.submit(work,done)

    def reconnect_session(self):
        if self.busy: return
        if self.client: self.disconnect_session(after=self.connect_session)
        else: self.connect_session()

    def control(self, name):
        if self.client:
            self.cancel_typing()
            self.video.cancel('hard_key')
            self.gesture_frames.clear()
            self.invoke(lambda: self.client.hard_key(name))

    def toggle_pause(self):
        if not self.client: return
        self.cancel_typing()
        self.video.cancel('pause')
        self.gesture_frames.clear()
        action = self.client.resume if self.client.session.state == 'PAUSED' else self.client.pause
        self.invoke(action)

    def gesture(self, kind):
        if not self.client or self.gesture_frames: return
        self.video.cancel('synthetic_gesture')
        self.gesture_frames = list(two_pointer_gesture(self.client.session.width,self.client.session.height,
            kind,0,12,self.client.decoder_generation))
        self.gesture_due = time.monotonic()

    def fullscreen(self):
        if self.isFullScreen(): self.showNormal()
        else: self.showFullScreen()

    def screenshot(self):
        if self.video.image is None: self.show_error('Нет кадра для сохранения.'); return
        destination = self.last_run / f'screenshot-{datetime.now().strftime("%H%M%S%f")}.png'
        if self.video.image.save(str(destination)):
            self.log_event(f'Снимок: {destination.name}')
        else: self.show_error('Не удалось сохранить снимок')

    def report(self):
        if self.client:
            result = self.client.summary()
            result.update(desktop_audio=self.audio.snapshot(),demo=self.demo is not None,
                          keyboard=self.keyboard.snapshot() if self.keyboard else None)
        else: result = dict(self.last_report or {})
        if not self.client and result.get('state') in ('CONNECTING', 'CONNECTION_FAILED'):
            # This snapshot describes one attempt; cumulative UI counters and
            # history may belong to an earlier, entirely unrelated session.
            return result
        result.update(application='HSD HeadUnit Emulator',version=VERSION,architecture=platform.machine(),sessions=self.history,
                      frame_wake=self.frame_wake.snapshot(),macos_activity=self.activity.snapshot())
        return result

    def export_report(self):
        path, _ = QFileDialog.getSaveFileName(self,'Экспорт отчёта',str(self.data_dir/'headunit-report.json'),'JSON (*.json)')
        if path:
            self.invoke(lambda: Path(path).write_text(json.dumps(self.report(),indent=2,ensure_ascii=False)+'\n', encoding='utf-8'))

    def open_run(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.last_run or self.data_dir)))

    def refresh_buttons(self):
        connected = self.client is not None
        streaming = connected and self.client.session.state == 'STREAMING' and not self.busy
        self.connect_button.setVisible(not connected and not self.usb_connect_cancel)
        self.wifi_hint.setVisible(not connected)
        self.disconnect_button.setVisible(connected or bool(self.usb_connect_cancel))
        self.demo_button.setEnabled(not connected and not self.busy)
        self.unit_list.setEnabled(not connected and not self.busy)
        self.apply_button.setVisible(connected)
        self.connect_button.setEnabled(not connected and not self.busy)
        cancel = self.usb_connect_cancel
        self.disconnect_button.setText('Отменить' if cancel else 'Отключить')
        self.disconnect_button.setEnabled((connected and not self.busy) or bool(cancel and not cancel.is_set()))
        self.reconnect_button.setEnabled(not self.busy)
        self.apply_button.setEnabled(not self.busy)
        self.scan_button.setEnabled(not connected and not self.busy)
        if hasattr(self, 'driver_button'):
            self.driver_button.setEnabled(not connected and not self.busy and not self.closing)
        for widget in (self.family, self.local_group, self.transport, self.usb_devices, self.host, self.port, self.wifi_host,
                       self.wifi_scan, self.touch_profile, self.hid_enabled, self.protocol_profile,
                       self.oem_channel, self.cuid, self.require_encryption, self.registration_file.parentWidget()):
            widget.setEnabled(not connected and not self.busy)
        if self.family.currentData() != 'carlife':
            self.hid_enabled.setEnabled(False)
        if self.family.currentData() in ('hicar', 'carplay'):
            self.touch_profile.setEnabled(False)
        self.reset_button.setEnabled(bool(streaming and hasattr(self.client, 'reset')))
        self.pause_button.setEnabled(bool(connected and hasattr(self.client, 'pause') and not self.busy and self.client.session.state in ('STREAMING','PAUSED')))
        self.pause_button.setText('Продолжить видео' if connected and self.client.session.state == 'PAUSED' else 'Пауза видео')
        for b in self.stream_buttons:
            available = getattr(self.client, 'hard_keys', None)
            b.setEnabled(bool(streaming and (available is None or b.property('hardKey') in available)))
        multi = streaming and self.client.touch_profile != 'LEGACY_SINGLE'
        self.pinch_in.setEnabled(bool(multi)); self.pinch_out.setEnabled(bool(multi))
        self.update_keyboard_status()

    def refresh_frame(self):
        client = self.client
        if client and not self.busy:
            with client.frame_lock: frame = client.latest_frame
            if frame and frame[-1] != self.video.index:
                pixels,w,h,stride,index = frame
                with client.metrics_lock: record = client.frame_records.get(index)
                self.video.index = index
                self.video.generation = record['generation'] if record else -1
                self.video.image = QImage(pixels,w,h,stride,QImage.Format_RGB888).copy()
                self.video.update()
            if self.video.generation != client.decoder_generation and self.video.image is not None:
                self.video.clear()

    def tick(self):
        if self.keyboard_start_future and self.keyboard_start_future.done():
            future, self.keyboard_start_future = self.keyboard_start_future, None
            try:
                future.result()
            except Exception as error:
                self.log_event(f'Клавиатура: {type(error).__name__}: {error}')
            self.update_keyboard_status()
        for future, done, on_error in list(self.pending):
            if future.done():
                self.pending.remove((future,done,on_error)); self.busy = False
                try: done(future.result())
                except Exception as error:
                    self.show_error(error)
                    if not self.client:
                        if self.ingress: self.ingress.close()
                        self.audio.reset()
                        self.activity.close()
                        self.state.setText('●  Ошибка подключения')
                    if on_error: on_error(error)
                    if self.closing and not self.client: self.close()
                self.refresh_buttons()
        client = self.client
        if client and not self.busy:
            state = client.session.state
            if state != self.last_state:
                if state != 'STREAMING': self.cancel_typing()
                self.last_state = state
                self.video.update()
                self.state.setText('●  ' + {'STREAMING': 'Подключено', 'PAUSED': 'Видео приостановлено',
                    'WAIT_VERSION': 'Согласование протокола…', 'WAIT_VIDEO': 'Ожидание видео…',
                    'CLOSED': 'Отключено'}.get(state, 'Подключение…'))
                self.log_event(getattr(client, 'detail', None) or ('Протокол: ' + state))
                if state in ('WAIT_PHONE', 'WAIT_AUTH'):
                    self.state.setText('●  ' + ('Ожидание телефона' if state == 'WAIT_PHONE' else 'Сопряжение'))
                    self.notice.setText(client.detail)
                if state == 'STREAMING':
                    requested = client.session.requested
                    accepted = client.session.accepted or {}
                    self.notice.setText(('ДЕМО • ' if self.demo else FAMILIES[self.family.currentData()] + ' • ') +
                        f'запрос {requested["width"]} × {requested["height"]} / {requested["fps"]} fps → '
                        f'MD {client.session.width} × {client.session.height} / {client.session.fps} fps • мышь управляет экраном')
                    if (requested['width'],requested['height'],requested['fps']) != (client.session.width,client.session.height,client.session.fps):
                        self.log_event(f'MD предложил {client.session.width}×{client.session.height} / {client.session.fps} fps; принят fallback.')
                self.refresh_buttons()
            if client.halt.is_set() and not client.stopped:
                if client.error: self.show_error(client.error)
                self.disconnect_session()
                return
            self.start_keyboard_when_ready()
            self.refresh_frame()
            if self.gesture_frames and time.monotonic() >= self.gesture_due:
                f = self.gesture_frames.pop(0)
                if not self.invoke(lambda: client.send_touch_frame(f),quiet=True): self.gesture_frames.clear()
                self.gesture_due = time.monotonic()+.04
        if time.monotonic() - self.metrics_time > .5:
            self.metrics_time = time.monotonic()
            if self.tabs.currentIndex() == self.hud_tab_index:
                self.refresh_cluster()
            self.update_keyboard_status()
            audio = self.audio.snapshot()
            lanes = audio.get('lanes',{})
            descriptions = []
            for name, lane in lanes.items():
                error = lane.get('output_error') or lane.get('last_error')
                fmt = lane.get('format') or {}
                target = lane.get('output_format') or {}
                title = {'MEDIA':'Музыка', 'TTS':'Навигация', 'VR':'Голос и тест'}.get(name, name)
                if error:
                    state = 'ошибка вывода'
                elif lane.get('receiving'):
                    if not lane.get('signal'):
                        state = 'приходит тишина'
                    elif audio.get('muted') or audio.get('volume') == 0:
                        state = 'звук выключен'
                    elif lane.get('writing'):
                        state = 'воспроизводится'
                    else:
                        state = 'есть сигнал, ожидание выхода'
                else:
                    state = 'пауза' if lane.get('received_bytes') else 'нет данных'
                line = f'{title}  ·  {state}'
                if fmt:
                    line += f'\nВход {fmt["sample_rate"]} Гц × {fmt["channels"]}'
                if target:
                    line += f'   →   {target["sample_rate"]} Гц × {target["channels"]}'
                if error:
                    line += '\n' + str(error)
                descriptions.append(line)
            self.audio_status.setText('\n\n'.join(descriptions))
            summary = ''
            if client:
                media = [lanes.get('MEDIA', {}), lanes.get('TTS', {})]
                if self.family.currentData() == 'carbit':
                    summary = 'Звук на телефоне или Bluetooth'
                elif any(l.get('output_error') for l in media):
                    summary = 'Ошибка звука · проверьте выход'
                elif audio.get('muted') or audio.get('volume') == 0:
                    summary = 'Звук выключен'
                elif any(l.get('signal') and l.get('writing') for l in media):
                    summary = 'Звук поступает на выход'
                elif any(l.get('receiving') and not l.get('signal') for l in media):
                    summary = 'Телефон передаёт тишину' if not self.demo else 'Демо без звука'
                elif client.session.state == 'STREAMING':
                    summary = 'Ожидание звука'
            self.sound_summary.setText(summary)
            if client:
                times = list(client.frame_times)
                recent = [t for t in times if t >= time.monotonic()-2]
                fps = (len(recent)-1)/(recent[-1]-recent[0]) if len(recent)>1 else 0
                self.stats.setText(f'{client.session.width} × {client.session.height}     |     {fps:.1f} fps декодер     |     {client.decoded_frames} кадров     |     ввод: {client.input_packets}')
        if self.closing and not self.busy and not self.client: self.close()

    def load_settings(self):
        try: saved = json.loads((self.data_dir/'settings.json').read_text(encoding='utf-8'))
        except (OSError,ValueError): return
        if not isinstance(saved, dict):
            return
        units = saved.get('units', {})
        if isinstance(units, dict):
            self.units = {k:v for k,v in units.items() if isinstance(v, dict)}
        self.saved_output = saved.get('output_device')
        self.apply_settings(saved)
        self.list_units(saved.get('current_unit'))

    def apply_settings(self, saved):
        if saved.get('family') in FAMILIES:
            self.family.setCurrentIndex(self.family.findData(saved['family']))
        local = self.local_interface.findData(saved.get('local_address'))
        if local >= 0:
            self.local_interface.setCurrentIndex(local)
        if saved.get('profile') in (DESKTOP_PROFILE, *VERSIONS):
            self.protocol_profile.setCurrentIndex(self.protocol_profile.findData(saved['profile']))
        self.require_encryption.setChecked(saved.get('require_encryption') is True)
        for name in ('oem_channel', 'cuid', 'registration_file'):
            if isinstance(saved.get(name), str):
                getattr(self, name).setText(saved[name])
        for name in ('transport','touch_profile','fit','rotation','theme','keyboard_layout'):
            widget = getattr(self,name)
            for n in range(widget.count()):
                if widget.itemData(n) == saved.get(name): widget.setCurrentIndex(n)
        for name in ('width','height','fps','dpi','listen_port','port','volume'):
            if isinstance(saved.get(name),int): getattr(self,name).setValue(saved[name])
        if isinstance(saved.get('host'),str): self.host.setText(saved['host'])
        if isinstance(saved.get('wifi_host'),str): self.wifi_host.setEditText(saved['wifi_host'])
        for name in ('unit_name','peer_ip'):
            if isinstance(saved.get(name),str):
                getattr(self,name).setText(saved[name])
        if 'muted' in saved:
            self.muted.setChecked(saved['muted'] is True)
        self.hid_enabled.setChecked(saved.get('hid_enabled', True))
        self.fallback.setChecked(saved.get('fallback',True))
        self.update_preview()
        if saved.get('settings_version', 1) < 2 and saved.get('touch_profile') == 'legacy-single':
            self.touch_profile.setCurrentIndex(self.touch_profile.findData('legacy-dual'))

    def list_units(self, selection):
        self.unit_list.clear()
        self.unit_list.addItem('Свой набор', None)
        for name in sorted(self.units, key=str.casefold):
            self.unit_list.addItem(name, name)
        self.unit_list.setCurrentIndex(max(0, self.unit_list.findData(selection)))
        self.remove_unit.setEnabled(selection in self.units)

    def select_unit(self, index):
        name = self.unit_list.itemData(index)
        if name in self.units:
            self.apply_settings(self.units[name])
        self.unit_list.setCurrentIndex(index)
        self.remove_unit.setEnabled(name in self.units)

    def watch_unit_changes(self):
        def changed():
            self.unit_list.setCurrentIndex(0)
            self.remove_unit.setEnabled(False)
            self.update_preview()
        for widget in (self.transport, self.family, self.local_interface, self.protocol_profile,
                       self.fit, self.rotation, self.touch_profile):
            widget.currentIndexChanged.connect(changed)
        for widget in (self.width, self.height, self.fps, self.port, self.listen_port, self.dpi):
            widget.valueChanged.connect(changed)
        for widget in (self.host, self.unit_name, self.peer_ip):
            widget.textChanged.connect(changed)
        self.wifi_host.currentTextChanged.connect(changed)
        self.fallback.toggled.connect(changed)
        self.hid_enabled.toggled.connect(changed)
        self.usb_devices.currentIndexChanged.connect(lambda _: self.video.update())
        self.require_encryption.toggled.connect(changed)
        for widget in (self.cuid, self.oem_channel, self.registration_file):
            widget.textChanged.connect(changed)

    def save_unit(self):
        name, ok = QInputDialog.getText(self, 'Сохранить ГУ', 'Название профиля',
                                        text=self.unit_list.currentData() or self.unit_name.text())
        name = name.strip()
        if not ok or not name:
            return
        if name in self.units and QMessageBox.question(self, 'Сохранить ГУ',
                f'Заменить параметры «{name}»?') != QMessageBox.Yes:
            return
        self.units[name] = self.unit_settings()
        self.list_units(name)
        self.invoke(self.save_settings, quiet=True)

    def delete_unit(self):
        name = self.unit_list.currentData()
        if name and QMessageBox.question(self, 'Удалить ГУ', f'Удалить «{name}» из списка?') == QMessageBox.Yes:
            del self.units[name]
            self.list_units(None)
            self.invoke(self.save_settings, quiet=True)

    def unit_settings(self):
        saved = {name:getattr(self,name).currentData() for name in ('transport','touch_profile','fit','rotation','theme','keyboard_layout')}
        saved.update(family=self.family.currentData(), local_address=self.local_interface.currentData(),
                     profile=self.protocol_profile.currentData(), oem_channel=self.oem_channel.text(),
                     cuid=self.cuid.text(), require_encryption=self.require_encryption.isChecked(),
                     registration_file=self.registration_file.text())
        saved['wifi_host'] = self.wifi_host.currentText().strip()
        saved.update({name:getattr(self,name).value() for name in ('width','height','fps','port','volume')})
        saved.update(host=self.host.text(), fallback=self.fallback.isChecked(), settings_version=3,
                     dpi=self.dpi.value(), unit_name=self.unit_name.text(), listen_port=self.listen_port.value(),
                     peer_ip=self.peer_ip.text(), hid_enabled=self.hid_enabled.isChecked())
        for key in ('volume','keyboard_layout','theme'):
            saved.pop(key)
        return saved

    def save_settings(self):
        saved = self.unit_settings()
        saved.update(theme=self.theme.currentData(), keyboard_layout=self.keyboard_layout.currentData(),
                     volume=self.volume.value(), muted=self.muted.isChecked(), output_device=self.output_device.currentData(),
                     units=self.units, current_unit=self.unit_list.currentData())
        temporary = self.data_dir/'settings.json.tmp'
        temporary.write_text(json.dumps(saved,indent=2,ensure_ascii=False)+'\n', encoding='utf-8')
        temporary.replace(self.data_dir/'settings.json')

    def closeEvent(self, event):
        self.closing = True
        if self.usb_connect_cancel is not None:
            self.usb_connect_cancel.set()
        if self.busy or self.client:
            event.ignore()
            if not self.busy: self.disconnect_session()
            return
        self.timer.stop()
        self.frame_wake.close()
        self.activity.close()
        self.audio.close()
        try:
            self.save_settings()
        except OSError:
            pass  # A read-only preferences directory must not prevent shutdown.
        self.executor.shutdown(wait=False,cancel_futures=True)
        event.accept()


def default_data_dir():
    # Keep the original storage location so existing 0.2/0.3 settings survive the rename.
    if sys.platform == 'win32':
        return Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local')) / 'CarLife HeadUnit'
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Application Support/CarLife HeadUnit'
    return Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'carlife-headunit'


def main(argv=None):
    parser = argparse.ArgumentParser(description='HSD HeadUnit Emulator for macOS arm64 and Windows x64')
    parser.add_argument('--data-dir',type=Path,default=default_data_dir())
    parser.add_argument('--demo',action='store_true')
    parser.add_argument('--demo-tone', action='store_true', help='Send quiet 440 Hz audio from the demo phone')
    parser.add_argument('--usb',metavar='PHYSICAL_KEY',help='connect only this explicitly selected USB port')
    parser.add_argument('--wifi',metavar='PHONE_IP',help='connect native CarLife over six Wi-Fi TCP channels')
    parser.add_argument('--aoa-start',action='store_true',help='compatibility option; AOA is always enabled for the selected --usb device')
    parser.add_argument('--protocol', choices=FAMILIES, help='Projection protocol family')
    parser.add_argument('--listen', metavar='LOCAL_IPV4', help='Listen on this local IPv4 interface')
    parser.add_argument('--profile',choices=(DESKTOP_PROFILE, *VERSIONS), help='CarLife HU protocol profile')
    parser.add_argument('--width',type=int)
    parser.add_argument('--height',type=int)
    parser.add_argument('--fps',type=int)
    parser.add_argument('--smoke-test',type=float,metavar='SECONDS')
    arguments = parser.parse_args(argv)
    if arguments.demo_tone and not arguments.demo:
        parser.error('--demo-tone requires --demo')
    if sum(bool(value) for value in (arguments.demo, arguments.usb, arguments.wifi, arguments.listen)) > 1:
        parser.error('--demo, --usb and --wifi are mutually exclusive')
    if arguments.aoa_start and not arguments.usb:
        parser.error('--aoa-start requires an explicit --usb port')
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName('HSD HeadUnit Emulator')
    app.setOrganizationName('CarLife Lab')
    window = HeadUnitWindow(arguments.data_dir)
    window.demo_tone.setChecked(arguments.demo_tone)
    if arguments.protocol:
        window.family.setCurrentIndex(window.family.findData(arguments.protocol))
    elif arguments.demo or arguments.wifi or arguments.profile or arguments.usb:
        window.family.setCurrentIndex(window.family.findData('carlife'))
    if arguments.listen and window.family.currentData() not in ('carbit', 'hicar', 'aa', 'iccoa', 'erya'):
        parser.error('--listen needs a receiver with a local network interface')
    if arguments.profile and window.family.currentData() != 'carlife':
        parser.error('--profile selects a CarLife version')
    if arguments.profile:
        window.protocol_profile.setCurrentIndex(window.protocol_profile.findData(arguments.profile))
    for name in ('width','height','fps'):
        value = getattr(arguments,name)
        if value is not None:
            widget = getattr(window,name)
            if not widget.minimum() <= value <= widget.maximum():
                parser.error(f'--{name} outside {widget.minimum()}..{widget.maximum()}')
            widget.setValue(value)
    window.show()
    if arguments.demo or arguments.usb or arguments.wifi or arguments.listen:
        kind = 'demo' if arguments.demo else 'wifi' if arguments.wifi else 'usb'
        if arguments.listen:
            kind = {'hicar':'ncm','carbit':'wifi','erya':'wifi'}.get(window.family.currentData(), 'listen')
            pos = window.local_interface.findData(arguments.listen)
            if pos < 0:
                parser.error('--listen requires a local IPv4 interface')
            window.local_interface.setCurrentIndex(pos)
        if window.transport.findData(kind) < 0 or arguments.wifi and window.family.currentData() != 'carlife':
            parser.error('This transport is unavailable for the selected protocol')
        window.transport.setCurrentIndex(window.transport.findData(kind))
        if arguments.wifi:
            window.wifi_host.setEditText(arguments.wifi)
        def connect_when_ready():
            if window.busy: QTimer.singleShot(100,connect_when_ready)
            else:
                if arguments.usb:
                    selected = None
                    for n in range(window.usb_devices.count()):
                        ident = window.usb_devices.itemData(n)
                        if ident and f'{ident["bus"]}:'+'.'.join(map(str,ident['ports'])) == arguments.usb:
                            selected = n
                            break
                    if selected is None:
                        window.show_error(f'USB {arguments.usb} не найден. Обновите список.')
                        return
                    window.usb_devices.setCurrentIndex(selected)
                window.connect_session()
        QTimer.singleShot(250,connect_when_ready)
    if arguments.smoke_test is not None:
        def finish():
            window.grab().save(str(arguments.data_dir/'smoke-window.png'))
            window.close()
        QTimer.singleShot(max(1000,int(arguments.smoke_test*1000)),finish)
    result = app.exec()
    if arguments.smoke_test is not None:
        report = window.report()
        (arguments.data_dir/'smoke-report.json').write_text(json.dumps(report,indent=2,ensure_ascii=False)+'\n', encoding='utf-8')
        if (arguments.demo or arguments.usb or arguments.wifi or arguments.listen) and (report.get('decoded_frames',0)==0 or report.get('error') or report.get('demo_error') or report.get('desktop_cleanup_errors')):
            return 1
    return result


if __name__ == '__main__':
    raise SystemExit(main())
