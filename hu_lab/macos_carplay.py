"""Small GUI-thread wrapper around the macOS single-window stream."""
from ctypes import CDLL, POINTER, byref, c_char_p, c_double, c_int, c_uint, c_ubyte, c_void_p, addressof
from functools import lru_cache
import json
import os
from pathlib import Path
import sys

from PySide6.QtGui import QImage

SCREEN, CONTROL = 1, 2
DOWN, DRAG, UP = range(3)


@lru_cache(maxsize=1)
def library():
    """Only load from the bundle in releases. Source runs use the local build."""
    name = 'libhsd_carplay.dylib'
    root = Path(__file__).parent
    path = root / name if getattr(sys, 'frozen', False) else root.parent / 'build' / 'mac-headunit' / 'assets' / name
    lib = CDLL(str(path))
    for symbol, result, *args in (
        ('access', c_int, c_int),
        ('create', c_void_p, c_char_p),
        ('close', None, c_void_p),
        ('scan', c_char_p, c_void_p),
        ('menu', c_int, c_void_p),
        ('start', c_int, c_void_p, c_uint, POINTER(c_int), POINTER(c_int)),
        ('read', c_int, c_void_p, c_void_p, c_int, c_int, c_int),
        ('place', c_int, c_void_p, c_int, c_int, c_int, c_int),
        ('title_fraction', c_double, c_void_p),
        ('mouse', c_int, c_void_p, c_int, c_double, c_double),
        ('own_window', c_uint, c_void_p),
    ):
        fn = getattr(lib, 'hsd_' + symbol)
        fn.argtypes, fn.restype = args, result
    return lib


def permissions(request=0):
    return library().hsd_access(request)


class WindowStream:
    def __init__(self, checked_app):
        self.lib = library()
        # A null path only permits a window of this process (local integration test).
        self.handle = self.lib.hsd_create(os.fsencode(checked_app) if checked_app else None)
        self.image = None

    def close(self):
        if self.handle:
            self.lib.hsd_close(self.handle)
            self.handle = self.image = None

    def windows(self):
        return json.loads(self.lib.hsd_scan(self.handle) or b'[]')

    def open_menu(self):
        return bool(self.lib.hsd_menu(self.handle))

    def start(self, number):
        width, height = c_int(), c_int()
        if not self.lib.hsd_start(self.handle, number, byref(width), byref(height)):
            return False
        self.image = QImage(width.value, height.value, QImage.Format_ARGB32_Premultiplied)
        return True

    def read(self):
        image = self.image
        if image is None:
            code = self.lib.hsd_read(self.handle, None, 0, 0, 0)
        else:
            address = addressof(c_ubyte.from_buffer(image.bits()))
            code = self.lib.hsd_read(self.handle, address, image.width(), image.height(), image.bytesPerLine())
        if code < 0:
            raise RuntimeError(f'Поток окна остановлен macOS ({code}). Проверьте доступ к записи экрана и откройте окно CarPlay повторно.')
        return image if code else None

    def place(self, rect):
        return self.lib.hsd_place(self.handle, *rect.getRect())

    def title_fraction(self):
        return self.lib.hsd_title_fraction(self.handle)

    def mouse(self, phase, x, y):
        return bool(self.handle and self.lib.hsd_mouse(self.handle, phase, x, y))
