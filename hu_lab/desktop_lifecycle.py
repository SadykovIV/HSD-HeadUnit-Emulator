"""Session workers operate on immutable connection inputs, never on Qt widgets."""
from dataclasses import replace
from datetime import datetime, timezone
import json
import threading
import time

from .keyboard_input import HIDKeyboard
from .projection_profiles import FAMILIES
from .usb import USBError


def usb_label(identity):
    if not identity:
        return 'не определено'
    ports = '.'.join(map(str, identity['ports']))
    return f"{identity['vid']:04x}:{identity['pid']:04x} (порт {identity['bus']}:{ports}, адрес {identity['address']})"


def owner_hint(owner):
    if owner == 'HSD HeadUnit Emulator':
        return 'Порт USB занят другим сеансом HSD HeadUnit Emulator. Нажмите «Отключить» в его окне.'
    if owner.rsplit(', ', 1)[-1] == 'livi-helperd':
        return 'Интерфейс CarLife занят LIVI (livi-helperd). Завершите LIVI через ⌘Q.'
    return f'Интерфейс CarLife занят: {owner}. Освободите USB-подключение в этом приложении.'


class ConnectionAttemptFailed(Exception):
    """Carry the failed attempt's own report from the connection worker to Qt."""
    def __init__(self, report):
        self.report = report
        detail = report['connection_failure']
        stage = detail['stage']
        message = report['error']
        protocol = FAMILIES.get(report.get('profile'), 'CarLife')
        issue = detail.get('selection_reason')
        if detail.get('claim_owner'):
            message = owner_hint(detail['claim_owner']) + ' Затем нажмите «Подключить».'
        elif report['platform'] == 'darwin' and stage == 'accessory_claim' and detail.get('code') in (-3, -6):
            message = (f'macOS не дала доступ к интерфейсу {protocol}. Проверьте доступ к USB-аксессуарам '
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
            message += ' Откройте «Драйверы USB» → «Настроить WinUSB…».'
        elif issue in ('no_winusb', 'no_verified_accessory') and selection.get('pid') == 0x2d00:
            message += ' Откройте «Драйверы USB» → «Папка Drivers» для настройки аксессуара 18D1:2D00.'
        super().__init__(message)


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


def start_session(config, *, attempt, started, output, configuration_error, ingress, tone,
                  hid_enabled, cancel, on_claim_wait, notify_frame, activity, create_client, make_demo):
    selected = attempt['selected_identity']
    demo_mode = attempt['demo']
    peer = None
    client = None
    keyboard = None
    stage = 'configuration'
    try:
        if configuration_error is not None:
            raise configuration_error
        stage = 'create_client'
        if demo_mode:
            peer = make_demo(tone=tone, touch_profile=config.touch_profile)
            local_config = replace(config, host='127.0.0.1', port=peer.port)
        else:
            local_config = config
        claim_options = {}
        if cancel is not None:
            claim_options.update(cancel=cancel, on_claim_wait=on_claim_wait)
        client = create_client(local_config, output, audio_sink=ingress,
                               on_frame_available=notify_frame, **claim_options)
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
        if ingress:
            _attempt(cleanup_errors, 'Audio input', ingress.close)
        if client and client.sock is None and not client.error:
            # The core report must retain the acquisition error even if no worker started.
            client.error = report['error']
            client.session.state = 'ERROR'
        _close_session(client, peer, keyboard, activity, cleanup_errors)
        if client:
            report['decoded_frames'] = client.decoded_frames
        _save_report(output, report)
        raise ConnectionAttemptFailed(report) from error


def _attempt(errors, name, operation):
    try:
        return operation()
    except Exception as error:
        errors.append(f'{name}: {error}')


def _close_session(client, peer, keyboard, activity, errors):
    """Stop the producers before the transport. Each step must survive earlier failures."""
    if keyboard:
        status = _attempt(errors, 'Keyboard', keyboard.close)
        if status and (status.get('worker_alive') or status.get('cleanup_errors')):
            errors.append('Keyboard: ' + str(status.get('cleanup_errors') or 'worker did not stop'))
    if peer:
        _attempt(errors, 'Demo shutdown', peer.begin_close)
    if client:
        _attempt(errors, 'Client', client.stop)
    if peer:
        _attempt(errors, 'Demo', peer.close)
    _attempt(errors, 'Activity', activity.close)


def _save_report(directory, report):
    def write():
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'desktop-summary.json').write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    _attempt(report['desktop_cleanup_errors'], 'Report', write)


def stop_session(client, peer, keyboard, playback, activity, frame_wake):
    errors = []
    _close_session(client, peer, keyboard, activity, errors)
    report = _attempt(errors, 'Summary', client.summary)
    if report is None:
        report = dict(session_id=client.session_id, error=client.error,
                      decoded_frames=client.decoded_frames, state=client.session.state)
    report.update(desktop_audio=playback, demo=peer is not None, demo_error=peer.error if peer else None,
                  frame_wake=_attempt(errors, 'Frame wake', frame_wake.snapshot),
                  macos_activity=_attempt(errors, 'Activity status', activity.snapshot),
                  keyboard=_attempt(errors, 'Keyboard status', keyboard.snapshot) if keyboard else None,
                  desktop_cleanup_errors=errors)
    _save_report(client.output_dir, report)
    return report
