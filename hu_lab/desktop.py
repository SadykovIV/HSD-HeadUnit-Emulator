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
from PySide6.QtGui import QAction, QColor, QDesktopServices, QIcon, QImage, QEventPoint, QInputDevice, QKeySequence, QPainter, QPalette, QPixmap, QTransform
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSlider,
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
from .i18n import AUTO_LANGUAGE, SUPPORTED_LANGUAGES, get_language_preference, language_options, set_language, t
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
        return t('common.undefined')
    ports = '.'.join(map(str, identity['ports']))
    return t('usb.identity_label', vid=identity['vid'], pid=identity['pid'],
             bus=identity['bus'], ports=ports, address=identity['address'])


def _owner_hint(owner):
    if owner == 'HSD HeadUnit Emulator':
        return t('owner.self_session')
    if owner.rsplit(', ', 1)[-1] == 'livi-helperd':
        return t('owner.livi')
    return t('owner.other', owner=owner)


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
            message = _owner_hint(detail['claim_owner']) + t('owner.connect_suffix')
        elif report['platform'] == 'darwin' and stage == 'accessory_claim' and detail.get('code') in (-3, -6):
            message = t('conn_err.macos_claim')
        elif detail.get('reason') == 'cancelled':
            message = t('conn_err.cancelled')
        elif issue == 'adb_only':
            message = t('conn_err.adb_only', protocol=protocol)
        elif issue in ('no_winusb', 'no_verified_accessory'):
            message = t('conn_err.no_winusb', protocol=protocol)
        elif issue == 'cannot_open':
            message = t('conn_err.cannot_open')
        elif issue == 'device_changed':
            message = t('conn_err.device_changed')
        elif issue in ('ambiguous', 'enumeration_failed'):
            message = t('conn_err.ambiguous')
        elif stage == 'post_aoa_wait' and detail.get('aoa_control_complete'):
            message = t('conn_err.post_aoa_not_found')
        elif detail.get('reason') == 'enumeration_changed':
            message = t('conn_err.enumeration_changed')
        elif stage in ('preflight_discovery', 'preflight_selection', 'native_discovery'):
            message = t('conn_err.not_found')
        elif stage == 'aoa_control':
            message = t('conn_err.aoa_control')
        elif detail.get('operation') and detail.get('attempted_identity'):
            step_key = {
                'preflight_normal_open': 'conn_err.step.before_aoa',
                'native_normal_open': 'conn_err.step.before_aoa',
                'preflight_accessory_open': 'conn_err.step.in_aoa',
                'native_accessory_open': 'conn_err.step.in_aoa',
                'post_aoa_accessory_open': 'conn_err.step.after_aoa',
                'accessory_claim': 'conn_err.step.claim',
            }.get(stage)
            target = detail['attempted_identity']
            device = f"{target['vid']:04x}:{target['pid']:04x}"
            code = detail.get('name') or detail.get('code')
            if step_key:
                message = t('conn_err.usb_step', device=device, step=t(step_key), code=code)
            else:
                message = t('conn_err.usb_step_plain', device=device, code=code)
            if report['platform'] == 'win32' and detail.get('code') in (-3, -5, -12):
                message += t('conn_err.win_device_manager')
        selection = (detail.get('windows_selection') or {}).get('target') or detail.get('selected_identity') or {}
        if issue in ('adb_only', 'no_winusb', 'no_verified_accessory') and selection.get('pid') == 0x2d01:
            message += t('conn_err.hint_2d01')
        elif issue in ('no_winusb', 'no_verified_accessory') and selection.get('pid') == 0x2d00:
            message += t('conn_err.hint_2d00')
        super().__init__(message)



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
            painter.setPen(QColor('#657c90'))
            painter.drawText(self.rect(), Qt.AlignCenter, t('video.empty'))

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
            self.owner.show_error(t('video.ime_replacement_unsupported'))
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

    def __init__(self, data_dir, language=None):
        super().__init__()
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._language_override = language
        if language is not None:
            set_language(language)
        else:
            try:
                saved = json.loads((self.data_dir / 'settings.json').read_text(encoding='utf-8'))
                set_language(saved.get('language', AUTO_LANGUAGE))
            except (OSError, ValueError):
                set_language(AUTO_LANGUAGE)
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
        self._state_key = 'state.disconnected'
        self._protocol_state_args = None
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
        bar = QHBoxLayout(self.header)
        bar.setContentsMargins(18, 14, 18, 14)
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
        self.family = QComboBox()
        for value, title in FAMILIES.items():
            self.family.addItem(title, value)
        self.family.setAccessibleName(t('header.family_name'))
        self.family.setToolTip(t('header.family_tooltip'))
        bar.addWidget(self.family)
        self.transport = QComboBox()
        for key, value in [('transport.usb', 'usb'), ('transport.wifi', 'wifi'), ('transport.tcp', 'tcp'), ('transport.demo', 'demo')]:
            self.transport.addItem(t(key), value)
        self.transport.setFixedWidth(90)
        self.transport.setToolTip(t('header.transport_tooltip'))
        bar.addWidget(self.transport)
        self.usb_group = QWidget()
        usb_bar = QHBoxLayout(self.usb_group)
        usb_bar.setContentsMargins(0, 0, 0, 0)
        self.usb_devices = QComboBox()
        self.usb_devices.setMinimumWidth(240)
        self.usb_devices.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.usb_devices.setToolTip(t('usb.tooltip_carlife'))
        self.usb_devices.activated.connect(self.usb_selection_activated)
        usb_bar.addWidget(self.usb_devices, 1)
        self.scan_button = button('↻', self.refresh_usb)
        self.scan_button.setFixedWidth(38)
        self.scan_button.setToolTip(t('usb.refresh_tooltip'))
        usb_bar.addWidget(self.scan_button)
        bar.addWidget(self.usb_group, 1)
        self.tcp_group = QWidget()
        tcp_bar = QHBoxLayout(self.tcp_group)
        tcp_bar.setContentsMargins(0, 0, 0, 0)
        self.host = QLineEdit('127.0.0.1')
        self.host.setPlaceholderText(t('header.host_placeholder'))
        self.port = QSpinBox(); self.port.setRange(1, 65535); self.port.setValue(7240)
        self.port.setFixedWidth(90)
        tcp_bar.addWidget(self.host, 1); tcp_bar.addWidget(self.port)
        bar.addWidget(self.tcp_group, 1)
        self.wifi_group = QWidget()
        wifi_bar = QHBoxLayout(self.wifi_group)
        wifi_bar.setContentsMargins(0, 0, 0, 0)
        self.wifi_host = QComboBox()
        self.wifi_host.setEditable(True)
        self.wifi_host.setInsertPolicy(QComboBox.NoInsert)
        self.wifi_host.lineEdit().setPlaceholderText(t('header.wifi_host_placeholder'))
        self.wifi_host.setMinimumWidth(180)
        self.wifi_host.setToolTip(t('header.wifi_host_tooltip'))
        wifi_bar.addWidget(self.wifi_host, 1)
        self.wifi_scan = button(t('common.find'), self.refresh_wifi)
        self.wifi_scan.setToolTip(t('header.wifi_scan_tooltip'))
        wifi_bar.addWidget(self.wifi_scan)
        bar.addWidget(self.wifi_group, 1)
        self.local_interface = QComboBox()
        self.local_interface.setAccessibleName(t('header.local_interface_name'))
        self.local_interface.setToolTip(t('header.local_interface_tooltip'))
        self.local_group = QWidget()
        local_layout = QHBoxLayout(self.local_group)
        local_layout.setContentsMargins(0, 0, 0, 0)
        local_layout.addWidget(self.local_interface, 1)
        local_layout.addWidget(button('↻', self.refresh_interfaces))
        bar.addWidget(self.local_group, 1)
        self.demo_header = label(t('header.demo_badge'), 'muted')
        bar.addWidget(self.demo_header, 1)
        self.connect_button = button(t('common.connect'), self.connect_session, True)
        self.disconnect_button = button(t('common.disconnect'), self.disconnect_session)
        bar.addWidget(self.connect_button); bar.addWidget(self.disconnect_button)
        layout.addWidget(self.header)
        self.wifi_hint = label(t('hint.carlife_wifi'), 'muted', wrap=True)
        self.wifi_hint.setContentsMargins(18, 6, 18, 6)
        layout.addWidget(self.wifi_hint)

        navigation = QHBoxLayout()
        navigation.setContentsMargins(18, 10, 18, 10)
        navigation.setSpacing(12)
        self.tabs = QTabBar()
        self.tabs.setExpanding(False)
        self.tabs.setDrawBase(False)
        self.tabs.addTab(t('tab.screen'))
        navigation.addWidget(self.tabs)
        navigation.addStretch()
        self.driver_shortcut = button(t('header.driver_shortcut'), self.show_windows_drivers)
        navigation.addWidget(self.driver_shortcut)
        self.sound_enabled = QCheckBox(t('header.sound'))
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
        self._stream_button_specs = [
            ('controls.home', 'controls.home', 'home'),
            ('controls.back', 'controls.back', 'back'),
            ('◀◀', 'controls.previous', 'previous'),
            ('▶', 'controls.play', 'play'),
            ('■', 'controls.stop', 'stop'),
            ('▶▶', 'controls.next', 'next'),
        ]
        for text_or_key, tip_key, action in self._stream_button_specs:
            caption = t(text_or_key) if text_or_key.startswith('controls.') else text_or_key
            b = button(caption, lambda checked=False, a=action: self.control(a))
            b.setToolTip(t(tip_key))
            b.setProperty('hardKey', action)
            controls.addWidget(b)
            self.stream_buttons.append(b)
        controls.addStretch()
        self.pause_button = button(t('controls.pause_video'), self.toggle_pause)
        controls.addWidget(self.pause_button)
        self.screenshot_button = button(t('controls.screenshot'), self.screenshot)
        controls.addWidget(self.screenshot_button)
        controls.addWidget(button('⛶', self.fullscreen))
        stage_layout.addLayout(controls)
        self.stats = label(t('controls.stats_idle'), 'muted')
        self.stats.setAlignment(Qt.AlignCenter)
        stage_layout.addWidget(self.stats)
        self.splitter.addWidget(stage)
        self.inspector = QStackedWidget()
        self.inspector.setObjectName('inspector')
        self.inspector.setMinimumWidth(300)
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
        self.diag_heading_label = label(t('diag.title'), 'brand')
        details.addWidget(self.diag_heading_label)
        self.notice = label(t('diag.notice_idle'), 'notice', True)
        details.addWidget(self.notice)
        actions = QHBoxLayout()
        self.export_report_button = button(t('diag.export_report'), self.export_report)
        self.open_run_button = button(t('diag.open_folder'), self.open_run)
        actions.addWidget(self.export_report_button)
        actions.addWidget(self.open_run_button)
        actions.addStretch()
        details.addLayout(actions)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1000)
        details.addWidget(self.log, 1)
        self.diag_footer_label = label(t('diag.footer_note'), 'muted', True)
        details.addWidget(self.diag_footer_label)
        self.body.addWidget(diagnostics)
        self.diagnostics = diagnostics
        self.tabs.addTab(t('tab.diagnostics'))
        layout.addWidget(self.body, 1)
        self.state = label(t('state.disconnected'), 'footer')
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 18, 0)
        footer.addWidget(self.state, 1)
        self.language_label = label(t('footer.language'), 'muted')
        footer.addWidget(self.language_label)
        self.language = QComboBox()
        for code, title in language_options():
            self.language.addItem(title, code)
        lang_idx = self.language.findData(get_language_preference())
        if lang_idx >= 0:
            self.language.setCurrentIndex(lang_idx)
        self.language.setFixedWidth(160)
        self.language.setAccessibleName(t('footer.language_name'))
        footer.addWidget(self.language)
        self.theme_label = label(t('footer.theme'), 'muted')
        footer.addWidget(self.theme_label)
        self.theme = QComboBox()
        for title_key, value in [('theme.dark', 'dark'), ('theme.light', 'light'), ('theme.system', 'system')]:
            self.theme.addItem(t(title_key), value)
        self.theme.setFixedWidth(132)
        self.theme.setAccessibleName(t('footer.theme_name'))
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
        self.language.currentIndexChanged.connect(self.language_changed)
        self.theme.currentIndexChanged.connect(self.apply_theme)
        QApplication.instance().styleHints().colorSchemeChanged.connect(self.apply_theme)
        self.setup_menu()
        self.refresh_interfaces()
        self.load_settings()
        self.apply_theme()
        self.refresh_audio()
        self.transport_changed()
        self.tab_changed(0)
        self.refresh_buttons()
        self.metrics_time = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(33)
        self.log_event(t('log.ready'))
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
        layout = self.tab(t('tab.hud'))
        self.hud_tab_index = self.tabs.count() - 1
        self.cluster = ClusterPage(self.start_cluster_demo)
        layout.addWidget(self.cluster)
        protocol_box = self.carlife_options = QGroupBox(t('hud.carlife_protocol'))
        form = self.protocol_form = QFormLayout(protocol_box)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.protocol_profile = QComboBox()
        self.protocol_profile.addItem(t('hud.profile_honda'), DESKTOP_PROFILE)
        for key, (major, minor) in VERSIONS.items():
            self.protocol_profile.addItem(t('hud.profile_auth', major=major, minor=minor), key)
        form.addRow(t('hud.hu_version'), self.protocol_profile)
        self.oem_channel = QLineEdit()
        self.oem_channel.setPlaceholderText(t('hud.oem_placeholder'))
        self.oem_channel.setMaxLength(128)
        self.cuid = QLineEdit(uuid.uuid4().hex)
        self.cuid.setMaxLength(128)
        self.cuid.setToolTip(t('hud.cuid_tooltip'))
        form.addRow(t('hud.oem_channel'), self.oem_channel)
        form.addRow('CUID', self.cuid)
        self.require_encryption = QCheckBox(t('hud.require_encryption'))
        form.addRow(self.require_encryption)
        registration_row = self.registration_row = QWidget()
        row = QHBoxLayout(registration_row)
        row.setContentsMargins(0, 0, 0, 0)
        self.registration_file = QLineEdit()
        self.registration_file.setPlaceholderText(t('hud.optional_placeholder'))
        self.registration_file.setClearButtonEnabled(True)
        row.addWidget(self.registration_file)
        self.registration_browse_button = button(t('common.browse'), self.choose_registration)
        row.addWidget(self.registration_browse_button)
        form.addRow(t('hud.oem_file'), registration_row)
        def update_identity_fields():
            modern = self.protocol_profile.currentData() in VERSIONS
            for field in (self.oem_channel, self.cuid, self.require_encryption, registration_row):
                form.setRowVisible(field, modern)
        self.protocol_profile.currentIndexChanged.connect(update_identity_fields)
        update_identity_fields()
        layout.addWidget(protocol_box)
        self.driver_group = QGroupBox(t('hud.windows_driver'))
        driver_box = QVBoxLayout(self.driver_group)
        self.driver_status = label('', 'muted', True)
        driver_box.addWidget(self.driver_status)
        self.driver_button = button(t('hud.setup_winusb'), self.setup_windows_driver)
        driver_box.addWidget(self.driver_button)
        self.driver_files = button(t('hud.drivers_folder'), self.open_driver_files)
        driver_box.addWidget(self.driver_files)
        layout.addWidget(self.driver_group)
        self.demo_group = QGroupBox(t('hud.builtin_test'))
        box = QVBoxLayout(self.demo_group)
        self.demo_desc_label = label(t('hud.builtin_test_desc'), 'muted', True)
        box.addWidget(self.demo_desc_label)
        self.demo_tone = QCheckBox(t('hud.test_tone'))
        self.demo_tone.toggled.connect(self.set_demo_tone)
        box.addWidget(self.demo_tone)
        layout.addWidget(self.demo_group)
        self.reconnect_button = button(t('common.reconnect'), self.reconnect_session)
        layout.addWidget(self.reconnect_button)
        layout.addStretch()

    def choose_registration(self):
        path, _ = QFileDialog.getOpenFileName(self, t('hud.choose_oem_title'), '', t('hud.choose_oem_filter'))
        if path:
            self.registration_file.setText(path)

    def display_tab(self):
        layout = self.tab(t('tab.video'))
        self.video_heading_label = label(t('video.stream'), 'brand')
        layout.addWidget(self.video_heading_label)
        presets = QComboBox()
        for text, dimensions in [('1280 × 720 • 16:9',(1280,720)), ('1024 × 768 • 4:3',(1024,768)), ('800 × 480 • wide',(800,480)), ('1920 × 1080 • Full HD',(1920,1080)), (t('video.custom_size'),None)]:
            presets.addItem(text, dimensions)
        self.presets = presets
        layout.addWidget(presets)
        form = self.display_video_form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.width = QSpinBox(); self.width.setRange(160,4096); self.width.setSingleStep(2); self.width.setValue(1280)
        self.height = QSpinBox(); self.height.setRange(120,4096); self.height.setSingleStep(2); self.height.setValue(720)
        self.fps = QSpinBox(); self.fps.setRange(1,60); self.fps.setValue(30)
        form.addRow(t('video.width'), self.width); form.addRow(t('video.height'), self.height); form.addRow(t('video.fps'), self.fps)
        layout.addLayout(form)
        presets.currentIndexChanged.connect(self.preset_changed)
        self.fallback = QCheckBox(t('video.accept_fallback'))
        self.fallback.setToolTip(t('video.accept_fallback_tooltip'))
        self.fallback.setChecked(True)
        layout.addWidget(self.fallback)
        self.apply_button = button(t('video.apply_reconnect'), self.reconnect_session, True)
        layout.addWidget(self.apply_button)
        self.video_resolution_note = label(t('video.resolution_note'), 'muted', True)
        layout.addWidget(self.video_resolution_note)
        box = self.display_group = QGroupBox(t('video.display_group'))
        form = self.display_view_form = QFormLayout(box)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.fit = QComboBox(); self.fit.addItem(t('video.fit'), 'fit'); self.fit.addItem(t('video.crop'), 'crop')
        self.rotation = QComboBox()
        for n in (0,90,180,270): self.rotation.addItem(f'{n}°',n)
        form.addRow(t('video.scale'), self.fit); form.addRow(t('video.rotation'), self.rotation)
        self.fit.currentIndexChanged.connect(self.viewport_changed)
        self.rotation.currentIndexChanged.connect(self.viewport_changed)
        layout.addWidget(box)
        self.touch_profile = QComboBox()
        self.touch_profile.addItem(t('video.touch_single'), 'legacy-single')
        self.touch_profile.addItem(t('video.touch_dual'), 'legacy-dual')
        self.touch_profile.addItem(t('video.touch_action3'), 'action3-multi')
        self.touch_profile.setCurrentIndex(1)
        self.touch_profile_label = label(t('video.touch_profile'), 'muted')
        layout.addWidget(self.touch_profile_label); layout.addWidget(self.touch_profile)
        gestures = QHBoxLayout()
        self.pinch_in = button(t('video.pinch_in'), lambda: self.gesture('pinch-in'))
        self.pinch_out = button(t('video.pinch_out'), lambda: self.gesture('pinch-out'))
        gestures.addWidget(self.pinch_in); gestures.addWidget(self.pinch_out)
        layout.addLayout(gestures)
        self.multitouch_hint_label = label(t('video.multitouch_hint'), 'muted', True)
        layout.addWidget(self.multitouch_hint_label)
        self.reset_button = button(t('video.reset_video'), lambda: self.invoke(lambda: self.client.reset()))
        layout.addWidget(self.reset_button)
        layout.addStretch()

    def input_tab(self):
        layout = self.tab(t('tab.input'))
        self.input_heading_label = label(t('input.title'), 'brand')
        layout.addWidget(self.input_heading_label)
        self.hid_enabled = QCheckBox(t('input.hid_usb'))
        self.hid_enabled.setChecked(True)
        self.hid_enabled.setToolTip(t('input.hid_tooltip'))
        layout.addWidget(self.hid_enabled)
        self.keyboard_layout_label = label(t('input.layout_label'), 'muted')
        layout.addWidget(self.keyboard_layout_label)
        self.keyboard_layout = QComboBox()
        self.keyboard_layout.addItem(t('input.layout_us'), 'us')
        self.keyboard_layout.addItem(t('input.layout_ru'), 'ru')
        layout.addWidget(self.keyboard_layout)
        self.keyboard_layout_note = label(t('input.layout_note'), 'muted', True)
        layout.addWidget(self.keyboard_layout_note)
        self.keyboard_status = label(t('input.status_idle'), 'notice', True)
        layout.addWidget(self.keyboard_status)
        self.text_input = QPlainTextEdit()
        self.text_input.setObjectName('inputText')
        self.text_input.setPlaceholderText(t('input.text_placeholder'))
        self.text_input.setFixedHeight(110)
        self.text_input.setTabChangesFocus(True)
        layout.addWidget(self.text_input)
        self.send_text_button = button(t('input.send_text'), self.send_editor_text, True)
        self.paste_button = button(t('input.paste'), self.paste_clipboard)
        self.cancel_typing_button = button(t('input.stop_typing'), self.cancel_typing)
        layout.addWidget(self.send_text_button)
        layout.addWidget(self.paste_button)
        layout.addWidget(self.cancel_typing_button)
        self.input_clipboard_note = label(t('input.note_click'), 'muted', True)
        self.input_tcp_note = label(t('input.note_tcp'), 'muted', True)
        layout.addWidget(self.input_clipboard_note)
        layout.addWidget(self.input_tcp_note)
        layout.addStretch()

    def keyboard_ready(self):
        return bool(self.keyboard and self.keyboard.snapshot()['available'] and self.client and
                    self.client.session.state == 'STREAMING' and not self.busy and
                    not self.client.stopped and not self.client.halt.is_set())

    def send_text(self, text):
        if not self.keyboard_ready():
            self.show_error(t('input.err_not_ready'))
            return False
        if not text:
            return False
        self.video.cancel('keyboard_text')
        return self.invoke(lambda: self.keyboard.submit_text(text, self.keyboard_layout.currentData()), quiet=True)

    def send_editor_text(self):
        if self.send_text(self.text_input.toPlainText()):
            self.log_event(t('input.log_queued'))

    def paste_clipboard(self):
        # This is the only clipboard read: an explicit user click or paste key.
        # Even unsupported sessions leave the host clipboard untouched/unread.
        if not self.keyboard_ready():
            self.show_error(t('input.err_paste_not_ready'))
            return
        text = QApplication.clipboard().text()
        if text:
            self.send_text(text)
        else:
            self.show_error(t('input.err_clipboard_empty'))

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
                self.show_error(t('input.err_key_requires_usb'))
            else:
                return False
        except Exception as error:
            self.show_error(error)
        return True

    def update_keyboard_status(self):
        if not self.keyboard:
            self.keyboard_status.setText(t('input.status_idle'))
        else:
            status = self.keyboard.snapshot()
            if status['available']:
                text = t('input.status_ready', sent=status['sent_keys'], pending=status['pending_keys'])
            elif status['status'] in ('idle', 'starting') and self.client and self.client.backend == 'DIRECT_USB_AOA':
                text = (t('input.status_connecting') if self.keyboard_start_requested else
                        t('input.status_waiting_carlife'))
            elif status['status'] == 'failed':
                text = t('input.status_failed', detail=str(status['error'] or status['reason']))
            elif self.client and self.client.backend != 'DIRECT_USB_AOA':
                text = t('input.status_non_usb')
            else:
                text = t('input.status_failed', detail=str(status['reason'] or status['status']))
            self.keyboard_status.setText(text)
            if status['status'] != self.last_keyboard_status:
                self.last_keyboard_status = status['status']
                self.log_event(t('input.log_prefix', text=text))
        ready = self.keyboard_ready()
        self.send_text_button.setEnabled(ready)
        self.paste_button.setEnabled(ready)
        self.cancel_typing_button.setEnabled(bool(self.keyboard and self.keyboard.snapshot()['pending_keys']))

    def audio_tab(self):
        layout = self.tab(t('tab.audio'))
        self.audio_heading_label = label(t('audio.title'), 'brand')
        layout.addWidget(self.audio_heading_label)
        self.audio_output_label = label(t('audio.output_device'), 'muted')
        layout.addWidget(self.audio_output_label)
        self.output_device = QComboBox()
        self.output_device.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.output_device.setMinimumContentsLength(12)
        self.output_device.currentIndexChanged.connect(self.output_changed)
        layout.addWidget(self.output_device)
        self.refresh_audio_button = button(t('audio.refresh_devices'), self.refresh_audio)
        layout.addWidget(self.refresh_audio_button)
        self.tone_button = button(t('audio.test_speakers'), lambda: self.invoke(self.audio.test_tone))
        self.tone_button.setToolTip(t('audio.test_speakers_tooltip'))
        layout.addWidget(self.tone_button)
        self.volume_label = label(t('audio.volume', value=70))
        layout.addWidget(self.volume_label)
        self.volume = QSlider(Qt.Horizontal); self.volume.setRange(0,100); self.volume.setValue(70)
        self.volume.valueChanged.connect(self.volume_changed)
        layout.addWidget(self.volume)
        self.muted = QCheckBox(t('audio.mute'))
        self.muted.toggled.connect(lambda value: self.audio.set_muted(value))
        layout.addWidget(self.muted)
        self.capture = QCheckBox(t('audio.capture_wav'))
        layout.addWidget(self.capture)
        self.audio_wav_note = label(t('audio.wav_note'), 'muted', True)
        layout.addWidget(self.audio_wav_note)
        self.audio_status = label(t('audio.waiting_init'), 'notice', True)
        layout.addWidget(self.audio_status)
        self.audio_volume_note = label(t('audio.volume_note'), 'muted', True)
        layout.addWidget(self.audio_volume_note)
        layout.addStretch()

    def setup_menu(self):
        menu = self.session_menu = self.menuBar().addMenu(t('menu.session'))
        self.session_actions = []
        for key, shortcut, fn in [
            ('menu.connect', 'Ctrl+Return', self.connect_session),
            ('menu.disconnect', 'Ctrl+D', self.disconnect_session),
            ('menu.save_screenshot', 'Ctrl+S', self.screenshot),
            ('menu.fullscreen', 'Ctrl+Meta+F', self.fullscreen),
        ]:
            action = QAction(t(key), self)
            action.setShortcut(QKeySequence(shortcut))
            action.triggered.connect(fn)
            menu.addAction(action)
            self.session_actions.append((key, action))
        self.quit_action = QAction(t('menu.quit'), self)
        self.quit_action.setShortcut(QKeySequence.Quit)
        self.quit_action.triggered.connect(self.close)
        menu.addAction(self.quit_action)

    def _set_state(self, key):
        self._state_key = key
        self.state.setText(t(key))

    def log_event(self, text):
        self.log.appendPlainText(f'{datetime.now().strftime("%H:%M:%S")}  {text}')

    def show_error(self, error):
        text = str(error)
        self.error_label.setText(text); self.error_label.show()
        self.log_event(t('common.error_prefix', error=text))

    def show_claim_wait(self, attempt, owner):
        if attempt is self.usb_connect_cancel and not attempt.is_set():
            message = _owner_hint(owner) + t('owner.wait_suffix')
            self.error_label.setText(message)
            self.error_label.show()
            self._set_state('state.waiting_usb')
            self.log_event(message)

    def invoke(self, fn, quiet=False):
        try:
            fn()
            if not quiet: self.log_event(t('log.command_sent'))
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
        labels = {'usb': t('transport.usb'), 'wifi': t('transport.wifi'),
                  'tcp': t('transport.tcp'), 'demo': t('transport.demo'), 'ncm': t('transport.ncm')}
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
        listen = (family, kind) in (('carbit','wifi'), ('hicar','ncm'))
        self.local_group.setVisible(listen)
        self.wifi_group.setVisible(kind == 'wifi' and family == 'carlife')
        self.wifi_hint.setVisible(kind in ('wifi', 'ncm') or family == 'welink')
        hints = {
            'carlife': t('hint.carlife_wifi'),
            'carbit': t('hint.carbit_wifi'),
            'welink': t('hint.welink_usb'),
            'hicar': t('hint.hicar_ncm'),
        }
        self.wifi_hint.setText(hints[family])
        self.usb_devices.setToolTip(t('usb.tooltip_family', family=FAMILIES[family]))
        self.hid_enabled.setEnabled(family == 'carlife')
        self.capture.setEnabled(family == 'carlife')
        self.fallback.setEnabled(family == 'carlife')
        self.demo_group.setVisible(kind == 'demo')
        self.demo_header.setVisible(kind == 'demo')
        if hasattr(self, 'driver_group'):
            available = _windows_driver_ui() and kind in ('usb', 'ncm')
            self.driver_shortcut.setVisible(available)
            self.driver_group.setVisible(available)
            self.driver_button.setVisible(kind == 'usb')
            if kind == 'ncm':
                self.driver_files.setText(t('hud.ncm_guide'))
                self.driver_status.setText(t('hud.ncm_status'))
            elif kind == 'usb':
                self.driver_files.setText(t('hud.drivers_folder'))
                self.driver_status.setText(t('hud.usb_driver_status', family=FAMILIES[family]))

    def show_windows_drivers(self):
        self.tabs.setCurrentIndex(self.hud_tab_index)
        self.inspector.currentWidget().ensureWidgetVisible(self.driver_group)

    def open_driver_files(self):
        drivers = Path(__file__).resolve().parents[1] / 'Drivers'
        target = drivers / 'README.ru.txt' if self.transport.currentData() == 'ncm' else drivers
        if not target.exists() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
            self.driver_status.setText(t('hud.drivers_missing'))

    def refresh_wifi(self):
        if self.busy or self.client or self.closing:
            return
        self.error_label.hide()
        previous = self.wifi_host.currentText().strip()
        self.log_event(t('log.wifi_searching'))
        def done(phones):
            self.wifi_host.clear()
            for phone in phones:
                self.wifi_host.addItem(phone.host)
            if previous and (not phones or any(phone.host == previous for phone in phones)):
                self.wifi_host.setEditText(previous)
            self.log_event(t('log.wifi_found', count=len(phones)))
            if not phones:
                self.show_error(t('log.wifi_none_error'))
        self.submit(discover_phones, done)

    def _confirm_driver_setup(self, plan):
        dialog = QMessageBox(self)
        dialog.setWindowTitle(t('winusb.title'))
        dialog.setIcon(QMessageBox.Icon.Question)
        register = plan.action == 'register'
        protocol = self.family.currentText()
        dialog.setText(t('winusb.confirm_register', protocol=protocol) if register else
                       t('winusb.confirm_install', protocol=protocol))
        dialog.setInformativeText(t('winusb.details_base', port=plan.identity.physical_key,
                                    hardware_id=plan.target.hardware_id,
                                    action=t('winusb.details_register' if register else 'winusb.details_install')))
        install = dialog.addButton(t('winusb.btn_register' if register else 'winusb.btn_install'),
                                   QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton(t('common.cancel'), QMessageBox.ButtonRole.RejectRole)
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
            outcomes = {
                'ready': t('winusb.outcome.ready', protocol=protocol),
                'cancelled': t('winusb.outcome.cancelled'),
                'reboot': t('winusb.outcome.reboot'),
                'reconnect': t('winusb.outcome.reconnect'),
            }
            note(outcomes.get(outcome, t('winusb.outcome.unknown')))
            if self.closing:
                self.close()
            elif outcome not in ('cancelled','reboot'):
                self.refresh_usb()
        def checked(plan):
            if self.closing:
                self.close()
            elif plan.action == 'ready':
                note(t('winusb.already_ready', protocol=protocol))
            elif self._confirm_driver_setup(plan) and not self.closing:
                note(t('winusb.waiting_windows'))
                self.submit(lambda: apply_setup(plan), finished, on_error=failure)
            else:
                note(t('winusb.cancelled_unchanged'))
        item = self.usb_devices.currentData()
        if not item:
            note(t('winusb.select_phone_first'))
            return
        if (item['vid'], item['pid']) == (0x18d1, 0x2d00):
            note(t('winusb.single_2d00'))
            return
        identity = USBIdentity(**{**item, 'ports':tuple(item['ports'])})
        self.error_label.hide()
        note(t('winusb.checking_device'))
        self.submit(lambda: inspect_setup(identity), checked, on_error=failure)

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
                suffix = ' • AOA' if item.get('desktop_supported') else ' • ' + t('usb.aoa_required')
                self.usb_devices.addItem(item['label']+suffix, item['identity'])
                idx = self.usb_devices.count() - 1
                self.usb_devices.setItemData(idx, item['label'], Qt.UserRole + 3)
                self.usb_devices.setItemData(idx, bool(item.get('desktop_supported')), Qt.UserRole + 4)
            if not self.usb_devices.count():
                self.usb_devices.addItem(t('usb.none_found'), None)
                self.usb_devices.setItemData(0, 'none', Qt.UserRole + 2)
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
                    self.usb_devices.insertItem(0, t('usb.reconnecting'), None)
                    self.usb_devices.setItemData(0, 'reconnecting', Qt.UserRole + 2)
                    self.usb_devices.setCurrentIndex(0)
            self.log_event(t('usb.summary_log', total=len(devices), ready=sum(bool(d.get("desktop_supported")) for d in devices)))
        self.submit(list_usb_devices, done)

    def refresh_audio(self):
        previous = self.output_device.currentData()
        self.output_device.blockSignals(True)
        self.output_device.clear()
        self.output_device.addItem(t('audio.system_default'), None)
        for item in self.audio.available_outputs():
            self.output_device.addItem(item['name'],item['id'])
        if previous:
            for n in range(self.output_device.count()):
                if self.output_device.itemData(n) == previous: self.output_device.setCurrentIndex(n)
        self.output_device.blockSignals(False)
        self.audio.set_output_device(self.output_device.currentData())
        self.audio.set_volume(self.volume.value()/100)

    def set_demo_tone(self, enabled):
        if self.demo:
            self.demo.tone = enabled

    def output_changed(self):
        self.invoke(lambda: self.audio.set_output_device(self.output_device.currentData()))

    def volume_changed(self, value):
        self.volume_label.setText(t('audio.volume', value=value))
        self.header_volume_label.setText(f'{value}%')
        self.audio.set_volume(value/100)

    def configuration(self):
        from .usb import USBIdentity
        ident = self.usb_devices.currentData()
        kind = self.transport.currentData()
        if kind == 'usb' and not ident:
            raise ValueError(t('config.select_usb'))
        if self.width.value() % 2 or self.height.value() % 2:
            raise ValueError(t('config.even_dimensions'))
        family = self.family.currentData()
        listen = family != 'carlife' and kind != 'usb'
        if listen and not self.local_interface.currentData():
            raise ValueError(t('config.select_interface'))
        return DesktopConfig(transport='tcp' if kind == 'demo' else kind,
            profile=self.protocol_profile.currentData() if family == 'carlife' else family, oem_channel=self.oem_channel.text().strip(),
            cuid=self.cuid.text().strip(), night_mode=self.theme_variant == 'dark',
            require_encryption=self.require_encryption.isChecked(), registration_file=self.registration_file.text().strip(),
            host=self.local_interface.currentData() if listen else self.wifi_host.currentText().strip() if kind == 'wifi' else self.host.text().strip(),
            prefix_length=self.local_interface.currentData(Qt.UserRole+1) if listen else 24,
            port=7240 if kind == 'wifi' else self.port.value(),
            usb_identity=USBIdentity(**{**ident,'ports':tuple(ident['ports'])}) if kind == 'usb' else None,
            width=self.width.value(),height=self.height.value(),fps=self.fps.value(),
            touch_profile=self.touch_profile.currentData(),audio_capture=self.capture.isChecked(),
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
                self.show_error(t('log.settings_save_error', error=error))
            self.audio.reset()
            activity = self.activity.start()
            if activity['status'] == 'failed':
                self.log_event(t('log.app_nap_failed', error=activity['error']))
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
        self.log_event(t('log.connecting'))
        self._set_state('state.connecting')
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
                if local_config.profile in ('carbit', 'welink', 'hicar'):
                    keyboard = HIDKeyboard(unavailable_reason=t('input.unavailable_protocol'))
                else:
                    keyboard = HIDKeyboard.for_client(client) if hid_enabled else HIDKeyboard(unavailable_reason=t('input.unavailable_disabled'))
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
                    self.log_event(t('log.winusb_selected', number=win['verified']['number'],
                                     ep_in=win['expected_in'], ep_out=win['expected_out']))
            self.last_state = None
            self.video.clear()
            self.notice.setText(t('diag.notice_demo') if demo_mode else
                t('diag.notice_active', transport=config.transport.upper(), profile=config.profile,
                  width=config.width, height=config.height, fps=config.fps))
            self.log_event(t('log.session', name=output.name))
            if self.closing or (cancel and cancel.is_set()): self.disconnect_session()
        def failed(error):
            self.usb_connect_cancel = None
            if isinstance(error, _ConnectionAttemptFailed):
                report = self.last_report = error.report
                self.history.append({'session_id':report['session_id'], 'error':report['error'], 'demo':report['demo']})
                detail = report['connection_failure']
                self.log_event(t('log.attempt', attempt_id=report['attempt_id'], stage=detail['stage'], elapsed_ms=report['elapsed_ms']))
                if kind == 'usb':
                    self.log_event(t('log.usb_attempt', selected=_usb_label(detail['selected_identity']),
                                     attempted=_usb_label(detail['attempted_identity'])))
                    selection = detail.get('windows_selection')
                    if selection and selection.get('target'):
                        self.log_event(t('log.winusb_search', target=_usb_label(selection['target']),
                                         reason=detail.get('selection_reason')))
                    if detail.get('observed_identity'):
                        self.log_event(t('log.now_on_port', observed=_usb_label(detail['observed_identity'])))
                if detail.get('code') is not None:
                    self.log_event(t('log.reason_with_code', error=report['error'], code=detail.get('code')))
                else:
                    self.log_event(t('log.reason', error=report['error']))
                for issue in report['desktop_cleanup_errors']:
                    self.log_event(t('log.cleanup_issue', issue=issue))
                self.ingress = None
                if detail.get('reason') == 'cancelled':
                    self.error_label.hide()
                    self._set_state('state.disconnected')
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
            self._set_state('state.cancelling')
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
        self._set_state('state.disconnecting')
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
            self._set_state('state.disconnected')
            self.stats.setText(t('controls.stats_idle'))
            self.notice.setText(t('diag.notice_idle'))
            self.log_event(t('log.disconnected', frames=report['decoded_frames']))
            if report['error']:
                usb = report.get('transport') or {}
                if isinstance(usb, dict) and usb.get('first_handshake_write_timeout') and usb.get('entry') == 'ALREADY_ACCESSORY':
                    self.show_error(t('conn_err.first_handshake_timeout'))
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
        if self.video.image is None: self.show_error(t('log.screenshot_none')); return
        destination = self.last_run / f'screenshot-{datetime.now().strftime("%H%M%S%f")}.png'
        if self.video.image.save(str(destination)):
            self.log_event(t('log.screenshot_saved', name=destination.name))
        else: self.show_error(t('log.screenshot_failed'))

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
        path, _ = QFileDialog.getSaveFileName(self, t('log.export_title'), str(self.data_dir/'headunit-report.json'), 'JSON (*.json)')
        if path:
            self.invoke(lambda: Path(path).write_text(json.dumps(self.report(),indent=2,ensure_ascii=False)+'\n', encoding='utf-8'))

    def open_run(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.last_run or self.data_dir)))

    def refresh_buttons(self):
        connected = self.client is not None
        streaming = connected and self.client.session.state == 'STREAMING' and not self.busy
        self.connect_button.setEnabled(not connected and not self.busy)
        cancel = self.usb_connect_cancel
        self.disconnect_button.setText(t('controls.cancel') if cancel else t('common.disconnect'))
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
        self.reset_button.setEnabled(bool(streaming and hasattr(self.client, 'reset')))
        self.pause_button.setEnabled(bool(connected and hasattr(self.client, 'pause') and not self.busy and self.client.session.state in ('STREAMING','PAUSED')))
        self.pause_button.setText(t('controls.resume_video') if connected and self.client.session.state == 'PAUSED' else t('controls.pause_video'))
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
                self.log_event(t('input.log_prefix', text=f'{type(error).__name__}: {error}'))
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
                        self._set_state('state.connection_error')
                    if on_error: on_error(error)
                    if self.closing and not self.client: self.close()
                self.refresh_buttons()
        client = self.client
        if client and not self.busy:
            state = client.session.state
            if state != self.last_state:
                if state != 'STREAMING': self.cancel_typing()
                self.last_state = state
                state_keys = {
                    'STREAMING': 'state.connected',
                    'PAUSED': 'state.paused',
                    'WAIT_VERSION': 'state.wait_version',
                    'WAIT_VIDEO': 'state.wait_video',
                    'CLOSED': 'state.disconnected',
                    'WAIT_PHONE': 'state.wait_phone',
                    'WAIT_AUTH': 'state.wait_auth',
                }
                self._set_state(state_keys.get(state, 'state.connecting'))
                self.log_event(getattr(client, 'detail', None) or t('log.protocol_state', state=state))
                if state in ('WAIT_PHONE', 'WAIT_AUTH'):
                    self.notice.setText(client.detail)
                if state == 'STREAMING':
                    requested = client.session.requested
                    source = t('diag.source_demo') if self.demo else FAMILIES[self.family.currentData()]
                    self.notice.setText(t('diag.notice_streaming', source=source,
                        req_w=requested['width'], req_h=requested['height'], req_fps=requested['fps'],
                        w=client.session.width, h=client.session.height, fps=client.session.fps))
                    if (requested['width'],requested['height'],requested['fps']) != (client.session.width,client.session.height,client.session.fps):
                        self.log_event(t('log.fallback_accepted', width=client.session.width, height=client.session.height, fps=client.session.fps))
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
            for name,lane in lanes.items():
                error = lane.get('output_error') or lane.get('last_error')
                fmt = lane.get('format') or {}
                description = f'{name}: {lane.get("state", "—")}'
                if fmt:
                    description += f'\n{fmt.get("sample_rate", "?")} Hz · {fmt.get("channels", "?")} ch · {fmt.get("bits", "?")} bit'
                if error:
                    description += '\n' + t('audio.output_error', error=error)
                descriptions.append(description)
            self.audio_status.setText('\n'.join(descriptions) or t('audio.waiting_init'))
            if client:
                times = list(client.frame_times)
                recent = [ts for ts in times if ts >= time.monotonic()-2]
                fps = (len(recent)-1)/(recent[-1]-recent[0]) if len(recent)>1 else 0
                self.stats.setText(t('controls.stats_streaming', width=client.session.width, height=client.session.height,
                                     fps=fps, frames=client.decoded_frames, inputs=client.input_packets))
        if self.closing and not self.busy and not self.client: self.close()

    def language_changed(self, *_):
        set_language(self.language.currentData())
        self.retranslate_ui()
        try:
            self.save_settings()
        except OSError:
            pass

    def retranslate_ui(self):
        self.family.setAccessibleName(t('header.family_name'))
        self.family.setToolTip(t('header.family_tooltip'))
        transport_keys = {'usb': 'transport.usb', 'wifi': 'transport.wifi',
                          'tcp': 'transport.tcp', 'demo': 'transport.demo', 'ncm': 'transport.ncm'}
        for index in range(self.transport.count()):
            mode = self.transport.itemData(index)
            if mode in transport_keys:
                self.transport.setItemText(index, t(transport_keys[mode]))
        self.transport.setToolTip(t('header.transport_tooltip'))
        for index in range(self.usb_devices.count()):
            if self.usb_devices.itemData(index) is None:
                kind = self.usb_devices.itemData(index, Qt.UserRole + 2)
                if kind == 'none':
                    self.usb_devices.setItemText(index, t('usb.none_found'))
                elif kind == 'reconnecting':
                    self.usb_devices.setItemText(index, t('usb.reconnecting'))
            else:
                base = self.usb_devices.itemData(index, Qt.UserRole + 3)
                if base:
                    supported = self.usb_devices.itemData(index, Qt.UserRole + 4)
                    suffix = ' • AOA' if supported else ' • ' + t('usb.aoa_required')
                    self.usb_devices.setItemText(index, base + suffix)
        self.scan_button.setToolTip(t('usb.refresh_tooltip'))
        self.host.setPlaceholderText(t('header.host_placeholder'))
        self.wifi_host.lineEdit().setPlaceholderText(t('header.wifi_host_placeholder'))
        self.wifi_host.setToolTip(t('header.wifi_host_tooltip'))
        self.wifi_scan.setText(t('common.find'))
        self.wifi_scan.setToolTip(t('header.wifi_scan_tooltip'))
        self.local_interface.setAccessibleName(t('header.local_interface_name'))
        self.local_interface.setToolTip(t('header.local_interface_tooltip'))
        self.demo_header.setText(t('header.demo_badge'))
        self.connect_button.setText(t('common.connect'))
        self.driver_shortcut.setText(t('header.driver_shortcut'))
        self.sound_enabled.setText(t('header.sound'))

        tab_keys = ['tab.screen', 'tab.hud', 'tab.video', 'tab.input', 'tab.audio', 'tab.diagnostics']
        for index, key in enumerate(tab_keys):
            if index < self.tabs.count():
                self.tabs.setTabText(index, t(key))

        for button_widget, (text_or_key, tip_key, _) in zip(self.stream_buttons, self._stream_button_specs):
            if text_or_key.startswith('controls.'):
                button_widget.setText(t(text_or_key))
            button_widget.setToolTip(t(tip_key))
        self.screenshot_button.setText(t('controls.screenshot'))
        if not self.client:
            self.stats.setText(t('controls.stats_idle'))

        self.cluster.retranslate_ui()
        self.carlife_options.setTitle(t('hud.carlife_protocol'))
        for index in range(self.protocol_profile.count()):
            key = self.protocol_profile.itemData(index)
            if key == DESKTOP_PROFILE:
                self.protocol_profile.setItemText(index, t('hud.profile_honda'))
            elif key in VERSIONS:
                major, minor = VERSIONS[key]
                self.protocol_profile.setItemText(index, t('hud.profile_auth', major=major, minor=minor))
        for field, key in ((self.protocol_profile, 'hud.hu_version'), (self.oem_channel, 'hud.oem_channel'),
                           (self.registration_row, 'hud.oem_file')):
            lbl = self.protocol_form.labelForField(field)
            if lbl is not None:
                lbl.setText(t(key))
        self.oem_channel.setPlaceholderText(t('hud.oem_placeholder'))
        self.cuid.setToolTip(t('hud.cuid_tooltip'))
        self.require_encryption.setText(t('hud.require_encryption'))
        self.registration_file.setPlaceholderText(t('hud.optional_placeholder'))
        self.registration_browse_button.setText(t('common.browse'))
        self.driver_group.setTitle(t('hud.windows_driver'))
        self.driver_button.setText(t('hud.setup_winusb'))
        self.demo_group.setTitle(t('hud.builtin_test'))
        self.demo_desc_label.setText(t('hud.builtin_test_desc'))
        self.demo_tone.setText(t('hud.test_tone'))
        self.reconnect_button.setText(t('common.reconnect'))

        self.video_heading_label.setText(t('video.stream'))
        for index in range(self.presets.count()):
            if self.presets.itemData(index) is None:
                self.presets.setItemText(index, t('video.custom_size'))
        for field, key in ((self.width, 'video.width'), (self.height, 'video.height'), (self.fps, 'video.fps')):
            lbl = self.display_video_form.labelForField(field)
            if lbl is not None:
                lbl.setText(t(key))
        self.fallback.setText(t('video.accept_fallback'))
        self.fallback.setToolTip(t('video.accept_fallback_tooltip'))
        self.apply_button.setText(t('video.apply_reconnect'))
        self.video_resolution_note.setText(t('video.resolution_note'))
        self.display_group.setTitle(t('video.display_group'))
        for field, key in ((self.fit, 'video.scale'), (self.rotation, 'video.rotation')):
            lbl = self.display_view_form.labelForField(field)
            if lbl is not None:
                lbl.setText(t(key))
        fit_keys = {'fit': 'video.fit', 'crop': 'video.crop'}
        for index in range(self.fit.count()):
            val = self.fit.itemData(index)
            if val in fit_keys:
                self.fit.setItemText(index, t(fit_keys[val]))
        self.touch_profile_label.setText(t('video.touch_profile'))
        touch_keys = {'legacy-single': 'video.touch_single', 'legacy-dual': 'video.touch_dual', 'action3-multi': 'video.touch_action3'}
        for index in range(self.touch_profile.count()):
            val = self.touch_profile.itemData(index)
            if val in touch_keys:
                self.touch_profile.setItemText(index, t(touch_keys[val]))
        self.pinch_in.setText(t('video.pinch_in'))
        self.pinch_out.setText(t('video.pinch_out'))
        self.multitouch_hint_label.setText(t('video.multitouch_hint'))
        self.reset_button.setText(t('video.reset_video'))

        self.input_heading_label.setText(t('input.title'))
        self.hid_enabled.setText(t('input.hid_usb'))
        self.hid_enabled.setToolTip(t('input.hid_tooltip'))
        self.keyboard_layout_label.setText(t('input.layout_label'))
        layout_keys = {'us': 'input.layout_us', 'ru': 'input.layout_ru'}
        for index in range(self.keyboard_layout.count()):
            val = self.keyboard_layout.itemData(index)
            if val in layout_keys:
                self.keyboard_layout.setItemText(index, t(layout_keys[val]))
        self.keyboard_layout_note.setText(t('input.layout_note'))
        self.text_input.setPlaceholderText(t('input.text_placeholder'))
        self.send_text_button.setText(t('input.send_text'))
        self.paste_button.setText(t('input.paste'))
        self.cancel_typing_button.setText(t('input.stop_typing'))
        self.input_clipboard_note.setText(t('input.note_click'))
        self.input_tcp_note.setText(t('input.note_tcp'))

        self.audio_heading_label.setText(t('audio.title'))
        self.audio_output_label.setText(t('audio.output_device'))
        if self.output_device.count() > 0 and self.output_device.itemData(0) is None:
            self.output_device.setItemText(0, t('audio.system_default'))
        self.refresh_audio_button.setText(t('audio.refresh_devices'))
        self.tone_button.setText(t('audio.test_speakers'))
        self.tone_button.setToolTip(t('audio.test_speakers_tooltip'))
        self.volume_label.setText(t('audio.volume', value=self.volume.value()))
        self.muted.setText(t('audio.mute'))
        self.capture.setText(t('audio.capture_wav'))
        self.audio_wav_note.setText(t('audio.wav_note'))
        self.audio_volume_note.setText(t('audio.volume_note'))
        if not self.audio.snapshot().get('lanes'):
            self.audio_status.setText(t('audio.waiting_init'))

        self.diag_heading_label.setText(t('diag.title'))
        self.export_report_button.setText(t('diag.export_report'))
        self.open_run_button.setText(t('diag.open_folder'))
        self.diag_footer_label.setText(t('diag.footer_note'))
        if not self.client:
            self.notice.setText(t('diag.notice_idle'))
        elif self.client.session.state == 'STREAMING':
            requested = self.client.session.requested
            source = t('diag.source_demo') if self.demo else FAMILIES[self.family.currentData()]
            self.notice.setText(t('diag.notice_streaming', source=source,
                req_w=requested['width'], req_h=requested['height'], req_fps=requested['fps'],
                w=self.client.session.width, h=self.client.session.height, fps=self.client.session.fps))

        self.session_menu.setTitle(t('menu.session'))
        for key, action in self.session_actions:
            action.setText(t(key))
        self.quit_action.setText(t('menu.quit'))

        self._set_state(self._state_key)
        self.language_label.setText(t('footer.language'))
        self.language.setAccessibleName(t('footer.language_name'))
        for index in range(self.language.count()):
            if self.language.itemData(index) == AUTO_LANGUAGE:
                self.language.setItemText(index, t('footer.language_auto'))
        self.theme_label.setText(t('footer.theme'))
        self.theme.setAccessibleName(t('footer.theme_name'))
        theme_keys = {'dark': 'theme.dark', 'light': 'theme.light', 'system': 'theme.system'}
        for index in range(self.theme.count()):
            val = self.theme.itemData(index)
            if val in theme_keys:
                self.theme.setItemText(index, t(theme_keys[val]))

        self.transport_changed()
        self.refresh_buttons()
        self.video.update()

    def load_settings(self):
        try: saved = json.loads((self.data_dir/'settings.json').read_text(encoding='utf-8'))
        except (OSError,ValueError): return
        if self._language_override is None and isinstance(saved.get('language'), str):
            lang_idx = self.language.findData(saved['language'])
            if lang_idx >= 0 and self.language.currentIndex() != lang_idx:
                self.language.blockSignals(True)
                self.language.setCurrentIndex(lang_idx)
                self.language.blockSignals(False)
                set_language(saved['language'])
                self.retranslate_ui()
        if saved.get('family') in FAMILIES:
            self.family.setCurrentIndex(self.family.findData(saved['family']))
        local = self.local_interface.findData(saved.get('local_address'))
        if local >= 0:
            self.local_interface.setCurrentIndex(local)
        if saved.get('profile') in VERSIONS:
            self.protocol_profile.setCurrentIndex(self.protocol_profile.findData(saved['profile']))
        self.require_encryption.setChecked(saved.get('require_encryption') is True)
        for name in ('oem_channel', 'cuid', 'registration_file'):
            if isinstance(saved.get(name), str) and saved[name]:
                getattr(self, name).setText(saved[name])
        for name in ('transport','touch_profile','fit','rotation','theme','keyboard_layout'):
            widget = getattr(self,name)
            for n in range(widget.count()):
                if widget.itemData(n) == saved.get(name): widget.setCurrentIndex(n)
        for name in ('width','height','fps','port','volume'):
            if isinstance(saved.get(name),int): getattr(self,name).setValue(saved[name])
        if isinstance(saved.get('host'),str): self.host.setText(saved['host'])
        if isinstance(saved.get('wifi_host'),str): self.wifi_host.setEditText(saved['wifi_host'])
        self.muted.setChecked(saved.get('muted',False))
        self.hid_enabled.setChecked(saved.get('hid_enabled', True))
        self.fallback.setChecked(saved.get('fallback',True))
        self.presets.setCurrentIndex(self.presets.count()-1)
        if saved.get('settings_version', 1) < 2 and saved.get('touch_profile') == 'legacy-single':
            self.touch_profile.setCurrentIndex(self.touch_profile.findData('legacy-dual'))

    def save_settings(self):
        saved = {name:getattr(self,name).currentData() for name in ('transport','touch_profile','fit','rotation','theme','keyboard_layout','language')}
        saved.update(family=self.family.currentData(), local_address=self.local_interface.currentData(),
                     profile=self.protocol_profile.currentData(), oem_channel=self.oem_channel.text(),
                     cuid=self.cuid.text(), require_encryption=self.require_encryption.isChecked(),
                     registration_file=self.registration_file.text())
        saved['wifi_host'] = self.wifi_host.currentText().strip()
        saved.update({name:getattr(self,name).value() for name in ('width','height','fps','port','volume')})
        saved.update(host=self.host.text(),muted=self.muted.isChecked(),fallback=self.fallback.isChecked(), settings_version=2, hid_enabled=self.hid_enabled.isChecked())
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
    parser.add_argument('--usb',metavar='PHYSICAL_KEY',help='connect only this explicitly selected USB port')
    parser.add_argument('--wifi',metavar='PHONE_IP',help='connect native CarLife over six Wi-Fi TCP channels')
    parser.add_argument('--aoa-start',action='store_true',help='compatibility option; AOA is always enabled for the selected --usb device')
    parser.add_argument('--protocol', choices=FAMILIES, help='Projection protocol family')
    parser.add_argument('--listen', metavar='LOCAL_IPV4', help='Listen on this Wi-Fi (CarbitLink) or USB-NCM (HiCar) interface')
    parser.add_argument('--profile',choices=(DESKTOP_PROFILE, *VERSIONS), help='CarLife HU protocol profile')
    parser.add_argument('--width',type=int)
    parser.add_argument('--height',type=int)
    parser.add_argument('--fps',type=int)
    parser.add_argument('--language', choices=(AUTO_LANGUAGE, *SUPPORTED_LANGUAGES), help='UI language')
    parser.add_argument('--smoke-test',type=float,metavar='SECONDS')
    arguments = parser.parse_args(argv)
    if sum(bool(value) for value in (arguments.demo, arguments.usb, arguments.wifi, arguments.listen)) > 1:
        parser.error('--demo, --usb and --wifi are mutually exclusive')
    if arguments.aoa_start and not arguments.usb:
        parser.error('--aoa-start requires an explicit --usb port')
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName('HSD HeadUnit Emulator')
    app.setOrganizationName('CarLife Lab')
    window = HeadUnitWindow(arguments.data_dir, language=arguments.language)
    if arguments.protocol:
        window.family.setCurrentIndex(window.family.findData(arguments.protocol))
    elif arguments.demo or arguments.wifi or arguments.profile or arguments.usb:
        window.family.setCurrentIndex(window.family.findData('carlife'))
    if arguments.listen and window.family.currentData() not in ('carbit', 'hicar'):
        parser.error('--listen requires CarbitLink or HiCar')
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
            kind = 'ncm' if window.family.currentData() == 'hicar' else 'wifi'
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
                        window.show_error(t('config.usb_arg_not_found', port=arguments.usb))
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
