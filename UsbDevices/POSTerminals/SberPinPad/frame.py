"""MSB frame codec for Sberbank Pilot pinpads (``NewProtocol=1``).

Wire format::

    0x02 0x23 <base64> 0x03

The base64 payload decodes to::

    [type:1][length:1][data:length][crc16:2 little-endian]

``crc16`` is CRC-16/CCITT-FALSE (poly ``0x1021``, init ``0xFFFF``, no final
xor) calculated over ``type + length + data``.  Every request is acknowledged
by the pinpad with a single ``0x04`` byte and every response is acknowledged
by the host with the same byte.

Logical messages longer than one frame are split into blocks
(``tspSendNewMessage``/``tspRecvNewMessage`` in ``upnixmn.out`` and the
UPOS Java sample): block ``i`` carries type ``i | 0x80`` except the final
block, which carries type ``i``.  Each block is acknowledged separately --
``0x04`` (EOT) for the final block, ``0x07`` (BEL) for odd non-final blocks
and ``0x06`` (ACK) for even non-final blocks.  A corrupt frame is rejected
with ``0x15`` (NAK) and must be resent by the sender.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass

STX = 0x02
MARK = 0x23
ETX = 0x03
#: Acknowledgement of the final block (EOT).
ACK = 0x04
#: Acknowledgement of an even non-final block.
ACK_BLOCK = 0x06
#: Acknowledgement of an odd non-final block (BEL).
BEL = 0x07
#: Negative acknowledgement (NAK): resend the last block.
NAK = 0x15

#: All block acknowledgement bytes.
BLOCK_ACKS = frozenset({ACK, ACK_BLOCK, BEL})
#: Maximum number of retransmissions of one block after a NAK.
MAX_BLOCK_RETRIES = 3

MAX_DATA_LENGTH = 0xFF

#: Payload size of one frame block when a logical message is split into
#: blocks (``maxFrameLen`` of the UPOS Java sample; ``sb_pilot`` allows up
#: to 255, so 180 stays safely below every limit).
MAX_BLOCK_SIZE = 180


class FrameError(Exception):
    """Base error for MSB frame encoding and decoding."""


class FrameFormatError(FrameError):
    """The byte stream is not a valid MSB frame."""


class FrameCrcError(FrameError):
    """The frame CRC does not match its payload."""


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no final xor)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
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
    if not 0 <= message.type <= 0xFF:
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
    if len(raw) < 5 or raw[0] != STX or raw[1] != MARK or raw[-1] != ETX:
        raise FrameFormatError(f'not an MSB frame: {raw.hex(" ")}')
    payload = raw[2:-1]
    try:
        body = base64.b64decode(payload + b'=' * (-len(payload) % 4))
    except (binascii.Error, ValueError) as exc:
        raise FrameFormatError('invalid base64 payload') from exc
    if len(body) < 4:
        raise FrameFormatError(f'payload is too short: {body.hex(" ")}')
    length = body[1]
    if len(body) != length + 4:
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
    """True when a frame type byte ends a multi-block logical message."""
    return not type_byte & 0x80


def block_ack(type_byte: int) -> int:
    """Acknowledgement byte expected for a frame block (UPOS sample)."""
    if is_final_block(type_byte):
        return ACK
    return BEL if type_byte & 1 else ACK_BLOCK


def split_blocks(data: bytes,
                 block_size: int = MAX_BLOCK_SIZE) -> list[tuple[int, bytes]]:
    """Split a logical message payload into ``(frame type, chunk)`` blocks.

    Non-final blocks carry type ``index | 0x80``, the final block type
    ``index`` (a single block therefore has type ``0``, as before).
    """
    if block_size <= 0:
        raise ValueError('block_size must be positive')
    if not data:
        return [(0, b'')]
    chunks = [data[i:i + block_size] for i in range(0, len(data), block_size)]
    blocks = []
    for index, chunk in enumerate(chunks):
        final = index == len(chunks) - 1
        blocks.append((index if final else index | 0x80, chunk))
    return blocks


class FrameReader:
    """Splits an arbitrary byte stream into complete MSB messages.

    Acknowledges (``0x04``) and other bytes between frames are skipped.
    Frames with a bad CRC or format are dropped.
    """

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
        """Split a chunk into good frames and corrupt ones.

        The transport layer needs to know about corrupt frames so it can
        send a NAK and ask the pinpad to resend them; silently dropping
        them leaves the pinpad waiting forever for a response.
        """
        self._buffer.extend(chunk)
        frames: list[tuple[bytes, Message]] = []
        corrupt: list[bytes] = []
        while True:
            start = self._buffer.find(b'\x02')
            if start < 0:
                self._buffer.clear()
                break
            del self._buffer[:start]
            if len(self._buffer) < 2:
                break
            if self._buffer[1] != MARK:
                del self._buffer[0]
                continue
            end = self._buffer.find(b'\x03', 2)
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
