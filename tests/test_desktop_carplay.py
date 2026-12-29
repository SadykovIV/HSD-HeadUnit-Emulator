import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hu_lab.desktop_session import DesktopConfig, DesktopConnectionError
from hu_lab.usb import USBIdentity
from hu_lab.usb_picker import phone_reason

try:
    from hu_lab import desktop_carplay as apple
except ImportError:
    apple = None


class AndroidSelection(unittest.TestCase):
    def test_apple_device_never_gets_android_accessory_requests(self):
        usb = USBIdentity(bus=2, ports=(1,), vid=0x05ac, pid=0x12a8, address=7)
        row = dict(identity=vars(usb), interfaces=[{'class': 6, 'subclass': 1, 'protocol': 1}])
        self.assertFalse(phone_reason(row, 'Apple phone'))
        with self.assertRaisesRegex(DesktopConnectionError, 'CarPlay'):
            DesktopConfig(profile='aa', transport='usb', usb_identity=usb, aoa_start=True).validate()


@unittest.skipIf(apple is None, 'Requires desktop extras')
class AppleSimulatorTests(unittest.TestCase):
    def test_selects_only_one_matching_window_automatically(self):
        windows = [[1, "Device Hub", 960, 600], [2, "", 410, 360]]
        self.assertIsNone(apple.carplay_window(windows))
        windows.append([3, "CarPlay Simulator — iPhone", 900, 600])
        self.assertEqual(apple.carplay_window(windows), 3)
        windows.append([4, "CARPLAY", 800, 480])
        self.assertIsNone(apple.carplay_window(windows))

    def test_background_launch_still_requires_signature(self):
        app = Path('/Applications/CarPlay Simulator.app')
        with patch.object(apple.subprocess, 'run') as run:
            apple.launch_simulator(app, background=True)
            check, background = run.call_args_list
            self.assertIn('-R=anchor apple', check.args[0])
            self.assertEqual(background.args[0], ['/usr/bin/open', '-g', str(app)])

    def test_hub_requires_carplay_plugin_with_fallback_for_older_xcode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub = root / 'Xcode-beta.app' / apple.DEVICE_HUB
            hub.mkdir(parents=True)
            self.assertIsNone(apple.find_simulator([root]))
            standalone = root / 'Hardware/CarPlay Simulator.app'
            standalone.mkdir(parents=True)
            self.assertEqual(apple.find_simulator([root]), standalone)
            (root / 'Xcode-beta.app' / apple.SIMULATOR).mkdir(parents=True)
            self.assertEqual(apple.find_simulator([root]), hub)

    def test_usb_presence_excludes_simulators_ipads_and_android(self):
        with patch.object(apple, 'mac_usb_records') as read:
            read.return_value = None
            self.assertIn('недоступен', apple.iphone_status(apple.iphone_count()))
            read.return_value = [{'idVendor': 0x05ac, 'USB Product Name': 'iPad'},
                                 {'idVendor': 0x04e8, 'USB Product Name': 'iPhone'}]
            self.assertIn('не найден', apple.iphone_status(apple.iphone_count()))
            read.return_value.append({'idVendor': 0x05ac, 'IORegistryEntryName': 'iPhone',
                                      'USB Serial Number': 'PRIVATE'})
            self.assertEqual(apple.iphone_status(apple.iphone_count()), 'iPhone обнаружен по USB')
            read.return_value.append({'idVendor': 0x05ac, 'USB Product Name': 'iPhone'})
            self.assertTrue(apple.iphone_status(apple.iphone_count()).endswith('2'))

    def test_failed_apple_signature_check_never_launches_an_application(self):
        with patch.object(apple.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'codesign')) as run:
            with self.assertRaisesRegex(RuntimeError, 'подпись Apple'):
                apple.launch_simulator(Path('/Applications/DeviceHub.app'))
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][0], '/usr/bin/codesign')

    def test_hub_uses_a_checked_absolute_path(self):
        hub = Path('/Applications/Xcode Test.app') / apple.DEVICE_HUB
        with patch.object(apple.subprocess, 'run') as run:
            apple.launch_simulator(hub)
            check, launch = run.call_args_list
            self.assertIn('-R=anchor apple and identifier "com.apple.dt.Devices"', check.args[0])
            self.assertEqual(launch.args[0], ['/usr/bin/open', str(hub)])
