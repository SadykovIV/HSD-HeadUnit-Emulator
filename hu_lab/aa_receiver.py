"""Android Auto Projection receiver for HSD: AAP framing, mutual TLS and services."""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import ssl
import struct
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .aa_cluster import CLUSTER, NAVIGATION, PLAYBACK
from .projection_profiles import aa_cluster_layout, aa_video_mode
from .protocol import fields, protobuf, MEDIA, TTS, ProtocolError
from .receiver import Contacts, Listener, ProjectionStream
from .receiver_keys import private_file

VIDEO, MUSIC, GUIDANCE, INPUT = 1, 2, 3, 4
CHANNELS = frozenset((0, VIDEO, MUSIC, GUIDANCE, INPUT, NAVIGATION, PLAYBACK, CLUSTER))
NATIVE, PROJECTED_NO_INPUT = 2, 4
KEYS = dict(home=3, back=4, play=85, stop=86, next=87, previous=88)


def identity():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "HSD HeadUnit Emulator")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def display(cfg):
    return aa_video_mode(cfg.width, cfg.height)


def discovery(cfg):
    index, width, height = display(cfg)
    mode = protobuf(f1=index, f2=1 if cfg.fps > 30 else 2, f3=width - cfg.width, f4=height - cfg.height,
                    f5=cfg.dpi, f10=3)
    services = [protobuf(f1=VIDEO, f3=protobuf(f1=3, f4=mode))]
    for channel, kind, rate, count in ((MUSIC, 3, 48000, 2), (GUIDANCE, 1, 16000, 1)):
        services.append(protobuf(f1=channel, f3=protobuf(f1=1, f2=kind, f3=protobuf(f1=rate, f2=16, f3=count))))
    screen = protobuf(f1=width, f2=height, f3=1)
    services.append(protobuf(f1=INPUT, f4=protobuf(f1=bytes(KEYS.values()), f2=screen)))
    services.append(protobuf(f1=NAVIGATION, f8=protobuf(f1=500, f2=2)))  # ENUM
    services.append(protobuf(f1=PLAYBACK, f9=b""))
    layout = aa_cluster_layout(cfg.aa_cluster)
    if layout:
        # A separate display ID and explicit CLUSTER role. Input stays on MAIN (display 0).
        dx, dy = layout.margins
        margins = dict(f3=dx, f4=dy) if dx or dy else {}
        secondary = protobuf(f1=layout.resolution, f2=2, f5=160, f10=3, **margins)
        services.append(protobuf(f1=CLUSTER, f3=protobuf(f1=3, f4=secondary, f6=1, f7=1)))
    info = protobuf(f1="HSD", f2=cfg.unit_name, f3="2026", f5="HSD", f6=cfg.unit_name, f8="1")
    return b"".join(protobuf(f1=s) for s in services) + protobuf(f14=cfg.unit_name, f17=info)


class AAP:
    def __init__(self, client, stream):
        self.client, self.stream = client, stream
        self.incoming, self.outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.pending, self.sessions = {}, {}
        self.contacts = Contacts()
        self.write_lock = asyncio.Lock()

    async def frame(self):
        channel, flags, size = struct.unpack(">BBH", await self.stream.read(4))
        total = int.from_bytes(await self.stream.read(4), "big") if flags & 3 == 1 else None
        if channel not in CHANNELS or not size or flags & 0xf0 or (total is not None and not 2 <= total <= 8_500_000):
            raise ValueError("Недопустимый заголовок AAP")
        return channel, flags, total, await self.stream.read(size)

    async def plain(self, op, data):
        await self.stream.write(struct.pack(">BBHH", 0, 3, len(data) + 2, op) + data)

    async def expect(self, op):
        evidence = getattr(self.client.sock, "evidence", {})
        resumed = op == 2 and evidence.get("entry") == "ALREADY_ACCESSORY"
        skipped = 0
        while True:
            channel, flags, _, data = await self.frame()
            if not (resumed and flags & 8):
                break
            # AOA can retain encrypted fragments after an interrupted session.
            # Discard only before the version reply. TLS always starts afresh.
            skipped += 1
            if skipped > 64:
                raise ValueError("Android Auto продолжает прошлый сеанс. Отключите его в HSD и переподключите USB.")
            evidence["previous_aap_fragments"] = skipped
        if channel or flags != 3 or data[:2] != struct.pack(">H", op):
            raise ValueError("Ошибка согласования Android Auto")
        return data[2:]

    async def authorize(self):
        cfg = self.client.config
        directory = cfg.identity_dir or self.client.output_dir / "identity"
        self.client.stage("WAIT_VERSION", "Android Auto · версия AAP")
        await self.plain(1, struct.pack(">HH", 1, 6))
        version = await self.expect(2)
        if len(version) < 6 or version[:2] != b"\0\1" or version[4:6] != b"\0\0":
            raise ValueError("Телефон отклонил версию AAP")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
        # The phone is a local accessory without a DNS name. Pin its certificate on first use.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        path = Path(cfg.certificate) if cfg.certificate else private_file(directory, "aa.pem", identity)
        context.load_cert_chain(str(path))
        certificate = x509.load_pem_x509_certificate(path.read_bytes())
        self.client.receiver_fingerprint = certificate.fingerprint(hashes.SHA256()).hex().upper()
        self.client.stage("WAIT_AUTH", "Android Auto · проверка сертификатов. Отпечаток ГУ в «Диагностике».")
        self.tls = context.wrap_bio(self.incoming, self.outgoing)
        while True:
            try:
                self.tls.do_handshake()
                if self.outgoing.pending:
                    await self.plain(3, self.outgoing.read())
                break
            except ssl.SSLWantReadError:
                if self.outgoing.pending:
                    await self.plain(3, self.outgoing.read())
                self.incoming.write(await self.expect(3))
        fingerprint = hashlib.sha256(self.tls.getpeercert(binary_form=True)).digest()
        peer = self.client.peer or str(cfg.usb_identity)
        name = "aa-" + hashlib.sha256(peer.encode()).hexdigest()[:16] + ".sha256"
        pin = private_file(directory, name, lambda: fingerprint)
        if pin.read_bytes() != fingerprint:
            raise ValueError(f"Сертификат телефона изменился. Проверьте устройство и прежний отпечаток в {pin.name}")
        await self.plain(4, protobuf(f1=0))

    async def send(self, channel, op, body=b"", control=False):
        async with self.write_lock:
            self.tls.write(struct.pack(">H", op) + body)
            data = self.outgoing.read()
            await self.stream.write(struct.pack(">BBH", channel, 15 if control else 11, len(data)) + data)

    async def receive(self):
        while True:
            channel, flags, total, record = await self.frame()
            if not flags & 8 or bool(flags & 1) == (channel in self.pending):
                raise ValueError("Нарушена последовательность фрагментов AAP")
            if flags & 1:
                self.pending[channel] = (total, bytearray(), flags & 4)
            expected, packet, control = self.pending[channel]
            self.incoming.write(record)
            while True:
                try:
                    data = self.tls.read(65536)
                except ssl.SSLWantReadError:
                    break
                if not data:
                    raise EOFError
                packet.extend(data)
                if len(packet) > (expected or 65536):
                    raise ValueError("Слишком большой пакет AAP")
            if flags & 2:
                del self.pending[channel]
                if len(packet) < 2 or (expected is not None and len(packet) != expected):
                    raise ValueError("Неполный пакет AAP")
                return channel, control, int.from_bytes(packet[:2], "big"), bytes(packet[2:])

    async def touch(self, events):
        for event in events:
            if event[0] == "key":
                for down in (1, 0):
                    key = protobuf(f1=KEYS[event[1]], f2=down, f3=0, f4=0)
                    await self.send(INPUT, 0x8001, protobuf(f1=time.monotonic_ns(), f4=protobuf(f1=key)))
            else:
                action, index, points = self.contacts.change(*event)
                pointers = b"".join(protobuf(f1=protobuf(f1=x, f2=y, f3=slot)) for slot, (x, y) in points)
                touch = pointers + protobuf(f2=index, f3=action)
                await self.send(INPUT, 0x8001, protobuf(f1=time.monotonic_ns(), f3=touch))

    async def channel_control(self, channel, op):
        cluster = self.client.session.cluster
        if op == 7:
            if channel == CLUSTER and not cluster.video.size:
                # STATUS_INVALID_CHANNEL. Still recognize stale #21 USB fragments before VERSION.
                await self.send(channel, 8, protobuf(f1=(1 << 64) - 5), control=True)
                return
            await self.send(channel, 8, protobuf(f1=0), control=True)
            if channel in (NAVIGATION, PLAYBACK):
                cluster.subscription(channel, True)
                if channel == NAVIGATION:
                    await self.send(channel, 0x8001)  # START navigation updates
        elif op == 9:
            self.sessions.pop(channel, None)
            if channel in (NAVIGATION, PLAYBACK):
                cluster.subscription(channel, False)
            elif channel == CLUSTER:
                cluster.video.reset(configured=False)

    async def set_cluster_paused(self, paused):
        video = self.client.session.cluster.video
        if video.configured:
            projected = video.focus(not paused, user=True)
            await self.send(CLUSTER, 0x8008, protobuf(f1=PROJECTED_NO_INPUT if projected else NATIVE, f2=1))

    async def cluster_packet(self, op, body):
        video = self.client.session.cluster.video
        if not video.size:
            return
        if op == 0x8000:  # SETUP
            video.reset(configured=True)
            # HSD retains early focus. A second grant after the first IDR can
            # invalidate the reference chain while the encoder is starting.
            await self.send(CLUSTER, 0x8008, protobuf(f1=PROJECTED_NO_INPUT, f2=1))
            await self.send(CLUSTER, 0x8003, protobuf(f1=2, f2=2, f3=0))
        elif not video.configured:
            return
        elif op == 0x8001:  # START can follow a change of app without a new OPEN.
            start = fields(body)
            session = start.get(1, 0)
            if start.get(2, 0) != 0 or not isinstance(session, int):
                raise ProtocolError("Invalid cluster START")
            video.reset(session_id=session)
        elif op == 0x8002:
            video.reset()
        elif op == 0x8007:
            mode = fields(body).get(2, 1)
            projected = video.focus(mode in (1, PROJECTED_NO_INPUT))
            await self.send(CLUSTER, 0x8008, protobuf(f1=PROJECTED_NO_INPUT if projected else NATIVE, f2=0))
        elif op in (0, 1) and video.session_id is not None:
            video.receive(body if op else body[8:])
            if not op:
                # ACK confirms delivery, separately from successful decoding.
                await self.send(CLUSTER, 0x8004, protobuf(f1=video.session_id, f2=1))
                video.acks += 1

    async def project(self):
        self.client.stage("WAIT_VIDEO", "Android Auto · согласование экрана и звука")
        self.client.request_exit = self.request_exit
        self.client.cluster_focus_handler = self.set_cluster_paused
        cluster = self.client.session.cluster
        while True:
            channel, control, op, body = await self.receive()
            if channel and control:
                await self.channel_control(channel, op)
            elif not channel:
                if op == 5:
                    cluster.requested_once()
                    await self.send(0, 6, discovery(self.client.config))
                elif op == 11:
                    ping = fields(body)
                    await self.send(0, 12, protobuf(f1=ping.get(1, 0), f2=ping.get(3, b"")))
                elif op == 13:
                    await self.send(0, 14, protobuf(f1=fields(body).get(1, 1)))
                elif op == 15:
                    await self.send(0, 16)
                    self.client.stage("CLOSED", "Телефон завершил Android Auto")
                    return
                elif op == 16 and self.client.halt.is_set():
                    return
                elif op == 18:
                    grant = {1: 1, 2: 2, 3: 2, 4: 3}.get(fields(body).get(1), 3)
                    await self.send(0, 19, protobuf(f1=grant))
            elif channel in (NAVIGATION, PLAYBACK):
                cluster.consume(channel, op, body)
            elif channel == CLUSTER:
                try:
                    await self.cluster_packet(op, body)
                except ProtocolError:
                    cluster.video.invalid_packets += 1
                    if op == 0x8001:
                        cluster.video.reset()
            elif channel == INPUT:
                if op == 0x8002:
                    await self.send(INPUT, 0x8003, protobuf(f1=0))
                    self.client.input_handler = self.touch
            elif op == 0x8000:
                # MAIN requests its own focus after CONFIG. Reply once below.
                await self.send(channel, 0x8003, protobuf(f1=2, f2=4, f3=0))
            elif op == 0x8001:
                self.sessions[channel] = fields(body).get(1, 0)
            elif op == 0x8002:
                self.sessions.pop(channel, None)
            elif op == 0x8007 and channel == VIDEO:
                await self.send(VIDEO, 0x8008, protobuf(f1=fields(body).get(2, 1), f2=0))
            elif op in (0, 1):
                payload = body if op else body[8:]
                if channel == VIDEO and payload:
                    self.client.video(payload)
                elif not op and channel == MUSIC:
                    self.client.pcm(payload, 48000, 2, MEDIA)
                elif not op and channel == GUIDANCE:
                    self.client.pcm(payload, 16000, 1, TTS)
                if not op:
                    await self.send(channel, 0x8004, protobuf(f1=self.sessions.get(channel, 0), f2=1))

    async def request_exit(self):
        # AAP ByeByeRequest / USER_SELECTION. Closing a USB handle alone
        # leaves Android's accessory open until the cable is unplugged.
        await self.send(0, 15, protobuf(f1=1))


async def run(client):
    cfg = client.config
    if client.sock:
        stream = ProjectionStream(client)
    elif cfg.transport == "listen":
        listener = await Listener(cfg.host).open(client.resources, cfg.port)
        client.stage("WAIT_PHONE", f"Укажите в HSD адрес ГУ {cfg.host}:{listener.port}")
        stream = ProjectionStream(client, *await listener.arrival)
    else:
        client.stage("WAIT_PHONE", f"Подключение к HSD · {cfg.host}:{cfg.port}")
        stream = ProjectionStream(client, *await asyncio.wait_for(asyncio.open_connection(cfg.host, cfg.port), 8))
    session = AAP(client, stream)
    try:
        await asyncio.wait_for(session.authorize(), 60)
    except TimeoutError as error:
        if str(error):
            raise
        if client.session.state == "WAIT_AUTH":
            raise TimeoutError("Нет ответа при согласовании TLS. Если HSD сообщил о смене сертификата, сверьте SHA-256 в «Диагностике» с отпечатком на телефоне. Затем повторите подключение.") from error
        raise TimeoutError("Телефон не ответил на запрос версии Android Auto.") from error
    await session.project()
