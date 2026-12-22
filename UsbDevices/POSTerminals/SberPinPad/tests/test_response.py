import threading
import time
import unittest
from unittest import mock

from UsbDevices.POSTerminals.SberPinPad.commands import (
    CMD_ABORT,
    TAG_REQUEST_ID,
)
from UsbDevices.POSTerminals.SberPinPad.frame import (
    TEXT_TERMINATOR,
    TLV_PREFIX,
    Message,
)
from UsbDevices.POSTerminals.SberPinPad.mastercall import DEVICE_LAN, INSTR_OPEN
from UsbDevices.POSTerminals.SberPinPad.pinpad import SberPinPad
from UsbDevices.POSTerminals.SberPinPad import transport as transport_module
from UsbDevices.POSTerminals.SberPinPad.tests.test_transport import FakeSerial
from UsbDevices.POSTerminals.SberPinPad.transport import (
    MsbTransport,
    PinpadBusyError,
)
from UsbDevices.POSTerminals.SberPinPad.response import (
    ERR_WRONG_REPLY,
    MASTER_CALL,
    TAG_APP_LABEL,
    TAG_RESPONSE_CODE,
    parse_response,
)
from UsbDevices.POSTerminals.SberPinPad.status import (
    CODE_B4,
    CODE_CE,
    CODE_DEFAULT,
    CODE_FD,
    CODE_HEX_BASE,
    CODE_1F,
    CODE_UN,
    PaymentStatus,
    parse_response_code,
)
from UsbDevices.POSTerminals.SberPinPad.transport import PinpadTimeoutError

INFO_TEXT = (
    b'2.7.156  iY YN 34/17/05 12:00:09 59140 SC552 '
    b'J0150009588899991601PAX IM20=*=00040027204801500095888'
)
SCREEN_NOTIFICATION_DATA = bytes.fromhex(
    'a0 11 00 01 00 00 00 01 19 00 0c 00 09 00 c2 36 0e 59 bc 02 20 4e 00 00'
)


def tlv(tag: int, value: bytes) -> bytes:
    encoded = bytes([tag]) if tag <= 0xFF else tag.to_bytes(2, 'big')
    if len(value) < 0x80:
        length = bytes([len(value)])
    else:
        raw = len(value).to_bytes((len(value).bit_length() + 7) // 8, 'big')
        length = bytes([0x80 | len(raw)]) + raw
    return encoded + length + value


def answer(content: bytes, type_byte: int = 0, request: Message | None = None) -> Message:
    timer = request.data[3:6] if request is not None else b'\x00\x00\x00'
    return Message(0, bytes([type_byte]) + len(content).to_bytes(2, 'little')
                   + timer + b'\x80' + content)


def fixed_content(code: int = 4405, length: int = 0x60) -> bytes:
    content = bytearray(length)
    content[0:2] = code.to_bytes(2, 'little')
    content[2:9] = b'2.7.156'
    content[0x2F:0x35] = b'013AU3'
    content[0x55:0x59] = (12345678).to_bytes(4, 'little')
    return bytes(content)


def connect_answer(request: Message) -> Message:
    timer = request.data[3:6]
    data = b'\x00\x9a\x00' + timer + b'\x80\x50' + INFO_TEXT + TEXT_TERMINATOR
    return Message(0, data + b' ' * (161 - len(data)))


class FakeTransport:
    """Serial port stand-in returning queued answers."""

    port = 'fake'
    is_open = True

    def __init__(self, responses):
        self.responses = list(responses)
        self.sent: list[Message] = []

    def send(self, message, wait_ack=True, timeout=None):
        self.sent.append(message)

    def receive(self, timeout=None):
        if not self.responses:
            raise PinpadTimeoutError('no more answers')
        item = self.responses.pop(0)
        if callable(item):
            return item(self.sent[-1])
        # Static answers in tests carry a zero timer: replace it with the
        # timer of the command just sent, as the pinpad echoes it.
        if item.data[3:6] == b'\x00\x00\x00':
            data = item.data[:3] + self.sent[-1].data[3:6] + item.data[6:]
            return Message(item.type, data)
        return item

    def close(self):
        pass

    def reset(self):
        pass


def make_pinpad(responses) -> SberPinPad:
    from UsbDevices.POSTerminals.SberPinPad.mastercall import MasterCallHandler

    def no_network(address, timeout=None):
        raise OSError('no network in tests')

    pinpad = SberPinPad.__new__(SberPinPad)
    pinpad.timeout = 1.0
    pinpad.cancel_grace = 5.0
    pinpad._transport = FakeTransport(responses)
    pinpad._info = None
    pinpad._cancel = threading.Event()
    pinpad._operation_lock = threading.Lock()
    pinpad._ids_lock = threading.Lock()
    pinpad._used_request_ids = set()
    pinpad._mastercall = MasterCallHandler(socket_factory=no_network)
    return pinpad


class TestResponseParsing(unittest.TestCase):
    def test_screen_notification_is_not_a_result(self):
        response = parse_response(Message(0, SCREEN_NOTIFICATION_DATA))
        self.assertEqual(response.code, MASTER_CALL)
        self.assertEqual(response.kind, 'notification')
        self.assertFalse(response.complete)

    def test_response_code_table(self):
        cases = {
            b'00': 0, b'05': 4405, b'51': 4451,
            b'UN': CODE_UN, b'FD': CODE_FD, b'CE': CODE_CE,
            b'1F': CODE_1F, b'B4': CODE_B4,
            b'1A': CODE_HEX_BASE + 0x1A, b'ZZ': CODE_DEFAULT,
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                content = TLV_PREFIX + tlv(TAG_RESPONSE_CODE, value) + tlv(0x9F0D, b'x')
                self.assertEqual(parse_response(answer(content)).code, expected)
                self.assertEqual(parse_response_code(value), expected)


class TestStatusTexts(unittest.TestCase):
    def test_special_codes_have_texts(self):
        from UsbDevices.POSTerminals.SberPinPad.status import describe_code
        for code in (1, 8, 22, 23, 4100, ERR_WRONG_REPLY, 4134, 4172, -1):
            with self.subTest(code=code):
                self.assertTrue(describe_code(code))
        self.assertEqual(describe_code(4134), 'Требуется сделать сверку')


class TestPay(unittest.TestCase):
    def test_is_busy_during_payment(self):
        pinpad = make_pinpad([])
        self.assertFalse(pinpad.is_busy)

        observe = []
        pinpad._transport = type('Observing', (FakeTransport,), {})([])

        def receive(timeout=None):
            observe.append(pinpad.is_busy)
            if len(observe) == 1:  # handshake answer echoes the request timer
                return connect_answer(pinpad._transport.sent[-1])
            return answer(fixed_content(0), request=pinpad._transport.sent[-1])

        pinpad._transport.receive = receive
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.APPROVED)
        self.assertEqual(observe, [True, True])
        self.assertFalse(pinpad.is_busy)

    def test_is_busy_during_wait_card(self):
        pinpad = make_pinpad([])
        observe = []
        pinpad._transport = type('Observing', (FakeTransport,), {})([])

        def receive(timeout=None):
            observe.append(pinpad.is_busy)
            if len(observe) == 1:
                return connect_answer(pinpad._transport.sent[-1])
            return answer(fixed_content(0), request=pinpad._transport.sent[-1])

        pinpad._transport.receive = receive
        pinpad.wait_card(100)
        self.assertEqual(observe, [True, True])
        self.assertFalse(pinpad.is_busy)

    def test_stale_handshake_answer_is_retried(self):
        pinpad = make_pinpad([])
        stale = connect_answer(Message(0, b'\x50\x00\x00\x00'))
        fresh = [0]

        def receive(timeout=None):
            fresh[0] += 1
            if fresh[0] == 1:
                return stale
            request = pinpad._transport.sent[-1]
            return connect_answer(Message(0, request.data))

        pinpad._transport.receive = receive
        pinpad._transport.reset = lambda: None
        pinpad._release = lambda transport: None
        self.assertIsNotNone(pinpad.check())
        self.assertGreaterEqual(fresh[0], 2)

    def test_busy_payment_is_rejected(self):
        pinpad = make_pinpad([])
        pinpad._operation_lock.acquire()
        try:
            with self.assertRaises(PinpadBusyError):
                pinpad.pay(100)
        finally:
            pinpad._operation_lock.release()
        self.assertEqual(pinpad._transport.sent, [])

    def test_reused_request_id_gets_a_fresh_one(self):
        pinpad = make_pinpad([connect_answer, answer(fixed_content(0)),
                              connect_answer, answer(fixed_content(0))])
        first = pinpad.pay(100, request_id='11572345')
        second = pinpad.pay(100, request_id='11572345')
        self.assertEqual(first.request_id, 0x11572345)
        self.assertNotEqual(second.request_id, 0x11572345)

    def test_failed_send_aborts_and_cleans_up(self):
        pinpad = make_pinpad([])
        cleaned = []
        pinpad._release = lambda transport: cleaned.append(True)

        class FailingTransport(FakeTransport):
            def send(self, message, wait_ack=True, timeout=None):
                if message.data[:1] == bytes([0x6D]):
                    raise OSError('write failed')
                super().send(message, wait_ack, timeout)

        pinpad._transport = FailingTransport([connect_answer])
        with self.assertRaises(OSError):
            pinpad.pay(100)
        self.assertEqual(cleaned, [True])
        self.assertFalse(pinpad.is_busy)

    def test_timeout_sends_repeated_aborts(self):
        pinpad = make_pinpad([connect_answer])
        pinpad.cancel_grace = 0.3
        result = pinpad.pay(100, timeout=0.1)
        self.assertIs(result.status, PaymentStatus.TIMEOUT)
        aborts = [m for m in pinpad._transport.sent
                  if m.data[:1] == bytes([CMD_ABORT])]
        self.assertGreater(len(aborts), 1)

    def test_reset_survives_termios_error(self):
        import termios

        from UsbDevices.POSTerminals.SberPinPad.transport import MsbTransport

        class BrokenSerial(FakeSerial):
            def reset_input_buffer(self):
                raise termios.error(5, 'Input/output error')

        transport = MsbTransport.__new__(MsbTransport)
        transport._pending_blocks = [b'x']
        transport._block_deadline = 1.0
        transport._reader = object()
        transport._serial = BrokenSerial()
        transport.reset()
        self.assertEqual(transport._pending_blocks, [])
        self.assertIsNone(transport._block_deadline)

    def test_dead_port_is_reopened(self):
        pinpad = make_pinpad([])
        pinpad._port = '/dev/fake'
        pinpad._baudrate = 115200
        pinpad._trace = None
        pinpad._transport.is_open = False
        closed = []
        pinpad._transport.close = lambda: closed.append(True)
        with mock.patch.object(transport_module.serial, 'Serial', FakeSerial):
            transport = pinpad._require_transport()
        self.assertTrue(closed)
        self.assertIsInstance(transport, MsbTransport)
        self.assertTrue(transport.is_open)

    def test_stale_answer_is_ignored(self):
        pinpad = make_pinpad([])
        stale = answer(fixed_content(2000))
        current = [0]

        def receive(timeout=None):
            current[0] += 1
            if current[0] == 1:
                return connect_answer(pinpad._transport.sent[-1])
            if current[0] == 2:
                return stale
            request = pinpad._transport.sent[-1]
            good = answer(fixed_content(0))
            return Message(0, good.data[:3] + request.data[3:6] + good.data[6:])

        pinpad._transport.receive = receive
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.APPROVED)
        self.assertEqual(result.code, 0)

    def test_timeout_does_not_become_cancelled(self):
        pinpad = make_pinpad([connect_answer])
        pinpad.cancel_grace = 0.3

        def receive(timeout=None):
            request = pinpad._transport.sent[-1]
            if request.data[:1] == bytes([CMD_ABORT]):
                return answer(fixed_content(2000), request=request)
            if request.data[:1] == b'\x50':
                return connect_answer(request)
            raise PinpadTimeoutError('bank is silent')

        pinpad._transport.receive = receive
        result = pinpad.pay(100, timeout=0.1)
        self.assertIs(result.status, PaymentStatus.TIMEOUT)

    def test_approved(self):
        pinpad = make_pinpad([connect_answer, answer(fixed_content(0))])
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.APPROVED)
        self.assertEqual(result.code, 0)

    def test_declined(self):
        pinpad = make_pinpad([connect_answer, answer(fixed_content(4405))])
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.DECLINED)
        self.assertEqual(result.code, 4405)
        self.assertEqual(result.text, 'Отказано')

    def test_tagged_4521_text_is_not_binary_garbage(self):
        content = TLV_PREFIX + tlv(TAG_APP_LABEL, b'4521') + tlv(0x9F0D, b'x')
        pinpad = make_pinpad([connect_answer, answer(content)])
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.DECLINED)
        self.assertEqual(result.code, 4521)
        self.assertEqual(result.text, 'Операция не прошла')

    def test_cancel_during_payment_returns_quickly(self):
        pinpad = make_pinpad([connect_answer])
        pinpad.cancel_grace = 0.1

        class CancelOnSecondReceive(FakeTransport):
            def __init__(self, responses, owner):
                super().__init__(responses)
                self.owner = owner
                self.count = 0

            def receive(self, timeout=None):
                self.count += 1
                if self.count == 2:
                    self.owner.request_cancel()
                    raise PinpadTimeoutError('cancelled by user')
                return super().receive(timeout)

        pinpad._transport = CancelOnSecondReceive([connect_answer], pinpad)
        started = time.monotonic()
        result = pinpad.pay(100, timeout=30)
        self.assertIs(result.status, PaymentStatus.CANCELLED)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertTrue(any(m.data[:1] == bytes([CMD_ABORT])
                            for m in pinpad._transport.sent))

    def test_timeout_sends_abort_before_closing(self):
        pinpad = make_pinpad([connect_answer])
        result = pinpad.pay(100, timeout=0.1)
        self.assertIs(result.status, PaymentStatus.TIMEOUT)
        self.assertTrue(any(m.data[:1] == bytes([CMD_ABORT])
                            for m in pinpad._transport.sent))

    def test_timeout_accepts_final_answer_during_grace_period(self):
        pinpad = make_pinpad([connect_answer])

        class DelayedTransport(FakeTransport):
            def __init__(self, responses):
                super().__init__(responses)
                self.calls = 0

            def receive(self, timeout=None):
                self.calls += 1
                if self.calls == 2:
                    raise PinpadTimeoutError('final answer is delayed')
                return answer(fixed_content(0), request=pinpad._transport.sent[-1]) if self.calls >= 3 \
                    else super().receive(timeout)

        pinpad._transport = DelayedTransport([connect_answer])
        result = pinpad.pay(100, timeout=0.1)
        self.assertIs(result.status, PaymentStatus.APPROVED)
        self.assertEqual(result.code, 0)

    def test_echoed_request_id_wins_in_tagged_answer(self):
        content = (TLV_PREFIX + tlv(TAG_RESPONSE_CODE, b'00')
                   + tlv(TAG_REQUEST_ID, bytes.fromhex('88 77 66 55')))
        pinpad = make_pinpad([connect_answer, answer(content)])
        result = pinpad.pay(100, request_id=0x11223344)
        self.assertIs(result.status, PaymentStatus.APPROVED)
        self.assertEqual(result.request_id, 0x55667788)
        self.assertEqual(result.request_id_hex, '55667788')


if __name__ == '__main__':
    unittest.main()
