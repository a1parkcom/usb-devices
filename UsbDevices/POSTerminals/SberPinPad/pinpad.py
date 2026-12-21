"""High level Sberbank pinpad client."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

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
    PinpadBusyError,
    PinpadError,
    PinpadNotFoundError,
    PinpadProtocolError,
    PinpadTimeoutError,
    TraceFunc,
    find_pinpad_ports,
)

#: Interval between abort frames during cancellation.
ABORT_INTERVAL = 0.65
#: Bounded wait for the pinpad to acknowledge a user-requested cancellation.
CANCEL_GRACE = 5.0
#: Number of abort frames sent when the operation timeout expires.
GRACE_ABORT_COUNT = 3
#: Wait for the final pinpad answer after each timeout abort.
GRACE_WAIT = 0.5


@dataclass
class PaymentResult:
    """Outcome of an operation.

    ``request_id`` is the identifier sent with the operation (tag ``5F0A``);
    it is kept even on timeout/cancel so the operation can be looked up on
    the pinpad afterwards.
    """

    status: PaymentStatus
    code: int = -1
    text: str = ''
    messages: list[Message] = field(default_factory=list)
    response: MsbResponse | None = None
    request_id: int | None = None

    @property
    def request_id_hex(self) -> str | None:
        """RequestID as an 8-digit hex string."""
        return None if self.request_id is None else f'{self.request_id:08X}'


class SberPinPad:
    """Client for Sberbank pinpads speaking the Pilot MSB protocol.

    ``SberPinPad()`` finds the device by USB id and probes the matching
    ports with a handshake; ``SberPinPad(port='/dev/ttyACM1')`` skips
    discovery.  Amounts are in kopecks.  ``trace`` receives
    ``(direction, raw_frame)`` for every frame, including the LAN proxy.

    While an operation runs, pinpad ``MasterCall`` (0xA0) and ``RunScreen``
    (0xC0) requests are answered automatically; LAN requests open a TCP
    connection to the address supplied by the pinpad.
    """

    def __init__(self, port: str | None = None, baudrate: int = 115200,
                 timeout: float = 10.0, trace: TraceFunc | None = None):
        self.timeout = timeout
        self.cancel_grace = CANCEL_GRACE
        self._transport: MsbTransport | None = None
        self._info: PinpadInfo | None = None
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._operation_lock = threading.Lock()
        self._active = False
        self._used_request_ids: set[int] = set()
        self._mastercall = MasterCallHandler(socket_trace=trace)

        if port is not None:
            self._transport = MsbTransport(port, baudrate, timeout, trace)
            return

        ports = find_pinpad_ports()
        if not ports:
            raise PinpadNotFoundError('Sberbank pinpad is not connected')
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
    def is_busy(self) -> bool:
        """True while a payment is in progress, from command to result."""
        with self._lock:
            return self._active

    @property
    def port(self) -> str:
        return self._transport.port

    @property
    def info(self) -> PinpadInfo | None:
        return self._info

    def _handshake(self, transport: MsbTransport, timer: bytes | None = None) -> PinpadInfo:
        transport.reset()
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
        with self._operation_lock:
            transport = self._require_transport()
            info = self._handshake(transport)
            self._info = info
            return info

    def pay(self, amount: int, timeout: float = 120.0,
            request_id: int | str | bytes | bytearray | None = None) -> PaymentResult:
        """Start a payment for ``amount`` kopecks.

        ``request_id`` (tag ``5F0A``) identifies the operation on the pinpad;
        a fresh one is generated when omitted.  Persist
        ``result.request_id`` to query the operation after a failure.
        """
        with self._lock:
            if self._active:
                raise PinpadBusyError('another operation is running')
            rid = generate_request_id() if request_id is None else parse_request_id(request_id)
            if rid in self._used_request_ids:
                logger.warning('RequestID %08X was already used, generating a fresh one', rid)
                rid = generate_request_id()
            self._used_request_ids.add(rid)
        return self._run_operation(payment(amount, request_id=rid), timeout,
                                   request_id=rid)

    def wait_card(self, amount: int = 0, timeout: float = 120.0,
                  request_id: int | str | bytes | bytearray | None = None) -> PaymentResult:
        """Wait for a card to be presented (``sb_pilot 53``)."""
        with self._lock:
            if self._active:
                raise PinpadBusyError('another operation is running')
            rid = None if request_id is None else parse_request_id(request_id)
        return self._run_operation(wait_card(amount, request_id=rid), timeout,
                                   request_id=rid)

    def _run_operation(self, message: Message, timeout: float,
                       request_id: int | None = None) -> PaymentResult:
        with self._operation_lock:
            return self._run_operation_locked(message, timeout, request_id)

    def _run_operation_locked(self, message: Message, timeout: float,
                              request_id: int | None) -> PaymentResult:
        transport = self._require_transport()
        with self._lock:
            self._cancel.clear()
        try:
            self._handshake(transport)
            # Busy from the operation command until its result (or the
            # abort/timeout grace) is processed.
            with self._lock:
                self._active = True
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
                    if now - cancel_started >= self.cancel_grace:
                        break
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
                    self._answer_notification(transport, response)
                    continue
                if not response.complete:
                    continue
                return self._result_from_response(
                    response, raw, messages, request_id)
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
        except (PinpadError, OSError) as exc:
            logger.warning('Pinpad operation failed, aborting: %s', exc)
            self._cleanup(transport)
            raise
        finally:
            with self._lock:
                self._active = False
            transport.reset()

    def _cleanup(self, transport: MsbTransport) -> None:
        """Best-effort abort and release of LAN channels after a failure."""
        try:
            transport.send(abort())
        except (PinpadError, OSError):
            pass
        handler = self._mastercall
        if handler is not None:
            try:
                handler.close()
            except Exception:
                pass
        transport.reset()

    @staticmethod
    def _result_from_response(response: MsbResponse, raw: Message,
                              messages: list[Message],
                              request_id: int | None) -> PaymentResult:
        status = classify_code(response.code)
        # Tagged and fixed answers are binary; screen_text() would produce
        # garbage.  Only short answers carry printable screen text.
        text = response.message
        if not text and response.kind == 'short':
            text = screen_text(raw.data)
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
        handler = self._mastercall
        if handler is None:
            return []
        poll = getattr(handler, 'poll_notifications', None)
        if poll is None:
            return []
        try:
            return list(poll() or [])
        except Exception:
            return []

    def _answer_notification(self, transport, response: MsbResponse) -> None:
        handler = self._mastercall
        if handler is None:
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
        """Set the cancellation flag without I/O (safe from any thread)."""
        self._cancel.set()

    def cancel(self) -> None:
        """Request cancellation; send abort immediately if idle."""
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
        if self._mastercall is not None:
            self._mastercall.close()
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
