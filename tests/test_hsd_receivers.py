"""Projection, authentication, and audio regression cases without a physical phone."""
import asyncio
from contextlib import ExitStack
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from hu_lab import aa_receiver as aa, carbit_receiver as carbit, carplay_receiver as cp, erya_receiver as erya, iccoa_receiver as iccoa
from hu_lab.airplay_pairing import Pairing, parse, tlv
from hu_lab.desktop_session import DesktopConfig
from hu_lab.protocol import fields, protobuf, MEDIA, TTS
from hu_lab.receiver import Contacts, ReceiverClient
from tests.test_projection_receivers import keyframe


class ReceiverContracts(unittest.TestCase):
    def test_android_auto_screen_margins_and_density(self):
        cfg = DesktopConfig(profile="aa", width=1920, height=720, dpi=210, fps=60)
        self.assertEqual(aa.display(cfg), (3, 1920, 1080))
        data = aa.discovery(cfg)
        self.assertIn(protobuf(f1=3,f2=1,f3=0,f4=360,f5=210,f10=3), data)
        self.assertIn(protobuf(f1=48000, f2=16, f3=2), data)
        self.assertIn(protobuf(f1=16000, f2=16, f3=1), data)
        self.assertEqual(aa.display(DesktopConfig(width=720, height=1280)), (6,720,1280))
        with self.assertRaises(ValueError):
            DesktopConfig(profile="aa", width=4096).validate()

    def test_second_finger_index_on_release(self):
        contacts = Contacts()
        self.assertEqual(contacts.change("down", 7, 0, 2)[:2], (0,0))
        self.assertEqual(contacts.change("down", 3, 3, 4)[:2], (5,1))
        action, index, points = contacts.change("up", 3, 4, 5)
        self.assertEqual((action,index), (6,1))
        self.assertEqual(points, [(7,(0,2)), (3,(4,5))])
        self.assertEqual(contacts.change("up", 7, 4, 3)[0], 1)
        self.assertFalse(contacts.active)

    def test_carplay_restricts_sender_and_rejects_bad_proof(self):
        with self.assertRaises(ValueError):
            DesktopConfig(profile="carplay", transport="listen").validate()
        with tempfile.TemporaryDirectory() as root:
            a = Pairing(Path(root))
            self.assertEqual(a.public, Pairing(Path(root)).public)
            hello = tlv((6,b"\1"), (0,b"\0"))
            challenge = parse(a.exchange("/pair-setup", hello))
            self.assertEqual(len(challenge[3]), 384)
            with self.assertRaises(ValueError):
                a.exchange("/pair-setup", tlv((6,b"\3"), (3,bytes(384)), (4,bytes(64))))
            self.assertIsNone(a.secret)
            with self.assertRaises(ValueError):
                a.exchange("/pair-setup", tlv((6,b"\1"), (0,b"\1")))

    def test_carplay_separate_authenticated_audio_and_no_replay(self):
        played = []
        client = SimpleNamespace(peer="127.0.0.1", pcm=lambda *data: played.append(data))
        for kind, rate, count, lane in ((100,48000,2,MEDIA), (101,16000,1,TTS)):
            key = cp.stream_key(bytes(32), kind)
            sink = cp.Sound(client,kind,key)
            head = bytes([128,kind]) + bytes(10)
            sample = b"\x02\x00\x02\x00"
            body = ChaCha20Poly1305(key).encrypt(cp.nonce(8),sample,head[4:])
            packet = head + body + struct.pack("<Q",8)
            sink.datagram_received(packet,("127.0.0.2",128))
            sink.datagram_received(packet[:-9] + bytes(9), (client.peer,128))
            self.assertFalse(played)
            for _ in range(2):
                sink.datagram_received(packet,(client.peer,128))
            self.assertEqual(played, [(b"\x00\x02\x00\x02",rate,count,lane)])
            played.clear()

    def test_iccoa_authentication_tag_and_persistent_serial(self):
        with tempfile.TemporaryDirectory() as directory:
            config = DesktopConfig(identity_dir=Path(directory))
            self.assertEqual(iccoa.accessory_serial(config), iccoa.accessory_serial(config))
            key = iccoa.AESGCM(bytes(16))
            message = iccoa.encrypt(key, b"hello")
            self.assertEqual(iccoa.decrypt(key, message), b"hello")
            with self.assertRaises(InvalidTag):
                iccoa.decrypt(key, message[:-1] + bytes([message[-1]^1]))


class WireTests(unittest.IsolatedAsyncioTestCase):
    async def test_carbit_usb_opens_only_the_three_hsd_projection_channels(self):
        requests = []
        replies = asyncio.StreamReader()
        mux = carbit.AccessoryMux(None)

        async def write(header, body):
            op, local, remote, size, checksum, _ = carbit.ADB.unpack(header)
            self.assertEqual((size, checksum), (len(body), sum(body)))
            requests.append((op, body))
            if op == b"CNXN":
                command, sender, target = op, local, remote
            else:
                command, sender, target = b"OKAY", len(requests), local
            replies.feed_data(carbit.ADB.pack(command, sender, target, 0, 0,
                                             int.from_bytes(command, "little") ^ 0xffffffff))

        mux.bulk = SimpleNamespace(read=replies.readexactly, write=write)
        await asyncio.wait_for(mux.open(), 1)
        self.assertEqual(requests, [(b"CNXN", b"host::\0"), (b"OPEN", b"tcp:10922\0"),
                                    (b"OPEN", b"tcp:10921\0"), (b"OPEN", b"tcp:10920\0")])
        self.assertEqual(mux.ids, {10922: 2, 10921: 3, 10920: 4})

    async def test_iccoa_consumes_simultaneous_usb_open_requests_while_out_is_blocked(self):
        # A real gadget can block the OUT pipe until the last IN transfer
        # completes. A buffered TCP loopback does not exhibit that behavior.
        mux = iccoa.Accessory(None)
        drained, done = asyncio.Event(), asyncio.Event()
        incoming, outgoing = bytearray(), []
        for port in (7236, 4321, 57219, 57229, 57239):
            incoming.extend(struct.pack(">IIiiBB", 1, 10, port, -1, 1, 2 if port < 10000 else 1))

        async def read(n):
            if not incoming:
                await asyncio.Future()
            part = bytes(incoming[:n])
            del incoming[:n]
            if not incoming:
                drained.set()
            return part

        async def write(header, data):
            await drained.wait()
            self.assertEqual(header, struct.pack(">II", 1, 10))
            outgoing.append(struct.unpack(">iiBB", data))
            if len(outgoing) == 7:
                done.set()

        mux.bulk = SimpleNamespace(read=read, write=write)
        task = asyncio.create_task(mux.pump())
        try:
            await asyncio.wait_for(done.wait(), 1)
            self.assertEqual([port for port, _, op, _ in outgoing if op == 2],
                             [7236, 4321, 57219, 57229, 57239])
            self.assertEqual([port for port, _, op, _ in outgoing if op == 1], [57209, 15550])
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_resumed_aap_only_discards_bounded_old_usb_fragments_before_version(self):
        usb = SimpleNamespace(evidence={"entry": "ALREADY_ACCESSORY"})
        aap = aa.AAP(SimpleNamespace(sock=usb), None)
        old = (2, 11, None, b"old")
        version = (0, 3, None, b"\x00\x02version")
        async def frame():
            return next(packets)
        aap.frame = frame
        packets = iter([old, old, version])
        self.assertEqual(await aap.expect(2), b"version")
        self.assertEqual(usb.evidence["previous_aap_fragments"], 2)
        for op, entry, sequence in ((3, "ALREADY_ACCESSORY", [old]), (2, "NEW", [old]),
                                    (2, "ALREADY_ACCESSORY", [old] * 65)):
            usb.evidence["entry"] = entry
            packets = iter(sequence)
            with self.assertRaises(ValueError):
                await aap.expect(op)

    async def test_android_auto_exit_requests_a_user_initiated_shutdown(self):
        replies = []
        async def send(ch, op, payload):
            replies.append((ch, op, fields(payload)))
        aap = aa.AAP(None, None)
        aap.send = send
        await aap.request_exit()
        self.assertEqual(replies, [(0, 15, {1: 1})])

    async def test_android_auto_focus_audio_video_and_input(self):
        with tempfile.TemporaryDirectory() as folder:
            audio = []
            sink = SimpleNamespace(submit=audio.append)
            cfg = DesktopConfig(profile="aa", transport="listen")
            client = ReceiverClient(cfg, Path(folder), sink, None, None)
            packets = iter([(0,0,18,protobuf(f1=1)),(2,4,7,b""),(2,0,0x8000,b""),
                            (2,0,0x8001,protobuf(f1=13)),(2,0,0,bytes(8)+b"\x10\x01"*20),
                            (1,0,0,bytes(8)+keyframe()),(4,0,0x8002,b""),(0,0,15,b"")])
            replies = []
            session = aa.AAP(client,None)
            async def recv():
                return next(packets)
            async def send(ch,op,body=b"",control=False):
                replies.append((ch,op,body,control))
            session.receive, session.send = recv, send
            await session.project()
            self.assertEqual(client.decoded_frames,1)
            self.assertEqual(audio[-1].payload, b"\x10\x01"*20)
            self.assertIn((0,19,protobuf(f1=1),False),replies)
            self.assertIn((2,8,protobuf(f1=0),True),replies)
            self.assertIn((2,0x8004,protobuf(f1=13,f2=1),False),replies)
            await client.input_handler([("down",1,22,44)])
            touch = fields(fields(replies[-1][2])[3])
            self.assertEqual(fields(touch[1]), {1:22,2:44,3:1})

    async def test_carauto_reads_usb_identity_and_services_before_out_is_ready(self):
        # The Android gadget can wait for the host to take both IN messages
        # before consuming the head unit's first OUT transfer.
        drained, sent = asyncio.Event(), asyncio.Event()
        reader = asyncio.StreamReader()
        messages = [b'{"businessId":1,"deviceId":77}',
                    b'{"businessId":11,"port":23748,"serviceName":"mirror"}']
        for i, body in enumerate(messages, 1):
            reader.feed_data(erya.HEADER.pack(len(body)+32,65535,1,i,i,0,0,0,0,0,1,0) + body)
        writes = []

        async def read(n):
            data = await reader.readexactly(n)
            if data == messages[-1]:
                drained.set()
            return data

        async def write(data):
            await drained.wait()
            writes.append(data)
            if len(writes) == 4:
                sent.set()

        client = SimpleNamespace(config=DesktopConfig(), sock=object(), stage=lambda *_: None)
        link = erya.LinkCore(client, SimpleNamespace(read=read, write=write))
        link.device = 5
        task = asyncio.create_task(link.run())
        try:
            await asyncio.wait_for(sent.wait(), 1)
            self.assertEqual([erya.HEADER.unpack_from(w)[3] for w in writes], [1,2,3,4])
            self.assertIn(b'"businessId":2,', writes[1])
            self.assertIn(b'"businessId":12,', writes[2])
            self.assertIn(b'"businessId":13,', writes[3])
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_carauto_fragment_limits_and_control(self):
        reader = asyncio.StreamReader()
        writes = []
        async def write(data):
            writes.append(data)
        stream = SimpleNamespace(read=reader.readexactly, write=write)
        link = erya.LinkCore(SimpleNamespace(config=DesktopConfig()),stream)
        for i in range(2):
            reader.feed_data(erya.HEADER.pack(34,65535,1,1,3,0,0,0,7,9,2,i)+bytes([i])*2)
        self.assertEqual(await link.receive(),(3,(7,9),b"\0\0\1\1"))
        reader.feed_data(erya.HEADER.pack(31,65535,1,2,3,0,0,0,7,9,1,0))
        with self.assertRaises(ValueError):
            await link.receive()
        link.channels["mirrorcontrol"]=(11,12)
        await link.input([("down",0,10,20)])
        self.assertIn(b'"figureCount":1',writes[0])

    async def test_bad_iccoa_crc_is_rejected(self):
        rx = asyncio.StreamReader()
        frame = bytearray(iccoa.frame(3,1,9,b"test"))
        frame[12] ^= 1
        rx.feed_data(frame)
        with self.assertRaises(ValueError):
            await iccoa.message(rx)

    async def test_carplay_encrypted_keyframe_is_decoded(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            client = ReceiverClient(DesktopConfig(profile="carplay"),Path(directory),None,None,None)
            client.resources = stack
            frame = keyframe()
            from hu_lab.receiver import NAL
            units = [part for part in NAL.split(frame) if part]
            sps, pps = units[:2]
            config = (b"\1" + sps[1:4] + b"\xff\xe1" + struct.pack(">H",len(sps)) + sps
                      + b"\1" + struct.pack(">H",len(pps)) + pps)
            payload = b"".join(struct.pack(">I",len(nal))+nal for nal in units[2:])
            header = struct.pack("<IB123x",len(payload)+16,0)
            stream = asyncio.StreamReader()
            stream.feed_data(struct.pack("<IB123x",len(config),1)+config)
            stream.feed_data(header+ChaCha20Poly1305(bytes(32)).encrypt(cp.nonce(0),payload,header))
            stream.feed_eof()
            listener = SimpleNamespace(arrival=asyncio.get_running_loop().create_future())
            listener.arrival.set_result((stream,None))
            with self.assertRaises(asyncio.IncompleteReadError):
                await cp.video(client,listener,bytes(32))
            self.assertEqual((client.decoded_frames,client.session.width), (1,320))
            self.assertEqual(client.touch_profile, "LEGACY_SINGLE")
