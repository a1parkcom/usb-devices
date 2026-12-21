"""Pilot MSB commands used by Sberbank pinpads.

The payload of a command message has the shape::

    [code:1][length:2 little-endian][timer:3][0x00][payload:length]

``timer`` is a free-running 3-byte counter (centiseconds); the pinpad echoes
it back in its answer.  Operation payloads are TLV encoded.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from .frame import Message

TYPE_COMMAND = 0x00

CMD_CONNECT = 0x50
CMD_OPERATION = 0x6D
CMD_ABORT = 0x5B

TAG_AMOUNT = 0x5F34
TAG_OPERATION = 0x5F07
TAG_FLAGS = 0x5F3B
TAG_NONCE = 0x5F0A

OP_PAYMENT = 0x01
OP_WAIT_CARD = 0x1D

DEFAULT_FLAGS = bytes.fromhex('00 04 00 00')
# Observed on the working terminal.  The pinpad does not seem to validate it,
# but it is kept configurable in case it has to be random per transaction.
DEFAULT_NONCE = bytes.fromhex('e7 6b ce 00')

OPERATION_PREFIX = bytes.fromhex('fa fa ff ff')


def current_timer() -> bytes:
    """Return the 3-byte timer value for the current moment."""
    return (int(time.monotonic() * 100) & 0xFFFFFF).to_bytes(3, 'little')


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
            nonce: bytes = DEFAULT_NONCE) -> Message:
    """Payment for ``amount`` kopecks (``sb_pilot 1 <amount>``)."""
    if amount <= 0:
        raise ValueError('amount must be positive')
    payload = OPERATION_PREFIX
    payload += tlv(TAG_AMOUNT, amount.to_bytes(4, 'little'))
    payload += tlv(TAG_OPERATION, bytes([OP_PAYMENT]))
    payload += tlv(TAG_FLAGS, DEFAULT_FLAGS)
    payload += tlv(TAG_NONCE, nonce)
    return _command(CMD_OPERATION, payload, timer if timer is not None else current_timer())


def wait_card(amount: int = 0, timer: bytes | None = None) -> Message:
    """Wait for a card (``sb_pilot 53 <amount>``)."""
    payload = OPERATION_PREFIX
    payload += tlv(TAG_AMOUNT, amount.to_bytes(4, 'little'))
    payload += tlv(TAG_OPERATION, bytes([OP_WAIT_CARD]))
    payload += tlv(TAG_FLAGS, DEFAULT_FLAGS)
    return _command(CMD_OPERATION, payload, timer if timer is not None else current_timer())


def abort(timeout_ms: int = 2000) -> Message:
    """Abort the current operation (sent while ``POLLING.OFF`` exists)."""
    return _command(CMD_ABORT, timeout_ms.to_bytes(4, 'little'), b'\x00\x00\x00')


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
