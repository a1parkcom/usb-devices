import unittest

from UsbDevices.POSTerminals.SberPinPad.commands import (
    abort,
    connect,
    payment,
    tlv,
    wait_card,
)
from UsbDevices.POSTerminals.SberPinPad.frame import encode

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
        self.assertEqual(encode(payment(100, timer=bytes.fromhex('a9 0e 08'))), PAYMENT_FRAME)

    def test_wait_card(self):
        self.assertEqual(encode(wait_card(100, timer=bytes.fromhex('fc 2d 08'))), WAIT_CARD_FRAME)

    def test_abort(self):
        self.assertEqual(encode(abort()), ABORT_FRAME)

    def test_payment_requires_positive_amount(self):
        with self.assertRaises(ValueError):
            payment(0)

    def test_tlv(self):
        self.assertEqual(tlv(0x5F34, bytes.fromhex('64 00 00 00')),
                         bytes.fromhex('5f 34 04 64 00 00 00'))
        self.assertEqual(tlv(0x07, b'\x01'), bytes.fromhex('07 01 01'))


if __name__ == '__main__':
    unittest.main()
