"""Projection painting and input handling on the Qt video surface."""
import math
import time

from PySide6.QtCore import Qt, QEvent, QPointF, QRectF, QTimer
from PySide6.QtGui import QColor, QEventPoint, QInputDevice, QKeySequence, QPainter, QTransform
from PySide6.QtWidgets import QApplication, QWidget

from .desktop_input import DesktopInputArbiter, DesktopTouchInput, contact_limit
from .geometry import Rect, ViewportTransform
from .macos_touch import MacOSTrackpad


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
        self.setMinimumSize(360, 165)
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
        pin = getattr(owner.client, 'pairing_hint', '')
        bottom = 102 if pin else 76
        available = max(30, self.height() - 42 - bottom)
        scale = min((self.width() - 60) / width, 460 / width, min(available, self.height() * .43) / height)
        w, h = width * scale, height * scale
        middle = 42 + available / 2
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
