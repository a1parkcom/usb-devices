import unittest

from UsbDevices.POSTerminals.SberPinPad.commands import (
    TAG_REQUEST_ID,
    abort,
    connect,
    generate_request_id,
    parse_request_id,
    payment,
    wait_card,
)
from UsbDevices.POSTerminals.SberPinPad.frame import encode
from UsbDevices.POSTerminals.SberPinPad.response import parse_tlv

# Golden frames captured from a PAX IM20.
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
        self.assertEqual(
            encode(payment(100, timer=bytes.fromhex('a9 0e 08'),
                           request_id=0x00CE6BE7)),
            PAYMENT_FRAME,
        )

    def test_wait_card(self):
        self.assertEqual(encode(wait_card(100, timer=bytes.fromhex('fc 2d 08'))), WAIT_CARD_FRAME)

    def test_abort(self):
        self.assertEqual(encode(abort()), ABORT_FRAME)

    def test_payment_generates_unique_request_id(self):
        timer = bytes.fromhex('a9 0e 08')
        first = payment(100, timer=timer)
        second = payment(100, timer=timer)
        self.assertNotEqual(encode(first), encode(second))
        ids = []
        for message in (first, second):
            for tag, value in parse_tlv(message.data[11:]):
                if tag == TAG_REQUEST_ID:
                    ids.append(int.from_bytes(value, 'little'))
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(*ids)

    def test_parse_hex_string(self):
        self.assertEqual(parse_request_id('6717EDC4'), 1729621444)
        self.assertEqual(parse_request_id('0x0000000A'), 10)

    def test_parse_rejects_reserved_and_garbage(self):
        for bad in (0, 0xFFFFFFFF, -1, 0x100000000, True,
                    'xyz', '', '123456789', b'\x01\x02', None):
            with self.subTest(request_id=bad):
                with self.assertRaises(ValueError):
                    parse_request_id(bad)
        self.assertTrue(1 <= generate_request_id() <= 0xFFFFFFFE)


if __name__ == '__main__':
    unittest.main()
