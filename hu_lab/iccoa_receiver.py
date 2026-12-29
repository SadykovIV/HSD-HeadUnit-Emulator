"""ICCOA Carlink receiver for AOA and a provisioned IP link."""
import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import struct
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .accessory_records import BulkRecords
from .protocol import fields, protobuf
from .receiver import AACDecoder, Contacts, Listener, send
from .receiver_keys import private_file

CHANNELS = {57219: 2, 7236: 3, 15550: 4, 4321: 5, 57229: 6, 57209: 7, 57239: 8}
KEYS = {"home": 3, "back": 4, "play": 126, "stop": 86, "previous": 88, "next": 87}
CURVE = ec.SECP256R1()
SIGN = ec.ECDSA(hashes.SHA256())
_PROCESS_ID = secrets.token_bytes(6)


def car_id(config):
    if config.identity_dir is None:
        return _PROCESS_ID
    return private_file(config.identity_dir, "iccoa-id", lambda: secrets.token_bytes(6)).read_bytes()


def accessory_serial(config):
    identity = car_id(config)
    return f"{identity.hex()};00000000;HSD HeadUnit;{base64.b64encode(identity).decode()};1.2;0000"


def crc(data):
    value = 0
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ (0xa001 if value & 1 else 0)
    return value


def frame(category, method, sequence, body):
    head = struct.pack(">IIIBBHH", 20 + len(body), sequence, int(time.time()), 19, category, method, 0)
    return head + struct.pack(">H", crc(head)) + body


async def message(reader):
    header = await reader.readexactly(20)
    size, seq, _, kind, category, method, _, check = struct.unpack(">IIIBBHHH", header)
    if not 20 <= size <= 4_000_000 or check != crc(header[:18]):
        raise ValueError("ICCOA · неверный заголовок UCAR")
    return category, method, seq, await reader.readexactly(size - 20)


def encrypt(key, plain):
    nonce = secrets.token_bytes(12)
    data = key.encrypt(nonce, plain, None)
    return struct.pack(">I12sI", 12, nonce, len(data)) + data


def decrypt(key, body):
    out = bytearray()
    start = 0
    while start < len(body):
        size, nonce, count = struct.unpack_from(">I12sI", body, start)
        start += 20
        if size != 12 or not 16 <= count <= len(body) - start:
            raise ValueError("ICCOA · неверная длина зашифрованного сообщения")
        out += key.decrypt(nonce, body[start:start+count], None)
        start += count
    return bytes(out)


def public(key):
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)[1:]


def public_point(data):
    if not isinstance(data, bytes) or len(data) != 64:
        raise ValueError("ICCOA · неверный ключ")
    return ec.EllipticCurvePublicKey.from_encoded_point(CURVE, b"\x04" + data)


def pin_mac(pin, salt, data):
    return hmac.digest(hashlib.sha256(salt + pin.encode()).digest(), data, "sha256")


async def authenticate(client, reader, write, pin):
    category, method, seq, body = await message(reader)
    if (category, method) != (3, 1):
        raise ValueError("ICCOA · ожидался запрос сопряжения")
    req = fields(body)
    directory = client.config.identity_dir or client.output_dir.parent / "identity"
    name = "iccoa-peer-" + hashlib.sha256(req[7]).hexdigest()
    nonce, agreement = req[6], req[4]
    if not isinstance(nonce, bytes) or len(nonce) != 32:
        raise ValueError("ICCOA · неверный запрос сопряжения")
    normal = bool(req.get(2))
    if normal:
        phone = req[2]
        if not hmac.compare_digest(pin_mac(pin, nonce, phone), req[3]):
            await write(frame(3, 2, seq, protobuf(f7=3)))
            raise ValueError("ICCOA · проверьте код сопряжения")
    else:
        try:
            phone = (directory / name).read_bytes()
        except FileNotFoundError:
            await write(frame(3, 2, seq, protobuf(f7=1)))
            raise ValueError("ICCOA · повторите первое сопряжение в HSD") from None
    public_point(phone).verify(req[5], agreement + nonce, SIGN)
    def generate():
        return ec.generate_private_key(CURVE).private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    identity = serialization.load_der_private_key(private_file(directory, "iccoa-key", generate).read_bytes(), None)
    private = ec.generate_private_key(CURVE)
    salt = secrets.token_bytes(32)
    mac = pin_mac(pin, salt + nonce, public(identity) + phone) if normal else b""
    signature = identity.sign(public(private) + agreement + salt + nonce, SIGN)
    key = AESGCM(HKDF(hashes.SHA256(), 16, hashlib.sha256(nonce + salt).digest(), b"session_key").derive(
        private.exchange(ec.ECDH(), public_point(agreement))))
    answer = protobuf(f1=1, f2=public(identity) if normal else b"", f3=mac, f4=public(private), f5=signature, f6=salt)
    await write(frame(3, 2, seq, answer))
    category, method, _, body = await message(reader)
    if (category, method) != (3, 3) or not decrypt(key, fields(body)[1]).endswith(b":0"):
        raise ValueError("ICCOA · сопряжение не подтверждено")
    if normal:
        saved = private_file(directory, name, lambda: phone)
        if saved.read_bytes() != phone:
            raise ValueError("ICCOA · изменился ключ телефона")
    return key


class Accessory:
    def __init__(self, stream):
        self.bulk = BulkRecords(stream)
        self.readers = {port: asyncio.StreamReader() for port in CHANNELS}
        self.ready = set()

    async def write(self, channel, data):
        await self.bulk.write(struct.pack(">II", channel, len(data)), data.ljust(8, b"\0"))

    async def pump(self):
        # HSD can still be writing OPENs while it waits for a reply on another
        # lane. Android accessory writes may block until the host drains IN.
        replies = asyncio.Queue(16)
        async def send_replies():
            while True:
                await self.write(1, await replies.get())
        async with asyncio.TaskGroup() as group:
            group.create_task(send_replies())
            await self.receive(replies)

    async def receive(self, replies):
        requested = False
        while True:
            channel, size = struct.unpack(">II", await self.bulk.read(8))
            if size > 262144:
                raise ValueError("ICCOA · слишком большой блок USB")
            data = (await self.bulk.read(max(8, size)))[:size]
            if channel == 1:
                port, number, op, kind = struct.unpack(">iiBB", data)
                if port not in CHANNELS or kind != (1 if port in (57219, 57229, 57239) else 2):
                    raise ValueError("ICCOA · неизвестный канал USB")
                if op == 1 and port not in (57209, 15550):
                    await replies.put(struct.pack(">iiBB", port, CHANNELS[port], 2, kind))
                elif op != 2 or number != CHANNELS[port] or port not in (57209, 15550):
                    raise ValueError("ICCOA · неверный номер канала USB")
                self.ready.add(port)
                if not requested and {7236, 4321} <= self.ready:
                    requested = True
                    for target in (57209, 15550):
                        await replies.put(struct.pack(">iiBB", target, -1, 1, 2))
            else:
                port = next((p for p in self.ready if CHANNELS[p] == channel), None)
                if not port:
                    raise ValueError("ICCOA · данные до открытия канала")
                if port in (57239, 57229, 4321):
                    continue
                reader = self.readers[port]
                if len(reader._buffer) + len(data) > 8_500_000:
                    raise ValueError("ICCOA · переполнение канала USB")
                reader.feed_data(data)


async def controls(client, reader, write, key):
    cfg = client.config
    while True:
        category, method, seq, data = await message(reader)
        if data:
            decrypt(key, data)
        if category != 1:
            continue
        if method == 24:
            caps = protobuf(f1=car_id(cfg), f2=cfg.width, f3=cfg.height, f4=cfg.dpi,
                            f5=cfg.width, f6=cfg.height, f7=cfg.fps, f8=1, f12=1, f13=1)
            await write(frame(1, 25, seq, encrypt(key, caps)))
        elif method in (7, 23):
            raise EOFError("ICCOA · телефон отключился")


async def negotiate_display(client, reader, write, port):
    cfg = client.config
    url = "rtsp://localhost/wfd1.0/streamid=0"
    caps = (f"wfd_car_display_mode: mode=0;display={cfg.width}:{cfg.height};dpi={cfg.dpi};fps={cfg.fps}\r\n"
            "wfd_video_formats: 28 00 01 01 ffffffff ffffffff ffffffff 00 0000 0000 00 none none\r\n"
            "wfd_audio_codecs: AAC 00000001 00\r\n"
            f"wfd_client_rtp_ports: RTP/AVP/TCP;unicast {port} 0 mode=play\r\n"
            "wfd_uibc_capability: input_category_list=GENERIC;generic_cap_list=Keyboard, SingleTouch, MultiTouch;"
            "hidc_cap_list=none;port=4321;uibc_encrypted=true\r\n")
    while True:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
        headers = {k.lower(): v.strip() for k, v in (line.split(":", 1) for line in head[1:] if ":" in line)}
        size = int(headers.get("content-length", 0))
        if not 0 <= size <= 65536:
            raise ValueError("ICCOA · слишком большой ответ RTSP")
        body = (await reader.readexactly(size)).decode("ascii")
        method = head[0].split()[0]
        seq = int(headers["cseq"])
        if method == "RTSP/1.0":
            if head[0].split()[1] != "200":
                raise ValueError("ICCOA · телефон отклонил запрос RTSP")
            if seq == 2:
                session = headers["session"].split(";")[0]
                await write(f"PLAY {url} RTSP/1.0\r\nCSeq: 3\r\nSession: {session}\r\n\r\n".encode())
            continue
        extra = ""
        if method == "OPTIONS":
            extra = "Public: org.wfa.wfd1.0, GET_PARAMETER, SET_PARAMETER\r\n"
        if method == "GET_PARAMETER" and size:
            extra = f"Content-Type: text/parameters\r\nContent-Length: {len(caps)}\r\n\r\n{caps}"
            await write(f"RTSP/1.0 200 OK\r\nCSeq: {seq}\r\n{extra}".encode())
            continue
        await write(f"RTSP/1.0 200 OK\r\nCSeq: {seq}\r\n{extra}\r\n".encode())
        if method == "OPTIONS":
            await write(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\nRequire: org.wfa.wfd1.0\r\n\r\n")
        elif method == "SET_PARAMETER":
            for line in body.splitlines():
                if line.lower().startswith("wfd_presentation_url:"):
                    value = line.partition(":")[2].strip().split()[0]
                    if value.startswith("rtsp://"):
                        url = value
            if "wfd_trigger_method: SETUP" in body:
                await write((f"SETUP {url} RTSP/1.0\r\nCSeq: 2\r\n"
                             f"Transport: RTP/AVP/TCP;unicast;client_port={port}\r\n\r\n").encode())
        elif method == "TEARDOWN":
            raise EOFError("ICCOA · сеанс завершён")


async def pictures(client, reader):
    # HSD sets the RTP marker on the last group of TS packets of each access unit.
    decoder = AACDecoder(client)
    units = {256: bytearray(), 257: bytearray()}
    while True:
        length = int.from_bytes(await reader.readexactly(2), "big")
        if not 200 <= length <= 65535 or (length-12) % 188:
            raise ValueError("ICCOA · неверная длина RTP")
        packet = await reader.readexactly(length)
        if packet[0] != 128 or packet[1] & 127 != 33:
            raise ValueError("ICCOA · ожидался RTP/MPEG-TS")
        for pos in range(12, length, 188):
            ts = packet[pos:pos+188]
            if ts[0] != 0x47:
                raise ValueError("ICCOA · потеряна синхронизация MPEG-TS")
            pid = int.from_bytes(ts[1:3], "big") & 8191
            if pid not in units or not ts[3] & 16:
                continue
            data = ts[5+ts[4]:] if ts[3] & 32 else ts[4:]
            if ts[1] & 64:
                if len(data) < 9 or not data.startswith(b"\0\0\1"):
                    raise ValueError("ICCOA · неверный заголовок PES")
                data = data[9+data[8]:]
                units[pid].clear()
            units[pid] += data
            if len(units[pid]) > 8_500_000:
                raise ValueError("ICCOA · превышен размер кадра")
        if packet[1] & 128:
            for pid, unit in units.items():
                if unit:
                    if pid == 256:
                        client.video(bytes(unit))
                    else:
                        decoder.receive(bytes(unit))
                    unit.clear()


async def run(client):
    cfg = client.config
    async with asyncio.TaskGroup() as group:
        if client.sock:
            mux = Accessory(client.sock)
            group.create_task(mux.pump())
            readers = mux.readers
            async def write(port, data):
                await mux.write(CHANNELS[port], data)
            pin = accessory_serial(cfg).split(";")[3]
            rtp_port = 15550
        else:
            pin = cfg.pairing_code or f"{secrets.randbelow(1000000):06}"
            server = await Listener(cfg.host).open(client.resources, cfg.port)
            client.pairing_hint = f"Код ICCOA   {pin}"
            client.stage("WAIT_PHONE", f"ICCOA · {cfg.host}:{cfg.port}")
            rx, tx = await server.arrival
            client.peer = tx.get_extra_info("peername")[0]
            rtp = await Listener(cfg.host, client.peer).open(client.resources)
            rtp_port = rtp.port
            readers, writers = {57209: rx}, {57209: tx}
            async def write(port, data):
                await send(writers[port], data)
        client.stage("WAIT_AUTH", "ICCOA · сопряжение")
        key = await asyncio.wait_for(authenticate(client, readers[57209], lambda b: write(57209, b), pin), 30)
        client.pairing_hint = ""
        client.stage("WAIT_VIDEO", "ICCOA · ожидание проекции")
        if not client.sock:
            for port in (57219, 7236, 4321):
                rx, tx = await asyncio.wait_for(asyncio.open_connection(client.peer, port, local_addr=(cfg.host, 0)), 6)
                client.resources.callback(tx.close)
                readers[port], writers[port] = rx, tx
        contacts = Contacts()
        async def route_input(events):
            for event in events:
                if event[0] == "key":
                    data = dict(type=2, action=0, keycode=KEYS[event[1]])
                else:
                    action, index, points = contacts.change(*event)
                    data = dict(type=1, action=action | (index << 8), count=len(points),
                                width=client.session.width, height=client.session.height)
                    for i, (slot, (x, y)) in enumerate(points):
                        data.update({f"trackID{i}": slot, f"x{i}": x, f"y{i}": y})
                await write(4321, encrypt(key, json.dumps(data).encode()))
        client.input_handler = route_input
        group.create_task(controls(client, readers[57219], lambda b: write(57219, b), key))
        group.create_task(negotiate_display(client, readers[7236], lambda b: write(7236, b), rtp_port))
        if not client.sock:
            readers[15550], _ = await rtp.arrival
        await pictures(client, readers[15550])
