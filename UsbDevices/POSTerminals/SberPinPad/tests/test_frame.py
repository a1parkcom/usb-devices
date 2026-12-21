import unittest

from UsbDevices.POSTerminals.SberPinPad.frame import (
    FrameCrcError,
    FrameReader,
    Message,
    crc16,
    decode,
    encode,
)

# Golden frame captured from a PAX IM20.
HANDSHAKE_DATA = bytes.fromhex(
    '50 08 00 dc 0b 07 00 00 00 00 00 00 01 00 00'
)
HANDSHAKE_FRAME = bytes.fromhex(
    '02 23 41 41 39 51 43 41 44 63 43 77 63 41 41 41 41 41 41 41 41 42 41 41 42 74 6c 67 3d 3d 03'
)


class TestFrameCodec(unittest.TestCase):
    def test_check_value(self):
        self.assertEqual(crc16(b'123456789'), 0x29B1)

    def test_encode_handshake(self):
        self.assertEqual(encode(Message(0, HANDSHAKE_DATA)), HANDSHAKE_FRAME)

    def test_decode_handshake(self):
        self.assertEqual(decode(HANDSHAKE_FRAME), Message(0, HANDSHAKE_DATA))

    def test_crc_error(self):
        broken = bytearray(HANDSHAKE_FRAME)
        broken[5] ^= 0x01
        with self.assertRaises(FrameCrcError):
            decode(bytes(broken))

    def test_corrupt_frame_is_reported_for_nak(self):
        broken = bytearray(HANDSHAKE_FRAME)
        broken[5] ^= 0x01
        reader = FrameReader()
        frames, corrupt = reader.feed_frames_detailed(
            bytes(broken) + HANDSHAKE_FRAME)
        self.assertEqual(frames, [(HANDSHAKE_FRAME, Message(0, HANDSHAKE_DATA))])
        self.assertEqual(corrupt, [bytes(broken)])


if __name__ == '__main__':
    unittest.main()
