import socket
import unittest

from UsbDevices.POSTerminals.SberPinPad.commands import (
    read_notify_message,
    response_message,
)
from UsbDevices.POSTerminals.SberPinPad.frame import Message
from UsbDevices.POSTerminals.SberPinPad.mastercall import MasterCallHandler
from UsbDevices.POSTerminals.SberPinPad.response import parse_response

# Live frame right after the payment command (PAX IM20, 2fb8:110c):
# MasterCall Open Lan to 194.54.14.89:700, timeout 20000 ms, msgId 4.
OPEN_DATA = bytes.fromhex(
    'a0 11 00 04 00 00 00 01 19 00 0c 00 09 00 c2 36 0e 59 bc 02 20 4e 00 00'
)


def mastercall(instruction, device, payload=b'', msg_id=4, echo=0):
    content = (bytes([instruction, device, echo])
               + len(payload).to_bytes(2, 'little') + payload)
    data = (b'\xa0' + len(content).to_bytes(2, 'little')
            + msg_id.to_bytes(4, 'little') + content)
    return parse_response(Message(0, data))


def open_payload(ip=(194, 54, 14, 89), port=700, timeout_ms=20000):
    return (b'\x09\x00' + bytes(ip) + port.to_bytes(2, 'little')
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


class TestResponseMessage(unittest.TestCase):
    def test_echoes_msg_id_with_high_bit(self):
        message = response_message(4, b'\x01\x02')
        self.assertEqual(message.data.hex(' '),
                         '00 02 00 04 00 00 80 01 02')

    def test_error_type_and_empty_body(self):
        message = response_message(4, b'', type_byte=0x63)
        self.assertEqual(message.data.hex(' '), '63 00 00 04 00 00 80')

    def test_read_notify_message_bytes(self):
        # CommsReadNotifyHandler::GetNotify: type A8, msgId 0, body
        # [Read][device][0][02 00][count LE].
        message = read_notify_message(0x19, 0x1234)
        self.assertEqual(message.data.hex(' '),
                         'a8 07 00 00 00 00 00 02 19 00 02 00 34 12')

    def test_read_notify_message_clamps_negative_count(self):
        message = read_notify_message(0x19, -1)
        self.assertEqual(message.data[-2:], b'\xff\xff')


class TestLanOpen(unittest.TestCase):
    def make_handler(self, received=b''):
        created = []

        def factory(address, timeout=None):
            sock = FakeSocket(received)
            created.append((address, timeout, sock))
            return sock

        return MasterCallHandler(socket_factory=factory), created

    def test_live_open_frame_parsed(self):
        response = parse_response(Message(0, OPEN_DATA))
        self.assertEqual(response.msg_id, 4)
        self.assertEqual(response.fields['instruction'], 1)
        self.assertEqual(response.fields['device'], 0x19)
        self.assertEqual(response.fields['payload'],
                         bytes.fromhex('09 00 c2 36 0e 59 bc 02 20 4e 00 00'))

    def test_open_sb_pilot_variant(self):
        # Connected (status 3) and not high-speed (hs 0): what sb_pilot
        # computes for a serial/USB CDC link.
        handler, created = self.make_handler()
        reply = handler.handle(parse_response(Message(0, OPEN_DATA)))
        self.assertEqual(reply.data.hex(' '),
                         '00 07 00 04 00 00 80 01 19 00 02 00 03 00')
        self.assertEqual(created[0][0], ('194.54.14.89', 700))
        self.assertEqual(created[0][1], 20.0)

    def test_open_status_and_hs_are_configurable(self):
        handler, _ = self.make_handler()
        handler = MasterCallHandler(socket_factory=handler._factory,
                                    open_status=2, hs_flag=4)
        reply = handler.handle(parse_response(Message(0, OPEN_DATA)))
        self.assertEqual(reply.data.hex(' '),
                         '00 07 00 04 00 00 80 01 19 00 02 00 02 04')

    def test_open_status_out_of_range_rejected(self):
        with self.assertRaises(ValueError):
            MasterCallHandler(open_status=0x100)

    def test_open_java_variant(self):
        handler, created = self.make_handler()
        handler.open_variant = 'java'
        # Rebuild with the variant to also exercise the constructor check.
        handler = MasterCallHandler(socket_factory=handler._factory,
                                      open_variant='java')
        reply = handler.handle(parse_response(Message(0, OPEN_DATA)))
        self.assertEqual(reply.data.hex(' '),
                         '00 05 00 04 00 00 80 01 19 00 00 00')

    def test_open_failure_is_type_63(self):
        def failing(address, timeout=None):
            raise OSError('no route to host')

        handler = MasterCallHandler(socket_factory=failing)
        reply = handler.handle(parse_response(Message(0, OPEN_DATA)))
        self.assertEqual(reply.data.hex(' '), '63 00 00 04 00 00 80')

    def test_invalid_variant_rejected(self):
        with self.assertRaises(ValueError):
            MasterCallHandler(open_variant='bogus')


class TestLanSequence(unittest.TestCase):
    def test_open_write_read_close(self):
        created = []

        def factory(address, timeout=None):
            sock = FakeSocket(b'RESP')
            created.append(sock)
            return sock

        handler = MasterCallHandler(socket_factory=factory)
        reply = handler.handle(mastercall(1, 0x19, open_payload(), msg_id=4))
        self.assertEqual(reply.data[7:], bytes.fromhex('01 19 00 02 00 03 00'))

        reply = handler.handle(mastercall(3, 0x19, b'ABC', msg_id=5))
        self.assertEqual(reply.data.hex(' '),
                         '00 07 00 05 00 00 80 03 19 00 02 00 03 00')
        self.assertEqual(bytes(created[0].sent), b'ABC')

        payload = (4).to_bytes(2, 'little') + (20000).to_bytes(4, 'little')
        reply = handler.handle(mastercall(2, 0x19, payload, msg_id=6))
        self.assertEqual(reply.data.hex(' '),
                         '00 09 00 06 00 00 80 02 19 00 04 00 52 45 53 50')

        reply = handler.handle(mastercall(4, 0x19, b'', msg_id=7))
        self.assertEqual(reply.data.hex(' '),
                         '00 05 00 07 00 00 80 04 19 00 00 00')
        self.assertTrue(created[0].closed)

    def _open_handler(self, received=b''):
        created = []

        def factory(address, timeout=None):
            sock = FakeSocket(received)
            created.append(sock)
            return sock

        handler = MasterCallHandler(socket_factory=factory)
        handler.handle(mastercall(1, 0x19, open_payload(), msg_id=4))
        return handler, created[0]

    @staticmethod
    def _read_payload(max_len=9945, timeout_ms=0, flag=0):
        return (max_len.to_bytes(2, 'little')
                + timeout_ms.to_bytes(4, 'little') + bytes([flag]))

    def test_read_with_zero_timeout_polls_instead_of_waiting(self):
        # Live trace: a later Read carries timeout=0, flag=1.  It must be
        # answered after a short poll, not after the 20 s Open timeout.
        handler, sock = self._open_handler()
        reply = handler.handle(mastercall(
            2, 0x19, self._read_payload(timeout_ms=0, flag=1), msg_id=8))
        self.assertEqual(sock.timeout, 0.1)
        self.assertEqual(reply.data.hex(' '),
                         '00 05 00 08 00 00 80 02 19 00 00 00')

    def test_read_with_zero_timeout_returns_available_data(self):
        handler, sock = self._open_handler(b'OK')
        reply = handler.handle(mastercall(
            2, 0x19, self._read_payload(timeout_ms=0, flag=1), msg_id=9))
        self.assertEqual(sock.timeout, 0.1)
        self.assertEqual(reply.data.hex(' '),
                         '00 07 00 09 00 00 80 02 19 00 02 00 4f 4b')

    def test_read_with_explicit_timeout_keeps_it(self):
        handler, sock = self._open_handler()
        sock.to_recv = bytearray(b'X')
        reply = handler.handle(mastercall(
            2, 0x19, self._read_payload(timeout_ms=300), msg_id=10))
        self.assertEqual(sock.timeout, 0.3)
        self.assertEqual(reply.data[7:], bytes.fromhex('02 19 00 01 00 58'))

    def test_read_socket_timeout_returns_empty_body(self):
        class TimingOutSocket(FakeSocket):
            def recv(self, size):
                raise socket.timeout('timed out')

        def factory(address, timeout=None):
            return TimingOutSocket()

        handler = MasterCallHandler(socket_factory=factory)
        handler.handle(mastercall(1, 0x19, open_payload(), msg_id=4))
        reply = handler.handle(mastercall(
            2, 0x19, self._read_payload(timeout_ms=0, flag=1), msg_id=11))
        self.assertEqual(reply.data.hex(' '),
                         '00 05 00 0b 00 00 80 02 19 00 00 00')

    def test_async_read_announces_arriving_bytes_then_read_drains(self):
        handler, sock = self._open_handler()
        handler.notify_interval_ms = 0
        # flag=1 with nothing available registers the async notification.
        reply = handler.handle(mastercall(
            2, 0x19, self._read_payload(timeout_ms=0, flag=1), msg_id=8))
        self.assertEqual(reply.data[7:], bytes.fromhex('02 19 00 00 00'))
        self.assertEqual(handler.poll_notifications(), [])

        sock.to_recv.extend(b'HELLO')
        notes = handler.poll_notifications()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].data.hex(' '),
                         'a8 07 00 00 00 00 00 02 19 00 02 00 05 00')

        # The pinpad now fetches the announced bytes with a normal Read.
        reply = handler.handle(mastercall(
            2, 0x19, self._read_payload(timeout_ms=300, flag=0), msg_id=9))
        self.assertEqual(reply.data[7:],
                         bytes.fromhex('02 19 00 05 00') + b'HELLO')
        self.assertEqual(handler.poll_notifications(), [])

    def test_async_notification_throttle_and_max_count(self):
        handler, sock = self._open_handler()
        # Default 400 ms throttle: no second notification immediately.
        handler.handle(mastercall(
            2, 0x19, self._read_payload(timeout_ms=0, flag=1), msg_id=8))
        sock.to_recv.extend(b'AB')
        first = handler.poll_notifications()
        self.assertEqual(len(first), 1)
        self.assertEqual(handler.poll_notifications(), [])
        handler.notify_interval_ms = 0
        self.assertEqual(len(handler.poll_notifications()), 1)

        handler.notify_max_count = 2
        notes = handler.poll_notifications()
        self.assertEqual(notes, [])
        self.assertFalse(handler._channels[0x19].notify)

    def test_write_reconnects_once_after_send_failure(self):
        calls = []

        class DeadSocket(FakeSocket):
            def send(self, data):
                raise OSError('connection reset by peer')

        def factory(address, timeout=None):
            calls.append(address)
            return DeadSocket() if len(calls) == 1 else FakeSocket()

        handler = MasterCallHandler(socket_factory=factory)
        handler.handle(mastercall(1, 0x19, open_payload(), msg_id=4))
        reply = handler.handle(mastercall(3, 0x19, b'ABCDE', msg_id=5))
        self.assertEqual(reply.data.hex(' '),
                         '00 07 00 05 00 00 80 03 19 00 02 00 05 00')
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])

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
        handler.handle(mastercall(1, 0x19, open_payload(), msg_id=4))
        reply = handler.handle(mastercall(3, 0x19, b'ABCDE', msg_id=5))
        self.assertEqual(reply.data[12:14], (5).to_bytes(2, 'little'))
        self.assertEqual(bytes(created[1].sent), b'CDE')

    def test_write_still_63_when_reconnect_fails(self):
        calls = []

        class DeadSocket(FakeSocket):
            def send(self, data):
                raise OSError('connection reset by peer')

        def factory(address, timeout=None):
            calls.append(address)
            if len(calls) == 1:
                return DeadSocket()
            raise OSError('no route to host')

        handler = MasterCallHandler(socket_factory=factory)
        handler.handle(mastercall(1, 0x19, open_payload(), msg_id=4))
        reply = handler.handle(mastercall(3, 0x19, b'ABC', msg_id=5))
        self.assertEqual(reply.data.hex(' '), '63 00 00 05 00 00 80')
        self.assertEqual(len(calls), 2)

    def test_socket_trace_reports_tcp_bytes(self):
        seen = []

        def factory(address, timeout=None):
            return FakeSocket(b'RESP')

        handler = MasterCallHandler(
            socket_factory=factory,
            socket_trace=lambda direction, raw: seen.append((direction, raw)))
        handler.handle(mastercall(1, 0x19, open_payload(), msg_id=4))
        handler.handle(mastercall(3, 0x19, b'ABC', msg_id=5))
        handler.handle(mastercall(
            2, 0x19, (4).to_bytes(2, 'little') + (300).to_bytes(4, 'little')
            + b'\x00', msg_id=6))
        self.assertIn(('tcp-open', b'194.54.14.89:700'), seen)
        self.assertIn(('tcp-tx', b'ABC'), seen)
        self.assertIn(('tcp-rx', b'RESP'), seen)

    def test_async_read_with_real_socketpair(self):
        # A recv() timeout must not be mistaken for EOF: the channel has
        # to stay usable for the later notification + fetch.
        left, right = socket.socketpair()
        try:
            handler = MasterCallHandler(
                socket_factory=lambda address, timeout=None: left,
                notify_interval_ms=0)
            handler.handle(mastercall(1, 0x19, open_payload(), msg_id=4))
            reply = handler.handle(mastercall(
                2, 0x19, self._read_payload(timeout_ms=0, flag=1), msg_id=5))
            self.assertEqual(reply.data[7:], bytes.fromhex('02 19 00 00 00'))
            self.assertEqual(handler.poll_notifications(), [])

            right.sendall(b'BANK')
            notes = handler.poll_notifications()
            self.assertEqual(len(notes), 1)
            self.assertEqual(notes[0].data.hex(' '),
                             'a8 07 00 00 00 00 00 02 19 00 02 00 04 00')
            reply = handler.handle(mastercall(
                2, 0x19, self._read_payload(timeout_ms=300, flag=0),
                msg_id=6))
            self.assertEqual(reply.data[7:],
                             bytes.fromhex('02 19 00 04 00') + b'BANK')
        finally:
            handler.close()
            right.close()

    def test_echo_byte_is_preserved(self):
        def factory(address, timeout=None):
            return FakeSocket()

        handler = MasterCallHandler(socket_factory=factory)
        reply = handler.handle(
            mastercall(4, 0x19, b'', msg_id=1, echo=0xAB))
        self.assertEqual(reply.data[7], 4)
        self.assertEqual(reply.data[9], 0xAB)

    def test_read_write_without_channel(self):
        handler = MasterCallHandler(socket_factory=lambda *a, **k: FakeSocket())
        for instruction, payload in ((2, b'\x04\x00\x20\x4e\x00\x00'), (3, b'x')):
            reply = handler.handle(mastercall(instruction, 0x19, payload))
            self.assertEqual(reply.data.hex(' '), '0d 00 00 04 00 00 80')

    def test_close_releases_socket_and_handler_close_is_idempotent(self):
        created = []

        def factory(address, timeout=None):
            sock = FakeSocket()
            created.append(sock)
            return sock

        handler = MasterCallHandler(socket_factory=factory)
        handler.handle(mastercall(1, 0x19, open_payload()))
        handler.close()
        handler.close()
        self.assertTrue(created[0].closed)


class TestOtherDevices(unittest.TestCase):
    def setUp(self):
        self.handler = MasterCallHandler(
            socket_factory=lambda *a, **k: FakeSocket())

    def test_wait_timer_is_not_answered(self):
        self.assertIsNone(self.handler.handle(mastercall(1, 0x2D, b'\x00' * 4)))

    def test_printer_gets_generic_answer(self):
        reply = self.handler.handle(mastercall(1, 0x03, b'\x01', msg_id=9))
        self.assertEqual(reply.data.hex(' '),
                         '00 05 00 09 00 00 80 01 03 00 00 00')

    def test_run_screen_answers_continue(self):
        content = b'\x01\x02'
        data = (b'\xc0' + len(content).to_bytes(2, 'little')
                + (10).to_bytes(4, 'little') + content)
        reply = self.handler.handle(parse_response(Message(0, data)))
        self.assertEqual(reply.data.hex(' '),
                         '00 04 00 0a 00 00 80 09 20 00 00')

    def test_non_notification_is_ignored(self):
        self.assertIsNone(self.handler.handle_message(Message(0, b'\x00' * 8)))


if __name__ == '__main__':
    unittest.main()
