"""Offscreen desktop integration with a loopback MD; no USB acquisition.

Uses the real wire parser, H.264 encoder/decoder, Qt events, and async session
ownership. Audio is muted and the peer emits silence. Requires desktop extras
and permission to bind a loopback socket in sandboxed execution environments.
"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests import dispose_qt_object

try:
    import av
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QCheckBox
    from hu_lab import desktop
except ImportError:
    desktop = None

from hu_lab.protocol import VIDEO_RESET, VIDEO_PAUSE, VIDEO_START, HARD_KEY, HU_VERSION, fields
from hu_lab.touch import ACTION3
from hu_lab.macos_activity import UserInitiatedActivity


class ActivityBackend:
    """Exercise session ownership without making process assertions on the host."""
    def __init__(self):
        self.begun = []
        self.ended = []
        self.released = []

    def begin(self, reason, options):
        token = object()
        self.begun.append(token)
        return token

    def end(self, token):
        self.ended.append(token)

    def release(self, token):
        self.released.append(token)


@unittest.skipIf(desktop is None, "PySide6 and PyAV desktop extras are required")
class DesktopWindowTests(unittest.TestCase):
    def test_phone_picker_filter_preserves_selection_and_allows_unknown_devices(self):
        from tests.test_desktop_models import device
        w = self.window
        w.transport.setCurrentIndex(w.transport.findData('usb'))
        phone = device(0x04e8, 0x6860, 3, 'SAMSUNG_Android')
        other = device(0x1915, 0x003b, 1, 'USB Receiver')
        self.discover.return_value = [other, phone]
        w.scan_button.click()
        self.wait_for(lambda: not w.busy)
        scans = self.discover.call_count
        self.assertEqual(w.usb_devices.count(), 1)
        self.assertEqual(w.usb_devices.currentData(), phone['identity'])
        self.assertIn('Samsung', w.usb_devices.currentText())
        w.usb_filter.click()
        self.assertEqual(w.usb_devices.count(), 2)
        self.assertEqual(w.usb_devices.currentData(), phone['identity'])
        self.assertIn('1915:003b', w.usb_devices.itemText(0))
        w.usb_devices.showPopup()
        self.app.processEvents()
        view = w.usb_devices.view()
        rect = view.visualRect(view.model().index(0, 0))
        self.assertGreaterEqual(rect.height(), 25)
        QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=rect.center())
        self.assertEqual(w.configuration().usb_identity.vid, 0x1915)
        w.usb_filter.click()
        self.assertIsNone(w.usb_devices.currentData())
        with self.assertRaises(ValueError):
            w.configuration()
        w.usb_filter.click()
        self.assertEqual(w.usb_devices.currentData(), other['identity'])
        self.assertEqual(self.discover.call_count, scans)
        self.assertFalse(w.client)

    def test_two_phones_require_a_selection_even_if_one_is_in_aoa(self):
        from tests.test_desktop_models import device
        w = self.window
        w.transport.setCurrentIndex(w.transport.findData('usb'))
        self.discover.return_value = [device(0x04e8, 0x6860, 1), device(0x18d1, 0x2d01, 2)]
        w.scan_button.click()
        self.wait_for(lambda: not w.busy)
        self.assertEqual(w.usb_devices.count(), 2)
        self.assertEqual(w.usb_devices.currentIndex(), -1)
        self.assertIn('Выберите телефон', w.wifi_hint.text())
        w.usb_devices.setFocus()
        QTest.keyClick(w.usb_devices, Qt.Key_Down)
        self.assertEqual(w.configuration().usb_identity.vid, 0x04e8)

    def test_menu_actions_track_session_and_can_switch_every_tab(self):
        w = self.window
        self.assertTrue(w.demo_action.isEnabled())
        self.assertFalse(w.snapshot_action.isEnabled())
        self.assertFalse(w.disconnect_action.isEnabled())
        actions = w.menuBar().actions()[1].menu().actions()
        for index in reversed(range(w.tabs.count())):
            actions[index].trigger()
            self.assertEqual(w.tabs.currentIndex(), index)
        w.connect_action.trigger()
        self.wait_for(lambda: w.snapshot_action.isEnabled())
        self.assertFalse(w.connect_action.isEnabled())
        self.assertTrue(w.disconnect_action.isEnabled())
        self.assertFalse(w.demo_action.isEnabled())
        w.disconnect_action.trigger()
        self.wait_for(lambda: not w.busy and not w.client)
        self.assertFalse(w.snapshot_action.isEnabled())
        self.assertTrue(w.demo_action.isEnabled())

    def test_saved_interface_and_ports_do_not_leak_between_protocols(self):
        w = self.window
        address = '192.0.2.3'
        with patch.object(desktop, 'interfaces', return_value=[(address, 24, 'Wi-Fi')]) as network:
            w.refresh_interfaces()
            w.family.setCurrentIndex(w.family.findData('aa'))
            w.local_interface.setCurrentIndex(w.local_interface.findData(address))
            w.listen_port.setValue(5618)
            self.assertEqual(w.touch_profile.currentData(), 'legacy-dual')
            self.assertFalse(w.touch_profile.model().item(2).isEnabled())
            with patch.object(desktop.QInputDialog, "getText", return_value=("Тест", True)):
                w.save_unit()
            network.return_value = [('192.0.2.19', 24, 'Ethernet')]
            w.refresh_interfaces()
            w.refresh_interfaces()
            self.assertIsNone(w.local_interface.currentData())
            self.assertEqual(w.unit_list.currentData(), 'Тест')
            network.return_value += [(address, 24, 'Wi-Fi')]
            w.refresh_interfaces()
            self.assertEqual(w.local_interface.currentData(), address)
        w.family.setCurrentIndex(w.family.findData('iccoa'))
        w.transport.setCurrentIndex(w.transport.findData('listen'))
        self.assertEqual(w.listen_port.value(), 57209)
        w.family.setCurrentIndex(w.family.findData('aa'))
        self.assertEqual(w.listen_port.value(), 5618)
        w.family.setCurrentIndex(w.family.findData('carlife'))
        self.assertEqual(w.touch_profile.currentData(), 'action3-multi')
        self.assertEqual(w.transport.currentData(), 'demo')

    def test_inspector_and_toolbar_fit_compact_windows(self):
        w = self.window
        with patch.object(desktop, '_windows_driver_ui', return_value=True):
            for theme in ('light', 'dark'):
                w.theme.setCurrentIndex(w.theme.findData(theme))
                w.resize(920, 580)
                for protocol, modes in desktop.MODES.items():
                    w.family.setCurrentIndex(w.family.findData(protocol))
                    for mode in modes:
                        w.transport.setCurrentIndex(w.transport.findData(mode))
                        w.show_error('Проверка длинного сообщения. ' * 6)
                        for index in range(w.tabs.count()):
                            w.tabs.setCurrentIndex(index)
                            self.app.processEvents()
                            with self.subTest(theme=theme, protocol=protocol, mode=mode, tab=index):
                                self.assertTrue(w.tabs.rect().contains(w.tabs.tabRect(index)))
                                if w.inspector.isVisible():
                                    self.assertEqual(w.inspector.currentWidget().horizontalScrollBar().maximum(), 0)
                                if w.video.isVisible():
                                    self.assertLess(w.video.geometry().bottom(), w.pause_button.y())
                                    self.assertLess(w.stream_buttons[-1].geometry().right(), w.pause_button.x())
                                self.assertLess(w.connect_button.geometry().right(), w.header.width())
                                self.assertFalse(w.family.geometry().intersects(w.transport.geometry()))

    def test_spinbox_hit_targets_follow_the_drawn_controls(self):
        from PySide6.QtWidgets import QStyle, QStyleOptionSpinBox
        w = self.window
        w.tabs.setCurrentIndex(w.display_index)
        self.app.processEvents()
        editor = w.width
        option = QStyleOptionSpinBox()
        editor.initStyleOption(option)
        value = editor.value()
        for control, expected in ((QStyle.SC_SpinBoxUp, value+2), (QStyle.SC_SpinBoxDown, value)):
            area = editor.style().subControlRect(QStyle.CC_SpinBox, option, control, editor)
            self.assertGreaterEqual(area.width(), 20)
            self.assertGreaterEqual(area.height(), 14)
            QTest.mouseClick(editor, Qt.LeftButton, pos=area.center())
            self.assertEqual(editor.value(), expected)

    def test_metrics_dont_wait_for_slow_audio_or_enqueue_backlog(self):
        from concurrent.futures import Future
        pending = Future()
        w = self.window
        w.tabs.setCurrentIndex(4)
        with patch.object(w.audio, 'request_snapshot', return_value=pending) as request:
            for _ in range(3):
                w.metrics_time = 0
                w.refresh_metrics(None)
            request.assert_called_once()
            pending.set_result({'lanes': {'MEDIA': {'receiving': True}}})
            w.refresh_metrics(None)
            self.assertIn('тишина', w.audio_status.text())

    def test_head_unit_profiles_restore_transport_geometry_and_density(self):
        w = self.window
        w.family.setCurrentIndex(w.family.findData("aa"))
        w.listen_port.setValue(5289)
        w.aa_cluster.setCurrentIndex(w.aa_cluster.findData("1280x720"))
        w.dpi.setValue(250)
        w.width.setValue(1920)
        w.unit_name.setText("Моя Honda")
        with patch.object(desktop.QInputDialog, "getText", return_value=("Дом",True)):
            w.save_unit()
        w.family.setCurrentIndex(w.family.findData("welink"))
        w.aa_cluster.setCurrentIndex(0)
        w.dpi.setValue(120)
        w.width.setValue(800)
        w.volume.setValue(12)
        self.assertIsNone(w.unit_list.currentData())
        w.select_unit(w.unit_list.findData("Дом"))
        self.assertEqual((w.family.currentData(), w.transport.currentData()), ("aa","listen"))
        self.assertEqual((w.dpi.value(), w.width.value(), w.listen_port.value()), (250,1920,5289))
        self.assertEqual(w.aa_cluster.currentData(), "1280x720")
        self.assertEqual(w.volume.value(), 12)
        w.save_settings()
        w.units.clear()
        w.aa_cluster.setCurrentIndex(0)
        w.load_settings()
        self.assertEqual(w.unit_list.currentData(), "Дом")
        self.assertEqual(w.aa_cluster.currentData(), "1280x720")
        with patch.object(desktop.QMessageBox, "question", return_value=desktop.QMessageBox.Yes):
            w.delete_unit()
        self.assertFalse(w.units)

    def test_android_auto_cluster_popup_and_switch_to_carlife(self):
        from hu_lab.aa_cluster import AndroidAutoCluster, NAVIGATION
        from hu_lab.protocol import protobuf
        from tests.test_projection_receivers import keyframe
        w = self.window
        w.family.setCurrentIndex(w.family.findData('aa'))
        w.transport.setCurrentIndex(w.transport.findData('tcp'))
        w.host.setText('127.0.0.1')
        w.tabs.setCurrentIndex(w.hud_tab_index)
        self.assertTrue(w.cluster_video.isVisible())
        self.assertFalse(w.cluster.demo_button.isVisible())
        self.assertEqual(w.configuration().aa_cluster, 'off')
        w.aa_cluster.setCurrentIndex(w.aa_cluster.findData('800x480'))
        data = AndroidAutoCluster(w.configuration().aa_cluster)
        data.subscription(NAVIGATION, True)
        data.consume(NAVIGATION, 0x8003, protobuf(f1=1))
        data.consume(NAVIGATION, 0x8004, protobuf(f3=12, f5=3))
        data.consume(NAVIGATION, 0x8005, protobuf(f1=350))
        w.cluster.refresh(data, demo=False, android_auto=True)
        self.assertEqual(w.cluster.source.text(), 'Android Auto')
        self.assertEqual(w.cluster.maneuver.text(), 'Съезд № 3 с круга')
        data.video.reset(configured=True, session_id=1)
        data.video.receive(keyframe(800, 480))
        panel = w.cluster_video
        panel.refresh(data.video)
        self.assertTrue(panel.preview.isVisible())
        self.assertEqual(panel.preview.image.width(), 800)
        self.assertIsNone(w.video.image)
        panel.expand.click()
        w.cluster.expand.click()
        hud = w.cluster.hud
        w.tabs.setCurrentIndex(0)
        self.assertTrue(panel.separate.isVisible())
        self.assertTrue(hud.isVisible())
        self.assertEqual(hud.distance, '350 м')
        self.assertFalse(hud.icon.isNull())
        self.assertFalse(hud.grab().isNull())
        self.assertEqual(panel.separate.image.height(), 480)
        data.video.focus(False, user=True)
        panel.refresh(data.video)
        self.assertIsNone(panel.separate.image)
        self.assertEqual(panel.pause.text(), 'Продолжить')
        self.assertEqual(hud.distance, '350 м')
        data.video.focus(True, user=True)
        data.video.receive(keyframe(800, 480))
        panel.refresh(data.video)
        frame = panel.separate.image.cacheKey()
        data.consume(NAVIGATION, 0x8003, protobuf(f1=2))
        w.cluster.refresh(data, demo=False, android_auto=True)
        self.assertEqual(panel.separate.image.cacheKey(), frame)
        self.assertIsNone(hud.icon)
        self.assertFalse(hud.distance)
        self.assertTrue(hud.isVisible())
        w.family.setCurrentIndex(w.family.findData('carlife'))
        w.tabs.setCurrentIndex(w.hud_tab_index)
        self.assertFalse(panel.separate.isVisible())
        self.assertFalse(hud.isVisible())
        self.assertFalse(panel.isVisible())
        self.assertTrue(w.cluster.demo_button.isVisible())
        self.assertEqual(w.cluster.source.text(), 'Отключено')

    def test_in_session_cluster_choice_is_pending_until_reconnect(self):
        from hu_lab.aa_cluster import AndroidAutoCluster
        w = self.window
        w.family.setCurrentIndex(w.family.findData('aa'))
        w.transport.setCurrentIndex(w.transport.findData('tcp'))
        w.host.setText('127.0.0.1')
        w.tabs.setCurrentIndex(w.hud_tab_index)
        panel = w.cluster_video
        main_size = w.width.value(), w.height.value()
        self.assertEqual(panel.mode.accessibleName(), 'Разрешение приборки')
        self.assertEqual(panel.mode.count(), 11)
        current = AndroidAutoCluster('off').video
        panel.refresh(current)
        self.assertTrue(panel.mode.isVisible())
        self.assertFalse(panel.apply_mode.isVisible())
        panel.mode.setCurrentIndex(panel.mode.findData('1080x1920'))
        self.assertTrue(panel.apply_mode.isVisible())
        self.assertIsNone(current.size)
        self.assertEqual(w.configuration().aa_cluster, '1080x1920')
        self.assertEqual((w.width.value(), w.height.value()), main_size)
        with patch.object(w, 'connect_session') as connect:
            panel.apply_mode.click()
            connect.assert_called_once_with()
        panel.refresh(AndroidAutoCluster('1080x1920').video)
        self.assertFalse(panel.apply_mode.isVisible())
        panel.mode.setCurrentIndex(0)
        self.assertTrue(panel.apply_mode.isVisible())
        panel.refresh(None)
        self.assertFalse(panel.apply_mode.isVisible())

    def test_custom_cluster_size_round_trip_without_changing_primary(self):
        w = self.window
        w.family.setCurrentIndex(w.family.findData("aa"))
        w.transport.setCurrentIndex(w.transport.findData("tcp"))
        w.host.setText("127.0.0.1")
        w.tabs.setCurrentIndex(w.hud_tab_index)
        panel = w.cluster_video
        main = w.width.value(), w.height.value()
        self.assertFalse(panel.dimensions.isVisible())
        panel.mode.setCurrentIndex(panel.mode.findData("custom"))
        self.assertTrue(panel.map_width.isVisible() and panel.map_height.isVisible())
        panel.map_width.setValue(1560)
        panel.map_height.setValue(540)
        self.assertEqual(w.configuration().aa_cluster, "1560x540")
        self.assertIn("1920 × 1080", panel.status.text())
        with patch.object(desktop.QInputDialog, "getText", return_value=("Карта", True)):
            w.save_unit()
        panel.set_mode("off")
        self.assertFalse(panel.dimensions.isVisible())
        self.assertEqual(w.configuration().aa_cluster, "off")
        w.select_unit(w.unit_list.findData("Карта"))
        self.assertEqual(panel.mode.currentData(), "custom")
        self.assertEqual((panel.map_width.value(), panel.map_height.value()), (1560, 540))
        w.save_settings()
        panel.set_mode("1280x720")
        self.assertEqual((panel.map_width.value(), panel.map_height.value()), (1280, 720))
        self.assertIsNone(w.unit_list.currentData())
        w.load_settings()
        self.assertEqual(w.configuration().aa_cluster, "1560x540")
        self.assertEqual(w.unit_list.currentData(), "Карта")
        panel.map_width.setValue(800)
        panel.map_height.setValue(480)
        self.assertEqual(panel.mode.currentData(), "800x480")
        self.assertEqual((w.width.value(), w.height.value()), main)

    def test_custom_map_invalid_edit_preserves_live_session_and_last_valid_size(self):
        from hu_lab.aa_cluster import AndroidAutoCluster
        w = self.window
        w.family.setCurrentIndex(w.family.findData('aa'))
        w.transport.setCurrentIndex(w.transport.findData('tcp'))
        w.host.setText('127.0.0.1')
        w.tabs.setCurrentIndex(w.hud_tab_index)
        panel = w.cluster_video
        video = AndroidAutoCluster("1280x480").video
        panel.set_mode(video.mode)
        panel.refresh(video)
        self.assertFalse(panel.apply_mode.isVisible())
        panel.map_width.setValue(1235)
        self.assertTrue(panel.size_error.isVisible())
        self.assertFalse(panel.apply_mode.isVisible())
        self.assertEqual(w.unit_settings()['aa_cluster'], '1280x480')
        with self.assertRaisesRegex(ValueError, 'чётными'):
            w.configuration()
        with patch.object(w, 'connect_session') as connect, patch.object(w, 'disconnect_session') as disconnect:
            w.reconnect_session()
            connect.assert_not_called()
            disconnect.assert_not_called()
        panel.map_width.setValue(1234)
        self.assertFalse(panel.size_error.isVisible())
        self.assertTrue(panel.apply_mode.isVisible())
        self.assertEqual(w.configuration().aa_cluster, "1234x480")
        self.assertEqual(video.size, (1280, 480))

    def test_all_hsd_protocols_have_clear_endpoint_selection(self):
        w = self.window
        self.assertEqual(set(desktop.FAMILIES), {"carbit","aa","carlife","hicar","iccoa","welink","erya","carplay"})
        for protocol, modes in desktop.MODES.items():
            w.family.setCurrentIndex(w.family.findData(protocol))
            for mode in modes:
                w.transport.setCurrentIndex(w.transport.findData(mode))
                self.assertEqual(w.transport.currentData(), mode)
                self.assertTrue(w.wifi_hint.text())
                self.assertEqual(not w.local_group.isHidden(), protocol != "carlife" and mode in ("ncm","listen","wifi"))
                self.assertEqual(not w.tcp_group.isHidden(), mode == "tcp")
                if mode == "tcp" and protocol == "aa":
                    w.host.setText("192.0.2.3")
                    config = w.configuration()
                    self.assertEqual((config.host,config.port), ("192.0.2.3",5277))
                if mode == "listen" and protocol == "aa":
                    self.assertEqual(w.listen_port.value(), 5288)

    def test_carplay_waits_for_a_window_and_does_not_claim_a_usb_stream(self):
        if 'iphone' not in desktop.MODES['carplay']:
            self.skipTest("Device Hub requires a Mac")
        w = self.window
        hub = Path('/Applications/Xcode.app/Contents/Applications/DeviceHub.app')
        with patch('hu_lab.desktop_carplay.find_simulator', return_value=hub), \
                patch('hu_lab.desktop_carplay.permissions', return_value=3), \
                patch.object(desktop, 'WindowStream') as stream, \
                patch.object(desktop, 'launch_simulator') as launch, patch.object(desktop, 'create_client') as create:
            w.family.setCurrentIndex(w.family.findData("carplay"))
            self.assertEqual(w.transport.currentData(), 'iphone')
            self.assertTrue(w.iphone_page.isVisible())
            self.assertFalse(w.local_group.isVisible() or w.video.isVisible() or w.peer_ip.isVisible())
            self.assertFalse(w.navigation.isVisible())
            w.connect_action.trigger()
            self.wait_for(lambda: not w.busy)
            launch.assert_called_once_with(hub, background=True)
            create.assert_not_called()
            self.assertIsNone(w.client)
            self.assertEqual(w.report()['state'], 'WAITING_WINDOW')
            self.assertEqual(w.report()['window_frames'], 0)
            self.assertTrue(w.report()['launched'])
            w.transport.setCurrentIndex(w.transport.findData('listen'))
            stream.return_value.close.assert_called_once()
            self.assertFalse(w.iphone_page.capture_timer.isActive())
            self.assertTrue(w.navigation.isVisible() and w.peer_ip.isVisible())
            self.assertTrue(w.video.isVisible())
            self.assertEqual(w.connect_button.text(), 'Ждать AirPlay')
            self.assertEqual(w.listen_port.value(), 7000)
            w.peer_ip.setText('192.0.2.61')
            w.listen_port.setValue(7111)
            w.transport.setCurrentIndex(w.transport.findData('iphone'))
            w.transport.setCurrentIndex(w.transport.findData('listen'))
            self.assertEqual((w.peer_ip.text(), w.listen_port.value()), ('192.0.2.61',7111))

    def test_carplay_denied_screen_never_launches_or_requests_without_a_click(self):
        if 'iphone' not in desktop.MODES['carplay']:
            self.skipTest("Device Hub requires a Mac")
        w = self.window
        hub = Path('/Applications/DeviceHub.app')
        with patch('hu_lab.desktop_carplay.find_simulator', return_value=hub), \
                patch('hu_lab.desktop_carplay.permissions', return_value=0) as access, \
                patch.object(desktop, 'WindowStream') as stream, \
                patch.object(desktop, 'launch_simulator') as launch:
            w.family.setCurrentIndex(w.family.findData('carplay'))
            w.connect_button.click()
            self.assertIn('запись экрана', w.report()['error'])
            self.assertTrue(all(call.args == (0,) for call in access.call_args_list))
            w.iphone_page.screen.click()
            access.assert_called_with(1)
            w.iphone_page.control.click()
            access.assert_called_with(2)
            launch.assert_not_called()
            stream.assert_not_called()

    def test_carplay_preview_requires_first_frame_and_cleans_up_on_loss(self):
        if 'iphone' not in desktop.MODES['carplay']:
            self.skipTest("Device Hub requires a Mac")
        w = self.window
        hub = Path('/Applications/DeviceHub.app')
        with patch('hu_lab.desktop_carplay.find_simulator', return_value=hub), \
                patch('hu_lab.desktop_carplay.permissions', return_value=1), \
                patch.object(desktop, 'WindowStream') as factory, patch.object(desktop, 'launch_simulator'):
            w.family.setCurrentIndex(w.family.findData('carplay'))
            stream = factory.return_value
            stream.windows.return_value = [[2, 'Device Hub', 920, 600], [3, 'CarPlay', 800, 480]]
            stream.place.return_value = 0
            stream.title_fraction.return_value = 0
            image = desktop.QImage(800, 480, desktop.QImage.Format_RGB32)
            image.fill(Qt.black)
            stream.read.side_effect = [None, None, image, RuntimeError('Окно закрыто')]
            w.connect_button.click()
            self.wait_for(lambda: not w.busy)
            page = w.iphone_page
            page.capture_timer.stop()
            page.capture()
            stream.start.assert_called_once_with(3)
            page.capture_timer.stop()
            page.capture()
            self.assertEqual(w.report()['state'], 'WAITING_FRAME')
            self.assertFalse(page.view.isVisible())
            page.capture()
            self.assertEqual(w.report()['state'], 'DISPLAYING')
            self.assertEqual(w.report()['window_frames'], 1)
            self.assertIn('Только просмотр', page.caption.text())
            page.send_mouse(0, .5, .5)
            stream.mouse.assert_not_called()
            page.capture()
            self.assertEqual(w.report()['state'], 'IDLE')
            self.assertIn('закрыто', w.report()['error'])
            self.assertIsNone(page.view.image)
            self.assertFalse(page.capture_timer.isActive())
            stream.close.assert_called_once()

    def test_carplay_missing_tools_and_failed_launch_are_visible(self):
        if 'iphone' not in desktop.MODES['carplay']:
            self.skipTest("Device Hub requires a Mac")
        w = self.window
        with patch('hu_lab.desktop_carplay.find_simulator', return_value=None) as find, \
                patch('hu_lab.desktop_carplay.permissions', return_value=3), \
                patch.object(desktop, 'launch_simulator', side_effect=RuntimeError('Ошибка проверки Apple')) as launch:
            w.family.setCurrentIndex(w.family.findData("carplay"))
            w.connect_button.click()
            self.assertIn('не найден', w.error_label.text())
            find.return_value = Path('/Applications/CarPlay Simulator.app')
            w.connect_button.click()
            launch.assert_not_called()
            w.connect_button.click()
            self.wait_for(lambda: not w.busy)
            self.assertIn('Ошибка проверки Apple', w.report()['error'])
            self.assertFalse(w.report()['launched'])

    def test_carplay_iphone_profile_saves_its_own_airplay_port_across_restart(self):
        if 'iphone' not in desktop.MODES['carplay']:
            self.skipTest("Device Hub requires a Mac")
        w = self.window
        w.family.setCurrentIndex(w.family.findData("aa"))
        w.listen_port.setValue(5618)
        w.family.setCurrentIndex(w.family.findData("carplay"))
        self.assertEqual(w.unit_settings()['listen_port'], 7000)
        w.transport.setCurrentIndex(w.transport.findData("listen"))
        w.listen_port.setValue(7199)
        w.peer_ip.setText('192.0.2.3')
        w.transport.setCurrentIndex(w.transport.findData("iphone"))
        w.save_settings()
        restored = desktop.HeadUnitWindow(w.data_dir)
        try:
            self.assertEqual(restored.transport.currentData(), 'iphone')
            restored.transport.setCurrentIndex(restored.transport.findData("listen"))
            self.assertEqual((restored.listen_port.value(), restored.peer_ip.text()), (7199, '192.0.2.3'))
        finally:
            restored.close()
            self.assertFalse(restored.usb_scan_timer.isActive())
            dispose_qt_object(restored)

    def test_quick_demo_returns_to_active_hu_when_disconnected(self):
        w = self.window
        w.family.setCurrentIndex(w.family.findData("iccoa"))
        w.dpi.setValue(208)
        w.preview_demo()
        self.wait_for(lambda: w.video.image is not None)
        w.disconnect_session()
        self.wait_for(lambda: not w.busy and w.client is None)
        self.assertEqual((w.family.currentData(),w.dpi.value()), ("iccoa",208))

    def test_authenticated_profile_and_oem_preferences_survive_restart(self):
        window = self.window
        window.transport.setCurrentIndex(window.transport.findData('tcp'))
        window.protocol_profile.setCurrentIndex(window.protocol_profile.findData('carlife-3.1'))
        window.oem_channel.setText('assigned-channel')
        window.cuid.setText('chosen-cuid')
        window.require_encryption.setChecked(True)
        window.save_settings()
        window.protocol_profile.setCurrentIndex(0)
        window.require_encryption.setChecked(False)
        window.load_settings()
        config = window.configuration()
        self.assertEqual((config.profile, config.oem_channel, config.cuid, config.require_encryption),
                         ('carlife-3.1', 'assigned-channel', 'chosen-cuid', True))

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # The window schedules USB discovery on startup. Keep the entire test
        # independent of whether the host happens to have a phone attached.
        self.discovery = patch.object(desktop, "list_usb_devices", return_value=[])
        self.discover = self.discovery.start()
        self.addCleanup(self.discovery.stop)
        self.activity_backend = ActivityBackend()
        self.activity_patch = patch.object(desktop, "UserInitiatedActivity", side_effect=lambda *args, **kwargs:
            UserInitiatedActivity(*args, **kwargs, platform="darwin", backend_factory=lambda: self.activity_backend))
        self.activity_patch.start()
        self.addCleanup(self.activity_patch.stop)
        self.window = desktop.HeadUnitWindow(Path(self.tmp.name))
        self.window.muted.setChecked(True)
        self.window.transport.setCurrentIndex(self.window.transport.findData("demo"))
        self.window.touch_profile.setCurrentIndex(self.window.touch_profile.findData("action3-multi"))
        self.window.width.setValue(320)
        self.window.height.setValue(240)
        self.window.fps.setValue(15)
        self.window.show()
        self.app.processEvents()
        self.wait_for(lambda: not self.window.busy)

    def tearDown(self):
        try:
            self.window.close()
            self.wait_for(lambda: not self.window.isVisible() and not self.window.busy, 12)
            dispose_qt_object(self.window)
        finally:
            self.tmp.cleanup()

    def wait_for(self, condition, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            QTest.qWait(10)
        client = self.window.client
        self.fail(f"GUI condition timed out: busy={self.window.busy}; "
                  f"state={client.session.state if client else None}; "
                  f"client_error={client.error if client else None}; "
                  f"ui_error={self.window.error_label.text()}")

    def test_owner_wait_displays_app_and_cancel_releases_connection_worker(self):
        window = self.window
        window.transport.setCurrentIndex(window.transport.findData('usb'))
        window.usb_devices.clear()
        window.usb_devices.addItem('USB', dict(bus=1, ports=[2], vid=0x18d1, pid=0x2d01, address=2))
        def held(*args, on_claim_wait, cancel, **kwargs):
            on_claim_wait('pid 123, livi-helperd')
            if not cancel.wait(4):
                raise RuntimeError('Cancellation did not reach the USB worker')
            raise InterruptedError('USB connection cancelled')
        with patch.object(desktop, 'create_client', side_effect=held):
            window.connect_session()
            self.wait_for(lambda: 'Завершите LIVI' in window.error_label.text())
            self.assertEqual(window.disconnect_button.text(), 'Отменить')
            window.disconnect_button.click()
            self.wait_for(lambda: not window.busy)
        self.assertIsNone(window.client)
        self.assertTrue(window.connect_button.isEnabled())
        self.assertEqual(window.last_report['connection_failure']['reason'], 'cancelled')
        self.assertTrue(window.error_label.isHidden())

    def start_demo(self):
        QTest.mouseClick(self.window.connect_button, Qt.LeftButton)
        self.wait_for(lambda: self.window.client is not None and
                      self.window.client.decoded_frames >= 4 and
                      self.window.video.transform is not None)
        self.assertIsNone(self.window.client.error)
        self.assertIsNone(self.window.demo.error)
        self.assertTrue(self.window.audio.muted)
        return self.window.client, self.window.demo

    def select_tab(self, title):
        index = next(n for n in range(self.window.tabs.count())
                     if self.window.tabs.tabText(n) == title)
        QTest.mouseClick(self.window.tabs, Qt.LeftButton,
                         pos=self.window.tabs.tabRect(index).center())
        self.app.processEvents()

    def test_header_selection_survives_discovery_and_usb_connect_enables_aoa(self):
        window = self.window
        normal = dict(bus=1, ports=[2, 3], vid=0x1234, pid=0x5678, address=4)
        accessory = dict(bus=1, ports=[2, 4], vid=0x18d1, pid=0x2d00, address=5)
        rows = [dict(identity=normal, label="Selected phone", desktop_supported=False),
                dict(identity=accessory, label="Other accessory", desktop_supported=True)]
        self.discover.return_value = rows
        window.transport.setCurrentIndex(window.transport.findData("usb"))
        window.refresh_usb()
        self.wait_for(lambda: not window.busy)
        window.usb_devices.setCurrentIndex(0)
        self.discover.return_value = list(reversed(rows))
        QTest.mouseClick(window.scan_button, Qt.LeftButton)
        self.wait_for(lambda: not window.busy)
        self.assertEqual(window.usb_devices.currentData(), normal)
        self.assertTrue(window.header.isAncestorOf(window.usb_devices))
        self.assertTrue(window.usb_devices.isVisible())
        self.assertFalse(window.tcp_group.isVisible())
        # Accessory mode is unconditional; the separate optional AOA 2.0 HID
        # keyboard checkbox must not reintroduce a switch for USB transport.
        self.assertFalse(any("AOA" in box.text() for box in window.findChildren(QCheckBox)))
        self.assertFalse(hasattr(window, "aoa_start"))
        # Capture the connection boundary, never acquire a physical USB device.
        with patch.object(desktop, "create_client", side_effect=RuntimeError("Synthetic USB stop")) as create:
            for identity in (normal, accessory):
                window.usb_devices.setCurrentIndex(window.usb_devices.findData(identity))
                QTest.mouseClick(window.connect_button, Qt.LeftButton)
                self.wait_for(lambda: not window.busy)
                config = create.call_args.args[0]
                self.assertEqual(config.usb_identity.ports, tuple(identity["ports"]))
                self.assertEqual(config.usb_identity.address, identity["address"])
                self.assertTrue(config.aoa_start)
                self.assertEqual(config.transport, "usb")
                self.assertIsNone(window.client)
                self.assertFalse(window.activity.snapshot()["active"])
        self.assertEqual(self.activity_backend.ended, self.activity_backend.begun)
        self.assertEqual(self.activity_backend.released, self.activity_backend.begun)

    def test_usb_refresh_preserves_physical_port_after_aoa_reenumeration(self):
        window = self.window
        before = dict(bus=1, ports=[2, 3], vid=0x1234, pid=0x5678, address=4)
        after = dict(bus=1, ports=[2, 3], vid=0x18d1, pid=0x2d00, address=9)
        other = dict(bus=1, ports=[2, 4], vid=0x18d1, pid=0x2d00, address=5)
        window.transport.setCurrentIndex(window.transport.findData("usb"))
        window.usb_devices.clear()
        window.usb_devices.addItem("Selected device before AOA", before)
        self.discover.return_value = [
            dict(identity=other, label="Other accessory sorted first", desktop_supported=True),
            dict(identity=after, label="Selected port after AOA", desktop_supported=True)]
        with patch.object(desktop, "create_client") as create:
            QTest.mouseClick(window.scan_button, Qt.LeftButton)
            self.wait_for(lambda: not window.busy and not window.pending)
            self.assertEqual(window.usb_devices.currentData(), after)
            config = window.configuration()
            self.assertEqual(config.usb_identity.ports, (2, 3))
            self.assertEqual((config.usb_identity.vid, config.usb_identity.pid,
                              config.usb_identity.address), (0x18d1, 0x2d00, 9))
            create.assert_not_called()

    def test_usb_refresh_preserves_verified_serial_for_reconnect_until_operator_reselects(self):
        window = self.window
        window.transport.setCurrentIndex(window.transport.findData("usb"))
        selected = dict(bus=1, ports=[2], vid=0x18d1, pid=0x2d01, address=1)
        window.usb_devices.clear()
        window.usb_devices.addItem("Verified phone", dict(selected, serial_sha256="b" * 64))
        self.discover.return_value = []
        window.refresh_usb()
        self.wait_for(lambda: not window.busy and not window.pending)
        self.assertIsNone(window.usb_devices.currentData())
        self.discover.return_value = [dict(identity=dict(selected, address=2),
                                           label="AOA", desktop_supported=True)]
        window.refresh_usb()
        self.wait_for(lambda: not window.busy and not window.pending)
        pinned = window.configuration().usb_identity
        self.assertEqual((pinned.address, pinned.serial_sha256), (2, "b" * 64))
        window.usb_devices.activated.emit(window.usb_devices.currentIndex())
        self.assertEqual(window.configuration().usb_identity.serial_sha256, "")

    def test_usb_refresh_missing_selected_port_never_selects_another_accessory(self):
        window = self.window
        selected = dict(bus=1, ports=[2, 3], vid=0x18d1, pid=0x2d00, address=4)
        returned = dict(selected, address=11)
        other = dict(bus=1, ports=[2, 4], vid=0x18d1, pid=0x2d00, address=5)
        other_row = dict(identity=other, label="Other accessory", desktop_supported=True)
        window.transport.setCurrentIndex(window.transport.findData("usb"))
        window.usb_devices.clear()
        window.usb_devices.addItem("Selected accessory", selected)
        self.discover.return_value = [other_row]
        with patch.object(desktop, "create_client") as create:
            for _ in range(2):
                QTest.mouseClick(window.scan_button, Qt.LeftButton)
                self.wait_for(lambda: not window.busy and not window.pending)
                self.assertIsNone(window.usb_devices.currentData())
                self.assertGreaterEqual(window.usb_devices.findData(other), 0)
                with self.assertRaisesRegex(ValueError, "обновите список USB"):
                    window.configuration()
            self.discover.return_value = [other_row,
                dict(identity=returned, label="Selected accessory returned", desktop_supported=True)]
            QTest.mouseClick(window.scan_button, Qt.LeftButton)
            self.wait_for(lambda: not window.busy and not window.pending)
            self.assertEqual(window.usb_devices.currentData(), returned)
            create.assert_not_called()

    def test_usb_connection_failure_refreshes_discovery_once_without_retry(self):
        window = self.window
        before = dict(bus=1, ports=[2, 3], vid=0x1234, pid=0x5678, address=4)
        after = dict(bus=1, ports=[2, 3], vid=0x18d1, pid=0x2d00, address=9)
        other = dict(bus=1, ports=[2, 4], vid=0x18d1, pid=0x2d00, address=5)
        window.transport.setCurrentIndex(window.transport.findData("usb"))
        window.usb_devices.clear()
        window.usb_devices.addItem("Selected device", before)
        self.discover.return_value = [
            dict(identity=other, label="Other accessory", desktop_supported=True),
            dict(identity=after, label="Selected port re-enumerated", desktop_supported=True)]
        self.discover.reset_mock()
        with patch.object(desktop, "create_client", side_effect=RuntimeError("Synthetic USB connect failure")) as create:
            QTest.mouseClick(window.connect_button, Qt.LeftButton)
            self.wait_for(lambda: create.call_count == 1 and self.discover.call_count == 1
                          and not window.busy and not window.pending)
            # Process several additional normal UI ticks. Discovery must not
            # start a second connection or a scan loop after the failed worker.
            QTest.qWait(150)
            self.app.processEvents()
            create.assert_called_once()
            self.discover.assert_called_once_with()
            self.assertIsNone(window.client)
            self.assertFalse(window.busy)
            self.assertFalse(window.pending)
            self.assertEqual(window.usb_devices.currentData(), after)
            self.assertIn("Synthetic USB connect failure", window.error_label.text())
            self.assertFalse(window.activity.snapshot()["active"])
            self.assertEqual(create.call_args.args[0].usb_identity.address, 4)
            report = window.report()
            self.assertEqual(report['state'], 'CONNECTION_FAILED')
            self.assertEqual(report['connection_failure']['stage'], 'create_client')
            self.assertIsNone(report['connection_failure']['attempted_identity'])
            self.assertEqual(json.loads((window.last_run/'desktop-summary.json').read_text(encoding='utf-8')), report)

    def test_usb_failure_export_after_demo_is_the_new_pending_or_failed_attempt(self):
        from hu_lab.usb import USBError, USBIdentity, acquisition_stage
        window = self.window
        demo, _ = self.start_demo()
        window.disconnect_session()
        self.wait_for(lambda: window.client is None and not window.busy)
        self.assertTrue(window.report()['demo'])
        self.assertGreater(window.report()['decoded_frames'], 0)
        before = USBIdentity(3, (6,), 0x04e8, 0x6860, 2, 'private-serial-hash')
        after = USBIdentity(3, (6,), 0x18d1, 0x2d00, 7, 'private-serial-hash')
        window.transport.setCurrentIndex(window.transport.findData('usb'))
        original_create = desktop.create_client

        def exported():
            path = Path(self.tmp.name)/'exported.json'
            with patch.object(desktop.QFileDialog, 'getSaveFileName', return_value=(str(path),'JSON')):
                window.export_report()
            raw = path.read_text(encoding='utf-8')
            self.assertNotIn(demo.session_id, raw)
            self.assertNotIn('private-serial-hash', raw)
            return json.loads(raw)

        for stage, actual, transitioned in (('preflight_normal_open',before,False),
                                            ('post_aoa_accessory_open',after,True)):
            with self.subTest(stage=stage):
                entered, release = threading.Event(), threading.Event()
                window.usb_devices.clear()
                window.usb_devices.addItem('04e8:6860',dict(bus=3, ports=[6], vid=before.vid,
                    pid=before.pid, address=before.address, serial_sha256=before.serial_sha256))
                def create(config, output, **kwargs):
                    new = original_create(config, output, **kwargs)
                    def acquire():
                        entered.set()
                        if not release.wait(5):
                            raise RuntimeError('test did not release acquisition')
                        with acquisition_stage(stage, before, attempted_identity=actual,
                                               aoa_control_complete=transitioned):
                            raise USBError('open selected device', -5)
                    new.transport_factory = acquire
                    if not transitioned:
                        stop = new.stop
                        def cleanup_error():
                            stop()
                            raise OSError('synthetic secondary cleanup error')
                        new.stop = cleanup_error
                    return new

                with patch.object(desktop, 'create_client', side_effect=create):
                    window.connect_session()
                    try:
                        self.wait_for(entered.is_set)
                        pending = exported()
                        self.assertEqual(pending['state'], 'CONNECTING')
                        self.assertFalse(pending['demo'])
                        self.assertEqual(pending['selected_identity']['vid_pid'], '04e8:6860')
                        self.assertEqual(pending['decoded_frames'], 0)
                        self.assertIsNone(pending['session_id'])
                    finally:
                        release.set()
                    self.wait_for(lambda: not window.busy and not window.pending)
                report = exported()
                self.assertEqual(report['state'], 'CONNECTION_FAILED')
                self.assertEqual(report['attempt_id'], pending['attempt_id'])
                self.assertEqual(report['selected_identity'], pending['selected_identity'])
                self.assertNotEqual(report['session_id'], demo.session_id)
                self.assertEqual((report['backend'],report['transport'],report['demo'],report['decoded_frames']),
                                 ('DIRECT_USB_AOA','usb',False,0))
                self.assertEqual(report['error'], 'open selected device: libusb NOT_FOUND')
                self.assertGreaterEqual(report['elapsed_ms'], 0)
                self.assertGreaterEqual(report['failed_at'], report['started_at'])
                detail = report['connection_failure']
                self.assertEqual((detail['stage'],detail['code'],detail['name'],detail['operation']),
                                 (stage,-5,'NOT_FOUND','open selected device'))
                self.assertEqual(detail['selected_identity']['pid'], before.pid)
                self.assertEqual(detail['attempted_identity']['vid'], actual.vid)
                self.assertEqual(detail['attempted_identity']['address'], actual.address)
                self.assertEqual(detail['aoa_control_complete'], transitioned)
                self.assertNotIn('frame_wake', report)
                self.assertNotIn('sessions', report)
                self.assertIn('Обновите список', window.error_label.text())
                self.assertIn('после перехода' if transitioned else 'до перехода', window.error_label.text())
                self.assertIn(stage, window.log.toPlainText())
                self.assertIn('18d1:2d00' if transitioned else '04e8:6860', window.log.toPlainText())
                self.assertEqual(report, json.loads((window.last_run/'desktop-summary.json').read_text(encoding='utf-8')))
                core = json.loads((window.last_run/'summary.json').read_text(encoding='utf-8'))
                self.assertEqual((core['error'],core['state']), (report['error'],'ERROR'))
                self.assertEqual(bool(report['desktop_cleanup_errors']), not transitioned)
                self.assertEqual(window.history[0]['session_id'], demo.session_id)
                self.assertEqual(window.history[-1]['session_id'], report['session_id'])

    def test_post_aoa_wait_with_empty_timeout_does_not_claim_an_accessory_open(self):
        window = self.window
        window.transport.setCurrentIndex(window.transport.findData('usb'))
        selected = dict(bus=3, ports=[6], vid=0x04e8, pid=0x6860, address=2)
        window.usb_devices.clear()
        window.usb_devices.addItem('04e8:6860', selected)
        timeout = TimeoutError()
        timeout.connection_failure = dict(stage='post_aoa_wait', reason='timeout', selected_identity=selected,
            attempted_identity=None, aoa_control_complete=True, operation=None, code=None, name=None)
        with patch.object(desktop, 'create_client', side_effect=timeout):
            window.connect_session()
            self.wait_for(lambda: not window.busy and not window.pending)
        report = window.report()
        self.assertEqual(report['error'], 'TimeoutError')
        self.assertEqual(report['connection_failure']['message'], '')
        self.assertIsNone(report['connection_failure']['attempted_identity'])
        self.assertIn('аксессуар не обнаружен', window.error_label.text())
        self.assertEqual(json.loads((window.last_run/'desktop-summary.json').read_text(encoding='utf-8')), report)

    def test_empty_usb_picker_after_demo_exports_its_own_configuration_failure(self):
        window = self.window
        demo, _ = self.start_demo()
        window.disconnect_session()
        self.wait_for(lambda: window.client is None and not window.busy)
        previous = window.last_run
        self.assertGreater(window.report()['decoded_frames'], 0)
        window.transport.setCurrentIndex(window.transport.findData('usb'))
        window.usb_devices.clear()
        window.usb_devices.addItem('Выбранное устройство переподключается • обновите список', None)
        with patch.object(desktop, 'create_client') as create:
            QTest.mouseClick(window.connect_button, Qt.LeftButton)
            self.wait_for(lambda: not window.busy and not window.pending)
            create.assert_not_called()
        target = Path(self.tmp.name)/'empty-selection-export.json'
        with patch.object(desktop.QFileDialog, 'getSaveFileName', return_value=(str(target),'JSON')):
            window.export_report()
        raw = target.read_text(encoding='utf-8')
        report = json.loads(raw)
        self.assertNotIn(demo.session_id, raw)
        self.assertNotEqual(window.last_run, previous)
        self.assertEqual(report['attempt_id'], window.last_run.name)
        self.assertEqual((report['state'],report['transport'],report['backend'],report['demo'],report['decoded_frames']),
                         ('CONNECTION_FAILED','usb','DIRECT_USB_AOA',False,0))
        self.assertEqual(report['connection_failure']['stage'], 'configuration')
        self.assertIsNone(report['selected_identity'])
        self.assertIsNone(report['connection_failure']['attempted_identity'])
        self.assertIn('обновите список USB', window.error_label.text())
        self.assertEqual(json.loads((window.last_run/'desktop-summary.json').read_text(encoding='utf-8')), report)
        self.assertEqual(json.loads((previous/'desktop-summary.json').read_text(encoding='utf-8'))['session_id'], demo.session_id)
        self.assertEqual(len(self.activity_backend.begun), 1)

    def test_usb_refresh_without_port_path_requires_full_identity_match(self):
        window = self.window
        selected = dict(bus=1, ports=[], vid=0x1234, pid=0x5678, address=4)
        other = dict(bus=1, ports=[], vid=0x18d1, pid=0x2d00, address=5)
        other_row = dict(identity=other, label="Unrelated device without port path", desktop_supported=False)
        window.transport.setCurrentIndex(window.transport.findData("usb"))
        window.usb_devices.clear()
        window.usb_devices.addItem("Selected device without port path", selected)
        self.discover.return_value = [other_row]
        QTest.mouseClick(window.scan_button, Qt.LeftButton)
        self.wait_for(lambda: not window.busy and not window.pending)
        self.assertIsNone(window.usb_devices.currentData())
        self.discover.return_value = [other_row,
            dict(identity=selected, label="Exact selected identity", desktop_supported=False)]
        QTest.mouseClick(window.scan_button, Qt.LeftButton)
        self.wait_for(lambda: not window.busy and not window.pending)
        self.assertEqual(window.usb_devices.currentData(), selected)

    def test_usb_session_error_refreshes_after_cleanup_without_reconnecting(self):
        window = self.window
        selected = dict(bus=1, ports=[2, 3], vid=0x18d1, pid=0x2d00, address=4)
        returned = dict(selected, address=10)
        window.transport.setCurrentIndex(window.transport.findData("usb"))
        window.usb_devices.clear()
        window.usb_devices.addItem("Selected accessory", selected)
        # Construction is passive. Never start this client or call its USB
        # factory; only exercise GUI teardown after a synthetic worker error.
        client = desktop.create_client(window.configuration(), Path(self.tmp.name) / "failed-session")
        self.addCleanup(client.stop)
        self.assertIsNone(client.sock)
        client.error = "Synthetic established USB session failure"
        client.session.state = "ERROR"
        client.halt.set()
        window.client = client
        self.discover.return_value = [
            dict(identity=returned, label="Selected accessory returned", desktop_supported=True)]
        self.discover.reset_mock()
        with patch.object(desktop, "create_client") as create:
            window.tick()
            self.wait_for(lambda: client.stopped and window.client is None
                          and self.discover.call_count == 1 and not window.busy and not window.pending)
            QTest.qWait(150)
            self.app.processEvents()
            self.discover.assert_called_once_with()
            create.assert_not_called()
            self.assertIsNone(client.sock)
            self.assertEqual(window.usb_devices.currentData(), returned)
            self.assertEqual(window.history[-1]["error"], client.error)

    def test_tabs_keep_header_and_only_show_relevant_work_area(self):
        window = self.window
        self.assertTrue(window.video.isVisible())
        self.assertFalse(window.inspector.isVisible())
        self.assertEqual([window.tabs.tabText(i) for i in range(window.tabs.count())],
                         ["Экран", "Приборка и HUD", "Параметры ГУ", "Ввод", "Звук", "Диагностика"])
        for title, control in (("Приборка и HUD", window.cluster), ("Параметры ГУ", window.width),
                               ("Звук", window.volume)):
            self.select_tab(title)
            self.assertTrue(window.header.isVisible())
            self.assertTrue(window.video.isVisible())
            self.assertTrue(window.inspector.isVisible())
            self.assertTrue(control.isVisible())
            self.assertEqual(window.cluster.isVisible(), title == "Приборка и HUD")
            self.assertFalse(window.log.isVisible())
        self.select_tab("Диагностика")
        self.assertTrue(window.header.isVisible())
        self.assertTrue(window.log.isVisible())
        self.assertFalse(window.video.isVisible())
        self.assertFalse(window.inspector.isVisible())
        self.select_tab("Экран")
        self.assertTrue(window.video.isVisible())
        self.assertFalse(window.inspector.isVisible())
        self.assertFalse(window.log.isVisible())

    def test_cluster_demo_uses_wire_and_clears_on_disconnect(self):
        window = self.window
        self.select_tab("Приборка и HUD")
        self.assertTrue(window.cluster.isVisible())
        self.assertTrue(window.video.isVisible())
        self.assertTrue(window.inspector.isAncestorOf(window.cluster))
        self.assertEqual(window.cluster.distance.text(), "—")
        QTest.mouseClick(window.cluster.demo_button, Qt.LeftButton)
        self.wait_for(lambda: window.video.image is not None and window.cluster.song.text() == "Ночной рейс" and
                      window.cluster.road.text() == "Набережная")
        self.assertEqual(window.cluster.maneuver.text(), "Направо")
        self.assertIn("м", window.cluster.distance.text())
        self.assertEqual(window.cluster.artist.text(), "Городские огни")
        self.assertIn('Демо', window.cluster.source.text())
        window.disconnect_session()
        self.wait_for(lambda: window.client is None and not window.busy)
        self.assertEqual(window.cluster.distance.text(), "—")
        self.assertEqual(window.cluster.artist.text(), "")
        self.assertTrue(window.cluster.demo_button.isVisible())

    def test_saved_settings_restore_connection_and_shared_audio_controls(self):
        window = self.window
        window.transport.setCurrentIndex(window.transport.findData("tcp"))
        window.host.setText("127.0.0.2")
        window.port.setValue(8123)
        window.touch_profile.setCurrentIndex(window.touch_profile.findData("legacy-dual"))
        window.width.setValue(640); window.height.setValue(360); window.fps.setValue(24)
        window.fit.setCurrentIndex(window.fit.findData("crop"))
        window.rotation.setCurrentIndex(window.rotation.findData(90))
        window.header_volume.setValue(23)
        window.sound_enabled.setChecked(False)
        window.fallback.setChecked(False)
        window.close()
        self.wait_for(lambda: not window.isVisible() and not window.busy)
        dispose_qt_object(window)
        saved_path = Path(self.tmp.name) / "settings.json"
        saved = json.loads(saved_path.read_text())
        self.assertNotIn("aoa_start", saved)
        self.assertEqual(saved["profile"], "honda-v2")
        # A prior release could save both of these legacy choices.
        saved["profile"] = "v1"
        saved["aoa_start"] = False
        saved_path.write_text(json.dumps(saved))
        self.window = window = desktop.HeadUnitWindow(Path(self.tmp.name))
        window.show()
        self.wait_for(lambda: not window.busy)
        config = window.configuration()
        self.assertEqual((config.transport, config.host, config.port), ("tcp", "127.0.0.2", 8123))
        self.assertFalse(config.aoa_start)
        self.assertEqual((config.width, config.height, config.fps), (640, 360, 24))
        self.assertEqual((config.profile, config.touch_profile), ("honda-v2", "legacy-dual"))
        self.assertFalse(config.allow_mode_fallback)
        self.assertTrue(window.tcp_group.isVisible())
        self.assertFalse(window.usb_group.isVisible())
        self.assertEqual((window.volume.value(), window.header_volume.value()), (23, 23))
        self.assertEqual(window.header_volume_label.text(), "23%")
        self.assertTrue(window.muted.isChecked())
        self.assertFalse(window.sound_enabled.isChecked())
        self.assertEqual((window.fit.currentData(), window.rotation.currentData()), ("crop", 90))
        window.volume.setValue(31)
        window.muted.setChecked(False)
        self.assertEqual(window.header_volume.value(), 31)
        self.assertTrue(window.sound_enabled.isChecked())
        window.transport.setCurrentIndex(window.transport.findData("usb"))
        window.usb_devices.clear()
        window.usb_devices.addItem("Selected phone", dict(
            bus=1, ports=[2, 3], vid=0x1234, pid=0x5678, address=4))
        self.assertTrue(window.configuration().aoa_start)
        self.assertEqual(window.configuration().profile, "honda-v2")
        window.transport.setCurrentIndex(window.transport.findData("demo"))
        window.muted.setChecked(True)
        _, peer = self.start_demo()
        self.assertEqual([fields(p)[1] for msg,p in peer.commands if msg==HU_VERSION], [2])
        self.assertEqual(json.loads(saved_path.read_text())["profile"], "honda-v2")

    def test_wifi_discovery_manual_address_and_separate_persisted_settings(self):
        from hu_lab.wireless import WirelessPhone
        window = self.window
        window.transport.setCurrentIndex(window.transport.findData('wifi'))
        self.assertTrue(window.wifi_group.isVisible())
        self.assertTrue(window.wifi_hint.isVisible())
        self.assertFalse(window.tcp_group.isVisible())
        self.assertFalse(window.usb_group.isVisible())
        window.host.setText('127.0.0.2')
        window.port.setValue(8123)
        with patch.object(desktop, 'discover_phones', return_value=[WirelessPhone('192.0.2.10', 'CarLife beacon')]):
            window.refresh_wifi()
            self.wait_for(lambda: not window.busy)
        config = window.configuration().validate()
        self.assertEqual((config.transport, config.host, config.port), ('wifi', '192.0.2.10', 7240))
        self.assertFalse(config.aoa_start)
        self.assertIsNone(window.client)  # Discovery never opens a projection session.
        window.wifi_host.setEditText('192.0.2.11')
        with patch.object(desktop, 'discover_phones', return_value=[]):
            window.refresh_wifi()
            self.wait_for(lambda: not window.busy)
        self.assertEqual(window.wifi_host.currentText(), '192.0.2.11')
        window.save_settings()
        saved = json.loads((Path(self.tmp.name) / 'settings.json').read_text())
        self.assertEqual((saved['wifi_host'], saved['host'], saved['port']), ('192.0.2.11', '127.0.0.2', 8123))
        window.wifi_host.setEditText('')
        window.load_settings()
        self.assertEqual(window.configuration().host, '192.0.2.11')

    def test_wifi_failure_report_records_channel_without_past_demo(self):
        from hu_lab.wireless import WirelessConnectionError
        window = self.window
        window.transport.setCurrentIndex(window.transport.findData('wifi'))
        window.wifi_host.setEditText('192.0.2.12')
        failure = WirelessConnectionError('192.0.2.12', 3, 9240, ConnectionRefusedError('refused'), ['CMD', 'VIDEO'])
        with patch('hu_lab.wireless.TCP6Stream.connect', side_effect=failure):
            window.connect_session()
            self.wait_for(lambda: not window.busy)
        self.assertIsNone(window.client)
        self.assertEqual(window.last_report['transport'], 'wifi')
        self.assertEqual(window.last_report['backend'], 'TCP6_WIFI')
        self.assertFalse(window.last_report['demo'])
        detail = window.last_report['connection_failure']
        self.assertEqual((detail['stage'], detail['channel'], detail['port']), ('wireless_connect', 'MEDIA', 9240))
        self.assertIn('9240', window.error_label.text())
        self.assertIsNone(window.last_report['selected_identity'])

    def test_decoder_wakes_display_without_periodic_timer_and_disconnect_releases_activity(self):
        window = self.window
        first, peer = self.start_demo()
        self.assertTrue(window.activity.snapshot()["active"])
        before = window.video.index
        window.timer.stop()
        try:
            self.wait_for(lambda: window.video.index >= before + 3)
            self.assertGreater(window.frame_wake.snapshot()["consumed"], 0)
        finally:
            window.timer.start(33)
        for control in (window.transport, window.usb_devices, window.host, window.port):
            self.assertFalse(control.isEnabled())
        QTest.mouseClick(window.disconnect_button, Qt.LeftButton)
        self.wait_for(lambda: window.client is None and not window.busy)
        self.assertTrue(first.stopped)
        self.assertFalse(peer.thread.is_alive())
        self.assertFalse(window.activity.snapshot()["active"])
        self.assertEqual(self.activity_backend.ended, self.activity_backend.begun)
        self.assertEqual(self.activity_backend.released, self.activity_backend.begun)
        self.assertIsNone(window.video.image)
        saved_report = json.loads((first.output_dir / "desktop-summary.json").read_text(encoding="utf-8"))
        self.assertFalse(saved_report["macos_activity"]["active"])
        self.assertEqual(saved_report["macos_activity"]["status"], "closed")
        self.assertGreater(saved_report["frame_wake"]["consumed"], 0)
        self.assertTrue(window.connect_button.isEnabled())
        self.assertTrue(window.transport.isEnabled())
        second, _ = self.start_demo()
        self.assertIsNot(first, second)
        self.assertTrue(window.activity.snapshot()["active"])
        self.assertEqual(len(self.activity_backend.begun), 2)

    def test_activity_failure_is_diagnostic_and_does_not_prevent_streaming(self):
        window = self.window
        with patch.object(self.activity_backend, "begin", side_effect=RuntimeError("Synthetic activity failure")):
            client, _ = self.start_demo()
        self.assertFalse(window.activity.snapshot()["active"])
        self.assertIn("Synthetic activity failure", window.log.toPlainText())
        QTest.mouseClick(window.disconnect_button, Qt.LeftButton)
        self.wait_for(lambda: window.client is None and not window.busy)
        saved_report = json.loads((client.output_dir / "desktop-summary.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_report["macos_activity"]["status"], "failed")
        self.assertIn("Synthetic activity failure", saved_report["macos_activity"]["error"])
        self.assertGreater(saved_report["decoded_frames"], 0)
        self.assertFalse(saved_report["desktop_cleanup_errors"])

    def test_disconnect_marks_demo_closing_before_client_socket_shutdown(self):
        client, peer = self.start_demo()
        abort = threading.Event()
        send, stop = peer._send, client.stop
        error = OSError('Windows established connection aborted')
        error.winerror = 10053

        def send_until_close(*packets):
            if abort.is_set():
                raise error
            return send(*packets)

        def stop_client():
            # Emulate Windows aborting the peer's next socket operation while
            # the client closes, before disconnect calls DemoPeer.close().
            abort.set()
            peer.thread.join(2)
            self.assertFalse(peer.thread.is_alive())
            stop()

        with patch.object(peer, '_send', side_effect=send_until_close), \
                patch.object(client, 'stop', side_effect=stop_client):
            self.window.disconnect_session()
            self.wait_for(lambda: self.window.client is None and not self.window.busy)
        report = self.window.last_report
        self.assertGreater(report['decoded_frames'], 0)
        self.assertEqual(report['state'], 'DISCONNECTED')
        self.assertIsNone(report['error'])
        self.assertIsNone(report['demo_error'])
        self.assertFalse(report['desktop_cleanup_errors'])
        self.assertFalse(report['workers_alive'])

    def test_controls_reset_resize_reconnect_and_async_close(self):
        window = self.window
        first, peer = self.start_demo()
        QTest.mouseClick(window.video, Qt.LeftButton, pos=window.video.rect().center())
        self.wait_for(lambda: sum(message == ACTION3 for message, _ in peer.commands) >= 2)
        self.assertFalse(first.pending_touch)
        self.assertIsNone(peer.error)

        QTest.mouseClick(window.stream_buttons[1], Qt.LeftButton)
        self.wait_for(lambda: any(message == HARD_KEY and fields(payload).get(1) == 14
                                 for message, payload in peer.commands))

        QTest.mouseClick(window.pause_button, Qt.LeftButton)
        self.wait_for(lambda: first.session.state == "PAUSED" and
                      any(message == VIDEO_PAUSE for message, _ in peer.commands) and
                      not window.stream_buttons[0].isEnabled())
        self.assertFalse(window.stream_buttons[0].isEnabled())
        before = first.decoded_frames
        QTest.mouseClick(window.pause_button, Qt.LeftButton)
        self.wait_for(lambda: first.session.state == "STREAMING" and first.decoded_frames >= before + 3)

        self.select_tab("Параметры ГУ")
        generation, before = first.decoder_generation, first.decoded_frames
        QTest.mouseClick(window.reset_button, Qt.LeftButton)
        self.wait_for(lambda: any(message == VIDEO_RESET for message, _ in peer.commands)
                      and first.decoded_frames >= before + 3)
        self.assertEqual(first.decoder_generation, generation)
        self.assertIsNone(first.error)
        self.assertIsNone(peer.error)

        window.width.setValue(800)
        window.height.setValue(480)
        window.fps.setValue(20)
        QTest.mouseClick(window.apply_button, Qt.LeftButton)
        self.wait_for(lambda: window.client is not None and window.client is not first
                      and window.client.decoded_frames >= 3, 12)
        second = window.client
        self.assertEqual((second.session.width, second.session.height, second.session.fps), (800, 480, 20))
        self.assertTrue(first.stopped)
        self.assertTrue(peer.halt.is_set())
        self.assertFalse(peer.thread.is_alive())
        self.assertEqual(len(window.history), 1)
        self.assertIsNone(second.error)
        self.assertFalse(window.busy)

        window.close()
        self.wait_for(lambda: window.client is None and not window.busy and not window.isVisible(), 12)
        self.assertTrue(second.stopped)
        self.assertFalse(window.timer.isActive())
        self.assertTrue(window.audio.closed)
        self.assertEqual(len(window.history), 2)

    def test_close_while_connection_worker_is_pending_finishes_cleanup(self):
        window = self.window
        window.connect_session()
        self.assertTrue(window.busy)
        window.close()
        self.assertTrue(window.closing)
        self.wait_for(lambda: not window.busy and window.client is None and not window.isVisible(), 12)
        self.assertEqual(len(window.history), 1)
        self.assertFalse(window.pending)
        self.assertTrue(window.audio.closed)


if __name__ == "__main__":
    unittest.main()
