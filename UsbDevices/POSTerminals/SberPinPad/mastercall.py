"""Answers pinpad ``MasterCall`` (0xA0) and ``RunScreen`` (0xC0) requests.

LAN channels keep one TCP socket per device code: the pinpad supplies the
address and raw bytes are relayed through it (Open/Read/Write/Close).
``WaitTimer`` is not answered, other devices get a generic success answer.
Async reads are announced with unsolicited ``0xA8`` notifications.
"""
from __future__ import annotations

import select
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from .commands import CMD_RESPONSE, read_notify_message, response_message
from .frame import Message
from .response import MASTER_CALL, RUN_SCREEN, MsbResponse, parse_response

#: "Open" instruction of a MasterCall request.
INSTR_OPEN = 0x01
#: "Read" instruction of a MasterCall request.
INSTR_READ = 0x02
#: "Write" instruction of a MasterCall request.
INSTR_WRITE = 0x03
#: "Close" instruction of a MasterCall request.
INSTR_CLOSE = 0x04

#: Device code of the printer.
DEVICE_PRINTER = 0x03
#: Device code of the LAN channel.
DEVICE_LAN = 0x19
#: Device code of the timer the pinpad asks the host to wait on.
DEVICE_WAIT_TIMER = 0x2D
#: LAN channel device codes handled by MasterCall.
LAN_DEVICES = frozenset(range(0x14, 0x1A))
#: Frame type of a failed Open/Write.
RESPONSE_ERROR_CONNECTION = 0x63
#: Frame type of a Read/Write without an open channel.
RESPONSE_ERROR_NO_DEVICE = 0x0D

#: Continue answer to a RunScreen request (0x2009, little-endian).
RUN_SCREEN_CONTINUE = bytes.fromhex('09 20 00 00')
#: Sub-length announcing two bytes in an Open/Write answer.
OPEN_SUBLEN = b'\x02\x00'
#: Status byte of a connected socket in the Open answer.
OPEN_STATUS_CONNECTED = 0x03
#: High-speed flag for a USB CDC link (not high-speed).
HS_FLAG_NOT_HIGH_SPEED = 0x00
#: Marker prefix of an Open payload.
OPEN_PAYLOAD_MARKER = b'\x09\x00'
#: Shortest Open payload: marker, IP address and port.
OPEN_PAYLOAD_MIN_LEN = 8
#: Offset of the IP address in an Open payload.
OPEN_IP_OFFSET = 2
#: Offset of the TCP port in an Open payload.
OPEN_PORT_OFFSET = 6
#: Offset of the timeout in an Open payload.
OPEN_TIMEOUT_OFFSET = 8
#: Offset of the maximum read length in a Read payload.
READ_MAXLEN_OFFSET = 0
#: Offset of the read timeout in a Read payload.
READ_TIMEOUT_OFFSET = 2
#: Offset of the asynchronous flag in a Read payload.
READ_FLAG_OFFSET = 6
#: Size of a 16-bit field in a MasterCall payload.
WORD_FIELD_SIZE = 2
#: Size of a timeout DWORD in a MasterCall payload.
TIMEOUT_FIELD_SIZE = 4
#: Announced byte count when no maximum read length was given.
NOTIFY_DEFAULT_MAX_LEN = 65535

#: Default timeout of a LAN socket opened for the pinpad.
DEFAULT_TIMEOUT_MS = 20_000
#: A Read with a zero timeout is a short poll, not a blocking wait.
POLL_TIMEOUT_MS = 100
#: Minimum interval between asynchronous read notifications.
NOTIFY_INTERVAL_MS = 400
#: Maximum number of notifications per async read registration.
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


class MasterCallHandler:
    """Answers pinpad MasterCall/RunScreen requests, proxying LAN channels.

    The TCP address comes from the pinpad; one socket is kept per device
    code.  A zero read timeout stays a short poll; async reads are announced
    with ``0xA8`` notifications, throttled and count-limited.
    """

    def __init__(self, socket_factory: SocketFactory | None = None,
                 default_timeout_ms: int = DEFAULT_TIMEOUT_MS,
                 poll_timeout_ms: int = POLL_TIMEOUT_MS,
                 notify_interval_ms: int = NOTIFY_INTERVAL_MS,
                 notify_max_count: int = NOTIFY_MAX_COUNT,
                 socket_trace: SocketTraceFunc | None = None):
        self._factory = socket_factory or socket.create_connection
        if poll_timeout_ms < 0:
            raise ValueError(f'poll_timeout_ms must be >= 0: {poll_timeout_ms!r}')
        if notify_interval_ms < 0:
            raise ValueError(
                f'notify_interval_ms must be >= 0: {notify_interval_ms!r}')
        if notify_max_count < 0:
            raise ValueError(
                f'notify_max_count must be >= 0: {notify_max_count!r}')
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
        fields = response.fields
        instruction = fields.get('instruction')
        device = fields.get('device')
        if device == DEVICE_WAIT_TIMER:
            return None
        if device in LAN_DEVICES:
            return self._handle_lan(response, instruction, device, fields)
        body = bytes([instruction or 0, device or 0, fields.get('echo') or 0, 0, 0])
        return self._answer(response, body)

    def close(self) -> None:
        with self._lock:
            channels = list(self._channels.values())
            self._channels.clear()
        for channel in channels:
            self._close_socket(channel.sock)
            channel.sock = None

    def poll_notifications(self) -> list[Message]:
        """Return unsolicited ``0xA8`` notifications for async reads."""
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
        payload = bytes(fields.get('payload') or b'')
        if len(payload) < OPEN_PAYLOAD_MIN_LEN:
            return self._error(response, RESPONSE_ERROR_CONNECTION)
        ip = '.'.join(str(b) for b in payload[
            OPEN_IP_OFFSET:OPEN_PORT_OFFSET])
        port = int.from_bytes(payload[
            OPEN_PORT_OFFSET:OPEN_TIMEOUT_OFFSET], 'little')
        timeout_ms = (
            int.from_bytes(payload[
                OPEN_TIMEOUT_OFFSET:OPEN_TIMEOUT_OFFSET + TIMEOUT_FIELD_SIZE],
                           'little')
            if len(payload) >= OPEN_TIMEOUT_OFFSET + TIMEOUT_FIELD_SIZE else 0
        ) or self.default_timeout_ms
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
        head = bytes([INSTR_OPEN, device, fields.get('echo') or 0])
        body = head + OPEN_SUBLEN + bytes([
            OPEN_STATUS_CONNECTED, HS_FLAG_NOT_HIGH_SPEED])
        return self._answer(response, body)

    def _lan_read(self, response: MsbResponse, device: int, fields) -> Message:
        channel = self._get_channel(device)
        if channel is None:
            return self._error(response, RESPONSE_ERROR_NO_DEVICE)
        payload = bytes(fields.get('payload') or b'')
        max_len = (
            int.from_bytes(payload[
                READ_MAXLEN_OFFSET:READ_MAXLEN_OFFSET + WORD_FIELD_SIZE],
                           'little')
            if len(payload) >= READ_MAXLEN_OFFSET + WORD_FIELD_SIZE else 0)
        requested_timeout_ms = (
            int.from_bytes(payload[
                READ_TIMEOUT_OFFSET:READ_TIMEOUT_OFFSET + TIMEOUT_FIELD_SIZE],
                           'little')
            if len(payload) >= READ_TIMEOUT_OFFSET + TIMEOUT_FIELD_SIZE else 0)
        flag = (payload[READ_FLAG_OFFSET]
                if len(payload) >= READ_FLAG_OFFSET + 1 else 0)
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
                    chunk = b''
                if chunk:
                    self._trace_socket('tcp-rx', chunk)
                    data = chunk
                elif recv_returned and self._has_fileno(sock):
                    # Peer closed the socket: keep the address so a later
                    # Write reopens it instead of failing with 0x63.
                    self._close_socket(sock)
                    channel.sock = None
        channel.notify = bool(flag & 1) and not data
        if channel.notify:
            channel.notify_max_len = max_len
            channel.notify_count = 0
            channel.last_notify_at = 0.0
        body = (bytes([INSTR_READ, device, fields.get('echo') or 0])
                + len(data).to_bytes(WORD_FIELD_SIZE, 'little') + data)
        return self._answer(response, body)

    def _lan_write(self, response: MsbResponse, device: int, fields) -> Message:
        channel = self._get_channel(device)
        if channel is None:
            return self._error(response, RESPONSE_ERROR_NO_DEVICE)
        data = bytes(fields.get('payload') or b'')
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
                # Reopen a dead connection once and resend from the first
                # unsent byte rather than failing the whole operation.
                if reconnected or not self._reconnect_channel(channel):
                    self._close_channel(device)
                    return self._error(response, RESPONSE_ERROR_CONNECTION)
                reconnected = True
        if sent:
            self._trace_socket('tcp-tx', data[:sent])
        body = (bytes([INSTR_WRITE, device, fields.get('echo') or 0])
                + OPEN_SUBLEN + sent.to_bytes(WORD_FIELD_SIZE, 'little'))
        return self._answer(response, body)

    def _lan_close(self, response: MsbResponse, device: int, fields) -> Message:
        self._close_channel(device)
        body = bytes([INSTR_CLOSE, device, fields.get('echo') or 0, 0, 0])
        return self._answer(response, body)

    # -- helpers -----------------------------------------------------------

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
        size = channel.notify_max_len or NOTIFY_DEFAULT_MAX_LEN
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
                 type_byte: int = CMD_RESPONSE) -> Message:
        return response_message(response.msg_id or 0, body, type_byte)

    @staticmethod
    def _error(response: MsbResponse, type_byte: int) -> Message:
        return response_message(response.msg_id or 0, b'', type_byte)
