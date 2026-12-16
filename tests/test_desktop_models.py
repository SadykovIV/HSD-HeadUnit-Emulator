"""Pure selection, settings, diagnostics and session ownership tests."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from hu_lab import desktop_settings, usb_picker
from hu_lab.desktop_lifecycle import stop_session
from hu_lab.desktop_metrics import audio_status, recent_fps


def device(vid, pid, port, product='', classes=()):
    return dict(identity=dict(bus=1, ports=[port], vid=vid, pid=pid, address=port), product=product,
                interfaces=[dict(zip(('class', 'subclass', 'protocol'), triple)) for triple in classes])


class UsbTests(unittest.TestCase):
    def test_windows_friendly_names_are_optional_and_looked_up_once_per_scan(self):
        rows = [dict(device(0x04e8, 0x6860, 3), windows_devinst=7),
                dict(device(123, 456, 2), windows_devinst=8)]
        with patch('hu_lab.windows_usb_interfaces._ConfigManager') as factory:
            factory.return_value.strings.side_effect = [OSError('no friendly name'), ('Samsung',), (), ()]
            with patch.object(usb_picker.sys, 'platform', 'win32'):
                usb_picker.describe_devices(rows)
            factory.assert_called_once()
            self.assertEqual([r['product'] for r in rows], ['Samsung', ''])
            self.assertEqual([r['phone_reason'] for r in rows], ['Android', ''])

    def test_mobile_signals_are_independent_of_usb_debugging(self):
        for row in (
            device(0x04e8, 0x6860, 3),
            device(0x18d1, 0x2d00, 1),
            device(0x18d1, 0x2d01, 1),
            device(0x2717, 0x1111, 1, classes=[(6, 1, 1)]),
            device(0x9999, 0x0001, 1, classes=[(255, 66, 1)]),
            device(0x9999, 0x0002, 1, 'Android_Phone'),
        ):
            with self.subTest(row=row):
                self.assertTrue(usb_picker.phone_reason(row, row['product']))
        for row in (
            device(0x1915, 0x003b, 1, 'USB Receiver', [(3, 0, 0)]),
            device(0x04e8, 0x1234, 2, 'Samsung SSD', [(8, 6, 80)]),
            device(0x17ef, 0x30b4, 3, 'ThinkPad Thunderbolt Dock'),
            device(0x5555, 0x1234, 4, 'Camera', [(6, 1, 1)]),
            device(0x1111, 0x1234, 5, 'Phone USB Hub', [(9, 0, 0)]),
        ):
            self.assertFalse(usb_picker.phone_reason(row, row['product']))

    def test_product_lookup_does_not_assign_a_name_across_ambiguous_buses(self):
        import plistlib
        rows = [device(123, 456, 2), device(123, 456, 2)]
        rows[1]['identity']['bus'] = 2
        data = plistlib.dumps([{'idVendor': 123, 'idProduct': 456, 'USB Address': 2,
                                'USB Product Name': 'Android'}])
        with patch('subprocess.run', return_value=Mock(stdout=data)), patch.object(usb_picker.sys, 'platform', 'darwin'):
            usb_picker.describe_devices(rows)
        self.assertEqual([r['phone_reason'] for r in rows], ['', ''])

    def test_disconnected_accessory_does_not_select_replacement_hid_even_in_full_view(self):
        picker = usb_picker.UsbPicker()
        old = device(0x18d1, 0x2d01, 4)['identity']
        picker.rows = [device(0x1915, 0x003b, 4), device(0x04e8, 0x6860, 5)]
        choices, index, hint = picker.choices(old, True)
        self.assertEqual((len(choices), index), (2, -1))
        self.assertIn('отключено', hint)
        self.assertEqual(picker.choices(None, False)[1], -1)

    def test_verified_identity_survives_aoa_and_filter_changes(self):
        picker = usb_picker.UsbPicker()
        phone = device(0x04e8, 0x6860, 3, "SAMSUNG_Android")
        picker.rows = [phone]
        after = dict(device(0x18d1, 0x2d01, 3)['identity'], address=9, serial_sha256='a'*64)
        picker.connected(phone['identity'], after)
        for full in (True, False):
            items, index, _ = picker.choices(after, full)
            self.assertEqual((index, items[index][2]), (0, after))
            self.assertIn('Samsung', items[index][0])
            self.assertIn('AOA', items[index][0])
            self.assertNotIn(after['serial_sha256'], str(items[index][:2]))


class DesktopModelTests(unittest.TestCase):
    def test_read_invalid_or_legacy_preferences_without_changing_user_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            for data in ('{', 'null', '[]'):
                path.write_text(data)
                self.assertEqual(desktop_settings.load(path), ({}, {}))
                self.assertEqual(path.read_text(), data)
            desktop_settings.save(path, dict(family='carbit', transport='listen', width=True,
                current_unit='Missing', units={'Телефон': dict(transport='usb', touch_profile='legacy-single',
                muted=True, volume=10, usb_identity={'vid': 123}), 'Повреждено': 'oops'}))
            saved, units = desktop_settings.load(path)
            self.assertNotIn('transport', saved)
            self.assertNotIn('current_unit', saved)
            self.assertNotIn('width', saved)
            self.assertEqual(units, {'Телефон': dict(settings_version=desktop_settings.VERSION,
                                                   touch_profile='legacy-dual', transport='usb')})

    def test_failed_demo_shutdown_cannot_skip_client_stop_or_reporting(self):
        with tempfile.TemporaryDirectory() as folder:
            peer, client, keyboard, activity, wake = (Mock() for _ in range(5))
            peer.error = None
            client.output_dir = Path(folder)
            client.summary.return_value = {'session_id': 'test', 'error': None, 'decoded_frames': 1}
            keyboard.close.return_value = {}
            keyboard.snapshot.return_value = {}
            wake.snapshot.return_value = {}
            activity.snapshot.return_value = {}
            peer.begin_close.side_effect = OSError('socket')
            peer.close.side_effect = OSError('peer')
            report = stop_session(client, peer, keyboard, {}, activity, wake)
            client.stop.assert_called_once()
            activity.close.assert_called_once()
            self.assertEqual(len(report['desktop_cleanup_errors']), 2)
            self.assertEqual(json.loads((Path(folder) / 'desktop-summary.json').read_text()), report)

    def test_delivery_is_distinct_from_silence_and_missing_audio(self):
        lane = dict(receiving=True, writing=True, signal=False)
        audio = dict(lanes={'MEDIA': lane})
        self.assertIn('тишину', audio_status(audio, 'aa', 'STREAMING')[1])
        lane['signal'] = True
        self.assertIn('на выход', audio_status(audio, 'aa', 'STREAMING')[1])
        self.assertIn('Bluetooth', audio_status(audio, 'carbit', 'STREAMING')[1])
        self.assertEqual(audio_status(audio, 'aa')[1], '')
        self.assertEqual(recent_fps([4, 5, 5], 7), 0)
        self.assertAlmostEqual(recent_fps([1, 5, 5.5, 6], 6), 2)
