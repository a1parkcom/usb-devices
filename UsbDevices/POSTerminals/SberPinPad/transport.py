"""Serial transport and USB discovery for Sberbank pinpads."""
from __future__ import annotations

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

USB_VID = 0x1234
USB_PID = 0x0101

#: USB ids of Sberbank pinpads speaking Pilot MSB.  The same IM20 hardware
#: enumerates as ``1234:0101`` or ``2fb8:110c`` depending on firmware/mode.
PINPAD_USB_IDS = frozenset({(0x1234, 0x0101), (0x2FB8, 0x110C)})

#: Called with ``('tx'|'rx', raw_frame)`` for every frame on the wire.
TraceFunc = Callable[[str, bytes], None]


class PinpadError(Exception):
    """Base error for pinpad communication."""


class PinpadNotFoundError(PinpadError):
    """No Sberbank pinpad was found on the USB bus."""


class PinpadTimeoutError(PinpadError):
    """The pinpad did not answer in time."""


class PinpadProtocolError(PinpadError):
    """The pinpad answered with an unexpected message."""


def find_pinpad_ports(vid: int | None = None, pid: int | None = None,
                      usb_ids=None, tty_root=None) -> list[str]:
    """Return tty devices belonging to Sberbank pinpads.

    By default every id in :data:`PINPAD_USB_IDS` matches; pass ``vid``/``pid``
    or ``usb_ids`` to look for a specific device instead.  Both ``ttyACM*``
    (CDC ACM) and ``ttyUSB*`` (vendor serial) are supported; the IM20 exposes
    two CDC ACM interfaces, so more than one port may match the same device.
    ``tty_root`` exists for tests (fake sysfs tree).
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
        if not entry.name.startswith(('ttyACM', 'ttyUSB')):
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

    def _trace(self, direction: str, raw: bytes) -> None:
        if self.trace is not None:
            self.trace(direction, raw)

    def send(self, message: Message, wait_ack: bool = True,
             timeout: float | None = None) -> None:
        """Send a logical message, splitting it into frame blocks if needed.

        A NAK from the pinpad asks us to resend the last block
        (``tspSendFrameMSB`` in ``upnixmn.out``), so each block may be
        written more than once.
        """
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
        """Wait for a block acknowledgement.

        Returns ``None`` for a positive acknowledgement and ``'nak'`` when
        the pinpad asks for a retransmission.  Other bytes between frames
        are buffered as possible unsolicited frames.
        """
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
        """Receive a logical message, reassembling frame blocks if needed.

        Corrupt frames are acknowledged with a NAK so the pinpad can
        retransmit them instead of leaving the operation hanging.
        """
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        blocks: list[bytes] = []
        while time.monotonic() < deadline:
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
                        return Message(0, b''.join(blocks) + frame.data)
                    blocks.append(frame.data)
        raise PinpadTimeoutError('pinpad did not send a response')

    def close(self) -> None:
        self._serial.close()
