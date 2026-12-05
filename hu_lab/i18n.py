"""Lightweight internationalization for HSD HeadUnit Emulator."""
import ctypes
import ctypes.util
import locale
import os
import sys
import threading

from .locales import CATALOGS

AUTO_LANGUAGE = "auto"
DEFAULT_FALLBACK = "en"
SUPPORTED_LANGUAGES = ("ru", "en", "zh-CN", "zh-TW")
LANGUAGE_NAMES = {
    "ru": "Русский",
    "en": "English",
    "zh-CN": "简体中文",
    "zh-TW": "繁體中文",
}

_TRADITIONAL_SUBTAGS = frozenset({"hant", "tw", "hk", "mo"})
_LOCALE_ENV_VARS = ("LC_ALL", "LC_MESSAGES", "LANG")

_lock = threading.RLock()
_language_preference = AUTO_LANGUAGE
_active_language = None


def normalize_language(value, *, allow_auto=False):
    """Map a locale tag or preference string to a supported language code."""
    if not isinstance(value, str):
        return AUTO_LANGUAGE if allow_auto and value is None else None
    tag = value.strip()
    if not tag:
        return AUTO_LANGUAGE if allow_auto else None
    lower = tag.split(".", 1)[0].split("@", 1)[0].replace("_", "-").lower()
    if lower in ("c", "posix"):
        return None
    if lower == AUTO_LANGUAGE:
        return AUTO_LANGUAGE if allow_auto else None
    parts = [part for part in lower.split("-") if part]
    if not parts:
        return None
    primary = parts[0]
    if primary == "ru":
        return "ru"
    if primary == "en":
        return "en"
    if primary == "zh":
        if any(subtag in _TRADITIONAL_SUBTAGS for subtag in parts[1:]):
            return "zh-TW"
        return "zh-CN"
    return None


def _macos_preferred_languages():
    if sys.platform != "darwin":
        return []
    try:
        path = ctypes.util.find_library("CoreFoundation")
        if not path:
            return []
        cf = ctypes.CDLL(path)
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFPreferencesCopyAppValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        cf.CFPreferencesCopyAppValue.restype = ctypes.c_void_p
        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        utf8 = 0x08000100
        key = cf.CFStringCreateWithCString(None, b"AppleLanguages", utf8)
        domain = cf.CFStringCreateWithCString(None, b"kCFPreferencesAnyApplication", utf8)
        array = cf.CFPreferencesCopyAppValue(key, domain) if key and domain else None
        result = []
        if array:
            try:
                count = cf.CFArrayGetCount(array)
                for index in range(count):
                    item = cf.CFArrayGetValueAtIndex(array, index)
                    if not item:
                        continue
                    buf = ctypes.create_string_buffer(128)
                    if cf.CFStringGetCString(item, buf, 128, utf8):
                        result.append(buf.value.decode("utf-8", errors="ignore"))
            finally:
                cf.CFRelease(array)
        if key:
            cf.CFRelease(key)
        if domain:
            cf.CFRelease(domain)
        return result
    except Exception:
        return []


def _windows_ui_language():
    if sys.platform != "win32":
        return []
    try:
        kernel32 = ctypes.windll.kernel32
        lcid = kernel32.GetUserDefaultUILanguage()
        tag = locale.windows_locale.get(lcid)
        return [tag] if tag else []
    except Exception:
        return []


def _qt_ui_languages():
    try:
        from PySide6.QtCore import QLocale
    except ImportError:
        return []
    try:
        sys_locale = QLocale.system()
        tags = list(sys_locale.uiLanguages())
        tags.extend([sys_locale.bcp47Name(), sys_locale.name()])
        return tags
    except Exception:
        return []


def detect_system_language():
    """Detect the best matching supported UI language from the OS locale."""
    candidates = []
    for var in _LOCALE_ENV_VARS:
        value = os.environ.get(var)
        if value:
            candidates.append(value)
    candidates.extend(_windows_ui_language())
    candidates.extend(_macos_preferred_languages())
    candidates.extend(_qt_ui_languages())
    try:
        current_locale = locale.getlocale()[0]
        if current_locale:
            candidates.append(current_locale)
    except Exception:
        pass
    for candidate in candidates:
        matched = normalize_language(candidate)
        if matched in CATALOGS:
            return matched
    return DEFAULT_FALLBACK


def get_language_preference():
    """Return the configured language preference ('auto' or a language code)."""
    with _lock:
        return _language_preference


def get_language():
    """Return the active resolved language code."""
    with _lock:
        global _active_language
        if _active_language is None:
            _active_language = (
                detect_system_language()
                if _language_preference == AUTO_LANGUAGE
                else _language_preference
            )
        return _active_language


def set_language(language):
    """Set the active language preference ('auto', 'ru', 'en', 'zh-CN', 'zh-TW')."""
    normalized = normalize_language(language, allow_auto=True)
    if normalized is None:
        normalized = AUTO_LANGUAGE
    with _lock:
        global _language_preference, _active_language
        _language_preference = normalized
        _active_language = (
            detect_system_language() if normalized == AUTO_LANGUAGE else normalized
        )
        return _active_language


def language_options():
    """Return UI selector pairs of (code, display_label)."""
    return [(AUTO_LANGUAGE, t("footer.language_auto"))] + [
        (code, LANGUAGE_NAMES[code]) for code in SUPPORTED_LANGUAGES
    ]


def t(key, **kwargs):
    """Translate key in the active language with English fallback."""
    lang = get_language()
    catalog = CATALOGS.get(lang) or CATALOGS[DEFAULT_FALLBACK]
    template = catalog.get(key)
    if template is None:
        template = CATALOGS[DEFAULT_FALLBACK].get(key)
    if template is None:
        template = CATALOGS["ru"].get(key, key)
    return template.format(**kwargs) if kwargs else template


tr = t
