"""Car-Link / CarAuto. LinkCore services are logical channels on one connection."""
import asyncio
from ipaddress import IPv4Network, IPv4Address
import json
import secrets
import socket
import struct

from .receiver import AACDecoder, Contacts, ProjectionStream

HEADER = struct.Struct(">IHHIHHIIHHHH")
PREFIX = b"EryaLink_Wifi_Connect_"
SERVICES = {"mirrorcontrol": 23738, "mirror": 23748, "audiocontrol": 23772, "audiodata": 23773}


async def discover(client):
    host = client.config.host
    network = IPv4Network((host, client.config.prefix_length), strict=False)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    with sock:
        sock.setblocking(False)
        sock.bind(("", 19587))
        loop = asyncio.get_running_loop()
        client.stage("WAIT_PHONE", f"Выберите Car-Link по Wi-Fi в HSD · сеть {host}")
        while True:
            data, peer = await loop.sock_recvfrom(sock, 512)
            if peer[1] != 19597 or IPv4Address(peer[0]) not in network:
                continue
            if data.rstrip(b"\0") != PREFIX + b"Broadcast":
                continue
            await loop.sock_sendto(sock, (PREFIX + b"ACK").ljust(128, b"\0"), peer)
            try:
                reply, sender = await asyncio.wait_for(loop.sock_recvfrom(sock, 512), 2)
            except TimeoutError:
                continue
            marker = PREFIX + b"TCP_PORT"
            port = reply.rstrip(b"\0")[len(marker):]
            if sender == peer and reply.startswith(marker) and port.isdigit() and 1024 <= int(port) <= 65535:
                return await asyncio.wait_for(asyncio.open_connection(peer[0], int(port), local_addr=(host, 0)), 4)


class LinkCore:
    def __init__(self, client, stream):
        self.client = client
        self.stream = stream
        self.device = secrets.randbelow(0x7ffffffe) + 1
        self.phone = 0
        self.sequence = 0
        self.proxies = {}
        self.channels = {}
        self.decoder = AACDecoder(client)
        self.contacts = Contacts()
        self.starting = False
        self.outgoing = None

    async def write(self, kind, message=None, service=None):
        data = json.dumps(message, separators=(",", ":")).encode() if message is not None else b""
        local = remote = 0
        if service:
            data = struct.pack(">I", len(data)) + data
            local, remote = self.channels[service]
        self.sequence = (self.sequence + 1) & 0xffffffff
        header = HEADER.pack(len(data) + 32, 65535, 1, self.sequence, kind, 0,
                             self.phone if kind >= 2 else 0, self.device if kind >= 2 else 0,
                             remote, local, 1, 0)
        if self.outgoing is None:
            await self.stream.write(header + data)
        else:
            try:
                self.outgoing.put_nowait(header + data)
            except asyncio.QueueFull:
                raise ValueError("CarAuto · телефон не успевает принимать команды USB") from None

    async def send_usb(self):
        while True:
            await self.stream.write(await self.outgoing.get())

    async def receive(self):
        chunks = bytearray()
        index = 0
        previous = None
        while True:
            length, magic, ver, sequence, kind, mode, dst, src, local, remote, count, part = HEADER.unpack(
                await self.stream.read(HEADER.size))
            if (not 32 <= length <= 16384 or (magic, ver) != (65535, 1) or not index < count <= 65
                    or part != index or len(chunks) + length - 32 > 1048580):
                raise ValueError("CarAuto · повреждён фрагмент LinkCore")
            identity = (sequence, kind, mode, dst, src, local, remote, count)
            if previous is not None and previous != identity:
                raise ValueError("CarAuto · изменён адрес внутри сообщения")
            previous = identity
            chunks += await self.stream.read(length - 32)
            index += 1
            if index == count:
                if dst not in (0, self.device) or src not in (0, self.phone):
                    raise ValueError("CarAuto · сообщение другого устройства")
                return kind, (local, remote), bytes(chunks)

    async def negotiate(self, kind, body):
        code = body.get("businessId")
        if kind == 1:
            if code == 116:
                await self.write(1, dict(businessId=117))
            elif code == 1:
                phone = body.get("deviceId")
                if type(phone) is not int or not phone or phone == self.device:
                    raise ValueError("CarAuto · неверный идентификатор телефона")
                self.phone = phone & 0xffffffff
                await self.write(1, dict(businessId=2, result=1, info=""))
            elif code == 2 and body.get("result") != 1:
                raise ValueError("HSD отклонил подключение CarAuto")
            return
        if not self.phone:
            raise ValueError("CarAuto · телефон не представился")
        if code == 11:
            name, port = body.get("serviceName"), body.get("port")
            supported = name in SERVICES and SERVICES[name] == port
            handle = port if supported else 0
            await self.write(2, dict(businessId=12, port=port, proxyPort=handle, result=int(supported)))
            if supported:
                self.proxies[handle] = name
                await self.write(2, dict(businessId=13, serviceName=name, serverPort=port, serverProxyPort=handle,
                                         clientPort=handle + 20000, socketType=1, proxyType=0))
        elif code == 14:
            local, remote = body["serverProxyPort"], body["clientProxyPort"]
            name = self.proxies[local]
            if body.get("result") != 1 or body.get("clientPort") != local + 20000 or not 1 <= remote <= 65535:
                raise ValueError(f"CarAuto · канал {name} не открылся")
            self.channels[name] = (local, remote)
            if not self.starting and {"mirror", "mirrorcontrol"} <= self.channels.keys():
                self.starting = True
                cfg = self.client.config
                await self.command("startup", videoWidth=cfg.width, videoHeight=cfg.height, frameRate=cfg.fps)
        elif code == 15:
            for name in ("mirror", "mirrorcontrol"):
                if body.get("clientPort") == SERVICES[name] + 20000:
                    raise EOFError("CarAuto · телефон завершил проекцию")

    async def command(self, name, **parameters):
        await self.write(3, dict(requestID=name, parameters=parameters), "mirrorcontrol")

    async def record(self, route, data):
        name = self.proxies.get(route[0])
        if not name or self.channels.get(name) != route:
            raise ValueError("CarAuto · неизвестный канал")
        if len(data) < 4 or int.from_bytes(data[:4], "big") != len(data) - 4:
            raise ValueError("CarAuto · неверная длина записи")
        data = data[4:]
        if name == "mirror":
            self.client.video(data)
        elif name == "audiodata":
            self.decoder.receive(data)
        elif name == "mirrorcontrol":
            answer = json.loads(data)
            if answer.get("state") == 0:
                raise ValueError("CarAuto · " + str(answer.get("error", "Режим отклонён"))[:150])
            if answer.get("requestID") == "startup":
                self.client.stage("WAIT_VIDEO", "CarAuto · ожидание изображения")
                await self.command("play")

    async def input(self, events):
        for event in events:
            action, index, points = self.contacts.change(*event)
            touches = [dict(fingerId=i, X=x, Y=y) for i, (x, y) in points]
            state = {1: 2, 2: 1}.get(action, action) | (index << 8)
            await self.command("control", eventState=state, figureCount=len(points), touchArray=touches)

    async def heartbeat(self):
        while True:
            await asyncio.sleep(2)
            await self.write(0)

    async def run(self):
        self.client.input_handler = self.input
        waiting_usb = self.client.sock is not None
        self.client.stage("WAIT_VERSION", "CarAuto · выберите HSD в системном окне USB на телефоне"
                          if waiting_usb else "CarAuto · согласование каналов")
        async with asyncio.TaskGroup() as tasks:
            if waiting_usb:
                # HSD sends its identity and service list before reading our
                # replies. Drain IN even while the gadget blocks a write on OUT.
                self.outgoing = asyncio.Queue(64)
                tasks.create_task(self.send_usb())
            await self.write(1, dict(businessId=1, deviceId=self.device, deviceName=self.client.config.unit_name))
            tasks.create_task(self.heartbeat())
            while True:
                kind, route, data = await asyncio.wait_for(self.receive(), 25 if waiting_usb else 15)
                if waiting_usb:
                    self.client.stage("WAIT_VERSION", "CarAuto · согласование каналов")
                    waiting_usb = False
                if kind in (1, 2):
                    await self.negotiate(kind, json.loads(data))
                elif kind == 3:
                    await self.record(route, data)


async def run(client):
    connection = () if client.sock else await discover(client)
    await LinkCore(client, ProjectionStream(client, *connection)).run()
