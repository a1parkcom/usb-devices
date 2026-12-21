"""Pilot MSB commands used by Sberbank pinpads.

A command payload is ``[code:1][length:2 LE][timer:3][0x00][payload]``;
``timer`` is echoed back by the pinpad.  Operation payloads are BER-TLV.
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass

from .frame import (
    DWORD_MASK,
    HIGH_BIT,
    MAX_DATA_LENGTH,
    Message,
    NUL,
    TEXT_TERMINATOR,
    WORD_MASK,
)

#: Frame type byte of all command messages.
TYPE_COMMAND = 0x00

#: Handshake / pinpad info request (``sb_pilot 26 1``).
CMD_CONNECT = 0x50
#: Financial operation request.
CMD_OPERATION = 0x6D
#: Abort the current operation.
CMD_ABORT = 0x5B
#: Protocol Response to a MasterCall/RunScreen request.
CMD_RESPONSE = 0x00
#: Unsolicited notification that socket data is available.
CMD_NOTIFY_READ = 0xA8

#: BER-TLV tag of the operation amount (DWORD, kopecks).
TAG_AMOUNT = 0x5F34
#: BER-TLV tag of the operation code.
TAG_OPERATION = 0x5F07
#: BER-TLV tag of the operation flags.
TAG_FLAGS = 0x5F3B
#: Unique financial-operation identifier (``sb_pilot`` ``/q=<RequestID>``).
#: The pinpad keeps the last 10 identifiers and rejects duplicates, so a
#: fresh value is required for every operation.
TAG_REQUEST_ID = 0x5F0A

#: Operation code of a payment.
OP_PAYMENT = 0x01
#: Operation code of "wait for a card".
OP_WAIT_CARD = 0x1D

#: Default operation flags.
DEFAULT_FLAGS = bytes.fromhex('00 04 00 00')

#: Value meaning automatic RequestID generation.
REQUEST_ID_AUTO = 0x00000000
#: Reserved RequestID that cannot be sent explicitly.
REQUEST_ID_RESERVED = 0xFFFFFFFF
#: Smallest usable RequestID.
REQUEST_ID_MIN = 0x00000001
#: Largest usable RequestID.
REQUEST_ID_MAX = 0xFFFFFFFE

#: Length of the command header field holding the payload size.
LENGTH_FIELD_SIZE = 2
#: Length of the timer field in the command header.
TIMER_SIZE = 3
#: Zero byte after the timer in the command header.
HEADER_TERMINATOR = NUL
#: Payload of the connect command.
CONNECT_PAYLOAD = bytes.fromhex('00 00 00 00 00 01 00 00')
#: Zero timer used by the abort command.
ZERO_TIMER = b'\x00\x00\x00'
#: Mask applied to a message id before echoing it in a Response.
MSG_ID_MASK = DWORD_MASK
#: High bit marking an echoed message id as a Response.
RESPONSE_FLAG = HIGH_BIT
#: "Read" instruction byte in the body of a notification.
NOTIFY_READ_INSTR = 0x02
#: Sub-length of a notification body (the announced byte count).
NOTIFY_BODY_SUBLEN = 2
#: Announced byte count reported when the real count is negative.
NOTIFY_COUNT_INVALID = 0xFFFF

_HEX_DIGITS = frozenset('0123456789abcdefABCDEF')

#: Prefix preceding the operation TLVs.
OPERATION_PREFIX = bytes.fromhex('fa fa ff ff')


def current_timer() -> bytes:
    """Return the timer value for the current moment."""
    return (int(time.monotonic() * 100) & WORD_MASK).to_bytes(TIMER_SIZE, 'little')


def generate_request_id() -> int:
    """Return a fresh random RequestID in ``1 .. 0xFFFFFFFE``."""
    return secrets.randbelow(REQUEST_ID_MAX) + 1


def parse_request_id(value: int | str | bytes | bytearray) -> int:
    """Normalise a RequestID given as int, hex string or 4 raw bytes.

    Bytes are read little-endian, as on the wire.  ``0``, ``0xFFFFFFFF`` and
    anything outside the 32-bit range are rejected.
    """
    if isinstance(value, bool):
        raise ValueError(f'invalid RequestID: {value!r}')
    if isinstance(value, int):
        number = value
    elif isinstance(value, (bytes, bytearray)):
        if len(value) != 4:
            raise ValueError(f'RequestID bytes must be 4 bytes long: {value!r}')
        number = int.from_bytes(bytes(value), 'little')
    elif isinstance(value, str):
        text = value.strip()
        if text[:2].lower() == '0x':
            text = text[2:]
        if not text or len(text) > 8 or not set(text) <= _HEX_DIGITS:
            raise ValueError(f'RequestID must be a hex string of up to 8 digits: {value!r}')
        number = int(text, 16)
    else:
        raise ValueError(f'invalid RequestID: {value!r}')
    if number == REQUEST_ID_AUTO:
        raise ValueError('RequestID 0x00000000 is reserved (automatic generation)')
    if number == REQUEST_ID_RESERVED:
        raise ValueError('RequestID 0xFFFFFFFF is reserved')
    if not REQUEST_ID_MIN <= number <= REQUEST_ID_MAX:
        raise ValueError(f'RequestID out of range 1..0xFFFFFFFE: {value!r}')
    return number


def format_request_id(value: int | str | bytes | bytearray) -> str:
    """Return the RequestID as an 8-digit uppercase hex string."""
    return f'{parse_request_id(value):08X}'


def _request_id_bytes(value: int | str | bytes | bytearray | None) -> bytes:
    """Encode a RequestID for tag ``5F0A`` (generated when ``None``)."""
    number = generate_request_id() if value is None else parse_request_id(value)
    return number.to_bytes(4, 'little')


def tlv(tag: int, value: bytes) -> bytes:
    """Encode a BER-TLV tag/value pair (tags above 0xFF are two bytes)."""
    encoded_tag = bytes([tag]) if NUL <= tag <= MAX_DATA_LENGTH else tag.to_bytes(2, 'big')
    return encoded_tag + bytes([len(value)]) + value


def _command(code: int, payload: bytes, timer: bytes) -> Message:
    body = (bytes([code]) + len(payload).to_bytes(LENGTH_FIELD_SIZE, 'little')
            + timer + bytes([HEADER_TERMINATOR]) + payload)
    return Message(TYPE_COMMAND, body)


def connect(timer: bytes | None = None) -> Message:
    """Handshake / pinpad info request (``sb_pilot 26 1``)."""
    return _command(CMD_CONNECT, CONNECT_PAYLOAD,
                    timer if timer is not None else current_timer())


def payment(amount: int, timer: bytes | None = None,
            request_id: int | str | bytes | bytearray | None = None) -> Message:
    """Payment for ``amount`` kopecks (``sb_pilot 1 <amount> /q=<RequestID>``).

    ``request_id`` is sent as tag ``5F0A``; a fresh one is generated when
    it is omitted.
    """
    if amount <= 0:
        raise ValueError('amount must be positive')
    payload = OPERATION_PREFIX
    payload += tlv(TAG_AMOUNT, amount.to_bytes(4, 'little'))
    payload += tlv(TAG_OPERATION, bytes([OP_PAYMENT]))
    payload += tlv(TAG_FLAGS, DEFAULT_FLAGS)
    payload += tlv(TAG_REQUEST_ID, _request_id_bytes(request_id))
    return _command(CMD_OPERATION, payload, timer if timer is not None else current_timer())


def wait_card(amount: int = 0, timer: bytes | None = None,
              request_id: int | str | bytes | bytearray | None = None) -> Message:
    """Wait for a card (``sb_pilot 53 <amount>``).

    Tag ``5F0A`` is attached only when a RequestID is given explicitly:
    waiting for a card is not a financial operation by itself.
    """
    payload = OPERATION_PREFIX
    payload += tlv(TAG_AMOUNT, amount.to_bytes(4, 'little'))
    payload += tlv(TAG_OPERATION, bytes([OP_WAIT_CARD]))
    payload += tlv(TAG_FLAGS, DEFAULT_FLAGS)
    if request_id is not None:
        payload += tlv(TAG_REQUEST_ID, _request_id_bytes(request_id))
    return _command(CMD_OPERATION, payload, timer if timer is not None else current_timer())


def abort(timeout_ms: int = 2000) -> Message:
    """Abort the current operation."""
    return _command(CMD_ABORT, timeout_ms.to_bytes(4, 'little'), ZERO_TIMER)


def response_message(message_id: int, body: bytes = b'',
                     type_byte: int = CMD_RESPONSE) -> Message:
    """Build a ``Response`` to a MasterCall/RunScreen frame.

    The message id is echoed with the high bit set; a different ``type_byte``
    is used to report an error to the pinpad.
    """
    if not NUL <= type_byte <= MAX_DATA_LENGTH:
        raise ValueError(f'type_byte out of range: {type_byte}')
    echoed = (message_id & MSG_ID_MASK) | RESPONSE_FLAG
    payload = bytes(body)
    data = (bytes([type_byte]) + len(payload).to_bytes(LENGTH_FIELD_SIZE, 'little')
            + echoed.to_bytes(4, 'little') + payload)
    return Message(TYPE_COMMAND, data)


def read_notify_message(device: int, count: int) -> Message:
    """Build the unsolicited ``0xA8`` "data available" notification.

    ``count`` is the number of buffered bytes; negative values are reported
    as ``0xFFFF`` and larger ones are clamped.
    """
    if not NUL <= device <= MAX_DATA_LENGTH:
        raise ValueError(f'device out of range: {device}')
    announced = (NOTIFY_COUNT_INVALID if count < 0
                 else min(count, NOTIFY_COUNT_INVALID))
    body = (bytes([NOTIFY_READ_INSTR, device, NUL])
            + NOTIFY_BODY_SUBLEN.to_bytes(LENGTH_FIELD_SIZE, 'little')
            + announced.to_bytes(LENGTH_FIELD_SIZE, 'little'))
    data = (bytes([CMD_NOTIFY_READ]) + len(body).to_bytes(LENGTH_FIELD_SIZE, 'little')
            + (0).to_bytes(4, 'little') + body)
    return Message(TYPE_COMMAND, data)


@dataclass(frozen=True)
class PinpadInfo:
    """Answer to the handshake: version, serial number, model, ..."""

    text: str
    timer: bytes
    data: bytes


def parse_info(message: Message) -> PinpadInfo:
    """Parse the handshake answer."""
    data = message.data
    if message.type != TYPE_COMMAND or len(data) < 8:
        raise ValueError(f'not a pinpad info message: {message}')
    text = data[7:].split(TEXT_TERMINATOR, 1)[0].decode('ascii', 'replace')
    return PinpadInfo(text=text, timer=data[3:6], data=data)


def screen_text(data: bytes) -> str:
    """Best-effort printable text from a message payload (cp1251 aware)."""
    text = data.decode('cp1251', 'ignore')
    return ''.join(char if char.isprintable() else ' ' for char in text)
