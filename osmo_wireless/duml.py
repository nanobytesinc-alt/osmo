"""DJI DUML binary framing, CRC8/CRC16, and BLE command builders."""

from __future__ import annotations

from dataclasses import dataclass

FLAGS_REQUEST = 0x40
FLAGS_RESPONSE = 0xC0

ADDR_APP = 0x02
ADDR_CAMERA = 0x01
ADDR_WIFI = 0x07
ADDR_SESSION = 0xF0
ADDR_WAKE = 0x1C


def crc8(data: bytes) -> int:
    """DUML header CRC-8 (init 0x77, poly 0x8C reflected)."""
    crc = 0x77
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8C if crc & 1 else crc >> 1
    return crc


def crc16(data: bytes) -> int:
    """DUML frame CRC-16 (init 0x3692, poly 0x8408 reflected)."""
    crc = 0x3692
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc


def pack_string(s: str) -> bytes:
    raw = s.encode("utf-8")
    if len(raw) > 0xFF:
        raise ValueError("String too long for DUML PackString")
    return bytes([len(raw)]) + raw


@dataclass
class DumlFrame:
    sender: int
    receiver: int
    msg_id: int
    flags: int
    cmd_set: int
    cmd_id: int
    payload: bytes = b""

    @property
    def key(self) -> tuple[int, int]:
        return (self.cmd_set, self.cmd_id)

    def encode(self) -> bytes:
        total_len = 13 + len(self.payload)
        if total_len > 0x3FF:
            raise ValueError(f"DUML frame too long: {total_len}")
        ver_len_hi = (1 << 2) | ((total_len >> 8) & 0x03)
        hdr3 = bytes([0x55, total_len & 0xFF, ver_len_hi])
        c8 = crc8(hdr3)
        body = (
            hdr3
            + bytes(
                [
                    c8,
                    self.sender & 0xFF,
                    self.receiver & 0xFF,
                    (self.msg_id >> 8) & 0xFF,
                    self.msg_id & 0xFF,
                    self.flags & 0xFF,
                    self.cmd_set & 0xFF,
                    self.cmd_id & 0xFF,
                ]
            )
            + self.payload
        )
        c16 = crc16(body)
        return body + bytes([c16 & 0xFF, (c16 >> 8) & 0xFF])

    @classmethod
    def decode(cls, raw: bytes) -> DumlFrame | None:
        if len(raw) < 13 or raw[0] != 0x55:
            return None
        total_len = (raw[1] | (raw[2] << 8)) & 0x3FF
        ver = raw[2] >> 2
        if ver != 1 or total_len < 13 or total_len > len(raw):
            return None
        if crc8(raw[:3]) != raw[3]:
            return None
        body = raw[: total_len - 2]
        want_c16 = raw[total_len - 2] | (raw[total_len - 1] << 8)
        if crc16(body) != want_c16:
            return None
        return cls(
            sender=raw[4],
            receiver=raw[5],
            msg_id=(raw[6] << 8) | raw[7],
            flags=raw[8],
            cmd_set=raw[9],
            cmd_id=raw[10],
            payload=raw[11 : total_len - 2],
        )


def iter_duml_frames(raw: bytes) -> list[DumlFrame]:
    """Scan a byte buffer and yield all CRC-valid DUML frames."""
    frames: list[DumlFrame] = []
    i = 0
    n = len(raw)
    while i + 13 <= n:
        if raw[i] != 0x55:
            i += 1
            continue
        frame = DumlFrame.decode(raw[i:])
        if frame is None:
            i += 1
            continue
        frames.append(frame)
        i += 13 + len(frame.payload)
    return frames


def _req(receiver: int, msg_id: int, cmd_set: int, cmd_id: int, payload: bytes = b"") -> DumlFrame:
    return DumlFrame(
        sender=ADDR_APP,
        receiver=receiver,
        msg_id=msg_id,
        flags=FLAGS_REQUEST,
        cmd_set=cmd_set,
        cmd_id=cmd_id,
        payload=payload,
    )


def session_open(msg_id: int) -> DumlFrame:
    return _req(ADDR_SESSION, msg_id, 0x00, 0x2B, bytes([0x04, 0x00]))


def session_keepalive(msg_id: int) -> DumlFrame:
    return _req(ADDR_SESSION, msg_id, 0x00, 0x2B, bytes([0x01, 0x01]))


def wake(msg_id: int) -> DumlFrame:
    return _req(ADDR_WAKE, msg_id, 0x53, 0x10, bytes(4))


def set_pairing_pin(msg_id: int, identifier: str, token: str = "osmo") -> DumlFrame:
    return _req(ADDR_WIFI, msg_id, 0x07, 0x45, pack_string(identifier) + pack_string(token))


def pairing_approval_ack(msg_id: int) -> DumlFrame:
    return DumlFrame(
        sender=ADDR_APP,
        receiver=ADDR_WIFI,
        msg_id=msg_id,
        flags=FLAGS_RESPONSE,
        cmd_set=0x07,
        cmd_id=0x46,
        payload=bytes([0x00]),
    )


def get_wifi_ssid(msg_id: int) -> DumlFrame:
    return _req(ADDR_WIFI, msg_id, 0x07, 0x07)


def get_wifi_password(msg_id: int) -> DumlFrame:
    return _req(ADDR_WIFI, msg_id, 0x07, 0x0E)


def get_wifi_mac(msg_id: int) -> DumlFrame:
    return _req(ADDR_WIFI, msg_id, 0x07, 0x0C)


def parse_packed_string_reply(payload: bytes) -> tuple[int, str]:
    if len(payload) < 2:
        raise ValueError(f"Short packed-string reply: {payload.hex()}")
    status = payload[0]
    n = payload[1]
    raw = payload[2 : 2 + n]
    if len(raw) != n:
        raise ValueError(f"Truncated packed string: {payload.hex()}")
    return status, raw.decode("utf-8", errors="replace")
