import socket
import unittest

from UsbDevices.POSTerminals.SberPinPad.commands import read_notify_message
from UsbDevices.POSTerminals.SberPinPad.frame import Message
from UsbDevices.POSTerminals.SberPinPad.mastercall import (
    DEVICE_LAN,
    INSTR_CLOSE,
    INSTR_OPEN,
    INSTR_READ,
    INSTR_WRITE,
    OPEN_PAYLOAD_MARKER,
    MasterCallHandler,
)
from UsbDevices.POSTerminals.SberPinPad.response import RUN_SCREEN, parse_response


def mastercall(instruction, device, payload=b'', msg_id=4, echo=0):
    content = (bytes([instruction, device, echo])
               + len(payload).to_bytes(2, 'little') + payload)
    data = (bytes([0xA0]) + len(content).to_bytes(2, 'little')
            + msg_id.to_bytes(4, 'little') + content)
    return parse_response(Message(0, data))


def open_payload(ip=(194, 54, 14, 89), port=700, timeout_ms=20000):
    return (OPEN_PAYLOAD_MARKER + bytes(ip) + port.to_bytes(2, 'little')
            + timeout_ms.to_bytes(4, 'little'))


class FakeSocket:
    def __init__(self, received=b''):
        self.sent = bytearray()
        self.to_recv = bytearray(received)
        self.timeout = None
        self.closed = False

    def settimeout(self, timeout):
        self.timeout = timeout

    def send(self, data):
        self.sent.extend(data)
        return len(data)

    def recv(self, size):
        chunk = bytes(self.to_recv[:size])
        del self.to_recv[:size]
        return chunk

    def close(self):
        self.closed = True


class TestLanSequence(unittest.TestCase):
    def test_open_write_read_close(self):
        created = []

        def factory(address, timeout=None):
            sock = FakeSocket(b'RESP')
            created.append(sock)
            return sock

        handler = MasterCallHandler(socket_factory=factory)
        reply = handler.handle(mastercall(INSTR_OPEN, DEVICE_LAN, open_payload()))
        self.assertEqual(reply.data[7:], bytes.fromhex('01 19 00 02 00 03 00'))
        reply = handler.handle(mastercall(INSTR_WRITE, DEVICE_LAN, b'ABC'))
        self.assertEqual(bytes(created[0].sent), b'ABC')
        reply = handler.handle(mastercall(INSTR_READ, DEVICE_LAN, b'\x04\x00\x20\x4e\x00\x00'))
        self.assertEqual(reply.data[7:], bytes.fromhex('02 19 00 04 00') + b'RESP')
        handler.handle(mastercall(INSTR_CLOSE, DEVICE_LAN, b''))
        self.assertTrue(created[0].closed)

    def test_read_with_zero_timeout_polls_instead_of_waiting(self):
        created = []

        def factory(address, timeout=None):
            sock = FakeSocket()
            created.append(sock)
            return sock

        handler = MasterCallHandler(socket_factory=factory)
        handler.handle(mastercall(INSTR_OPEN, DEVICE_LAN, open_payload()))
        handler.handle(mastercall(INSTR_READ, DEVICE_LAN, b'\x39\x26\x00\x00\x00\x00\x01'))
        self.assertEqual(created[0].timeout, 0.1)

    def test_async_read_with_real_socketpair(self):
        left, right = socket.socketpair()
        try:
            handler = MasterCallHandler(
                socket_factory=lambda address, timeout=None: left,
                notify_interval_ms=0)
            handler.handle(mastercall(INSTR_OPEN, DEVICE_LAN, open_payload()))
            reply = handler.handle(mastercall(
                INSTR_READ, DEVICE_LAN, b'\x39\x26\x00\x00\x00\x00\x01'))
            self.assertEqual(reply.data[7:], bytes.fromhex('02 19 00 00 00'))
            self.assertEqual(handler.poll_notifications(), [])

            right.sendall(b'BANK')
            notes = handler.poll_notifications()
            self.assertEqual(len(notes), 1)
            self.assertEqual(notes[0].data.hex(' '),
                             'a8 07 00 00 00 00 00 02 19 00 02 00 04 00')
            reply = handler.handle(mastercall(
                INSTR_READ, DEVICE_LAN, b'\x39\x26\x2c\x01\x00\x00\x00'))
            self.assertEqual(reply.data[7:], bytes.fromhex('02 19 00 04 00') + b'BANK')
        finally:
            handler.close()
            right.close()

    def test_write_reconnect_resumes_from_unsent_offset(self):
        created = []

        class PartialSocket(FakeSocket):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def send(self, data):
                self.calls += 1
                if self.calls == 1:
                    self.sent.extend(data[:2])
                    return 2
                raise OSError('broken pipe')

        def factory(address, timeout=None):
            sock = PartialSocket() if not created else FakeSocket()
            created.append(sock)
            return sock

        handler = MasterCallHandler(socket_factory=factory)
        handler.handle(mastercall(INSTR_OPEN, DEVICE_LAN, open_payload()))
        reply = handler.handle(mastercall(INSTR_WRITE, DEVICE_LAN, b'ABCDE'))
        self.assertEqual(reply.data[12:14], (5).to_bytes(2, 'little'))
        self.assertEqual(bytes(created[1].sent), b'CDE')


class TestOtherRequests(unittest.TestCase):
    def test_run_screen_answers_continue(self):
        content = b'\x01\x02'
        data = (bytes([RUN_SCREEN]) + len(content).to_bytes(2, 'little')
                + (10).to_bytes(4, 'little') + content)
        handler = MasterCallHandler(socket_factory=lambda *a, **k: FakeSocket())
        reply = handler.handle(parse_response(Message(0, data)))
        self.assertEqual(reply.data.hex(' '), '00 04 00 0a 00 00 80 09 20 00 00')


if __name__ == '__main__':
    unittest.main()
