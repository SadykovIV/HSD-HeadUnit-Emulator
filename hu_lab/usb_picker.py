"""Display-only USB discovery. Selection and opening still use the full libusb identity."""
from collections import Counter
import re
import sys

_MOBILE = {
    0x04e8: 'Samsung', 0x18d1: 'Google', 0x2717: 'Xiaomi', 0x22b8: 'Motorola',
    0x2a70: 'OnePlus', 0x12d1: 'Huawei', 0x2d95: 'vivo', 0x22d9: 'OPPO',
    0x0bb4: 'HTC', 0x0fce: 'Sony', 0x1004: 'LG', 0x2a45: 'Meizu',
    0x17ef: 'Lenovo', 0x05c6: 'Qualcomm', 0x0e8d: 'MediaTek',
}
_ANDROID = re.compile(r'\b(android|galaxy|pixel|redmi|poco|oneplus|smartphone|телефон|смартфон|phone)\b', re.I)
_ADB = (0xff, 0x42, 0x01)
_PTP = (6, 1, 1)


def phone_reason(item, product=''):
    identity = item['identity']
    vid, pid = identity['vid'], identity['pid']
    if vid == 0x05ac:
        return ''
    if vid == 0x18d1 and 0x2d00 <= pid <= 0x2d05:
        return 'Android AOA'
    interfaces = {(i.get('class'), i.get('subclass'), i.get('protocol'))
                  for i in item.get('interfaces', ())}
    if _ADB in interfaces:
        return 'Android ADB'
    if (vid == 0x04e8 and pid in (0x6860, 0x6863, 0x6864, 0x6865, 0x6866, 0x686c)
            or vid == 0x18d1 and 0x4ee1 <= pid <= 0x4eea
            or vid == 0x2717 and pid in (0xff40, 0xff48, 0xff60, 0xff68)):
        return 'Android'
    if interfaces and all(c in (1, 3, 7, 8, 9, 14) for c, _, _ in interfaces):
        return ''
    if _PTP in interfaces and (vid in _MOBILE or 'mtp' in product.lower()):
        return 'MTP'
    if _ANDROID.search(product.replace('_', ' ')):
        return 'Android'
    return ''


def mac_usb_records():
    """Cached IORegistry entries only. None means macOS couldn't supply the list."""
    import plistlib
    import subprocess
    from xml.parsers.expat import ExpatError
    try:
        result = subprocess.run(['/usr/sbin/ioreg', '-a', '-r', '-c', 'IOUSBHostDevice', '-d', '1'],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=1, check=True)
        records = plistlib.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, plistlib.InvalidFileException, ExpatError):
        return None
    return records if isinstance(records, list) else None


def _mac_products(rows):
    records = mac_usb_records()
    if records is None:
        return {}
    names = {}
    for entry in records:
        if isinstance(entry, dict):
            key = entry.get('idVendor'), entry.get('idProduct'), entry.get('USB Address')
            names[key] = entry.get('USB Product Name') if key not in names else None
    keys = [(r['identity']['vid'], r['identity']['pid'], r['identity']['address']) for r in rows]
    counts = Counter(keys)
    return {i: names.get(k) for i, k in enumerate(keys) if counts[k] == 1}


def _windows_products(rows):
    from .windows_usb_interfaces import cached_product_names
    nodes = {i: row['windows_devinst'] for i, row in enumerate(rows) if row.get('windows_devinst')}
    names = cached_product_names(nodes.values())
    return {i: names.get(node) for i, node in nodes.items()}


def describe_devices(rows):
    """Use cached OS product names only for display. Never read a serial or open USB."""
    if not rows:
        return
    products = (_mac_products(rows) if sys.platform == 'darwin' else
                _windows_products(rows) if sys.platform == 'win32' else {})
    for index, row in enumerate(rows):
        product = products.get(index)
        product = ' '.join(product.split())[:72] if isinstance(product, str) else ''
        row['product'] = product
        row['phone_reason'] = phone_reason(row, product)


def device_label(row, reason, show_all):
    ident = row['identity']
    vid, pid = ident['vid'], ident['pid']
    port = str(ident['bus']) + ':' + '.'.join(map(str, ident['ports'])) if ident['ports'] else '—'
    code = f'{vid:04x}:{pid:04x}'
    name = row.get('product') or ''
    if not name or name.lower() in ('usb composite device', 'составное usb устройство', 'samsung_android', 'android'):
        name = 'Android' if reason == 'Android AOA' else _MOBILE.get(vid, 'Android') if reason else code
    status = 'AOA' if reason == 'Android AOA' else ''
    if status and pid not in (0x2d00, 0x2d01):
        status = 'AOA без поддержки проекции'
    location = f'порт {port}' if ident['ports'] else f"адрес {ident['address']}"
    title = '  ·  '.join(part for part in (name, code if show_all and name != code else '', location, status) if part)
    detail = f"{code} · порт {port} · адрес {ident['address']}"
    if name != code:
        detail = f'{name} · {detail}'
    if reason:
        detail += f' · {reason}'
    return title, detail


def same_device(previous, current):
    if not previous or not current:
        return False
    if previous.get('ports'):
        if previous['bus'] != current['bus'] or tuple(previous['ports']) != tuple(current['ports']):
            return False
        # AOA changes the USB ID and address on the same physical port.
        return ((previous['vid'], previous['pid']) == (current['vid'], current['pid'])
                or any(d['vid'] == 0x18d1 and 0x2d00 <= d['pid'] <= 0x2d05 for d in (previous, current)))
    return all(previous.get(field) == current.get(field) for field in ('vid', 'pid', 'bus', 'ports', 'address'))


class UsbPicker:
    """Hold the last enumeration while the user changes filters without another scan."""
    def __init__(self):
        self.rows = []
        self.selected = None

    def connected(self, previous, identity):
        """Replace the old address only after the transport has verified the accessory."""
        for index, row in enumerate(self.rows):
            if same_device(previous, row['identity']):
                device = {k: v for k, v in identity.items() if k != 'serial_sha256'}
                product = row.get('product') or ('' if previous['vid'] == 0x18d1 else _MOBILE.get(previous['vid'], ''))
                if product.lower() == 'samsung_android':
                    product = 'Samsung'
                self.rows[index] = dict(identity=device, product=product, phone_reason='Android AOA',
                                        desktop_supported=True)
                return

    def choices(self, current, show_all):
        if current:
            self.selected = current
        choices = []
        found = None
        hidden = False
        for row in self.rows:
            item = row['identity']
            matched = same_device(self.selected, item)
            reason = row.get('phone_reason')
            if reason is None:
                reason = phone_reason(row, row.get('product') or row.get('label', ''))
            if matched and (self.selected['vid'], self.selected['pid']) != (item['vid'], item['pid']):
                matched = bool(reason)
            if not (show_all or reason or (matched and not item['ports'] and 'phone_reason' not in row)):
                hidden |= matched
                continue
            if matched:
                if self.selected.get('serial_sha256'):
                    item = dict(item, serial_sha256=self.selected['serial_sha256'])
                found = len(choices)
            choices.append((*device_label(row, reason, show_all), item))
        if found is not None:
            return choices, found, ""
        if self.selected:
            hint = ('Устройство скрыто фильтром' if hidden else 'Устройство отключено · обновите список')
        elif not choices:
            hint = 'Нет USB-устройств' if show_all or not self.rows else 'Телефон не найден'
        elif not show_all and len(choices) == 1:
            return choices, 0, ""
        else:
            hint = 'Выберите устройство' if show_all else 'Выберите телефон'
        return choices, -1, hint
