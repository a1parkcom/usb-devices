"""Command line smoke test: ``python -m UsbDevices.POSTerminals.SberPinPad``."""
from __future__ import annotations

import argparse
import select
import signal
import sys
import threading
import time

from .commands import parse_request_id
from .mastercall import MasterCallHandler
from .pinpad import SberPinPad


def _trace_printer(direction: str, raw: bytes) -> None:
    """Print a frame as hex to stderr (``--trace``)."""
    print(f'{direction} {raw.hex(" ")}', file=sys.stderr, flush=True)


def make_trace_printer():
    """Return a trace callback with millisecond timestamps since start."""
    start = time.monotonic()

    def printer(direction: str, raw: bytes) -> None:
        elapsed = int((time.monotonic() - start) * 1000)
        print(f'[{elapsed:8d} ms] {direction} {raw.hex(" ")}',
              file=sys.stderr, flush=True)

    return printer


def cancel_on_key(pinpad: SberPinPad, stop: threading.Event,
                  key: str = 'q') -> None:
    """Watch stdin and request cancellation when ``key`` is pressed.

    Terminal input is put into cbreak mode (Linux/Pi) so a single keypress
    is enough -- no Enter required.  ``select`` with a short timeout makes
    the thread stoppable after the operation finishes.
    """
    fd = None
    old_settings = None
    try:
        import termios
        import tty

        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        tty.setcbreak(fd, termios.TCSANOW)
    except Exception:
        old_settings = None

    try:
        while not stop.is_set():
            try:
                ready, _, _ = select.select([sys.stdin], [], [], 0.2)
            except (OSError, ValueError):
                return
            if not ready:
                continue
            char = sys.stdin.read(1)
            if not char:  # EOF
                return
            if char.lower() == key.lower():
                pinpad.request_cancel()
                print(f'\nотмена по {key}...', file=sys.stderr, flush=True)
                return
    finally:
        if old_settings is not None and fd is not None:
            try:
                import termios

                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Sberbank Pilot pinpad (MSB protocol)')
    parser.add_argument('-p', '--port', help='serial port, e.g. /dev/ttyACM1')
    parser.add_argument('--timeout', type=float, default=120.0,
                        help='operation timeout in seconds (default: 120; '
                             'use at least 60 for a real payment)')
    parser.add_argument('--trace', action='store_true',
                        help='print every sent/received frame as hex to stderr')
    parser.add_argument('--no-lan-proxy', action='store_true',
                        help='do not answer pinpad MasterCall LAN requests '
                             '(no TCP connection to the bank host); the '
                             'operation will stall on the first MasterCall')
    parser.add_argument('--master-open-variant', choices=('sb_pilot', 'java'),
                        default='sb_pilot',
                        help='body format of the MasterCall Open answer '
                             '(default: sb_pilot)')
    parser.add_argument('--master-open-status', type=lambda v: int(v, 0),
                        default=3, metavar='N',
                        help='status byte of the MasterCall Open answer '
                             '(default: 3 = connected)')
    parser.add_argument('--master-open-hs', type=lambda v: int(v, 0),
                        default=0, metavar='N',
                        help='high-speed flag of the MasterCall Open answer '
                             '(default: 0 = not high-speed)')
    subparsers = parser.add_subparsers(dest='command', required=True)
    subparsers.add_parser('check', help='handshake and print pinpad info')
    pay_parser = subparsers.add_parser(
        'pay', help='payment (press q or Ctrl-C to cancel)')
    pay_parser.add_argument('amount', type=int, help='amount in kopecks')
    pay_parser.add_argument('--request-id', metavar='HEX',
                            help='unique operation identifier (8 hex digits, '
                                 'sb_pilot /q=); a fresh one is generated when omitted')
    wait_parser = subparsers.add_parser(
        'wait', help='wait for a card (press q or Ctrl-C to cancel)')
    wait_parser.add_argument('amount', type=int, nargs='?', default=0)
    wait_parser.add_argument('--request-id', metavar='HEX',
                             help='unique operation identifier (see pay)')
    subparsers.add_parser('abort', help='send the abort command')
    args = parser.parse_args(argv)

    if args.timeout < 60:
        print('warning: --timeout < 60 is too short for a real payment; '
              'the pinpad may stay on "подождите"', file=sys.stderr)

    request_id = None
    if getattr(args, 'request_id', None) is not None:
        try:
            request_id = parse_request_id(args.request_id)
        except ValueError as exc:
            parser.error(f'invalid --request-id: {exc}')

    trace_printer = make_trace_printer() if args.trace else None
    handler = None
    if not args.no_lan_proxy:
        handler = MasterCallHandler(open_variant=args.master_open_variant,
                                    open_status=args.master_open_status,
                                    hs_flag=args.master_open_hs,
                                    socket_trace=trace_printer)
    pinpad = SberPinPad(port=args.port,
                        trace=trace_printer,
                        mastercall_handler=handler,
                        lan_proxy=not args.no_lan_proxy)

    sigint_count = 0

    def _on_sigint(signum, frame):
        nonlocal sigint_count
        sigint_count += 1
        if sigint_count == 1:
            pinpad.request_cancel()
            print('\nотмена по Ctrl-C...', file=sys.stderr, flush=True)
        else:
            raise KeyboardInterrupt

    previous_sigint = signal.signal(signal.SIGINT, _on_sigint)
    stop_watcher = threading.Event()
    watcher = None

    try:
        if args.command in ('pay', 'wait') and sys.stdin.isatty():
            watcher = threading.Thread(
                target=cancel_on_key, args=(pinpad, stop_watcher),
                daemon=True)
            watcher.start()
        if args.command == 'check':
            print(pinpad.check().text)
        elif args.command == 'pay':
            result = pinpad.pay(args.amount, timeout=args.timeout,
                                request_id=request_id)
            print(result.status.value, result.code,
                  f'request_id={result.request_id_hex}', result.text)
        elif args.command == 'wait':
            result = pinpad.wait_card(args.amount, timeout=args.timeout,
                                      request_id=request_id)
            print(result.status.value, result.code,
                  f'request_id={result.request_id_hex}', result.text)
        elif args.command == 'abort':
            pinpad.cancel()
    finally:
        stop_watcher.set()
        if watcher is not None:
            watcher.join(timeout=1.0)
        signal.signal(signal.SIGINT, previous_sigint)
        pinpad.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
