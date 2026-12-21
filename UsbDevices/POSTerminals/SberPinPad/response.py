"""Parsing of Pilot MSB answers.

Reconstructed from the Sberbank ``upnixmn.out`` binary:

* an answer frame has the payload ``[type][length:2 LE][timer:3][0x80][content]``
  (``length`` is the size of ``content``);
* ``RecvPinpadMMCommand`` decides whether the answer is a short status or a
  full message;
* asynchronous requests (first payload byte ``0xA0`` ``MasterCall`` /
  ``0xC0`` ``RunScreen``) are intercepted by the ``tspRunPilotCommandMsb``
  loop before that and are not operation results: the host must answer them
  with a protocol ``Response`` frame (see ``commands.response_message``)
  and keep waiting.  ``0xA0`` asks the host to drive a device on behalf of
  the pinpad -- in practice opening a TCP connection to the bank host and
  relaying bytes (``MsbPilotEnv::MasterCallComms``);
* ``PilotMsbReader::Read`` parses full messages: a fixed format when the
  content does not start with ``FF FE``, BER-TLV otherwise;
* ``PilotTtkReader::Read`` parses the TLV variant and
  ``PilotTtkReader::ParseResponseCode`` maps the two character response code
  (tag ``0x9B``) to the numeric code space of :mod:`.status`.

All multi byte numbers of the protocol are little-endian (``MSB_WORD`` and
``MSB_DWORD`` read the first byte as the least significant one).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .frame import Message
from .status import describe_code, parse_response_code

#: The pinpad is not connected / did not answer properly.
ERR_WRONG_REPLY = 0x1008  # 4104

#: Minimum length of a fixed format answer (``PilotMsbReader::Read``).
FIXED_MIN_LENGTH = 0x54

#: ``MasterCall`` request from the pinpad (``cmp al,0xa0`` in
#: ``tspRunPilotCommandMsb``): the host must drive the requested device
#: (usually a TCP connection to the bank host) and answer with a
#: ``Response`` frame; it is not an operation result code.
NOTIFICATION_SCREEN = 0xA0
MASTER_CALL = NOTIFICATION_SCREEN
#: ``RunScreen`` request from the pinpad (``cmp al,0xc0``): the host shows
#: the screen form and answers ``Continue``; the operation continues
#: afterwards.
NOTIFICATION_SCREEN_FORM = 0xC0
RUN_SCREEN = NOTIFICATION_SCREEN_FORM
NOTIFICATION_TYPES = frozenset({NOTIFICATION_SCREEN, NOTIFICATION_SCREEN_FORM})


@dataclass
class MsbResponse:
    """A parsed pinpad answer.

    ``complete`` is false when the answer carried no result code at all
    (a TLV message without tags ``0x9B``/``0xA5``) or is an asynchronous
    ``MasterCall``/``RunScreen`` request (``kind == 'notification'``, first
    byte ``0xA0``/``0xC0``): such an answer is intermediate, not the end of
    the operation, and the host must reply to it (see
    :mod:`.mastercall`).
    """

    code: int
    kind: str = 'fixed'  # 'short', 'fixed', 'tagged' or 'notification'
    complete: bool = True
    fields: dict[str, object] = field(default_factory=dict)
    tlvs: dict[int, bytes] = field(default_factory=dict)
    #: RequestID echoed by the pinpad (tag ``0x5F0A`` in a tagged answer,
    #: read by ``PilotTtkReader::Read`` into ``PilotResult``); ``None``
    #: when the answer carries none (short/fixed formats).
    request_id: int | None = None
    #: Message id from the frame header (bytes 3..6 LE).  For
    #: ``MasterCall``/``RunScreen`` requests the host echoes it with the
    #: high bit set in its ``Response`` (``commands.response_message``).
    msg_id: int | None = None

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def request_id_hex(self) -> str | None:
        """RequestID as the 8-digit hex string used by ``sb_pilot``."""
        return None if self.request_id is None else f'{self.request_id:08X}'

    @property
    def message(self) -> str:
        return describe_code(self.code)


def parse_response(message: Message) -> MsbResponse:
    """Parse an answer message the way ``RecvPinpadMMCommand`` does.

    Raises :class:`ValueError` if the message is too short to be an answer.
    """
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

    # Asynchronous MasterCall/RunScreen requests are handled by the caller
    # loop in upnixmn.out and never reach RecvPinpadMMCommand; the host
    # answers them and the operation result still has to come.  (Observed
    # live: 0xA0 frame right after payment asking to open a TCP connection
    # to the bank host.)
    if type_byte in NOTIFICATION_TYPES:
        msg_id = int.from_bytes(data[3:7], 'little')
        return MsbResponse(
            type_byte, 'notification', complete=False, msg_id=msg_id,
            fields=_notification_fields(content, msg_id),
        )

    # Short answers: the first payload byte is the status.
    if length == 2 and type_byte == 0x0E:
        code = int.from_bytes(content[:2], 'little')
        if code:
            return MsbResponse(code, 'short')
    elif type_byte:
        return MsbResponse(type_byte, 'short')
    elif length == 6:
        return MsbResponse(int.from_bytes(content[4:6], 'little'), 'short')

    # Everything else goes through the message reader.  A reader error is
    # replaced by 0x1008 (ERR_WRONG_REPLY) by RecvPinpadMMCommand.
    if len(content) <= 2:
        return MsbResponse(ERR_WRONG_REPLY, 'fixed')
    if content[:2] == b'\xff\xfe':
        return _parse_tagged(content[2:])
    return _parse_fixed(content)


def _notification_fields(content: bytes, msg_id: int) -> dict[str, object]:
    """Fields of a ``MasterCall`` request content.

    Layout (``MsbPilotEnv::MasterCallComms`` reads the same offsets, shifted
    by its 13-byte internal header): ``[instruction][device][echo]
    [sub-length:2 LE][payload:sub-length]``.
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
    """Fixed format answer (``PilotMsbReader::Read`` without FF FE)."""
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
        return chunk.split(b'\x00', 1)[0].decode('latin-1')

    def number(offset: int, size: int) -> int | None:
        chunk = take(offset, size)
        return None if chunk is None else int.from_bytes(chunk, 'little')

    def rest(offset: int) -> bytes | None:
        if offset >= len(content):
            return None
        chunk = content[offset:]
        end = chunk.find(b'\x00')
        return chunk if end < 0 else chunk[:end]

    # Field names follow the offsets inside PilotResult (upnixmn.out).
    for name, offset, size in (
        ('f_06', 2, 7), ('f_0d', 9, 13), ('f_1a', 0x16, 5),
        ('f_1f', 0x2F, 6), ('f_2d', 0x5E, 9), ('f_40', 0x77, 13),
    ):
        value = text(offset, size)
        if value is not None:
            fields[name] = value
    for name, offset in (('f_89', 0x1B), ('f_5f05', 0x35),
                         ('f_8f', 0x67)):
        value = rest(offset)
        if value is not None:
            tlvs[int(name[2:], 16)] = value
    for name, offset, size in (
        ('f_38', 0x55, 4), ('f_3c', 0x59, 4), ('f_50', 0xC1, 4),
        ('f_54', 0xC5, 4), ('f_58', 0xC9, 2), ('f_5c', 0xCB, 4),
        ('f_60', 0xCF, 4),
    ):
        value = number(offset, size)
        if value is not None:
            fields[name] = value
    for name, offset in (('f_2c', 0x5D), ('f_4d', 0xBB), ('f_4e', 0xC0)):
        chunk = take(offset, 1)
        if chunk is not None:
            fields[name] = chunk[0]
    for tag, offset, size in ((0x5F36, 0x87, 20), (0x5F39, 0x9B, 32),
                              (0x5F0E, 0xD3, 20), (0x5F32, 0xF3, 0x6B)):
        chunk = take(offset, size)
        if chunk is not None:
            tlvs[tag] = chunk

    return MsbResponse(
        int.from_bytes(content[:2], 'little'), 'fixed',
        fields=fields, tlvs=tlvs,
    )


def _parse_tagged(tlv_data: bytes) -> MsbResponse:
    """TLV answer (``PilotTtkReader::Read``)."""
    items = parse_tlv(tlv_data)
    if not items:
        return MsbResponse(ERR_WRONG_REPLY, 'tagged')

    code = 0
    code_taken = False
    request_id: int | None = None
    for tag, value in items:
        if tag == 0x5F0A and request_id is None and len(value) >= 4:
            # RequestID: DWORD little-endian (PilotTtkReader::Read).
            request_id = int.from_bytes(value[:4], 'little')
        elif tag == 0xA5 and not code_taken:
            # Application label: StrToInt of the value, takes precedence
            # over a later 0x9B.
            text = value.decode('latin-1').split('\x00', 1)[0].strip()
            code = (int(text) & 0xFFFF) if text.isdigit() else 0
            code_taken = True
        elif tag == 0x9B and not code_taken and len(value) > 1:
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
    if tag & 0x1F == 0x1F:
        while index < len(data):
            byte = data[index]
            tag = (tag << 8) | byte
            index += 1
            if not byte & 0x80:
                break
        else:
            return None, index
    return tag, index


def _read_length(data: bytes, index: int) -> tuple[int | None, int]:
    if index >= len(data):
        return None, index
    first = data[index]
    index += 1
    if first < 0x80:
        return first, index
    count = first & 0x7F
    if count == 0 or index + count > len(data):
        # Indefinite length is not used by the pinpad.
        return None, index
    return int.from_bytes(data[index:index + count], 'big'), index + count
