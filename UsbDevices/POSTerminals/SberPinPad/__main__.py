"""Command line smoke test: ``python -m UsbDevices.POSTerminals.SberPinPad``."""
from __future__ import annotations

import argparse
import sys

from .commands import parse_request_id
from .pinpad import SberPinPad


def _trace_printer(direction: str, raw: bytes) -> None:
    """Print a frame as hex to stderr (``--trace``)."""
    print(f'{direction} {raw.hex(" ")}', file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Sberbank Pilot pinpad (MSB protocol)')
    parser.add_argument('-p', '--port', help='serial port, e.g. /dev/ttyACM1')
    parser.add_argument('--timeout', type=float, default=120.0,
                        help='operation timeout in seconds (default: 120)')
    parser.add_argument('--trace', action='store_true',
                        help='print every sent/received frame as hex to stderr')
    parser.add_argument('--no-lan-proxy', action='store_true',
                        help='do not answer pinpad MasterCall LAN requests '
                             '(no TCP connection to the bank host); the '
                             'operation will stall on the first MasterCall')
    subparsers = parser.add_subparsers(dest='command', required=True)
    subparsers.add_parser('check', help='handshake and print pinpad info')
    pay_parser = subparsers.add_parser('pay', help='payment')
    pay_parser.add_argument('amount', type=int, help='amount in kopecks')
    pay_parser.add_argument('--request-id', metavar='HEX',
                            help='unique operation identifier (8 hex digits, '
                                 'sb_pilot /q=); a fresh one is generated when omitted')
    wait_parser = subparsers.add_parser('wait', help='wait for a card')
    wait_parser.add_argument('amount', type=int, nargs='?', default=0)
    wait_parser.add_argument('--request-id', metavar='HEX',
                             help='unique operation identifier (see pay)')
    subparsers.add_parser('abort', help='send the abort command')
    args = parser.parse_args(argv)

    request_id = None
    if getattr(args, 'request_id', None) is not None:
        try:
            request_id = parse_request_id(args.request_id)
        except ValueError as exc:
            parser.error(f'invalid --request-id: {exc}')

    pinpad = SberPinPad(port=args.port,
                        trace=_trace_printer if args.trace else None,
                        lan_proxy=not args.no_lan_proxy)
    try:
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
        pinpad.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
