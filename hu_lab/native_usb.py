"""Native CarLife USB adapter for the existing HU session, decoder and input.

Admission is explicit for either a reviewed P1 transaction or a P2 Magisk boot
attach with owner-confirmed manual recovery. Neither scope sets
RecoveryGate.verified or asserts automatic recovery or successful boot attach.
No ADB, forwarding, device shell, driver detach, reset or SET_CONFIGURATION.
"""
from dataclasses import asdict, dataclass
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import threading
import time

from .usb import (LibUSB, RecoveryBlocked, USBError, USBIdentity, acquisition_stage,
                  open_for_acquisition, select_bulk_pair, select_exact)
from .platform_support import lock_owner, open_owner_lock, unlock_owner, usb_lock_directory

ACCESSORY_IDS = ((0x18d1, 0x2d00), (0x18d1, 0x2d01))
# Android dispatches USB_ACCESSORY_ATTACHED using manufacturer/model/version.
# These CarLife identifiers match HeadSwap and CarProjection accessory filters;
# the former laboratory identity switches USB mode but does not launch them.
DEFAULT_STRINGS = ("Baidu", "CarLife", "Baidu CarLife",
                   "1.0.0", "http://carlife.baidu.com/", "0720SerialNo.")


class USBInterfaceOwned(RecoveryBlocked):
    """An exclusive owner was observed before making a libusb claim."""


def _require_active(cancel):
    if cancel is not None and cancel.is_set():
        raise InterruptedError('USB connection cancelled')


def wait_for_port_lock(owner, cancel, on_claim_wait):
    """Acquire this file's lock or leave the current owner's handle untouched."""
    deadline = time.monotonic() + 60
    reported = False
    while True:
        _require_active(cancel)
        try:
            lock_owner(owner)
            return
        except BlockingIOError:
            if on_claim_wait is None:
                raise
        name = 'HSD HeadUnit Emulator'
        if not reported:
            on_claim_wait(name)
            reported = True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            error = USBInterfaceOwned('Another CarLife session owns this USB port')
            error.claim_owner = name
            error.claim_attempts = 0
            raise error
        cancel.wait(min(.5, remaining))


def acquire_usb_port(identity, cancel, on_claim_wait):
    key = identity.physical_key.replace(":", "-")
    with acquisition_stage("usb_port_lock", identity):
        _require_active(cancel)
        owner = open_owner_lock(usb_lock_directory() / f"carlife-usb-{key}.lock")
        try:
            try:
                wait_for_port_lock(owner, cancel, on_claim_wait)
            except BlockingIOError as error:
                raise RecoveryBlocked("Selected USB port already owned by another CarLife HU process") from error
            _require_active(cancel)
            return owner
        except BaseException:
            owner.close()
            raise


def claim_accessory_when_available(handle, admission, cancel, on_claim_wait=None):
    _require_active(cancel)
    if not getattr(getattr(handle, 'usb', None), '_darwin_claim_wait', False):
        return handle.claim_accessory(admission)

    from .macos_usb_owner import accessory_interface_owner

    # Validate the selected accessory before waiting. The native claim also
    # rechecks admission immediately before claiming this same open handle.
    admission.require(handle.identity)
    select_bulk_pair(handle.descriptor)
    if handle.descriptor.get('configuration') != 1:
        raise RecoveryBlocked('Configuration is not 1; automatic SET_CONFIGURATION prohibited')

    start = time.monotonic()
    attempts = 0
    last_error = None
    previous_owner = None
    while not cancel.is_set():
        owner = accessory_interface_owner(handle)
        _require_active(cancel)
        if owner and on_claim_wait and owner != previous_owner:
            on_claim_wait(owner)
        previous_owner = owner
        if not owner:
            attempts += 1
            try:
                return handle.claim_accessory(admission)
            except USBError as error:
                if error.code not in (-3, -6):
                    raise
                last_error = error

        # On Darwin, libusb 1.0.30 obtains an IOKit interface before
        # USBInterfaceOpen returns exclusive access. Poll the read-only owner
        # instead of repeatedly trying unsuccessful native claims.
        remaining = start + (60 if owner and on_claim_wait else 3) - time.monotonic()
        if remaining <= 0 or attempts >= 3:
            failure = last_error or USBInterfaceOwned('CarLife accessory interface 0 is in use')
            failure.claim_attempts = attempts
            failure.claim_owner = owner
            raise failure
        cancel.wait(min(.5 if owner else 1.5, remaining))
    raise InterruptedError('USB connection cancelled')


@dataclass(frozen=True)
class ScopedUSBAdmission:
    """Hashed operator admission, not a runtime/boot success assertion.

    P2 evidence mapping uses baseline_evidence for the installed module,
    transition_evidence for armed selection plus proven manual runtime, and
    rollback_evidence for controlled return/manual recovery. The legacy field
    network_adb_evidence records historical pre-boot access for P2; it does not
    claim that Wi-Fi ADB is live after reboot. P1 retains its existing contract.
    Callers must supply the P2 scope/kind pair explicitly; defaults stay P1.
    """
    physical_key: str
    usb_serial_sha256: str
    issued_unix: float
    expires_unix: float
    baseline_evidence: dict
    network_adb_evidence: dict
    transition_evidence: dict
    rollback_evidence: dict
    manual_recovery_route: str
    failure_boundaries: str
    scope: str = "P1_NATIVE_CARLIFE"
    recovery_kind: str = "OWNER_DECLARED_MANUAL_RECOVERY_WITH_LIVE_NETWORK_ADB"
    current_session_owner: str = "CarLife HU"

    def require(self, identity):
        now = time.time()
        allowed_contracts = (
            ("P1_NATIVE_CARLIFE", "OWNER_DECLARED_MANUAL_RECOVERY_WITH_LIVE_NETWORK_ADB"),
            ("P2_MAGISK_BOOT_ATTACH", "OWNER_CONFIRMED_MANUAL_RECOVERY_WITH_ARMED_MAGISK_RUNTIME"),
            ("BOOT_NATIVE_ATTACH", "OWNER_CONFIRMED_MANUAL_RECOVERY_WITH_EARLY_INIT_RUNTIME"),
        )
        if ((self.scope, self.recovery_kind) not in allowed_contracts or
            self.current_session_owner != "CarLife HU" or
            not self.issued_unix <= now <= self.expires_unix or
            not 0 < self.expires_unix - self.issued_unix <= 7200 or
            not identity.ports or self.physical_key != identity.physical_key or
            len(self.usb_serial_sha256) != 64 or self.usb_serial_sha256 != identity.serial_sha256 or
            not self.manual_recovery_route or not self.failure_boundaries):
            raise RecoveryBlocked("P1 transaction admission invalid, expired or mismatched; no USB action")
        for ref in (self.baseline_evidence, self.network_adb_evidence,
                    self.transition_evidence, self.rollback_evidence):
            try:
                path = Path(ref["path"])
                if not path.is_absolute() or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
                    raise ValueError("evidence must be a bounded absolute file")
                if hashlib.sha256(path.read_bytes()).hexdigest() != ref["sha256"]:
                    raise ValueError("evidence hash mismatch")
            except (KeyError, OSError, TypeError, ValueError) as error:
                raise RecoveryBlocked(f"P1 admission evidence invalid: {error}") from error

    @classmethod
    def load(cls, path):
        return cls(**json.loads(Path(path).read_text()))


class USBStream:
    """Stream reads and complete CarLife packet writes over the accessory pair."""
    def __init__(self, usb, handle, owner_lock, evidence, observer=None):
        self.usb, self.handle, self.owner_lock = usb, handle, owner_lock
        self.evidence = evidence
        self.timeout = .5
        self.closed = False
        self.close_lock = threading.Lock()
        self.close_callbacks = []
        self.send_lock = threading.Lock()
        self.first_write_complete = False
        self.write_failed = False
        self.failure_reason = None
        self.observer = observer
        self.rx_bytes = self.tx_bytes = 0
        self.pending = bytearray()

    def settimeout(self, timeout):
        if not .01 <= timeout <= 10:
            raise ValueError("USB stream timeout must be 0.01..10 seconds")
        self.timeout = timeout

    def recv(self, size):
        if self.closed:
            return b""
        if not 1 <= size <= 4 * 1024 * 1024:
            raise ValueError("USB stream recv capacity outside 1..4MiB")
        if self.pending:
            data = bytes(self.pending[:size])
            del self.pending[:size]
            return data
        # USB bulk capacities must be max-packet aligned. Never trim a transfer.
        capacity = max(16384, ((size + 511) // 512) * 512)
        try:
            data = self.handle.read(capacity, self.timeout)
        except TimeoutError as error:
            raise socket.timeout(str(error)) from error
        self.rx_bytes += len(data)
        self.pending.extend(data[size:])
        return data[:size]

    def sendall(self, data):
        with self.send_lock:
            if self.closed or self.write_failed:
                raise OSError("USB stream closed or failed; write replay prohibited")
            if not data:
                return
            # HUClient sends exactly one Packet.encode() result per call.
            # Reject fragments/coalesced packets before any USB transfer.
            if len(data) < 8:
                raise ValueError("USB sendall requires one complete CarLife packet")
            channel, inner_size = struct.unpack_from(">II", data)
            minimum = 8 if channel in (1, 6) else 12
            if (channel not in range(1, 8) or not minimum <= inner_size <= 4 * 1024 * 1024
                    or len(data) != inner_size + 8):
                raise ValueError("USB sendall requires one complete CarLife packet")
            if minimum == 8:
                declared, reserved, message = struct.unpack_from(">HHI", data, 8)
            else:
                declared, _, message = struct.unpack_from(">III", data, 8)
                reserved = 0
            if reserved or message >> 16 != channel or declared != inner_size - minimum:
                raise ValueError("USB sendall requires one complete CarLife packet")
            first = not self.first_write_complete
            # The gadget can enumerate before the MD queues its first read.
            # Keep two seconds for VERSION_MATCH inside the existing absolute
            # eight-second WAIT_VERSION bound; later commands retain two seconds.
            budget = 6 if first else 2
            deadline = time.monotonic() + budget
            started = time.monotonic_ns()
            if first and self.observer:
                self.observer("usb_first_write_begin", bytes=len(data), deadline_seconds=budget,
                              payload_sha256=hashlib.sha256(data).hexdigest(),
                              framing="separate_outer_header_and_body", header_bytes=8,
                              wait_version_deadline_seconds=8, subsequent_write_seconds=2)
            try:
                # Baidu HU AOAHostSetup.bulkTransferOut(head, ..., msg, ...)
                # writes the outer header separately from the inner message.
                # Source: milesking/apollo-DuerOS, CarLife-Android-Vehicle/src/
                # com/baidu/carlifevehicle/connect/AOAHostSetup.java:413-423.
                # Preserve this boundary for accessory readers doing read(8)
                # then read(body_length); a combined transfer can lose its tail.
                # The handle chunks the body at 16 KiB. Both parts share this
                # lock and one deadline, including any partial-write retries.
                written = 0
                for part in (data[:8], data[8:]):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"USB write deadline after {written}/{len(data)} bytes")
                    count = self.handle.write(part, remaining)
                    written += count
                    if count != len(part):
                        raise OSError(f"short USB stream write {written}/{len(data)}")
            except Exception as error:
                # A timeout may have sent a prefix. Never retry this logical
                # write or grant another startup window on this stream.
                self.write_failed = True
                if first and isinstance(error, TimeoutError):
                    self.evidence['first_handshake_write_timeout'] = True
                # Publish the cause before cancel wakes the reader. Otherwise
                # its InterruptedError can win the client failure race.
                self.failure_reason = f"{type(error).__name__}: {error}"
                self.handle.cancel.set()
                if first and self.observer:
                    self.observer("usb_first_write_failed", bytes=len(data), deadline_seconds=budget,
                                  elapsed_ms=(time.monotonic_ns()-started)/1e6,
                                  error=f"{type(error).__name__}: {error}", replay=False)
                raise
            self.tx_bytes += written
            self.first_write_complete = True
            if first and self.observer:
                self.observer("usb_first_write_complete", bytes=written, deadline_seconds=budget,
                              elapsed_ms=(time.monotonic_ns()-started)/1e6)

    def write_accessory_record(self, header, body):
        """Write a WeLink or EasyConn record, preserving Android's two bulk reads."""
        if len(header) not in (8, 24) or len(body) > 2 * 1024 * 1024:
            raise ValueError("Invalid accessory record length")
        self._write_parts((header, body))

    def write_accessory_frame(self, data):
        """LinkCore and AAP read an entire frame in one Android transfer."""
        if not 4 <= len(data) <= 16384:
            raise ValueError("Invalid accessory frame length")
        self._write_parts((data,))

    def _write_parts(self, parts):
        with self.send_lock:
            if self.closed or self.write_failed:
                raise OSError("Accessory stream closed")
            # Android may show the accessory chooser before the app queues its
            # first read. Keep later writes bounded and never replay a prefix.
            first = not self.first_write_complete
            deadline = time.monotonic() + (20 if first else 3)
            try:
                for part in parts:
                    if part:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or self.handle.write(part, remaining) != len(part):
                            raise OSError("Incomplete accessory record")
                        self.tx_bytes += len(part)
                self.first_write_complete = True
            except Exception as error:
                self.write_failed = True
                self.handle.cancel.set()
                if first and isinstance(error, TimeoutError) and not self.tx_bytes:
                    raise TimeoutError("Телефон не прочитал первый пакет USB. Разблокируйте телефон, выберите HSD в окне USB и повторите подключение.") from error
                raise

    def shutdown(self, _how=socket.SHUT_RDWR):
        self.handle.cancel.set()

    def add_close_callback(self, callback):
        """Retire an optional USB user before releasing the shared handle.

        A client worker can close the stream on protocol failure before the UI
        notices. Registration and close share the same lock; a late subscriber
        is closed immediately instead of starting on a retired USB session.
        Callbacks must not close/register on this stream themselves.
        """
        with self.close_lock:
            if self.closed:
                callback()
            else:
                self.close_callbacks.append(callback)

    def close(self):
        with self.close_lock:
            if self.closed:
                return
            self.closed = True
            self.pending.clear()
            try:
                callbacks, self.close_callbacks = self.close_callbacks, []
                for callback in callbacks:
                    try:
                        callback()
                    except Exception as error:
                        self.evidence.setdefault("close_callback_errors", []).append(
                            f"{type(error).__name__}: {error}")
                self.handle.close()
            finally:
                try:
                    self.usb.close()
                finally:
                    try:
                        unlock_owner(self.owner_lock)
                    finally:
                        self.owner_lock.close()


class NativeUSBTransportFactory:
    """Exact device acquisition, at most one AOA START, then accessory reconnect.

    An already-accessory acquisition is reported separately and is not proof
    that a normal host-initiated transition succeeded.
    """
    def __init__(self, identity, admission, output_dir, *, allow_aoa_start=False,
                 strings=DEFAULT_STRINGS, reenumeration_timeout=15, usb_factory=LibUSB,
                 on_claim_wait=None, cancel=None):
        self.identity, self.admission = identity, admission
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.allow_aoa_start, self.strings = allow_aoa_start, tuple(strings)
        if not 1 <= reenumeration_timeout <= 60:
            raise ValueError("re-enumeration timeout must be 1..60 seconds")
        self.reenumeration_timeout = reenumeration_timeout
        self.usb_factory = usb_factory
        self.start_requested = False
        self.invocations = 0
        self.cancel = cancel if cancel is not None else threading.Event()
        self.on_claim_wait = on_claim_wait
        self.events = deque(maxlen=256)
        self.event_bytes = 0

    def event(self, stage, **details):
        event = {"unix": time.time(), "monotonic_ns": time.monotonic_ns(), "stage": stage, **details}
        self.events.append(event)
        line = json.dumps(event) + "\n"
        if self.event_bytes + len(line.encode()) <= 1024 * 1024:
            with (self.output_dir / "native-transport.jsonl").open("a") as log:
                log.write(line)
            self.event_bytes += len(line.encode())

    def _record_start_intent(self):
        # Root's transition evidence is the unique armed-result record, including
        # this trial's nonce and guard identity. Keep intent beside that record,
        # not in a per-GUI output: a restarted HU cannot replay the same trial.
        ref = self.admission.transition_evidence
        key = self.identity.physical_key.replace(":", "-")
        path = Path(ref["path"]).parent / f".native-aoa-start-{key}-{ref['sha256']}.json"
        record = {"physical_key": self.identity.physical_key,
                  "usb_serial_sha256": self.identity.serial_sha256,
                  "transition_evidence": ref, "requested_unix": time.time(),
                  "pid": os.getpid(), "state": "INTENT_BEFORE_FIRST_AOA_REQUEST_NO_AUTOMATIC_REPLAY"}
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError as error:
            raise RecoveryBlocked("AOA START intent already exists for this armed trial; no replay after unknown outcome") from error
        with os.fdopen(fd, "w") as handle:
            json.dump(record, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.event("aoa_start_intent_durable", path=str(path), transition_sha256=ref["sha256"])

    def __call__(self, *, acquired_port=None):
        """Consume the desktop preflight's port lock or acquire one for a direct caller."""
        owner = acquired_port
        usb = handle = None
        try:
            with acquisition_stage("native_discovery", self.identity):
                _require_active(self.cancel)
                self.admission.require(self.identity)
            if owner is None:
                owner = acquire_usb_port(self.identity, self.cancel, self.on_claim_wait)
            owner.seek(0)
            owner.truncate()
            owner.write(json.dumps({"pid": os.getpid(), "physical_key": self.identity.physical_key,
                                    "owner": "CarLife HU", "scope": self.admission.scope}))
            owner.flush()
            self.invocations += 1
            with acquisition_stage("native_discovery", self.identity):
                usb = self.usb_factory()
                devices = usb.discover()
                try:
                    selected = select_exact(devices, self.identity)
                except ValueError:
                    selected = select_exact(devices, self.identity, reenumerated=True)
                selected_identity = USBIdentity(**{**selected["identity"],
                    "ports": tuple(selected["identity"]["ports"]), "serial_sha256": self.identity.serial_sha256})
                self.admission.require(selected_identity)
            stage = ("native_accessory_open" if (selected_identity.vid, selected_identity.pid) in ACCESSORY_IDS
                     else "native_normal_open")
            handle = open_for_acquisition(usb, selected_identity, selected_identity=self.identity, stage=stage)
            self.event("selected_serial_verified", identity=asdict(selected_identity), invocation=self.invocations)
            started_here = False
            protocol = None
            if (selected_identity.vid, selected_identity.pid) not in ACCESSORY_IDS:
                with acquisition_stage("aoa_control", self.identity):
                    _require_active(self.cancel)
                    if not self.allow_aoa_start or self.start_requested:
                        raise RecoveryBlocked("No repeat AOA START; new normal-state transition needs a new reviewed transaction")
                    self._record_start_intent()
                    self.start_requested = True  # Unknown outcome must never replay START automatically.
                    public_strings = self.strings
                    if self.strings[0] == "ICCOA":
                        public_strings = (*self.strings[:-1], "[hidden]")
                    self.event("aoa_start_requested", strings=public_strings, requests=[51, 52, 52, 52, 52, 52, 52, 53])
                # The result of a failed control transfer (especially START)
                # can be unknown. Never label it complete or repeat the switch.
                with acquisition_stage("aoa_control", self.identity, attempted_identity=selected_identity,
                                       aoa_control_complete=None):
                    def observe_request(stage, **details):
                        self.event(stage, **details)
                        if details.get("request") != 53:
                            _require_active(self.cancel)
                    _require_active(self.cancel)
                    protocol = handle.start_accessory(self.strings, self.admission, observer=observe_request)
                self.event("aoa_control_complete", aoa_version=protocol)
                handle.close()
                handle = None
                with acquisition_stage("post_aoa_wait", self.identity, aoa_control_complete=True):
                    selected = usb.wait_accessory(self.identity, self.cancel, self.reenumeration_timeout)
                selected_identity = USBIdentity(**{**selected["identity"],
                    "ports": tuple(selected["identity"]["ports"]), "serial_sha256": self.identity.serial_sha256})
                handle = open_for_acquisition(usb, selected_identity, selected_identity=self.identity,
                                              stage="post_aoa_accessory_open", aoa_control_complete=True)
                self.event("accessory_reenumerated_serial_verified", identity=asdict(selected_identity))
                started_here = True
            with acquisition_stage("accessory_claim", self.identity, attempted_identity=selected_identity,
                                   aoa_control_complete=started_here):
                claim_accessory_when_available(handle, self.admission, self.cancel, self.on_claim_wait)
                _require_active(self.cancel)
            evidence = {"backend": "DIRECT_USB_AOA", "identity": asdict(selected_identity),
                        "bulk_pair": asdict(handle.pair), "aoa_version": protocol,
                        "entry": "HOST_INITIATED_51_52_53" if started_here else "ALREADY_ACCESSORY",
                        "admission_scope": self.admission.scope, "recovery_kind": self.admission.recovery_kind,
                        "universal_recovery_verified": False, "adb_data_plane": False}
            if getattr(handle, 'windows_selection', None) is not None:
                evidence['windows_selection'] = handle.windows_selection
            self.event("accessory_claimed", **evidence)
            return USBStream(usb, handle, owner, evidence, observer=self.event)
        except BaseException as error:
            # Keep the actual acquisition exception, even if a secondary
            # cleanup or a write to the diagnostic directory also fails.
            secondary = []
            for label, item in (("handle", handle), ("context", usb), ("owner", owner)):
                if item is not None:
                    try:
                        item.close()
                    except Exception as cleanup:
                        secondary.append(f"{label}.close: {type(cleanup).__name__[:80]}")
            details = getattr(error, "connection_failure", None)
            if details is not None and secondary:
                details["cleanup_errors"] = list(secondary)
            try:
                self.event("acquisition_failed", error=f"{type(error).__name__}: {error}",
                           aoa_start_requested=self.start_requested, automatic_usb_rollback=False,
                           connection_failure=details, cleanup_errors=list(secondary))
            except Exception as log_error:
                secondary.append(f"acquisition_failed log: {type(log_error).__name__[:80]}")
                if details is not None:
                    details["cleanup_errors"] = list(secondary)
            if secondary and hasattr(error, "add_note"):
                error.add_note("USB cleanup: " + "; ".join(secondary))
            raise
