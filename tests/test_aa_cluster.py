"""Android Auto MAIN, optional CLUSTER and metadata use separate lifetimes."""
import asyncio
import json
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hu_lab import aa_receiver as aa
from hu_lab.aa_cluster import AndroidAutoCluster, CLUSTER, NAVIGATION, PLAYBACK
from hu_lab.desktop_session import DesktopConfig
from hu_lab.desktop_settings import normalize
from hu_lab.projection_profiles import aa_cluster_layout
from hu_lab.protocol import fields, protobuf
from hu_lab.receiver import ReceiverClient
from tests.test_projection_receivers import keyframe


class ClusterDataTests(unittest.TestCase):
    def setUp(self):
        self.cluster = AndroidAutoCluster("off")
        self.cluster.subscription(NAVIGATION, True)
        self.cluster.subscription(PLAYBACK, True)

    def test_metadata_independent_of_second_display_and_no_stale_turn(self):
        cluster = self.cluster
        cluster.consume(NAVIGATION, 0x8003, protobuf(f1=1))
        first = protobuf(f1=protobuf(f1=8), f2=protobuf(f1="Набережная"))
        last = protobuf(f1=protobuf(f1=39))
        cluster.consume(NAVIGATION, 0x8006, protobuf(f1=first) + protobuf(f1=last))
        cluster.consume(NAVIGATION, 0x8007, protobuf(f1=protobuf(f1=protobuf(f1=350))))
        # HSD sends a legacy copy as well. It must not replace the first step.
        cluster.consume(NAVIGATION, 0x8004, protobuf(f1="Другая", f2=1, f3=4))
        cluster.consume(NAVIGATION, 0x8005, protobuf(f1=99))
        nav = cluster.snapshot()["navigation"]
        self.assertEqual((nav["turn_id"], nav["road"], nav["distance_m"]), (3, "Набережная", 350))
        cluster.consume(PLAYBACK, 0x8003, protobuf(f1="Трек", f2="Группа", f3="Альбом", f4=b"cover"))
        cluster.consume(NAVIGATION, 0x8003, protobuf(f1=2))
        cluster.consume(NAVIGATION, 0x8006, protobuf(f1=first))
        self.assertIsNone(cluster.snapshot()["navigation"])
        self.assertEqual(cluster.snapshot()["music"]["artwork"], b"cover")
        cluster.consume(PLAYBACK, 0x8003, protobuf(f1="Новый"))
        self.assertEqual(cluster.snapshot()["music"]["artwork"], b"")
        cluster.consume(PLAYBACK, 0x8001, protobuf(f1=3))
        self.assertEqual(cluster.snapshot()["music"]["title"], "Новый")
        cluster.consume(PLAYBACK, 0x8001, protobuf(f1=1))
        self.assertIsNone(cluster.snapshot()["music"])

    def test_classic_guidance_rerouting_close_and_invalid_payloads(self):
        cluster = self.cluster
        cluster.consume(NAVIGATION, 0x8003, protobuf(f1=1))
        cluster.consume(NAVIGATION, 0x8004, protobuf(f1="Мост", f2=1, f3=4))
        cluster.consume(NAVIGATION, 0x8005, protobuf(f1=0))
        cluster.consume(NAVIGATION, 0x8006, protobuf(f1=b"\x80"))
        cluster.consume(PLAYBACK, 0x8003, b"\x0a\x7f")
        data = cluster.snapshot()
        self.assertEqual(data["invalid_packets"], 2)
        self.assertEqual(data["navigation"]["turn_id"], 7)
        self.assertEqual(data["navigation"]["distance_m"], 0)
        cluster.consume(NAVIGATION, 0x8003, protobuf(f1=3))
        self.assertIsNone(cluster.snapshot()["navigation"])
        cluster.consume(PLAYBACK, 0x8003, protobuf(f1="Трек", f4=b"x" * 32769))
        self.assertEqual(cluster.snapshot()["music"]["artwork"], b"")
        cluster.subscription(PLAYBACK, False)
        cluster.consume(PLAYBACK, 0x8003, protobuf(f1="Опоздал"))
        self.assertIsNone(cluster.snapshot()["music"])

    def test_discovery_modes_and_old_presets(self):
        cfg = DesktopConfig(profile="aa")
        self.assertEqual(normalize({"family": "aa"})["aa_cluster"], "off")
        self.assertEqual(normalize({"family": "aa", "aa_cluster": {}})["aa_cluster"], "off")
        with self.assertRaises(ValueError):
            DesktopConfig(profile="aa", aa_cluster="4k").validate()
        data = aa.discovery(cfg)
        self.assertIn(protobuf(f1=NAVIGATION, f8=protobuf(f1=500, f2=2)), data)
        self.assertIn(protobuf(f1=PLAYBACK, f9=b""), data)
        modes = ("800x480", "1280x720", "1920x1080", "2560x1440", "3840x2160",
                 "720x1280", "1080x1920", "1440x2560", "2160x3840")
        for resolution, mode in enumerate(modes, 1):
            self.assertEqual(normalize({"family": "aa", "aa_cluster": mode})["aa_cluster"], mode)
            offer = aa.discovery(DesktopConfig(profile="aa", aa_cluster=mode, dpi=220, fps=60))
            config = protobuf(f1=resolution, f2=2, f5=160, f10=3)
            service = protobuf(f1=CLUSTER, f3=protobuf(f1=3, f4=config, f6=1, f7=1))
            self.assertNotIn(service, data)
            self.assertIn(service, offer)

    def test_hud_preserves_u_turn_direction_for_both_aap_formats(self):
        for kind, right in ((11, False), (12, True), (19, False), (20, True)):
            cluster = self.cluster
            cluster.subscription(NAVIGATION, True)
            cluster.consume(NAVIGATION, 0x8003, protobuf(f1=1))
            cluster.consume(NAVIGATION, 0x8004, protobuf(f2=2 if right else 1, f3=6))
            self.assertEqual(cluster.snapshot()["navigation"]["uturn_right"], right)
            cluster.consume(NAVIGATION, 0x8006, protobuf(f1=protobuf(f1=protobuf(f1=kind))))
            nav = cluster.snapshot()["navigation"]
            self.assertEqual((nav["turn_id"], nav["uturn_right"]), (5, right))

    def test_portrait_cluster_keeps_its_own_axes(self):
        video = AndroidAutoCluster("720x1280").video
        video.reset(configured=True, session_id=1)
        video.receive(keyframe(1280, 720))
        self.assertIsNone(video.latest_frame)
        self.assertEqual(video.invalid_packets, 1)
        video.receive(keyframe(720, 1280))
        self.assertEqual(video.latest_frame[1:3], (720, 1280))

    def test_custom_map_margins_do_not_change_main_or_its_input(self):
        primary = dict(profile="aa", width=1920, height=720, dpi=210, fps=60)
        main_only = aa.discovery(DesktopConfig(**primary))
        for mode, resolution, dx, dy in (("1024x600", 2, 256, 120), ("1920x480", 3, 0, 600),
                                        ("600x1024", 6, 120, 256), ("1000x1000", 3, 920, 80),
                                        ("798x478", 1, 2, 2), ("3840x2160", 5, 0, 0)):
            with self.subTest(mode=mode):
                cfg = DesktopConfig(**primary, aa_cluster=mode)
                self.assertEqual(normalize({"family": "aa", "aa_cluster": mode})["aa_cluster"], mode)
                margins = dict(f3=dx, f4=dy) if dx or dy else {}
                video = protobuf(f1=resolution, f2=2, f5=160, f10=3, **margins)
                service = protobuf(f1=protobuf(f1=CLUSTER, f3=protobuf(f1=3, f4=video, f6=1, f7=1)))
                offer = aa.discovery(cfg)
                self.assertIn(service, offer)
                self.assertEqual(offer.replace(service, b""), main_only)

    def test_custom_sizes_reject_invalid_geometry_before_connect(self):
        for mode in ("", "custom", "1023x600", "1024x599", "0040x600", "160x118", "158x480",
                     "3842x2160", "2440x2440", "3500x120", "600x1024px", "9" * 8000, None, {}):
            with self.subTest(mode=str(mode)[:20]):
                with self.assertRaises(ValueError):
                    aa_cluster_layout(mode)
                with self.assertRaises(ValueError):
                    DesktopConfig(profile="aa", aa_cluster=mode).validate()
                self.assertEqual(normalize({"family": "aa", "aa_cluster": mode})["aa_cluster"], "off")

    def test_center_crop_uses_exact_pixels_and_respects_rgb_stride(self):
        video = AndroidAutoCluster("798x478").video
        # A one-pixel border on every side. Simulate a padded RGB plane.
        stride = 800 * 3 + 32
        source = bytearray(stride * 480)
        for y in range(1, 479):
            start = y * stride + 3
            source[start:start + 798 * 3] = bytes([y % 251 + 1, 90, 43]) * 798
        class Plane(bytearray):
            line_size = stride
        rgb = SimpleNamespace(planes=[Plane(source)], width=800, height=480)
        pixels, w, h, line = video._visible_pixels(rgb)
        self.assertEqual((w, h, line), (798, 478, 798 * 3))
        self.assertEqual(pixels, b"".join(bytes([y % 251 + 1, 90, 43]) * 798 for y in range(1, 479)))

    def test_decoder_accepts_full_frame_or_exact_panel_without_double_cropping(self):
        video = AndroidAutoCluster("1024x600").video
        for width, height in ((1280, 720), (1024, 600)):
            video.reset(configured=True, session_id=1)
            video.receive(keyframe(width, height))
            pixels, w, h, stride, index = video.latest_frame
            self.assertEqual((w, h), (1024, 600))
            self.assertEqual(len(pixels), h * stride)
            info = video.summary()
            self.assertEqual((info["frame_width"], info["frame_height"]), (width, height))
            self.assertEqual(info["invalid_packets"], 0)
        video.receive(keyframe(800, 480))
        self.assertIsNone(video.latest_frame)
        self.assertEqual(video.invalid_packets, 1)
        video.receive(keyframe(1280, 720))
        self.assertEqual(video.latest_frame[1:3], (1024, 600))


class ClusterWireTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = ReceiverClient(DesktopConfig(profile="aa", aa_cluster="800x480"),
                                     "unused", None, None, None)
        self.session = aa.AAP(self.client, None)
        self.cluster = self.client.session.cluster
        self.replies = []

    async def play(self, packets):
        async def send(ch, op, body=b"", control=False):
            self.replies.append((ch, op, body, control))
        self.session.receive = AsyncMock(side_effect=[*packets, (0, 0, 15, b"")])
        self.session.send = send
        await self.session.project()

    async def test_focus_order_independent_confirmation_and_report(self):
        main, second = keyframe(320, 240), keyframe(800, 480)
        await self.play([
            (0, 0, 5, b""), (aa.VIDEO, 0, 0x8000, b""),
            (aa.VIDEO, 0, 0x8001, protobuf(f1=10)), (aa.VIDEO, 0, 0x8007, protobuf(f2=1)),
            (aa.VIDEO, 0, 0, bytes(8) + main),
            (NAVIGATION, 4, 7, b""), (PLAYBACK, 4, 7, b""),
            (0, 0, 13, protobuf(f1=2)), (CLUSTER, 4, 7, b""), (CLUSTER, 0, 0x8000, b""),
            (CLUSTER, 0, 0x8001, protobuf(f1=20)), (CLUSTER, 0, 0, bytes(8) + second),
            (NAVIGATION, 0, 0x8003, protobuf(f1=1)), (NAVIGATION, 0, 0x8003, protobuf(f1=2)),
            (PLAYBACK, 0, 0x8003, protobuf(f1="Трек", f4=b"private-art")),
            (aa.VIDEO, 0, 0, bytes(8) + main),
        ])
        self.assertIn((NAVIGATION, 0x8001, b"", False), self.replies)
        self.assertIn((0, 14, protobuf(f1=2), False), self.replies)
        main_focus = [fields(body) for ch, op, body, _ in self.replies if ch == aa.VIDEO and op == 0x8008]
        self.assertEqual(main_focus, [{1: 1, 2: 0}])
        self.assertEqual([(op, fields(body)) for ch, op, body, _ in self.replies if ch == CLUSTER],
                         [(8, {1: 0}), (0x8008, {1: 4, 2: 1}), (0x8003, {1: 2, 2: 2, 3: 0}),
                          (0x8004, {1: 20, 2: 1})])
        self.assertEqual(self.replies.count((aa.VIDEO, 0x8004, protobuf(f1=10, f2=1), False)), 2)
        self.assertEqual(self.client.latest_frame[1:3], (320, 240))
        self.assertEqual(self.cluster.video.latest_frame[1:3], (800, 480))
        self.assertFalse(self.client.input_content_contains(400, 200))
        report = self.client.summary()
        self.assertEqual(report["decoded_frames"], 2)
        self.assertEqual(report["cluster"]["video"]["decoded_frames"], 1)
        self.assertNotIn("private-art", json.dumps(report))
        self.assertNotIn("Трек", json.dumps(report, ensure_ascii=False))

    async def test_bad_optional_video_cannot_change_main_or_leak_into_next_start(self):
        picture = keyframe(800, 480)
        await self.play([
            (CLUSTER, 0, 0x8000, b""), (CLUSTER, 0, 0x8001, protobuf(f1=5)),
            (CLUSTER, 0, 0, bytes(8) + b"bad frame"),
            (CLUSTER, 0, 0, bytes(8) + keyframe(1280, 720)),
            (CLUSTER, 0, 0, bytes(8) + picture),
            (CLUSTER, 0, 0x8002, b""), (CLUSTER, 0, 0, bytes(8) + picture),
            (CLUSTER, 0, 0x8001, protobuf(f1=6, f2=99)),
            (CLUSTER, 0, 0, bytes(8) + picture),
            (CLUSTER, 0, 0x8001, protobuf(f1=7)), (CLUSTER, 0, 0, bytes(8) + picture),
            (CLUSTER, 4, 9, b""), (aa.VIDEO, 0, 0, bytes(8) + keyframe()),
        ])
        self.assertEqual([fields(body)[1] for ch, op, body, _ in self.replies if ch == CLUSTER and op == 0x8004],
                         [5, 5, 5, 7])
        self.assertEqual(self.cluster.video.invalid_packets, 3)
        self.assertEqual(self.cluster.video.decoded_frames, 2)
        self.assertFalse(self.cluster.video.configured)
        self.assertIsNone(self.cluster.video.latest_frame)
        self.assertEqual(self.client.decoded_frames, 1)

    async def test_only_cluster_video_does_not_make_main_ready_and_pause_is_independent(self):
        session, video = self.session, self.cluster.video
        picture = bytes(8) + keyframe()
        session.send = AsyncMock()
        await session.cluster_packet(0x8000, b"")
        await session.cluster_packet(0x8001, protobuf(f1=15))
        await session.cluster_packet(0, picture)
        self.assertEqual(self.client.session.state, "CONNECTING")
        self.assertIsNone(self.client.latest_frame)
        self.assertEqual(video.decoded_frames, 1)
        await session.set_cluster_paused(True)
        await session.cluster_packet(0x8007, protobuf(f2=1))
        session.send.assert_awaited_with(CLUSTER, 0x8008, protobuf(f1=2, f2=0))
        await session.cluster_packet(0, picture)
        self.assertIsNone(video.latest_frame)
        await session.set_cluster_paused(False)
        session.send.assert_awaited_with(CLUSTER, 0x8008, protobuf(f1=4, f2=1))
        await session.cluster_packet(0, picture)
        self.assertEqual(video.decoded_frames, 2)
        self.cluster.close()
        self.assertIsNone(video.latest_frame)

    async def test_only_known_channels_allowed_and_disabled_video_refused(self):
        stream = asyncio.StreamReader()
        self.session.stream = SimpleNamespace(read=stream.readexactly)
        for channel in (CLUSTER, NAVIGATION, PLAYBACK, 19):
            stream.feed_data(struct.pack(">BBH", channel, 11, 3) + b"abc")
        for channel in (CLUSTER, NAVIGATION, PLAYBACK):
            self.assertEqual(await self.session.frame(), (channel, 11, None, b"abc"))
        with self.assertRaises(ValueError):
            await self.session.frame()
        self.client.session.cluster = AndroidAutoCluster("off")
        await self.play([(CLUSTER, 4, 7, b""), (CLUSTER, 0, 0x8000, b"")])
        self.assertEqual(self.replies, [(CLUSTER, 8, protobuf(f1=(1 << 64) - 5), True), (0, 16, b"", False)])
