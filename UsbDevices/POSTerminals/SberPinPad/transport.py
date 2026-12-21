"""Serial transport and USB discovery for Sberbank pinpads."""
from __future__ import annotations

import termios
import threading
import time
from collections.abc import Callable
from pathlib import Path

import serial

from .frame import (
    BLOCK_ACKS,
    MAX_BLOCK_RETRIES,
    NAK,
    FrameReader,
    Message,
    block_ack,
    encode,
    is_final_block,
    split_blocks,
)

#: Legacy USB id of the IM20 pinpad.
USB_ID_LEGACY = (0x1234, 0x0101)
#: USB id of the IM20 pinpad in its native mode.
USB_ID_IM20 = (0x2FB8, 0x110C)
#: USB ids of Sberbank pinpads speaking Pilot MSB.  The same hardware
#: enumerates with either id depending on firmware/mode.
PINPAD_USB_IDS = frozenset({USB_ID_LEGACY, USB_ID_IM20})

#: Prefix of the CDC ACM ports exposed by the pinpad.
TTY_ACM_PREFIX = 'ttyACM'
#: Called with ``('tx'|'rx', raw_frame)`` for every frame on the wire.
TraceFunc = Callable[[str, bytes], None]

#: How long a partially received multi-block message is kept between blocks.
#: A ``receive(0.2)`` deadline can expire mid-message; the buffer survives it.
BLOCK_ASSEMBLY_TIMEOUT = 2.0


class PinpadError(Exception):
    """Base error for pinpad communication."""


class PinpadNotFoundError(PinpadError):
    """No Sberbank pinpad was found on the USB bus."""


class PinpadTimeoutError(PinpadError):
    """The pinpad did not answer in time."""


class PinpadProtocolError(PinpadError):
    """The pinpad answered with an unexpected message."""


class PinpadBusyError(PinpadError):
    """Another operation is already running on this pinpad."""


def find_pinpad_ports(vid: int | None = None, pid: int | None = None,
                      usb_ids=None, tty_root=None) -> list[str]:
    """Return tty devices belonging to Sberbank pinpads.

    Matches every id in :data:`PINPAD_USB_IDS` unless ``vid``/``pid`` or
    ``usb_ids`` are given.  Only CDC ACM ports (``ttyACM*``) are considered;
    one device may expose several ports.  ``tty_root`` is for tests.
    """
    if usb_ids is not None:
        ids = frozenset(usb_ids)
    elif vid is not None and pid is not None:
        ids = frozenset({(vid, pid)})
    else:
        ids = PINPAD_USB_IDS
    ports: list[str] = []
    root = Path(tty_root) if tty_root is not None else Path('/sys/class/tty')
    if not root.is_dir():
        return ports
    for entry in root.iterdir():
        if not entry.name.startswith(TTY_ACM_PREFIX):
            continue
        device = entry / 'device'
        if not device.exists():
            continue
        resolved = device.resolve()
        for parent in (resolved, *resolved.parents):
            vendor_file = parent / 'idVendor'
            if not vendor_file.exists():
                continue
            try:
                vendor = int(vendor_file.read_text().strip(), 16)
                product = int((parent / 'idProduct').read_text().strip(), 16)
            except (OSError, ValueError):
                break
            if (vendor, product) in ids:
                ports.append('/dev/' + entry.name)
            break
    ports.sort()
    return ports


class MsbTransport:
    """Byte-level MSB transport over a serial port."""

    def __init__(self, port: str, baudrate: int = 115200, timeout: float = 10.0,
                 trace: TraceFunc | None = None):
        self.port = port
        self.timeout = timeout
        self.trace = trace
        self._serial = serial.Serial(
            port, baudrate=baudrate, timeout=0.05, write_timeout=timeout
        )
        self._serial.reset_input_buffer()
        self._reader = FrameReader()
        self._write_lock = threading.Lock()
        # Blocks are assembled across receive() calls; timeouts keep them.
        self._pending_blocks: list[bytes] = []
        self._block_deadline: float | None = None

    def _trace(self, direction: str, raw: bytes) -> None:
        if self.trace is not None:
            self.trace(direction, raw)

    def send(self, message: Message, wait_ack: bool = True,
             timeout: float | None = None) -> None:
        """Send a message, splitting it into blocks and retrying on NAK."""
        effective_timeout = self.timeout if timeout is None else timeout
        with self._write_lock:
            for type_byte, chunk in split_blocks(message.data):
                raw = encode(Message(type_byte, chunk))
                for attempt in range(MAX_BLOCK_RETRIES + 1):
                    self._trace('tx', raw)
                    self._serial.write(raw)
                    self._serial.flush()
                    if not wait_ack:
                        break
                    if self._wait_ack(effective_timeout) != 'nak':
                        break
                    self._trace('nak', bytes([NAK]))
                else:
                    raise PinpadProtocolError(
                        f'pinpad rejected block {type_byte:#04x} '
                        f'{MAX_BLOCK_RETRIES} times')

    def _wait_ack(self, timeout: float) -> str | None:
        """Wait for an ACK; return ``'nak'`` if the block must be resent."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = self._serial.read(1)
            if not chunk:
                continue
            if chunk[0] in BLOCK_ACKS:
                return None
            if chunk[0] == NAK:
                return 'nak'
            self._reader.feed(chunk)
        raise PinpadTimeoutError('pinpad did not acknowledge the request')

    def receive(self, timeout: float | None = None) -> Message:
        """Receive a message, reassembling blocks and NAKing corrupt frames."""
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while time.monotonic() < deadline:
            # Drop a half-finished message only after its own deadline,
            # before any new frames are attached to it.
            if (self._pending_blocks and self._block_deadline is not None
                    and time.monotonic() > self._block_deadline):
                self._trace('block-timeout', bytes([len(self._pending_blocks)]))
                self._pending_blocks = []
                self._block_deadline = None
            frames, corrupt = self._reader.feed_frames_detailed(
                self._serial.read(256))
            with self._write_lock:
                for raw in corrupt:
                    self._trace('bad-frame', raw)
                    self._trace('nak', bytes([NAK]))
                    self._serial.write(bytes([NAK]))
                    self._serial.flush()
                for raw, frame in frames:
                    self._serial.write(bytes([block_ack(frame.type)]))
                    self._serial.flush()
                    self._trace('rx', raw)
                    if is_final_block(frame.type):
                        data = b''.join(self._pending_blocks) + frame.data
                        self._pending_blocks = []
                        self._block_deadline = None
                        return Message(0, data)
                    self._pending_blocks.append(frame.data)
                    self._block_deadline = (
                        time.monotonic() + BLOCK_ASSEMBLY_TIMEOUT)
        raise PinpadTimeoutError('pinpad did not send a response')

    def reset(self) -> None:
        """Drop half-finished frames and bytes left from a failed operation."""
        self._pending_blocks = []
        self._block_deadline = None
        self._reader = FrameReader()
        try:
            self._serial.reset_input_buffer()
        except (OSError, ValueError, termios.error, serial.SerialException):
            pass

    @property
    def is_open(self) -> bool:
        """False once the USB CDC port has been disconnected."""
        return bool(getattr(self._serial, 'is_open', True))

    def close(self) -> None:
        self._pending_blocks = []
        self._block_deadline = None
        self._serial.close()
