"""UDP datalink, CompositePack manifest decoder, and camera session (list & delete)."""

from __future__ import annotations

import logging
import random
import socket
import struct
import threading
import time
from dataclasses import dataclass

from .duml import DumlFrame, iter_duml_frames

log = logging.getLogger("osmo.datalink")

PKT_HANDSHAKE = 0x00
PKT_TELEMETRY = 0x01
PKT_ACK = 0x04
PKT_COMMAND = 0x05

_REF_HANDSHAKE_FRAME = bytes.fromhex(
    "000064006400c005140000640000019001c005140000640014006400c00514000064000101040102"
)
HANDSHAKE_TAIL = _REF_HANDSHAKE_FRAME[2:]

LIST_BASE = bytes.fromhex(
    "4a002a10010000000000010000002d000d0100ffffffffffffffff000100000000000000000000000000"
)
APP_PRESENCE = bytes.fromhex("170046237c415050000000000002")

SD_QUERY_CTR = 1
INTERNAL_QUERY_CTR = 2
NEWEST_SENTINEL = 0x40000001

UDP_10004_ONLY_MODELS = {0x15}
SINGLE_STORE_INTERNAL_MODELS = {0x19}


@dataclass
class MediaRecord:
    folder: str
    name: str
    media_path: str
    thumb_path: str | None
    handle: int
    size: int
    storage: int | None = None

    @property
    def ext(self) -> str:
        return self.name.rsplit(".", 1)[-1].upper() if "." in self.name else ""


def _assemble_handshake(base_seq: int) -> bytes:
    return bytes([base_seq & 0xFF, (base_seq >> 8) & 0xFF]) + HANDSHAKE_TAIL


def udp_header(pkt_type: int, payload_len: int, session_id: int, seq: int) -> bytes:
    total = 8 + payload_len
    w0 = (1 << 15) | (total & 0x3FFF)
    b = bytes(
        [
            w0 & 0xFF,
            (w0 >> 8) & 0xFF,
            session_id & 0xFF,
            (session_id >> 8) & 0xFF,
            seq & 0xFF,
            (seq >> 8) & 0xFF,
            pkt_type & 0xFF,
        ]
    )
    xor = 0
    for x in b:
        xor ^= x
    return b + bytes([xor])


def routing_header(seq: int, cmd_counter: int) -> bytes:
    ack = (seq - 8) & 0xFFFF
    return bytes(
        [
            ack & 0xFF,
            (ack >> 8) & 0xFF,
            seq & 0xFF,
            (seq >> 8) & 0xFF,
            0,
            0,
            0,
            0,
            cmd_counter & 0xFF,
            0x01,
            0x00,
            0x00,
        ]
    )


def _list_cmd(ctr: int, cursor: int) -> bytes:
    p = bytearray(LIST_BASE)
    p[4] = ctr
    struct.pack_into("<I", p, 10, cursor & 0xFFFFFFFF)
    return bytes(p)


def _device_info_payload() -> bytes:
    b = bytearray(62)
    b[1:4] = b"APP"
    b[41] = 0x02
    b[50] = 0x02
    b[51] = 0x08
    return bytes(b)


def _read_path(buf: bytes, i: int, sub: int, prefix: bytes) -> tuple[bytes, int] | None:
    if i + 6 > len(buf) or buf[i] != 0x1A:
        return None
    if buf[i + 2 : i + 5] != b"\x00\x00\x00" or buf[i + 5] != sub:
        return None
    slen = buf[i + 1] - 6
    if slen < len(prefix):
        return None
    value = buf[i + 6 : i + 6 + slen]
    if len(value) != slen or not value.startswith(prefix):
        return None
    return value, i + 6 + slen


def _reassemble_manifest(raw: bytes, request_ctr: int | None = None) -> bytes:
    out = bytearray()
    for frame in iter_duml_frames(raw):
        if frame.cmd_set != 0x00 or frame.cmd_id != 0x27:
            continue
        pl = frame.payload
        if len(pl) <= 10 or pl[0] != 0x4A or pl[1] != 0x01:
            continue
        if request_ctr is not None and pl[4] != request_ctr:
            continue
        out += pl[10:]
    return bytes(out)


def _decode_manifest(buf: bytes) -> list[MediaRecord]:
    medias: list[tuple[int, int, str]] = []
    i = 0
    while i < len(buf):
        f = _read_path(buf, i, sub=1, prefix=b"DCIM/")
        if f:
            medias.append((i, f[1], f[0].decode("ascii", "replace")))
            i = f[1]
        else:
            i += 1

    files: list[MediaRecord] = []
    for k, (pos, end, path) in enumerate(medias):
        lo = medias[k - 1][1] if k else 0
        hi = medias[k + 1][0] if k + 1 < len(medias) else len(buf)
        parts = path.split("/")
        folder = parts[1] if len(parts) > 1 else ""
        base = path.rsplit("/", 1)[-1]

        ext = ""
        j = lo
        needle = (base + ".").encode()
        while j < hi - 2:
            if buf[j] == 0x0D and buf[j + 2 : j + 2 + len(needle)] == needle:
                fld_end = j + 2 + buf[j + 1]
                ext = buf[j + 2 + len(needle) : fld_end].decode("ascii", "replace").upper()
                break
            j += 1

        thumb = None
        t = end
        while t < hi:
            tf = _read_path(buf, t, sub=2, prefix=b"MISC/")
            if tf:
                thumb = tf[0].decode("ascii", "replace")
                break
            t += 1

        handle = size = 0
        p = lo
        while p < pos - 1:
            if buf[p] == 0x19 and buf[p + 1] == 0x06 and p >= 1 and buf[p - 1] in (0xFE, 0xFF):
                if p - 10 >= 0:
                    handle = struct.unpack_from("<I", buf, p - 10)[0]
                if p - 14 >= 0:
                    size = struct.unpack_from("<I", buf, p - 14)[0]
                break
            p += 1
        else:
            q = pos - 7
            if q >= 14 and buf[q] == 0x19 and buf[q + 1] == 0x06:
                handle = struct.unpack_from("<I", buf, q - 10)[0]
                size = struct.unpack_from("<I", buf, q - 14)[0]

        name = f"{base}.{ext}" if ext else base
        files.append(
            MediaRecord(
                folder=folder,
                name=name,
                media_path=path,
                thumb_path=thumb,
                handle=handle,
                size=size,
            )
        )
    return files


class DatalinkTransport:
    def __init__(self, ip: str, port: int, *, bind_local: bool = False):
        self.ip = ip
        self.port = port
        self._bind_local = bind_local
        self._sock: socket.socket | None = None
        self.session_id = 0
        self.base_seq = 0xB887
        self.cam_channel = 0xB887
        self._udp_seq = 0
        self._duml_seq = 0xA000
        self._cmd_counter = 0
        self._peer_cursor = 0

    def open(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if self._bind_local:
            try:
                self._sock.bind(("", self.port))
            except OSError as e:
                log.debug("Local udp/%d bind failed (%s) — using ephemeral port", self.port, e)
        self._sock.settimeout(0.2)
        self.session_id = random.randint(0x1000, 0xFFFE)
        self.base_seq = random.randint(0x1000, 0xF000) & 0xFFF8
        self.cam_channel = self.base_seq
        self._peer_cursor = 0

    def close(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def _send(self, pkt: bytes) -> bool:
        assert self._sock is not None
        try:
            self._sock.sendto(pkt, (self.ip, self.port))
            return True
        except OSError as e:
            log.debug("UDP sendto failed: %s", e)
            return False

    def _advance(self) -> None:
        self._udp_seq = (self._udp_seq + 8) & 0xFFFF

    def send_raw(self, pkt_type: int, payload: bytes) -> None:
        pkt = udp_header(pkt_type, len(payload), self.session_id, self._udp_seq) + payload
        if self._send(pkt):
            self._advance()

    def recv_all(self, duration: float) -> list[bytes]:
        assert self._sock is not None
        out: list[bytes] = []
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            try:
                data = self._sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            out.append(data)
            if len(data) >= 10:
                ch = data[8] | (data[9] << 8)
                if ch != 0:
                    self.cam_channel = ch
            if len(data) == 34 and data[6] == PKT_TELEMETRY:
                self._peer_cursor = data[10] | (data[11] << 8)
        return out

    def handshake(self, attempts: int = 20) -> bytes | None:
        payload = _assemble_handshake(self.base_seq)
        log.debug("UDP handshake SYN -> %s:%d sid=0x%04x base=0x%04x", self.ip, self.port, self.session_id, self.base_seq)
        for i in range(attempts):
            self.send_raw(PKT_HANDSHAKE, payload)
            got = self.recv_all(0.35)
            for r in got:
                if len(r) >= 8 and r[6] == PKT_HANDSHAKE:
                    log.debug("UDP handshake reply on attempt %d (%dB): %s", i + 1, len(r), r[:32].hex())
                    return r
        log.debug("UDP handshake failed after %d attempts", attempts)
        return None

    def sync_seq_to_channel(self) -> None:
        self._udp_seq = (self.cam_channel + 8) & 0xFFFF

    def send_ack(self) -> None:
        def grp(v: int) -> bytes:
            return bytes([v & 0xFF, (v >> 8) & 0xFF, v & 0xFF, (v >> 8) & 0xFF, 0, 0, 0, 0])

        payload = grp(self._peer_cursor) + grp(self.base_seq) + grp(self.base_seq) + b"\x00\x00"
        hdr = udp_header(PKT_ACK, len(payload), self.session_id, 0)
        self._send(hdr + payload)

    def send_duml(
        self,
        cmd_set: int,
        cmd_id: int,
        payload: bytes,
        *,
        receiver_type: int,
        receiver_id: int,
        cmd_type: int = 2,
    ) -> None:
        self._cmd_counter += 1
        rt = routing_header(self._udp_seq, self._cmd_counter)
        frame = DumlFrame(
            sender=0x02,
            receiver=((receiver_id << 5) | receiver_type) & 0xFF,
            msg_id=self._duml_seq,
            flags=(cmd_type << 5) & 0xFF,
            cmd_set=cmd_set,
            cmd_id=cmd_id,
            payload=payload,
        ).encode()
        self._duml_seq = (self._duml_seq + 1) & 0xFFFF
        pkt = udp_header(PKT_COMMAND, len(rt) + len(frame), self.session_id, self._udp_seq) + rt + frame
        log.debug(
            "UDP DUML TX cmd=0x%02x/0x%02x dst=0x%02x seq=0x%04x pl=%s",
            cmd_set,
            cmd_id,
            ((receiver_id << 5) | receiver_type) & 0xFF,
            self._udp_seq,
            payload.hex()[:80],
        )
        if self._send(pkt):
            self._advance()


class CameraSession:
    """Manages UDP datalink registration, playback mode, file listing, and deletion."""

    def __init__(self, host: str = "192.168.2.1", model_id: int | None = None):
        self.host = host
        self.model_id = model_id
        self.tx: DatalinkTransport | None = None
        self.playback_reported = False
        self._io_lock = threading.Lock()
        self._ka_stop: threading.Event | None = None
        self._ka_thread: threading.Thread | None = None

    def open(self) -> None:
        configs = [(10004, False), (9004, True)] if self.model_id in UDP_10004_ONLY_MODELS else [(9004, True), (10004, False)]
        for port, tcp_poke in configs:
            if tcp_poke:
                try:
                    with socket.create_connection((self.host, 7001), timeout=2.0):
                        log.debug("TCP 7001 poke succeeded")
                except OSError as e:
                    log.debug("TCP 7001 poke failed (%s)", e)

            tx = DatalinkTransport(self.host, port, bind_local=(port == 9004))
            tx.open()
            if tx.handshake(attempts=15) is not None:
                self.tx = tx
                tx.sync_seq_to_channel()
                tx.send_ack()
                log.info("UDP datalink established on %s:%d", self.host, port)
                break
            tx.close()

        if self.tx is None:
            raise RuntimeError(f"Could not establish UDP datalink to {self.host}")

        # Register app presence & device info
        self.tx.send_duml(0x00, 0x88, APP_PRESENCE, receiver_type=0x08, receiver_id=1)
        self.tx.send_duml(0x00, 0x05, _device_info_payload(), receiver_type=0x01, receiver_id=0)
        self._drain(0.4)
        self.tx.send_ack()
        self.start_keepalive()

    def close(self) -> None:
        self.stop_keepalive()
        if self.tx is not None:
            try:
                log.debug("Exiting camera playback mode (0x02/0x0C 01010000)")
                self.tx.send_duml(0x02, 0x0C, bytes.fromhex("01010000"), receiver_type=0x01, receiver_id=0)
                time.sleep(0.15)
            except Exception as e:
                log.debug("Exit playback send failed (ignored): %s", e)
            self.tx.close()
            self.tx = None

    def start_keepalive(self) -> None:
        if self._ka_thread is not None:
            return
        self._ka_stop = threading.Event()

        def _loop() -> None:
            while self._ka_stop and not self._ka_stop.wait(1.0):
                if self.tx is None:
                    break
                with self._io_lock:
                    self.tx.send_duml(0x00, 0x88, APP_PRESENCE, receiver_type=0x08, receiver_id=1)
                    self.tx.send_ack()

        self._ka_thread = threading.Thread(target=_loop, daemon=True)
        self._ka_thread.start()

    def stop_keepalive(self) -> None:
        if self._ka_stop:
            self._ka_stop.set()
        if self._ka_thread and self._ka_thread.is_alive():
            self._ka_thread.join(timeout=2.0)
        self._ka_thread = None
        self._ka_stop = None

    def _drain(self, duration: float) -> list[bytes]:
        assert self.tx is not None
        got = self.tx.recv_all(duration)
        for d in got:
            for frame in iter_duml_frames(d):
                if frame.cmd_set == 0x02 and frame.cmd_id == 0x80 and len(frame.payload) >= 13:
                    flags = struct.unpack_from("<I", frame.payload, 0)[0]
                    self.playback_reported = bool(flags & 0x40000000)
        return got

    def enter_playback(self, attempts: int = 3) -> bool:
        assert self.tx is not None
        if self.playback_reported:
            return True
        for i in range(attempts):
            self.tx.send_duml(0x02, 0x0C, bytes.fromhex("01010001"), receiver_type=0x01, receiver_id=0)
            deadline = time.monotonic() + 0.9
            while time.monotonic() < deadline:
                self._drain(0.15)
                if self.playback_reported:
                    log.info("Camera entered playback mode (attempt %d)", i + 1)
                    return True
        log.debug("Playback mode flag not confirmed (continuing anyway)")
        return False

    def run_command(
        self,
        cmd_set: int,
        cmd_id: int,
        payload: bytes,
        *,
        receiver_type: int = 0x01,
        receiver_id: int = 0,
        timeout: float = 3.0,
    ) -> bytes | None:
        assert self.tx is not None
        with self._io_lock:
            self.tx.send_duml(cmd_set, cmd_id, payload, receiver_type=receiver_type, receiver_id=receiver_id)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                got = self._drain(0.25)
                for d in got:
                    for frame in iter_duml_frames(d):
                        if frame.cmd_set == cmd_set and frame.cmd_id == cmd_id and frame.payload:
                            return frame.payload
                self.tx.send_ack()
        return None

    def list_media(self) -> list[MediaRecord]:
        """Query camera media manifest across SD (ctr=1) and internal (ctr=2) stores."""
        assert self.tx is not None
        self.enter_playback()

        all_records: list[MediaRecord] = []
        seen_paths: set[str] = set()

        ctrs = [INTERNAL_QUERY_CTR] if self.model_id in SINGLE_STORE_INTERNAL_MODELS else [SD_QUERY_CTR, INTERNAL_QUERY_CTR]
        for ctr in ctrs:
            cursor = NEWEST_SENTINEL
            for page in range(25):
                raw_chunks = bytearray()
                with self._io_lock:
                    self.tx.send_duml(0x00, 0x26, _list_cmd(ctr, cursor), receiver_type=0x01, receiver_id=0)
                    deadline = time.monotonic() + 2.5
                    last_rx = time.monotonic()
                    while time.monotonic() < deadline:
                        got = self._drain(0.2)
                        if got:
                            last_rx = time.monotonic()
                            for d in got:
                                raw_chunks.extend(d)
                        elif time.monotonic() - last_rx > 0.6 and len(raw_chunks) > 0:
                            break
                        self.tx.send_ack()

                payload_buf = _reassemble_manifest(bytes(raw_chunks), request_ctr=ctr)
                if not payload_buf:
                    log.debug("Manifest query ctr=%d page=%d returned empty", ctr, page)
                    break

                records = _decode_manifest(payload_buf)
                log.debug("Manifest query ctr=%d page=%d decoded %d record(s)", ctr, page, len(records))
                new_count = 0
                for rec in records:
                    if rec.media_path not in seen_paths:
                        seen_paths.add(rec.media_path)
                        all_records.append(rec)
                        new_count += 1
                if new_count == 0 or len(records) < 20:
                    break
                cursor = records[-1].handle

        log.info("Camera manifest listed %d media record(s)", len(all_records))
        return all_records

    def delete_files(self, handles: list[int]) -> int | None:
        """Delete media files on camera by manifest handle (0x00/0x28)."""
        if not handles:
            return None
        self.run_command(0x02, 0x0C, bytes.fromhex("01010001"), timeout=1.5)
        n = len(handles)
        pl = bytearray([n])
        for h in handles:
            pl += struct.pack("<I", h)
        pl += struct.pack("<I", n) + b"\x00" + struct.pack("<I", n) + bytes([1, 1, 0, 0])

        log.info("Sending camera DELETE (0x00/0x28) for %d handle(s): %s", n, [f"0x{h:08x}" for h in handles])
        reply = self.run_command(0x00, 0x28, bytes(pl), timeout=10.0)
        if reply is None:
            log.warning("Camera DELETE returned no reply (may still have succeeded)")
            return None
        status = reply[0] | (reply[1] << 8) if len(reply) >= 2 else reply[0]
        log.info("Camera DELETE status=0x%04x", status)
        return status
