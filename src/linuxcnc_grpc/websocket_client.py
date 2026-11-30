"""
Python client for the WebSocket bridge.

    from linuxcnc_pb import linuxcnc_pb2
    from linuxcnc_grpc.websocket_client import WebSocketClient, LinuxCNCWebSocketStub

    with WebSocketClient("ws://machine:8080") as client:
        stub = LinuxCNCWebSocketStub(client)
        status = stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        with stub.StreamStatus(linuxcnc_pb2.StreamStatusRequest(interval_ms=100)) as stream:
            for status in stream:
                ...

A gRPC client is the better choice wherever gRPC is available; this one exists
for places where only a WebSocket gets through, and to test the bridge. It
needs the optional `websockets` package (`pip install 'linuxcnc-grpc[websocket]'`);
without it, importing this module raises ModuleNotFoundError saying so.
"""

import collections
import contextlib
import inspect
import ipaddress
import itertools
import logging
import math
import queue
import socket
import threading
import time
import weakref
from urllib.parse import urlsplit

import grpc
from google.protobuf import message_factory
from google.protobuf.message import DecodeError
from grpc_health.v1 import health_pb2

try:
    from websockets.exceptions import ConnectionClosed
    from websockets.frames import CloseCode
    from websockets.sync.client import ClientConnection, connect as connect_websocket
except ModuleNotFoundError as missing_module:
    # Only a missing `websockets` (or a part of it, in a release older than
    # the one required) is said to be one: anything else is raised as it is.
    if missing_module.name is None or missing_module.name.partition(".")[0] != "websockets":
        raise
    raise ModuleNotFoundError(
        "linuxcnc_grpc.websocket_client needs the 'websockets' package (15.0 or newer), "
        "which is not installed or is too old. Install it with: "
        "pip install 'linuxcnc-grpc[websocket]'",
        name="websockets",
    ) from missing_module

from linuxcnc_pb import hal_pb2, linuxcnc_pb2, websocket_pb2

from .stop_commands import encoded_request_only_stops_things
from .websocket_bridge import (
    DEFAULT_MAX_MESSAGE_BYTES,
    SEND_BUFFER_BYTES,
    SEND_COMMAND_METHOD,
    UNWAITED_WRITE_BUFFER_BYTES,
    WEBSOCKET_SUBPROTOCOL,
    WRITE_STALL_TIMEOUT_SECONDS,
    QueuedWriteSocket,
    WriteTicket,
    connection_with_queued_writes,
)

logger = logging.getLogger(__name__)

# call_id is a uint32 on the wire.
MAX_CALL_ID = 2**32 - 1

# The longest deadline a frame can carry: timeout_ms is a uint32 (49.7 days).
MAX_TIMEOUT_MILLISECONDS = 2**32 - 1

# Messages of one stream kept for a caller that has not read them yet. One
# more ends the stream with RESOURCE_EXHAUSTED.
DEFAULT_MAX_BUFFERED_STREAM_MESSAGES = 1024

# A call made with a timeout is given up locally this long after the timeout,
# so the server's own DEADLINE_EXCEEDED normally arrives first.
LOCAL_DEADLINE_MARGIN_SECONDS = 1.0

# How long close() lets the WebSocket closing handshake take.
CLOSE_HANDSHAKE_TIMEOUT_SECONDS = 2.0

# How long close() waits for that handshake to return before it shuts the
# socket down instead. It comes after the flush of the stops below, so
# close() takes up to about STOP_FLUSH_TIMEOUT_SECONDS longer while a stop is
# unwritten (about 10 s in all), and no longer otherwise.
CLOSE_TIMEOUT_SECONDS = 5.0

# How long close() (and leaving the client's `with` block, the finalizer of a
# client dropped without close(), an unreadable frame from the server) lets
# the stops still queued be handed to the connection and written to the
# socket before it closes the connection. Spent only while a stop is
# unwritten; it bounds both halves together.
STOP_FLUSH_TIMEOUT_SECONDS = 5.0


def _client_frame_bytes(payload_length: int) -> int:
    """
    The size on the wire of one frame this client sends with
    `payload_length` bytes of payload (RFC 6455, section 5.2): 2 bytes of
    header, 2 more for a payload of 126 to 65535 bytes or 8 more for a
    larger one, and the 4-byte mask every client frame carries. The client
    sends without compression (`compression=None`) and never fragments, so
    a message is exactly one such frame. A stop reserves exactly this in
    the writer before it is handed over: more would be room nobody uses,
    which a cancel or pong written meanwhile could need.
    """
    if payload_length < 126:
        extended_length_bytes = 0
    elif payload_length < 65536:
        extended_length_bytes = 2
    else:
        extended_length_bytes = 8
    return payload_length + 2 + extended_length_bytes + 4


# When the constructor fails while starting the client's threads, how long
# it waits for a thread whose start was interrupted to show that it runs.
# One that was launched shows it at once; one that was not never does. A
# thread that shows up later still does nothing (see `_run_client_worker`).
WORKER_LAUNCH_WAIT_SECONDS = 1.0

_STATUS_CODE_BY_NUMBER = {status_code.value[0]: status_code for status_code in grpc.StatusCode}

_FRAME_HEADERS = "headers"
_FRAME_MESSAGE = "message"
_FRAME_END = "end"

_CONNECTION_CLOSED = "WebSocket connection closed"

# The `start_outcome` of a call whose `start` frame is with the connection.
_START_SENT = "start sent"

# What a caller that stops waiting for a stop is told (see `_PendingCall.is_stop`).
_STOP_STILL_SENT = (
    "a stop is not taken back: it is still sent (or was sent) while the connection "
    "stays open, and its answer will not be reported"
)

# Appended to the details of a stop that could not be sent at all.
_STOP_NOT_SENT = "This stop was not sent"

# Why a call made after close() began fails.
_CLIENT_IS_CLOSING = "The client is closing the WebSocket connection"

# Put on the sender's queue by close() (and by the finalizer of a dropped
# client): hand over every stop still registered and not sent, then end.
_FLUSH_STOPS_AND_END = "flush the stops and end"


class WebSocketRpcError(Exception):
    """
    A call ended with a status other than OK.

    This is not a `grpc.RpcError`: code written for a gRPC channel that
    catches `grpc.RpcError` does not catch it. It has no `code()` or
    `details()` methods; the status is in the two attributes.

    Attributes:
        code: The status, a `grpc.StatusCode`. UNAVAILABLE when the WebSocket
            connection closed before the call ended; the details then say
            how it closed.
        details: The status message.
        reason: The server's `linuxcnc-grpc-reason` trailing metadata, as
            the bridge passed it on in `CallEnd.reason`, empty when the
            server set none: "not-connected" (the server is waiting for
            LinuxCNC), "linuxcnc-gone" (the LinuxCNC it was attached to has
            gone) and "status-unreadable" (LinuxCNC is connected, but its
            status cannot be read right now) with UNAVAILABLE, and
            "ini-not-read-in-cycle" (GetMachineConfig before the server has
            read the INI file) with FAILED_PRECONDITION. Only the first two
            mean LinuxCNC is not there. A closed connection, a local timeout
            or cancel, and a refusal by the bridge never set it.
    """

    def __init__(self, code: grpc.StatusCode, details: str, reason: str = ""):
        super().__init__(f"{code.name}: {details}")
        self.code = code
        self.details = details
        self.reason = reason

    def __reduce__(self):
        # The default would rebuild the error from its one-string message.
        return (type(self), (self.code, self.details, self.reason))


def _checked_timeout_seconds(timeout, argument_name: str = "timeout"):
    """
    `timeout` in seconds, checked: None for no limit, else at most
    `MAX_TIMEOUT_MILLISECONDS` / 1000 (49.7 days), an int or a float.

    The rules of every timeout of the client: None and infinity mean no
    limit, and a longer timeout counts as the longest. So a deadline made
    from it is always one a thread can wait for.

    Raises:
        TypeError: `timeout` is not a number (a bool is not one).
        ValueError: `timeout` is negative or NaN.
    """
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise TypeError(f"{argument_name} must be a number of seconds or None, not {timeout!r}")
    if isinstance(timeout, int):
        # Before the float checks: an int beyond the range of a float makes
        # them raise OverflowError. Comparing it with a float does not.
        if timeout < 0:
            # Without the value: the text of a huge int is refused too.
            raise ValueError(f"{argument_name} must not be negative")
        return min(timeout, MAX_TIMEOUT_MILLISECONDS / 1000.0)
    if math.isnan(timeout):
        raise ValueError(f"{argument_name} must be a number of seconds or None, not NaN")
    if timeout < 0:
        raise ValueError(f"{argument_name} must not be negative: {timeout!r}")
    if math.isinf(timeout):
        return None
    return min(timeout, MAX_TIMEOUT_MILLISECONDS / 1000.0)


def _checked_positive_count(count, argument_name: str) -> int:
    """
    `count` checked as a number of messages or bytes: a whole number of at
    least 1. Checked where it is given, before anything is sent: used
    unchecked, a bad value fails only once the first message arrives, in the
    reader thread, which ends the connection for every call on it.

    Raises:
        TypeError: `count` is not an int (a bool is not one).
        ValueError: `count` is less than 1.
    """
    if isinstance(count, bool) or not isinstance(count, int):
        raise TypeError(f"{argument_name} must be a whole number, not {count!r}")
    if count < 1:
        raise ValueError(f"{argument_name} must be at least 1, not {count}")
    return count


def timeout_to_milliseconds(timeout) -> int | None:
    """
    The `timeout_ms` to send for a `timeout` in seconds, or None for no deadline.

    None and infinity mean no deadline. A timeout is rounded up to whole
    milliseconds, and one longer than `MAX_TIMEOUT_MILLISECONDS` is sent as
    that (49.7 days).

    Raises:
        TypeError: `timeout` is not a number (a bool is not one).
        ValueError: `timeout` is negative or not a number (NaN).
    """
    timeout_seconds = _checked_timeout_seconds(timeout)
    if timeout_seconds is None:
        return None
    if isinstance(timeout_seconds, int):
        return timeout_seconds * 1000
    if timeout_seconds >= MAX_TIMEOUT_MILLISECONDS / 1000.0:
        return MAX_TIMEOUT_MILLISECONDS
    return math.ceil(timeout_seconds * 1000)


def _is_loopback_url(url: str) -> bool:
    host_name = urlsplit(url).hostname
    if host_name is None:
        return False
    if host_name == "localhost":
        return True
    try:
        return ipaddress.ip_address(host_name).is_loopback
    except ValueError:
        return False


def _describe_close(connection_closed: ConnectionClosed) -> str:
    """How the connection ended, for the details of the calls that fail with it."""
    received_close = connection_closed.rcvd
    sent_close = connection_closed.sent
    server_closed_first = received_close is not None and (
        sent_close is None or connection_closed.rcvd_then_sent
    )
    if server_closed_first:
        description = f"the server closed it with code {received_close.code}"
        close_reason = received_close.reason
    elif sent_close is not None:
        description = f"this client closed it with code {sent_close.code}"
        close_reason = sent_close.reason
    else:
        description = "the connection was lost"
        close_reason = ""
        if connection_closed.__cause__ is not None:
            close_reason = (
                f"{type(connection_closed.__cause__).__name__}: {connection_closed.__cause__}"
            )
    if close_reason:
        description += f" ({close_reason})"
    return f"{_CONNECTION_CLOSED}: {description}"


def _wait_on(condition: threading.Condition, is_done, until: float | None) -> bool:
    """
    Wait on `condition` (held by the caller) until `is_done()` or until the
    `time.monotonic()` value `until` passes. Returns `is_done()`.

    Each single wait is at most `threading.TIMEOUT_MAX`: a longer one raises
    OverflowError ("timestamp out of range for platform time_t").
    """
    if until is not None and math.isnan(until):
        # `seconds_left <= 0` would never be true, and `wait(nan)` returns
        # at once: a wait that never ends, at full CPU.
        raise ValueError("A wait cannot end at NaN")
    while not is_done():
        if until is None:
            condition.wait()
            continue
        seconds_left = until - time.monotonic()
        if seconds_left <= 0:
            return False
        condition.wait(min(seconds_left, threading.TIMEOUT_MAX))
    return True


def _earliest_deadline(*deadlines: float | None) -> float | None:
    """The earliest of the `time.monotonic()` values given; None stands for none."""
    set_deadlines = [deadline for deadline in deadlines if deadline is not None]
    return min(set_deadlines) if set_deadlines else None


class _PendingCall:
    """
    One call of the client: frames received for it, waiting for the caller to
    read them, and how far its `start` frame got.

    The `start_*` and `cancel_after_start` attributes are read and written
    under the client's `_lock`.
    """

    def __init__(self, call_id: int, max_buffered_messages: int, is_unary: bool = False):
        self.call_id = call_id
        # True for a SendCommand that only stops something (an E-stop, a
        # jog stop, ...; `encoded_request_only_stops_things`), whatever its
        # timeout (0 included). Judged once, in `_start_call`. Nothing its
        # caller does once the call is made decides whether it is sent: a
        # timeout, an interrupt, `cancel()` or a dropped stream only decide
        # whether the caller hears the answer. Its `start` is never
        # withdrawn or taken back and no `cancel` frame is sent for it; it
        # waits for room without a deadline, and its id stays taken until
        # its `end` or the end of the connection. Only the end of the
        # connection keeps it from going out ("This stop was not sent"):
        # close() first lets the stops out (`_flush_queued_stops`).
        self.is_stop = False
        # True once `_start_call` has put the `start` in the sender's queue.
        self.start_queued = False
        # A stop's first response message, kept whether or not its caller
        # read it, so that its `end` can report it if the caller has left
        # by then (see `_report_unheard_stop_answer`). Under `_state`.
        self.unheard_answer = None
        self._max_buffered_messages = max_buffered_messages
        # A unary call keeps its first response message and counts every
        # one (`response_message_count`), so that the caller can tell one
        # from several however fast they arrive. It never overflows.
        self._is_unary = is_unary
        self.response_message_count = 0
        self._state = threading.Condition()
        self._buffered_messages = collections.deque()
        self._headers_received = False
        # (status code, details) once the call is over for the caller. Kept,
        # so every reader of the call sees it.
        self._final_status = None
        # True once the caller will read no more messages: it dropped the
        # stream, or the call ended locally. Messages still arriving are
        # discarded. A plain attribute, so a finalizer can set it from any
        # thread without taking a lock.
        self.abandoned = False
        # True once nobody will read the call's messages at all: its stream
        # was dropped, or its caller was interrupted. Unlike `abandoned`
        # (also set when a stream overflows, whose caller still reads the
        # messages kept), the kept messages are then let go. A plain
        # attribute, set without a lock for the same reason.
        self.reader_gone = False
        # True once the sender thread has begun to hand the `start` frame to
        # the connection. From then on the server may have the call, so its
        # id stays taken until the call's `end` or the end of the connection.
        self.start_handed_over = False
        # True once the caller gave up on a `start` that was not handed over
        # yet: the sender thread skips it.
        self.start_withdrawn = False
        # True if the caller gave up while the `start` was being handed
        # over: the sender thread sends a cancel right after it.
        self.cancel_after_start = False
        # _START_SENT once the `start` is with the connection, or the
        # exception that sending it raised. Also set under `_state`.
        self.start_outcome = None
        # The encoded `start` frame until it is handed over or withdrawn.
        # Not kept in the sender's queue, so a withdrawn upload does not
        # hold its memory while the sender waits for room.
        self.encoded_start_frame = None
        # What the `start` frame is queued under in the connection's writer,
        # from the hand-over on: as long as the writer has not begun on it,
        # the frame can be taken back (see `_take_back_unsent_start`).
        self.write_ticket = None
        # `time.monotonic()` values, None for a call without a timeout: when
        # the timeout passes, and when the call is given up locally.
        self.send_deadline = None
        self.local_deadline = None
        # True once a caller has looked, at `send_deadline`, whether the
        # `start` was still waiting in the writer's queue. Set under
        # `deadline_stage_lock`, which callers that reach a deadline at the
        # same time take one after the other.
        self.send_deadline_checked = False
        self.deadline_stage_lock = threading.Lock()

    @property
    def wait_deadline(self) -> float | None:
        """
        Until when a caller waits for the call's next frame: the timeout,
        and once that was dealt with (`WebSocketClient._deadline_reached`)
        the local deadline.
        """
        return self.local_deadline if self.send_deadline_checked else self.send_deadline

    @property
    def is_over(self) -> bool:
        """True once the call has a final status."""
        return self._final_status is not None

    @property
    def final_status(self):
        """(status code, details, reason) once the call is over, else None."""
        return self._final_status

    def deliver_headers(self) -> None:
        with self._state:
            self._headers_received = True
            self._state.notify_all()

    def deliver_message(self, payload: bytes) -> bool:
        """
        Keep a message for the caller. Never waits.

        Returns False if there was no room: the call has then ended locally
        with RESOURCE_EXHAUSTED, after the messages already kept, and the
        server still has to be told to cancel it.
        """
        with self._state:
            if self.is_stop and self.unheard_answer is None:
                # Also when it arrives before the caller leaves (a stream
                # left between its `message` and its `end`).
                self.unheard_answer = payload
            if self.abandoned or self._final_status is not None:
                return True
            if self._is_unary:
                self.response_message_count += 1
                if self.response_message_count == 1:
                    self._buffered_messages.append(payload)
                    if self.reader_gone:
                        # As for a stream, below.
                        self._buffered_messages.clear()
                    self._state.notify_all()
                return True
            if len(self._buffered_messages) >= self._max_buffered_messages:
                self.abandoned = True
                self._final_status = (
                    grpc.StatusCode.RESOURCE_EXHAUSTED,
                    f"The stream was cancelled: {self._max_buffered_messages} messages "
                    f"were waiting to be read and another arrived",
                    "",
                )
                self._state.notify_all()
                return False
            self._buffered_messages.append(payload)
            if self.reader_gone:
                # `let_go_of_unread_messages` ran between the check above
                # and the append; it takes no lock (see there).
                self._buffered_messages.clear()
            self._state.notify_all()
            return True

    def let_go_of_unread_messages(self) -> None:
        """
        Nobody will read the call's messages: drop those kept and keep no
        more. Takes no lock, so a finalizer can call it from any thread. A
        message being added at the same moment is dropped by
        `deliver_message`, which looks at `reader_gone` after adding it.
        """
        self.reader_gone = True
        self.abandoned = True
        self._buffered_messages.clear()

    def end_locally(self, status_code: grpc.StatusCode, status_message: str) -> bool:
        """
        End the call for its caller now, as gRPC's `cancel()` does: set the
        final status, drop the messages not read yet and keep no more, so
        the next read gets the status. Returns False, changing nothing, if
        the call already had a final status.

        Under `_state`, unlike `let_go_of_unread_messages`: the caller may
        still be reading in another thread, and `next_frame` looks at the
        buffer and takes from it in one hold of that lock.
        """
        with self._state:
            if self._final_status is not None:
                return False
            self._final_status = (status_code, status_message, "")
            self.abandoned = True
            self._buffered_messages.clear()
            self._state.notify_all()
            return True

    def finish(self, status_code: grpc.StatusCode, status_message: str, reason: str = "") -> bool:
        """
        Set the final status, unless the call already has one. Returns
        whether it set it (False: the call had ended for its caller before).
        """
        with self._state:
            status_was_set = self._final_status is None
            if status_was_set:
                self._final_status = (status_code, status_message, reason)
            self._state.notify_all()
            return status_was_set

    def set_start_outcome(self, start_outcome) -> None:
        """Called by the sender thread, with the client's `_lock` held."""
        with self._state:
            self.start_outcome = start_outcome
            self._state.notify_all()

    def wait_for_start_outcome(self, until: float | None, or_final_status: bool) -> None:
        """
        Wait until the `start` has an outcome, or until `until` passes; with
        `or_final_status`, also until the call has a final status.
        """
        with self._state:
            _wait_on(
                self._state,
                lambda: self.start_outcome is not None
                or (or_final_status and self._final_status is not None),
                until,
            )

    def next_frame(self, local_deadline: float | None = None):
        """
        The next buffered message, or the final status once all messages are
        read: `(_FRAME_MESSAGE, payload)` or `(_FRAME_END, (code, details))`.
        The final status is returned every time from then on.

        Returns None if `local_deadline` (a `time.monotonic()` value) passes
        first.
        """
        with self._state:
            frame_available = _wait_on(
                self._state,
                lambda: bool(self._buffered_messages) or self._final_status is not None,
                local_deadline,
            )
            if not frame_available:
                return None
            if self._buffered_messages:
                return _FRAME_MESSAGE, self._buffered_messages.popleft()
            return _FRAME_END, self._final_status

    def wait_for_headers(self, until: float | None):
        """
        True once headers arrived; else the final status if any; else None
        (`until`, a `time.monotonic()` value, passed).
        """
        with self._state:
            _wait_on(
                self._state,
                lambda: self._headers_received or self._final_status is not None,
                until,
            )
            if self._headers_received:
                return True
            return self._final_status


def _cancel_dropped_stream(pending_call: _PendingCall, calls_to_cancel) -> None:
    """
    Finalizer of a `WebSocketStream` nobody holds any more.

    Runs in whatever thread dropped the last reference, possibly in the
    middle of something else, so it takes no lock and sends nothing itself.
    The messages nobody read are let go at once, also those of a stream
    that had already ended (one that overflowed, say), so they are not kept
    until the server's `end` arrives.
    """
    call_was_running = not pending_call.is_over
    pending_call.let_go_of_unread_messages()
    if call_was_running:
        calls_to_cancel.put(pending_call)


def _client_connection_recorded_in(built_connections: list):
    """
    A `ClientConnection` class whose instances add themselves to
    `built_connections` before they start their receiving thread, and mark
    when that thread begins to run (`recv_events_has_begun`), so that a
    failed constructor finds and ends a connection however far it got.
    """

    class ClientConnectionRecordedFromItsStart(ClientConnection):
        def __init__(self, *connection_arguments, **connection_options):
            self.recv_events_has_begun = threading.Event()
            built_connections.append(self)
            super().__init__(*connection_arguments, **connection_options)

        def recv_events(self) -> None:
            self.recv_events_has_begun.set()
            super().recv_events()

    return ClientConnectionRecordedFromItsStart


def _close_connection_being_built(built_connection) -> None:
    """
    Close a connection recorded by `_client_connection_recorded_in` and end
    its receiving thread, however far its construction got. Its socket is
    a `QueuedWriteSocket`, which the factory closes itself (ending its
    writer) when the construction raises.
    """
    if hasattr(built_connection, "recv_events_thread"):
        built_connection.close_socket()
        receiving_thread_runs = built_connection.recv_events_has_begun.wait(
            WORKER_LAUNCH_WAIT_SECONDS
        )
        if receiving_thread_runs:
            built_connection.recv_events_thread.join()
        else:
            # Never launched, or not yet running: its end-of-thread clean-up
            # will not close this.
            with contextlib.suppress(OSError, AttributeError):
                built_connection.shutdown_watcher.close()
        return
    for part_name in ("shutdown_watcher", "shutdown_notifier", "socket"):
        connection_part = getattr(built_connection, part_name, None)
        if connection_part is not None:
            with contextlib.suppress(OSError):
                connection_part.close()


class _CancelQueue:
    """
    The canceller thread's queue. `put` takes no lock, so a finalizer can
    use it from any thread. Once the canceller has ended (`stop`), nothing
    stays in the queue: a call put after that is dropped again at once, so
    the queue does not keep it (and its messages) alive.

    `stop` sets the flag and then empties the queue; `put` puts and then
    looks at the flag. Whatever the order, one of them removes the item.
    """

    def __init__(self):
        self._queue = queue.SimpleQueue()
        self._stopped = False

    def put(self, queued_item) -> None:
        self._queue.put(queued_item)
        if self._stopped:
            self._drop_everything_queued()

    def get(self):
        return self._queue.get()

    def stop(self) -> None:
        """Called once nothing takes items from the queue any more."""
        self._stopped = True
        self._drop_everything_queued()

    def _drop_everything_queued(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return


class _WorkerStart:
    """
    One client thread and how far the constructor got with starting it,
    for the constructor's rollback. `has_begun_to_run` is set by the thread
    itself, first thing.
    """

    NOT_LAUNCHED = "not launched"
    MAY_HAVE_BEEN_LAUNCHED = "may have been launched"
    LAUNCHED = "launched"

    def __init__(self, thread: threading.Thread, has_begun_to_run: threading.Event):
        self.thread = thread
        self.has_begun_to_run = has_begun_to_run
        self.state = self.NOT_LAUNCHED


class WebSocketStream:
    """
    The responses of a server-streaming call. Iterate it to receive them.

    Iteration ends when the server ends the stream, and raises
    `WebSocketRpcError` if the stream ends with an error. `cancel()` ends it
    at once, as in gRPC: the next read raises CANCELLED, whatever was still
    buffered or on its way. As a context manager it cancels the call on
    exit. A stream that is dropped without being read to its end is cancelled
    as well, as a gRPC stream is. A stream of a stop (a SendCommand that only
    stops something) ends for its caller in each of these ways, but is never
    cancelled on the connection: the stop is still sent.

    Messages the caller has not read yet are kept up to a limit (see
    `WebSocketClient`). When one more arrives the call is cancelled, and
    iteration raises RESOURCE_EXHAUSTED after the messages that were kept.

    A message that does not decode as the response type cancels the call:
    iteration raises INTERNAL "Could not decode a response message: ..."
    and then ends, and the messages after it are let go.
    """

    def __init__(self, client, pending_call: _PendingCall, response_type):
        self._client = client
        self._pending_call = pending_call
        self._response_type = response_type
        self._end_lock = threading.Lock()
        self._end_reported = False
        # Must not refer to this object, or it would never be collected.
        self._cancel_when_dropped = weakref.finalize(
            self, _cancel_dropped_stream, pending_call, client._calls_to_cancel
        )
        # At interpreter exit the connection is going away with the process.
        self._cancel_when_dropped.atexit = False

    def __iter__(self):
        return self

    def __next__(self):
        while True:
            received_frame = self._pending_call.next_frame(self._pending_call.wait_deadline)
            if received_frame is None:
                self._client._deadline_reached(self._pending_call)
                continue
            frame_kind, payload = received_frame
            if frame_kind == _FRAME_MESSAGE:
                try:
                    return self._response_type.FromString(payload)
                except DecodeError as decode_error:
                    raise self._fail_undecodable_message(decode_error) from decode_error
            status_code, status_message, reason = payload
            with self._end_lock:
                end_already_reported = self._end_reported
                self._end_reported = True
            if end_already_reported or status_code is grpc.StatusCode.OK:
                raise StopIteration
            raise WebSocketRpcError(status_code, status_message, reason)

    def _fail_undecodable_message(self, decode_error: DecodeError) -> WebSocketRpcError:
        """
        A response message does not decode: end the stream with INTERNAL, as
        the browser client does, and have the server cancel it. Returns the
        error to raise; the iteration ends after it.

        The call id stays taken until the server's `end`, as for any call
        given up (`WebSocketClient._abandon_call`).
        """
        details = f"Could not decode a response message: {decode_error}"
        self._client._abandon_call(self._pending_call, details, grpc.StatusCode.INTERNAL)
        with self._end_lock:
            self._end_reported = True
        return WebSocketRpcError(grpc.StatusCode.INTERNAL, details)

    def wait_for_headers(self, timeout: float | None = None) -> bool:
        """
        Wait until the server has sent the call's response headers.

        For StreamErrors that means the subscription is in place. The wait
        ends at the call's own deadline too (the timeout of the call plus
        `LOCAL_DEADLINE_MARGIN_SECONDS`): the call then ends here with
        DEADLINE_EXCEEDED and is cancelled, as iterating it would (a stop is
        not cancelled; see `_PendingCall.is_stop`).

        Returns:
            True when the headers have arrived. False if `timeout` seconds
            pass first, or if the stream ended normally without sending any.

        Raises:
            WebSocketRpcError: The call ended with an error before any
                headers (a stream that fails at once never sends them), or
                its deadline passed. The same error is raised again when the
                stream is iterated.
            TypeError, ValueError: `timeout` is not a number of seconds, is
                negative or is NaN, as for a call's timeout (see
                `timeout_to_milliseconds`). None or infinity waits without a
                limit, and one longer than 49.7 days counts as that.
        """
        timeout_seconds = _checked_timeout_seconds(timeout)
        wait_ends_at = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        while True:
            call_deadline = self._pending_call.wait_deadline
            headers_or_final_status = self._pending_call.wait_for_headers(
                _earliest_deadline(wait_ends_at, call_deadline)
            )
            if headers_or_final_status is True:
                return True
            if headers_or_final_status is not None:
                status_code, status_message, reason = headers_or_final_status
                if status_code is not grpc.StatusCode.OK:
                    raise WebSocketRpcError(status_code, status_message, reason)
                return False
            if call_deadline is not None and time.monotonic() >= call_deadline:
                self._client._deadline_reached(self._pending_call)
                continue
            return False

    def cancel(self) -> None:
        """
        Cancel the call. Does nothing once it has ended.

        The call ends here at once: messages not read yet are dropped, and
        the next read raises `WebSocketRpcError` CANCELLED, without waiting
        for the server. A reader waiting in another thread is woken; as for
        any error of a stream it is raised once, and reads after it end the
        iteration. The server is told from the client's canceller thread, so
        this never waits for the connection (a send can wait for a closing
        handshake the server holds open). The call keeps its id until the
        server's `end`, as for any call given up.

        A stream of a stop (`SendCommand` through `call_stream`) ends here
        for the caller in the same way, but the stop is not taken back: it
        is still sent, and no `cancel` frame goes out for it.
        """
        pending_call = self._pending_call
        if pending_call.is_over:
            return
        if pending_call.is_stop:
            # Ends here for the caller only; see `_PendingCall.is_stop`.
            pending_call.end_locally(
                grpc.StatusCode.CANCELLED, f"The call was cancelled; {_STOP_STILL_SENT}"
            )
            return
        if self._client._take_back_unsent_start(pending_call):
            # Nothing went out, and the id is free again.
            pending_call.end_locally(
                grpc.StatusCode.CANCELLED, "The call was cancelled before its request was sent"
            )
            return
        if pending_call.end_locally(grpc.StatusCode.CANCELLED, "The call was cancelled"):
            self._client._calls_to_cancel.put(pending_call)

    def __enter__(self):
        return self

    def __exit__(self, exception_type, exception, traceback):
        try:
            self.cancel()
        except Exception:
            if exception is None:
                raise
            # The error of the with block is the one to see.
            logger.exception("Could not cancel a stream while leaving its with block")
        return False


class WebSocketClient:
    """
    One WebSocket connection to the bridge. Calls can run on it concurrently
    and from several threads.

    Close it with `close()` or by using it as a context manager. A client
    that is dropped without that (nothing refers to it any more: no caller,
    no stub and no stream made from it) closes its connection by itself
    when it is garbage-collected, as a gRPC channel does; its threads then
    end on their own. That is a fallback, not a replacement for `close()`,
    which also waits for them. A dropped client whose connection does not
    take its data can lose stops it had already handed to the connection,
    and nobody is told: close clients explicitly (`with`).

    Do not use the client from a signal handler, a `__del__` or a finalizer
    (no call, no stop, no close()): it runs on top of the code it
    interrupted, which may hold a lock the client's own threads need, so a
    stop sent there could wait for the handler to return, or for ever. Set
    a flag in the handler and act on it in the main loop (or raise, as
    Python's default SIGINT handler does, and let `with` close the client).
    A call or close() made on a thread that holds the client's lock raises
    RuntimeError and changes nothing; that is checked for that lock only.

    After a KeyboardInterrupt (or another exception raised into the client
    while it made a call), close the client: interrupts at exact points
    while a stop is made can leave it registered and not sent until close()
    (or the collection of a dropped client) sends it. Interrupts inside
    close() itself can leave the client half-closed; call close() again.

    Args:
        url: The bridge's address, e.g. "ws://192.168.1.50:8080".
        origin: Value for the `Origin` header. Not needed unless the server
            restricts origins and should treat this client as a web page.
        open_timeout: Seconds to wait for the connection to open. None or
            infinity waits without a limit. Checked as a call's timeout is:
            TypeError for what is not a number, ValueError for a negative
            number or NaN.
        max_message_bytes: Largest message accepted from the server, and the
            largest this client sends: a request that would make a larger
            WebSocket message fails with RESOURCE_EXHAUSTED and is not sent.
            The bridge closes the connection on a larger message, so keep
            this at or below the bridge's own limit (the default is the
            bridge's default).
        max_buffered_stream_messages: Messages of one stream kept for a
            caller that has not read them yet. Default:
            `DEFAULT_MAX_BUFFERED_STREAM_MESSAGES`.

            `max_message_bytes` and `max_buffered_stream_messages` must be
            whole numbers of at least 1 (TypeError, ValueError otherwise,
            before anything is built).
        proxy: True (the default) uses the proxy the environment or the
            system configures for the address (`http_proxy`, `no_proxy`,
            ...), except that a loopback address ("localhost", 127.x.x.x,
            ::1) is always connected to directly, as a browser does. None
            never uses a proxy. A string is the URL of the proxy to use.

    Raises:
        ValueError: `url` cannot be parsed (an unclosed IPv6 bracket as in
            "ws://[::1", a port that is not a number as in "ws://host:abc/"),
            or a count or `open_timeout` is out of range. Nothing was tried.
        TypeError: a count or `open_timeout` is not a number.
        OSError, websockets.exceptions.WebSocketException: opening the
            connection failed (refused, timed out, a URL that is not a
            WebSocket URI, a refused handshake).
    """

    def __init__(
        self,
        url: str,
        origin: str | None = None,
        open_timeout: float | None = 10,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        max_buffered_stream_messages: int | None = None,
        proxy: str | bool | None = True,
    ):
        # Checked before anything is built, by the rules of a call's timeout.
        open_timeout = _checked_timeout_seconds(open_timeout, "open_timeout")
        self._max_message_bytes = _checked_positive_count(max_message_bytes, "max_message_bytes")
        if max_buffered_stream_messages is None:
            max_buffered_stream_messages = DEFAULT_MAX_BUFFERED_STREAM_MESSAGES
        self._max_buffered_stream_messages = _checked_positive_count(
            max_buffered_stream_messages, "max_buffered_stream_messages"
        )
        # Every connection `websockets` begins to build, recorded by the
        # connection itself before it starts its receiving thread, so that a
        # failed constructor can close it whenever the failure comes. Its
        # writer and receiving threads run from then on, before the opening
        # handshake.
        built_connections = []
        build_connection = connection_with_queued_writes(
            _client_connection_recorded_in(built_connections),
            WRITE_STALL_TIMEOUT_SECONDS,
            thread_name="websocket-client-writer",
            max_pending_bytes=SEND_BUFFER_BYTES + max_message_bytes + UNWAITED_WRITE_BUFFER_BYTES,
        )

        connect_options = dict(
            origin=origin,
            subprotocols=[WEBSOCKET_SUBPROTOCOL],
            compression=None,
            open_timeout=open_timeout,
            close_timeout=CLOSE_HANDSHAKE_TIMEOUT_SECONDS,
            max_size=max_message_bytes,
            # Writes go through a queue, so a server that is slow to read
            # never keeps this client from reading (see QueuedWriteSocket).
            create_connection=build_connection,
        )
        connect_parameters = inspect.signature(connect_websocket).parameters
        # Newer `websockets` releases want to be told that the connection is
        # not used as a context manager; older ones do not know the argument.
        if "legacy" in connect_parameters:
            connect_options["legacy"] = True
        if "proxy" in connect_parameters:
            if proxy is True and _is_loopback_url(url):
                proxy = None
            connect_options["proxy"] = proxy
        # Made before the connection, so that a construction that fails at
        # any point after it can tell the client's threads to end.
        # (pending call, send deadline) for the sender thread, which waits
        # for room and sends the `start` frames in order. Callers wait for
        # their own start only as long as its timeout allows.
        self._starts_to_send = queue.SimpleQueue()
        # Calls to cancel from a thread of its own: streams that were dropped
        # (their finalizer may run anywhere), streams that overflowed
        # (noticed by the reader thread, which must not wait), calls whose
        # caller was interrupted and calls given up at their local deadline.
        # The call objects, not their ids: an id may belong to a newer call
        # by the time the cancel goes out.
        self._calls_to_cancel = _CancelQueue()
        # Set when the constructor fails; a client thread that only starts
        # running afterwards then does nothing.
        self._construction_failed = False
        # One `_WorkerStart` for each client thread whose start was begun.
        self._worker_starts = []
        try:
            self._websocket = connect_websocket(url, **connect_options)
            self._writer = self._websocket.socket
            if not isinstance(self._writer, QueuedWriteSocket):
                self._websocket.close()
                raise RuntimeError(
                    "This version of the websockets package did not build the connection "
                    "on the client's socket; it cannot be used"
                )
            # Weakly: the writer's thread must not keep the client alive
            # (see `_run_client_worker`).
            self._writer.on_stall = _calls_while_alive(weakref.WeakMethod(self._note_write_stall))
            self._set_up_and_start_threads()
        except BaseException:
            # Nothing the caller could close has been returned.
            self._roll_back_construction(built_connections)
            raise

    def _set_up_and_start_threads(self) -> None:
        """The rest of the constructor, once the connection is open."""
        # Reentrant only so that close() can tell whether the calling thread
        # holds it (`_is_owned`, see close()); no code takes it twice.
        self._lock = threading.RLock()
        self._pending_calls_by_id: dict[int, _PendingCall] = {}
        # Ids of calls whose `cancel` frame is being handed to the connection,
        # with how many are. Not given to a new call meanwhile even if the
        # call's `end` arrives: the cancel would reach the new call.
        self._call_ids_with_cancel_on_its_way = collections.Counter()
        self._call_id_counter = itertools.count(1)
        self._connection_closed = False
        # The flush of the stops before the connection is closed (see
        # `_flush_queued_stops`), shared by every closer: when it ends, set
        # once by the first closer (close(), the reader after an unreadable
        # frame), whether its marker is on the sender's queue, and whether
        # the stops it left unwritten were logged. Written under `_lock`.
        # `_closing` is derived from the deadline, so the two never disagree.
        self._flush_deadline = None
        self._flush_marker_queued = False
        self._flush_reported = False
        # Set by the sender thread when it ends, whyever it ends.
        self._starts_flushed = threading.Event()
        # Why calls fail once the connection has closed.
        self._closed_details = _CONNECTION_CLOSED
        self._reader_thread = self._new_worker(
            _read_frames, "websocket-client-reader", self._websocket
        )
        self._canceller_thread = self._new_worker(
            _send_queued_cancels, "websocket-client-canceller", self._calls_to_cancel,
            self._websocket, self._starts_flushed,
        )
        # The sender also gets the registry of calls (it holds no reference
        # to the client), so that at the marker of a client dropped without
        # close() it finds the stops registered but in no queue.
        self._sender_thread = self._new_worker(
            _send_queued_starts, "websocket-client-sender", self._starts_to_send,
            self._websocket, self._starts_flushed, self._pending_calls_by_id,
        )
        for worker_start in self._worker_starts:
            # From here until `start()` has returned, the thread may or may
            # not have been launched.
            worker_start.state = _WorkerStart.MAY_HAVE_BEEN_LAUNCHED
            try:
                worker_start.thread.start()
            except Exception:
                # `Thread.start` raises an Exception only before it has
                # launched the thread.
                worker_start.state = _WorkerStart.NOT_LAUNCHED
                raise
            worker_start.state = _WorkerStart.LAUNCHED
        # Only for a client that was built: a failed constructor cleans up
        # itself (`_roll_back_construction`).
        self._close_when_dropped = weakref.finalize(
            self, _close_dropped_client, self._starts_to_send, self._calls_to_cancel
        )
        # At interpreter exit the connection is going away with the process.
        self._close_when_dropped.atexit = False

    def _new_worker(self, worker_loop, thread_name: str, *loop_arguments) -> threading.Thread:
        """
        A client thread, not started yet, recorded for `_roll_back_construction`.
        It runs `worker_loop(client_reference, *loop_arguments)`; none of the
        arguments may refer to the client (see `_run_client_worker`).
        """
        has_begun_to_run = threading.Event()
        worker_thread = threading.Thread(
            target=_run_client_worker,
            args=(weakref.ref(self), worker_loop, loop_arguments, has_begun_to_run),
            name=thread_name,
            daemon=True,
        )
        self._worker_starts.append(_WorkerStart(worker_thread, has_begun_to_run))
        return worker_thread

    def _roll_back_construction(self, built_connections: list) -> None:
        """
        The constructor is leaving with an exception (an error, or an
        interrupt such as KeyboardInterrupt) after the connection was built:
        close it and end every client thread that may have been launched.
        """
        self._construction_failed = True
        # Tells the sender and the canceller to end.
        self._starts_to_send.put(None)
        self._calls_to_cancel.put(None)
        # `websockets` closes the connection after an Exception in the
        # opening handshake, not after an interrupt, and not at all once the
        # handshake is done. Done here as `websockets` does it:
        # `close_socket()` wakes the receiving thread (with `websockets` 17
        # it waits on the descriptor and on a socket pair, and only the pair
        # wakes it once the descriptor is closed) and closes the socket,
        # which ends its writer thread and makes the reader thread's
        # `recv()` raise. Doing it twice does no harm.
        for built_connection in built_connections:
            _close_connection_being_built(built_connection)
        for worker_start in self._worker_starts:
            if worker_start.state is _WorkerStart.NOT_LAUNCHED:
                continue
            if worker_start.state is _WorkerStart.MAY_HAVE_BEEN_LAUNCHED:
                # Interrupted inside `Thread.start`, before or after the
                # thread was launched: nothing tells which. `join()` raises
                # for one that has not shown yet that it runs. A thread that
                # was launched but has not run by the end of this wait is
                # left behind: it returns as soon as it runs (see
                # `_run_client_worker`), having touched nothing.
                if not worker_start.has_begun_to_run.wait(WORKER_LAUNCH_WAIT_SECONDS):
                    continue
            worker_start.thread.join()
        # No canceller takes calls any more (one that never ran included).
        self._calls_to_cancel.stop()

    def __enter__(self):
        return self

    def __exit__(self, exception_type, exception, traceback):
        self.close()
        return False

    def close(self) -> None:
        """
        Close the connection. Calls still running end with UNAVAILABLE.

        First the stops still queued are handed to the connection and
        close() waits up to `STOP_FLUSH_TIMEOUT_SECONDS` for them to be
        written to the socket. Nothing more is handed over once that time
        has passed; the stops it left unwritten are logged at WARNING, and a
        stop that is not written before the connection ends is reported to
        its caller, if still waiting, as "This stop was not sent". Requests
        that are not stops and were not sent yet are not sent: they fail
        with UNAVAILABLE at once. A call made once close() has begun fails
        with UNAVAILABLE and is not sent.

        Returns within about `CLOSE_TIMEOUT_SECONDS` whatever the server
        does, plus up to `STOP_FLUSH_TIMEOUT_SECONDS` while a stop is
        unwritten: if the closing handshake does not finish by then, the
        socket is shut down. Calling close() from several threads is safe:
        each waits for the same flush, up to the deadline the first one
        fixed, before the closing handshake.

        An interrupt anywhere in close() (a second Ctrl+C, say) shuts the
        socket down at once, dropping what is unwritten (each stop dropped
        is reported as not sent), ends the client's threads and is raised.
        A later close() then has nothing left to write and returns quickly.
        A second interrupt that lands in that shutdown itself can leave the
        socket open and the threads running: call close() again.

        Do not call close() from a signal handler, a `__del__` or a weakref
        finalizer, or from anything else that can run in the middle of the
        client's own code on the same thread: the threads close() waits for
        may need a lock the interrupted code holds. Raise from the handler
        instead (Python's default SIGINT handler raises KeyboardInterrupt)
        and let the `with` block or a `finally` close the client, or set a
        flag and act on it in the main loop. A stop that was being made when
        the handler raised may not have been made.

        Raises:
            RuntimeError: close() was called on a thread that holds the
                client's lock, i.e. from code that interrupted the client on
                that thread. Nothing was changed. This is checked for that
                lock only; the other locks close() depends on are not
                looked at, so it does not make a handler safe.
        """
        # Outside the `try` below: there is nothing to abort. `_is_owned` is
        # private, but `threading.Condition` has used it since Python 3.2.
        if self._lock._is_owned():
            raise RuntimeError(
                "WebSocketClient.close() was called from code that interrupted the client "
                "on this thread (a signal handler, __del__ or a finalizer). Raise an "
                "exception there instead and let the `with` block or a `finally` call close()"
            )
        try:
            self._flush_queued_stops()
            closing_thread = threading.Thread(
                target=self._close_websocket, name="websocket-client-closer", daemon=True
            )
            closing_thread.start()
            closing_thread.join(CLOSE_TIMEOUT_SECONDS)
            if closing_thread.is_alive():
                with contextlib.suppress(OSError):
                    self._websocket.socket.shutdown(socket.SHUT_RDWR)
                closing_thread.join()
            self._calls_to_cancel.put(None)
            self._starts_to_send.put(None)
            for client_thread in (
                self._reader_thread, self._canceller_thread, self._sender_thread
            ):
                if threading.current_thread() is not client_thread:
                    client_thread.join()
        except BaseException:
            # The caller's way out, wherever it came: nothing is left
            # running.
            self._abort_close()
            raise
        # Only once the teardown is done: until then a client dropped after
        # an interrupted close() still closes itself.
        self._close_when_dropped.detach()

    def _abort_close(self) -> None:
        """
        close() is leaving with an exception: shut the socket down, which
        ends the reader (it then fails every call, each unwritten stop as
        not sent) and the writer, and tell the sender and the canceller to
        end. Takes no client lock and may run more than once.
        """
        with contextlib.suppress(OSError):
            self._websocket.socket.shutdown(socket.SHUT_RDWR)
        self._calls_to_cancel.put(None)
        self._starts_to_send.put(None)

    @property
    def _closing(self) -> bool:
        """
        True once close() (or the reader, after an unreadable frame) began
        the flush: no call is made any more, the sender ends every start that
        is not a stop unsent and hands the stops over until the flush
        deadline.
        """
        return self._flush_deadline is not None

    def _flush_queued_stops(self) -> None:
        """
        Before the connection is closed: have the sender hand over every stop
        still queued or registered and wait until the writer has written
        them, until the flush deadline. Starts that are not stops are ended
        unsent by the sender.

        The flush is shared, not owned by a call: the first caller fixes the
        deadline (`STOP_FLUSH_TIMEOUT_SECONDS` from then) and queues the
        marker, and every caller, the first, a second close() in another
        thread and the reader alike, waits for the same outcome up to that
        deadline before it goes on to the closing handshake. Done once the
        connection is over or the writer has stopped (nothing can be
        written). Setting up again after an interrupt is harmless: the
        deadline is kept and the marker is queued once.
        """
        with self._lock:
            if self._flush_deadline is None:
                self._flush_deadline = time.monotonic() + STOP_FLUSH_TIMEOUT_SECONDS
            flush_deadline = self._flush_deadline
            if self._connection_closed or self._writer.is_stopped:
                return  # nothing can be written, and the sender may be gone
            if not self._flush_marker_queued:
                # Under the lock that registers and queues a stop (see
                # `_start_call`), so every registered stop is ahead of it.
                self._starts_to_send.put(_FLUSH_STOPS_AND_END)
                self._flush_marker_queued = True
        # The sender's room wait looks at `_closing` again (true from the
        # lock hold above).
        self._writer.wake_room_waiters()
        if threading.current_thread() is self._sender_thread:
            return  # a finalizer run by the sender: it cannot wait for itself
        self._starts_flushed.wait(max(0.0, flush_deadline - time.monotonic()))
        unwritten_tickets = [
            pending_call.write_ticket
            for pending_call in self._unwritten_stops()
            if pending_call.write_ticket is not None
        ]
        if unwritten_tickets:
            self._writer.wait_until_written(
                unwritten_tickets, max(0.0, flush_deadline - time.monotonic())
            )
        self._report_unwritten_stops_once()

    def _report_unwritten_stops_once(self) -> None:
        """
        One WARNING for the stops the flush left unwritten, whoever closes
        first. It counts three kinds apart, by what the stop's write ticket
        records: those never handed over (nothing is handed over after the
        flush deadline, so these are not sent); those being handed over,
        whose frame is not in the writer yet (the sender still waits for the
        WebSocket library, e.g. its send lock); and those the writer holds
        and has not written yet. The last two can still be written during
        the closing handshake, so they are not called dropped.
        """
        unwritten_stops = self._unwritten_stops()
        if not unwritten_stops:
            return
        with self._lock:
            if self._flush_reported:
                return
            self._flush_reported = True
            not_handed_over_count = sum(
                not pending_call.start_handed_over for pending_call in unwritten_stops
            )
            in_the_writer_count = sum(
                _start_is_in_the_writer(pending_call) for pending_call in unwritten_stops
            )
        logger.warning(
            "%d stop(s) were not written to the connection within %s s of close(): "
            "%d not handed to the connection's writer, which are not sent, %d being handed "
            "to it and %d waiting in the writer, both of which may still be written while "
            "the connection closes",
            len(unwritten_stops),
            STOP_FLUSH_TIMEOUT_SECONDS,
            not_handed_over_count,
            len(unwritten_stops) - not_handed_over_count - in_the_writer_count,
            in_the_writer_count,
        )

    def _unwritten_stops(self) -> list:
        """The registered stops whose `start` the writer has not written whole."""
        with self._lock:
            return [
                pending_call
                for pending_call in self._pending_calls_by_id.values()
                if pending_call.is_stop and not _start_was_written(pending_call)
            ]

    def _hand_over_registered_stops(self) -> None:
        """
        Sender thread, at `_FLUSH_STOPS_AND_END`: hand over every registered
        stop that has its frame and was not handed over. The registry, not
        the queue, is the authority: a stop whose `put` was lost to an
        interrupt is found here too.
        """
        with self._lock:
            unsent_stops = [
                (pending_call, len(pending_call.encoded_start_frame))
                for pending_call in self._pending_calls_by_id.values()
                if pending_call.is_stop and self._start_is_wanted(pending_call)
            ]
        for pending_call, frame_length in sorted(
            unsent_stops, key=lambda unsent_stop: unsent_stop[0].call_id
        ):
            self._hand_over_stop_when_there_is_room(pending_call, frame_length)

    def _is_closing(self) -> bool:
        return self._closing

    def _close_websocket(self) -> None:
        try:
            self._websocket.close()
        except Exception:
            pass

    def call_unary(self, method: str, request, response_type, timeout: float | None = None):
        """
        Make a unary call and return its response.

        Args:
            method: Full gRPC method name, e.g.
                "/linuxcnc.LinuxCNCService/GetStatus".
            request: The request message.
            response_type: The class of the response message.
            timeout: Deadline in seconds. None or infinity means no deadline.
                It is sent to the server, which enforces it (not for a
                stop, see below), rounded up to whole milliseconds (see
                `timeout_to_milliseconds`). It also
                bounds the wait to send the request: one that the connection
                has not begun to write within it (the server is behind with
                reading) fails with DEADLINE_EXCEEDED and is never sent; a
                timeout of 0 always does (but a stop's, see below). A request that is partly written
                at that moment is completed, since a frame goes out whole.
                If no answer has come `LOCAL_DEADLINE_MARGIN_SECONDS` after
                the timeout, the call fails here with DEADLINE_EXCEEDED and
                is cancelled.

        A call interrupted (KeyboardInterrupt, for example) once its request
        may have gone out is cancelled.

        A SendCommand that only stops something (E-stop, machine off, abort,
        pause, jog stop, spindle off) is the exception to all of this,
        whatever its timeout (0 included): its timeout and an interrupt only end the
        call for the caller (DEADLINE_EXCEEDED or CANCELLED, "... it is still
        sent ..."). It is never withdrawn, taken back or cancelled, and is
        sent once there is room, while the connection stays open. close()
        and leaving the client's `with` block first hand the stops still
        queued to the connection and wait up to `STOP_FLUSH_TIMEOUT_SECONDS`
        for them to be written. If the connection ends before a stop was
        written, the details end with "This stop was not sent". A stop whose
        caller had stopped waiting and that is not sent, or is answered with
        a status other than OK or with RCS_ERROR, is logged at WARNING.

        Raises:
            WebSocketRpcError: The call ended with a status other than OK.
                RESOURCE_EXHAUSTED without anything sent if the request is
                larger than `max_message_bytes` allows. UNAVAILABLE when the
                connection has closed, and when the request could not be
                handed to the connection for another reason (the cause is
                chained; nothing was sent).
            TypeError, ValueError: `timeout` is not a number, is negative or
                is NaN.
        """
        sent_calls = []
        try:
            pending_call = self._start_call(
                method, request, timeout, 1, sent_calls, is_unary=True
            )
            response_bytes = None
            while True:
                received_frame = pending_call.next_frame(pending_call.wait_deadline)
                if received_frame is None:
                    self._deadline_reached(pending_call)
                    continue
                frame_kind, payload = received_frame
                if frame_kind == _FRAME_MESSAGE:
                    response_bytes = payload
                    continue
                status_code, status_message, reason = payload
                if status_code is not grpc.StatusCode.OK:
                    raise WebSocketRpcError(status_code, status_message, reason)
                # Counted as they arrived, not as they were read: a second
                # message is an error whether or not the first was read.
                response_message_count = pending_call.response_message_count
                if response_message_count != 1 or response_bytes is None:
                    raise WebSocketRpcError(
                        grpc.StatusCode.INTERNAL,
                        f"A unary call ended with {response_message_count} response "
                        f"messages instead of one",
                    )
                try:
                    return response_type.FromString(response_bytes)
                except DecodeError as decode_error:
                    # As for a stream and in the browser client. The call
                    # has ended, so there is nothing to cancel.
                    raise WebSocketRpcError(
                        grpc.StatusCode.INTERNAL,
                        f"Could not decode a response message: {decode_error}",
                    ) from decode_error
        except BaseException:
            for sent_call in sent_calls:
                if not sent_call.is_over:
                    self._abandon_call(
                        sent_call, "The call was interrupted while it waited for its answer"
                    )
            raise

    def call_stream(
        self,
        method: str,
        request,
        response_type,
        timeout: float | None = None,
        max_buffered_messages: int | None = None,
    ) -> WebSocketStream:
        """
        Start a server-streaming call. Arguments as for `call_unary`, plus:

        Args:
            max_buffered_messages: Messages kept for a caller that has not
                read them yet; None means the client's
                `max_buffered_stream_messages`.

        Returns once the request has been handed to the connection; errors of
        the call are raised while iterating the result. A request that is too
        large, a bad `timeout`, a request that could not be sent within its
        timeout (DEADLINE_EXCEEDED) and a closed connection are raised here.
        A stop's DEADLINE_EXCEEDED here does not withdraw it (see `call_unary`).

        Raises:
            TypeError, ValueError: `max_buffered_messages` is not a whole
                number of at least 1 (nothing is sent), or `timeout` is bad.
        """
        if max_buffered_messages is None:
            max_buffered_messages = self._max_buffered_stream_messages
        else:
            # Before anything is sent; see `_checked_positive_count`.
            _checked_positive_count(max_buffered_messages, "max_buffered_messages")
        sent_calls = []
        try:
            pending_call = self._start_call(
                method, request, timeout, max_buffered_messages, sent_calls
            )
            return WebSocketStream(self, pending_call, response_type)
        except BaseException:
            for sent_call in sent_calls:
                if not sent_call.is_over:
                    self._abandon_call(sent_call, "The call was interrupted while it started")
            raise

    def _start_call(self, method: str, request, timeout, max_buffered_messages: int,
                    sent_calls: list, is_unary: bool = False):
        """
        Register the call, have the sender thread send its `start` frame and
        wait until it has. Returns the pending call.

        Once the `start` is with the connection the pending call is also
        appended to `sent_calls`, the caller's list, before this returns: if
        the return value never reaches the caller (an interrupt), the caller
        still finds the call there and cancels it. Before that, a failure
        here deals with the call itself (`_give_up_on_start`).

        Raises:
            RuntimeError: Called on a thread that holds the client's lock,
                i.e. from code that interrupted the client on that thread (a
                signal handler, `__del__` or a finalizer). Nothing was made
                or changed. See the class docstring.
        """
        # Outside the `try` below: nothing to give up on. As in close(): the
        # sender needs `_lock` to hand a start over, so a call made under
        # the interrupted code's hold would wait for a sender that waits for
        # it (with the lock reentrant, the call would get past the lock and
        # its stop would not go out until the handler returned).
        if self._lock._is_owned():
            raise RuntimeError(
                "A WebSocketClient call was made from code that interrupted the client on "
                "this thread (a signal handler, __del__ or a finalizer). Set a flag there "
                "and make the call from the main loop"
            )
        request_bytes = request.SerializeToString()
        call_start = websocket_pb2.CallStart(method=method, request=request_bytes)
        timeout_milliseconds = timeout_to_milliseconds(timeout)
        # Judged once, as the bridge does. A stop is sent whatever its
        # timeout, 0 included (the bridge applies no deadline to a stop): its
        # caller is then treated like any caller whose deadline has passed.
        is_stop = (
            method == SEND_COMMAND_METHOD
            and encoded_request_only_stops_things(request_bytes)
        )
        call_started_at = time.monotonic()
        send_deadline = None
        local_deadline = None
        if timeout_milliseconds is not None:
            call_start.timeout_ms = timeout_milliseconds
            # From the number sent, not the one given: a timeout beyond what
            # a frame can carry would otherwise make a deadline no thread can
            # wait for.
            send_deadline = call_started_at + timeout_milliseconds / 1000.0
            local_deadline = send_deadline + LOCAL_DEADLINE_MARGIN_SECONDS

        pending_call = None
        try:
            with self._lock:
                if self._connection_closed or self._closing:
                    refusal_details = (
                        self._closed_details if self._connection_closed else _CLIENT_IS_CLOSING
                    )
                    raise WebSocketRpcError(
                        grpc.StatusCode.UNAVAILABLE,
                        _with_stop_not_sent(refusal_details) if is_stop else refusal_details,
                    )
                call_id = self._unused_call_id()
                pending_call = _PendingCall(call_id, max_buffered_messages, is_unary)
                pending_call.is_stop = is_stop
                pending_call.send_deadline = send_deadline
                pending_call.local_deadline = local_deadline
                if is_stop:
                    # A registered stop has its encoded frame, and is queued
                    # in the same lock hold: whoever finds a registered stop
                    # that is not handed over can send it (see
                    # `_keep_stop_whose_caller_left`). A stop's frame is
                    # tens of bytes, so it is encoded under the lock. It
                    # waits for room without a deadline (see
                    # `_PendingCall.is_stop`); its caller still waits only
                    # until it.
                    pending_call.encoded_start_frame = self._encoded_start_frame(
                        call_id, call_start
                    )
                    self._pending_calls_by_id[call_id] = pending_call
                    self._starts_to_send.put((pending_call, None))
                    pending_call.start_queued = True
                else:
                    self._pending_calls_by_id[call_id] = pending_call
            if not is_stop:
                # Outside the lock: an upload can take a while to encode.
                pending_call.encoded_start_frame = self._encoded_start_frame(
                    call_id, call_start
                )
                self._starts_to_send.put((pending_call, send_deadline))
                pending_call.start_queued = True
            self._wait_until_start_sent(pending_call, send_deadline)
            sent_calls.append(pending_call)
        except BaseException:
            if pending_call is not None:
                self._give_up_on_start(pending_call)
            raise
        return pending_call

    def _encoded_start_frame(self, call_id: int, call_start) -> bytes:
        """
        The `start` frame of a call, encoded.

        Raises:
            WebSocketRpcError: RESOURCE_EXHAUSTED if it is larger than
                `max_message_bytes`; nothing is sent.
        """
        encoded_frame = websocket_pb2.ClientFrame(
            call_id=call_id, start=call_start
        ).SerializeToString()
        if len(encoded_frame) > self._max_message_bytes:
            raise WebSocketRpcError(
                grpc.StatusCode.RESOURCE_EXHAUSTED,
                f"The request makes a WebSocket message of {len(encoded_frame)} bytes; "
                f"the limit is {self._max_message_bytes}. Nothing was sent",
            )
        return encoded_frame

    def _wait_until_start_sent(self, pending_call: _PendingCall, send_deadline) -> None:
        """
        Return once the `start` is with the connection.

        Never waits beyond `send_deadline`.

        Raises:
            WebSocketRpcError: DEADLINE_EXCEEDED if `send_deadline` passed
                before it was handed over, or why the connection ended; the
                call is withdrawn then and nothing was sent. DEADLINE_EXCEEDED
                also if it passed during the hand-over, which can wait for a
                closing handshake: the caller then cancels the call (see
                `_give_up_on_start`). For a stop the same DEADLINE_EXCEEDED,
                but nothing is withdrawn or cancelled: the call has ended
                for its caller, and the stop is still sent.
            BaseException: an interrupt that came in the sender thread
                while it sent the frame, as it was raised there. Any other
                failure of the send is a WebSocketRpcError UNAVAILABLE
                (`_request_not_sent`).
        """
        while True:
            pending_call.wait_for_start_outcome(send_deadline, or_final_status=True)
            with self._lock:
                start_outcome = pending_call.start_outcome
                start_handed_over = pending_call.start_handed_over
                if start_outcome is None and not start_handed_over:
                    final_status = pending_call.final_status
                    if final_status is not None:
                        self._withdraw_start(pending_call)
                        raise WebSocketRpcError(*final_status)
                    if send_deadline is not None and time.monotonic() >= send_deadline:
                        if pending_call.is_stop:
                            # Not withdrawn: the sender sends it once there
                            # is room. Only the caller stops waiting.
                            raise self._caller_leaves_a_stop(
                                pending_call,
                                grpc.StatusCode.DEADLINE_EXCEEDED,
                                f"The timeout passed while the stop waited to be sent; "
                                f"{_STOP_STILL_SENT}",
                            )
                        self._withdraw_start(pending_call)
                        raise _deadline_passed_before_sending()
                    continue
            if start_outcome is None:
                # Being handed over right now: the sender thread reports
                # how that went, normally in a moment.
                pending_call.wait_for_start_outcome(send_deadline, or_final_status=False)
                if (
                    pending_call.start_outcome is None
                    and send_deadline is not None
                    and time.monotonic() >= send_deadline
                ):
                    if pending_call.is_stop:
                        raise self._caller_leaves_a_stop(
                            pending_call,
                            grpc.StatusCode.DEADLINE_EXCEEDED,
                            f"The timeout passed while the stop was being sent; "
                            f"{_STOP_STILL_SENT}",
                        )
                    raise WebSocketRpcError(
                        grpc.StatusCode.DEADLINE_EXCEEDED,
                        "The timeout passed while the request was being sent; "
                        "the call is cancelled",
                    )
                continue
            if start_outcome is _START_SENT:
                return
            raise start_outcome

    def _withdraw_start(self, pending_call: _PendingCall) -> None:
        """
        The `start` was not handed over and never will be: free the id.
        Needs `_lock`.
        """
        pending_call.start_withdrawn = True
        pending_call.encoded_start_frame = None
        if self._pending_calls_by_id.get(pending_call.call_id) is pending_call:
            del self._pending_calls_by_id[pending_call.call_id]

    def _give_up_on_start(self, pending_call: _PendingCall) -> None:
        """
        `_start_call` is leaving with an exception (an error or an interrupt
        such as KeyboardInterrupt).

        A `start` that was not handed over is withdrawn, and its id is free
        again. One that was, or is being, handed over may have reached the
        server: the call is cancelled, which takes the `start` back if the
        connection has not begun to write it and otherwise sends a cancel;
        the call then keeps its id until its `end` or the end of the
        connection.

        A stop is neither withdrawn nor cancelled (`_keep_stop_whose_caller_left`).
        """
        if pending_call.is_stop:
            self._keep_stop_whose_caller_left(pending_call)
            return
        with self._lock:
            if not pending_call.start_handed_over:
                self._withdraw_start(pending_call)
                return
            start_outcome = pending_call.start_outcome
            if start_outcome is None:
                pending_call.cancel_after_start = True
        if start_outcome is None or start_outcome is _START_SENT:
            # No stream object exists that could let go of the messages the
            # reader may have kept for the call already.
            pending_call.let_go_of_unread_messages()
            pending_call.finish(
                grpc.StatusCode.CANCELLED, "The call was interrupted while it was being sent"
            )
        if start_outcome is _START_SENT:
            self._calls_to_cancel.put(pending_call)
        # Otherwise the sender thread has dealt with it, or will right after
        # the hand-over (cancel_after_start).

    def _keep_stop_whose_caller_left(self, pending_call: _PendingCall) -> None:
        """
        `_start_call` of a stop is leaving with an exception (its timeout
        passed while it waited to be sent, or an interrupt): the call ends
        for the caller, and the stop stays with the sender, or with the
        connection, and keeps its id until its `end` or the end of the
        connection.

        This only ever completes the work, never undoes it: a stop that is
        registered has its encoded frame (`_start_call` registers it with
        it), so one not handed over and not queued yet is queued here. A
        stop that was never registered (interrupted before, or too large)
        does not exist, and nothing is done.
        """
        with self._lock:
            if (
                pending_call.start_withdrawn
                or self._pending_calls_by_id.get(pending_call.call_id) is not pending_call
            ):
                return  # never registered, its sending failed, the connection ended, or its `end` came
            # Interrupted between registering and queuing it: it may not be
            # in the queue. Queued twice, it is sent once (the sender skips
            # a start already handed over). In this lock hold, first, so
            # that the stop is queued before anything else here can be
            # interrupted.
            if not pending_call.start_handed_over and not pending_call.start_queued:
                self._starts_to_send.put((pending_call, None))
                pending_call.start_queued = True
        pending_call.let_go_of_unread_messages()
        pending_call.finish(grpc.StatusCode.CANCELLED, f"The call was interrupted; {_STOP_STILL_SENT}")

    def _caller_leaves_a_stop(
        self, pending_call: _PendingCall, status_code: grpc.StatusCode, details: str
    ) -> WebSocketRpcError:
        """
        End a stop for its caller only and return the error to raise; the
        stop is still sent. Takes only the call's own lock.
        """
        pending_call.end_locally(status_code, details)
        return WebSocketRpcError(status_code, details)

    def _send_next_queued_start(self, queued_start) -> bool:
        """
        Sender thread: send a `start` taken from the queue, once there is
        room for it, unless its caller has withdrawn it or its timeout has
        passed by then. Always True (the thread goes on).

        A stop waits for room as `_wait_for_room_for_stop` says. Once the
        client is closing (`_closing`), any other start is ended unsent.
        """
        pending_call, send_deadline = queued_start
        with self._lock:
            start_is_wanted = self._start_is_wanted(pending_call)
            encoded_frame = pending_call.encoded_start_frame
        if not start_is_wanted:
            return True
        if pending_call.is_stop:
            self._hand_over_stop_when_there_is_room(pending_call, len(encoded_frame))
            return True
        if self._closing:
            self._end_start_unsent(pending_call, _closed_before_sending())
            return True
        try:
            # While the server is behind with reading, wait here rather
            # than queue without limit. The reader thread is not held up,
            # and callers wait only as long as their timeouts allow. Nor
            # does this thread wait for a call beyond its timeout: the
            # next one in the queue may be content with less room later.
            room_available = self._writer.wait_for_room(
                SEND_BUFFER_BYTES,
                None if send_deadline is None
                else max(0.0, send_deadline - time.monotonic()),
                stop_waiting=self._is_closing,
            )
        except Exception as room_error:
            self._end_start_unsent(pending_call, _request_not_sent(room_error))
            return True
        if not room_available:
            if self._writer.is_stopped:
                self._end_start_unsent_as_closed(pending_call)
            else:
                self._end_start_unsent(
                    pending_call,
                    _closed_before_sending() if self._closing
                    else _deadline_passed_before_sending(),
                )
            return True
        self._hand_over_if_wanted(pending_call, send_deadline)
        return True

    def _hand_over_stop_when_there_is_room(self, pending_call: _PendingCall,
                                           frame_length: int) -> None:
        """
        Sender thread: hand a stop over once `_wait_for_room_for_stop`
        has reserved its room. If the flush deadline passes first, the stop
        is left as it is: registered with its frame, and reported as not
        sent when the connection ends (and in the flush's WARNING). Nothing
        handed over earlier is touched.
        """
        stop_ticket = WriteTicket(expires_at=None)
        try:
            try:
                room_reserved = self._wait_for_room_for_stop(stop_ticket, frame_length)
            except Exception as room_error:
                self._end_start_unsent(pending_call, _request_not_sent(room_error))
                return
            if room_reserved:
                self._hand_over_if_wanted(pending_call, None, stop_ticket)
            elif self._writer.is_stopped:
                self._end_start_unsent_as_closed(pending_call)
        finally:
            # Whether or not it was handed over: room kept and not used
            # would shrink the room of every later stop.
            self._writer.release_reserved_room(stop_ticket)

    def _wait_for_room_for_stop(self, stop_ticket: WriteTicket, frame_length: int) -> bool:
        """
        Sender thread: wait until a stop of `frame_length` bytes may be
        handed to the writer, and reserve its room there under
        `stop_ticket` (`QueuedWriteSocket.reserve_room`). True once
        reserved; False if the writer stopped or the flush deadline passed.

        Before close(): room under `SEND_BUFFER_BYTES`, as for any start,
        with no deadline (a stop is never withdrawn). Once closing: room
        under the writer's cap less `UNWAITED_WRITE_BUFFER_BYTES` (see
        `_room_limit_for_a_flushed_stop`), until the flush deadline, and
        nothing once it has passed (a wait of 0 s would still succeed while
        there is room). A wait that closing interrupts goes on under the
        closing rule. The reservation is made in the same hold of the
        writer's lock as the look, and every other write (cancels, pongs)
        counts it, so the stop is never the write that crosses the writer's
        cap, which would drop every stop handed over before.
        """
        while True:
            if self._closing:
                seconds_left = self._flush_deadline - time.monotonic()
                if seconds_left <= 0:
                    return False
                return _reserve_room_for_a_flushed_stop(
                    self._writer, stop_ticket, frame_length, seconds_left
                )
            if self._writer.reserve_room(
                stop_ticket,
                _client_frame_bytes(frame_length),
                SEND_BUFFER_BYTES,
                None,
                stop_waiting=self._is_closing,
            ):
                return True
            if self._writer.is_stopped:
                return False

    def _end_start_unsent_as_closed(self, pending_call: _PendingCall) -> None:
        """Sender thread: the writer stopped before the `start` could be handed over."""
        with self._lock:
            closed_details = self._closed_details
        self._end_start_unsent(
            pending_call, WebSocketRpcError(grpc.StatusCode.UNAVAILABLE, closed_details)
        )

    def _hand_over_if_wanted(self, pending_call: _PendingCall, send_deadline,
                             write_ticket: WriteTicket | None = None) -> None:
        """
        Sender thread: hand the `start` over, unless it is no longer wanted,
        its timeout has passed (not for a stop, queued with no deadline), or
        the client is closing (for a stop: once the flush deadline has
        passed; it is then left registered with its frame, as at a room wait
        that ran out). `write_ticket`: the ticket its room was reserved
        under; None makes one.
        """
        with self._lock:
            if not self._start_is_wanted(pending_call):
                return
            if pending_call.is_stop:
                if (
                    self._flush_deadline is not None
                    and time.monotonic() >= self._flush_deadline
                ):
                    return
            elif self._closing:
                self._withdraw_start(pending_call)
                pending_call.set_start_outcome(_closed_before_sending())
                return
            if send_deadline is not None and time.monotonic() >= send_deadline:
                self._withdraw_start(pending_call)
                pending_call.set_start_outcome(_deadline_passed_before_sending())
                return
            pending_call.start_handed_over = True
            encoded_frame = pending_call.encoded_start_frame
            pending_call.encoded_start_frame = None
            # The writer drops the frame by itself if it has not begun
            # on it when the timeout passes.
            pending_call.write_ticket = (
                write_ticket if write_ticket is not None
                else WriteTicket(expires_at=send_deadline)
            )
        self._hand_over_start(pending_call, encoded_frame)

    def _start_is_wanted(self, pending_call: _PendingCall) -> bool:
        """
        Needs `_lock`. False also for a start already handed over (a stop
        can be in the queue twice, see `_keep_stop_whose_caller_left`).
        """
        return (
            not pending_call.start_withdrawn
            and pending_call.encoded_start_frame is not None
            and self._pending_calls_by_id.get(pending_call.call_id) is pending_call
        )

    def _end_start_unsent(self, pending_call: _PendingCall, failure: BaseException) -> None:
        """Sender thread: the `start` cannot be sent. Withdraw it and tell the caller."""
        with self._lock:
            if self._start_is_wanted(pending_call):
                self._withdraw_start(pending_call)
                pending_call.set_start_outcome(_stop_not_sent_failure(pending_call, failure))

    def _hand_over_start(self, pending_call: _PendingCall, encoded_frame: bytes) -> None:
        """Sender thread: hand the `start` to the connection and report the outcome."""
        start_may_have_gone_out = False
        try:
            with self._writer.ticketed_writes(pending_call.write_ticket):
                self._websocket.send(encoded_frame)
        except ConnectionClosed as connection_closed:
            # The connection is over, and with it the call.
            start_outcome = self._unavailable_error(connection_closed)
        except Exception as send_error:
            # `websockets` either left the connection as it was or ended it:
            # the frame did not go out.
            start_outcome = _request_not_sent(send_error)
        except BaseException as interruption:
            # Interrupted somewhere inside the send: the frame may be in the
            # writer's queue, from which the cancel below takes it back, or
            # still with `websockets`, which then sends it along with the
            # next frame. Nothing tells the second case from "never sent",
            # so there the call keeps its id until the connection ends.
            start_outcome = interruption
            start_may_have_gone_out = True
        else:
            start_outcome = _START_SENT
            start_may_have_gone_out = True
        with self._lock:
            if not start_may_have_gone_out:
                self._withdraw_start(pending_call)
                start_outcome = _stop_not_sent_failure(pending_call, start_outcome)
            cancel_after_start = pending_call.cancel_after_start
            pending_call.set_start_outcome(start_outcome)
        try:
            if start_may_have_gone_out and start_outcome is not _START_SENT:
                # The caller's `_start_call` raises this: nobody reads the call.
                pending_call.let_go_of_unread_messages()
                pending_call.finish(
                    grpc.StatusCode.CANCELLED, "The call was interrupted while it was being sent"
                )
                self._send_cancel(pending_call, start_may_be_queued=True)
            elif cancel_after_start:
                self._send_cancel(pending_call)
        except Exception:
            pass  # the reader thread ends the call when the connection ends

    def _unused_call_id(self) -> int:
        """
        The next call id that no call is using and that no cancel is on its
        way for. Needs `_lock`.
        """
        while True:
            call_id = next(self._call_id_counter)
            if call_id > MAX_CALL_ID:
                self._call_id_counter = itertools.count(1)
                continue
            if (
                call_id not in self._pending_calls_by_id
                and call_id not in self._call_ids_with_cancel_on_its_way
            ):
                return call_id

    def _take_back_unsent_start(self, pending_call: _PendingCall) -> bool:
        """
        If the call's `start` frame was handed over but the connection's
        writer has not begun to write it, remove it from the writer's queue:
        nothing of the call was or will be sent, and its id is free again.
        Returns whether that is so. The caller ends the call.

        A frame that waits there sits behind up to `SEND_BUFFER_BYTES` that
        a slow server has not taken yet.

        Never for a stop: False, and the frame stays (see `_PendingCall.is_stop`).
        """
        if pending_call.is_stop:
            return False
        write_ticket = pending_call.write_ticket
        if write_ticket is None or not self._writer.withdraw(write_ticket):
            return False
        with self._lock:
            if self._pending_calls_by_id.get(pending_call.call_id) is pending_call:
                del self._pending_calls_by_id[pending_call.call_id]
        return True

    def _deadline_reached(self, pending_call: _PendingCall) -> None:
        """
        A caller's wait for the call ran to `pending_call.wait_deadline`.

        At the timeout: a `start` that has not left the writer's queue is
        taken back, and the call ends with DEADLINE_EXCEEDED and nothing
        sent. Otherwise the server has the call, or is getting it, and
        enforces the timeout itself; the caller waits on for its answer
        until the local deadline, where the call is given up and cancelled.
        A stop is neither taken back nor cancelled: it only ends for the
        caller at the local deadline.

        Several callers may wait for one call (`next(stream)` and
        `wait_for_headers()`) and reach the timeout together: the first deals
        with it, and the others then wait on as well.
        """
        with pending_call.deadline_stage_lock:
            if not pending_call.send_deadline_checked:
                pending_call.send_deadline_checked = True
                if self._take_back_unsent_start(pending_call):
                    pending_call.abandoned = True
                    deadline_error = _deadline_passed_before_sending()
                    pending_call.finish(deadline_error.code, deadline_error.details)
                return
        if time.monotonic() < pending_call.local_deadline:
            return  # this caller waited for the timeout, which was dealt with
        self._give_up_locally(pending_call)

    def _give_up_locally(self, pending_call: _PendingCall) -> None:
        """
        The call's local deadline has passed without an answer: end it for
        the caller with DEADLINE_EXCEEDED and tell the server to cancel it.

        The call id stays taken until the server sends the call's `end`.
        The cancel goes out from the canceller thread, not from the caller's:
        a send can wait for a closing handshake the server holds open (up to
        `CLOSE_HANDSHAKE_TIMEOUT_SECONDS`), and the caller is told at its
        local deadline, not after that.

        A stop ends for the caller in the same way, and no cancel is sent.
        """
        if pending_call.is_stop:
            # Not cancelled: only the caller stops waiting.
            pending_call.finish(
                grpc.StatusCode.DEADLINE_EXCEEDED,
                f"No answer from the WebSocket bridge within the timeout; {_STOP_STILL_SENT}",
            )
            pending_call.abandoned = True
            return
        pending_call.finish(
            grpc.StatusCode.DEADLINE_EXCEEDED,
            "No answer from the WebSocket bridge within the timeout",
        )
        pending_call.abandoned = True
        self._calls_to_cancel.put(pending_call)

    def _abandon_call(
        self,
        pending_call: _PendingCall,
        details: str,
        status_code: grpc.StatusCode = grpc.StatusCode.CANCELLED,
    ) -> None:
        """
        The caller left a call that was sent (an interrupt, say, or a stream
        message that does not decode): end it for the caller with
        `status_code` and have the canceller thread cancel it. Takes no lock
        and sends nothing in the caller's thread. Nobody reads the call's
        messages any more, so they are let go. A call whose `end` already
        arrived keeps that status, and no cancel goes out for it. Nor for a
        stop, which is not taken back (see `_PendingCall.is_stop`).
        """
        pending_call.let_go_of_unread_messages()
        if pending_call.is_stop:
            pending_call.finish(status_code, f"{details}; {_STOP_STILL_SENT}")
            return
        pending_call.finish(status_code, details)
        self._calls_to_cancel.put(pending_call)

    def _send_cancel(self, pending_call: _PendingCall, start_may_be_queued: bool = False) -> None:
        """
        Cancel this call, if it is still running: take its `start` back if
        the connection has not begun to write it (the call then ends here,
        with CANCELLED unless it has a status already, and its id is free),
        else send a `cancel` frame. Small, so it does not wait for room.

        While the frame is being handed over the call's id is not given to a
        new call, even if the call's `end` arrives meanwhile: the cancel goes
        out before any `start` that reuses the id.

        Never for a stop: the one place every cancel goes through, so no
        path (a dropped or overflowed stream, an interrupt, a deadline)
        cancels one or takes it back.
        """
        if pending_call.is_stop:
            return
        call_id = pending_call.call_id
        if self._take_back_unsent_start(pending_call):
            pending_call.abandoned = True
            pending_call.finish(
                grpc.StatusCode.CANCELLED, "The call was cancelled before its request was sent"
            )
            return
        with self._lock:
            if self._pending_calls_by_id.get(call_id) is not pending_call:
                return
            if not pending_call.start_handed_over:
                return  # nothing went out; the caller withdraws it
            if pending_call.start_outcome is None and not start_may_be_queued:
                # The `start` is being handed over right now: the sender
                # thread sends the cancel after it, never before.
                pending_call.cancel_after_start = True
                return
            self._call_ids_with_cancel_on_its_way[call_id] += 1
        try:
            encoded_frame = websocket_pb2.ClientFrame(
                call_id=call_id, cancel=websocket_pb2.CallCancel()
            ).SerializeToString()
            try:
                self._websocket.send(encoded_frame)
            except ConnectionClosed:
                pass  # the connection has closed, and the reader thread ends the call
        finally:
            with self._lock:
                self._call_ids_with_cancel_on_its_way[call_id] -= 1
                if self._call_ids_with_cancel_on_its_way[call_id] <= 0:
                    del self._call_ids_with_cancel_on_its_way[call_id]

    def _send_next_queued_cancel(self, pending_call: _PendingCall) -> bool:
        """Canceller thread: cancel a call taken from the queue. Always True."""
        try:
            self._send_cancel(pending_call)
        except Exception:
            pass  # the reader thread ends the call when the connection ends
        return True

    def _unavailable_error(self, connection_closed: ConnectionClosed) -> WebSocketRpcError:
        with self._lock:
            closed_details = (
                self._closed_details
                if self._connection_closed
                else _describe_close(connection_closed)
            )
        return WebSocketRpcError(grpc.StatusCode.UNAVAILABLE, closed_details)

    def _note_write_stall(self, what_the_server_did: str) -> None:
        """Called by the connection's `QueuedWriteSocket`, which then shuts the socket down."""
        with self._lock:
            if not self._connection_closed:
                self._closed_details = f"{_CONNECTION_CLOSED}: the server {what_the_server_did}"

    def _read_next_frame(self, websocket_message) -> str | None:
        """
        Reader thread: route one server frame, as `recv()` returned it.
        Returns None, or why the connection was closed after a frame that
        cannot be read.
        """
        if isinstance(websocket_message, str):
            self._flush_stops_then_close(CloseCode.UNSUPPORTED_DATA)
            return f"{_CONNECTION_CLOSED}: the server sent a text frame"
        server_frame = websocket_pb2.ServerFrame()
        try:
            server_frame.ParseFromString(websocket_message)
        except DecodeError:
            self._flush_stops_then_close(CloseCode.INVALID_DATA)
            return f"{_CONNECTION_CLOSED}: the server sent a frame that is not a ServerFrame"
        self._route_frame(server_frame)
        return None

    def _reader_ended(self, closed_details: str | None, connection_is_over: bool) -> None:
        """
        The reader thread is ending: fail every call, let the sender and the
        canceller end, and close a connection that is still open (the reader
        failed in a way it did not expect), or the server would go on
        sending into a connection nobody reads.
        """
        if not connection_is_over:
            # The socket can still take the stops queued: they go out first,
            # and are then not failed as "not sent" below.
            self._flush_queued_stops_or_log()
        # Before the closing handshake below, so that no caller waits behind
        # it (nobody reads the connection any more, so it can take the whole
        # handshake timeout).
        self._fail_pending_calls(closed_details)
        # Nothing can be sent or cancelled any more: let those threads end.
        self._calls_to_cancel.put(None)
        self._starts_to_send.put(None)
        if not connection_is_over:
            self._close_after_unreadable_frame(CloseCode.INTERNAL_ERROR)

    def _flush_stops_then_close(self, close_code) -> None:
        """
        Reader thread, after a frame it cannot read: the connection is
        still open, so the stops queued are handed over and written first
        (`_flush_queued_stops`), then it is closed with `close_code`.
        """
        self._flush_queued_stops_or_log()
        self._close_after_unreadable_frame(close_code)

    def _flush_queued_stops_or_log(self) -> None:
        """Reader thread: `_flush_queued_stops`, whose failure must not keep it from closing."""
        try:
            self._flush_queued_stops()
        except Exception:
            logger.exception("Sending the stops queued before the connection closes failed")

    def _close_after_unreadable_frame(self, close_code) -> None:
        try:
            self._websocket.close(close_code)
        except Exception:
            pass

    def _route_frame(self, server_frame) -> None:
        frame_kind = server_frame.WhichOneof("kind")
        with self._lock:
            if frame_kind == _FRAME_END:
                # From here on the call id may be used for a new call.
                pending_call = self._pending_calls_by_id.pop(server_frame.call_id, None)
            else:
                pending_call = self._pending_calls_by_id.get(server_frame.call_id)
        if pending_call is None:
            return
        if frame_kind == _FRAME_HEADERS:
            pending_call.deliver_headers()
        elif frame_kind == _FRAME_MESSAGE:
            if not pending_call.deliver_message(server_frame.message):
                self._calls_to_cancel.put(pending_call)
        elif frame_kind == _FRAME_END:
            status_code = _STATUS_CODE_BY_NUMBER.get(
                server_frame.end.status_code, grpc.StatusCode.UNKNOWN
            )
            caller_hears_it = pending_call.finish(
                status_code, server_frame.end.status_message, server_frame.end.reason
            )
            if pending_call.is_stop and (not caller_hears_it or pending_call.reader_gone):
                # The caller left (a timeout, an interrupt, a cancel, a
                # dropped stream): nobody else hears how the stop went.
                _report_unheard_stop_answer(
                    pending_call, status_code, server_frame.end.status_message,
                    server_frame.end.reason,
                )

    def _fail_pending_calls(self, closed_details: str | None) -> None:
        with self._lock:
            self._connection_closed = True
            if closed_details is not None and self._closed_details == _CONNECTION_CLOSED:
                self._closed_details = closed_details
            closed_details = self._closed_details
            # Whether each stop's `start` was written, decided under the lock
            # the sender hands it over under. A frame the writer had not
            # finished is not carried out (the bridge discards a partial
            # message), so the stop was not sent; one finished in the
            # instant after this look is said to be unsent: the safe
            # direction.
            abandoned_calls = [
                (pending_call, pending_call.is_stop and not _start_was_written(pending_call))
                for pending_call in self._pending_calls_by_id.values()
            ]
            self._pending_calls_by_id.clear()
        for pending_call, stop_was_not_sent in abandoned_calls:
            if stop_was_not_sent:
                _report_stop_not_sent(pending_call, closed_details)
                pending_call.finish(grpc.StatusCode.UNAVAILABLE, _with_stop_not_sent(closed_details))
            else:
                pending_call.finish(grpc.StatusCode.UNAVAILABLE, closed_details)


# Put on the cancel queue by the finalizer of a client that was dropped
# without `close()`: the canceller closes the connection and ends.
_CLOSE_DROPPED_CLIENT = "close the connection of a dropped client"


def _close_dropped_client(starts_to_send, calls_to_cancel: _CancelQueue) -> None:
    """
    Finalizer of a `WebSocketClient` nobody refers to any more. Runs in
    whatever thread dropped the last reference, a client thread included,
    possibly in the middle of something else: so it only puts on the two
    queues (neither takes a lock that could be held there) and leaves the
    closing handshake to the canceller thread. The sender first sends the
    stops still queued (`_send_stop_of_a_dropped_client`) and ends at the
    marker; the canceller waits for that, and for the writer, before it
    closes the connection.
    """
    starts_to_send.put(_FLUSH_STOPS_AND_END)
    calls_to_cancel.put(_CLOSE_DROPPED_CLIENT)


def _calls_while_alive(weak_method: weakref.WeakMethod):
    """A callback that calls the method while its object exists, else does nothing."""

    def call_if_alive(*call_arguments):
        bound_method = weak_method()
        if bound_method is not None:
            bound_method(*call_arguments)

    return call_if_alive


def _run_client_worker(
    client_reference, worker_loop, loop_arguments, has_begun_to_run: threading.Event
) -> None:
    """
    Body of every client thread.

    The thread holds the client only through `client_reference`, a weak
    reference, and only while it deals with one item: its waits (`recv()`,
    the queues' `get()`) are in `worker_loop`, a module function that holds
    the connection or the queue it waits on, never the client. So a client
    dropped without `close()` can be collected and its finalizer closes the
    connection. Each item is dealt with in a function of its own, so that
    an idle thread keeps no reference to the last call, its encoded frame
    or its unread messages either.
    """
    has_begun_to_run.set()
    client = client_reference()
    if client is None or client._construction_failed:
        return  # launched after the constructor gave up on it
    del client
    worker_loop(client_reference, *loop_arguments)


def _read_frames(client_reference, websocket) -> None:
    """
    Reader thread: hand each server frame to the call it belongs to. Never
    waits for a consumer.
    """
    closed_details = None
    # False if this thread ends while the connection is still open: an
    # exception it did not expect (see `WebSocketClient._reader_ended`).
    connection_is_over = False
    try:
        while closed_details is None:
            closed_details = _read_and_route_one_frame(client_reference, websocket)
        connection_is_over = True  # closed after a frame that cannot be read, or dropped
    except ConnectionClosed as connection_closed:
        closed_details = _describe_close(connection_closed)
        connection_is_over = True
    except Exception as reader_error:
        logger.exception("The WebSocket client's reader thread failed; closing the connection")
        closed_details = (
            f"{_CONNECTION_CLOSED}: the client's reader thread failed "
            f"({type(reader_error).__name__}: {reader_error})"
        )
    finally:
        client = client_reference()
        if client is not None:
            client._reader_ended(closed_details, connection_is_over)
        # A client that is gone has no calls, and its finalizer has told the
        # other threads to end and the connection to close.


def _read_and_route_one_frame(client_reference, websocket) -> str | None:
    """
    Reader thread: wait for one frame and route it. Returns None, or why
    the connection is over.
    """
    websocket_message = websocket.recv()
    client = client_reference()
    if client is None:
        return f"{_CONNECTION_CLOSED}: the client was dropped without close()"
    return client._read_next_frame(websocket_message)


def _send_queued_starts(
    client_reference, starts_to_send, websocket, starts_flushed: threading.Event,
    calls_by_id: dict,
) -> None:
    """
    Sender thread: send each queued `start`, in order (see
    `_send_next_queued_start`). Sets `starts_flushed` however it ends, so
    that nobody waits for a sender that has gone.
    """
    try:
        while _send_one_queued_start(client_reference, starts_to_send, websocket, calls_by_id):
            pass
    finally:
        starts_flushed.set()


def _send_one_queued_start(client_reference, starts_to_send, websocket, calls_by_id) -> bool:
    """
    Sender thread: wait for a `start` and send it. False once told to end.

    `calls_by_id` is the client's registry of calls, the same dict object;
    it refers to the calls only, never to the client.
    """
    queued_start = starts_to_send.get()
    if queued_start is None:
        return False
    client = client_reference()
    if queued_start is _FLUSH_STOPS_AND_END:
        if client is not None:
            client._hand_over_registered_stops()
        else:
            # Dropped without close(): the registry, not the queue, is the
            # authority, so a stop registered but never queued (its `put`
            # lost to an interrupt, and the recovery's too) is sent as well.
            # No lock: with the client gone nothing else changes the dict
            # (the reader and the canceller need the client, and a thread
            # inside a client method keeps it alive). Copied first anyway.
            registered_calls = sorted(
                list(calls_by_id.values()), key=lambda pending_call: pending_call.call_id
            )
            for pending_call in registered_calls:
                _send_stop_of_a_dropped_client(pending_call, websocket)
        return False
    if client is None:
        # Dropped without close(): its finalizer's marker is on its way.
        # Until then the stops still queued are sent, and nothing else.
        _send_stop_of_a_dropped_client(queued_start[0], websocket)
        return True
    return client._send_next_queued_start(queued_start)


def _stop_still_to_send(pending_call: _PendingCall) -> bool:
    """A stop that has its frame and was neither withdrawn nor handed over."""
    return (
        pending_call.is_stop
        and not pending_call.start_withdrawn
        and not pending_call.start_handed_over
        and pending_call.encoded_start_frame is not None
    )


def _send_stop_of_a_dropped_client(pending_call: _PendingCall, websocket) -> None:
    """
    Sender thread, the client gone: send the `start` of a stop that is
    still to be sent; skip anything else. Nobody else uses the call now.
    A stop found both in the queue and in the registry is sent once.
    """
    if not _stop_still_to_send(pending_call):
        return
    encoded_frame = pending_call.encoded_start_frame
    writer = websocket.socket
    stop_ticket = WriteTicket(expires_at=None)
    try:
        try:
            # No deadline: the canceller closes the connection at the end of
            # the flush time, which stops the writer and ends this wait.
            room_reserved = _reserve_room_for_a_flushed_stop(
                writer, stop_ticket, len(encoded_frame)
            )
        except Exception:
            room_reserved = False
        if not room_reserved:
            logger.warning(
                "A stop (call %d) of a WebSocket client dropped without close() could not be "
                "sent: the connection's writer stopped before there was room for it",
                pending_call.call_id,
            )
            return
        pending_call.encoded_start_frame = None
        pending_call.start_handed_over = True
        try:
            with writer.ticketed_writes(stop_ticket):
                websocket.send(encoded_frame)
        except Exception:
            logger.warning(
                "A stop (call %d) of a WebSocket client dropped without close() could not be "
                "sent",
                pending_call.call_id,
                exc_info=True,
            )
    finally:
        writer.release_reserved_room(stop_ticket)


def _room_limit_for_a_flushed_stop(writer: QueuedWriteSocket, frame_length: int) -> int | None:
    """
    How many bytes may wait in `writer` before a stop of `frame_length`
    bytes is handed over while the stops are flushed (None: no limit).

    The writer fails, dropping everything queued, once more than its cap
    would wait (`QueuedWriteSocket.sendall`). The client's cap is
    `SEND_BUFFER_BYTES + max_message_bytes + UNWAITED_WRITE_BUFFER_BYTES`,
    so this lets the flush fill the queue up to `SEND_BUFFER_BYTES +
    max_message_bytes` and keeps `UNWAITED_WRITE_BUFFER_BYTES` for what is
    written without waiting (cancels, pongs, the close frame). A frame is
    never larger than `max_message_bytes` (`_encoded_start_frame`), so the
    limit is at least `SEND_BUFFER_BYTES`: every stop fits once the queue
    has drained. Read from the writer on every call.
    """
    writer_cap = writer.max_pending_bytes
    if writer_cap is None:
        return None
    return writer_cap - UNWAITED_WRITE_BUFFER_BYTES - frame_length


def _reserve_room_for_a_flushed_stop(writer: QueuedWriteSocket, stop_ticket: WriteTicket,
                                     frame_length: int,
                                     timeout_seconds: float | None = None) -> bool:
    """
    Wait until a stop of `frame_length` bytes fits under
    `_room_limit_for_a_flushed_stop`, for at most `timeout_seconds` (None:
    until there is room or the writer stops), and reserve its room under
    `stop_ticket` (`QueuedWriteSocket.reserve_room`; the caller releases
    it). Returns whether it was reserved.
    """
    room_limit = _room_limit_for_a_flushed_stop(writer, frame_length)
    if room_limit is None:
        return not writer.is_stopped  # no cap: nothing to cross
    return writer.reserve_room(
        stop_ticket, _client_frame_bytes(frame_length), room_limit, timeout_seconds
    )


def _send_queued_cancels(
    client_reference, calls_to_cancel: _CancelQueue, websocket, starts_flushed: threading.Event
) -> None:
    """Canceller thread: send a cancel for each call handed to it."""
    try:
        while _send_one_queued_cancel(
            client_reference, calls_to_cancel, websocket, starts_flushed
        ):
            pass
    finally:
        # A call given up after this (at its local deadline, say) is not
        # kept in the queue for a canceller that is gone.
        calls_to_cancel.stop()


def _send_one_queued_cancel(
    client_reference, calls_to_cancel: _CancelQueue, websocket, starts_flushed: threading.Event
) -> bool:
    """Canceller thread: wait for a call and cancel it. False once told to end."""
    queued_item = calls_to_cancel.get()
    if queued_item is None:
        return False
    if queued_item is _CLOSE_DROPPED_CLIENT:
        # Here, not in the finalizer: the handshake can take
        # `CLOSE_HANDSHAKE_TIMEOUT_SECONDS`. Ends the reader, through
        # `recv()`, and with it the writer. First the stops still queued
        # are let out: the sender sends them and ends (`starts_flushed`,
        # set also if it had ended already), then everything the writer
        # holds is written, both within `STOP_FLUSH_TIMEOUT_SECONDS`.
        flush_deadline = time.monotonic() + STOP_FLUSH_TIMEOUT_SECONDS
        try:
            starts_flushed.wait(STOP_FLUSH_TIMEOUT_SECONDS)
            websocket.socket.wait_for_room(0, max(0.0, flush_deadline - time.monotonic()))
        except Exception:
            logger.exception("Could not flush the stops of a dropped WebSocket client")
        try:
            websocket.close()
        except Exception:
            logger.exception("Could not close the connection of a dropped WebSocket client")
        return False
    client = client_reference()
    if client is None:
        return True  # dropped: its finalizer's marker is on its way
    return client._send_next_queued_cancel(queued_item)


def _request_not_sent(send_error: Exception) -> WebSocketRpcError:
    """
    The error a call raises when its `start` could not be handed to the
    connection for a reason other than the connection's end (which is
    UNAVAILABLE with how it closed): UNAVAILABLE as well, with the cause
    chained. A caller catching `WebSocketRpcError`, the one error a call is
    documented to raise for what happens on the connection, sees it too.
    """
    unsent_error = WebSocketRpcError(
        grpc.StatusCode.UNAVAILABLE,
        f"The request could not be sent ({type(send_error).__name__}: {send_error}). "
        f"Nothing was sent",
    )
    unsent_error.__cause__ = send_error
    return unsent_error


def _with_stop_not_sent(details: str) -> str:
    return f"{details}. {_STOP_NOT_SENT}"


def _report_stop_not_sent(pending_call: _PendingCall, details: str) -> None:
    """
    Log a stop that will never be sent once its caller has stopped waiting
    for it: the caller was told it is still sent, and nobody else hears.
    """
    if pending_call.is_over:
        logger.warning(
            "A stop (call %d) whose caller had stopped waiting for its answer was not "
            "sent: %s",
            pending_call.call_id,
            details,
        )


def _report_unheard_stop_answer(
    pending_call: _PendingCall, status_code: grpc.StatusCode, status_message: str, reason: str
) -> None:
    """
    Reader thread: the `end` of a stop whose caller had stopped waiting for
    it. An answer that says the stop may not have been carried out (a
    status other than OK, an `RCS_ERROR`, no answer that decodes) is logged
    at WARNING, since nobody else hears it; `RCS_DONE` at DEBUG.
    `acknowledged` is not looked at: for a stop the server reads it only
    opportunistically, so false or unset says nothing on a healthy machine.
    """
    caller_left = (
        f"A stop (call {pending_call.call_id}) whose caller had stopped waiting for its answer"
    )
    if status_code is not grpc.StatusCode.OK:
        logger.warning(
            "%s ended with %s: %s (reason %r); it may not have been carried out",
            caller_left, status_code.name, status_message, reason,
        )
        return
    answer_bytes = pending_call.unheard_answer
    if answer_bytes is None:
        logger.warning(
            "%s ended with OK: no answer came; it may not have been carried out", caller_left
        )
        return
    try:
        command_response = linuxcnc_pb2.CommandResponse.FromString(answer_bytes)
    except DecodeError as decode_error:
        logger.warning(
            "%s ended with OK: its answer could not be decoded (%s); it may not have been "
            "carried out",
            caller_left, decode_error,
        )
        return
    if command_response.status == linuxcnc_pb2.RCS_ERROR:
        logger.warning(
            "%s was answered RCS_ERROR (not_sent %s): %s",
            caller_left, command_response.not_sent, command_response.error_message,
        )
        return
    logger.debug("%s was answered with status %d", caller_left, command_response.status)


def _stop_not_sent_failure(pending_call: _PendingCall, failure: BaseException) -> BaseException:
    """
    `failure`, a reason a `start` was not sent, with "This stop was not
    sent" added for a stop (the cause kept). Anything else as it is.
    """
    if not pending_call.is_stop or not isinstance(failure, WebSocketRpcError):
        return failure
    _report_stop_not_sent(pending_call, failure.details)
    stop_failure = WebSocketRpcError(
        failure.code, _with_stop_not_sent(failure.details), failure.reason
    )
    stop_failure.__cause__ = failure.__cause__
    return stop_failure


def _start_is_in_the_writer(pending_call: _PendingCall) -> bool:
    """
    Whether the call's `start` is in the writer's queue (or written): its
    ticket records it as queued (`WriteTicket.queued_entry_count`, set in
    the writer's `sendall` as it queues the frame). Handed over is not
    enough: the sender marks a start handed over before the WebSocket
    library has passed the frame to the writer. Read under the client's
    `_lock`.
    """
    write_ticket = pending_call.write_ticket
    return (
        pending_call.start_handed_over
        and write_ticket is not None
        and write_ticket.queued_entry_count > 0
    )


def _start_was_written(pending_call: _PendingCall) -> bool:
    """Whether the writer has written the call's `start` whole. Read under the client's `_lock`."""
    return (
        pending_call.start_handed_over
        and pending_call.write_ticket is not None
        and pending_call.write_ticket.written
    )


def _closed_before_sending() -> WebSocketRpcError:
    return WebSocketRpcError(
        grpc.StatusCode.UNAVAILABLE,
        "The client closed the WebSocket connection before the request was sent. "
        "Nothing was sent",
    )


def _deadline_passed_before_sending() -> WebSocketRpcError:
    return WebSocketRpcError(
        grpc.StatusCode.DEADLINE_EXCEEDED,
        "The timeout passed while the request waited to be sent (the server is behind "
        "with reading). Nothing was sent",
    )


class _WebSocketStub:
    """
    One method per RPC of a service, named as in the gRPC stub.

    A unary method is `method(request, timeout=None)` and returns the
    response; a server-streaming one is
    `method(request, timeout=None, max_buffered_messages=None)` and returns a
    `WebSocketStream`.
    """

    _service_descriptor = None

    def __init__(self, client: WebSocketClient):
        for method_descriptor in self._service_descriptor.methods:
            if method_descriptor.client_streaming:
                continue
            setattr(
                self,
                method_descriptor.name,
                _stub_method(client, self._service_descriptor, method_descriptor),
            )


def _stub_method(client: WebSocketClient, service_descriptor, method_descriptor):
    method_name = f"/{service_descriptor.full_name}/{method_descriptor.name}"
    response_type = message_factory.GetMessageClass(method_descriptor.output_type)
    if method_descriptor.server_streaming:

        def call_method(
            request, timeout: float | None = None, max_buffered_messages: int | None = None
        ):
            return client.call_stream(
                method_name,
                request,
                response_type,
                timeout=timeout,
                max_buffered_messages=max_buffered_messages,
            )

    else:

        def call_method(request, timeout: float | None = None):
            return client.call_unary(method_name, request, response_type, timeout=timeout)

    call_method.__name__ = method_descriptor.name
    return call_method


class LinuxCNCWebSocketStub(_WebSocketStub):
    """`linuxcnc.LinuxCNCService` over a `WebSocketClient`."""

    _service_descriptor = linuxcnc_pb2.DESCRIPTOR.services_by_name["LinuxCNCService"]


class HalWebSocketStub(_WebSocketStub):
    """`hal.HalService` over a `WebSocketClient`."""

    _service_descriptor = hal_pb2.DESCRIPTOR.services_by_name["HalService"]


class HealthWebSocketStub(_WebSocketStub):
    """`grpc.health.v1.Health` over a `WebSocketClient`."""

    _service_descriptor = health_pb2.DESCRIPTOR.services_by_name["Health"]
