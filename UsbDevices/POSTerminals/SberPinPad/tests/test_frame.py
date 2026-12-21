import unittest

from UsbDevices.POSTerminals.SberPinPad.commands import parse_info
from UsbDevices.POSTerminals.SberPinPad.frame import (
    ACK,
    FrameCrcError,
    FrameFormatError,
    FrameReader,
    Message,
    crc16,
    decode,
    encode,
)

# Captured from the real sb_pilot / upnixmn.out exchange with a PAX IM20.
HANDSHAKE_DATA = bytes.fromhex(
    '50 08 00 dc 0b 07 00 00 00 00 00 00 01 00 00'
)
HANDSHAKE_FRAME = bytes.fromhex(
    '02 23 41 41 39 51 43 41 44 63 43 77 63 41 41 41 41 41 41 41 41 42 41 41 42 74 6c 67 3d 3d 03'
)
# Handshake answer of the working terminal (firmware 2.7.156).
INFO_HEADER = bytes.fromhex('00 9a 00 e7 b1 08 80 50')
INFO_TEXT = (
    b'2.7.156  iY YN 34/17/05 12:00:09 59140 SC552 '
    b'J0150009588899991601PAX IM20=*=00040027204801500095888'
)


def info_message() -> Message:
    data = INFO_HEADER + INFO_TEXT + b'\x00'
    data += b' ' * (161 - len(data))
    return Message(0, data)


class TestCrc(unittest.TestCase):
    def test_check_value(self):
        self.assertEqual(crc16(b'123456789'), 0x29B1)


class TestEncodeDecode(unittest.TestCase):
    def test_encode_handshake(self):
        self.assertEqual(encode(Message(0, HANDSHAKE_DATA)), HANDSHAKE_FRAME)

    def test_decode_handshake(self):
        self.assertEqual(decode(HANDSHAKE_FRAME), Message(0, HANDSHAKE_DATA))

    def test_roundtrip_info(self):
        message = info_message()
        raw = encode(message)
        self.assertEqual(len(raw), 223)
        self.assertEqual(decode(raw), message)

    def test_crc_error(self):
        broken = bytearray(HANDSHAKE_FRAME)
        broken[5] ^= 0x01
        with self.assertRaises(FrameCrcError):
            decode(bytes(broken))

    def test_not_a_frame(self):
        with self.assertRaises(FrameFormatError):
            decode(b'hello')

    def test_too_long(self):
        with self.assertRaises(FrameFormatError):
            encode(Message(0, b'\x00' * 256))


class TestFrameReader(unittest.TestCase):
    def test_byte_by_byte_with_acks(self):
        reader = FrameReader()
        messages = []
        for byte in bytes([ACK]) + HANDSHAKE_FRAME + bytes([ACK]):
            messages += reader.feed(bytes([byte]))
        self.assertEqual(messages, [Message(0, HANDSHAKE_DATA)])

    def test_garbage_between_frames(self):
        reader = FrameReader()
        messages = reader.feed(b'\x04\xff\x00' + HANDSHAKE_FRAME + HANDSHAKE_FRAME)
        self.assertEqual(messages, [Message(0, HANDSHAKE_DATA)] * 2)

    def test_broken_frame_is_dropped(self):
        broken = bytearray(HANDSHAKE_FRAME)
        broken[5] ^= 0x01
        reader = FrameReader()
        self.assertEqual(reader.feed(bytes(broken) + HANDSHAKE_FRAME),
                         [Message(0, HANDSHAKE_DATA)])

    def test_feed_frames_keeps_raw_bytes(self):
        reader = FrameReader()
        frames = reader.feed_frames(bytes([ACK]) + HANDSHAKE_FRAME)
        self.assertEqual(frames, [(HANDSHAKE_FRAME, Message(0, HANDSHAKE_DATA))])

    def test_detailed_feed_reports_corrupt_frames(self):
        broken = bytearray(HANDSHAKE_FRAME)
        broken[5] ^= 0x01
        reader = FrameReader()
        frames, corrupt = reader.feed_frames_detailed(
            bytes(broken) + HANDSHAKE_FRAME)
        self.assertEqual(frames, [(HANDSHAKE_FRAME, Message(0, HANDSHAKE_DATA))])
        self.assertEqual(corrupt, [bytes(broken)])


class TestParseInfo(unittest.TestCase):
    def test_info(self):
        info = parse_info(info_message())
        self.assertEqual(info.timer, bytes.fromhex('e7 b1 08'))
        self.assertTrue(info.text.startswith('P2.7.156'))
        self.assertIn('PAX IM20', info.text)

    def test_wrong_message(self):
        with self.assertRaises(ValueError):
            parse_info(Message(1, b'\x00'))


if __name__ == '__main__':
    unittest.main()
