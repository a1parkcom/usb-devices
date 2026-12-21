"""Parsing of Pilot MSB answers.

An answer frame carries ``[type][length:2 LE][timer:3][0x80][content]``.
Short answers hold the status directly; longer ones use either a fixed
format or BER-TLV.  ``MasterCall`` (0xA0) and ``RunScreen`` (0xC0) are
asynchronous requests, not operation results: the host answers them and
keeps waiting.  All multi-byte numbers are little-endian.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .commands import TAG_REQUEST_ID
from .frame import Message, TLV_PREFIX, TEXT_TERMINATOR, WORD_MASK
from .status import describe_code, parse_response_code

#: The pinpad is not connected / did not answer properly.
ERR_WRONG_REPLY = 0x1008
#: Minimum length of a fixed-format answer.
FIXED_MIN_LENGTH = 0x54
#: The host must drive a device for the pinpad and answer with a Response.
MASTER_CALL = 0xA0
#: The host shows a screen form and answers ``Continue``.
RUN_SCREEN = 0xC0
#: Asynchronous request types that must be answered by the host.
NOTIFICATION_TYPES = frozenset({MASTER_CALL, RUN_SCREEN})

#: Flag byte at offset 6 of an answer frame header.
ANSWER_HEADER_FLAG = 0x80
#: Type byte of a short answer carrying a status code.
SHORT_ANSWER_TYPE = 0x0E
#: BER-TLV tag holding the application label with the result code.
TAG_APP_LABEL = 0xA5
#: BER-TLV tag holding the two-character response code.
TAG_RESPONSE_CODE = 0x9B
#: Size of the two-byte result code at the start of a fixed answer.
RESPONSE_CODE_SIZE = 2
#: Size of a RequestID value (DWORD, little-endian).
REQUEST_ID_SIZE = 4
#: Mask applied to a numeric application label.
CODE_MASK = WORD_MASK
#: Terminator of a text field decoded to a string.
TEXT_TERMINATOR_CHAR = '\x00'
#: High-tag-number indicator in a BER-TLV tag.
TAG_HIGH_NUMBER = 0x1F
#: Continuation bit of a multi-byte BER-TLV tag.
TAG_CONTINUATION = 0x80
#: Long-form length indicator in BER-TLV.
LENGTH_LONG = 0x80
#: Mask of the long-form length byte.
LENGTH_MASK = 0x7F

#: Text fields of a fixed answer: ``(name, offset, size)``.
FIXED_TEXT_FIELDS = (
    ('f_06', 2, 7), ('f_0d', 9, 13), ('f_1a', 0x16, 5),
    ('f_1f', 0x2F, 6), ('f_2d', 0x5E, 9), ('f_40', 0x77, 13),
)
#: Fields holding embedded TLV data: ``(name, offset)``.
FIXED_TLV_FIELDS = (('f_89', 0x1B), ('f_5f05', 0x35), ('f_8f', 0x67))
#: Numeric fields of a fixed answer: ``(name, offset, size)``.
FIXED_NUMBER_FIELDS = (
    ('f_38', 0x55, 4), ('f_3c', 0x59, 4), ('f_50', 0xC1, 4),
    ('f_54', 0xC5, 4), ('f_58', 0xC9, 2), ('f_5c', 0xCB, 4),
    ('f_60', 0xCF, 4),
)
#: Single-byte fields of a fixed answer: ``(name, offset)``.
FIXED_BYTE_FIELDS = (('f_2c', 0x5D), ('f_4d', 0xBB), ('f_4e', 0xC0))
#: TLV tags embedded at fixed offsets: ``(tag, offset, size)``.
FIXED_EMBEDDED_TLVS = (
    (0x5F36, 0x87, 20), (0x5F39, 0x9B, 32),
    (0x5F0E, 0xD3, 20), (0x5F32, 0xF3, 0x6B),
)


@dataclass
class MsbResponse:
    """A parsed pinpad answer.

    ``complete`` is false for a TLV message without a result code and for
    asynchronous ``MasterCall``/``RunScreen`` requests
    (``kind == 'notification'``).
    """

    code: int
    kind: str = 'fixed'  # 'short', 'fixed', 'tagged' or 'notification'
    complete: bool = True
    fields: dict[str, object] = field(default_factory=dict)
    tlvs: dict[int, bytes] = field(default_factory=dict)
    #: RequestID echoed by the pinpad (tag ``5F0A``), if present.
    request_id: int | None = None
    #: Message id from the frame header, echoed in the Response.
    msg_id: int | None = None

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def request_id_hex(self) -> str | None:
        """RequestID as an 8-digit hex string."""
        return None if self.request_id is None else f'{self.request_id:08X}'

    @property
    def message(self) -> str:
        return describe_code(self.code)


def parse_response(message: Message) -> MsbResponse:
    """Parse an answer message; raise :class:`ValueError` if too short."""
    data = message.data
    if len(data) < 7:
        raise ValueError(f'answer is too short: {data.hex(" ")}')
    type_byte = data[0]
    length = int.from_bytes(data[1:3], 'little')
    content = data[7:7 + length]
    if len(content) != length:
        raise ValueError(
            f'truncated answer: {len(content)} of {length} content bytes'
        )

    if type_byte in NOTIFICATION_TYPES:
        msg_id = int.from_bytes(data[3:7], 'little')
        return MsbResponse(
            type_byte, 'notification', complete=False, msg_id=msg_id,
            fields=_notification_fields(content, msg_id),
        )

    if length == RESPONSE_CODE_SIZE and type_byte == SHORT_ANSWER_TYPE:
        code = int.from_bytes(content[:RESPONSE_CODE_SIZE], 'little')
        if code:
            return MsbResponse(code, 'short')
    elif type_byte:
        return MsbResponse(type_byte, 'short')
    elif length == 6:
        return MsbResponse(int.from_bytes(content[4:6], 'little'), 'short')

    if len(content) <= RESPONSE_CODE_SIZE:
        return MsbResponse(ERR_WRONG_REPLY, 'fixed')
    if content[:2] == TLV_PREFIX:
        return _parse_tagged(content[2:])
    return _parse_fixed(content)


def _notification_fields(content: bytes, msg_id: int) -> dict[str, object]:
    """Fields of a MasterCall request content.

    Layout: ``[instruction][device][echo][sub-length:2 LE][payload]``.
    """
    fields: dict[str, object] = {'content': content, 'msg_id': msg_id}
    if len(content) >= 1:
        fields['instruction'] = content[0]
    if len(content) >= 2:
        fields['device'] = content[1]
    if len(content) >= 3:
        fields['echo'] = content[2]
    if len(content) >= 5:
        sublen = int.from_bytes(content[3:5], 'little')
        fields['sublen'] = sublen
        fields['payload'] = content[5:5 + sublen] if sublen else content[5:]
    else:
        fields['payload'] = b''
    return fields


def _parse_fixed(content: bytes) -> MsbResponse:
    """Fixed-format answer."""
    if len(content) <= FIXED_MIN_LENGTH:
        return MsbResponse(ERR_WRONG_REPLY, 'fixed')

    fields: dict[str, object] = {}
    tlvs: dict[int, bytes] = {}

    def take(offset: int, size: int) -> bytes | None:
        chunk = content[offset:offset + size]
        return chunk if len(chunk) == size else None

    def text(offset: int, size: int) -> str | None:
        chunk = take(offset, size)
        if chunk is None:
            return None
        return chunk.split(TEXT_TERMINATOR, 1)[0].decode('latin-1')

    def number(offset: int, size: int) -> int | None:
        chunk = take(offset, size)
        return None if chunk is None else int.from_bytes(chunk, 'little')

    def rest(offset: int) -> bytes | None:
        if offset >= len(content):
            return None
        chunk = content[offset:]
        end = chunk.find(TEXT_TERMINATOR)
        return chunk if end < 0 else chunk[:end]

    for name, offset, size in FIXED_TEXT_FIELDS:
        value = text(offset, size)
        if value is not None:
            fields[name] = value
    for name, offset in FIXED_TLV_FIELDS:
        value = rest(offset)
        if value is not None:
            tlvs[int(name[2:], 16)] = value
    for name, offset, size in FIXED_NUMBER_FIELDS:
        value = number(offset, size)
        if value is not None:
            fields[name] = value
    for name, offset in FIXED_BYTE_FIELDS:
        chunk = take(offset, 1)
        if chunk is not None:
            fields[name] = chunk[0]
    for tag, offset, size in FIXED_EMBEDDED_TLVS:
        chunk = take(offset, size)
        if chunk is not None:
            tlvs[tag] = chunk

    return MsbResponse(
        int.from_bytes(content[:RESPONSE_CODE_SIZE], 'little'), 'fixed',
        fields=fields, tlvs=tlvs,
    )


def _parse_tagged(tlv_data: bytes) -> MsbResponse:
    """TLV answer."""
    items = parse_tlv(tlv_data)
    if not items:
        return MsbResponse(ERR_WRONG_REPLY, 'tagged')

    code = 0
    code_taken = False
    request_id: int | None = None
    for tag, value in items:
        if tag == TAG_REQUEST_ID and request_id is None and len(value) >= REQUEST_ID_SIZE:
            request_id = int.from_bytes(value[:REQUEST_ID_SIZE], 'little')
        elif tag == TAG_APP_LABEL and not code_taken:
            # Application label takes precedence over a later response code.
            text = value.decode('latin-1').split(TEXT_TERMINATOR_CHAR, 1)[0].strip()
            code = (int(text) & CODE_MASK) if text.isdigit() else 0
            code_taken = True
        elif tag == TAG_RESPONSE_CODE and not code_taken and len(value) > 1:
            code = parse_response_code(value)
            code_taken = True

    return MsbResponse(code, 'tagged', complete=code_taken,
                       tlvs=dict(items), request_id=request_id)


def parse_tlv(data: bytes) -> list[tuple[int, bytes]]:
    """Return the top level ``(tag, value)`` pairs of a BER-TLV buffer."""
    items: list[tuple[int, bytes]] = []
    index = 0
    while index < len(data):
        tag, index = _read_tag(data, index)
        if tag is None:
            break
        length, index = _read_length(data, index)
        if length is None or index + length > len(data):
            break
        items.append((tag, data[index:index + length]))
        index += length
    return items


def _read_tag(data: bytes, index: int) -> tuple[int | None, int]:
    if index >= len(data):
        return None, index
    tag = data[index]
    index += 1
    if tag & TAG_HIGH_NUMBER == TAG_HIGH_NUMBER:
        while index < len(data):
            byte = data[index]
            tag = (tag << 8) | byte
            index += 1
            if not byte & TAG_CONTINUATION:
                break
        else:
            return None, index
    return tag, index


def _read_length(data: bytes, index: int) -> tuple[int | None, int]:
    if index >= len(data):
        return None, index
    first = data[index]
    index += 1
    if first < LENGTH_LONG:
        return first, index
    count = first & LENGTH_MASK
    if count == 0 or index + count > len(data):
        return None, index
    return int.from_bytes(data[index:index + count], 'big'), index + count
