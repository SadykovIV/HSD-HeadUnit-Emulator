"""Post-bootstrap AirPlay receiver for HSD CarPlay lab sessions (no iAP2 hardware)."""
import asyncio
from array import array
from functools import partial
import plistlib
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from .airplay_pairing import Pairing, derive
from .protocol import MEDIA, TTS
from .receiver import Listener, send


def nonce(counter):
    return struct.pack("<IQ", 0, counter)


def plist(value):
    return plistlib.dumps(value, fmt=plistlib.FMT_BINARY)


def stream_key(secret, identifier):
    return derive(secret, f"DataStream-Salt{identifier}", "DataStream-Output-Encryption-Key")


class Wire:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.inbox = bytearray()
        self.decrypt = self.encrypt = None
        self.rx = self.tx = 0

    def secure(self, secret, events=False):
        role = "Events" if events else "Control"
        def box(direction):
            return ChaCha20Poly1305(derive(secret, role + "-Salt", f"{role}-{direction}-Encryption-Key"))
        self.decrypt = box("Read" if events else "Write")
        self.encrypt = box("Write" if events else "Read")

    async def write(self, data):
        if not self.encrypt:
            return await send(self.writer, data)
        out = bytearray()
        for at in range(0, len(data), 1422):
            part = data[at:at+1422]
            aad = struct.pack("<H", len(part))
            out.extend(aad + self.encrypt.encrypt(nonce(self.tx), part, aad))
            self.tx += 1
        await send(self.writer, out)

    async def fill(self):
        aad = await self.reader.readexactly(2)
        size = int.from_bytes(aad, "little")
        if not 0 < size <= 1422:
            raise ValueError("Размер управляющего пакета AirPlay")
        record = await self.reader.readexactly(size + 16)
        self.inbox.extend(self.decrypt.decrypt(nonce(self.rx), record, aad))
        self.rx += 1

    async def read(self):
        end = b"\r\n\r\n"
        if self.decrypt:
            while end not in self.inbox:
                if len(self.inbox) > 16384:
                    raise ValueError("Заголовок RTSP слишком длинный")
                await self.fill()
            stop = self.inbox.index(end) + len(end)
            head = bytes(self.inbox[:stop])
            del self.inbox[:stop]
        else:
            head = await self.reader.readuntil(end)
        lines = head.decode("latin1").split("\r\n")
        headers = {k.lower(): v.strip() for k, _, v in (s.partition(":") for s in lines[1:])}
        length = int(headers.get("content-length", 0))
        if not 0 <= length <= 2**20:
            raise ValueError("Недопустимый размер запроса RTSP")
        if self.decrypt:
            while len(self.inbox) < length:
                await self.fill()
            body = bytes(self.inbox[:length])
            del self.inbox[:length]
        else:
            body = await self.reader.readexactly(length)
        return lines[0].split()[:2], int(headers["cseq"]), body


def annex(data, config=False):
    frame = bytearray()
    at = 0
    if config:
        if len(data) < 6 or data[:1] != b"\1" or data[4] & 3 != 3:
            raise ValueError("Неподдерживаемый заголовок AVC")
        at = 5
    for _ in range(2 if config else 1):
        if config and at >= len(data):
            raise ValueError("Нет параметров AVC")
        count = data[at] & 31 if config else None
        at += int(config)
        width = 2 if config else 4
        while count if config else at < len(data):
            size = int.from_bytes(data[at:at+width], "big")
            at += width
            if size < 1 or at + size > len(data):
                raise ValueError("Повреждённый блок AVC")
            frame.extend(b"\0\0\0\1" + data[at:at+size])
            at += size
            if config:
                count -= 1
    return bytes(frame)


async def video(client, listener, key):
    reader, _ = await listener.arrival
    box = ChaCha20Poly1305(key)
    counter = 0
    while True:
        header = await reader.readexactly(128)
        size, opcode = struct.unpack_from("<IB", header)
        if size > 8_500_000:
            raise ValueError("Слишком большой кадр AirPlay")
        body = await reader.readexactly(size)
        if opcode == 1:
            client.video(annex(body, True))
        elif opcode == 0:
            plain = box.decrypt(nonce(counter), body, header)
            counter += 1
            client.video(annex(plain))


class Sound(asyncio.DatagramProtocol):
    def __init__(self, client, kind, key):
        self.client, self.kind = client, kind
        self.box = ChaCha20Poly1305(key)
        self.last = -1

    def datagram_received(self, data, addr):
        if addr[0] != self.client.peer or len(data) < 38 or data[1] & 127 != self.kind:
            return
        seq = int.from_bytes(data[-8:], "little")
        if seq <= self.last:
            return
        try:
            pcm = self.box.decrypt(nonce(seq), data[12:-8], data[4:12])
        except InvalidTag:
            return
        if len(pcm) % (4 if self.kind == 100 else 2):
            return
        self.last = seq
        samples = array("h", pcm)
        samples.byteswap()
        if self.kind == 100:
            self.client.pcm(samples.tobytes(), 48000, 2, MEDIA)
        else:
            self.client.pcm(samples.tobytes(), 16000, 1, TTS)


async def hid(client, listener, secret):
    wire = Wire(*await listener.arrival)
    wire.secure(secret, events=True)
    sequence = 0
    async def touch(events):
        nonlocal sequence
        for action, slot, x, y in events:
            if slot != 0:
                continue
            sequence += 1
            report = struct.pack("<BHH", int(action != "up"), x, y)
            body = plist({"type": "hidSendReport", "params": {"uuid": "touch", "hidReport": report}})
            await wire.write(f"POST /command RTSP/1.0\r\nCSeq: {sequence}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
            response, ack, _ = await asyncio.wait_for(wire.read(), 5)
            if ack != sequence or response[1] != "200":
                raise ValueError("HSD не подтвердил ввод CarPlay")
    client.input_handler = touch


async def run(client):
    cfg = client.config
    pairing = Pairing(cfg.identity_dir or client.output_dir / "identity")
    host = cfg.host
    server = await Listener(host, cfg.peer_ip).open(client.resources, cfg.port)
    client.stage("WAIT_PHONE", f"Стенд AirPlay · {host}:{server.port} · ожидание отправителя HSD")
    reader, writer = await server.arrival
    client.peer = writer.get_extra_info("peername")[0]
    wire = Wire(reader, writer)
    client.stage("WAIT_AUTH", "CarPlay · проверка подписи отправителя")
    async with asyncio.timeout(45):
        while pairing.secret is None:
            (method, path), seq, body = await wire.read()
            if method != "POST" or len(body) > 4096:
                raise ValueError("Не выполнено сопряжение AirPlay")
            response = pairing.exchange(path, body)
            await wire.write(f"RTSP/1.0 200 OK\r\nCSeq: {seq}\r\nContent-Length: {len(response)}\r\n\r\n".encode() + response)
    wire.secure(pairing.secret)
    client.stage("WAIT_VIDEO", "CarPlay · ожидание видеопотока")
    seen, jobs = set(), {}
    async with asyncio.TaskGroup() as group:
        while True:
            (method, path), seq, body = await wire.read()
            result = None
            if method == "GET" and path == "/info":
                result = {"name": cfg.unit_name, "displays": [{"widthPixels": cfg.width, "heightPixels": cfg.height,
                          "maxFPS": cfg.fps, "uuid": "screen"}],
                          "hidDevices": [{"uuid": "touch", "hidDescriptor": b"\x05\x0d\x09\x04"}],
                          "audioFormats": [{"type": 100, "audioType": "media", "audioOutputFormats": 32768},
                                           {"type": 101, "audioType": "default", "audioOutputFormats": 16}]}
            elif method == "SETUP" and path == "/setup":
                events = await Listener(host, client.peer).open(client.resources)
                group.create_task(hid(client, events, pairing.secret))
                result = {"eventPort": events.port}
            elif method == "SETUP":
                streams = []
                for item in plistlib.loads(body, fmt=plistlib.FMT_BINARY)["streams"]:
                    kind, identifier = item["type"], item["streamConnectionID"]
                    if not isinstance(identifier, int) or identifier in seen or len(seen) >= 128:
                        raise ValueError("Неверный идентификатор потока AirPlay")
                    seen.add(identifier)
                    key = stream_key(pairing.secret, identifier)
                    if kind == 110:
                        receiver = await Listener(host, client.peer).open(client.resources)
                        port = receiver.port
                        if kind in jobs:
                            jobs[kind].cancel()
                        jobs[kind] = group.create_task(video(client, receiver, key))
                    elif kind in (100, 101) and item["audioFormat"] == (32768 if kind == 100 else 16):
                        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                            partial(Sound, client, kind, key), local_addr=(host, 0))
                        client.resources.callback(transport.close)
                        port = transport.get_extra_info("sockname")[1]
                    else:
                        raise ValueError("Неизвестный тип потока AirPlay")
                    streams.append({"dataPort": port, "type": kind})
                result = {"streams": streams}
            elif method == "TEARDOWN" and body:
                for item in plistlib.loads(body, fmt=plistlib.FMT_BINARY).get("streams", []):
                    job = jobs.pop(item["type"], None)
                    if job:
                        job.cancel()
            response = plist(result) if result else b""
            await wire.write(f"RTSP/1.0 200 OK\r\nCSeq: {seq}\r\nContent-Length: {len(response)}\r\n\r\n".encode() + response)
