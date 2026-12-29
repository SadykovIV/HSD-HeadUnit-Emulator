"""CarLife and Android Auto instruments. Only the active session supplies the values."""
from html import escape

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QImage, QImageReader, QPainter, QPixmap
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
                               QSizePolicy, QVBoxLayout, QWidget)

from .cluster import MAX_ARTWORK_BYTES
from .desktop_hud import HudWindow, maneuver_icon, turn_pixmap
from .desktop_widgets import ChoiceBox, NumberBox
from .projection_profiles import AA_CLUSTER_MAX, AA_CLUSTER_MIN, AA_CLUSTER_MODES, aa_cluster_layout


# CarLife nextTurn values used by Baidu and HeadSwap (AaMeta.T_*).
TURNS = {
    0: 'Следующий манёвр', 1: 'Прямо', 2: 'Плавно направо', 3: 'Направо',
    4: 'Резко направо', 5: 'Разворот', 6: 'Резко налево', 7: 'Налево',
    8: 'Плавно налево', 9: 'Въезд на круг', 10: 'Выезд с круга',
    11: 'Съезд слева', 12: 'Съезд справа', 13: 'Слияние слева', 14: 'Держитесь левее',
    15: 'Слияние справа', 16: 'Держитесь правее', 17: 'Средняя ветвь',
    18: 'Въезд слева', 19: 'Въезд справа', 20: 'Левая ветвь', 21: 'Правая ветвь',
    22: 'Прямо', 23: 'Старт', 24: 'Пункт назначения', 29: 'Паром', 30: 'Съезд с парома',
}


def distance_text(meters):
    if meters is None:
        return '—'
    if meters < 1000:
        return f'{meters} м'
    return f'{meters / 1000:.1f}'.replace('.', ',') + ' км'


def artwork_pixmap(blob):
    """Decode the raw albumArt field, never a path, URL or arbitrary Qt format."""
    if not isinstance(blob, bytes) or not 3 <= len(blob) <= MAX_ARTWORK_BYTES:
        return None
    if blob.startswith(b'\xff\xd8\xff'):
        image_format = b'JPEG'  # HeadSwap MetaImages.albumJpeg, 256/160 px.
    elif blob.startswith(b'\x89PNG\r\n\x1a\n'):
        image_format = b'PNG'
    else:
        return None
    buffer = QBuffer()
    buffer.setData(QByteArray(blob))
    buffer.open(QIODevice.ReadOnly)
    reader = QImageReader(buffer, image_format)
    reader.setAutoDetectImageFormat(False)
    # Check dimensions before decoding, including highly compressed images.
    size = reader.size()
    if not (1 <= size.width() <= 1024 and 1 <= size.height() <= 1024):
        return None
    image = reader.read()
    if image.isNull() or image.size() != size:
        return None
    return QPixmap.fromImage(image).scaled(64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation)


class _ElidedLabel(QLabel):
    """Keep the original plain text for accessibility, and fit it to one line."""
    def setText(self, text):
        super().setText(text)
        # Qt tooltips can interpret markup. A road or track name is plain data.
        self.setToolTip(f'<qt>{escape(text)}</qt>' if text else '')

    def paintEvent(self, event):
        rect = self.contentsRect()
        text = self.text()
        short = self.fontMetrics().elidedText(text, Qt.ElideRight, max(0, rect.width()))
        if short == text:
            super().paintEvent(event)
            return
        with QPainter(self) as painter:
            self.style().drawItemText(painter, rect, self.alignment(), self.palette(), self.isEnabled(),
                                      short, self.foregroundRole())


def text_label(text, style, *, wrap=False, elide=False):
    widget = _ElidedLabel() if elide else QLabel()
    widget.setTextFormat(Qt.PlainText)
    widget.setText(text)
    widget.setObjectName(style)
    widget.setWordWrap(wrap)
    if wrap or elide:
        widget.setMinimumWidth(0)
        widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return widget


def card(title=None):
    frame = QFrame()
    frame.setObjectName('clusterCard')
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(14, 12, 14, 12)
    layout.setSpacing(6)
    if title:
        layout.addWidget(text_label(title, 'clusterKicker'))
    return frame, layout


def waiting_text(subscription, *, music):
    state = subscription.get('state')
    if state == 'unsupported':
        return 'Подписка не поддерживается'
    if state == 'active':
        return 'Ожидание трека' if music else 'Ожидание манёвра'
    if state == 'requested':
        return 'Ожидание ответа телефона'
    if state == 'stopped':
        return 'Подписка завершена'
    return 'Нет данных'


class ClusterScreen(QWidget):
    """Read-only video surface. Only the main projection can send touch events."""
    def __init__(self, parent=None, *, separate=False):
        super().__init__(parent, Qt.Window if separate else Qt.Widget)
        self.setAccessibleName('Карта на приборке Android Auto')
        self.image = None
        if separate:
            self.setWindowTitle('Приборка · Карта · HSD')
            self.setMinimumSize(*AA_CLUSTER_MIN)
        else:
            policy = QSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            policy.setHeightForWidth(True)
            self.setSizePolicy(policy)

    def heightForWidth(self, width):
        # A portrait map must leave space for the HUD in the side panel.
        return min(280, round(width * self.image.height() / self.image.width())) if self.image else 0

    def show_image(self, image):
        previous, self.image = self.image, image
        if previous is None or image is None or image.size() != previous.size():
            self.updateGeometry()
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), Qt.black)
            if self.image is None:
                painter.setPen(Qt.white)
                painter.drawText(self.rect(), Qt.AlignCenter, 'Нет видео с приборки')
                return
            rect = self.image.rect()
            rect.setSize(rect.size().scaled(self.size(), Qt.KeepAspectRatio))
            rect.moveCenter(self.rect().center())
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            painter.drawImage(rect, self.image)


class ClusterVideoPanel(QWidget):
    resolution_changed = Signal()

    def __init__(self, window, toggle_pause):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        layout.addWidget(text_label('Приборка · карта', 'clusterHeading'))
        resolution = text_label('Разрешение приборки', 'muted')
        layout.addWidget(resolution)
        self.mode = ChoiceBox()
        self.mode.setAccessibleName(resolution.text())
        resolution.setBuddy(self.mode)
        for key, size in AA_CLUSTER_MODES.items():
            title = 'Карта выключена'
            if size:
                w, h = size
                title = f'{w} × {h}' + (' · вертикально' if w < h else '')
            self.mode.addItem(title, key)
        self.mode.addItem('Свой размер', 'custom')
        layout.addWidget(self.mode)
        self.dimensions = QWidget()
        grid = QGridLayout(self.dimensions)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setVerticalSpacing(3)
        self.map_width = NumberBox(AA_CLUSTER_MIN[0], AA_CLUSTER_MAX, 1024, 2)
        self.map_height = NumberBox(AA_CLUSTER_MIN[1], AA_CLUSTER_MAX, 600, 2)
        for column, (title, field) in enumerate((('Ширина', self.map_width), ('Высота', self.map_height))):
            caption = text_label(title + ', px', 'muted')
            caption.setBuddy(field)
            field.setAccessibleName(title + ' приборки в пикселях')
            field.valueChanged.connect(self.dimensions_changed)
            grid.addWidget(caption, 0, column)
            grid.addWidget(field, 1, column)
        layout.addWidget(self.dimensions)
        self.size_error = text_label('', 'error', wrap=True)
        layout.addWidget(self.size_error)
        self.last_valid_mode = 'off'
        self.apply_mode = QPushButton('Применить и переподключить')
        layout.addWidget(self.apply_mode)
        self.mode.currentIndexChanged.connect(self.preset_changed)
        self.preview = ClusterScreen()
        self.separate = ClusterScreen(window, separate=True)
        layout.addWidget(self.preview)
        self.status = text_label('', 'muted', wrap=True)
        layout.addWidget(self.status)
        controls = QHBoxLayout()
        self.pause = QPushButton('Пауза')
        self.pause.clicked.connect(toggle_pause)
        self.expand = QPushButton('Карта в окне')
        self.expand.clicked.connect(self.open_window)
        controls.addWidget(self.pause)
        controls.addWidget(self.expand)
        layout.addLayout(controls)
        self.index = None
        self.refresh(None)

    def selected_mode(self):
        if self.mode.currentData() == 'off':
            return 'off'
        return f'{self.map_width.value()}x{self.map_height.value()}'

    def set_mode(self, mode):
        layout = aa_cluster_layout(mode)
        if layout:
            with QSignalBlocker(self.map_width), QSignalBlocker(self.map_height):
                self.map_width.setValue(layout.size[0])
                self.map_height.setValue(layout.size[1])
        self._select(mode)

    def preset_changed(self):
        value = self.mode.currentData()
        if value != 'custom':
            self.set_mode(value)
        else:
            self._select('custom')

    def dimensions_changed(self):
        self._select(f'{self.map_width.value()}x{self.map_height.value()}')

    def _select(self, mode):
        with QSignalBlocker(self.mode):
            self.mode.setCurrentIndex(self.mode.findData(mode if mode in AA_CLUSTER_MODES else 'custom'))
        self.refresh_mode()
        self.resolution_changed.emit()

    def open_window(self):
        if self.preview.image is not None:
            if not self.separate.isVisible():
                size = self.preview.image.size()
                available = self.screen().availableGeometry().size() * .85
                size.scale(size.boundedTo(available), Qt.KeepAspectRatio)
                self.separate.resize(size)
            self.separate.showNormal()
            self.separate.raise_()

    def refresh_frame(self, video):
        frame = video.latest_frame if video else None
        index = frame[-1] if frame else None
        if self.index == index:
            return
        self.index = index
        image = None
        if frame:
            pixels, w, h, stride, _ = frame
            image = QImage(pixels, w, h, stride, QImage.Format_RGB888).copy()
        self.preview.show_image(image)
        self.preview.setVisible(image is not None)
        self.separate.show_image(image)
        self.expand.setEnabled(image is not None)

    def refresh(self, video):
        self.refresh_frame(video)
        if video is None and self.separate.isVisible():
            self.separate.close()
        self.preview.setVisible(self.preview.image is not None)
        self.active_mode = video.mode if video else None
        self.refresh_mode()
        info = video.summary() if video else {}
        controls = info.get('started', False) or info.get('paused', False)
        self.pause.setVisible(controls)
        self.expand.setVisible(controls)
        self.pause.setText('Продолжить' if info.get('paused') else 'Пауза')
        self.pause.setAccessibleName('Продолжить показ приборки' if info.get('paused') else 'Пауза видео приборки')
        if not video:
            return
        if not video.size:
            status = 'Карта выключена в текущем сеансе.'
        elif info['paused']:
            status = 'Видео приборки на паузе'
        elif not info['configured'] or not info['started'] or not info['projected']:
            status = 'Ожидание карты. В HSD выберите навигатор в разделе «Приборная панель».'
        elif self.preview.image is None:
            status = 'Ожидание ключевого кадра' if not info['invalid_packets'] else 'Не удалось декодировать кадр приборки'
        else:
            status = f"Сейчас {info['width']} × {info['height']}  ·  Кадров {info['decoded_frames']}"
        self.status.setText(status)

    def refresh_mode(self):
        mode = self.selected_mode()
        self.dimensions.setVisible(mode != 'off')
        try:
            layout = aa_cluster_layout(mode)
        except ValueError as exc:
            self.size_error.setText(str(exc))
            self.size_error.show()
            self.apply_mode.hide()
            if self.active_mode is None:
                self.status.clear()
            return
        self.size_error.hide()
        self.last_valid_mode = mode
        self.apply_mode.setVisible(self.active_mode is not None and self.active_mode != mode)
        if self.active_mode is None:
            if not layout:
                self.status.setText('Выберите разрешение, чтобы включить карту. HUD работает отдельно.')
            elif layout.size != layout.frame:
                w, h = layout.frame
                self.status.setText(f'Кадр Android Auto {w} × {h}. Приборка покажет карту без полей.')
            elif max(layout.size) > 1280:
                self.status.setText('Если телефон не передаёт карту, попробуйте 800 × 480 или 1280 × 720.')
            else:
                self.status.setText('В HSD выберите навигатор в разделе «Приборная панель → Android Auto».')


class ClusterPage(QWidget):
    def __init__(self, start_demo, window=None):
        super().__init__()
        # The inspector owns the outer margins and scroll area. These cards
        # should occupy only their natural height above the other HUD settings.
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(9)
        heading = QHBoxLayout()
        heading.setSpacing(6)
        heading.addWidget(text_label('HUD · стрелки', 'clusterHeading', wrap=True), 1)
        self.source = text_label('Отключено', 'clusterSource')
        heading.addWidget(self.source, 0, Qt.AlignVCenter)
        self.hud = HudWindow(window or self)
        self.expand = QPushButton('HUD в окне')
        self.expand.setToolTip('Открыть HUD отдельно. Без манёвра окно остаётся тёмным.')
        self.expand.clicked.connect(self.open_hud)
        heading.addWidget(self.expand, 0, Qt.AlignVCenter)
        layout.addLayout(heading)
        self.hint = text_label('', 'muted', wrap=True)
        layout.addWidget(self.hint)

        nav, box = card()
        row = QHBoxLayout()
        row.setSpacing(10)
        self.arrow = text_label('—', 'clusterArrow')
        self.arrow.setAlignment(Qt.AlignCenter)
        self.arrow.setFixedSize(54, 54)
        self.arrow.setAccessibleName('Стрелка манёвра')
        row.addWidget(self.arrow, 0, Qt.AlignVCenter)
        values = QVBoxLayout()
        values.setSpacing(1)
        self.distance = text_label('—', 'clusterValue', elide=True)
        self.distance.setAccessibleName('Расстояние до манёвра')
        values.addWidget(self.distance)
        self.maneuver = text_label('', 'clusterTitle', wrap=True)
        values.addWidget(self.maneuver)
        row.addLayout(values, 1)
        box.addLayout(row)
        self.road = text_label('', 'clusterSecondary', elide=True)
        self.road.setAccessibleName('Дорога')
        box.addWidget(self.road)
        layout.addWidget(nav)

        music, box = card('СЕЙЧАС ИГРАЕТ')
        row = QHBoxLayout()
        row.setSpacing(10)
        self.artwork = QLabel()
        self.artwork.setObjectName('clusterArtwork')
        self.artwork.setFixedSize(64, 64)
        self.artwork.setAlignment(Qt.AlignCenter)
        self.artwork.setAccessibleName('Обложка альбома')
        row.addWidget(self.artwork, 0, Qt.AlignVCenter)
        values = QVBoxLayout()
        values.setSpacing(4)
        self.song = text_label('—', 'clusterTitle', elide=True)
        self.song.setAccessibleName('Композиция')
        values.addWidget(self.song)
        self.artist = text_label('', 'clusterSecondary', elide=True)
        self.artist.setAccessibleName('Исполнитель')
        values.addWidget(self.artist)
        self.album = text_label('', 'muted', elide=True)
        self.album.setAccessibleName('Альбом')
        values.addWidget(self.album)
        row.addLayout(values, 1)
        box.addLayout(row)
        layout.addWidget(music)

        self.demo_button = QPushButton('Запустить демо HUD')
        self.demo_button.clicked.connect(start_demo)
        layout.addWidget(self.demo_button)
        self._rendered = None
        self._icon = None
        self._artwork = None
        self.refresh(None, demo=False)

    def open_hud(self):
        self.hud.showNormal()
        self.hud.raise_()

    def refresh(self, cluster, *, demo, android_auto=False):
        snapshot = cluster.snapshot() if cluster is not None else {}
        key = (cluster, snapshot.get('revision'), demo, android_auto)
        if key == self._rendered:
            return
        self._rendered = key
        self.source.setText('Android Auto' if android_auto else 'Демо' if demo else
                            'CarLife' if cluster is not None else 'Отключено')
        hint = ('Демонстрационный маршрут и музыка.' if demo else
                'Включите передачу подсказок в HSD.' if android_auto and cluster is None else
                ('Подключите телефон или запустите демо.' if cluster is None else ''))
        self.hint.setText(hint)
        self.hint.setVisible(bool(hint))
        self.demo_button.setVisible(cluster is None and not android_auto)
        self.source.setVisible(cluster is None)
        self.expand.setVisible(cluster is not None)
        if cluster is None:
            self.hud.close()
        subscriptions = snapshot.get('subscriptions', {})
        nav = snapshot.get('navigation') or {}
        music = snapshot.get('music') or {}
        turn = nav.get('turn_id')
        name = TURNS.get(turn, f'Манёвр {turn}')
        if turn == 10 and 1 <= (nav.get('exit') or 0) <= 99:
            name = f"Съезд № {nav['exit']} с круга"
        self.maneuver.setText(name if nav else waiting_text(subscriptions.get('navigation', {}), music=False))
        self.distance.setText(distance_text(nav.get('distance_m')))
        self.arrow.setVisible(bool(nav))
        self.distance.setVisible(bool(nav) and nav.get('distance_m') is not None)
        self.road.setText(nav.get('road') or '')
        self.road.setVisible(bool(self.road.text()))
        icon_key = (turn, nav.get('icon'), nav.get('uturn_right'), nav.get('exit'))
        if icon_key != self._icon:
            self._icon = icon_key
            picture = turn_pixmap(nav.get('icon')) or maneuver_icon(
                turn, uturn_right=nav.get('uturn_right'), exit_number=nav.get('exit'))
            if picture is not None:
                ratio = self.arrow.devicePixelRatioF()
                side = round(46 * ratio)
                icon = picture.scaled(side, side, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                icon.setDevicePixelRatio(ratio)
                self.arrow.setPixmap(icon)
            else:
                self.arrow.setText('?' if nav else '—')
        else:
            picture = self.hud.icon
        self.hud.set_guidance(picture, self.distance.text() if nav.get('distance_m') is not None else '')
        self.song.setText(music.get('title') or (waiting_text(subscriptions.get('music', {}), music=True)
                                                 if not music else 'Без названия'))
        self.artist.setText(music.get('artist') or '')
        self.album.setText(music.get('album') or '')
        self.artist.setVisible(bool(self.artist.text()))
        self.album.setVisible(bool(self.album.text()))
        artwork = music.get('artwork', b'')
        if artwork != self._artwork:
            self._artwork = artwork
            # A new track without art, an invalid image, STOP and disconnect
            # all clear the previous cover. Progress updates do not decode it.
            self.artwork.clear()
            picture = artwork_pixmap(artwork)
            if picture is not None:
                self.artwork.setPixmap(picture)
            self.artwork.setVisible(picture is not None)
