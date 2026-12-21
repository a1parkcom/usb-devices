import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from UsbDevices.POSTerminals.SberPinPad import transport as transport_module
from UsbDevices.POSTerminals.SberPinPad.frame import (
    ACK,
    NAK,
    Message,
    block_ack,
    encode,
)
from UsbDevices.POSTerminals.SberPinPad.transport import (
    MsbTransport,
    PinpadProtocolError,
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


class TestTrace(unittest.TestCase):
    def make(self, trace):
        with mock.patch.object(transport_module.serial, 'Serial', FakeSerial):
            return MsbTransport('/dev/fake', trace=trace)

    def test_send_traces_frame(self):
        seen = []
        port = self.make(lambda direction, raw: seen.append((direction, raw)))
        port._serial.to_read.extend(bytes([ACK]))
        message = Message(0, b'\x50\x00\x00')
        port.send(message)
        self.assertEqual(seen, [('tx', encode(message))])

    def test_receive_traces_frame(self):
        seen = []
        port = self.make(lambda direction, raw: seen.append((direction, raw)))
        answer = Message(0, b'\x00\x0e\x00\x01\x02\x03\x80\x35\x11')
        port._serial.to_read.extend(encode(answer))
        self.assertEqual(port.receive(timeout=1), answer)
        self.assertEqual(seen, [('rx', encode(answer))])
        self.assertEqual(bytes(port._serial.written), bytes([ACK]))

    def test_receive_traces_exact_wire_bytes(self):
        seen = []
        port = self.make(lambda direction, raw: seen.append((direction, raw)))
        answer = Message(0, b'\x00\x0e\x00\x01\x02\x03\x80\x35\x11')
        raw = encode(answer)
        # The trace must show the bytes as sent, not a re-encoding: drop the
        # base64 padding from the wire frame (decode tolerates it).
        raw = raw[:2] + raw[2:-1].rstrip(b'=') + raw[-1:]
        port._serial.to_read.extend(raw)
        self.assertEqual(port.receive(timeout=1), answer)
        self.assertEqual(seen, [('rx', raw)])

    def test_no_trace_by_default(self):
        port = self.make(None)
        port._serial.to_read.extend(bytes([ACK]))
        port.send(Message(0, b''))
        self.assertIsNone(port.trace)


class TestBlocks(unittest.TestCase):
    def make(self, trace=None):
        with mock.patch.object(transport_module.serial, 'Serial', FakeSerial):
            return MsbTransport('/dev/fake', trace=trace)

    def test_split_blocks(self):
        from UsbDevices.POSTerminals.SberPinPad.frame import split_blocks
        self.assertEqual(split_blocks(b''), [(0, b'')])
        self.assertEqual(split_blocks(b'a' * 180), [(0, b'a' * 180)])
        self.assertEqual(
            split_blocks(b'a' * 200),
            [(0x80, b'a' * 180), (1, b'a' * 20)],
        )

    def test_send_multiblock_waits_ack_per_block(self):
        seen = []
        port = self.make(lambda direction, raw: seen.append((direction, raw)))
        port._serial.to_read.extend(bytes([0x06, ACK]))
        port.send(Message(0, b'x' * 200))
        self.assertEqual([direction for direction, _ in seen], ['tx', 'tx'])
        first = seen[0][1]
        second = seen[1][1]
        self.assertEqual(first[:2], b'\x02#')
        # Block types are inside the base64 payload: 0x80 then final 1.
        from UsbDevices.POSTerminals.SberPinPad.frame import decode
        self.assertEqual(decode(first).type, 0x80)
        self.assertEqual(decode(second).type, 1)
        self.assertEqual(decode(second).data, b'x' * 20)

    def test_receive_reassembles_blocks_and_acks_each(self):
        port = self.make(None)
        port._serial.to_read.extend(
            encode(Message(0x80, b'a' * 10)) + encode(Message(1, b'b' * 5)))
        self.assertEqual(port.receive(timeout=1), Message(0, b'a' * 10 + b'b' * 5))
        self.assertEqual(bytes(port._serial.written), bytes([0x06, ACK]))

    def test_blocks_survive_a_receive_timeout(self):
        # The pinpad sends the two halves of a MasterCall Write with a
        # small gap; a receive(0.2) deadline can expire between them.
        port = self.make(None)
        port._serial.to_read.extend(encode(Message(0x80, b'a' * 10)))
        with self.assertRaises(PinpadTimeoutError):
            port.receive(timeout=0.05)
        port._serial.to_read.extend(encode(Message(1, b'b' * 5)))
        self.assertEqual(port.receive(timeout=0.2),
                         Message(0, b'a' * 10 + b'b' * 5))
        self.assertEqual(bytes(port._serial.written), bytes([0x06, ACK]))

    def test_stale_partial_blocks_are_dropped(self):
        port = self.make(None)
        port._serial.to_read.extend(encode(Message(0x80, b'old')))
        with self.assertRaises(PinpadTimeoutError):
            port.receive(timeout=0.05)
        port._block_deadline = time.monotonic() - 1
        port._serial.to_read.extend(encode(Message(1, b'new')))
        self.assertEqual(port.receive(timeout=0.2), Message(0, b'new'))

    def test_send_resends_block_after_nak(self):
        seen = []
        port = self.make(lambda direction, raw: seen.append((direction, raw)))
        port._serial.to_read.extend(bytes([NAK, ACK]))
        port.send(Message(0, b'abc'))
        self.assertEqual([d for d, _ in seen], ['tx', 'nak', 'tx'])
        self.assertEqual(seen[0][1], seen[2][1])

    def test_send_gives_up_after_repeated_naks(self):
        port = self.make(None)
        port._serial.to_read.extend(bytes([NAK] * 8))
        with self.assertRaises(PinpadProtocolError):
            port.send(Message(0, b'abc'))


class TestNak(unittest.TestCase):
    def make(self, trace=None):
        with mock.patch.object(transport_module.serial, 'Serial', FakeSerial):
            return MsbTransport('/dev/fake', trace=trace)

    def test_bad_frame_is_rejected_with_nak_and_resynced(self):
        seen = []
        port = self.make(lambda direction, raw: seen.append((direction, raw)))
        answer = Message(0, b'\x00\x0e\x00\x01\x02\x03\x80\x35\x11')
        raw = bytearray(encode(answer))
        raw[5] ^= 0x01  # corrupt CRC
        port._serial.to_read.extend(bytes(raw) + encode(answer))
        self.assertEqual(port.receive(timeout=1), answer)
        self.assertEqual(bytes(port._serial.written),
                         bytes([NAK, block_ack(0)]))
        self.assertIn(('bad-frame', bytes(raw)), seen)
        self.assertIn(('nak', bytes([NAK])), seen)


class TestFindPinpadPorts(unittest.TestCase):
    def make_sysfs(self, root: Path, entries) -> Path:
        """Fake /sys/class/tty tree: entries = [(tty_name, vid, pid)]."""
        tty_root = root / 'sys' / 'class' / 'tty'
        tty_root.mkdir(parents=True)
        devices = {}
        for index, (name, vid, pid) in enumerate(entries):
            key = (vid, pid)
            if key not in devices:
                # Real sysfs: tty device -> USB interface dir, idVendor lives
                # in the parent USB device dir.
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
                ('ttyACM0', 0x2FB8, 0x110C),   # IM20, new USB id
                ('ttyACM1', 0x2FB8, 0x110C),
                ('ttyUSB0', 0x1234, 0x0101),   # IM20, legacy USB id
                ('ttyACM2', 0x0403, 0x6001),   # unrelated serial adapter
            ])
            self.assertEqual(find_pinpad_ports(tty_root=tty_root),
                             ['/dev/ttyACM0', '/dev/ttyACM1', '/dev/ttyUSB0'])

    def test_explicit_vid_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            tty_root = self.make_sysfs(Path(tmp), [
                ('ttyACM0', 0x2FB8, 0x110C),
                ('ttyACM1', 0x1234, 0x0101),
            ])
            self.assertEqual(
                find_pinpad_ports(0x1234, 0x0101, tty_root=tty_root),
                ['/dev/ttyACM1'],
            )

    def test_missing_tty_root(self):
        self.assertEqual(find_pinpad_ports(tty_root=Path('/nonexistent')), [])


if __name__ == '__main__':
    unittest.main()
