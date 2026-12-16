"""Protocol capabilities shared by the UI and the transport layer. No Qt or codecs."""
from dataclasses import dataclass

_MEDIA_KEYS = frozenset(("home", "back", "previous", "next", "play", "stop"))
_TRANSPORT_NAMES = {"usb": "USB", "wifi": "Wi-Fi", "tcp": "TCP", "demo": "Демо",
                    "ncm": "USB NCM", "listen": "TCP · стенд"}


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
    "carplay": ProjectionProfile("CarPlay", ("listen",), local_mode="listen",
        listen_port=7000, contacts=1, needs_peer=True),
}

FAMILIES = {key: profile.title for key, profile in PROFILES.items()}
MODES = {key: profile.modes for key, profile in PROFILES.items()}
ACCESSORIES = {key: profile.accessory for key, profile in PROFILES.items() if profile.accessory}
