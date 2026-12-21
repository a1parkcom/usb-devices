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

import select
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from .commands import read_notify_message, response_message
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

#: ``CommsReadNotifyHandler`` restarts its timer with 400 ms after every
#: notification and stops after more than 30 notifications
#: (``IsNeedStop`` compares the counter against ``0x1e``).
NOTIFY_INTERVAL_MS = 400
NOTIFY_MAX_COUNT = 30

SocketFactory = Callable[..., socket.socket]
#: Called with ``('tcp-open'|'tcp-tx'|'tcp-rx'|'tcp-close', raw)``.
SocketTraceFunc = Callable[[str, bytes], None]


@dataclass
class _LanChannel:
    """One LAN channel: socket plus data buffered for announced reads."""

    sock: socket.socket | None = None
    address: tuple[str, int] | None = None
    timeout_ms: int = DEFAULT_TIMEOUT_MS
    buffer: bytearray = field(default_factory=bytearray)
    notify: bool = False
    notify_max_len: int = 0
    notify_count: int = 0
    last_notify_at: float = 0.0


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
                 poll_timeout_ms: int = POLL_TIMEOUT_MS,
                 notify_interval_ms: int = NOTIFY_INTERVAL_MS,
                 notify_max_count: int = NOTIFY_MAX_COUNT,
                 socket_trace: SocketTraceFunc | None = None):
        if open_variant not in ('sb_pilot', 'java'):
            raise ValueError(
                f"open_variant must be 'sb_pilot' or 'java': {open_variant!r}")
        for name, value in (('open_status', open_status), ('hs_flag', hs_flag)):
            if not 0 <= value <= 0xFF:
                raise ValueError(f'{name} must be one byte: {value!r}')
        self._factory = socket_factory or socket.create_connection
        if poll_timeout_ms < 0:
            raise ValueError(f'poll_timeout_ms must be >= 0: {poll_timeout_ms!r}')
        if notify_interval_ms < 0:
            raise ValueError(
                f'notify_interval_ms must be >= 0: {notify_interval_ms!r}')
        if notify_max_count < 0:
            raise ValueError(
                f'notify_max_count must be >= 0: {notify_max_count!r}')
        self.open_variant = open_variant
        self.open_status = open_status
        self.hs_flag = hs_flag
        self.default_timeout_ms = default_timeout_ms
        self.poll_timeout_ms = poll_timeout_ms
        self.notify_interval_ms = notify_interval_ms
        self.notify_max_count = notify_max_count
        self.socket_trace = socket_trace
        self._channels: dict[int, _LanChannel] = {}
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
            channels = list(self._channels.values())
            self._channels.clear()
        for channel in channels:
            self._close_socket(channel.sock)
            channel.sock = None

    def poll_notifications(self) -> list[Message]:
        """Return unsolicited ``0xA8`` notifications for async reads.

        Called by the operation loop (like ``SendNotifications`` in
        ``sb_pilot``): for every channel whose last ``Read`` asked for
        asynchronous notification (``flag & 1`` with no data returned),
        fill the channel buffer from the socket when readable and, at
        most every ``notify_interval_ms``, announce the buffered byte
        count.  At most ``notify_max_count`` notifications are sent per
        registration, mirroring ``CommsNotifyHandler::IsNeedStop``.
        """
        notifications: list[Message] = []
        now = time.monotonic()
        interval = self.notify_interval_ms / 1000.0
        with self._lock:
            channels = list(self._channels.items())
        for device, channel in channels:
            if not channel.notify:
                continue
            if channel.notify_count >= self.notify_max_count:
                channel.notify = False
                continue
            if now - channel.last_notify_at < interval:
                continue
            if not channel.buffer:
                self._fill_channel(channel)
            if not channel.buffer:
                continue
            channel.notify_count += 1
            channel.last_notify_at = now
            notifications.append(
                read_notify_message(device, len(channel.buffer)))
        return notifications

    # -- LAN channels ------------------------------------------------------

    def _handle_lan(self, response: MsbResponse, instruction, device,
                    fields) -> Message:
        if instruction == INSTR_OPEN:
            return self._lan_open(response, device, fields)
        if instruction == INSTR_READ:
            return self._lan_read(response, device, fields)
        if instruction == INSTR_WRITE:
            channel = self._get_channel(device)
            if channel is not None:
                channel.notify = False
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
            self._channels[device] = _LanChannel(
                sock=sock, address=(ip, port), timeout_ms=timeout_ms)
        self._trace_socket('tcp-open', f'{ip}:{port}'.encode())
        head = bytes([INSTR_OPEN, device, fields['echo'] or 0])
        if self.open_variant == 'java':
            body = head + b'\x00\x00'
        else:
            body = head + b'\x02\x00' + bytes([self.open_status, self.hs_flag])
        return self._answer(response, body)

    def _lan_read(self, response: MsbResponse, device: int, fields) -> Message:
        channel = self._get_channel(device)
        if channel is None:
            return self._error(response, RESPONSE_ERROR_NO_DEVICE)
        # Payload: [max_len:2 LE][timeout_ms:4 LE][flag:1].  Live traces use
        # timeout=300 initially and timeout=0/flag=1 for later polls; a zero
        # timeout must stay a short poll (see POLL_TIMEOUT_MS), not the Open
        # default -- blocking on recv() for 20 s there made the pinpad report
        # "no connection to the bank".  With flag&1 and nothing read,
        # MasterCallComms registers a CommsReadNotifyHandler: we remember
        # that here and poll_notifications() announces arriving bytes with
        # 0xA8 frames instead of leaving the socket unread until it dies.
        payload = bytes(fields['payload'])
        max_len = int.from_bytes(payload[0:2], 'little') if len(payload) >= 2 else 0
        requested_timeout_ms = (
            int.from_bytes(payload[2:6], 'little') if len(payload) >= 6 else 0)
        flag = payload[6] if len(payload) >= 7 else 0
        timeout_ms = requested_timeout_ms or self.poll_timeout_ms
        data = b''
        if max_len:
            if channel.buffer:
                data = bytes(channel.buffer[:max_len])
                del channel.buffer[:len(data)]
            else:
                sock = channel.sock
                if sock is None and not self._reconnect_channel(channel):
                    return self._error(response, RESPONSE_ERROR_CONNECTION)
                sock = channel.sock
                recv_returned = False
                try:
                    sock.settimeout(timeout_ms / 1000.0)
                    chunk = sock.recv(max_len) or b''
                    recv_returned = True
                except (AttributeError, OSError):
                    # Socket timeout / would-block: nothing available yet.
                    chunk = b''
                if chunk:
                    self._trace_socket('tcp-rx', chunk)
                    data = chunk
                elif recv_returned and self._has_fileno(sock):
                    # Real socket returning b'' means the peer closed it:
                    # keep the channel (address retained) so the next
                    # Write reopens the connection instead of failing 0x63.
                    self._close_socket(sock)
                    channel.sock = None
        channel.notify = bool(flag & 1) and not data
        if channel.notify:
            channel.notify_max_len = max_len
            channel.notify_count = 0
            channel.last_notify_at = 0.0
        body = (bytes([INSTR_READ, device, fields['echo'] or 0])
                + len(data).to_bytes(2, 'little') + data)
        return self._answer(response, body)

    def _lan_write(self, response: MsbResponse, device: int, fields) -> Message:
        channel = self._get_channel(device)
        if channel is None:
            return self._error(response, RESPONSE_ERROR_NO_DEVICE)
        data = bytes(fields['payload'])
        sent = 0
        reconnected = False
        while sent < len(data):
            sock = channel.sock
            if sock is None:
                if reconnected or not self._reconnect_channel(channel):
                    self._close_channel(device)
                    return self._error(response, RESPONSE_ERROR_CONNECTION)
                reconnected = True
                sock = channel.sock
            try:
                chunk = sock.send(data[sent:])
                if not chunk:
                    raise OSError('socket closed while sending')
                sent += chunk
            except (AttributeError, OSError):
                # The connection died between exchanges (e.g. the bank
                # closed an idle socket).  Reopen it once and continue
                # from the first unsent byte instead of failing with 0x63,
                # which makes the pinpad abort the whole operation.
                if reconnected or not self._reconnect_channel(channel):
                    self._close_channel(device)
                    return self._error(response, RESPONSE_ERROR_CONNECTION)
                reconnected = True
        if sent:
            self._trace_socket('tcp-tx', data[:sent])
        body = (bytes([INSTR_WRITE, device, fields['echo'] or 0])
                + b'\x02\x00' + sent.to_bytes(2, 'little'))
        return self._answer(response, body)

    def _lan_close(self, response: MsbResponse, device: int, fields) -> Message:
        self._close_channel(device)
        body = bytes([INSTR_CLOSE, device, fields['echo'] or 0, 0, 0])
        return self._answer(response, body)

    # -- helpers -----------------------------------------------------------

    def _channel(self, device: int):
        channel = self._get_channel(device)
        return channel.sock if channel is not None else None

    def _get_channel(self, device: int) -> _LanChannel | None:
        with self._lock:
            return self._channels.get(device)

    def _close_channel(self, device: int) -> None:
        with self._lock:
            channel = self._channels.pop(device, None)
        if channel is not None:
            self._trace_socket('tcp-close', bytes([device]))
            self._close_socket(channel.sock)
            channel.sock = None

    @staticmethod
    def _close_socket(sock) -> None:
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except (AttributeError, OSError, TypeError):
            pass
        try:
            sock.close()
        except (AttributeError, OSError, TypeError):
            pass

    @staticmethod
    def _has_fileno(sock) -> bool:
        try:
            fd = sock.fileno()
        except (AttributeError, OSError, TypeError, ValueError):
            return False
        return fd is not None and fd >= 0

    def _trace_socket(self, direction: str, data: bytes) -> None:
        trace = getattr(self, 'socket_trace', None)
        if trace is None:
            return
        try:
            trace(direction, bytes(data))
        except Exception:
            pass

    def _reconnect_channel(self, channel: _LanChannel,
                           reset_notify: bool = True) -> bool:
        """Reopen a dead channel socket to its stored address."""
        if channel.address is None:
            return False
        old = channel.sock
        channel.sock = None
        self._close_socket(old)
        channel.buffer.clear()
        if reset_notify:
            channel.notify = False
        ip, port = channel.address
        try:
            sock = self._factory((ip, port),
                                 timeout=channel.timeout_ms / 1000.0)
        except OSError:
            return False
        try:
            sock.settimeout(channel.timeout_ms / 1000.0)
        except (AttributeError, OSError):
            pass
        channel.sock = sock
        self._trace_socket('tcp-open', f'{ip}:{port}'.encode())
        return True

    def _socket_readable(self, sock) -> bool:
        if not self._has_fileno(sock):
            # Fake sockets (tests) have no fd: just try to recv.
            return True
        try:
            readable, _, _ = select.select([sock], [], [], 0)
        except (OSError, TypeError, ValueError):
            return True
        return bool(readable)

    def _fill_channel(self, channel: _LanChannel) -> int:
        """Move one socket chunk into the channel buffer; return its size."""
        sock = channel.sock
        if sock is None:
            if not self._reconnect_channel(channel, reset_notify=False):
                channel.notify = False
                return 0
            sock = channel.sock
        if not self._socket_readable(sock):
            return 0
        size = channel.notify_max_len or 65535
        try:
            chunk = sock.recv(size) or b''
        except (AttributeError, OSError):
            return 0
        if not chunk:
            if self._has_fileno(sock):
                self._close_socket(sock)
                channel.sock = None
            return 0
        self._trace_socket('tcp-rx', chunk)
        channel.buffer.extend(chunk)
        return len(chunk)

    @staticmethod
    def _answer(response: MsbResponse, body: bytes,
                type_byte: int = 0x00) -> Message:
        return response_message(response.msg_id or 0, body, type_byte)

    @staticmethod
    def _error(response: MsbResponse, type_byte: int) -> Message:
        return response_message(response.msg_id or 0, b'', type_byte)
