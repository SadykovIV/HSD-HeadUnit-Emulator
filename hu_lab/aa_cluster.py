"""Android Auto instrument screen and independent navigation and playback services."""
import threading

import av

from .cluster import ClusterData, _image, _quantity, _text, _values
from .projection_profiles import aa_cluster_layout
from .protocol import ProtocolError
from .receiver import H264Decoder

NAVIGATION, PLAYBACK, CLUSTER = 8, 9, 21
MODULE = {NAVIGATION: "navigation", PLAYBACK: "music"}

# NavigationManeuver.NavigationType -> the HUD's CarLife turn IDs.
TURNS = {
    1: 23, 2: 1, 3: 14, 4: 16, 5: 8, 6: 2, 7: 7, 8: 3, 9: 6, 10: 4, 11: 5, 12: 5,
    13: 18, 14: 19, 15: 18, 16: 19, 17: 18, 18: 19, 19: 5, 20: 5,
    21: 11, 22: 12, 23: 11, 24: 12, 25: 20, 26: 21, 27: 13, 28: 15, 29: 1,
    30: 9, 31: 10, 32: 10, 33: 10, 34: 10, 35: 10, 36: 1, 37: 29, 38: 29,
    39: 24, 40: 24, 41: 24, 42: 24,
}
CLASSIC_TURNS = {1: 23, 2: 1, 6: 5, 11: 9, 12: 10, 13: 10, 14: 1, 16: 29, 17: 29, 19: 24}
SIDED_TURNS = {3: (8, 2), 4: (7, 3), 5: (6, 4), 7: (18, 19), 8: (11, 12),
               9: (20, 21), 10: (13, 15)}


def _nested(values, number):
    return _values(values.get((number, 2), b""))


class AndroidAutoCluster(ClusterData):
    def __init__(self, mode):
        super().__init__()
        self.video = ClusterVideo(mode)
        self.guidance = self.modern = False
        self.packets = dict.fromkeys(MODULE.values(), 0)

    def subscription(self, channel, active):
        with self.lock:
            name = MODULE[channel]
            self.subscriptions[name]["state"] = "active" if active else "stopped"
            setattr(self, name, None)
            if channel == NAVIGATION:
                self.guidance = self.modern = False
            self.revision += 1

    def consume(self, channel, op, body):
        with self.lock:
            if self.subscriptions[MODULE[channel]]["state"] != "active":
                return
            try:
                # NavigationState can contain several steps. Show the next one.
                values = _values(body, first=True)
                if channel == NAVIGATION:
                    self._navigation(op, values)
                elif op == 0x8003:
                    self.music = (dict(title=_text(values, 1), artist=_text(values, 2),
                                       album=_text(values, 3), artwork=_image(values, 4))
                                  if values else None)
                elif op == 0x8001 and _quantity(values, 1) == 1:  # STOPPED
                    self.music = None
                self.packets[MODULE[channel]] += 1
                self.revision += 1
            except ProtocolError:
                self.invalid_packets += 1

    def _navigation(self, op, values):
        if op == 0x8003:  # STATUS. Route lifetime is independent of the video window.
            self.guidance = _quantity(values, 1) == 1
            if not self.guidance:
                self.navigation = None
                self.modern = False
        elif not self.guidance:
            return
        elif op == 0x8006:  # STATE
            step = _nested(values, 1)
            if not step:
                self.navigation = None
                return
            maneuver = _nested(step, 1)
            kind = _quantity(maneuver, 1)
            self.navigation = dict(turn_id=TURNS.get(kind, 0), uturn_right=kind in (12, 20),
                                   road=_text(_nested(step, 2), 1), exit=_quantity(maneuver, 2))
            self.modern = True
        elif op == 0x8007 and self.navigation is not None:  # CURRENT_POSITION
            self.navigation["distance_m"] = _quantity(_nested(_nested(values, 1), 1), 1)
        elif not self.modern:
            # HSD sends both formats. Never replace a modern step with its legacy copy.
            if op == 0x8004:
                event, side = _quantity(values, 3), _quantity(values, 2)
                turn = CLASSIC_TURNS.get(event, 0)
                if event in SIDED_TURNS and side in (1, 2):
                    turn = SIDED_TURNS[event][side - 1]
                self.navigation = dict(turn_id=turn, uturn_right=event == 6 and side == 2,
                                       road=_text(values, 1), icon=_image(values, 4),
                                       exit=_quantity(values, 5))
            elif op == 0x8005 and self.navigation is not None:
                self.navigation["distance_m"] = _quantity(values, 1)

    def close(self):
        with self.lock:
            for channel in MODULE:
                self.subscription(channel, False)
            self.closed = True
            self.video.reset(configured=False)

    def summary(self):
        # No road, song, artwork or pixels in exported diagnostics.
        with self.lock:
            return dict(video=self.video.summary(), invalid_packets=self.invalid_packets, packets=dict(self.packets),
                        services={name: sub["state"] for name, sub in self.subscriptions.items()})


class ClusterVideo:
    """Only the AAP loop writes. Qt can read the last complete frame at its own rate."""
    def __init__(self, mode):
        self.mode = mode
        self.layout = aa_cluster_layout(mode)
        self.size = self.layout.size if self.layout else None
        self.lock = threading.Lock()
        self.configured = self.projected = self.paused = False
        self.session_id = None
        self.decoder = self.latest_frame = None
        self.decoded_frames = self.invalid_packets = self.acks = 0
        self.width = self.height = 0
        self.frame_width = self.frame_height = 0

    def reset(self, *, session_id=None, configured=None):
        with self.lock:
            if configured is not None:
                self.configured = configured
                self.paused = False
                self.projected = configured
            self.session_id = session_id
            self.latest_frame = self.decoder = None

    def focus(self, projected, *, user=False):
        with self.lock:
            if user:
                self.paused = not projected
            self.projected = projected and not self.paused
            if not self.projected:
                self.latest_frame = self.decoder = None
            return self.projected

    def _visible_pixels(self, rgb):
        plane = rgb.planes[0]
        actual = (rgb.width, rgb.height)
        if self.layout.frame == self.size or actual == self.size:
            return bytes(plane), rgb.width, rgb.height, plane.line_size
        if actual != self.layout.frame:
            raise ValueError("Размер кадра не совпадает с согласованным размером приборки")
        # HSD centers the panel in the negotiated frame. Retain only the visible
        # RGB rows, accounting for FFmpeg's row alignment and half of each margin.
        width, height = self.size
        dx, dy = self.layout.margins
        stride = plane.line_size
        offset = (dy // 2) * stride + (dx // 2) * 3
        row_size = width * 3
        source = memoryview(plane)
        pixels = b"".join(source[i:i + row_size] for i in range(offset, offset + height * stride, stride))
        return pixels, width, height, row_size

    def receive(self, data):
        if self.session_id is None or not self.projected or not self.layout:
            return
        try:
            if self.decoder is None:
                self.decoder = H264Decoder(self.layout.frame)
            for rgb in self.decoder.decode(data):
                pixels, width, height, stride = self._visible_pixels(rgb)
                with self.lock:
                    self.decoded_frames += 1
                    self.frame_width, self.frame_height = rgb.width, rgb.height
                    self.width, self.height = width, height
                    self.latest_frame = (pixels, width, height, stride, self.decoded_frames)
        except (ValueError, av.error.FFmpegError):
            # Recover at the next headers + IDR without tearing down MAIN or audio.
            with self.lock:
                self.invalid_packets += 1
                self.decoder = self.latest_frame = None

    def summary(self):
        with self.lock:
            return dict(mode=self.mode, configured=self.configured, started=self.session_id is not None,
                        paused=self.paused, projected=self.projected, decoded_frames=self.decoded_frames,
                        width=self.width, height=self.height, invalid_packets=self.invalid_packets,
                        frame_width=self.frame_width, frame_height=self.frame_height,
                        acks=self.acks)
