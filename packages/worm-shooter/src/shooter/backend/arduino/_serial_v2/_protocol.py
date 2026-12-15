"""
Encoding and decoding of the v2 serial protocol. The authoritative description
is `docs/format.md` in the firmware repository, which this module must agree
with. Nothing in here does any I/O.
"""

# std
import binascii
import struct
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import ClassVar, Self, override

# local
from shooter.types import XDirection, YDirection

# relative
from .._base import LaserState, MotorState, MoveEndReason, StageLimit

#
# public protocol constants
#

VERSION: int = 2
"""
The protocol version spoken by this module.
"""

BAUD_RATE: int = 500_000
"""
Baud rate the protocol is defined at.
"""

MAX_FRAME_BYTES: int = 48
"""
The largest permitted encoded frame, including its delimiter.
"""

U32_RANGE: int = 1 << 32
"""
Number of values a `u32` can hold. Sequence numbers and timestamps wrap here.
"""


#
# private constants
#

# struct format codes used in this module:
#   <  little-endian without padding
#   B  u8
#   H  u16
#   I  u32
#   i  i32
#   c  a single ASCII character

_CRC = struct.Struct("<H")
"""
The checksum at the end of every frame.
"""

_CRC_INIT: int = 0xFFFF
"""
Value that the checksum calculation starts from, as specified by the protocol.
"""

_HEADER = struct.Struct("<BII")
"""
Start of every message from the device: type, sequence number and timestamp.
"""


#
# exceptions
#


class FrameError(ValueError):
    """
    A received frame is damaged or does not match its type's layout.
    """


#
# framing
#

# a frame is:
#   COBS(body + CRC) + 0x00


def cobs_encode(data: bytes) -> bytes:
    """
    COBS-encode `data`, without a delimiter. Only supports input shorter than
    254 bytes, which every frame of this protocol is.
    """
    if len(data) >= 254:
        raise ValueError(f"data must be shorter than 254 bytes, got {len(data)}")

    # prefix every run of non-zero bytes with the distance to the next zero,
    encoded = b""
    for run in data.split(b"\x00"):
        encoded += bytes([len(run) + 1]) + run

    return encoded


def cobs_decode(data: bytes) -> bytes:
    """
    Reverse `cobs_encode`.

    :raises FrameError:
        If `data` is not valid COBS.
    """
    runs: list[bytes] = []
    i = 0
    while i < len(data):
        # the prefix says where the next one is, and the run is in between
        code = data[i]
        end = i + code
        run = data[i + 1 : end]
        if code == 0 or end > len(data) or 0 in run:
            raise FrameError("invalid COBS")
        runs.append(run)
        i = end

    # put back the zeros that separated the runs
    return b"\x00".join(runs)


def encode_frame(body: bytes) -> bytes:
    """
    Wrap a message body into a complete frame, including its delimiter.
    """
    crc = binascii.crc_hqx(body, _CRC_INIT)
    return cobs_encode(body + _CRC.pack(crc)) + b"\x00"


def decode_frame(frame: bytes) -> bytes:
    """
    Unwrap a frame, given without its delimiter, into the message body.

    :raises FrameError:
        If the frame is damaged.
    """
    # raw frame with 0s re-added
    raw = cobs_decode(frame)

    # the shortest body is a lone type byte
    if len(raw) < 1 + _CRC.size:
        raise FrameError("frame too short")

    # split off the checksum and compare it to the body's actual one
    body = raw[: -_CRC.size]
    (crc,) = _CRC.unpack(raw[-_CRC.size :])
    if binascii.crc_hqx(body, _CRC_INIT) != crc:
        raise FrameError("CRC mismatch")
    return body


class FrameSplitter:
    """
    Splits a stream of received bytes into frames.
    """

    _buffer: bytearray
    """
    Bytes of the current frame, which has not been delimited yet.
    """

    _discarding: bool
    """
    Whether bytes are being thrown away until the next delimiter, because the
    current frame is too long to be valid.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._discarding = False

    def feed(self, data: bytes) -> list[bytes]:
        """
        Add received bytes.

        :return:
            The frames completed by them, without their delimiters. Empty and
            oversized frames are dropped.
        """
        frames: list[bytes] = []
        for byte in data:
            # end of a frame, so start over with the next one
            if byte == 0:
                if self._buffer and not self._discarding:
                    frames.append(bytes(self._buffer))
                self._buffer.clear()
                self._discarding = False

            # part of a frame
            elif not self._discarding:
                self._buffer.append(byte)

                # no room is left for the delimiter
                if len(self._buffer) >= MAX_FRAME_BYTES:
                    self._buffer.clear()
                    self._discarding = True
        return frames


#
# host to device
#


class StopTarget(Enum):
    """
    What a `Stop` halts.
    """

    MOTOR = "M"
    LASER = "L"
    ALL = "A"


class HostMessage(ABC):
    """
    A message sent to the device.
    """

    @abstractmethod
    def body(self) -> bytes:
        """
        The packed message body, without CRC or framing.
        """

    def frame(self) -> bytes:
        """
        The complete frame to write to the serial port.
        """
        return encode_frame(self.body())


@dataclass(frozen=True, kw_only=True)
class Hello(HostMessage):
    """
    `HEL`: establish a session.
    """

    session_id: int
    version: int = VERSION

    @override
    def body(self) -> bytes:
        return struct.pack("<BHI", 0x01, self.version, self.session_id)


@dataclass(frozen=True, kw_only=True)
class Ping(HostMessage):
    """
    `PIN`: ask for a `Pong`.
    """

    token: int  # repeated in the reply, to match the two up

    @override
    def body(self) -> bytes:
        return struct.pack("<BI", 0x02, self.token)


@dataclass(frozen=True, kw_only=True)
class StatusQuery(HostMessage):
    """
    `STA`: ask for an `Info`.
    """

    token: int

    @override
    def body(self) -> bytes:
        return struct.pack("<BI", 0x03, self.token)


@dataclass(frozen=True, kw_only=True)
class Fire(HostMessage):
    """
    `FIR`: fire the laser.
    """

    cmd_id: int
    duration_ms: int

    @override
    def body(self) -> bytes:
        return struct.pack("<BII", 0x10, self.cmd_id, self.duration_ms)


@dataclass(frozen=True, kw_only=True)
class Move(HostMessage):
    """
    `MOV`: move a fixed number of steps.
    """

    cmd_id: int
    steps: int
    interval_us: int
    xdir: XDirection
    ydir: YDirection

    @override
    def body(self) -> bytes:
        return struct.pack(
            "<BIIIcc",
            0x11,
            self.cmd_id,
            self.steps,
            self.interval_us,
            self.xdir.value.encode("ascii"),
            self.ydir.value.encode("ascii"),
        )


@dataclass(frozen=True, kw_only=True)
class Jog(HostMessage):
    """
    `JOG`: move until stopped.
    """

    cmd_id: int
    interval_us: int
    xdir: XDirection
    ydir: YDirection

    @override
    def body(self) -> bytes:
        return struct.pack(
            "<BIIcc",
            0x12,
            self.cmd_id,
            self.interval_us,
            self.xdir.value.encode("ascii"),
            self.ydir.value.encode("ascii"),
        )


@dataclass(frozen=True, kw_only=True)
class Stop(HostMessage):
    """
    `STP`: halt the motor, the laser, or both.
    """

    cmd_id: int
    target: StopTarget

    @override
    def body(self) -> bytes:
        return struct.pack("<BIc", 0x13, self.cmd_id, self.target.value.encode("ascii"))


#
# device to host
#


class NakReason(Enum):
    """
    Why the device refused a command.
    """

    BUSY = 1  # the motor or laser is in use
    RANGE = 2  # a number is outside of its limits
    ARG = 3  # an argument is invalid, or the protocol version differs
    STATE = 4  # not allowed right now, e.g. there is no session
    SEQ = 5  # the command id is lower than the last one
    DUP = 6  # the command id equals the last one
    LIMIT = 7  # the stage is already at the limit it would move towards


class ErrorReason(Enum):
    """
    A frame-level problem seen by the device.
    """

    FRAME = 1  # bad COBS or CRC
    SIZE = 2  # wrong length
    TYPE = 3  # unknown type byte
    OVERFLOW = 4  # the device had to drop frames of its own


@dataclass(frozen=True, kw_only=True)
class DeviceMessage:
    """
    A message received from the device. Used directly for types this module does
    not know, which must be skipped but still count towards the sequence.

    Each subclass has its type byte as `KIND`, and a `parse` class method that
    unpacks the fields after the common header.
    """

    seq: int
    """
    Sequence number. Increases by one for every frame the device queues.
    """

    ts: int
    """
    Device time in milliseconds at which the frame was queued.
    """


@dataclass(frozen=True, kw_only=True)
class Snapshot:
    """
    State of the whole device at one moment.
    """

    motor: MotorState
    laser: LaserState
    limits: StageLimit
    position: tuple[int, int]

    @classmethod
    def parse(cls, payload: bytes) -> Self:
        """
        Unpack a snapshot that fills all of `payload`.
        """
        motor, laser, limits, x, y = struct.unpack("<ccBii", payload)
        return cls(
            motor=MotorState(motor.decode("ascii")),
            laser=LaserState(laser.decode("ascii")),
            limits=StageLimit(limits),
            position=(x, y),
        )


@dataclass(frozen=True, kw_only=True)
class Ready(DeviceMessage):
    """
    `RDY`: the device booted (`session_id` is 0) or accepted a `Hello`.
    """

    KIND: ClassVar[int] = 0x81

    version: int
    session_id: int
    boot_id: int
    snapshot: Snapshot

    @classmethod
    def parse(cls, seq: int, ts: int, payload: bytes) -> Self:
        version, session_id, boot_id = struct.unpack("<HII", payload[:10])
        return cls(
            seq=seq,
            ts=ts,
            version=version,
            session_id=session_id,
            boot_id=boot_id,
            snapshot=Snapshot.parse(payload[10:]),
        )


@dataclass(frozen=True, kw_only=True)
class Pong(DeviceMessage):
    """
    `PON`: reply to a `Ping`.
    """

    KIND: ClassVar[int] = 0x82

    token: int

    @classmethod
    def parse(cls, seq: int, ts: int, payload: bytes) -> Self:
        (token,) = struct.unpack("<I", payload)
        return cls(seq=seq, ts=ts, token=token)


@dataclass(frozen=True, kw_only=True)
class Info(DeviceMessage):
    """
    `INF`: reply to a `StatusQuery`.
    """

    KIND: ClassVar[int] = 0x83

    token: int
    snapshot: Snapshot

    @classmethod
    def parse(cls, seq: int, ts: int, payload: bytes) -> Self:
        (token,) = struct.unpack("<I", payload[:4])
        return cls(seq=seq, ts=ts, token=token, snapshot=Snapshot.parse(payload[4:]))


@dataclass(frozen=True, kw_only=True)
class Telemetry(DeviceMessage):
    """
    `POS`: periodic state report.
    """

    KIND: ClassVar[int] = 0x84

    snapshot: Snapshot

    @classmethod
    def parse(cls, seq: int, ts: int, payload: bytes) -> Self:
        return cls(seq=seq, ts=ts, snapshot=Snapshot.parse(payload))


@dataclass(frozen=True, kw_only=True)
class Ack(DeviceMessage):
    """
    `ACK`: a command was accepted and has begun.
    """

    KIND: ClassVar[int] = 0x90

    cmd_id: int

    @classmethod
    def parse(cls, seq: int, ts: int, payload: bytes) -> Self:
        (cmd_id,) = struct.unpack("<I", payload)
        return cls(seq=seq, ts=ts, cmd_id=cmd_id)


@dataclass(frozen=True, kw_only=True)
class Nak(DeviceMessage):
    """
    `NAK`: a command was refused.
    """

    KIND: ClassVar[int] = 0x91

    cmd_id: int
    reason: NakReason

    @classmethod
    def parse(cls, seq: int, ts: int, payload: bytes) -> Self:
        cmd_id, reason = struct.unpack("<IB", payload)
        return cls(seq=seq, ts=ts, cmd_id=cmd_id, reason=NakReason(reason))


@dataclass(frozen=True, kw_only=True)
class MoveEnd(DeviceMessage):
    """
    `END_M`: a move or jog finished.
    """

    KIND: ClassVar[int] = 0x92

    cmd_id: int
    end_reason: MoveEndReason
    t_start: int
    t_end: int
    steps: int
    interval_us: int
    xdir: XDirection
    ydir: YDirection
    limits: StageLimit
    position: tuple[int, int]

    @classmethod
    def parse(cls, seq: int, ts: int, payload: bytes) -> Self:
        (
            cmd_id,
            end_reason,
            t_start,
            t_end,
            steps,
            interval_us,
            xdir,
            ydir,
            limits,
            x,
            y,
        ) = struct.unpack("<IBIIIIccBii", payload)
        return cls(
            seq=seq,
            ts=ts,
            cmd_id=cmd_id,
            end_reason=MoveEndReason(end_reason),
            t_start=t_start,
            t_end=t_end,
            steps=steps,
            interval_us=interval_us,
            xdir=XDirection(xdir.decode("ascii")),
            ydir=YDirection(ydir.decode("ascii")),
            limits=StageLimit(limits),
            position=(x, y),
        )


@dataclass(frozen=True, kw_only=True)
class FireEnd(DeviceMessage):
    """
    `END_L`: a fire finished.
    """

    KIND: ClassVar[int] = 0x93

    cmd_id: int
    completed: bool
    t_start: int
    t_end: int

    @classmethod
    def parse(cls, seq: int, ts: int, payload: bytes) -> Self:
        cmd_id, completed, t_start, t_end = struct.unpack("<IBII", payload)
        return cls(
            seq=seq,
            ts=ts,
            cmd_id=cmd_id,
            completed=completed != 0,
            t_start=t_start,
            t_end=t_end,
        )


@dataclass(frozen=True, kw_only=True)
class DeviceError(DeviceMessage):
    """
    `ERR`: the device received a bad frame or lost one of its own.
    """

    KIND: ClassVar[int] = 0xE0

    reason: ErrorReason
    detail: int  # meaning depends on the reason

    @classmethod
    def parse(cls, seq: int, ts: int, payload: bytes) -> Self:
        reason, detail = struct.unpack("<BI", payload)
        return cls(seq=seq, ts=ts, reason=ErrorReason(reason), detail=detail)


#
# decoding
#


_PARSERS: dict[int, Callable[[int, int, bytes], DeviceMessage]] = {
    cls.KIND: cls.parse
    for cls in (Ready, Pong, Info, Telemetry, Ack, Nak, MoveEnd, FireEnd, DeviceError)
}
"""
Parsers of the fields after the common header, by message type.
"""


def decode_message(frame: bytes) -> DeviceMessage:
    """
    Decode a received frame, given without its delimiter.

    :return:
        The message. This is a plain `DeviceMessage` if its type is unknown.

    :raises FrameError:
        If the frame is damaged, or its fields do not match its type.
    """
    body = decode_frame(frame)
    if len(body) < _HEADER.size:
        raise FrameError("body too short")

    # every message starts the same way, and the type decides how it goes on
    kind, seq, ts = _HEADER.unpack_from(body)
    parser = _PARSERS.get(kind)
    if parser is None:
        return DeviceMessage(seq=seq, ts=ts)

    # covers a wrong size as well as an unknown enum value
    try:
        return parser(seq, ts, body[_HEADER.size :])
    except (struct.error, ValueError) as e:
        raise FrameError(f"malformed message of type {kind:#04x}: {e}") from e
