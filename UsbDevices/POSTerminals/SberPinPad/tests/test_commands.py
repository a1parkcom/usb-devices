import unittest

from UsbDevices.POSTerminals.SberPinPad.commands import (
    TAG_REQUEST_ID,
    abort,
    connect,
    format_request_id,
    generate_request_id,
    parse_request_id,
    payment,
    tlv,
    validate_request_id,
    wait_card,
)
from UsbDevices.POSTerminals.SberPinPad.frame import encode
from UsbDevices.POSTerminals.SberPinPad.response import parse_tlv


def request_id_of(message) -> int | None:
    """Extract tag 5F0A from a built operation message.

    Offset 11 skips the 7-byte command header and the 4-byte
    ``OPERATION_PREFIX`` that precedes the operation TLVs.
    """
    for tag, value in parse_tlv(message.data[11:]):
        if tag == TAG_REQUEST_ID:
            return int.from_bytes(value, 'little')
    return None

# Captured from the real sb_pilot / upnixmn.out exchange with a PAX IM20.
CONNECT_FRAME = bytes.fromhex(
    '02 23 41 41 39 51 43 41 44 63 43 77 63 41 41 41 41 41 41 41 41 42 41 41 42 74 6c 67 3d 3d 03'
)
PAYMENT_FRAME = bytes.fromhex(
    '02 23 41 43 52 74 48 51 43 70 44 67 67 41 2b 76 72 2f 2f 31 38 30 42 47 51 41 41 41 42 66 42 77 45 42'
    ' 58 7a 73 45 41 41 51 41 41 46 38 4b 42 4f 64 72 7a 67 42 53 48 51 3d 3d 03'
)
WAIT_CARD_FRAME = bytes.fromhex(
    '02 23 41 42 31 74 46 67 44 38 4c 51 67 41 2b 76 72 2f 2f 31 38 30 42 47 51 41 41 41 42 66 42 77 45 64'
    ' 58 7a 73 45 41 41 51 41 41 45 6f 46 03'
)
ABORT_FRAME = bytes.fromhex(
    '02 23 41 41 74 62 42 41 41 41 41 41 41 41 30 41 63 41 41 41 46 39 03'
)


class TestCommands(unittest.TestCase):
    def test_connect(self):
        self.assertEqual(encode(connect(timer=bytes.fromhex('dc 0b 07'))), CONNECT_FRAME)

    def test_payment(self):
        # Golden frame carries RequestID 0x00CE6BE7 (bytes e7 6b ce 00 LE).
        self.assertEqual(
            encode(payment(100, timer=bytes.fromhex('a9 0e 08'),
                           request_id=0x00CE6BE7)),
            PAYMENT_FRAME,
        )

    def test_payment_generates_unique_request_id(self):
        timer = bytes.fromhex('a9 0e 08')
        first = payment(100, timer=timer)
        second = payment(100, timer=timer)
        self.assertNotEqual(encode(first), encode(second))
        first_id = request_id_of(first)
        second_id = request_id_of(second)
        self.assertIsNotNone(first_id)
        self.assertIsNotNone(second_id)
        self.assertNotEqual(first_id, second_id)

    def test_payment_explicit_request_id_is_little_endian(self):
        message = payment(100, timer=bytes.fromhex('a9 0e 08'),
                          request_id=0x6717EDC4)
        self.assertEqual(request_id_of(message), 0x6717EDC4)
        self.assertIn(bytes.fromhex('5f 0a 04 c4 ed 17 67'), message.data)

    def test_payment_legacy_nonce_bytes(self):
        message = payment(100, timer=bytes.fromhex('a9 0e 08'),
                          nonce=bytes.fromhex('e7 6b ce 00'))
        self.assertEqual(request_id_of(message), 0x00CE6BE7)

    def test_payment_rejects_both_request_id_and_nonce(self):
        with self.assertRaises(ValueError):
            payment(100, request_id=1, nonce=b'\x01\x00\x00\x00')

    def test_wait_card_request_id_only_when_given(self):
        self.assertIsNone(request_id_of(wait_card(100)))
        message = wait_card(100, request_id=0x0000002A)
        self.assertEqual(request_id_of(message), 0x2A)

    def test_wait_card(self):
        self.assertEqual(encode(wait_card(100, timer=bytes.fromhex('fc 2d 08'))), WAIT_CARD_FRAME)

    def test_abort(self):
        self.assertEqual(encode(abort()), ABORT_FRAME)

    def test_payment_requires_positive_amount(self):
        with self.assertRaises(ValueError):
            payment(0)

    def test_payment_rejects_invalid_request_id(self):
        for bad in (0, 0xFFFFFFFF, -1, 0x100000000, True):
            with self.subTest(request_id=bad):
                with self.assertRaises(ValueError):
                    payment(100, request_id=bad)


class TestRequestId(unittest.TestCase):
    def test_parse_hex_string(self):
        self.assertEqual(parse_request_id('6717EDC4'), 1729621444)
        self.assertEqual(parse_request_id('6717edc4'), 1729621444)
        self.assertEqual(parse_request_id('00000001'), 1)
        self.assertEqual(parse_request_id('0000001'), 1)
        self.assertEqual(parse_request_id('0x0000000A'), 10)
        self.assertEqual(parse_request_id(' 0000002a '), 42)

    def test_parse_int_and_bytes(self):
        self.assertEqual(parse_request_id(10), 10)
        self.assertEqual(parse_request_id(bytes.fromhex('c4 ed 17 67')), 1729621444)
        self.assertEqual(validate_request_id(0xFFFFFFFE), 0xFFFFFFFE)

    def test_parse_rejects_reserved_and_garbage(self):
        for bad in (0, '00000000', 0xFFFFFFFF, 'FFFFFFFF', 'ffffffff',
                    'xyz', '', '0x', '123456789', '12 34', b'\x01\x02',
                    b'\x01\x02\x03\x04\x05', None, 1.5):
            with self.subTest(request_id=bad):
                with self.assertRaises(ValueError):
                    parse_request_id(bad)

    def test_format(self):
        self.assertEqual(format_request_id(1729621444), '6717EDC4')
        self.assertEqual(format_request_id('00000001'), '00000001')
        self.assertEqual(format_request_id(bytes.fromhex('01 00 00 00')), '00000001')

    def test_generate_in_range(self):
        for _ in range(100):
            value = generate_request_id()
            self.assertGreaterEqual(value, 1)
            self.assertLessEqual(value, 0xFFFFFFFE)

    def test_tlv(self):
        self.assertEqual(tlv(0x5F34, bytes.fromhex('64 00 00 00')),
                         bytes.fromhex('5f 34 04 64 00 00 00'))
        self.assertEqual(tlv(0x07, b'\x01'), bytes.fromhex('07 01 01'))


if __name__ == '__main__':
    unittest.main()
