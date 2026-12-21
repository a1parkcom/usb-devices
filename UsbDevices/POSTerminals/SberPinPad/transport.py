"""Serial transport and USB discovery for Sberbank pinpads."""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

import serial

from .frame import ACK, FrameReader, Message, encode

USB_VID = 0x1234
USB_PID = 0x0101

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


def find_pinpad_ports(vid: int = USB_VID, pid: int = USB_PID) -> list[str]:
    """Return tty devices belonging to the given USB vendor/product id.

    Both ``ttyACM*`` (CDC ACM) and ``ttyUSB*`` (vendor serial) are supported;
    the IM20 exposes two CDC ACM interfaces, so more than one port may match
    the same device.
    """
    ports: list[str] = []
    tty_root = Path('/sys/class/tty')
    if not tty_root.is_dir():
        return ports
    for entry in tty_root.iterdir():
        if not entry.name.startswith(('ttyACM', 'ttyUSB')):
            continue
        device = entry / 'device'
        if not device.exists():
            continue
        for parent in device.resolve().parents:
            vendor_file = parent / 'idVendor'
            if not vendor_file.exists():
                continue
            try:
                vendor = int(vendor_file.read_text().strip(), 16)
                product = int((parent / 'idProduct').read_text().strip(), 16)
            except (OSError, ValueError):
                break
            if vendor == vid and product == pid:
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
        raw = encode(message)
        self._trace('tx', raw)
        with self._write_lock:
            self._serial.write(raw)
            self._serial.flush()
        if wait_ack:
            self._wait_ack(self.timeout if timeout is None else timeout)

    def _wait_ack(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = self._serial.read(1)
            if not chunk:
                continue
            if chunk[0] == ACK:
                return
            self._reader.feed(chunk)
        raise PinpadTimeoutError('pinpad did not acknowledge the request')

    def receive(self, timeout: float | None = None) -> Message:
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while time.monotonic() < deadline:
            for raw, message in self._reader.feed_frames(self._serial.read(256)):
                with self._write_lock:
                    self._serial.write(bytes([ACK]))
                    self._serial.flush()
                self._trace('rx', raw)
                return message
        raise PinpadTimeoutError('pinpad did not send a response')

    def close(self) -> None:
        self._serial.close()
