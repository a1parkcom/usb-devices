"""Handling of pinpad ``MasterCall`` (0xA0) and ``RunScreen`` (0xC0) requests.

Reconstructed from ``MsbPilotEnv::MasterCallComms`` / ``preDoCommand``
(``slvDoCommand``) in ``upnixmn.out`` and the UPOS Java sample
(``UposCommandProcess``/``DeviceInstructionProcess``):

* the pinpad asks the host to drive a device on its behalf and waits for a
  protocol ``Response`` frame (``commands.response_message``); silence on
  the host side stalls the operation until timeout -- this is exactly what
  happened on the live ``pay 100`` trace;
* device codes ``0x14..0x19`` are LAN channels (``Lan`` is ``0x19``): the
  pinpad wants a TCP connection to the bank host opened by the host and
  then relays raw bytes through it (``Open``/``Read``/``Write``/``Close``).
  The host never builds payment messages itself -- it forwards the bytes
  the pinpad produced, which is also how ``sb_pilot`` drives its
  ``StubLanInterface``;
* ``WaitTimer`` (``0x2D``) must not be answered at all (Java sample);
* other devices (printer, beeper, ping-info, ...) get the generic 5-byte
  success answer of ``slvDoCommand`` for now;
* ``RunScreen`` is answered with ``Continue`` (``0x2009``), like the
  wallpaper path of ``tspcmdRunScreen`` and the Java sample.

Error answers mirror ``MasterCallComms``: a failed ``Open`` (or a failed
``Write``) is reported as a frame with type ``0x63`` and empty body, while
``Read``/``Write`` without an open channel use type ``0x0D``.
"""
from __future__ import annotations

import socket
import threading
from typing import Callable

from .commands import response_message
from .frame import Message
from .response import MASTER_CALL, RUN_SCREEN, MsbResponse, parse_response

INSTR_OPEN = 0x01
INSTR_READ = 0x02
INSTR_WRITE = 0x03
INSTR_CLOSE = 0x04

DEVICE_NOT_USED = 0x00
DEVICE_PRINTER = 0x03
DEVICE_LAN = 0x19
DEVICE_BEEPER = 0x20
DEVICE_PING_INFO = 0x27
DEVICE_REBOOT_NOTIFICATION = 0x29
DEVICE_WAIT_TIMER = 0x2D

#: Device codes handled by ``MasterCallComms`` (LAN channel slots); the
#: pinpad uses ``0x19`` (``Lan``) in practice.
LAN_DEVICES = frozenset(range(0x14, 0x1A))

#: Frame type byte for a failed Open/Write (``0x63`` in MasterCallComms).
RESPONSE_ERROR_CONNECTION = 0x63
#: Frame type byte when the channel was never opened (``0x0d``).
RESPONSE_ERROR_NO_DEVICE = 0x0D

#: ``StubLanInterface::GetStatus`` values: ``2`` while the connection is
#: still being established (the pinpad then waits for an asynchronous
#: notification), ``3`` once it is connected (``TSocketConnection::GetState``
#: returns 3 after a successful connect).
STATUS_CONNECTING = 2
STATUS_CONNECTED = 3
#: Byte written by ``MasterCallComms`` (``and eax,4`` after
#: ``drvIsHighSpeedConnection``): ``4`` only for a high-speed connection,
#: ``0`` for a serial/USB CDC link like ours.
HS_FLAG_HIGH_SPEED = 4
HS_FLAG_NOT_HIGH_SPEED = 0

#: ``UposRunScreenResult.Continue`` (0x2009 little-endian).
RUN_SCREEN_CONTINUE = bytes.fromhex('09 20 00 00')

DEFAULT_TIMEOUT_MS = 20_000

#: Poll timeout used by ``StubLanInterface::InternalRecv`` (100 ms) and by us
#: for a ``Read`` request whose timeout field is zero: the pinpad then only
#: asks what is already available (live traces show ``timeout=0, flag=1``
#: after the first exchanges) instead of asking us to wait.  Substituting
#: the 20 s default there stalls the operation until the pinpad gives up.
POLL_TIMEOUT_MS = 100

SocketFactory = Callable[..., socket.socket]


def parse_mastercall_content(content: bytes) -> dict[str, object]:
    """Split a ``MasterCall`` content into instruction/device/echo/payload."""
    sublen = int.from_bytes(content[3:5], 'little') if len(content) >= 5 else 0
    return {
        'instruction': content[0] if len(content) >= 1 else None,
        'device': content[1] if len(content) >= 2 else None,
        'echo': content[2] if len(content) >= 3 else 0,
        'sublen': sublen,
        'payload': content[5:5 + sublen] if sublen else content[5:],
    }


class MasterCallHandler:
    """Answers pinpad ``MasterCall``/``RunScreen`` requests.

    LAN channels keep one TCP socket per device code (the pinpad may open
    several).  ``open_variant='sb_pilot'`` builds the 7-byte Open answer of
    ``MasterCallComms`` (``[01][dev][echo][02 00][status][hs]``); ``'java'``
    builds the 5-byte answer of the UPOS sample.  ``open_status`` and
    ``hs_flag`` default to the values ``sb_pilot`` produces for a connected,
    non-high-speed socket (``3`` and ``0``); they are configurable so the
    live behaviour can be switched without code changes if the pinpad
    repeats ``Open``.
    """

    def __init__(self, socket_factory: SocketFactory | None = None,
                 open_variant: str = 'sb_pilot',
                 open_status: int = STATUS_CONNECTED,
                 hs_flag: int = HS_FLAG_NOT_HIGH_SPEED,
                 default_timeout_ms: int = DEFAULT_TIMEOUT_MS,
                 poll_timeout_ms: int = POLL_TIMEOUT_MS):
        if open_variant not in ('sb_pilot', 'java'):
            raise ValueError(
                f"open_variant must be 'sb_pilot' or 'java': {open_variant!r}")
        for name, value in (('open_status', open_status), ('hs_flag', hs_flag)):
            if not 0 <= value <= 0xFF:
                raise ValueError(f'{name} must be one byte: {value!r}')
        self._factory = socket_factory or socket.create_connection
        if poll_timeout_ms < 0:
            raise ValueError(f'poll_timeout_ms must be >= 0: {poll_timeout_ms!r}')
        self.open_variant = open_variant
        self.open_status = open_status
        self.hs_flag = hs_flag
        self.default_timeout_ms = default_timeout_ms
        self.poll_timeout_ms = poll_timeout_ms
        self._sockets: dict[int, socket.socket] = {}
        self._lock = threading.Lock()

    # -- entry points ----------------------------------------------------

    def handle_message(self, message: Message) -> Message | None:
        """Handle one raw pinpad message; ``None`` means do not answer."""
        return self.handle(parse_response(message))

    def handle(self, response: MsbResponse) -> Message | None:
        if response.code == RUN_SCREEN:
            return self._answer(response, RUN_SCREEN_CONTINUE)
        if response.code != MASTER_CALL:
            return None
        fields = parse_mastercall_content(
            bytes(response.fields.get('content', b'')))
        instruction = fields['instruction']
        device = fields['device']
        if device == DEVICE_WAIT_TIMER:
            # The pinpad only asks the host to pause; the Java sample
            # explicitly sends no answer and waits for the next message.
            return None
        if device in LAN_DEVICES:
            return self._handle_lan(response, instruction, device, fields)
        # Printer/Beeper/PingInfo/Reboot/...: generic slvDoCommand answer
        # (echo the packet header, zero sub-length); contents are discarded.
        body = bytes([instruction or 0, device or 0, fields['echo'] or 0, 0, 0])
        return self._answer(response, body)

    def close(self) -> None:
        with self._lock:
            sockets = list(self._sockets.values())
            self._sockets.clear()
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass

    # -- LAN channels ------------------------------------------------------

    def _handle_lan(self, response: MsbResponse, instruction, device,
                    fields) -> Message:
        if instruction == INSTR_OPEN:
            return self._lan_open(response, device, fields)
        if instruction == INSTR_READ:
            return self._lan_read(response, device, fields)
        if instruction == INSTR_WRITE:
            return self._lan_write(response, device, fields)
        if instruction == INSTR_CLOSE:
            return self._lan_close(response, device, fields)
        return self._error(response, RESPONSE_ERROR_NO_DEVICE)

    def _lan_open(self, response: MsbResponse, device: int, fields) -> Message:
        payload = bytes(fields['payload'])
        # Payload: [09 xx][ip:4][port:2 LE][timeout_ms:4 LE]
        # (StubLanInterface constructor reads exactly these offsets.)  The
        # second byte was 0x00 in the first live Open and 0x40 in later ones;
        # it does not affect addressing and is ignored here.
        if len(payload) < 8:
            return self._error(response, RESPONSE_ERROR_CONNECTION)
        ip = '.'.join(str(b) for b in payload[2:6])
        port = int.from_bytes(payload[6:8], 'little')
        timeout_ms = (int.from_bytes(payload[8:12], 'little')
                      if len(payload) >= 12 else 0) or self.default_timeout_ms
        self._close_channel(device)
        try:
            sock = self._factory((ip, port), timeout=timeout_ms / 1000.0)
        except OSError:
            return self._error(response, RESPONSE_ERROR_CONNECTION)
        try:
            sock.settimeout(timeout_ms / 1000.0)
        except (AttributeError, OSError):
            pass
        with self._lock:
            self._sockets[device] = sock
        head = bytes([INSTR_OPEN, device, fields['echo'] or 0])
        if self.open_variant == 'java':
            body = head + b'\x00\x00'
        else:
            body = head + b'\x02\x00' + bytes([self.open_status, self.hs_flag])
        return self._answer(response, body)

    def _lan_read(self, response: MsbResponse, device: int, fields) -> Message:
        sock = self._channel(device)
        if sock is None:
            return self._error(response, RESPONSE_ERROR_NO_DEVICE)
        # Payload: [max_len:2 LE][timeout_ms:4 LE][flag:1].  Live traces use
        # timeout=300 initially and timeout=0/flag=1 for later polls; a zero
        # timeout must stay a short poll (see POLL_TIMEOUT_MS), not the Open
        # default -- blocking on recv() for 20 s there made the pinpad report
        # "no connection to the bank".
        payload = bytes(fields['payload'])
        max_len = int.from_bytes(payload[0:2], 'little') if len(payload) >= 2 else 0
        requested_timeout_ms = (
            int.from_bytes(payload[2:6], 'little') if len(payload) >= 6 else 0)
        timeout_ms = requested_timeout_ms or self.poll_timeout_ms
        data = b''
        if max_len:
            try:
                sock.settimeout(timeout_ms / 1000.0)
                data = sock.recv(max_len) or b''
            except (AttributeError, OSError):
                # Socket timeout / would-block: nothing available yet, the
                # pinpad will poll again with another Read.
                data = b''
        body = (bytes([INSTR_READ, device, fields['echo'] or 0])
                + len(data).to_bytes(2, 'little') + data)
        return self._answer(response, body)

    def _lan_write(self, response: MsbResponse, device: int, fields) -> Message:
        sock = self._channel(device)
        if sock is None:
            return self._error(response, RESPONSE_ERROR_NO_DEVICE)
        data = bytes(fields['payload'])
        sent = 0
        try:
            while sent < len(data):
                chunk = sock.send(data[sent:])
                if not chunk:
                    raise OSError('socket closed while sending')
                sent += chunk
        except (AttributeError, OSError):
            self._close_channel(device)
            return self._error(response, RESPONSE_ERROR_CONNECTION)
        body = (bytes([INSTR_WRITE, device, fields['echo'] or 0])
                + b'\x02\x00' + sent.to_bytes(2, 'little'))
        return self._answer(response, body)

    def _lan_close(self, response: MsbResponse, device: int, fields) -> Message:
        self._close_channel(device)
        body = bytes([INSTR_CLOSE, device, fields['echo'] or 0, 0, 0])
        return self._answer(response, body)

    # -- helpers -----------------------------------------------------------

    def _channel(self, device: int):
        with self._lock:
            return self._sockets.get(device)

    def _close_channel(self, device: int) -> None:
        with self._lock:
            sock = self._sockets.pop(device, None)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    @staticmethod
    def _answer(response: MsbResponse, body: bytes,
                type_byte: int = 0x00) -> Message:
        return response_message(response.msg_id or 0, body, type_byte)

    @staticmethod
    def _error(response: MsbResponse, type_byte: int) -> Message:
        return response_message(response.msg_id or 0, b'', type_byte)
