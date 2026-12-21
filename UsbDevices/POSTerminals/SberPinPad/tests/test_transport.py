import unittest
from unittest import mock

from UsbDevices.POSTerminals.SberPinPad import transport as transport_module
from UsbDevices.POSTerminals.SberPinPad.frame import ACK, Message, encode
from UsbDevices.POSTerminals.SberPinPad.transport import MsbTransport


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


if __name__ == '__main__':
    unittest.main()
