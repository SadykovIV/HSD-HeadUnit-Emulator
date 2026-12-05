"""Tests for multi-language catalogs, locale detection, and live UI switching."""
import json
import os
from pathlib import Path
import string
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from hu_lab import i18n
from hu_lab.desktop_demo import DemoCluster
from hu_lab.locales import CATALOGS
from hu_lab.macos_activity import UserInitiatedActivity

try:
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from hu_lab import desktop
    from hu_lab.desktop_cluster import ClusterPage, distance_text, turn_info
except ImportError:
    desktop = None

from tests import dispose_qt_object


class CatalogTests(unittest.TestCase):
    def test_all_catalogs_share_identical_keys_and_format_fields(self):
        self.assertEqual(set(CATALOGS), set(i18n.SUPPORTED_LANGUAGES))
        base_keys = set(CATALOGS["ru"])
        formatter = string.Formatter()

        def placeholders(text):
            return sorted(name for _, name, _, _ in formatter.parse(text) if name is not None)

        for lang, catalog in CATALOGS.items():
            self.assertEqual(set(catalog), base_keys, f"Key mismatch for {lang}")
            for key, value in catalog.items():
                self.assertIsInstance(value, str)
                self.assertTrue(value.strip(), f"Empty translation for {lang}:{key}")
                self.assertEqual(
                    placeholders(value),
                    placeholders(CATALOGS["ru"][key]),
                    f"Format field mismatch for {lang}:{key}",
                )

    def test_normalize_language_handles_variants_and_fallbacks(self):
        cases = (
            ("ru_RU.UTF-8", "ru"),
            ("ru", "ru"),
            ("en_US.UTF-8", "en"),
            ("en-GB", "en"),
            ("zh_CN.UTF-8", "zh-CN"),
            ("zh-Hans-CN", "zh-CN"),
            ("zh_SG", "zh-CN"),
            ("zh", "zh-CN"),
            ("zh_TW.UTF-8", "zh-TW"),
            ("zh-Hant-TW", "zh-TW"),
            ("zh-HK", "zh-TW"),
            ("zh-MO", "zh-TW"),
            ("fr_FR.UTF-8", None),
            ("C", None),
            ("POSIX", None),
            ("", None),
            (None, None),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(i18n.normalize_language(raw), expected)

        self.assertEqual(i18n.normalize_language("auto", allow_auto=True), "auto")
        self.assertIsNone(i18n.normalize_language("auto", allow_auto=False))

    def test_detect_system_language_respects_locale_priority_and_en_fallback(self):
        with patch.dict(os.environ, {"LC_ALL": "zh_TW.UTF-8", "LANG": "en_US.UTF-8"}, clear=False):
            self.assertEqual(i18n.detect_system_language(), "zh-TW")

        with patch.dict(os.environ, {"LC_ALL": "C", "LC_MESSAGES": "", "LANG": "C.UTF-8"}, clear=False):
            with patch.object(i18n, "_windows_ui_language", return_value=[]), \
                 patch.object(i18n, "_macos_preferred_languages", return_value=["fr-FR", "zh-Hans-CN"]), \
                 patch.object(i18n, "_qt_ui_languages", return_value=[]), \
                 patch.object(i18n.locale, "getlocale", return_value=("C", "UTF-8")):
                self.assertEqual(i18n.detect_system_language(), "zh-CN")

        with patch.dict(os.environ, {"LC_ALL": "", "LC_MESSAGES": "", "LANG": "fr_FR.UTF-8"}, clear=False):
            with patch.object(i18n, "_windows_ui_language", return_value=[]), \
                 patch.object(i18n, "_macos_preferred_languages", return_value=["ja-JP"]), \
                 patch.object(i18n, "_qt_ui_languages", return_value=["de-DE"]), \
                 patch.object(i18n.locale, "getlocale", return_value=("fr_FR", "UTF-8")):
                self.assertEqual(i18n.detect_system_language(), "en")

    def test_demo_cluster_localizes_route_and_tracks(self):
        previous = i18n.get_language_preference()
        self.addCleanup(i18n.set_language, previous)

        expected = {
            "ru": ("Набережная", "Ночной рейс"),
            "en": ("Embankment Rd", "Night Drive"),
            "zh-CN": ("滨江路", "夜行航班"),
            "zh-TW": ("濱江路", "夜行航班"),
        }
        for lang, (road, title) in expected.items():
            i18n.set_language(lang)
            demo = DemoCluster()
            self.assertEqual(demo.route[0][1], road)
            self.assertEqual(demo.tracks[0][0], title)


@unittest.skipIf(desktop is None, "PySide6 and PyAV desktop extras are required")
class DesktopI18nTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.previous_lang = i18n.get_language_preference()
        self.addCleanup(i18n.set_language, self.previous_lang)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        discovery = patch.object(desktop, "list_usb_devices", return_value=[])
        discovery.start()
        self.addCleanup(discovery.stop)
        activity = patch.object(desktop, "UserInitiatedActivity", side_effect=lambda *args, **kwargs:
            UserInitiatedActivity(*args, **kwargs, platform="test"))
        activity.start()
        self.addCleanup(activity.stop)

    def _wait_for(self, condition, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            QTest.qWait(10)
        self.fail("Timed out waiting for Qt condition")

    def _create_window(self, **kwargs):
        window = desktop.HeadUnitWindow(Path(self.tmp.name), **kwargs)
        window.show()
        self.app.processEvents()
        self._wait_for(lambda: not window.busy)
        return window

    def _close_window(self, window):
        window.close()
        self._wait_for(lambda: not window.isVisible() and not window.busy, 12)
        dispose_qt_object(window)

    def test_auto_mode_uses_detected_system_language_on_first_launch(self):
        with patch.object(i18n, "detect_system_language", return_value="zh-TW"):
            window = self._create_window()
            try:
                self.assertEqual(i18n.get_language_preference(), "auto")
                self.assertEqual(i18n.get_language(), "zh-TW")
                self.assertEqual(window.language.currentData(), "auto")
                self.assertEqual(window.connect_button.text(), "連線")
                self.assertEqual(
                    [window.tabs.tabText(i) for i in range(window.tabs.count())],
                    ["螢幕", "儀表板與 HUD", "視訊", "輸入", "音訊", "診斷"],
                )
            finally:
                self._close_window(window)

    def test_live_language_switching_and_persistence(self):
        window = self._create_window(language="en")
        try:
            self.assertEqual(window.connect_button.text(), "Connect")
            self.assertEqual(window.cluster.demo_button.text(), "Start Cluster Demo")

            window.language.setCurrentIndex(window.language.findData("zh-CN"))
            self.app.processEvents()
            self.assertEqual(window.connect_button.text(), "连接")
            self.assertEqual(window.disconnect_button.text(), "断开")
            self.assertEqual(
                [window.tabs.tabText(i) for i in range(window.tabs.count())],
                ["屏幕", "仪表盘与 HUD", "视频", "输入", "音频", "诊断"],
            )
            self.assertEqual(window.cluster.demo_button.text(), "启动仪表盘演示")
            self.assertEqual(window.theme.itemText(0), "深色")

            window.language.setCurrentIndex(window.language.findData("zh-TW"))
            self.app.processEvents()
            self.assertEqual(window.connect_button.text(), "連線")
            self.assertEqual(window.disconnect_button.text(), "中斷連線")
            self.assertEqual(window.cluster.demo_button.text(), "啟動儀表板示範")
            self.assertEqual(distance_text(350), "350 公尺")
            self.assertEqual(turn_info(3)[1], "右轉")

            window.language.setCurrentIndex(window.language.findData("ru"))
            self.app.processEvents()
            self.assertEqual(window.connect_button.text(), "Подключить")
            self.assertEqual(distance_text(1500), "1,5 км")

            window.language.setCurrentIndex(window.language.findData("zh-CN"))
            self.app.processEvents()
        finally:
            self._close_window(window)

        saved = json.loads((Path(self.tmp.name) / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["language"], "zh-CN")

        # Re-open without explicit language override; verify saved language restores.
        i18n.set_language("en")
        reopened = self._create_window()
        try:
            self.assertEqual(reopened.language.currentData(), "zh-CN")
            self.assertEqual(i18n.get_language(), "zh-CN")
            self.assertEqual(reopened.connect_button.text(), "连接")
        finally:
            self._close_window(reopened)

    def test_cluster_page_retranslate(self):
        i18n.set_language("en")
        page = ClusterPage(lambda: None)
        self.addCleanup(page.close)
        self.assertEqual(page.demo_button.text(), "Start Cluster Demo")
        i18n.set_language("zh-CN")
        page.retranslate_ui()
        self.assertEqual(page.demo_button.text(), "启动仪表盘演示")
        self.assertEqual(page.source.text(), "未连接")


if __name__ == "__main__":
    unittest.main()
