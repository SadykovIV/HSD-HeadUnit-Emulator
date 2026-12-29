"""Opt-in cross-process test with a temporary local AppKit application.

Run only on macOS with existing Screen Recording and Accessibility permissions.
No prompts. Only the fixture bundle in a fresh temporary directory can be selected.
"""
from pathlib import Path
import plistlib
import subprocess
import tempfile
import time
from unittest.mock import patch

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from hu_lab import desktop
from hu_lab.macos_carplay import CONTROL, SCREEN, WindowStream, permissions

OUT = Path('build/carplay-check')


def build_fixture(root):
    bundle = root / 'HSDLocalFixture.app'
    exe = bundle / 'Contents/MacOS/HSDLocalFixture'
    exe.parent.mkdir(parents=True)
    (bundle / 'Contents/Info.plist').write_bytes(plistlib.dumps(dict(
        CFBundleName=exe.name, CFBundleExecutable=exe.name, CFBundlePackageType='APPL',
        CFBundleIdentifier='org.hsd.local.fixture', CFBundleVersion='1', NSPrincipalClass='NSApplication')))
    subprocess.run(['xcrun', 'clang', '-O1', '-fobjc-arc', '-framework', 'AppKit',
                    Path(__file__).with_name('macos_window_fixture.m'), '-o', exe], check=True)
    return bundle, exe


def main():
    qt = QApplication([])
    assert qt.platformName() == 'cocoa'
    if permissions() != SCREEN | CONTROL:
        raise SystemExit('SKIP: requires existing macOS screen recording and accessibility permissions')
    OUT.mkdir(parents=True, exist_ok=True)
    log = OUT / 'process.log'
    with tempfile.TemporaryDirectory() as tmp, log.open('wb') as output, \
            patch.object(desktop, 'list_usb_devices', return_value=[]), \
            patch('hu_lab.desktop_carplay.iphone_count', return_value=1), \
            patch('hu_lab.desktop_carplay.find_simulator', return_value=Path('/Applications/DeviceHub.app')):
        root = Path(tmp)
        bundle, exe = build_fixture(root)
        process = subprocess.Popen([exe], stdout=output)
        host = desktop.HeadUnitWindow(root / 'data')
        page = host.iphone_page
        view = page.view

        def wait(predicate, seconds=5):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                qt.processEvents()
                if predicate():
                    return
                time.sleep(.01)
            raise AssertionError((page.stage, page.position, page.frames, host.isActiveWindow(), log.read_text()))

        def delay(seconds):
            deadline = time.monotonic() + seconds
            wait(lambda: time.monotonic() >= deadline)

        def send(kind, u):
            box = view.target()
            pt = box.topLeft() + QPointF(box.width() * u, box.height() * .5)
            button = Qt.NoButton if kind == QEvent.MouseMove else Qt.LeftButton
            down = Qt.NoButton if kind == QEvent.MouseButtonRelease else Qt.LeftButton
            qt.sendEvent(view, QMouseEvent(kind, pt, view.mapToGlobal(pt), button, down, Qt.NoModifier))

        try:
            host.setGeometry(120, 130, 980, 710)
            host.family.setCurrentIndex(host.family.findData('carplay'))
            host.show()
            wait(lambda: 'ready' in log.read_text())
            host.raise_()
            host.activateWindow()
            wait(host.isActiveWindow)
            page.begin(WindowStream(bundle))
            wait(lambda: page.options.count())
            page.since = time.monotonic() - 3
            wait(lambda: page.frames and page.position == 1)
            assert page.stage == 'DISPLAYING'
            host.resize(920, 590)
            host.move(190, 185)
            delay(.72)
            assert 0 < view.crop.y() < .15, view.crop
            view.setFocus()
            send(QEvent.MouseButtonPress, .25)
            send(QEvent.MouseButtonRelease, .25)
            wait(lambda: 'up ' in log.read_text() and host.isActiveWindow())
            delay(.2)
            send(QEvent.MouseButtonPress, .25)
            delay(.18)
            send(QEvent.MouseMove, .5)
            delay(.15)
            send(QEvent.MouseButtonRelease, .75)
            wait(lambda: log.read_text().count('up ') == 2 and host.isActiveWindow())
            delay(.25)
            lines = log.read_text().splitlines()
            frames = [line for line in lines if line.startswith('frame ')]
            _, _, _, width, height = frames[-1].split()
            events = [line.split() for line in lines if line.split()[0] in ('down', 'drag', 'up')]
            expected = [('down', .25), ('up', .25), ('down', .25), ('drag', .5), ('up', .75)]
            assert len(events) == len(expected), lines
            for (event, x, y, _), (kind, u) in zip(events, expected):
                assert kind == event and abs(float(x) - float(width) * u) <= 1, lines
                assert abs(float(y) - float(height) * (view.crop.y() + view.crop.height() * .5)) <= 1, lines
            assert host.grab().save(str(OUT / 'process.png'))
            host.disconnect_button.click()
            assert frames[0] != frames[-1]
            wait(lambda: log.read_text().strip().splitlines()[-1] == frames[0])
            print(log.read_text().strip())
            print('PASS: external menu, window capture, placement, tap, drag, key focus and restoration')
        finally:
            host.close()
            qt.processEvents()
            process.terminate()
            process.wait(timeout=3)


if __name__ == '__main__':
    main()
