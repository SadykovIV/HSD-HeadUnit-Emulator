"""Versioned desktop preferences. A head unit preset never chooses a physical USB device."""
import json
from pathlib import Path
import tempfile

from .projection_profiles import PROFILES, aa_cluster_layout

VERSION = 3
CHOICES = ('transport', 'touch_profile', 'fit', 'rotation')
NUMBERS = ('width', 'height', 'fps', 'dpi', 'port', 'listen_port')
TEXT = ('unit_name', 'peer_ip', 'host', 'registration_file', 'oem_channel', 'cuid')
SWITCHES = ('hid_enabled', 'fallback', 'require_encryption')


def normalize(values, *, global_settings=False):
    """Keep unknown and malformed JSON values away from Qt property setters."""
    if not isinstance(values, dict):
        return {}
    data = {}
    string_fields = ('family', 'profile', 'transport', 'touch_profile', 'fit', 'wifi_host', 'local_address', *TEXT)
    if global_settings:
        string_fields += ('theme', 'keyboard_layout', 'output_device', 'current_unit')
    for key in string_fields:
        value = values.get(key)
        if isinstance(value, str) and len(value) <= 4096 and '\0' not in value:
            data[key] = value
    family = data.get('family', 'carlife')
    if family not in PROFILES:
        family = data['family'] = 'carlife'
    if data.get('transport') not in PROFILES[family].modes:
        data.pop('transport', None)
    if family == 'aa' or 'aa_cluster' in values:
        mode = values.get('aa_cluster', 'off')
        try:
            aa_cluster_layout(mode)
            data['aa_cluster'] = mode
        except ValueError:
            data['aa_cluster'] = 'off'
    if PROFILES[family].contacts < 4 and data.get('touch_profile') == 'action3-multi':
        data['touch_profile'] = 'legacy-dual'
    numeric = NUMBERS + ('rotation', 'settings_version') + (('volume',) if global_settings else ())
    for key in numeric:
        value = values.get(key)
        if type(value) is int and 0 <= value <= 65535:
            data[key] = value
    for key in SWITCHES + (('muted',) if global_settings else ()):
        if type(values.get(key)) is bool:
            data[key] = values[key]
    if data.get('settings_version', 1) < 2 and data.get('touch_profile') == 'legacy-single':
        data['touch_profile'] = 'legacy-dual'
    data['settings_version'] = VERSION
    return data


def load(path):
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}, {}
    if not isinstance(raw, dict):
        return {}, {}
    units = raw.get('units', {})
    presets = {}
    if isinstance(units, dict):
        for name, unit in units.items():
            if name.strip() and isinstance(unit, dict) and unit:
                presets[name] = normalize(unit)
    settings = normalize(raw, global_settings=True)
    if settings.get('current_unit') not in presets:
        settings.pop('current_unit', None)
    return settings, presets


def save(path, values):
    """Use a unique temporary file so concurrent windows cannot rename each other's writes."""
    stream = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(values, stream, indent=2, ensure_ascii=False)
            stream.write('\n')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
