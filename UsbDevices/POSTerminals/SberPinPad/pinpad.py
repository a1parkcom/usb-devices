"""High level Sberbank pinpad client."""
from __future__ import annotations

import logging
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
    PinpadBusyError,
    PinpadError,
    PinpadNotFoundError,
    PinpadProtocolError,
    PinpadTimeoutError,
    TraceFunc,
    find_pinpad_ports,
)

logger = logging.getLogger(__name__)

#: Interval between abort frames while the terminal is being released.
ABORT_INTERVAL = 0.65
#: Maximum time spent trying to release the terminal.
CANCEL_GRACE = 5.0
#: Handshake is short so a cancellation request is picked up quickly.
HANDSHAKE_TIMEOUT = 3.0
#: Maximum number of RequestIDs remembered to avoid terminal duplicates.
MAX_REMEMBERED_REQUEST_IDS = 100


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

    Only one operation may run at a time.  A second call raises
    :class:`PinpadBusyError`; the caller decides whether to cancel the
    running operation first.
    """

    def __init__(self, port: str | None = None, baudrate: int = 115200,
                 timeout: float = 10.0, trace: TraceFunc | None = None):
        self.timeout = timeout
        self.cancel_grace = CANCEL_GRACE
        self._port = port
        self._baudrate = baudrate
        self._trace = trace
        self._transport: MsbTransport | None = None
        self._info: PinpadInfo | None = None
        self._cancel = threading.Event()
        # Single source of truth: held exactly while an operation runs.
        self._operation_lock = threading.Lock()
        self._ids_lock = threading.Lock()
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
        """True while an operation runs, including its handshake."""
        return self._operation_lock.locked()

    @property
    def port(self) -> str:
        return self._transport.port

    @property
    def info(self) -> PinpadInfo | None:
        return self._info

    # -- handshake --------------------------------------------------------

    def _handshake(self, transport: MsbTransport) -> PinpadInfo:
        for attempt in range(2):
            timer = current_timer()
            transport.reset()
            transport.send(connect(timer), timeout=HANDSHAKE_TIMEOUT)
            try:
                info = parse_info(transport.receive(HANDSHAKE_TIMEOUT))
            except PinpadTimeoutError:
                if self._cancel.is_set():
                    raise
                continue
            if info.timer == timer:
                return info
            # A stale frame from the previous operation: release the
            # terminal and try once with a fresh timer.
            logger.warning('Stale handshake answer, retrying with a fresh timer')
            self._release(transport)
        raise PinpadProtocolError('pinpad did not echo the handshake timer')

    def check(self) -> PinpadInfo:
        """Handshake with the pinpad and return its identification."""
        if not self._operation_lock.acquire(blocking=False):
            raise PinpadBusyError('another operation is running')
        try:
            transport = self._require_transport()
            info = self._handshake(transport)
            self._info = info
            return info
        finally:
            self._operation_lock.release()

    # -- operations -------------------------------------------------------

    def pay(self, amount: int, timeout: float = 120.0,
            request_id: int | str | bytes | bytearray | None = None) -> PaymentResult:
        """Start a payment for ``amount`` kopecks.

        ``request_id`` (tag ``5F0A``) identifies the operation on the pinpad;
        a fresh one is generated when omitted.  Persist
        ``result.request_id`` to query the operation after a failure.
        """
        rid = self._new_request_id(request_id)
        return self._run_operation(payment(amount, request_id=rid), timeout,
                                   request_id=rid)

    def wait_card(self, amount: int = 0, timeout: float = 120.0,
                  request_id: int | str | bytes | bytearray | None = None) -> PaymentResult:
        """Wait for a card to be presented (``sb_pilot 53``)."""
        rid = None if request_id is None else parse_request_id(request_id)
        return self._run_operation(wait_card(amount, request_id=rid), timeout,
                                   request_id=rid)

    def _new_request_id(self, value: int | str | bytes | bytearray | None) -> int:
        rid = generate_request_id() if value is None else parse_request_id(value)
        with self._ids_lock:
            if rid in self._used_request_ids:
                logger.warning('RequestID %08X was already used, generating a fresh one', rid)
                rid = generate_request_id()
            self._used_request_ids.add(rid)
            if len(self._used_request_ids) > MAX_REMEMBERED_REQUEST_IDS:
                self._used_request_ids.clear()
                self._used_request_ids.add(rid)
        return rid

    def _run_operation(self, message: Message, timeout: float,
                       request_id: int | None = None) -> PaymentResult:
        if not self._operation_lock.acquire(blocking=False):
            raise PinpadBusyError('another operation is running')
        try:
            return self._run_operation_locked(message, timeout, request_id)
        finally:
            self._operation_lock.release()

    def _run_operation_locked(self, message: Message, timeout: float,
                              request_id: int | None) -> PaymentResult:
        transport = self._require_transport()
        self._cancel.clear()
        expected_timer = message.data[3:6]
        try:
            self._handshake(transport)
            transport.send(message)
            messages: list[Message] = []
            deadline = time.monotonic() + timeout
            last_abort = 0.0
            cancel_started = 0.0
            while time.monotonic() < deadline:
                now = time.monotonic()
                if self._cancel.is_set():
                    cancel_started = now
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
                if raw.data[3:6] != expected_timer:
                    logger.warning('Stale answer from a previous operation, ignored')
                    continue
                return self._result_from_response(
                    response, raw, messages, request_id)

            # User cancellation or deadline: release the terminal the same
            # way in both cases and collect the final answer if it arrives.
            final = self._abort_until_answer(transport, expected_timer)
            if final is not None:
                raw, response = final
                # An abort answer (2000) is our own cleanup, not the result
                # of a timed-out operation.  A late real result is accepted.
                if cancel_started or response.code != 2000:
                    messages.append(raw)
                    return self._result_from_response(
                        response, raw, messages, request_id)
            status = (PaymentStatus.CANCELLED if cancel_started
                      else PaymentStatus.TIMEOUT)
            text = ''
            if messages:
                try:
                    last = parse_response(messages[-1])
                except ValueError:
                    last = None
                if (last is not None and last.kind == 'short'):
                    text = screen_text(messages[-1].data)
            return PaymentResult(status=status, messages=messages, text=text,
                                 request_id=request_id)
        except (PinpadError, OSError) as exc:
            logger.warning('Pinpad operation failed, aborting: %s', exc)
            self._release(transport)
            raise
        finally:
            transport.reset()

    # -- terminal release --------------------------------------------------

    def _abort_until_answer(self, transport: MsbTransport,
                            expected_timer: bytes | None = None,
                            budget: float | None = None):
        """Send abort repeatedly until a final answer or a bounded wait."""
        budget = self.cancel_grace if budget is None else budget
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            try:
                transport.send(abort(), timeout=ABORT_INTERVAL)
            except (PinpadError, OSError):
                break
            try:
                raw = transport.receive(ABORT_INTERVAL)
            except PinpadTimeoutError:
                continue
            try:
                response = parse_response(raw)
            except ValueError:
                continue
            if (response.kind != 'notification' and response.complete
                    and (expected_timer is None
                         or raw.data[3:6] == expected_timer)):
                return raw, response
        return None

    def _release(self, transport: MsbTransport) -> None:
        """Best-effort release of the terminal and its LAN channels."""
        try:
            transport.send(abort(), timeout=ABORT_INTERVAL)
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

    # -- notifications ----------------------------------------------------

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

    def _answer_notification(self, transport: MsbTransport, response: MsbResponse) -> None:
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

    # -- lifecycle --------------------------------------------------------

    def request_cancel(self) -> None:
        """Set the cancellation flag without I/O (safe from any thread)."""
        self._cancel.set()

    def cancel(self) -> None:
        """Request cancellation; send abort immediately if idle."""
        self.request_cancel()
        if not self.is_busy:
            try:
                self._require_transport().send(abort())
            except (PinpadError, OSError):
                pass

    def _require_transport(self) -> MsbTransport:
        if self._transport is None:
            raise PinpadError('pinpad is closed')
        if not self._transport.is_open:
            logger.warning('Pinpad port is gone, reopening %s', self._port)
            self._transport.close()
            self._transport = MsbTransport(
                self._port, self._baudrate, self.timeout, self._trace)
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
