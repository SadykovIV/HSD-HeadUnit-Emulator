"""Apple handles the USB session and audio. HSD presents and controls one window."""
from pathlib import Path
import subprocess
import time

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QVBoxLayout, QWidget

from .carplay_view import CarPlayView
from .macos_carplay import CONTROL, SCREEN, WindowStream, permissions
from .desktop_widgets import button, label
from .usb_picker import mac_usb_records


APPLE_GUIDE = 'https://developer.apple.com/documentation/carplay/testing-your-app-in-carplay-simulator'
DEVICE_HUB = 'Contents/Applications/DeviceHub.app'
SIMULATOR = 'Contents/SharedFrameworks/DeviceKit.framework/PlugIns/CarPlaySimulator.devicekitplugin'


def find_simulator(roots=None):
    """Prefer Xcode with the CarPlay plugin over the standalone Additional Tools app."""
    roots = roots if roots is not None else (Path('/Applications'), Path.home() / 'Applications')
    for root in roots:
        for xcode in sorted(root.glob('Xcode*.app'), key=lambda p: p.name != 'Xcode.app'):
            if (xcode / DEVICE_HUB).is_dir() and (xcode / SIMULATOR).is_dir():
                return xcode / DEVICE_HUB
    for root in roots:
        for relative in ('CarPlay Simulator.app', 'Hardware/CarPlay Simulator.app'):
            if (root / relative).is_dir():
                return root / relative
    return None


def launch_simulator(app, background=False):
    requirement = 'anchor apple'
    if app.name == 'DeviceHub.app':
        requirement += ' and identifier "com.apple.dt.Devices"'
    try:
        subprocess.run(['/usr/bin/codesign', '--verify', '--strict', '-R=' + requirement, str(app)],
                       capture_output=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError('Не удалось проверить подпись Apple. Проверьте установку Xcode или Additional Tools.') from error
    try:
        command = ['/usr/bin/open'] + (['-g'] if background else []) + [str(app)]
        subprocess.run(command, capture_output=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f'Не удалось открыть {app.stem}. Запустите приложение из Finder.') from error


def iphone_count():
    entries = mac_usb_records()
    if entries is None:
        return None
    return sum(1 for entry in entries if isinstance(entry, dict) and entry.get('idVendor') == 0x05ac
               and 'iPhone' in (entry.get('USB Product Name'), entry.get('IORegistryEntryName')))


def iphone_status(count):
    if count is None:
        return 'Список USB недоступен. Проверьте подключение в приложении Apple.'
    if not count:
        return 'iPhone по USB не найден. Проверьте кабель и разблокируйте телефон.'
    return 'iPhone обнаружен по USB' if count == 1 else f'Найдено iPhone по USB · {count}'


def carplay_window(windows):
    """Automatic selection requires one unambiguous title within the verified process."""
    named = [number for number, title, _, _ in windows if 'carplay' in title.casefold()]
    return named[0] if len(named) == 1 else None


class CarPlayPage(QWidget):
    changed = Signal()
    failed = Signal(str)
    choose_phone = Signal()

    def __init__(self, executor):
        super().__init__()
        self.executor = executor
        self.app = self.pending = self.stream = None
        self.launched = False
        self.access = self.frames = 0
        self.phones = None
        self.stage = 'IDLE'
        self.windows = []
        self.position = None
        self.menu_attempted = False
        outer = QVBoxLayout(self)
        self.card = QWidget()
        self.card.setFixedWidth(620)
        outer.addWidget(self.card, 1, Qt.AlignCenter)
        layout = QVBoxLayout(self.card)
        layout.setSpacing(12)
        layout.addWidget(label('Проводной CarPlay', 'brand'))
        self.status = label('Проверяем USB…', 'notice', True)
        layout.addWidget(self.status)
        self.step = label('', wrap=True)
        layout.addWidget(self.step)
        self.access_text = label('', 'muted', True)
        layout.addWidget(self.access_text)
        actions = QHBoxLayout()
        self.screen = button('Запись экрана', lambda: self.check_access(SCREEN))
        self.control = button('Универсальный доступ', lambda: self.check_access(CONTROL))
        for widget in (self.screen, self.control):
            actions.addWidget(widget)
        actions.addStretch()
        actions.addWidget(button('Инструкция Apple', lambda: QDesktopServices.openUrl(QUrl(APPLE_GUIDE))))
        layout.addLayout(actions)
        self.choose = button('Выбрать iPhone в Device Hub', lambda: self.choose_phone.emit())
        layout.addWidget(self.choose, 0, Qt.AlignLeft)
        picker = QHBoxLayout()
        self.options = QComboBox()
        self.options.setAccessibleName('Окно приложения Apple')
        self.options.setMinimumContentsLength(12)
        self.options.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.attach = button('Показать в HSD', lambda: self.start(self.options.currentData()))
        picker.addWidget(self.options, 1)
        picker.addWidget(self.attach)
        layout.addLayout(picker)
        self.view = CarPlayView()
        self.view.pointer.connect(self.send_mouse)
        self.view.crop_changed.connect(self.update_crop)
        outer.addWidget(self.view, 1)
        self.tools = QWidget()
        controls = QHBoxLayout(self.tools)
        controls.setContentsMargins(2, 0, 0, 0)
        self.caption = label('', 'muted', True)
        controls.addWidget(self.caption, 1)
        self.trim = button('Выделить экран', lambda: self.view.select(not self.view.selecting))
        self.reset = button('Всё окно', self.view.reset_crop)
        controls.addWidget(self.trim)
        controls.addWidget(self.reset)
        outer.addWidget(self.tools)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.poll)
        self.capture_timer = QTimer(self)
        self.capture_timer.setTimerType(Qt.PreciseTimer)
        self.capture_timer.timeout.connect(self.capture)
        self.show_setup()

    def show_setup(self):
        self.tools.hide()
        self.view.hide()
        self.card.show()
        self.choose.hide()
        self.options.hide()
        self.attach.hide()

    def check_access(self, request=0):
        self.access = 0
        if not self.app:
            return
        try:
            self.access = permissions(request)
        except (AttributeError, OSError):
            self.access_text.setText('Модуль захвата окна не найден. Переустановите сборку HSD для Mac или выполните python3 macos/build_carplay.py при запуске из исходников.')
            return
        screen, control = self.access & SCREEN, self.access & CONTROL
        self.screen.setEnabled(not screen)
        self.control.setEnabled(not control)
        self.screen.setText('✓ Запись экрана' if screen else 'Запись экрана')
        self.control.setText('✓ Универсальный доступ' if control else 'Универсальный доступ')
        if screen and control:
            self.access_text.setText('Изображение и управление доступны. Звук воспроизводит приложение Apple.')
        else:
            self.access_text.setText('В «Системных настройках» → «Конфиденциальность и безопасность» разрешите HSD запись экрана для изображения и универсальный доступ для нажатий. Если macOS попросит, перезапустите HSD.')

    def configure(self):
        self.app = find_simulator()
        for widget in (self.screen, self.control, self.access_text):
            widget.setVisible(self.app is not None)
        if self.app is None:
            self.step.setText('Установите Xcode с CarPlay Simulator или поместите CarPlay Simulator.app из Additional Tools в «Программы». Затем нажмите «Проверить установку».')
            return 'Проверить установку'
        self.check_access()
        self.choose.setText('Выбрать iPhone в Device Hub' if self.app.name == 'DeviceHub.app' else 'Выбрать iPhone в симуляторе')
        self.step.setText('Подключите iPhone кабелем передачи данных, разблокируйте его и подтвердите доверие к Mac. Нажмите «Подключить», чтобы открыть CarPlay в HSD.')
        return 'Подключить'

    def showEvent(self, event):
        super().showEvent(event)
        self.poll()

    def hideEvent(self, event):
        self.timer.stop()
        self.view.release()
        super().hideEvent(event)

    def poll(self):
        if self.pending is None:
            self.pending = self.executor.submit(iphone_count)
        if self.pending.done():
            self.phones = self.pending.result()
            self.status.setText(iphone_status(self.phones))
            self.pending = None
            if self.stage != 'DISPLAYING':
                self.check_access()
            self.timer.start(2500)
        else:
            self.timer.start(150)

    def begin(self, stream):
        self.launched = True
        self.stream = stream
        self.stage = 'WAITING_WINDOW'
        self.frames = 0
        self.menu_attempted = False
        self.since = time.monotonic()
        self.step.setText('Ищем окно CarPlay. Если оно не появилось, выберите iPhone в Device Hub и откройте Device → CarPlay Simulator. HSD подхватит окно автоматически.'
                          if self.app.name == 'DeviceHub.app' else 'Выберите iPhone в CarPlay Simulator. HSD подхватит окно автоматически.')
        self.choose.show()
        self.capture_timer.start(450)
        self.changed.emit()

    def discover(self):
        windows = self.stream.windows()
        number = carplay_window(windows)
        if number is not None:
            self.start(number)
            return
        if windows != self.windows and not self.options.view().isVisible():
            previous = self.options.currentData()
            self.windows = windows
            self.options.clear()
            for number, title, width, height in windows:
                self.options.addItem(f'{title or "Окно без названия"}  ·  {width} × {height}', number)
            self.options.setCurrentIndex(max(0, self.options.findData(previous)))
            self.options.setVisible(bool(windows))
            self.attach.setVisible(bool(windows))
        if (not self.menu_attempted and self.app.name == 'DeviceHub.app' and self.access & CONTROL
                and self.phones == 1 and time.monotonic() - self.since > 2
                and not any('carplay' in title.casefold() for _, title, _, _ in windows)):
            self.menu_attempted = True
            self.stream.open_menu()
            self.since = time.monotonic()

    def start(self, number):
        if self.stage != 'WAITING_WINDOW' or not number or not self.stream.start(number):
            return
        self.stage = 'WAITING_FRAME'
        self.choose.hide()
        self.options.hide()
        self.attach.hide()
        self.step.setText('Ждём первый кадр. Оставьте окно CarPlay развёрнутым.')
        self.since = time.monotonic()
        self.capture_timer.start(16)
        self.changed.emit()

    def capture(self):
        try:
            image = self.stream.read()
            if self.stage == 'WAITING_WINDOW':
                self.discover()
                return
            if image is not None:
                self.frames += 1
                self.view.display(image)
                if self.frames == 1:
                    self.card.hide()
                    self.tools.show()
                    self.view.show()
                    self.stage = 'DISPLAYING'
                    self.update_crop()
                    self.window().raise_()
                    self.window().activateWindow()
                    self.changed.emit()
                    self.since = 0
            elif self.frames == 0 and time.monotonic() - self.since > 12:
                raise RuntimeError('Нет кадров. Разверните окно CarPlay и подключитесь повторно.')
            if self.frames and time.monotonic() - self.since >= 0.4:
                self.since = time.monotonic()
                frame = self.window().frameGeometry().adjusted(12, 12, -12, -12)
                placed = self.stream.place(frame)
                if placed < 0:
                    raise RuntimeError('Окно CarPlay закрыто. Подключитесь повторно.')
                if self.position is None:
                    self.view.trim_title(self.stream.title_fraction())
                if placed != self.position:
                    self.position = placed
                    self.update_crop()
        except RuntimeError as error:
            self.stop()
            self.failed.emit(str(error))

    def update_crop(self):
        if self.view.selecting:
            text = 'Обведите экран CarPlay мышью. Esc отменяет выделение.'
        elif not self.access & CONTROL:
            text = 'Только просмотр. Для нажатий разрешите HSD универсальный доступ и подключитесь повторно.'
        elif self.position == 0:
            text = 'Можно переместить окно Apple за HSD. Не сворачивайте его.'
        else:
            text = 'Чтобы скрыть панели Apple, выделите область экрана.'
        self.caption.setText(text)
        self.trim.setText('Отменить' if self.view.selecting else 'Выделить экран')
        self.reset.setVisible(self.view.crop.width() < 1 or self.view.crop.height() < 1)

    def send_mouse(self, phase, x, y):
        if self.stream and self.access & CONTROL and not self.stream.mouse(phase, x, y):
            self.access &= ~CONTROL
            self.update_crop()

    def stop(self):
        self.capture_timer.stop()
        self.view.release()
        if self.stream:
            self.stream.close()
            self.stream = None
        self.view.display(None)
        self.view.reset_crop()
        self.position = None
        self.windows = []
        self.options.clear()
        self.stage = 'IDLE'
        self.show_setup()
        self.changed.emit()
