"""High level Sberbank pinpad client."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from .commands import (
    PinpadInfo,
    abort,
    connect,
    current_timer,
    generate_request_id,
    parse_info,
    parse_request_id,
    payment,
    screen_text,
    wait_card,
)
from .frame import Message
from .mastercall import MasterCallHandler
from .response import MsbResponse, parse_response
from .status import PaymentStatus, classify_code
from .transport import (
    MsbTransport,
    PinpadError,
    PinpadNotFoundError,
    PinpadProtocolError,
    PinpadTimeoutError,
    TraceFunc,
    find_pinpad_ports,
)

ABORT_INTERVAL = 0.65

#: How long to keep sending abort() after the user asks for cancellation.
#: The pinpad normally answers with code 2000 within a few hundred ms; do
#: not wait for the whole operation timeout if it stays silent.
CANCEL_GRACE = 5.0

#: How many abort frames to send when the operation timeout expires, and
#: how long to wait for the pinpad's final answer after each one.  Without
#: this the host closes the port while the pinpad is still in the middle of
#: a MasterCall exchange and the screen stays on "подождите".
GRACE_ABORT_COUNT = 3
GRACE_WAIT = 0.5


@dataclass
class PaymentResult:
    """Outcome of an operation.

    ``code`` is the pinpad result code (``-1`` if no answer was parsed),
    ``text`` a human readable message, ``messages`` the raw answers and
    ``request_id`` the unique identifier sent with the operation (tag
    ``5F0A``) -- kept even on timeout/cancel so the operation can be
    looked up on the pinpad by RequestID afterwards.
    """

    status: PaymentStatus
    code: int = -1
    text: str = ''
    messages: list[Message] = field(default_factory=list)
    response: MsbResponse | None = None
    request_id: int | None = None

    @property
    def request_id_hex(self) -> str | None:
        """RequestID as the 8-digit hex string used by ``sb_pilot``."""
        return None if self.request_id is None else f'{self.request_id:08X}'


class SberPinPad:
    """Client for Sberbank pinpads speaking the Pilot MSB protocol.

    ``SberPinPad()`` discovers the device by USB id (``1234:0101`` or
    ``2fb8:110c``) and probes the matching ports with a safe handshake.
    ``SberPinPad(port='/dev/ttyACM1')``
    skips discovery.  Amounts are in kopecks.  ``trace`` is an optional
    ``(direction, raw_frame)`` callback for every frame on the wire.

    While an operation runs, pinpad ``MasterCall`` requests (0xA0) are
    answered automatically: LAN requests open a TCP connection from this
    host to the address the pinpad asks for and relay raw bytes through it
    (the pinpad has no network of its own over USB), ``RunScreen`` (0xC0)
    is answered with ``Continue``.  Pass ``mastercall_handler`` to customise
    (e.g. a fake socket factory in tests) or ``lan_proxy=False`` to disable
    answering entirely (the operation then stalls on the first MasterCall,
    as it did before this support existed).
    """

    def __init__(self, port: str | None = None, baudrate: int = 115200,
                 timeout: float = 10.0, trace: TraceFunc | None = None,
                 mastercall_handler: MasterCallHandler | None = None,
                 lan_proxy: bool = True):
        self.timeout = timeout
        self.cancel_grace = CANCEL_GRACE
        self._transport: MsbTransport | None = None
        self._info: PinpadInfo | None = None
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._active = False
        if mastercall_handler is not None:
            self._mastercall: MasterCallHandler | None = mastercall_handler
        else:
            self._mastercall = (MasterCallHandler(socket_trace=trace)
                                if lan_proxy else None)
        if (trace is not None and self._mastercall is not None
                and getattr(self._mastercall, 'socket_trace', None) is None):
            try:
                self._mastercall.socket_trace = trace
            except Exception:
                pass

        if port is not None:
            self._transport = MsbTransport(port, baudrate, timeout, trace)
            return

        ports = find_pinpad_ports()
        if not ports:
            raise PinpadNotFoundError('Sberbank pinpad (1234:0101/2fb8:110c) is not connected')
        errors = []
        for candidate in ports:
            transport = None
            try:
                transport = MsbTransport(candidate, baudrate, timeout, trace)
                info = self._handshake(transport)
            except (PinpadError, OSError) as exc:
                errors.append(f'{candidate}: {exc}')
                if transport is not None:
                    transport.close()
                continue
            self._transport = transport
            self._info = info
            break
        if self._transport is None:
            raise PinpadNotFoundError(
                'no pinpad answered the handshake: ' + '; '.join(errors)
            )

    @property
    def port(self) -> str:
        return self._transport.port

    @property
    def info(self) -> PinpadInfo | None:
        return self._info

    def _handshake(self, transport: MsbTransport, timer: bytes | None = None) -> PinpadInfo:
        timer = timer if timer is not None else current_timer()
        transport.send(connect(timer))
        info = parse_info(transport.receive(self.timeout))
        if info.timer != timer:
            raise PinpadProtocolError(
                f'pinpad echoed timer {info.timer.hex()} instead of {timer.hex()}'
            )
        return info

    def check(self) -> PinpadInfo:
        """Handshake with the pinpad and return its identification."""
        transport = self._require_transport()
        info = self._handshake(transport)
        self._info = info
        return info

    def pay(self, amount: int, timeout: float = 120.0,
            request_id: int | str | bytes | bytearray | None = None) -> PaymentResult:
        """Start a payment for ``amount`` kopecks and follow the operation.

        ``request_id`` (``sb_pilot`` ``/q=``) uniquely identifies the
        operation on the pinpad; a fresh one is generated when omitted.
        The caller should persist ``result.request_id`` to be able to
        query the operation status after a failure.
        """
        rid = generate_request_id() if request_id is None else parse_request_id(request_id)
        return self._run_operation(payment(amount, request_id=rid), timeout,
                                   request_id=rid)

    def wait_card(self, amount: int = 0, timeout: float = 120.0,
                  request_id: int | str | bytes | bytearray | None = None) -> PaymentResult:
        """Wait for a card to be presented (``sb_pilot 53``)."""
        rid = None if request_id is None else parse_request_id(request_id)
        return self._run_operation(wait_card(amount, request_id=rid), timeout,
                                   request_id=rid)

    def _run_operation(self, message: Message, timeout: float,
                       request_id: int | None = None) -> PaymentResult:
        transport = self._require_transport()
        with self._lock:
            self._cancel.clear()
            self._active = True
        try:
            self._handshake(transport)
            transport.send(message)
            messages: list[Message] = []
            deadline = time.monotonic() + timeout
            last_abort = 0.0
            aborted = False
            cancel_started = 0.0
            while time.monotonic() < deadline:
                now = time.monotonic()
                if self._cancel.is_set():
                    if not cancel_started:
                        cancel_started = now
                    if now - last_abort >= ABORT_INTERVAL:
                        transport.send(abort())
                        last_abort = now
                        aborted = True
                    # Give the pinpad a short, bounded time to acknowledge
                    # the abort instead of waiting for the full timeout.
                    if now - cancel_started >= self.cancel_grace:
                        break
                # Unsolicited 0xA8 notifications for asynchronous LAN reads
                # (CommsReadNotifyHandler in sb_pilot): the pinpad then
                # issues a Read to fetch the announced bytes.
                for notify in self._pending_notifications():
                    try:
                        transport.send(notify)
                    except (PinpadError, OSError):
                        pass
                try:
                    raw = transport.receive(0.2)
                except PinpadTimeoutError:
                    continue
                messages.append(raw)
                try:
                    response = parse_response(raw)
                except ValueError:
                    continue
                if response.kind == 'notification':
                    # MasterCall/RunScreen request: the pinpad waits for a
                    # protocol Response before it will continue the
                    # operation (tspRunPilotCommandMsb loop in sb_pilot).
                    self._answer_notification(transport, response)
                    continue
                if not response.complete:
                    # Intermediate TLV message without a result code.
                    continue
                # The first answer with a result code is the result of the
                # operation: sb_pilot finishes as soon as RecvPinpadMMCommand
                # returns a code (0 means success).
                return self._result_from_response(
                    response, raw, messages, request_id)
            # The deadline expired (or the user asked for cancellation).
            # If we already sent abort() for a cancellation, do not spend
            # extra time on the timeout grace path.
            grace = None
            if not cancel_started:
                grace = self._graceful_finish(transport)
            if grace is not None:
                raw, response = grace
                messages.append(raw)
                return self._result_from_response(
                    response, raw, messages, request_id)
            status = (PaymentStatus.CANCELLED
                      if aborted or cancel_started else PaymentStatus.TIMEOUT)
            text = ''
            if messages:
                try:
                    last = parse_response(messages[-1])
                except ValueError:
                    last = None
                if (last is not None and last.kind != 'notification'
                        and last.kind != 'tagged'):
                    text = screen_text(messages[-1].data)
            return PaymentResult(status=status, messages=messages, text=text,
                                 request_id=request_id)
        finally:
            with self._lock:
                self._active = False

    @staticmethod
    def _result_from_response(response: MsbResponse, raw: Message,
                              messages: list[Message],
                              request_id: int | None) -> PaymentResult:
        status = classify_code(response.code)
        # Tagged answers are binary TLV: screen_text() on them only produces
        # garbage.  Their text comes from describe_code() (e.g. 4521) or
        # stays empty; the numeric code is printed separately by callers.
        text = response.message
        if not text and response.kind != 'tagged':
            text = screen_text(raw.data)
        # The RequestID echoed in a tagged answer is authoritative; fall
        # back to the one sent with the operation.
        rid = response.request_id if response.request_id is not None else request_id
        return PaymentResult(status=status, code=response.code, text=text,
                             messages=messages, response=response,
                             request_id=rid)

    def _graceful_finish(self, transport):
        """Send abort a few times and wait for the pinpad's final answer."""
        for _ in range(GRACE_ABORT_COUNT):
            try:
                transport.send(abort())
            except (PinpadError, OSError):
                break
            try:
                raw = transport.receive(GRACE_WAIT)
            except PinpadTimeoutError:
                continue
            try:
                response = parse_response(raw)
            except ValueError:
                continue
            if response.kind != 'notification' and response.complete:
                return raw, response
        return None

    def _pending_notifications(self) -> list[Message]:
        handler = getattr(self, '_mastercall', None)
        if handler is None:
            if not hasattr(self, '_mastercall'):
                handler = self._mastercall = MasterCallHandler()
            else:
                return []
        poll = getattr(handler, 'poll_notifications', None)
        if poll is None:
            return []
        try:
            return list(poll() or [])
        except Exception:
            return []

    def _answer_notification(self, transport, response: MsbResponse) -> None:
        handler = getattr(self, '_mastercall', None)
        if handler is None:
            if not hasattr(self, '_mastercall'):
                # Instance built without __init__ (tests): default handler.
                handler = self._mastercall = MasterCallHandler()
            else:
                return
        try:
            reply = handler.handle(response)
        except Exception:
            return
        if reply is None:
            return
        try:
            transport.send(reply)
        except (PinpadError, OSError):
            pass

    def request_cancel(self) -> None:
        """Set the cancellation flag without performing any I/O.

        Safe to call from a signal handler or a background thread: the
        operation loop picks the flag up and sends ``abort()`` itself.
        """
        self._cancel.set()

    def cancel(self) -> None:
        """Request cancellation of a running operation.

        If no operation is running, the abort command is sent immediately.
        """
        self.request_cancel()
        with self._lock:
            active = self._active
        if not active:
            try:
                self._require_transport().send(abort())
            except (PinpadError, OSError):
                pass

    def _require_transport(self) -> MsbTransport:
        if self._transport is None:
            raise PinpadError('pinpad is closed')
        return self._transport

    def close(self) -> None:
        handler = getattr(self, '_mastercall', None)
        if handler is not None:
            handler.close()
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def __enter__(self) -> SberPinPad:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
