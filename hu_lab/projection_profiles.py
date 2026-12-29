"""Protocol capabilities shared by the UI and the transport layer. No Qt or codecs."""
from dataclasses import dataclass
import re
import sys

_MEDIA_KEYS = frozenset(("home", "back", "previous", "next", "play", "stop"))
# VideoCodecResolutionType values start at 1. Both displays use the same wire order.
AA_VIDEO_SIZES = ((800, 480), (1280, 720), (1920, 1080), (2560, 1440), (3840, 2160),
                  (720, 1280), (1080, 1920), (1440, 2560), (2160, 3840))
AA_CLUSTER_MODES = {"off": None, **{f"{w}x{h}": (w, h) for w, h in AA_VIDEO_SIZES}}
AA_CLUSTER_MIN = (160, 120)
AA_CLUSTER_MAX = 3840
_TRANSPORT_NAMES = {"usb": "USB", "wifi": "Wi-Fi", "tcp": "TCP", "demo": "Демо",
                    "ncm": "USB NCM", "listen": "TCP · стенд", "iphone": "iPhone · USB"}


def aa_video_mode(width, height):
    """Smallest AAP frame containing the panel, preserving its orientation."""
    for index, (w, h) in enumerate(AA_VIDEO_SIZES, 1):
        if (w >= h) == (width >= height) and w >= width and h >= height:
            return index, w, h
    raise ValueError("Размер экрана больше поддерживаемого Android Auto")


@dataclass(frozen=True)
class ClusterLayout:
    size: tuple[int, int]
    frame: tuple[int, int]
    resolution: int

    @property
    def margins(self):
        # AAP widthMargin and heightMargin are totals, not per-edge offsets.
        return self.frame[0] - self.size[0], self.frame[1] - self.size[1]


def aa_cluster_layout(mode):
    """The same 'off' or 'WxH' value is used by profiles, CLI and the receiver."""
    if mode == "off":
        return None
    if not isinstance(mode, str) or not re.fullmatch(r"[1-9][0-9]{2,3}x[1-9][0-9]{2,3}", mode):
        raise ValueError("Укажите разрешение приборки в формате 1024x600 или off.")
    w, h = map(int, mode.split("x"))
    if w % 2 or h % 2:
        raise ValueError("Ширина и высота приборки должны быть чётными.")
    if w < AA_CLUSTER_MIN[0] or h < AA_CLUSTER_MIN[1]:
        raise ValueError("Минимальный размер приборки — 160 × 120.")
    if min(w, h) > 2160 or max(w, h) > AA_CLUSTER_MAX:
        raise ValueError("Максимум для приборки — 3840 × 2160 или 2160 × 3840.")
    # HSD scales small panels up to a 240 px short edge, within a 3840 px desktop.
    if max(w, h) > 16 * min(w, h):
        raise ValueError("Для HSD соотношение сторон приборки должно быть не больше 16:1.")
    index, frame_w, frame_h = aa_video_mode(w, h)
    return ClusterLayout((w, h), (frame_w, frame_h), index)


@dataclass(frozen=True)
class ProjectionProfile:
    title: str
    modes: tuple[str, ...]
    accessory: tuple[str, ...] | None = None
    local_mode: str | None = None
    listen_port: int | None = None
    tcp_port: int | None = None
    contacts: int = 2
    dpi: bool = False
    keys: frozenset[str] = frozenset()
    needs_peer: bool = False
    projection_audio: bool = True

    def mode_title(self, mode):
        if self.needs_peer and mode == "listen":
            return "AirPlay · стенд"
        if self.local_mode == "listen" and self.tcp_port:
            if mode == "listen":
                return "Wi-Fi · ждать HSD"
            if mode == "tcp":
                return "Wi-Fi · к телефону"
        return _TRANSPORT_NAMES[mode]


PROFILES = {
    "carlife": ProjectionProfile("CarLife", ("usb", "wifi", "tcp", "demo"), tcp_port=7240, contacts=4),
    "carbit": ProjectionProfile("CarbitLink", ("wifi", "usb"),
        accessory=("Carbit", "CarbitDriverOversea", "CarbitLink", "1.0", "", "HSD"),
        local_mode="wifi", projection_audio=False),
    "welink": ProjectionProfile("WeLink", ("usb",),
        accessory=("Mapbar, Inc", "WeLink", "WeLink", "1.0", "", "HSD"), keys=_MEDIA_KEYS),
    "hicar": ProjectionProfile("Huawei HiCar", ("ncm",), local_mode="ncm",
        contacts=1, keys=frozenset(("home", "back"))),
    "aa": ProjectionProfile("Android Auto", ("listen", "tcp", "usb"),
        accessory=("Android", "Android Auto", "HSD HeadUnit", "1.0", "", "HSD"),
        local_mode="listen", listen_port=5288, tcp_port=5277, dpi=True, keys=_MEDIA_KEYS),
    "erya": ProjectionProfile("Car-Link / CarAuto", ("wifi", "usb"),
        accessory=("eryanet, INC.", "eryaglobal", "CarAuto", "1.0", "", "HSD"), local_mode="wifi"),
    "iccoa": ProjectionProfile("ICCOA Carlink", ("usb", "listen"),
        accessory=("ICCOA", "CarLink", "HSD HeadUnit", "1.0.0", "", ""),
        local_mode="listen", listen_port=57209, dpi=True, keys=_MEDIA_KEYS),
    "carplay": ProjectionProfile("CarPlay", ("iphone", "listen") if sys.platform == "darwin" else ("listen",), local_mode="listen",
        listen_port=7000, contacts=1, needs_peer=True),
}

FAMILIES = {key: profile.title for key, profile in PROFILES.items()}
MODES = {key: profile.modes for key, profile in PROFILES.items()}
ACCESSORIES = {key: profile.accessory for key, profile in PROFILES.items() if profile.accessory}
