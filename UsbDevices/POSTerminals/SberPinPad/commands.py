"""Pilot MSB commands used by Sberbank pinpads.

The payload of a command message has the shape::

    [code:1][length:2 little-endian][timer:3][0x00][payload:length]

``timer`` is a free-running 3-byte counter (centiseconds); the pinpad echoes
it back in its answer.  Operation payloads are TLV encoded.
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass

from .frame import Message

TYPE_COMMAND = 0x00

CMD_CONNECT = 0x50
CMD_OPERATION = 0x6D
CMD_ABORT = 0x5B

#: Protocol answer to a pinpad ``MasterCall`` (0xA0) / ``RunScreen`` (0xC0)
#: request (UPOS ``Response``); the message id is echoed with the high bit set.
CMD_RESPONSE = 0x00
CMD_MASTER_CALL = 0xA0
CMD_RUN_SCREEN = 0xC0
#: Unsolicited host notification (``CommsReadNotifyHandler::GetNotify`` in
#: ``sb_pilot``): "socket data is available, read it".  The body itself
#: carries no payload bytes, only the available byte count.
CMD_NOTIFY_READ = 0xA8

TAG_AMOUNT = 0x5F34
TAG_OPERATION = 0x5F07
TAG_FLAGS = 0x5F3B
#: Unique identifier of a financial operation (``sb_pilot`` ``/q=<RequestID>``).
#: ``PilotParamsMsbWriter::Write`` in upnixmn.out stores ``PilotParams+0x8``
#: under this tag as a 4-byte little-endian number, and ``PilotTtkReader``
#: reads it back from the answer.  It is *not* a nonce: the terminal keeps
#: the last 10 RequestIDs and rejects duplicates, so every financial
#: operation must carry a fresh value.
TAG_REQUEST_ID = 0x5F0A
#: Backwards-compatible alias (the tag was misnamed ``TAG_NONCE`` before).
TAG_NONCE = TAG_REQUEST_ID

OP_PAYMENT = 0x01
OP_WAIT_CARD = 0x1D

DEFAULT_FLAGS = bytes.fromhex('00 04 00 00')

#: ``0x00000000`` means "generate automatically" and ``0xFFFFFFFF`` is
#: reserved in the sb_pilot documentation; neither may be sent explicitly.
REQUEST_ID_AUTO = 0x00000000
REQUEST_ID_RESERVED = 0xFFFFFFFF
REQUEST_ID_MIN = 0x00000001
REQUEST_ID_MAX = 0xFFFFFFFE

_HEX_DIGITS = frozenset('0123456789abcdefABCDEF')

OPERATION_PREFIX = bytes.fromhex('fa fa ff ff')


def current_timer() -> bytes:
    """Return the 3-byte timer value for the current moment."""
    return (int(time.monotonic() * 100) & 0xFFFFFF).to_bytes(3, 'little')


def generate_request_id() -> int:
    """Return a fresh random RequestID in ``1 .. 0xFFFFFFFE``.

    ``sb_pilot`` generates the value from the current time when ``/q`` is
    not given (``PilotParams::GenerateRequestID``); a random value avoids
    collisions with identifiers issued by other software afterwards.
    """
    return secrets.randbelow(REQUEST_ID_MAX) + 1


def parse_request_id(value: int | str | bytes | bytearray) -> int:
    """Normalise a RequestID given as int, hex string or 4 raw bytes.

    Strings are hexadecimal (``"6717EDC4"``, ``"00000001"``, optionally
    with a ``0x`` prefix) -- this is the format ``sb_pilot`` expects for
    ``/q=`` (``StringToRequestId``) and returns in row 20 of the ``e``
    file.  Bytes are read little-endian, as on the wire.  ``0``,
    ``0xFFFFFFFF`` and anything outside the 32-bit range are rejected.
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


def validate_request_id(value: int | str | bytes | bytearray) -> int:
    """Validate an explicitly supplied RequestID; see :func:`parse_request_id`."""
    return parse_request_id(value)


def format_request_id(value: int | str | bytes | bytearray) -> str:
    """Return the RequestID as the 8-digit hex string used by ``sb_pilot``."""
    return f'{parse_request_id(value):08X}'


def _request_id_bytes(value: int | str | bytes | bytearray | None) -> bytes:
    """Encode a RequestID for tag ``5F0A`` (generated when ``None``)."""
    number = generate_request_id() if value is None else parse_request_id(value)
    return number.to_bytes(4, 'little')


def tlv(tag: int, value: bytes) -> bytes:
    """Encode a BER-TLV tag/value pair (tags above 0xFF are two bytes)."""
    encoded_tag = bytes([tag]) if 0 <= tag <= 0xFF else tag.to_bytes(2, 'big')
    return encoded_tag + bytes([len(value)]) + value


def _command(code: int, payload: bytes, timer: bytes) -> Message:
    body = bytes([code]) + len(payload).to_bytes(2, 'little') + timer + b'\x00' + payload
    return Message(TYPE_COMMAND, body)


def connect(timer: bytes | None = None) -> Message:
    """Handshake / pinpad info request (``sb_pilot 26 1``)."""
    payload = bytes.fromhex('00 00 00 00 00 01 00 00')
    return _command(CMD_CONNECT, payload, timer if timer is not None else current_timer())


def payment(amount: int, timer: bytes | None = None,
            request_id: int | str | bytes | bytearray | None = None,
            *, nonce: bytes | bytearray | None = None) -> Message:
    """Payment for ``amount`` kopecks (``sb_pilot 1 <amount> /q=<RequestID>``).

    ``request_id`` is sent as tag ``5F0A``; a fresh one is generated when
    it is omitted.  ``nonce`` is the old name for the same 4 raw bytes and
    is kept for backwards compatibility.
    """
    if amount <= 0:
        raise ValueError('amount must be positive')
    if nonce is not None:
        if request_id is not None:
            raise ValueError('pass only one of request_id and nonce')
        request_id = nonce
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
    """Abort the current operation (sent while ``POLLING.OFF`` exists)."""
    return _command(CMD_ABORT, timeout_ms.to_bytes(4, 'little'), b'\x00\x00\x00')


def response_message(message_id: int, body: bytes = b'',
                     type_byte: int = CMD_RESPONSE) -> Message:
    """Build a protocol ``Response`` to a ``MasterCall``/``RunScreen`` frame.

    The payload is ``[type][length:2 LE][message_id|0x80000000:4 LE][body]``
    -- exactly what ``tspReturnResultToControllerEx`` sends in ``sb_pilot``
    (it overwrites the answer's first dword with the request's message id
    ORed with ``0x80000000``) and what the UPOS Java sample builds in
    ``createResultMessage``/``createResultMessageRunScreen``.
    """
    if not 0 <= type_byte <= 0xFF:
        raise ValueError(f'type_byte out of range: {type_byte}')
    echoed = (message_id & 0xFFFFFFFF) | 0x80000000
    payload = bytes(body)
    data = (bytes([type_byte]) + len(payload).to_bytes(2, 'little')
            + echoed.to_bytes(4, 'little') + payload)
    return Message(TYPE_COMMAND, data)


#: Alias with the name used by the protocol layers for these answers.
mastercall_response = response_message


def read_notify_message(device: int, count: int) -> Message:
    """Build the unsolicited ``0xA8`` "data available" notification.

    Mirrors ``CommsReadNotifyHandler::GetNotify``: type ``0xA8``, message
    id ``0`` (the zeroed ``LongMessage`` in ``SendNotifications``), body
    ``[Read][device][0][02 00][count:2 LE]``.  A negative count is reported
    as ``0xFFFF`` there; counts above the 16-bit field are clamped.
    """
    if not 0 <= device <= 0xFF:
        raise ValueError(f'device out of range: {device}')
    announced = 0xFFFF if count < 0 else min(count, 0xFFFF)
    body = (bytes([0x02, device, 0x00]) + (2).to_bytes(2, 'little')
            + announced.to_bytes(2, 'little'))
    data = (bytes([CMD_NOTIFY_READ]) + len(body).to_bytes(2, 'little')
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
    text = data[7:].split(b'\x00', 1)[0].decode('ascii', 'replace')
    return PinpadInfo(text=text, timer=data[3:6], data=data)


def screen_text(data: bytes) -> str:
    """Best-effort printable text from a message payload (cp1251 aware)."""
    text = data.decode('cp1251', 'ignore')
    return ''.join(char if char.isprintable() else ' ' for char in text)
