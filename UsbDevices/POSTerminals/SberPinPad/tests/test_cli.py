import importlib
import threading
import unittest
from unittest import mock

CLI = importlib.import_module('UsbDevices.POSTerminals.SberPinPad.__main__')


class FakePinpad:
    def __init__(self):
        self.cancelled = 0

    def request_cancel(self):
        self.cancelled += 1


class FakeStdin:
    def __init__(self, chars):
        self.chars = list(chars)

    def fileno(self):
        raise OSError('not a tty')

    def read(self, size):
        return self.chars.pop(0) if self.chars else ''


class TestCancelOnKey(unittest.TestCase):
    def test_q_requests_cancel(self):
        pinpad = FakePinpad()
        stdin = FakeStdin(['x', 'Q'])
        with mock.patch.object(CLI.select, 'select',
                               return_value=([stdin], [], [])), \
             mock.patch.object(CLI.sys, 'stdin', stdin):
            CLI.cancel_on_key(pinpad, threading.Event())
        self.assertEqual(pinpad.cancelled, 1)


if __name__ == '__main__':
    unittest.main()
