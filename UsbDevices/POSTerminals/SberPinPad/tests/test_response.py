import threading
import time
import unittest

from UsbDevices.POSTerminals.SberPinPad.frame import Message
from UsbDevices.POSTerminals.SberPinPad.pinpad import SberPinPad
from UsbDevices.POSTerminals.SberPinPad.response import (
    ERR_WRONG_REPLY,
    parse_response,
    parse_tlv,
)
from UsbDevices.POSTerminals.SberPinPad.status import (
    PaymentStatus,
    classify_code,
    describe_code,
    parse_response_code,
)
from UsbDevices.POSTerminals.SberPinPad.transport import PinpadTimeoutError

INFO_TEXT = (
    b'2.7.156  iY YN 34/17/05 12:00:09 59140 SC552 '
    b'J0150009588899991601PAX IM20=*=00040027204801500095888'
)


def tlv(tag: int, value: bytes) -> bytes:
    if tag <= 0xFF:
        encoded = bytes([tag])
    else:
        encoded = tag.to_bytes((tag.bit_length() + 7) // 8, 'big')
    if len(value) < 0x80:
        length = bytes([len(value)])
    else:
        raw = len(value).to_bytes((len(value).bit_length() + 7) // 8, 'big')
        length = bytes([0x80 | len(raw)]) + raw
    return encoded + length + value


def answer(content: bytes, type_byte: int = 0) -> Message:
    """Build the frame payload of an answer: [type][len][timer][0x80][content]."""
    return Message(0, bytes([type_byte]) + len(content).to_bytes(2, 'little')
                   + b'\x00\x00\x00\x80' + content)


def fixed_content(code: int = 4405, length: int = 0x60) -> bytes:
    content = bytearray(length)
    content[0:2] = code.to_bytes(2, 'little')
    content[2:9] = b'2.7.156'
    content[0x2F:0x35] = b'013AU3'
    content[0x55:0x59] = (12345678).to_bytes(4, 'little')
    return bytes(content)


class TestShortAnswers(unittest.TestCase):
    def test_type_byte_is_the_code(self):
        # len != 2 and LM[6] != 0: the payload byte itself is the status.
        response = parse_response(answer(b'', type_byte=0xEE))
        self.assertEqual(response.code, 0xEE)
        self.assertEqual(response.kind, 'short')

    def test_two_bytes_with_0e(self):
        response = parse_response(answer(b'\x35\x11', type_byte=0x0E))
        self.assertEqual(response.code, 4405)

    def test_two_bytes_with_0e_zero_falls_through(self):
        response = parse_response(answer(b'\x00\x00', type_byte=0x0E))
        self.assertEqual(response.code, ERR_WRONG_REPLY)

    def test_six_bytes(self):
        response = parse_response(answer(b'\x01\x02\x03\x04\x35\x11'))
        self.assertEqual(response.code, 4405)

    def test_two_bytes_normal_type(self):
        response = parse_response(answer(b'\x01\x02'))
        self.assertEqual(response.code, ERR_WRONG_REPLY)

    def test_too_short_message(self):
        with self.assertRaises(ValueError):
            parse_response(Message(0, b'\x00'))


# Live frame right after the payment command (PAX IM20, 2fb8:110c):
# data = a0 11 00 01 00 00 00 <17 content bytes>.  It is an asynchronous
# screen notification (cmp al,0xa0 in tspRunPilotCommandMsb), not a result.
SCREEN_NOTIFICATION_DATA = bytes.fromhex(
    'a0 11 00 01 00 00 00 01 19 00 0c 00 09 00 c2 36 0e 59 bc 02 20 4e 00 00'
)


class TestNotifications(unittest.TestCase):
    def test_screen_notification_is_not_a_result(self):
        response = parse_response(Message(0, SCREEN_NOTIFICATION_DATA))
        self.assertEqual(response.code, 0xA0)
        self.assertEqual(response.kind, 'notification')
        self.assertFalse(response.complete)
        self.assertEqual(response.fields['content'], SCREEN_NOTIFICATION_DATA[7:])

    def test_screen_form_is_not_a_result(self):
        response = parse_response(answer(b'\x01\x02\x03', type_byte=0xC0))
        self.assertEqual(response.code, 0xC0)
        self.assertEqual(response.kind, 'notification')
        self.assertFalse(response.complete)


class TestFixedFormat(unittest.TestCase):
    def test_code_and_fields(self):
        response = parse_response(answer(fixed_content(4405)))
        self.assertEqual(response.code, 4405)
        self.assertEqual(response.kind, 'fixed')
        self.assertEqual(response.fields['f_06'], '2.7.156')
        self.assertEqual(response.fields['f_1f'], '013AU3')
        self.assertEqual(response.fields['f_38'], 12345678)

    def test_code_is_little_endian(self):
        response = parse_response(answer(fixed_content(0x1234)))
        self.assertEqual(response.code, 0x1234)

    def test_success_code(self):
        response = parse_response(answer(fixed_content(0)))
        self.assertEqual(response.code, 0)
        self.assertTrue(response.ok)

    def test_too_short_is_wrong_reply(self):
        response = parse_response(answer(fixed_content(0, length=0x40)))
        self.assertEqual(response.code, ERR_WRONG_REPLY)


class TestTaggedFormat(unittest.TestCase):
    def tagged(self, *items) -> int:
        # A real TLV answer is longer than 6 bytes; otherwise the short
        # 6-byte branch of RecvPinpadMMCommand wins (as in upnixmn.out).
        content = (b'\xff\xfe' + b''.join(tlv(tag, value) for tag, value in items)
                   + tlv(0x9F0D, b'x'))
        return parse_response(answer(content)).code

    def test_response_code_table(self):
        cases = {
            b'00': 0,
            b'05': 4405,
            b'51': 4451,
            b'UN': 0x104C,
            b'FD': 0x17,
            b'CE': 0x26,
            b'1F': 0x16,
            b'B4': 0x08,
            b'1A': 0x1130 + 0x1A,
            b'ZZ': 0x08,
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(self.tagged((0x9B, value)), expected)
                self.assertEqual(parse_response_code(value), expected)

    def test_one_byte_code_is_ignored(self):
        self.assertEqual(self.tagged((0x9B, b'5')), 0)

    def test_application_label_wins_when_first(self):
        self.assertEqual(self.tagged((0xA5, b'123'), (0x9B, b'05')), 123)

    def test_response_code_wins_when_first(self):
        self.assertEqual(self.tagged((0x9B, b'05'), (0xA5, b'123')), 4405)

    def test_no_tags(self):
        response = parse_response(answer(b'\xff\xfe'))
        self.assertEqual(response.code, ERR_WRONG_REPLY)

    def test_no_code_tag_is_incomplete(self):
        response = parse_response(answer(b'\xff\xfe' + tlv(0x9F0D, b'abc')))
        self.assertEqual(response.code, 0)
        self.assertFalse(response.complete)

    def test_tlvs_are_kept(self):
        response = parse_response(answer(
            b'\xff\xfe' + tlv(0x9B, b'05') + tlv(0x5F0A, b'\x01\x02\x03\x04')
        ))
        self.assertEqual(response.tlvs[0x5F0A], b'\x01\x02\x03\x04')
        self.assertEqual(response.kind, 'tagged')

    def test_request_id_is_parsed_little_endian(self):
        response = parse_response(answer(
            b'\xff\xfe' + tlv(0x9B, b'00')
            + tlv(0x5F0A, bytes.fromhex('c4 ed 17 67'))
        ))
        self.assertEqual(response.request_id, 1729621444)
        self.assertEqual(response.request_id_hex, '6717EDC4')

    def test_request_id_absent_in_fixed_answer(self):
        response = parse_response(answer(fixed_content(0)))
        self.assertIsNone(response.request_id)
        self.assertIsNone(response.request_id_hex)


class TestParseTlv(unittest.TestCase):
    def test_multi_byte_tag_and_long_length(self):
        value = b'x' * 0x85
        data = tlv(0xDF8119, value) + tlv(0x9F0D, b'abc')
        items = parse_tlv(data)
        self.assertEqual(items, [(0xDF8119, value), (0x9F0D, b'abc')])

    def test_truncated(self):
        self.assertEqual(parse_tlv(b'\x9f\x0d\x05ab'), [])


class TestClassify(unittest.TestCase):
    def test_approved(self):
        self.assertIs(classify_code(0), PaymentStatus.APPROVED)

    def test_cancelled(self):
        for code in (2000, 4316, 4334, 5015):
            with self.subTest(code=code):
                self.assertIs(classify_code(code), PaymentStatus.CANCELLED)

    def test_timeout(self):
        for code in (2002, 2004):
            with self.subTest(code=code):
                self.assertIs(classify_code(code), PaymentStatus.TIMEOUT)

    def test_no_link(self):
        self.assertIs(classify_code(99), PaymentStatus.NO_LINK)

    def test_intermediate(self):
        for code in (4352, 4353):
            with self.subTest(code=code):
                self.assertIs(classify_code(code), PaymentStatus.INTERMEDIATE)

    def test_declined(self):
        for code in (4405, 4451, 4455, 4475, 5103, 0x1008, 1234):
            with self.subTest(code=code):
                self.assertIs(classify_code(code), PaymentStatus.DECLINED)

    def test_describe(self):
        self.assertEqual(describe_code(0), 'Успешно')
        self.assertEqual(describe_code(2000), 'Операция прервана клиентом')
        self.assertEqual(describe_code(4405), 'Отказано')
        self.assertEqual(describe_code(4401), 'Отказ хоста/V2R')
        self.assertEqual(describe_code(5103), 'Карта в стоп-листе')
        self.assertEqual(describe_code(9999), '')


def connect_answer(request: Message) -> Message:
    timer = request.data[3:6]
    data = b'\x00\x9a\x00' + timer + b'\x80\x50' + INFO_TEXT + b'\x00'
    return Message(0, data + b' ' * (161 - len(data)))


class FakeTransport:
    """Serial port stand-in returning queued answers."""

    port = 'fake'

    def __init__(self, responses):
        self.responses = list(responses)
        self.sent: list[Message] = []

    def send(self, message, wait_ack=True, timeout=None):
        self.sent.append(message)

    def receive(self, timeout=None):
        if not self.responses:
            raise PinpadTimeoutError('no more answers')
        item = self.responses.pop(0)
        return item(self.sent[-1]) if callable(item) else item

    def close(self):
        pass


def make_pinpad(responses) -> SberPinPad:
    from UsbDevices.POSTerminals.SberPinPad.mastercall import MasterCallHandler

    def no_network(address, timeout=None):
        raise OSError('no network in tests')

    pinpad = SberPinPad.__new__(SberPinPad)
    pinpad.timeout = 1.0
    pinpad._transport = FakeTransport(responses)
    pinpad._info = None
    pinpad._cancel = threading.Event()
    pinpad._lock = threading.Lock()
    pinpad._active = False
    pinpad._mastercall = MasterCallHandler(socket_factory=no_network)
    return pinpad


class TestPay(unittest.TestCase):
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

    def test_tagged_success(self):
        content = b'\xff\xfe' + tlv(0x9B, b'00') + tlv(0x9F0D, b'x')
        pinpad = make_pinpad([connect_answer, answer(content)])
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.APPROVED)

    def test_intermediate_message_is_skipped(self):
        intermediate = answer(b'\xff\xfe' + tlv(0x9F0D, b'abc'))
        pinpad = make_pinpad([connect_answer, intermediate, answer(fixed_content(0))])
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.APPROVED)
        self.assertEqual(len(result.messages), 2)

    def test_screen_notification_then_approved(self):
        notification = Message(0, SCREEN_NOTIFICATION_DATA)
        pinpad = make_pinpad([connect_answer, notification, answer(fixed_content(0))])
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.APPROVED)
        self.assertEqual(result.code, 0)
        self.assertEqual(len(result.messages), 2)

    def test_mastercall_open_is_answered_before_result(self):
        from UsbDevices.POSTerminals.SberPinPad.mastercall import MasterCallHandler
        from UsbDevices.POSTerminals.SberPinPad.tests.test_mastercall import FakeSocket

        created = []

        def factory(address, timeout=None):
            sock = FakeSocket(b'OK')
            created.append((address, sock))
            return sock

        notification = Message(0, SCREEN_NOTIFICATION_DATA)
        pinpad = make_pinpad([connect_answer, notification,
                              answer(fixed_content(0))])
        pinpad._mastercall = MasterCallHandler(socket_factory=factory)
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.APPROVED)
        self.assertEqual(created[0][0], ('194.54.14.89', 700))
        replies = [m for m in pinpad._transport.sent
                   if m.data[:1] == b'\x00' and m.data[7:8] == b'\x01']
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0].data.hex(' '),
                         '00 07 00 01 00 00 80 01 19 00 02 00 03 00')

    def test_async_read_notification_then_data_fetch(self):
        from UsbDevices.POSTerminals.SberPinPad.mastercall import MasterCallHandler
        from UsbDevices.POSTerminals.SberPinPad.tests.test_mastercall import (
            FakeSocket,
            open_payload,
        )

        class DelayedSocket(FakeSocket):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def recv(self, size):
                self.calls += 1
                if self.calls == 1:
                    return b''
                if not self.to_recv:
                    self.to_recv.extend(b'RESP')
                return super().recv(size)

        def factory(address, timeout=None):
            return DelayedSocket()

        def mc(instruction, payload=b'', msg_id=1):
            content = (bytes([instruction, 0x19, 0])
                       + len(payload).to_bytes(2, 'little') + payload)
            data = (b'\xa0' + len(content).to_bytes(2, 'little')
                    + msg_id.to_bytes(4, 'little') + content)
            return Message(0, data)

        def read_payload(timeout_ms=0, flag=0):
            return ((9945).to_bytes(2, 'little')
                    + timeout_ms.to_bytes(4, 'little') + bytes([flag]))

        approved = (b'\xff\xfe' + tlv(0x9B, b'00') + tlv(0x9F0D, b'x'))
        pinpad = make_pinpad([
            connect_answer,
            mc(1, open_payload(), msg_id=1),
            mc(3, b'ABC', msg_id=2),
            mc(2, read_payload(timeout_ms=0, flag=1), msg_id=3),
            mc(2, read_payload(timeout_ms=300, flag=0), msg_id=4),
            answer(approved),
        ])
        pinpad._mastercall = MasterCallHandler(socket_factory=factory)
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.APPROVED)
        sent = pinpad._transport.sent
        notifies = [m for m in sent if m.data[:1] == b'\xa8']
        self.assertEqual(len(notifies), 1)
        self.assertEqual(
            notifies[0].data.hex(' '),
            'a8 07 00 00 00 00 00 02 19 00 02 00 04 00')
        self.assertTrue(any(m.data.endswith(b'RESP') for m in sent))

    def test_tagged_4521_text_is_not_binary_garbage(self):
        content = b'\xff\xfe' + tlv(0xA5, b'4521') + tlv(0x9F0D, b'x')
        pinpad = make_pinpad([connect_answer, answer(content)])
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.DECLINED)
        self.assertEqual(result.code, 4521)
        self.assertEqual(result.text, 'Операция не прошла')

    def test_screen_notification_then_cancelled(self):
        notification = Message(0, SCREEN_NOTIFICATION_DATA)
        pinpad = make_pinpad([connect_answer, notification,
                              answer(fixed_content(2000))])
        result = pinpad.pay(100)
        self.assertIs(result.status, PaymentStatus.CANCELLED)
        self.assertEqual(result.code, 2000)

    def test_timeout(self):
        pinpad = make_pinpad([connect_answer])
        result = pinpad.pay(100, timeout=0.1)
        self.assertIs(result.status, PaymentStatus.TIMEOUT)

    def test_request_cancel_only_sets_the_flag(self):
        pinpad = make_pinpad([])
        self.assertFalse(pinpad._cancel.is_set())
        pinpad.request_cancel()
        self.assertTrue(pinpad._cancel.is_set())
        self.assertEqual(pinpad._transport.sent, [])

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
        aborts = [m for m in pinpad._transport.sent if m.data[:1] == b'\x5b']
        self.assertTrue(aborts)

    def test_timeout_sends_abort_before_closing(self):
        pinpad = make_pinpad([connect_answer])
        result = pinpad.pay(100, timeout=0.1)
        self.assertIs(result.status, PaymentStatus.TIMEOUT)
        aborts = [m for m in pinpad._transport.sent if m.data[:1] == b'\x5b']
        self.assertTrue(aborts)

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
                return answer(fixed_content(0)) if self.calls >= 3 \
                    else super().receive(timeout)

        pinpad._transport = DelayedTransport([connect_answer])
        result = pinpad.pay(100, timeout=0.1)
        self.assertIs(result.status, PaymentStatus.APPROVED)
        self.assertEqual(result.code, 0)

    def test_explicit_request_id_is_sent_and_returned(self):
        pinpad = make_pinpad([connect_answer, answer(fixed_content(0))])
        result = pinpad.pay(100, request_id='6717EDC4')
        self.assertEqual(result.request_id, 1729621444)
        self.assertEqual(result.request_id_hex, '6717EDC4')
        sent = pinpad._transport.sent[-1]
        self.assertIn(bytes.fromhex('5f 0a 04 c4 ed 17 67'), sent.data)

    def test_generated_request_ids_differ_between_pays(self):
        pinpad = make_pinpad([connect_answer, answer(fixed_content(0)),
                              connect_answer, answer(fixed_content(0))])
        first = pinpad.pay(100)
        second = pinpad.pay(100)
        self.assertIsNotNone(first.request_id)
        self.assertIsNotNone(second.request_id)
        self.assertNotEqual(first.request_id, second.request_id)
        self.assertTrue(1 <= first.request_id <= 0xFFFFFFFE)

    def test_timeout_keeps_request_id(self):
        pinpad = make_pinpad([connect_answer])
        result = pinpad.pay(100, timeout=0.1, request_id=0x0000002A)
        self.assertIs(result.status, PaymentStatus.TIMEOUT)
        self.assertEqual(result.request_id, 0x2A)
        self.assertEqual(result.request_id_hex, '0000002A')

    def test_invalid_request_id_rejected_before_handshake(self):
        pinpad = make_pinpad([connect_answer, answer(fixed_content(0))])
        with self.assertRaises(ValueError):
            pinpad.pay(100, request_id=0)
        with self.assertRaises(ValueError):
            pinpad.pay(100, request_id=0xFFFFFFFF)
        self.assertEqual(pinpad._transport.sent, [])

    def test_echoed_request_id_wins_in_tagged_answer(self):
        content = (b'\xff\xfe' + tlv(0x9B, b'00')
                   + tlv(0x5F0A, bytes.fromhex('88 77 66 55')))
        pinpad = make_pinpad([connect_answer, answer(content)])
        result = pinpad.pay(100, request_id=0x11223344)
        self.assertIs(result.status, PaymentStatus.APPROVED)
        self.assertEqual(result.request_id, 0x55667788)
        self.assertEqual(result.request_id_hex, '55667788')


if __name__ == '__main__':
    unittest.main()
