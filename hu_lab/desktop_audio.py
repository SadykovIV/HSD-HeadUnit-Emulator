"""Bounded CarLife PCM playback through Qt Multimedia.

The transport thread only calls ``submit``. All QAudioSink objects are owned
and driven by a dedicated Qt event loop. This module never opens a microphone. Incoming
VR is speaker audio; microphone uplink is a separate, unimplemented feature.
"""
from collections import deque
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field
import logging
import math
import struct
import threading
import time
import sys

from .audio import (PcmFormat, MEDIA_INIT, MEDIA_DATA, MEDIA_STOP, MEDIA_PAUSE,
                    MEDIA_RESUME, TTS_INIT, TTS_DATA, TTS_STOP)
from .protocol import MEDIA, TTS, VR, Packet, ProtocolError, protobuf

VR_INIT, VR_DATA, VR_STOP = 0x50002, 0x50003, 0x50004
LANES = {MEDIA: "MEDIA", TTS: "TTS", VR: "VR"}
_IDS = {MEDIA: (MEDIA_INIT, MEDIA_DATA, MEDIA_STOP),
        TTS: (TTS_INIT, TTS_DATA, TTS_STOP), VR: (VR_INIT, VR_DATA, VR_STOP)}


@dataclass
class _Lane:
    state: str = "IDLE"
    format: PcmFormat | None = None
    generation: int = 0
    chunks: deque = field(default_factory=deque)
    size: int = 0
    partial: bytes = b""
    received_bytes: int = 0
    last_signal: float = 0.0
    last_packet: float = 0.0
    dequeued_bytes: int = 0
    dropped_bytes: int = 0
    packets: int = 0
    errors: int = 0
    last_error: str | None = None


class PCMPlaybackBuffer:
    """Independent lanes, at most 200 ms pending PCM per lane by default.

    Overflow removes oldest complete frames, preserving interleaved samples.
    Expired chunks are dropped instead of playing old sound after a GUI stall.
    A generation check prevents an old sink consuming a reconfigured stream.
    """
    def __init__(self, max_seconds=.2, max_age=.25, clock=time.monotonic):
        if not 0 < max_seconds <= 2 or not 0 < max_age <= 2:
            raise ValueError("invalid PCM queue limits")
        self.max_seconds, self.max_age, self.clock = max_seconds, max_age, clock
        self.lock = threading.RLock()
        self.lanes = {channel: _Lane() for channel in LANES}
        self.closed = False

    def _discard(self, lane):
        lane.dropped_bytes += lane.size + len(lane.partial)
        lane.chunks.clear()
        lane.size, lane.partial = 0, b""

    def _expire(self, lane):
        while lane.chunks and self.clock() - lane.chunks[0][0] > self.max_age:
            _, data = lane.chunks.popleft()
            lane.size -= len(data)
            lane.dropped_bytes += len(data)

    def submit(self, packet):
        if packet.channel not in self.lanes:
            return False
        with self.lock:
            lane = self.lanes[packet.channel]
            lane.packets += 1
            init, data_id, stop = _IDS[packet.channel]
            if packet.message == data_id:
                lane.received_bytes += len(packet.payload)
            if self.closed:
                if packet.message == data_id:
                    lane.dropped_bytes += len(packet.payload)
                return True
            try:
                if packet.message == init:
                    fmt = PcmFormat.parse(packet.payload)
                    self._discard(lane)
                    lane.format, lane.state, lane.last_error = fmt, "READY", None
                    lane.last_signal = lane.last_packet = 0.
                    lane.generation += 1
                elif packet.message == data_id:
                    limit = 100 * 1024 if packet.channel == MEDIA else 50 * 1024
                    if len(packet.payload) > limit:
                        lane.dropped_bytes += len(packet.payload)
                        raise ProtocolError("audio DATA exceeds channel bound")
                    if lane.state in ("PAUSED", "STOPPED", "DISABLED"):
                        lane.dropped_bytes += len(packet.payload)
                        return True
                    if lane.format is None:
                        lane.dropped_bytes += len(packet.payload)
                        raise ProtocolError("audio DATA before INIT")
                    frame = lane.format.frame_bytes
                    joined = lane.partial + packet.payload
                    count = len(joined) // frame * frame
                    pcm, lane.partial = joined[:count], joined[count:]
                    if pcm:
                        lane.last_packet = time.monotonic()
                        samples = memoryview(pcm).cast("h" if lane.format.bits == 16 else "B")
                        zero = 0 if lane.format.bits == 16 else 128
                        threshold = 16 if lane.format.bits == 16 else 0
                        if any(abs(s-zero) > threshold for s in samples[::(len(samples)//1024) | 1]):
                            lane.last_signal = lane.last_packet
                    self._expire(lane)
                    maximum = max(frame, int(lane.format.bytes_per_second * self.max_seconds) // frame * frame)
                    if len(pcm) > maximum:
                        lane.dropped_bytes += len(pcm) - maximum
                        pcm = pcm[-maximum:]
                    excess = max(0, lane.size + len(pcm) - maximum)
                    while excess:
                        timestamp, chunk = lane.chunks.popleft()
                        discard = min(excess, len(chunk))
                        lane.size -= discard
                        lane.dropped_bytes += discard
                        excess -= discard
                        if discard < len(chunk):
                            lane.chunks.appendleft((timestamp, chunk[discard:]))
                    if pcm:
                        lane.chunks.append((self.clock(), pcm))
                        lane.size += len(pcm)
                        lane.state = "PLAYING"
                elif packet.message == stop or (packet.channel == MEDIA and packet.message in (MEDIA_PAUSE, MEDIA_RESUME)):
                    if packet.payload:
                        raise ProtocolError("audio control requires empty payload")
                    if lane.state == "DISABLED":
                        return True
                    if packet.message == MEDIA_RESUME and (lane.format is None or lane.state == "STOPPED"):
                        raise ProtocolError("audio RESUME requires initialized, non-stopped lane")
                    self._discard(lane)
                    lane.generation += 1
                    lane.state = ("STOPPED" if packet.message == stop else
                                  "PAUSED" if packet.message == MEDIA_PAUSE else "READY")
            except (ProtocolError, ValueError) as error:
                self._discard(lane)
                lane.state, lane.last_error = "DISABLED", str(error)
                lane.errors += 1
                lane.generation += 1
            return True

    def read(self, channel, generation, maximum):
        with self.lock:
            lane = self.lanes[channel]
            if lane.generation != generation or lane.state not in ("READY", "PLAYING") or lane.format is None:
                return b""
            self._expire(lane)
            maximum = min(maximum, lane.size)
            maximum = maximum // lane.format.frame_bytes * lane.format.frame_bytes
            chunks = []
            while maximum > 0 and lane.chunks:
                timestamp, chunk = lane.chunks.popleft()
                count = min(maximum, len(chunk))
                chunks.append(chunk[:count])
                lane.size -= count
                maximum -= count
                lane.dequeued_bytes += count
                if count < len(chunk):
                    lane.chunks.appendleft((timestamp, chunk[count:]))
            return b"".join(chunks)

    def state(self, channel):
        with self.lock:
            lane = self.lanes[channel]
            return lane.generation, lane.state, lane.format

    def snapshot(self):
        with self.lock:
            result = {}
            for channel, lane in self.lanes.items():
                self._expire(lane)
                result[LANES[channel]] = {
                    "state": lane.state, "generation": lane.generation,
                    "format": asdict(lane.format) if lane.format else None,
                    "queued_bytes": lane.size, "partial_bytes": len(lane.partial),
                    "queued_ms": 1000 * lane.size / lane.format.bytes_per_second if lane.format else 0,
                    "received_bytes": lane.received_bytes, "dequeued_bytes": lane.dequeued_bytes,
                    "receiving": bool(lane.last_packet and time.monotonic() - lane.last_packet < 1),
                    "signal": bool(lane.last_signal and time.monotonic() - lane.last_signal < 1),
                    "dropped_bytes": lane.dropped_bytes, "packets": lane.packets,
                    "errors": lane.errors, "last_error": lane.last_error}
            return result

    def reset(self, close=False, clear_statistics=False):
        with self.lock:
            self.closed = close
            for lane in self.lanes.values():
                self._discard(lane)
                lane.generation += 1
                lane.state = "CLOSED" if close else "IDLE"
                lane.format, lane.last_error = None, None
                lane.last_signal = lane.last_packet = 0.
                if clear_statistics:
                    lane.received_bytes = lane.dequeued_bytes = lane.dropped_bytes = 0
                    lane.packets = lane.errors = 0


# Keep queue tests and CLI imports usable without the optional desktop runtime.
try:
    from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal, Slot
    from PySide6.QtMultimedia import QAudioFormat, QAudioSink, QMediaDevices
    # Loading FFmpeg DLLs from the first audio callback can outlast the entire PCM queue.
    from av import AudioFrame, AudioResampler
except ImportError:
    QObject, QTimer = object, None
    Signal = lambda *_: None
    Slot = lambda *_: lambda function: function


class PCMConverter:
    """Keep one resampler per stream so packet boundaries do not reset its filter."""
    def __init__(self, source, target):
        self.source = source
        self.target = target
        layouts = {1: "mono", 2: "stereo", 4: "quad", 6: "5.1", 8: "7.1"}
        formats = {"Int16": "s16", "Int32": "s32", "Float": "flt", "UInt8": "u8"}
        self.resampler = AudioResampler(format=formats[target.sampleFormat().name],
                                        layout=layouts[target.channelCount()], rate=target.sampleRate())

    def convert(self, data):
        frame = AudioFrame(format="s16" if self.source.bits == 16 else "u8",
                           layout="stereo" if self.source.channels == 2 else "mono",
                           samples=len(data) // self.source.frame_bytes)
        frame.sample_rate = self.source.sample_rate
        frame.planes[0].update(data)
        return b"".join(bytes(block.planes[0])[:block.samples * self.target.bytesPerFrame()]
                        for block in self.resampler.resample(frame))


class _PlaybackOutput(QObject):
    """All Qt audio devices, sinks and timers have the affinity of this object."""
    def __init__(self, buffer):
        super().__init__()
        self.buffer = buffer
        self.volume, self.muted = .7, False
        self.device_id = None
        self.outputs = {}
        self.output_errors = {}
        self.last_output = {}
        self.last_write = {}
        self.retries = {}
        self.written_bytes = {channel: 0 for channel in LANES}
        self.closed = False
        self.timer = None

    @Slot(object)
    def execute(self, operation):
        operation()

    def start(self):
        self.devices = QMediaDevices(self)
        self.devices.audioOutputsChanged.connect(self._restart_outputs)
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(10)
        self.timer.timeout.connect(self._pump)

    def activate(self):
        if not self.closed and not self.timer.isActive():
            self.timer.start()
            self._pump()

    def set_output_device(self, device_id=None):
        if isinstance(device_id, bytes):
            device_id = device_id.hex()
        self.device_id = device_id or None
        self._restart_outputs()

    def set_volume(self, value):
        value = float(value)
        if not math.isfinite(value):
            raise ValueError("volume must be finite")
        self.volume = max(0., min(1., value))
        for entry in self.outputs.values():
            entry["sink"].setVolume(0. if self.muted else self.volume)

    def set_muted(self, muted):
        self.muted = bool(muted)
        self.set_volume(self.volume)

    def _stop_output(self, channel):
        self.last_write.pop(channel, None)
        entry = self.outputs.pop(channel, None)
        if entry:
            # reset() discards buffered sound immediately; stop() may drain.
            entry["sink"].reset()
            entry["sink"].deleteLater()

    def _restart_outputs(self):
        for channel in tuple(self.outputs):
            self._stop_output(channel)
        self.output_errors.clear()
        self.retries.clear()

    def _device(self):
        if self.device_id is None:
            return QMediaDevices.defaultAudioOutput()
        for device in QMediaDevices.audioOutputs():
            if bytes(device.id()).hex() == self.device_id:
                return device
        raise RuntimeError("Selected audio output is disconnected")

    def _start_output(self, channel, generation, pcm):
        device = self._device()
        if device.isNull():
            raise RuntimeError("No audio output device is available")
        fmt = QAudioFormat()
        fmt.setSampleRate(pcm.sample_rate)
        fmt.setChannelCount(pcm.channels)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16 if pcm.bits == 16 else QAudioFormat.SampleFormat.UInt8)
        # Windows shared-mode devices can advertise PCM rates that fail at start().
        formats = [fmt] if device.isFormatSupported(fmt) else []
        if hasattr(device, "preferredFormat"):
            preferred = device.preferredFormat()
            if preferred.isValid() and preferred not in formats:
                if sys.platform == "win32":
                    formats.insert(0, preferred)
                else:
                    formats.append(preferred)
        failure = "Устройство не поддерживает формат аудио"
        for target in formats:
            try:
                converter = None if target == fmt else PCMConverter(pcm, target)
                self._open_device(device, channel, generation, target, converter)
                self.last_output[channel] = dict(sample_rate=target.sampleRate(), channels=target.channelCount(),
                                                 sample_format=target.sampleFormat().name, converted=converter is not None)
                return
            except (KeyError, ValueError, RuntimeError) as error:
                failure = str(error)
        raise RuntimeError(failure)

    def _open_device(self, device, channel, generation, fmt, converter):
        sink = QAudioSink(device, fmt, self)
        sink.setBufferSize(fmt.bytesForDuration(100_000))
        sink.setVolume(0. if self.muted else self.volume)
        io = sink.start()
        if io is None or sink.error().name != "NoError":
            error = sink.error().name
            sink.reset()
            sink.deleteLater()
            raise RuntimeError(f"Audio output failed: {error}")
        self.outputs[channel] = {"generation": generation, "sink": sink, "io": io,
                                 "converter": converter, "pending": b"", "pending_at": 0.}

    def _pump(self):
        if self.closed:
            return
        for channel in LANES:
            generation, state, pcm = self.buffer.state(channel)
            entry = self.outputs.get(channel)
            if entry and (entry["generation"] != generation or state not in ("READY", "PLAYING")):
                self._stop_output(channel)
                entry = None
            if state not in ("READY", "PLAYING") or pcm is None:
                continue
            previous_error = self.output_errors.get(channel)
            if previous_error and previous_error[0] == generation and time.monotonic() < self.retries[channel]:
                continue
            try:
                if entry is None:
                    self._start_output(channel, generation, pcm)
                    entry = self.outputs[channel]
                    self.output_errors.pop(channel, None)
                error = entry["sink"].error().name
                if error not in ("NoError", "UnderrunError"):
                    raise RuntimeError(f"Audio output failed: {error}")
                if entry["pending"] and time.monotonic() - entry["pending_at"] > self.buffer.max_age:
                    # Never carry half a sample across a prolonged device stall.
                    self._stop_output(channel)
                    continue
                capacity = max(0, int(entry["sink"].bytesFree()))
                if not entry["pending"] and capacity:
                    quantum = max(pcm.frame_bytes, pcm.bytes_per_second // 50)
                    converter = entry["converter"]
                    limit = quantum if converter else min(capacity, quantum)
                    block = self.buffer.read(channel, generation, limit)
                    entry["pending"] = converter.convert(block) if block and converter else block
                    entry["pending_at"] = time.monotonic()
                if entry["pending"] and capacity:
                    count = entry["io"].write(entry["pending"][:capacity])
                    if count < 0:
                        raise RuntimeError("Audio device write failed")
                    entry["pending"] = entry["pending"][count:]
                    self.written_bytes[channel] += count
                    if count:
                        self.last_write[channel] = time.monotonic()
            except Exception as error:
                self._stop_output(channel)
                self.output_errors[channel] = (generation, str(error))
                self.retries[channel] = time.monotonic() + 1

    def snapshot(self):
        states = {channel: entry["sink"].state().name for channel, entry in self.outputs.items()}
        return self._report(states)

    def _report(self, states):
        lanes = self.buffer.snapshot()
        for channel, name in LANES.items():
            error = self.output_errors.get(channel)
            lanes[name].update(written_bytes=self.written_bytes[channel],
                               writing=channel in self.last_write and time.monotonic()-self.last_write[channel] < 1,
                               output_format=self.last_output.get(channel),
                               output_state=states.get(channel, "STOPPED"),
                               output_error=error[1] if error else None)
        return {"lanes": lanes, "volume": self.volume, "muted": self.muted,
                "device_id": self.device_id, "microphone": "DISABLED",
                "backend": "Qt QAudioSink", "closed": self.closed}

    def reset(self):
        self.timer.stop()
        self.buffer.reset(clear_statistics=True)
        self._restart_outputs()
        self.last_output.clear()
        self.written_bytes = {channel: 0 for channel in LANES}

    def close(self):
        self.closed = True
        self.timer.stop()
        self.buffer.reset(close=True)
        self._restart_outputs()

    def close_and_snapshot(self):
        stage = "close"
        try:
            self.close()
            stage = "snapshot"
            return self.snapshot()
        except Exception as error:
            logging.getLogger(__name__).exception("Audio output %s failed", stage)
            self.closed = True
            if not self.buffer.closed:
                self.buffer.reset(close=True)
            # A failed Qt sink can no longer be queried safely. Preserve the
            # known PCM counters and settings before this thread exits.
            report = self._report(dict.fromkeys(LANES, "UNKNOWN"))
            report["cleanup_error"] = f"{stage}: {type(error).__name__}: {error}"
            return report


class DesktopAudioPlayer(QObject):
    """Accept packets from the transport and keep speaker writes independent of GUI input."""
    _dispatch = Signal(object)

    def __init__(self, parent=None):
        if QTimer is None:
            raise RuntimeError("PySide6 QtMultimedia and PyAV are required for desktop audio")
        super().__init__(parent)
        self.buffer = PCMPlaybackBuffer()
        self._final_snapshot = None
        self._thread = QThread(self)
        self._thread.setObjectName("HSD audio")
        self._output = _PlaybackOutput(self.buffer)
        self._output.moveToThread(self._thread)
        self._dispatch.connect(self._output.execute, Qt.ConnectionType.QueuedConnection)
        self._thread.finished.connect(self._output.deleteLater)
        self._thread.start()
        try:
            self._call(self._output.start)
        except Exception:
            self._thread.quit()
            self._thread.wait()
            raise

    @property
    def closed(self):
        return self._final_snapshot is not None

    @property
    def muted(self):
        return self.snapshot()["muted"]

    def _post(self, function, *args):
        done = Future()

        def run():
            try:
                done.set_result(function(*args))
            except Exception as error:
                done.set_exception(error)

        self._dispatch.emit(run)
        return done

    def _call(self, function, *args):
        return self._post(function, *args).result()

    def submit(self, packet):
        accepted = self.buffer.submit(packet)
        if accepted and packet.message == _IDS[packet.channel][0] and not self.buffer.closed:
            self._dispatch.emit(self._output.activate)
        return accepted

    @staticmethod
    def available_outputs():
        default = bytes(QMediaDevices.defaultAudioOutput().id()).hex()
        return [{"id": bytes(device.id()).hex(), "name": device.description(),
                 "default": bytes(device.id()).hex() == default}
                for device in QMediaDevices.audioOutputs()]

    def set_output_device(self, device_id=None):
        if self._final_snapshot is None:
            self._call(self._output.set_output_device, device_id)

    def set_volume(self, value):
        if self._final_snapshot is None:
            self._call(self._output.set_volume, value)

    def set_muted(self, muted):
        if self._final_snapshot is None:
            self._call(self._output.set_muted, muted)

    def snapshot(self):
        if self._final_snapshot is not None:
            return self._final_snapshot
        return self._call(self._output.snapshot)

    def request_snapshot(self):
        """Return immediately even when the audio thread is opening a device."""
        if self.closed:
            return None
        return self._post(self._output.snapshot)

    def test_tone(self):
        """Explicit local 150 ms, quiet 440 Hz speaker test on the VR lane."""
        rate, frames = 48000, 7200
        pcm = b"".join(struct.pack("<h", int(2600 * math.sin(2 * math.pi * 440 * i / rate)
                        * min(1., i / 240, (frames - i - 1) / 240))) for i in range(frames))
        self.submit(Packet(VR, VR_INIT, protobuf(f1=rate, f2=1, f3=16)))
        # A cold WASAPI device can take longer to open than the whole test signal.
        self._call(self._output._pump)
        self.submit(Packet(VR, VR_DATA, pcm))

    def reset(self):
        if self._final_snapshot is None:
            self._call(self._output.reset)

    def close(self):
        if self._final_snapshot is not None:
            return
        try:
            self._final_snapshot = self._call(self._output.close_and_snapshot)
        finally:
            self._thread.quit()
            self._thread.wait()
