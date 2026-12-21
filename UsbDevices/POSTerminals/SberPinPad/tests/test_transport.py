import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from UsbDevices.POSTerminals.SberPinPad import transport as transport_module
from UsbDevices.POSTerminals.SberPinPad.frame import (
    ACK,
    ACK_BLOCK,
    BLOCK_FLAG,
    NAK,
    Message,
    encode,
)
from UsbDevices.POSTerminals.SberPinPad.transport import (
    TTY_ACM_PREFIX,
    USB_ID_IM20,
    USB_ID_LEGACY,
    MsbTransport,
    PinpadTimeoutError,
    find_pinpad_ports,
)


class FakeSerial:
    """Minimal stand-in for ``serial.Serial``."""

    def __init__(self, *args, **kwargs):
        self.written = bytearray()
        self.to_read = bytearray()

    def reset_input_buffer(self):
        self.to_read.clear()

    def write(self, data):
        self.written.extend(data)
        return len(data)

    def flush(self):
        pass

    def read(self, size):
        chunk = bytes(self.to_read[:size])
        del self.to_read[:size]
        return chunk

    def close(self):
        pass


class TestBlocks(unittest.TestCase):
    def make(self):
        with mock.patch.object(transport_module.serial, 'Serial', FakeSerial):
            return MsbTransport('/dev/fake')

    def test_send_multiblock_waits_ack_per_block(self):
        port = self.make()
        port._serial.to_read.extend(bytes([ACK_BLOCK, ACK]))
        port.send(Message(0, b'x' * 200))
        self.assertEqual(port._serial.written.count(bytes([0x02, 0x23])), 2)

    def test_receive_reassembles_blocks_and_acks_each(self):
        port = self.make()
        port._serial.to_read.extend(
            encode(Message(BLOCK_FLAG, b'a' * 10)) + encode(Message(1, b'b' * 5)))
        self.assertEqual(port.receive(timeout=1), Message(0, b'a' * 10 + b'b' * 5))
        self.assertEqual(bytes(port._serial.written), bytes([ACK_BLOCK, ACK]))

    def test_blocks_survive_a_receive_timeout(self):
        port = self.make()
        port._serial.to_read.extend(encode(Message(BLOCK_FLAG, b'a' * 10)))
        with self.assertRaises(PinpadTimeoutError):
            port.receive(timeout=0.05)
        port._serial.to_read.extend(encode(Message(1, b'b' * 5)))
        self.assertEqual(port.receive(timeout=0.2),
                         Message(0, b'a' * 10 + b'b' * 5))

    def test_send_resends_block_after_nak(self):
        port = self.make()
        port._serial.to_read.extend(bytes([NAK, ACK]))
        port.send(Message(0, b'abc'))
        tx = [bytes(port._serial.written[i:i + 2])
              for i in (0, len(port._serial.written) // 2)]
        self.assertEqual(tx, [bytes([0x02, 0x23])] * 2)


class TestNak(unittest.TestCase):
    def test_bad_frame_is_rejected_with_nak_and_resynced(self):
        with mock.patch.object(transport_module.serial, 'Serial', FakeSerial):
            port = MsbTransport('/dev/fake')
        answer = Message(0, b'\x00\x0e\x00\x01\x02\x03\x80\x35\x11')
        raw = bytearray(encode(answer))
        raw[5] ^= 0x01
        port._serial.to_read.extend(bytes(raw) + encode(answer))
        self.assertEqual(port.receive(timeout=1), answer)
        self.assertEqual(bytes(port._serial.written), bytes([NAK, ACK]))


class TestFindPinpadPorts(unittest.TestCase):
    def make_sysfs(self, root: Path, entries) -> Path:
        """Fake /sys/class/tty tree: entries = [(tty_name, vid, pid)]."""
        tty_root = root / 'sys' / 'class' / 'tty'
        tty_root.mkdir(parents=True)
        devices = {}
        for index, (name, vid, pid) in enumerate(entries):
            key = (vid, pid)
            if key not in devices:
                usb_device = root / 'sys' / 'devices' / f'3-{index}'
                usb_device.mkdir(parents=True)
                (usb_device / 'idVendor').write_text(f'{vid:04x}\n')
                (usb_device / 'idProduct').write_text(f'{pid:04x}\n')
                interface = usb_device / f'3-{index}:1.0'
                interface.mkdir()
                devices[key] = interface
            entry = tty_root / name
            entry.mkdir()
            (entry / 'device').symlink_to(devices[key], target_is_directory=True)
        return tty_root

    def test_default_ids_match_both_variants(self):
        with tempfile.TemporaryDirectory() as tmp:
            tty_root = self.make_sysfs(Path(tmp), [
                (f'{TTY_ACM_PREFIX}0', *USB_ID_IM20),
                (f'{TTY_ACM_PREFIX}1', *USB_ID_IM20),
                (f'{TTY_ACM_PREFIX}2', *USB_ID_LEGACY),
                (f'{TTY_ACM_PREFIX}3', 0x0403, 0x6001),
            ])
            self.assertEqual(
                find_pinpad_ports(tty_root=tty_root),
                [f'/dev/{TTY_ACM_PREFIX}0', f'/dev/{TTY_ACM_PREFIX}1',
                 f'/dev/{TTY_ACM_PREFIX}2'],
            )


if __name__ == '__main__':
    unittest.main()
