"""MSB frame codec for Sberbank Pilot pinpads (``NewProtocol=1``).

Wire format: ``02 23 <base64> 03``.  The decoded body is
``[type:1][length:1][data:length][crc16:2 LE]`` with CRC-16/CCITT-FALSE.

Messages larger than one frame are split into blocks: a non-final block has
type ``index | BLOCK_FLAG``, the final block type ``index``.  Each block is
acknowledged separately; a corrupt frame is rejected with NAK and
retransmitted by the sender.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass

#: Start of frame.
STX = 0x02
#: Frame type marker that follows STX.
MARK = 0x23
#: End of frame.
ETX = 0x03
#: Acknowledgement of the final block.
ACK = 0x04
#: Acknowledgement of an even non-final block.
ACK_BLOCK = 0x06
#: Acknowledgement of an odd non-final block.
BEL = 0x07
#: Negative acknowledgement: resend the last block.
NAK = 0x15
#: Bit set in the type byte of every non-final block.
BLOCK_FLAG = 0x80
#: CRC-16/CCITT-FALSE polynomial.
CRC_POLY = 0x1021
#: CRC-16/CCITT-FALSE initial value.
CRC_INIT = 0xFFFF
#: Top bit tested while shifting the CRC.
CRC_HIGH_BIT = 0x8000
#: Mask of a 16-bit value.
WORD_MASK = 0xFFFF
#: Mask of a 32-bit value.
DWORD_MASK = 0xFFFFFFFF
#: High bit set in the message id of a protocol Response.
HIGH_BIT = 0x80000000
#: Zero byte used for padding and empty fields.
NUL = 0x00
#: Terminator of a text field inside a payload.
TEXT_TERMINATOR = b'\x00'
#: Marker preceding a BER-TLV answer body.
TLV_PREFIX = b'\xff\xfe'
#: Shortest valid wire frame: STX, MARK, one payload byte and ETX.
FRAME_MIN_LENGTH = 5
#: Shortest decoded body: type, length and two CRC bytes.
BODY_MIN_LENGTH = 4

#: All block acknowledgement bytes.
BLOCK_ACKS = frozenset({ACK, ACK_BLOCK, BEL})
#: Maximum number of retransmissions of one block after a NAK.
MAX_BLOCK_RETRIES = 3
#: Maximum payload length of one frame.
MAX_DATA_LENGTH = 0xFF
#: Payload size of one frame block when a message is split into blocks.
MAX_BLOCK_SIZE = 180


class FrameError(Exception):
    """Base error for MSB frame encoding and decoding."""


class FrameFormatError(FrameError):
    """The byte stream is not a valid MSB frame."""


class FrameCrcError(FrameError):
    """The frame CRC does not match its payload."""


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no final xor)."""
    crc = CRC_INIT
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & CRC_HIGH_BIT:
                crc = ((crc << 1) ^ CRC_POLY) & WORD_MASK
            else:
                crc = (crc << 1) & WORD_MASK
    return crc


@dataclass(frozen=True)
class Message:
    """A decoded MSB message."""

    type: int
    data: bytes

    def __str__(self) -> str:
        return f'Message(type=0x{self.type:02x}, data={self.data.hex(" ")})'


def encode(message: Message) -> bytes:
    """Encode a message into an MSB frame."""
    if not 0 <= message.type <= MAX_DATA_LENGTH:
        raise FrameFormatError(f'message type out of range: {message.type}')
    if len(message.data) > MAX_DATA_LENGTH:
        raise FrameFormatError(
            f'data is too long for one frame: {len(message.data)} bytes'
        )
    body = bytes([message.type, len(message.data)]) + message.data
    body += crc16(body).to_bytes(2, 'little')
    return bytes([STX, MARK]) + base64.b64encode(body) + bytes([ETX])


def decode(raw: bytes) -> Message:
    """Decode a complete MSB frame."""
    if (len(raw) < FRAME_MIN_LENGTH or raw[0] != STX or raw[1] != MARK
            or raw[-1] != ETX):
        raise FrameFormatError(f'not an MSB frame: {raw.hex(" ")}')
    payload = raw[2:-1]
    try:
        body = base64.b64decode(payload + b'=' * (-len(payload) % 4))
    except (binascii.Error, ValueError) as exc:
        raise FrameFormatError('invalid base64 payload') from exc
    if len(body) < BODY_MIN_LENGTH:
        raise FrameFormatError(f'payload is too short: {body.hex(" ")}')
    length = body[1]
    if len(body) != length + BODY_MIN_LENGTH:
        raise FrameFormatError(
            f'unexpected payload length: {len(body)} bytes, '
            f'length field says {length}'
        )
    expected = int.from_bytes(body[2 + length:], 'little')
    actual = crc16(body[:2 + length])
    if actual != expected:
        raise FrameCrcError(
            f'CRC mismatch: expected 0x{expected:04x}, got 0x{actual:04x}'
        )
    return Message(body[0], body[2:2 + length])


def is_final_block(type_byte: int) -> bool:
    """True when the frame type byte ends a logical message."""
    return not type_byte & BLOCK_FLAG


def block_ack(type_byte: int) -> int:
    """Acknowledgement byte for a frame block."""
    if is_final_block(type_byte):
        return ACK
    return BEL if type_byte & 1 else ACK_BLOCK


def split_blocks(data: bytes,
                 block_size: int = MAX_BLOCK_SIZE) -> list[tuple[int, bytes]]:
    """Split a payload into ``(frame type, chunk)`` blocks.

    Non-final blocks carry type ``index | BLOCK_FLAG``, the final block type
    ``index`` (a single block therefore has type ``0``).
    """
    if block_size <= 0:
        raise ValueError('block_size must be positive')
    if not data:
        return [(0, b'')]
    chunks = [data[i:i + block_size] for i in range(0, len(data), block_size)]
    blocks = []
    for index, chunk in enumerate(chunks):
        final = index == len(chunks) - 1
        blocks.append((index if final else index | BLOCK_FLAG, chunk))
    return blocks


class FrameReader:
    """Split a byte stream into MSB frames, skipping acknowledgement bytes."""

    def __init__(self, max_buffer: int = 4096):
        self._buffer = bytearray()
        self._max_buffer = max_buffer

    def feed(self, chunk: bytes) -> list[Message]:
        return [message for _, message in self.feed_frames(chunk)]

    def feed_frames(self, chunk: bytes) -> list[tuple[bytes, Message]]:
        """Like :meth:`feed` but keeps the raw wire bytes of every frame."""
        frames, _ = self.feed_frames_detailed(chunk)
        return frames

    def feed_frames_detailed(
            self, chunk: bytes) -> tuple[list[tuple[bytes, Message]],
                                         list[bytes]]:
        """Return ``(good_frames, corrupt_frames)`` for the caller to NAK."""
        self._buffer.extend(chunk)
        frames: list[tuple[bytes, Message]] = []
        corrupt: list[bytes] = []
        while True:
            start = self._buffer.find(bytes([STX]))
            if start < 0:
                self._buffer.clear()
                break
            del self._buffer[:start]
            if len(self._buffer) < 2:
                break
            if self._buffer[1] != MARK:
                del self._buffer[0]
                continue
            end = self._buffer.find(bytes([ETX]), 2)
            if end < 0:
                if len(self._buffer) > self._max_buffer:
                    del self._buffer[:2]
                break
            raw = bytes(self._buffer[:end + 1])
            del self._buffer[:end + 1]
            try:
                frames.append((raw, decode(raw)))
            except FrameError:
                corrupt.append(raw)
                continue
        return frames, corrupt
