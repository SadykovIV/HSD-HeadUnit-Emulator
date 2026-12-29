"""Cross-platform HeadUnit desktop application. Audio playback uses a dedicated Qt thread."""
import argparse
from functools import partial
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

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QImage, QKeySequence, QPalette, QPixmap
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QInputDialog,
    QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QScrollArea, QSlider, QSizePolicy,
    QSplitter, QTabBar, QStackedWidget, QVBoxLayout, QWidget,
)
from . import desktop_settings as settings
from .desktop_audio import DesktopAudioPlayer
from .desktop_metrics import audio_status, recent_fps
from .desktop_cluster import ClusterPage, ClusterVideoPanel
from .desktop_carplay import CarPlayPage, launch_simulator
from .macos_carplay import SCREEN, WindowStream
from . import __version__ as VERSION
from .desktop_session import DesktopConfig, create_client, list_usb_devices
from .modern import VERSIONS
from .projection_profiles import FAMILIES, MODES as MODES, PROFILES, aa_cluster_layout
from .usb_picker import UsbPicker
from .receiver_discovery import interfaces
from .wireless import discover_phones
from .desktop_demo import DemoPeer
from .desktop_video import VideoSurface
from .desktop_widgets import CheckBox, ChoiceBox, IconButton, NumberBox, button, label
from .desktop_theme import stylesheet
from .keyboard_input import HIDKeyboard as HIDKeyboard, qt_keyboard_command
from .touch import two_pointer_gesture
from .usb import USBIdentity
from .desktop_lifecycle import (AudioIngress, ConnectionAttemptFailed, owner_hint, usb_label,
                                start_session, stop_session)
from .windows_driver_setup import inspect_setup, apply_setup
from .frame_wake import FrameWake
from .macos_activity import UserInitiatedActivity

DESKTOP_PROFILE = 'honda-v2'


def _windows_driver_ui():
    return sys.platform == 'win32'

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
        self.usb_scanned = False
        self.usb_connect_cancel = None
        self.claim_waiting.connect(self.show_claim_wait)
        self.closing = False
        self.last_state = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='headunit-control')
        self.pending = []
        self.gesture_frames = []
        self.gesture_due = 0
        self.audio = DesktopAudioPlayer()
        self.pending_audio = None
        self.activity = UserInitiatedActivity('HSD HeadUnit projection session')
        self.setWindowTitle(f'HSD HeadUnit Emulator {VERSION}')
        available = self.screen().availableGeometry()
        self.setMinimumSize(920, 580)
        self.resize(min(1360, available.width()-48), min(900, available.height()-72))
        self.theme_variant = 'dark'
        icon_path = Path(__file__).parent / 'assets/carlife-icon.png'
        if icon_path.is_file(): self.setWindowIcon(QIcon(str(icon_path)))
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.build_header(layout, icon_path)
        self.build_navigation(layout)
        self.build_workspace(layout)
        self.build_footer(layout)
        self.setCentralWidget(root)
        self.connect_controls()

    def build_header(self, layout, icon_path):
        self.header = QWidget()
        self.header.setObjectName('header')
        head = QVBoxLayout(self.header)
        head.setContentsMargins(18, 10, 18, 10)
        head.setSpacing(10)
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
        self.unit_list.setMinimumWidth(152)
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
            self.family.addItem(title + (' · стенд' if value == 'carplay' and 'iphone' not in MODES[value] else ''), value)
        self.family.setAccessibleName('Протокол проекции')
        self.family.setToolTip('Протокол проекции телефона')
        bar.addWidget(self.family)
        self.transport = ChoiceBox()
        self.transport.setAccessibleName('Способ подключения')
        self.transport.setToolTip('Способ подключения')
        bar.addWidget(self.transport)
        self.usb_group = QWidget()
        usb_bar = QHBoxLayout(self.usb_group)
        usb_bar.setContentsMargins(0, 0, 0, 0)
        self.usb_picker = UsbPicker()
        self.usb_devices = ChoiceBox()
        self.usb_devices.setAccessibleName('USB-устройство')
        self.usb_devices.setMinimumWidth(130)
        self.usb_devices.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.usb_devices.activated.connect(self.usb_selection_activated)
        usb_bar.setSpacing(6)
        usb_bar.addWidget(self.usb_devices, 1)
        self.usb_filter = button('Все USB', self.show_usb_devices)
        self.usb_filter.setCheckable(True)
        self.usb_filter.setToolTip('Показать все USB-устройства, включая нераспознанные телефоны')
        usb_bar.addWidget(self.usb_filter)
        self.scan_button = IconButton('refresh', 'Обновить список USB', self.refresh_usb)
        usb_bar.addWidget(self.scan_button)
        bar.addWidget(self.usb_group, 1)
        self.tcp_group = QWidget()
        tcp_bar = QHBoxLayout(self.tcp_group)
        tcp_bar.setContentsMargins(0, 0, 0, 0)
        self.host = QLineEdit('127.0.0.1')
        self.host.setPlaceholderText('IP или имя хоста')
        self.host.setAccessibleName('Адрес телефона или сервера')
        self.port = NumberBox(1, 65535, PROFILES['carlife'].tcp_port)
        self.port.setFixedWidth(96)
        self.port.setAccessibleName('Порт сервера')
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
        local_layout.setSpacing(6)
        self.local_interface.setMinimumWidth(152)
        self.local_interface.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.listen_port = NumberBox(1, 65535, PROFILES['aa'].listen_port)
        self.listen_port.setFixedWidth(94)
        self.listen_port.setToolTip('Порт компьютера')
        self.listen_port.setAccessibleName('Порт компьютера')
        self.peer_ip = QLineEdit()
        self.peer_ip.setMaximumWidth(158)
        self.peer_ip.setAccessibleName('IPv4 отправителя')
        self.peer_ip.setPlaceholderText('IPv4 отправителя')
        local_layout.addWidget(self.local_interface, 1)
        local_layout.addWidget(self.listen_port)
        local_layout.addWidget(self.peer_ip)
        local_layout.addWidget(IconButton('refresh', 'Обновить сетевые интерфейсы', self.refresh_interfaces))
        bar.addWidget(self.local_group, 1)
        self.demo_header = label('Встроенное устройство · без USB', 'muted')
        bar.addWidget(self.demo_header, 1)
        self.iphone_header = label('CarPlay в окне HSD', 'muted')
        bar.addWidget(self.iphone_header, 1)
        self.connect_button = button('Подключить', self.connect_session, True)
        self.disconnect_button = button('Отключить', self.disconnect_session)
        for action in (self.connect_button, self.disconnect_button):
            action.setMinimumWidth(138)
            bar.addWidget(action)
        layout.addWidget(self.header)
        self.wifi_hint = label('Wi-Fi: подключите компьютер и телефон к одной сети или точке доступа телефона. '
            'В HeadSwap выберите Wi-Fi и нажмите «Подключить», затем найдите телефон здесь.', 'muted', wrap=True)
        self.wifi_hint.setContentsMargins(18, 6, 18, 6)
        layout.addWidget(self.wifi_hint)

    def build_navigation(self, layout):
        self.navigation = QWidget()
        navigation = QHBoxLayout(self.navigation)
        navigation.setContentsMargins(12, 6, 18, 6)
        navigation.setSpacing(8)
        self.tabs = QTabBar()
        self.tabs.setExpanding(False)
        self.tabs.setUsesScrollButtons(False)
        self.tabs.setDrawBase(False)
        self.tabs.addTab('Экран')
        navigation.addWidget(self.tabs)
        navigation.addStretch()
        self.driver_shortcut = button('Драйверы USB', self.show_windows_drivers)
        navigation.addWidget(self.driver_shortcut)
        self.sound_enabled = CheckBox('Звук')
        self.sound_enabled.setChecked(True)
        self.sound_enabled.setFixedWidth(64)
        navigation.addWidget(self.sound_enabled)
        self.header_volume = QSlider(Qt.Horizontal)
        self.header_volume.setRange(0, 100); self.header_volume.setValue(70)
        self.header_volume.setFixedWidth(74)
        self.header_volume.setAccessibleName('Громкость')
        navigation.addWidget(self.header_volume)
        self.header_volume_label = label('70%', 'muted')
        self.header_volume_label.setFixedWidth(38)
        navigation.addWidget(self.header_volume_label)
        layout.addWidget(self.navigation)
        self.error_label = label('', 'error', True)
        self.error_label.setTextFormat(Qt.PlainText)
        self.error_label.hide()
        layout.addWidget(self.error_label)

    def build_workspace(self, layout):
        self.body = QStackedWidget()
        self.splitter = QSplitter()
        self.splitter.setChildrenCollapsible(False)
        stage = QWidget()
        stage_layout = QVBoxLayout(stage)
        stage_layout.setContentsMargins(18, 6, 18, 10)
        stage_layout.setSpacing(10)
        self.video = VideoSurface(self)
        self.video.setObjectName('video')
        stage_layout.addWidget(self.video, 1)
        controls = QHBoxLayout()
        controls.setSpacing(6)
        self.stream_buttons = []
        for action, title in [('home', 'Домой'), ('back', 'Назад'), ('previous', 'Предыдущий трек'),
                              ('play', 'Воспроизвести'), ('stop', 'Остановить'), ('next', 'Следующий трек')]:
            control = IconButton(action, title, lambda checked=False, a=action: self.control(a))
            control.setProperty('hardKey', action)
            controls.addWidget(control)
            self.stream_buttons.append(control)
        controls.addStretch()
        self.pause_button = IconButton('pause', 'Пауза видео', self.toggle_pause)
        self.snapshot_button = IconButton('camera', 'Сохранить снимок', self.screenshot)
        self.fullscreen_button = IconButton('full', 'Полный экран', self.fullscreen)
        for action in (self.pause_button, self.snapshot_button, self.fullscreen_button):
            controls.addWidget(action)
        stage_layout.addLayout(controls)
        self.stats = label('Подключите устройство в верхней панели', 'muted')
        self.stats.setAlignment(Qt.AlignCenter)
        self.stats.setMinimumWidth(0)
        self.stats.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        stage_layout.addWidget(self.stats)
        self.splitter.addWidget(stage)
        self.inspector = QStackedWidget()
        self.inspector.setObjectName('inspector')
        self.inspector.setMinimumWidth(332)
        self.inspector.setMaximumWidth(420)
        self.splitter.addWidget(self.inspector)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([1000, 362])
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
        self.aa_certificate = label('', 'muted', True)
        self.aa_certificate.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.aa_certificate.hide()
        details.addWidget(self.aa_certificate)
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
        self.iphone_page = CarPlayPage(self.executor)
        self.iphone_page.changed.connect(self.iphone_changed)
        self.iphone_page.failed.connect(self.show_error)
        self.iphone_page.choose_phone.connect(self.choose_iphone)
        self.body.addWidget(self.iphone_page)
        self.diagnostics = diagnostics
        self.tabs.addTab('Диагностика')
        layout.addWidget(self.body, 1)

    def build_footer(self, layout):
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

    def connect_controls(self):
        self.frame_wake = FrameWake(self.refresh_frame, self)
        self.usb_scan_timer = QTimer(self)
        self.usb_scan_timer.setSingleShot(True)
        self.usb_scan_timer.timeout.connect(self.initial_usb_scan)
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
        self.endpoint_ports = {}
        self.last_modes = {}
        self.carlife_touch = None
        self.requested_address = None
        self.restoring_unit = False
        self.family_changed()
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
        self.usb_scan_timer.start(0)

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
        if self.transport.currentData() == 'iphone':
            self.body.setCurrentWidget(self.iphone_page)
            return
        self.body.setCurrentWidget(self.diagnostics if index == self.tabs.count() - 1 else self.splitter)
        self.inspector.setVisible(1 <= index <= self.inspector.count())
        if 1 <= index <= self.inspector.count():
            self.inspector.setCurrentIndex(index - 1)
        if index == self.hud_tab_index:
            self.refresh_cluster()

    def preview_demo(self):
        if self.client or self.busy or self.closing:
            return
        self.tabs.setCurrentIndex(0)
        self.start_cluster_demo()

    def start_cluster_demo(self):
        if self.closing or self.busy or self.client:
            return
        if self.transport.currentData() != 'demo':
            self.before_demo = self.unit_settings(), self.unit_list.currentData()
        self.family.setCurrentIndex(self.family.findData('carlife'))
        self.protocol_profile.setCurrentIndex(self.protocol_profile.findData(DESKTOP_PROFILE))
        self.transport.setCurrentIndex(self.transport.findData('demo'))
        self.connect_session()

    def refresh_cluster(self):
        cluster = getattr(self.client.session, 'cluster', None) if self.client else None
        aa = self.family.currentData() == 'aa'
        self.cluster.refresh(cluster, demo=self.demo is not None, android_auto=aa)
        self.cluster_video.refresh(getattr(cluster, 'video', None) if aa else None)
        self.cluster.demo_button.setEnabled(not self.busy and not self.client and not self.closing)

    def toggle_cluster_pause(self):
        if self.client and not self.busy and self.family.currentData() == 'aa':
            video = self.client.session.cluster.video
            self.invoke(lambda: self.client.set_cluster_paused(not video.paused), quiet=True)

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
        self.cluster_video = ClusterVideoPanel(self, self.toggle_cluster_pause)
        self.cluster_video.apply_mode.clicked.connect(self.reconnect_session)
        self.aa_cluster = self.cluster_video.mode
        layout.addWidget(self.cluster_video)
        self.cluster = ClusterPage(self.start_cluster_demo, self)
        layout.addWidget(self.cluster)
        self.hud_hint = label('Стрелки HUD доступны в CarLife и Android Auto. '
                              'Для карты на приборке выберите Android Auto.', 'notice', True)
        layout.addWidget(self.hud_hint)
        protocol_box = self.carlife_options = QGroupBox('Протокол CarLife')
        form = QFormLayout(protocol_box)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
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
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.width = NumberBox(160, 4096, 1280, 2)
        self.height = NumberBox(120, 4096, 720, 2)
        self.fps = NumberBox(1, 60, 30)
        self.dpi = NumberBox(80, 640, 160, 10)
        form.addRow('Ширина, px', self.width)
        form.addRow('Высота, px', self.height)
        form.addRow('Частота, fps', self.fps)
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
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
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
        self.touch_hint = label('', 'notice', True)
        layout.addWidget(self.touch_hint)
        self.keyboard_controls = QWidget()
        layout.addWidget(self.keyboard_controls)
        layout.addStretch()
        layout = QVBoxLayout(self.keyboard_controls)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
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
        session = self.menuBar().addMenu('Сессия')
        self.connect_action = session.addAction('Подключить', self.connect_session, QKeySequence('Ctrl+Return'))
        self.disconnect_action = session.addAction('Отключить', self.disconnect_session, QKeySequence('Ctrl+D'))
        self.demo_action = session.addAction('Демо без телефона', self.preview_demo)
        session.addSeparator()
        self.snapshot_action = session.addAction('Сохранить снимок', self.screenshot, QKeySequence('Ctrl+S'))
        session.addAction('Экспорт отчёта…', self.export_report)
        session.addSeparator()
        session.addAction('Завершить', self.close, QKeySequence.Quit)
        view = self.menuBar().addMenu('Вид')
        self.view_menu = view.menuAction()
        for index in range(self.tabs.count()):
            view.addAction(self.tabs.tabText(index), partial(self.tabs.setCurrentIndex, index))
        view.addSeparator()
        view.addAction('Полный экран', self.fullscreen, QKeySequence.StandardKey.FullScreen)

    def update_snapshot_action(self):
        ready = self.client is not None and self.video.image is not None and not self.busy
        self.snapshot_button.setEnabled(ready)
        self.snapshot_action.setEnabled(ready)

    def log_event(self, text):
        self.log.appendPlainText(f'{datetime.now().strftime("%H:%M:%S")}  {text}')

    def show_error(self, error):
        text = str(error)
        self.error_label.setText(text); self.error_label.show()
        self.log_event('Ошибка: ' + text)

    def show_claim_wait(self, attempt, owner):
        if attempt is self.usb_connect_cancel and not attempt.is_set():
            message = owner_hint(owner) + ' Ожидаю освобождения интерфейса…'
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
        previous = self.local_interface.currentData() or self.requested_address
        entries = sorted(interfaces(), key=lambda row: row[0].startswith('127.'))
        with QSignalBlocker(self.local_interface):
            self.local_interface.clear()
            for address, prefix, name in entries:
                if 1 <= prefix <= 32:
                    self.local_interface.addItem(f'{name} · {address}', address)
                    self.local_interface.setItemData(self.local_interface.count()-1, prefix, Qt.UserRole+1)
            self.select_interface(previous)

    def select_interface(self, address):
        self.requested_address = address
        if not address:
            return
        index = self.local_interface.findData(address)
        self.local_interface.setPlaceholderText(f'{address} · недоступен')
        self.local_interface.setCurrentIndex(index)

    def family_changed(self):
        family = self.family.currentData()
        profile = PROFILES[family]
        if self.last_endpoint:
            previous_family, previous_mode = self.last_endpoint
            self.last_modes[previous_family] = previous_mode
            if previous_family == 'carlife':
                self.carlife_touch = self.touch_profile.currentData()
        with QSignalBlocker(self.transport):
            self.transport.clear()
            for mode in profile.modes:
                self.transport.addItem(profile.mode_title(mode), mode)
            self.transport.setCurrentIndex(self.transport.findData(self.last_modes.get(family, profile.modes[0])))
        carlife = family == 'carlife'
        self.carlife_options.setVisible(carlife)
        self.cluster.setVisible(carlife or family == 'aa')
        self.cluster_video.setVisible(family == 'aa')
        self.hud_hint.setVisible(family not in ('carlife', 'aa'))
        self.refresh_cluster()
        self.keyboard_controls.setVisible(carlife)
        self.touch_hint.setVisible(not carlife)
        self.touch_hint.setText(f'{profile.title} · ' + ('один указатель.' if profile.contacts == 1 else
            'до двух касаний. Выберите профиль касаний в параметрах ГУ.') +
            ' Для текста используйте экранную клавиатуру телефона.')
        action3 = self.touch_profile.findData('action3-multi')
        self.touch_profile.model().item(action3).setEnabled(profile.contacts > 2)
        if carlife and self.carlife_touch:
            self.touch_profile.setCurrentIndex(self.touch_profile.findData(self.carlife_touch))
        elif not carlife and self.touch_profile.currentIndex() == action3:
            self.touch_profile.setCurrentIndex(self.touch_profile.findData('legacy-dual'))
        longest = max(self.transport.fontMetrics().horizontalAdvance(profile.mode_title(mode))
                      for mode in profile.modes)
        self.transport.setMinimumWidth(max(112, longest + 48))
        self.transport_changed()

    def transport_changed(self):
        if not hasattr(self, 'tcp_group'): return
        kind = self.transport.currentData()
        iphone = kind == 'iphone'
        if not iphone and self.iphone_page.stream:
            self.iphone_page.stop()
        self.demo_button.setVisible(not iphone)
        self.iphone_header.setVisible(iphone)
        self.quick_setup.setVisible(not iphone)
        self.navigation.setVisible(not iphone)
        self.view_menu.setVisible(not iphone)
        self.sound_summary.setVisible(not iphone)
        if iphone or self.body.currentWidget() is self.iphone_page:
            self.tab_changed(self.tabs.currentIndex())
            self.state.setText('●  Отключено')
        if kind == 'usb' and not self.usb_scanned:
            self.usb_scan_timer.start(0)
        self.usb_group.setVisible(kind == 'usb')
        self.tcp_group.setVisible(kind == 'tcp')
        family = self.family.currentData()
        profile = PROFILES[family]
        listen = profile.local_mode == kind
        self.aa_certificate.setVisible(family == 'aa' and bool(self.aa_certificate.text()))
        self.local_group.setVisible(listen)
        self.listen_port.setVisible(kind == 'listen')
        self.peer_ip.setVisible(profile.needs_peer and listen)
        self.display_form.setRowVisible(self.dpi, profile.dpi)
        single = profile.contacts == 1
        self.touch_label.setText('Касания · один указатель' if single else 'Профиль касаний')
        for widget in (self.touch_profile, self.gesture_hint, self.pinch_in, self.pinch_out):
            widget.setVisible(not single)
        self.touch_profile.setEnabled(not single and not self.client and not self.busy)
        self.reset_button.setVisible(family == 'carlife')
        self.fallback.setVisible(family == 'carlife')
        self.wifi_group.setVisible(kind == 'wifi' and family == 'carlife')
        if self.last_endpoint != (family, kind):
            if self.last_endpoint and self.last_endpoint[1] in ('tcp', 'listen'):
                previous = self.port if self.last_endpoint[1] == 'tcp' else self.listen_port
                self.endpoint_ports[self.last_endpoint] = previous.value()
            if kind == 'listen':
                self.listen_port.setValue(self.endpoint_ports.get((family, kind), profile.listen_port))
            if kind == 'tcp':
                self.port.setValue(self.endpoint_ports.get((family, kind), profile.tcp_port))
            self.last_endpoint = (family, kind)
        if iphone:
            hint = 'Проводное подключение через CarPlay Simulator. HSD на iPhone не требуется.'
        elif kind == 'usb':
            hint = f'Откройте {FAMILIES[family]} в HSD. Выберите телефон и разрешите доступ к USB-аксессуару.'
        elif kind == 'demo':
            hint = 'Проверьте размер экрана, управление и стрелки HUD без телефона. Тестовый тон включается в параметрах ГУ.'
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
                'carplay': 'Стенд AirPlay после iAP2. Укажите адрес компьютера и IP отправителя. Для iPhone по USB нужен CarPlay Simulator на Mac.'
            }[family]
        self.wifi_hint.setText(hint)
        self.update_usb_hint()
        self.error_label.hide()
        self.wifi_hint.setVisible(not self.client and not iphone)
        title = 'Запустить демо' if kind == 'demo' else 'Ждать HSD' if kind == 'listen' else 'Подключить'
        if iphone:
            self.iphone_page.launched = False
            title = self.iphone_page.configure()
        elif profile.needs_peer:
            title = 'Ждать AirPlay'
        self.connect_button.setText(title)
        self.connect_action.setText(self.connect_button.text())
        self.audio_hint.setText('В CarbitLink HSD передаёт только изображение. Используйте динамик телефона или Bluetooth.'
            if not profile.projection_audio else 'Для проверки звука включите тестовый тон в параметрах ГУ.'
            if kind == 'demo' else 'Выберите в HSD вывод звука через проекцию и запустите музыку на телефоне.')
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
            return ('Выберите телефон в верхней панели' if self.usb_devices.count() else
                    'Подключите телефон и обновите список USB')
        return 'Настройте ГУ и нажмите «' + self.connect_button.text() + '»'

    def update_preview(self):
        dims = (self.width.value(), self.height.value())
        index = next((i for i in range(self.presets.count())
                      if self.presets.itemData(i) == dims), self.presets.count()-1)
        with QSignalBlocker(self.presets):
            self.presets.setCurrentIndex(index)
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
            dpi = f'   ·   {self.dpi.value()} DPI' if PROFILES[family].dpi else ''
            touch = 'Один указатель' if PROFILES[family].contacts == 1 else self.touch_profile.currentText()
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
            item = dict(item, serial_sha256='')
            self.usb_devices.setItemData(index, item)
        self.usb_picker.selected = item
        self.update_usb_hint()

    def initial_usb_scan(self):
        if not self.usb_scanned and self.transport.currentData() != 'iphone':
            self.refresh_usb()

    def refresh_usb(self):
        if self.busy or self.client or self.closing:
            return
        self.usb_scanned = True

        def done(devices):
            self.usb_picker.rows = devices
            self.show_usb_devices()
            ready = sum(bool(d.get("desktop_supported")) for d in devices)
            self.log_event(f'USB: устройств {len(devices)}, готовых AOA: {ready}')

        self.submit(list_usb_devices, done)

    def show_usb_devices(self):
        show_all = self.usb_filter.isChecked()
        choices, index, hint = self.usb_picker.choices(self.usb_devices.currentData(), show_all)
        count = len(self.usb_picker.rows)
        self.usb_devices.setAccessibleDescription('Показаны все USB-устройства.' if show_all else 'Показаны только телефоны.')
        self.usb_filter.setText('Только телефоны' if show_all else f'Все USB ({count})')
        self.usb_filter.setToolTip('Скрыть прочие USB-устройства' if show_all else
            'Показать все USB-устройства, включая нераспознанные телефоны')
        with QSignalBlocker(self.usb_devices):
            self.usb_devices.clear()
            self.usb_devices.empty_text = hint
            for title, detail, identity in choices:
                self.usb_devices.addItem(title, identity)
                self.usb_devices.setItemData(self.usb_devices.count()-1, detail, Qt.ToolTipRole)
            self.usb_devices.setCurrentIndex(index)
        self.update_usb_hint()
        self.video.update()

    def update_usb_hint(self):
        if self.transport.currentData() != 'usb':
            return
        self.usb_devices.setToolTip(self.usb_devices.currentData(Qt.ToolTipRole) or self.usb_devices.empty_text)
        device = self.usb_devices.currentData() or {}
        if device.get('vid') == 0x05ac:
            hint = 'Устройства Apple не поддерживают Android AOA. Для iPhone выберите CarPlay → iPhone · USB на Mac.'
        elif device.get('vid') == 0x18d1 and device.get('pid') in (0x2d00, 0x2d01):
            hint = 'Телефон уже в режиме аксессуара. При смене протокола переподключите кабель и обновите список USB.'
        elif self.usb_filter.isChecked():
            hint = 'Показаны все USB-устройства. Выберите телефон. Подключение может переключить его в режим аксессуара.'
        elif self.usb_devices.count() and not self.usb_devices.currentData():
            hint = 'Выберите телефон из списка. Проверьте номер порта перед подключением.'
        elif not self.usb_devices.currentData():
            hint = 'Подключите телефон и обновите список. Если телефон не появился, нажмите «Все USB».'
        else:
            hint = f'Откройте {self.family.currentText()} в HSD и нажмите «Подключить». Если Android запросит доступ к USB, разрешите его.'
        self.wifi_hint.setText(hint)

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
        previous = self.output_device.currentData() if self.output_device.count() else self.saved_output
        self.output_device.blockSignals(True)
        self.output_device.clear()
        self.output_device.addItem('Системный выход', None)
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
            raise ValueError('Выберите телефон и обновите список USB. Если его нет в списке, нажмите «Все USB».')
        if self.width.value() % 2 or self.height.value() % 2:
            raise ValueError('Для H.264 выберите чётные ширину и высоту.')
        family = self.family.currentData()
        profile = PROFILES[family]
        listen = profile.local_mode == kind
        if listen and not self.local_interface.currentData():
            raise ValueError('Выберите сетевой интерфейс компьютера')
        cluster_mode = self.cluster_video.selected_mode() if family == 'aa' else 'off'
        aa_cluster_layout(cluster_mode)
        return DesktopConfig(transport='tcp' if kind == 'demo' else kind,
            profile=self.protocol_profile.currentData() if family == 'carlife' else family, oem_channel=self.oem_channel.text().strip(),
            cuid=self.cuid.text().strip(), night_mode=self.theme_variant == 'dark',
            require_encryption=self.require_encryption.isChecked(), registration_file=self.registration_file.text().strip(),
            host=self.local_interface.currentData() if listen else self.wifi_host.currentText().strip() if kind == 'wifi' else self.host.text().strip(),
            prefix_length=self.local_interface.currentData(Qt.UserRole+1) if listen else 24,
            port=self.listen_port.value() if kind == 'listen' else 7240 if kind == 'wifi' else self.port.value(),
            peer_ip=self.peer_ip.text().strip() if profile.needs_peer else None,
            identity_dir=self.data_dir / 'identity', dpi=self.dpi.value(),
            aa_cluster=cluster_mode,
            unit_name=self.unit_name.text().strip() or 'HSD HeadUnit',
            usb_identity=USBIdentity(**{**ident,'ports':tuple(ident['ports'])}) if kind == 'usb' else None,
            width=self.width.value(),height=self.height.value(),fps=self.fps.value(),
            touch_profile='legacy-single' if profile.contacts == 1 else self.touch_profile.currentData(),
            audio_capture=family == 'carlife' and self.capture.isChecked(),
            allow_mode_fallback=self.fallback.isChecked(),aoa_start=kind == 'usb')

    def iphone_changed(self):
        if self.closing:
            return
        page = self.iphone_page
        if self.transport.currentData() == 'iphone':
            status = {'IDLE': 'Отключено', 'WAITING_WINDOW': 'Ожидание окна CarPlay',
                      'WAITING_FRAME': 'Ожидание изображения', 'DISPLAYING': 'Окно CarPlay в HSD'}
            self.state.setText('●  ' + status[page.stage])
            if page.stage == 'IDLE':
                self.connect_button.setText(page.configure())
        self.refresh_buttons()

    def choose_iphone(self):
        if self.busy or self.closing or self.iphone_page.stage != 'WAITING_WINDOW':
            return
        self.submit(partial(launch_simulator, self.iphone_page.app),
                    lambda _: self.close() if self.closing else None)

    def connect_session(self):
        if self.busy or self.client or self.closing: return
        if self.transport.currentData() == 'iphone':
            if self.iphone_page.stream:
                return
            self.error_label.hide()
            old = self.iphone_page.app
            title = self.iphone_page.configure()
            self.connect_button.setText(title)
            self.connect_action.setText(title)
            app = self.iphone_page.app
            self.state.setText('●  Отключено')
            self.iphone_page.launched = False
            self.iphone_page.frames = 0
            if app is None:
                self.show_error('CarPlay Simulator не найден. Проверьте установку приложений Apple.')
            elif old != app:
                return
            elif not self.iphone_page.access & SCREEN:
                self.show_error('Для показа CarPlay в HSD разрешите запись экрана и повторите подключение.')
            else:
                def opened(_):
                    if self.closing:
                        self.close()
                    elif self.transport.currentData() == 'iphone':
                        self.iphone_page.begin(WindowStream(app))
                        self.log_event(f'Ожидание окна CarPlay · {app.stem}')
                self.state.setText('●  Запуск CarPlay')
                self.submit(partial(launch_simulator, app, background=True), opened)
            return
        if not self.valid_cluster_mode():
            return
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
            self.pending_audio = None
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
        work = partial(start_session, config, attempt=attempt, started=started, output=output,
                       configuration_error=configuration_error, ingress=ingress, tone=tone,
                       hid_enabled=hid_enabled, cancel=cancel, on_claim_wait=partial(self.claim_waiting.emit, cancel),
                       notify_frame=self.frame_wake.notify, activity=self.activity,
                       create_client=create_client, make_demo=DemoPeer)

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
                    self.usb_picker.connected(self.usb_devices.currentData(), identity)
                    self.usb_devices.setItemData(self.usb_devices.currentIndex(), identity)
                    self.show_usb_devices()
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
            self.restore_before_demo()
            if isinstance(error, ConnectionAttemptFailed):
                report = self.last_report = error.report
                self.history.append({'session_id':report['session_id'], 'error':report['error'], 'demo':report['demo']})
                detail = report['connection_failure']
                self.log_event(f"Попытка {report['attempt_id']} • этап: {detail['stage']} • {report['elapsed_ms']:.0f} мс")
                if kind == 'usb':
                    self.log_event(f"USB: выбрано {usb_label(detail['selected_identity'])}; попытка: {usb_label(detail['attempted_identity'])}")
                    selection = detail.get('windows_selection')
                    if selection and selection.get('target'):
                        self.log_event(f"Поиск интерфейса 0: {usb_label(selection['target'])}; результат: {detail.get('selection_reason')}")
                    if detail.get('observed_identity'):
                        self.log_event(f"Теперь на порту: {usb_label(detail['observed_identity'])}")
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
        if self.iphone_page.stream:
            self.iphone_page.stop()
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
        if self.ingress:
            self.ingress.close()
        self.pending_audio = None
        self.sound_summary.clear()
        playback = self.audio.snapshot()
        self.audio.reset()
        self.state.setText('●  Отключение…')
        work = partial(stop_session, client, peer, keyboard, playback, self.activity, self.frame_wake)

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
            self.ingress = None
            self.video.clear()
            self.state.setText('●  Отключено')
            if peer and not after:
                self.restore_before_demo()
            self.update_preview()
            self.log_event(f'Отключено. Кадров: {report["decoded_frames"]}.')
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
            elif not peer and self.transport.currentData() == 'usb' and not self.closing:
                self.refresh_usb()
            elif self.closing: self.close()
        self.submit(work,done)

    def reconnect_session(self):
        if self.busy: return
        if not self.valid_cluster_mode():
            return
        if self.client: self.disconnect_session(after=self.connect_session)
        else: self.connect_session()

    def valid_cluster_mode(self):
        if self.family.currentData() == 'aa' and not self.cluster_video.size_error.isHidden():
            self.tabs.setCurrentIndex(self.hud_tab_index)
            self.inspector.currentWidget().ensureWidgetVisible(self.cluster_video.size_error)
            return False
        return True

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
        if self.transport.currentData() == 'iphone':
            app = self.iphone_page.app
            result = dict(profile='carplay', transport='iphone', backend='APPLE_WINDOW',
                          state=self.iphone_page.stage, tool=app.stem if app else None,
                          window_frames=self.iphone_page.frames,
                          launched=self.iphone_page.launched, error=self.error_label.text() if not self.error_label.isHidden() else None)
        elif self.client:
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
        apple = self.iphone_page.stream is not None
        streaming = connected and self.client.session.state == 'STREAMING' and not self.busy
        self.connect_button.setVisible(not apple and not connected and not self.usb_connect_cancel)
        self.wifi_hint.setVisible(not connected and self.transport.currentData() != 'iphone')
        self.disconnect_button.setVisible(apple or connected or bool(self.usb_connect_cancel))
        self.demo_button.setEnabled(not connected and not self.busy)
        self.unit_list.setEnabled(not apple and not connected and not self.busy)
        self.apply_button.setVisible(connected)
        self.connect_button.setEnabled(not apple and not connected and not self.busy)
        cancel = self.usb_connect_cancel
        self.disconnect_button.setText('Остановить показ' if apple and self.iphone_page.frames else
                                       'Отменить' if cancel or apple else 'Отключить')
        self.disconnect_button.setEnabled(((apple or connected) and not self.busy) or bool(cancel and not cancel.is_set()))
        # Android Auto has its own apply action next to the pending map resolution.
        self.reconnect_button.setVisible(connected and self.family.currentData() != 'aa')
        self.reconnect_button.setEnabled(not self.busy)
        self.aa_cluster.setEnabled(not self.busy)
        self.cluster_video.dimensions.setEnabled(not self.busy)
        self.cluster_video.apply_mode.setEnabled(not self.busy)
        self.apply_button.setEnabled(not self.busy)
        self.scan_button.setEnabled(not connected and not self.busy)
        self.usb_filter.setEnabled(not connected and not self.busy)
        if hasattr(self, 'driver_button'):
            self.driver_button.setEnabled(not connected and not self.busy and not self.closing)
        for widget in (self.family, self.local_group, self.transport, self.usb_devices, self.host, self.port, self.wifi_host,
                       self.wifi_scan, self.touch_profile, self.hid_enabled, self.protocol_profile,
                       self.oem_channel, self.cuid, self.require_encryption, self.registration_file.parentWidget()):
            widget.setEnabled(not connected and not self.busy)
        if self.family.currentData() != 'carlife':
            self.hid_enabled.setEnabled(False)
        if PROFILES[self.family.currentData()].contacts == 1:
            self.touch_profile.setEnabled(False)
        self.reset_button.setEnabled(bool(streaming and hasattr(self.client, 'reset')))
        self.pause_button.setEnabled(bool(connected and hasattr(self.client, 'pause') and not self.busy and self.client.session.state in ('STREAMING','PAUSED')))
        if connected and self.client.session.state == 'PAUSED':
            self.pause_button.set_symbol('play', 'Продолжить видео')
        else:
            self.pause_button.set_symbol('pause', 'Пауза видео')
        self.update_snapshot_action()
        self.connect_action.setText(self.connect_button.text())
        self.connect_action.setEnabled(self.connect_button.isEnabled() and not connected and not self.closing)
        self.disconnect_action.setText(self.disconnect_button.text())
        self.disconnect_action.setEnabled(self.disconnect_button.isEnabled())
        self.demo_action.setEnabled(self.demo_button.isEnabled())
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
                if not self.snapshot_button.isEnabled():
                    self.update_snapshot_action()
                self.video.update()
            if self.video.generation != client.decoder_generation and self.video.image is not None:
                self.video.clear()
                self.update_snapshot_action()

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
                        self.state.setText('●  Ошибка запуска' if self.transport.currentData() == 'iphone' else '●  Ошибка подключения')
                    if on_error: on_error(error)
                    if self.closing and not self.client: self.close()
                self.refresh_buttons()
        client = self.client
        if client and not self.busy:
            state = client.session.state
            if state != self.last_state:
                fingerprint = getattr(client, 'receiver_fingerprint', None)
                if fingerprint:
                    self.aa_certificate.setText('Сертификат ГУ · SHA-256\n' + fingerprint)
                    self.aa_certificate.show()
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
                    self.notice.setText(('ДЕМО • ' if self.demo else FAMILIES[self.family.currentData()] + ' • ') +
                        f'запрос {requested["width"]} × {requested["height"]} / {requested["fps"]} fps → '
                        f'MD {client.session.width} × {client.session.height} / {client.session.fps} fps • мышь управляет экраном')
                    if (requested['width'],requested['height'],requested['fps']) != (client.session.width,client.session.height,client.session.fps):
                        self.log_event(f'MD предложил {client.session.width}×{client.session.height} / {client.session.fps} fps; принят fallback.')
                self.refresh_buttons()
            if client.halt.is_set() and not client.stopped:
                self.disconnect_session()
                return
            self.start_keyboard_when_ready()
            self.refresh_frame()
            if self.cluster_video.isVisible() or self.cluster_video.separate.isVisible():
                self.cluster_video.refresh_frame(getattr(getattr(client.session, 'cluster', None), 'video', None))
            if self.gesture_frames and time.monotonic() >= self.gesture_due:
                f = self.gesture_frames.pop(0)
                if not self.invoke(lambda: client.send_touch_frame(f),quiet=True): self.gesture_frames.clear()
                self.gesture_due = time.monotonic()+.04
        self.refresh_metrics(client)
        if self.closing and not self.busy and not self.client:
            self.close()

    def refresh_metrics(self, client):
        if self.pending_audio is not None and self.pending_audio.done():
            future, self.pending_audio = self.pending_audio, None
            try:
                status, summary = audio_status(future.result(), self.family.currentData(),
                                               client.session.state if client else None, bool(self.demo))
                self.audio_status.setText(status)
                self.sound_summary.setText(summary)
            except Exception as error:
                self.audio_status.setText(str(error))
        now = time.monotonic()
        if now - self.metrics_time < .5:
            return
        self.metrics_time = now
        if self.tabs.currentIndex() == self.hud_tab_index or self.cluster.hud.isVisible():
            self.refresh_cluster()
        self.update_keyboard_status()
        if self.pending_audio is None and (client or self.audio_status.isVisible()):
            self.pending_audio = self.audio.request_snapshot()
        if client:
            fps = recent_fps(list(client.frame_times), now)
            self.stats.setText(f'{client.session.width} × {client.session.height}   ·   {fps:.1f} кадр/с   ·   '
                               f'Кадров {client.decoded_frames}   ·   Ввод {client.input_packets}')

    def load_settings(self):
        saved, self.units = settings.load(self.data_dir / 'settings.json')
        self.saved_output = saved.get('output_device')
        if saved:
            self.apply_settings(saved)
        self.list_units(saved.get('current_unit'))

    def apply_settings(self, saved):
        self.restoring_unit = True
        try:
            for field, attr in [('family', 'family'), ('profile', 'protocol_profile'),
                                *[(k, k) for k in (*settings.CHOICES, 'theme', 'keyboard_layout')]]:
                if field in saved:
                    combo = getattr(self, attr)
                    index = combo.findData(saved[field])
                    if index >= 0:
                        combo.setCurrentIndex(index)
            if 'aa_cluster' in saved:
                self.cluster_video.set_mode(saved['aa_cluster'])
            if (PROFILES[self.family.currentData()].local_mode == self.transport.currentData()
                    or self.transport.currentData() == 'iphone'):
                self.select_interface(saved.get('local_address'))
            for field in (*settings.NUMBERS, 'volume'):
                if field in saved:
                    getattr(self, field).setValue(saved[field])
            if self.transport.currentData() == 'iphone' and 'listen_port' in saved:
                self.endpoint_ports[('carplay', 'listen')] = self.listen_port.value()
            for field in settings.TEXT:
                if field in saved:
                    getattr(self, field).setText(saved[field])
            if 'wifi_host' in saved:
                self.wifi_host.setEditText(saved['wifi_host'])
            for field in (*settings.SWITCHES, 'muted'):
                if field in saved:
                    getattr(self, field).setChecked(saved[field])
        finally:
            self.restoring_unit = False
        self.update_preview()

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
            if self.restoring_unit:
                return
            self.unit_list.setCurrentIndex(0)
            self.remove_unit.setEnabled(False)
            self.update_preview()

        for key in ('family', 'local_interface', 'protocol_profile', *settings.CHOICES):
            getattr(self, key).currentIndexChanged.connect(changed)
        self.cluster_video.resolution_changed.connect(changed)
        for key in settings.NUMBERS:
            getattr(self, key).valueChanged.connect(changed)
        for key in settings.TEXT:
            getattr(self, key).textChanged.connect(changed)
        for key in settings.SWITCHES:
            getattr(self, key).toggled.connect(changed)
        self.wifi_host.currentTextChanged.connect(changed)
        self.usb_devices.currentIndexChanged.connect(self.update_usb_hint)
        self.usb_devices.currentIndexChanged.connect(lambda _: self.video.update())

    def save_unit(self):
        if not self.valid_cluster_mode():
            return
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
        saved = dict(family=self.family.currentData(), profile=self.protocol_profile.currentData(),
                     aa_cluster=self.cluster_video.last_valid_mode,
                     local_address=self.local_interface.currentData() or self.requested_address, wifi_host=self.wifi_host.currentText().strip(),
                     settings_version=settings.VERSION)
        for key in settings.CHOICES:
            saved[key] = getattr(self, key).currentData()
        for key in settings.NUMBERS:
            saved[key] = getattr(self, key).value()
        if saved['transport'] == 'iphone':
            # The hidden port control may still belong to Android Auto or ICCOA.
            saved['listen_port'] = self.endpoint_ports.get(('carplay', 'listen'), PROFILES['carplay'].listen_port)
        for key in settings.TEXT:
            saved[key] = getattr(self, key).text()
        for key in settings.SWITCHES:
            saved[key] = getattr(self, key).isChecked()
        return saved

    def save_settings(self):
        unit, selection = self.before_demo or (self.unit_settings(), self.unit_list.currentData())
        saved = dict(unit, theme=self.theme.currentData(), keyboard_layout=self.keyboard_layout.currentData(),
                     volume=self.volume.value(), muted=self.muted.isChecked(), output_device=self.output_device.currentData(),
                     units=self.units, current_unit=selection)
        settings.save(self.data_dir / 'settings.json', saved)

    def restore_before_demo(self):
        if self.before_demo:
            unit, name = self.before_demo
            self.before_demo = None
            self.apply_settings(unit)
            self.list_units(name)

    def closeEvent(self, event):
        self.closing = True
        self.iphone_page.timer.stop()
        if self.iphone_page.stream:
            self.iphone_page.stop()
        self.usb_scan_timer.stop()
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
    parser.add_argument('--iphone-usb', action='store_true', help='Display the Apple CarPlay window inside HSD on macOS')
    parser.add_argument('--wifi',metavar='PHONE_IP',help='connect native CarLife over six Wi-Fi TCP channels')
    parser.add_argument('--aoa-start',action='store_true',help='compatibility option; AOA is always enabled for the selected --usb device')
    parser.add_argument('--protocol', choices=FAMILIES, help='Projection protocol family')
    parser.add_argument('--aa-cluster', metavar='WIDTHxHEIGHT|off',
                        help='Android Auto instrument display in pixels, e.g. 1024x600')
    parser.add_argument('--listen', metavar='LOCAL_IPV4', help='Listen on this local IPv4 interface')
    parser.add_argument('--listen-port', type=int, help='TCP port for --listen with AA, ICCOA or CarPlay')
    parser.add_argument('--peer-ip', metavar='IPV4', help='Allowed CarPlay AirPlay sender for --listen')
    parser.add_argument('--profile',choices=(DESKTOP_PROFILE, *VERSIONS), help='CarLife HU protocol profile')
    parser.add_argument('--width',type=int)
    parser.add_argument('--height',type=int)
    parser.add_argument('--fps',type=int)
    parser.add_argument('--smoke-test',type=float,metavar='SECONDS')
    arguments = parser.parse_args(argv)
    if arguments.demo_tone and not arguments.demo:
        parser.error('--demo-tone requires --demo')
    if sum(bool(value) for value in (arguments.demo, arguments.usb, arguments.wifi, arguments.listen, arguments.iphone_usb)) > 1:
        parser.error('--demo, --usb, --wifi, --listen and --iphone-usb are mutually exclusive')
    if arguments.iphone_usb:
        if arguments.protocol not in (None, 'carplay') or 'iphone' not in MODES['carplay']:
            parser.error('--iphone-usb requires CarPlay on macOS')
        arguments.protocol = 'carplay'
    if arguments.protocol == 'carplay' and arguments.usb:
        parser.error('CarPlay on macOS uses --iphone-usb. --usb selects an Android AOA port.')
    if arguments.peer_ip and (arguments.protocol != 'carplay' or not arguments.listen):
        parser.error('--peer-ip requires --protocol carplay --listen LOCAL_IPV4')
    if arguments.aoa_start and not arguments.usb:
        parser.error('--aoa-start requires an explicit --usb port')
    if arguments.aa_cluster is not None:
        if arguments.protocol != 'aa':
            parser.error('--aa-cluster requires --protocol aa')
        try:
            aa_cluster_layout(arguments.aa_cluster)
        except ValueError as exc:
            parser.error(str(exc))
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName('HSD HeadUnit Emulator')
    app.setOrganizationName('CarLife Lab')
    window = HeadUnitWindow(arguments.data_dir)
    window.demo_tone.setChecked(arguments.demo_tone)
    if arguments.protocol:
        window.family.setCurrentIndex(window.family.findData(arguments.protocol))
    elif arguments.demo or arguments.wifi or arguments.profile or arguments.usb:
        window.family.setCurrentIndex(window.family.findData('carlife'))
    profile = PROFILES[window.family.currentData()]
    if arguments.listen and profile.needs_peer and not arguments.peer_ip:
        parser.error('CarPlay --listen requires --peer-ip IPV4')
    if arguments.listen and not profile.local_mode:
        parser.error('--listen needs a receiver with a local network interface')
    if arguments.listen_port is not None and (not arguments.listen or profile.local_mode != 'listen'
                                              or not 1 <= arguments.listen_port <= 65535):
        parser.error('--listen-port requires --listen with a TCP receiver and a port from 1 to 65535')
    if arguments.profile and window.family.currentData() != 'carlife':
        parser.error('--profile selects a CarLife version')
    if arguments.profile:
        window.protocol_profile.setCurrentIndex(window.protocol_profile.findData(arguments.profile))
    if arguments.aa_cluster:
        window.cluster_video.set_mode(arguments.aa_cluster)
        window.tabs.setCurrentIndex(window.hud_tab_index)
    for name in ('width','height','fps'):
        value = getattr(arguments,name)
        if value is not None:
            widget = getattr(window,name)
            if not widget.minimum() <= value <= widget.maximum():
                parser.error(f'--{name} outside {widget.minimum()}..{widget.maximum()}')
            widget.setValue(value)
    window.show()
    if arguments.demo or arguments.usb or arguments.wifi or arguments.listen or arguments.iphone_usb:
        kind = 'demo' if arguments.demo else 'wifi' if arguments.wifi else 'iphone' if arguments.iphone_usb else 'usb'
        if arguments.peer_ip:
            window.peer_ip.setText(arguments.peer_ip)
        if arguments.listen:
            kind = profile.local_mode
            pos = window.local_interface.findData(arguments.listen)
            if pos < 0:
                parser.error('--listen requires a local IPv4 interface')
            window.local_interface.setCurrentIndex(pos)
        if window.transport.findData(kind) < 0 or arguments.wifi and window.family.currentData() != 'carlife':
            parser.error('This transport is unavailable for the selected protocol')
        window.transport.setCurrentIndex(window.transport.findData(kind))
        if arguments.listen_port is not None:
            window.listen_port.setValue(arguments.listen_port)
        if arguments.wifi:
            window.wifi_host.setEditText(arguments.wifi)
        def connect_when_ready():
            if window.busy: QTimer.singleShot(100,connect_when_ready)
            else:
                if arguments.usb:
                    window.usb_filter.setChecked(True)
                    window.show_usb_devices()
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
        if arguments.iphone_usb and (not report.get('window_frames') or report.get('error')):
            return 1
        if (arguments.demo or arguments.usb or arguments.wifi or arguments.listen) and (report.get('decoded_frames',0)==0 or report.get('error') or report.get('demo_error') or report.get('desktop_cleanup_errors')):
            return 1
    return result


if __name__ == '__main__':
    raise SystemExit(main())
