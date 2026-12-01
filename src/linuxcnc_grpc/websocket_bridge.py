"""
WebSocket bridge: the gRPC API over one WebSocket, for clients that cannot
speak gRPC (a web page).

The bridge is a proxy. It opens one gRPC channel to the server's own port and
forwards the encoded request and response messages unchanged; it never calls a
servicer. The frames are defined in proto/websocket.proto.

This module needs the optional `websockets` package
(`pip install linuxcnc-grpc[websocket]`). It does not import `linuxcnc`, `hal`
or the server module, so it also runs in front of the mock server.

It relies on one thing `websockets` does not promise: that a connection built
through `create_connection` uses the socket it was given only through `recv`,
`sendall`, `settimeout`, `shutdown`, `close` and, to wait for data, its file
descriptor (see `QueuedWriteSocket`). That holds for 15.0.1, 16.1.1 and 17.4,
which the tests ran against. A connection that turns out not to be built on
the bridge's socket is refused.

Threads. One for the whole bridge hands on the short calls that had to wait
for a place (`websocket-bridge-dispatcher`). Per connection: the one `websockets` runs the handler in, which reads
the client's frames and hands each call to gRPC (`websocket-bridge-connection`);
one that sends the answers (`websocket-bridge-sender`); one that writes to the
socket (`websocket-bridge-writer`); and those of `websockets` itself. A unary
call has no thread: gRPC reports its end through a callback. All streams of
all connections share one pool (`websocket-bridge-stream`), as large as the
number of long-running calls the bridge forwards at once.
"""

import collections
import contextlib
import errno
import functools
import heapq
import itertools
import logging
import os
import selectors
import socket
import ssl
import threading
import time
from concurrent import futures

import grpc
from google.protobuf.message import DecodeError
from grpc_health.v1 import health_pb2
from websockets.exceptions import ConnectionClosed
from websockets.frames import CloseCode
from websockets.sync.server import ServerConnection, serve as serve_websocket

from linuxcnc_pb import hal_pb2, linuxcnc_pb2, websocket_pb2

from .stop_commands import encoded_request_only_stops_things

logger = logging.getLogger(__name__)

# The WebSocket subprotocol a client must offer. A handshake without it is
# refused, so the frame format can change under a new name later.
WEBSOCKET_SUBPROTOCOL = "linuxcnc-grpc.v1"

# Room for the frame around a request: call id, method name and timeout.
WEBSOCKET_ENVELOPE_BYTES = 1024

# Largest WebSocket message accepted when the caller gives no limit: the
# server's gRPC receive limit (the 10 MiB upload cap plus 1 MiB) plus the
# envelope. server.py passes its own value; tests check the two agree.
DEFAULT_MAX_MESSAGE_BYTES = 10 * 1024 * 1024 + 1024 * 1024 + WEBSOCKET_ENVELOPE_BYTES

# The methods the bridge treats specially.
# The trailing metadata key the server's services set on an abort to say
# why: UNAVAILABLE for LinuxCNC's state, FAILED_PRECONDITION for a machine
# configuration not read yet (`linuxcnc_service.REASON_METADATA_KEY`, repeated here
# because this module imports neither service; a test keeps them equal). Its
# value is passed on in `CallEnd.reason`; no other metadata is.
REASON_METADATA_KEY = "linuxcnc-grpc-reason"

SEND_COMMAND_METHOD = "/linuxcnc.LinuxCNCService/SendCommand"
WAIT_COMPLETE_METHOD = "/linuxcnc.LinuxCNCService/WaitComplete"
UPLOAD_FILE_METHOD = "/linuxcnc.LinuxCNCService/UploadFile"

# Largest request of a SendCommand. The largest thing a command carries is an
# MDI line, which the server refuses above 10000 characters (at most 40000
# bytes).
MAX_COMMAND_REQUEST_BYTES = 64 * 1024

# Largest request of every other method except UploadFile, which may fill the
# whole message. The largest of them is a WatchValues with its 1000 names
# (HAL names are at most 127 characters).
MAX_REQUEST_BYTES = 256 * 1024

# Long-running calls in flight on one connection: every server stream, and
# WaitComplete, which can run as long as a stream (its `timeout` may be
# infinite). Each holds one of the bridge's places for long-running calls
# (`max_long_running_calls`, shared by all connections) and a general worker
# of the gRPC server, so without a count per connection one connection's
# WaitComplete calls could take every place and shut the other pages out of
# their streams.
MAX_LONG_RUNNING_CALLS_PER_CONNECTION = 4

# Characters of a method name the bridge does not know that its refusal
# ("Unknown method: ...") repeats. The name comes from the client and can be
# as long as a frame; the answer to it need not be.
MAX_UNKNOWN_METHOD_NAME_CHARACTERS = 200

# SendCommand calls in flight on one connection: handed to gRPC and not yet
# answered by it. SendCommand is how a client stops the machine, so no other
# limit applies to it: no number of other calls, on this connection or on
# others, and no number of answers the client has not read can make the
# bridge refuse one.
MAX_COMMANDS_PER_CONNECTION = 256

# Long-running calls (every server stream, health Watch included, and
# WaitComplete) the bridge forwards at once, over all connections, when the
# caller gives no number. Each holds a thread of the gRPC server's general
# pool for as long as it runs, and the server refuses a stream or
# WaitComplete beyond its own budget (call_budget: 26 with its default 32
# workers), whoever asks. This is half of that, so native gRPC clients keep
# a share however many pages are open; server.py passes the number that goes
# with the server it built (websocket_call_limits).
DEFAULT_MAX_LONG_RUNNING_CALLS = 13

# Short calls (everything that is neither long-running nor a SendCommand) the
# bridge has in flight at once, over all connections, when the caller gives no
# number. Each can hold a thread of the gRPC server's general pool as long as
# it runs (a ReadFile on storage that does not answer), so they are few. A
# short call that finds no place waits in the bridge and is handed on when
# one is free. SendCommand is not counted: it runs in the server's command
# pool, where the server keeps threads for stops.
DEFAULT_MAX_SHORT_CALLS = 3

# Short calls of one connection that may wait in the bridge for a place. One
# more is refused with RESOURCE_EXHAUSTED.
MAX_WAITING_CALLS_PER_CONNECTION = 64

# A long-running call that ends because it was cancelled or its deadline
# passed keeps its place in the count above for this long. The handler on the
# gRPC server holds its worker thread until it notices that the call is over
# (the real server looks every 0.25 s at most), and the channel does not say
# when that has happened.
LONG_RUNNING_SLOT_LINGER_SECONDS = 0.3

# A call refused because the bridge has too many long-running calls, or the
# connection too many calls waiting, is told so this much later. A client that answers every refusal with a new call would otherwise
# keep the server's process busy with nothing but refusals.
REFUSAL_DELAY_SECONDS = 0.05

# A WebSocket message may come in this many fragments, plus one more for
# every `_MIN_AVERAGE_FRAGMENT_BYTES` it carries. `websockets` before 17.4
# keeps every fragment of an unfinished message, empty ones included, so a
# client could otherwise make it hold fragments without end.
MAX_MESSAGE_FRAGMENTS = 64
_MIN_AVERAGE_FRAGMENT_BYTES = 1024

# Connections at once when the caller gives no number. A connection has five
# threads whatever it does, and up to four file descriptors with `websockets`
# 17 (one with 16). 64 connections stay far below the usual limit of 1024
# descriptors.
DEFAULT_MAX_CONNECTIONS = 64

# Connections over the limit that are being told so (HTTP 503) at once. One
# beyond these is closed without an answer.
REFUSED_HANDSHAKES_AT_ONCE = 8

# How long a client has to send its WebSocket handshake request.
OPEN_TIMEOUT_SECONDS = 5.0

# How long a connection gets to finish the WebSocket closing handshake. Also
# how long close() waits for a connection before it shuts the socket down.
CONNECTION_CLOSE_TIMEOUT_SECONDS = 2.0

# A client whose side takes not one byte for this long while frames are
# waiting for it has stopped reading, and the bridge ends the connection. A
# client that reads slowly is not ended by this; what limits it is the number
# of bytes that may wait for it (below). The time has to be this long because
# TCP does not show every byte the client reads: the client's side announces
# room again only once a good part of its buffer is free, and until then the
# sender sees nothing at all. Measured on loopback connections over four
# minutes: clients reading 8 and 30 kB/s kept their connection on Linux and
# on macOS (a 30 kB/s reader showed nothing for up to 8 s at a time); one
# reading 2 kB/s kept it on macOS and lost it after 30 s on Linux; one
# reading 500 B/s lost it on both. A loopback is the hard case: its segments
# are 16 to 64 kB, and room is announced by the segment.
WRITE_STALL_TIMEOUT_SECONDS = 30.0

# Bytes that may wait to be written to one client before the streams of that
# connection wait with their next message.
SEND_BUFFER_BYTES = 1024 * 1024

# Room on top of that, and of the one message a call may add, for what is
# written without waiting: the answers of unary calls, refusals, pongs, the
# close frame. A client that lets more than the three together pile up is
# disconnected.
UNWAITED_WRITE_BUFFER_BYTES = 1024 * 1024

# After a connection has ended, how long the unary calls started on it may
# still run on the gRPC server before the bridge cancels them. Not
# WaitComplete: it is cancelled at the end of the connection, with the
# streams. A SendCommand that only stops something is never cancelled for
# this (see `_BridgedCall.is_stop`).
PEER_END_UNARY_GRACE_SECONDS = 5.0

# How long close() waits, counted from when it began, for the gRPC server to
# answer the stops the bridge has handed on, before it closes the channel
# (which cancels every call still in flight). The server answers a stop when
# its LinuxCNC call has returned: with a task that does not answer, about 5 s
# for the message being written ahead of it and 5 s for its own (measured on
# the server: about 8.5 s behind one blocked command), so 10 s and a margin.
# Not covered: a stop behind a program open LinuxCNC is not answering (two
# messages, about 10 s) or behind several other stops. A stop still not
# answered then is cancelled with the channel: the server sends it all the
# same if its handler has started, and never sees it if it was still queued
# for a thread of the command pool.
STOP_ANSWER_WAIT_SECONDS = 12.0

# The stops handed on and not yet answered are not bounded: no stop is ever
# refused, delayed or dropped for their number. Each holds tens of KiB in the
# bridge (and about as much in the server) until the server answers it. A
# WARNING is logged when their number reaches a multiple of this above the
# last one warned about; that last one is lowered only once the number has
# fallen a whole step below it (after the first warning, at 1,000: once
# every stop has been answered).
STOPS_IN_FLIGHT_WARNING_STEP = 1000

# Pause after a failed accept(), so a failure that persists (no file
# descriptors left) does not turn the accepting thread into a busy loop.
ACCEPT_RETRY_PAUSE_SECONDS = 0.5

# While accept() keeps failing, how often that is logged.
ACCEPT_FAILURE_LOG_INTERVAL_SECONDS = 30.0

# How long close() waits for the connection threads once every socket is shut
# and the time for their unary calls has passed.
HANDLER_JOIN_TIMEOUT_SECONDS = 5.0

# Host values that mean "every interface" among those a gRPC server can be
# given. Not "" and not an unbracketed "::": the server binds "<host>:<port>",
# and gRPC refuses ":<port>" ("unparsable host:port") and ":::<port>"
# (measured with grpcio 1.76, port 0 and a real port alike), so no server
# this bridge forwards to listens under either name.
ALL_INTERFACES_HOSTS = ("0.0.0.0", "[::]")
# For the bridge's own listening address (`--websocket-host`), which goes to
# `socket.create_server` and not to gRPC: there an unbracketed "::" is the
# usual spelling.
_ALL_INTERFACES_IPV6_HOSTS = ("::", "[::]")

# Largest piece handed to the socket in one send: one TLS record, so that on
# a TLS socket too every piece the peer's side takes counts as progress.
_WRITE_CHUNK_BYTES = 16 * 1024
# The longest the writer thread waits for the socket before it tries a send
# again and looks whether it was stopped. A socket may have room for a few
# bytes long before it is reported writable (Linux reports it only when a
# third of the buffer is free).
_WRITER_POLL_SECONDS = 0.25
# The longest a read waits for the socket before it looks whether the socket
# was closed. Closing a descriptor does not wake a thread waiting for it.
_READER_POLL_SECONDS = 1.0
# Errors of a send that say nothing about the connection: no buffer space
# right now (macOS reports this on a busy loopback).
_PASSING_SEND_ERRORS = frozenset({errno.ENOBUFS, errno.ENOMEM})
# Pause before another send when the last one took nothing and waiting for
# the socket would not wait (it is reported writable, or is short of buffers).
_SEND_RETRY_PAUSE_SECONDS = 0.01
# Errors of a send that mean the peer has gone or the socket was closed.
_PEER_GONE_ERRORS = frozenset({
    errno.EPIPE, errno.ECONNRESET, errno.ENOTCONN, errno.EBADF, errno.ECONNABORTED,
    errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ENETDOWN,
})
# Queue entry that stands for "half-close the socket once all before it is written".
_HALF_CLOSE = object()
# poll() where there is one: it needs no descriptor of its own.
_ReadinessSelector = getattr(selectors, "PollSelector", selectors.SelectSelector)


def websocket_grpc_target(host: str, port: int) -> str:
    """
    The address at which a bridge reaches the gRPC server listening on
    `host`:`port`.

    A server listening on every interface (`ALL_INTERFACES_HOSTS`) is reached
    through 127.0.0.1; one bound to a specific address only answers there.
    An IPv6 address is put in brackets, as a gRPC target needs.
    """
    if host in ALL_INTERFACES_HOSTS:
        return f"127.0.0.1:{port}"
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def build_method_table() -> dict[str, bool]:
    """
    Map each gRPC method the bridge carries to whether it is a server stream.

    Keys are full method names such as "/linuxcnc.LinuxCNCService/GetStatus".
    Read from the service descriptors, so a new RPC is carried without a
    change here. Methods that take a stream of requests cannot be expressed in
    the frame protocol and are left out.
    """
    service_descriptors = (
        linuxcnc_pb2.DESCRIPTOR.services_by_name["LinuxCNCService"],
        hal_pb2.DESCRIPTOR.services_by_name["HalService"],
        health_pb2.DESCRIPTOR.services_by_name["Health"],
    )
    is_server_stream_by_method = {}
    for service_descriptor in service_descriptors:
        for method_descriptor in service_descriptor.methods:
            if method_descriptor.client_streaming:
                continue
            method_name = f"/{service_descriptor.full_name}/{method_descriptor.name}"
            is_server_stream_by_method[method_name] = method_descriptor.server_streaming
    return is_server_stream_by_method


def status_code_number(status_code: grpc.StatusCode) -> int:
    """The number gRPC uses on the wire for a status code (OK is 0)."""
    return status_code.value[0]


def _socket_is_ready(real_socket, readiness_event, timeout_seconds: float) -> bool:
    """
    Wait until `real_socket` can be read (`selectors.EVENT_READ`) or written
    (`selectors.EVENT_WRITE`). False if the time passed first.

    Raises:
        OSError: The socket is closed.
    """
    readiness_selector = _ReadinessSelector()
    try:
        try:
            readiness_selector.register(real_socket, readiness_event)
        except ValueError:
            raise OSError(errno.EBADF, "the socket is closed") from None
        return bool(readiness_selector.select(max(0.0, timeout_seconds)))
    finally:
        readiness_selector.close()


class WriteTicket:
    """
    Marks what one thread hands to a `QueuedWriteSocket` (see
    `QueuedWriteSocket.ticketed_writes`), so that it can be taken back with
    `QueuedWriteSocket.withdraw` while none of it has left the queue.

    Args:
        expires_at: A `time.monotonic()` value. If the writer has not begun
            to write what the ticket marks by then, it drops it instead, as
            `withdraw` would. None: no such time.

    The attributes are written by the `QueuedWriteSocket`, under its lock.
    """

    __slots__ = (
        "expires_at", "queued_entry_count", "reserved_bytes", "transmission_begun",
        "withdrawn", "written_entry_count",
    )

    def __init__(self, expires_at: float | None = None):
        self.expires_at = expires_at
        # How many `sendall` calls were queued under the ticket.
        self.queued_entry_count = 0
        # True once the writer has taken the first of them from the queue.
        # From then on all of them are written: a frame goes out whole.
        self.transmission_begun = False
        # True once they were taken back. Nothing of them was written, and
        # anything still handed over under the ticket is dropped.
        self.withdrawn = False
        # How many of them the writer has written to the socket, whole.
        self.written_entry_count = 0
        # Room kept for what is still to be queued under the ticket
        # (`QueuedWriteSocket.reserve_room`).
        self.reserved_bytes = 0

    @property
    def written(self) -> bool:
        """
        True once everything queued under the ticket so far has been written
        to the socket. False while nothing has been queued under it, and for
        what was taken back or dropped (the writer stopped).
        """
        return (
            not self.withdrawn
            and self.queued_entry_count > 0
            and self.written_entry_count >= self.queued_entry_count
        )


class QueuedWriteSocket:
    """
    Stands in for a connection's socket so that writing never blocks the
    `websockets` connection.

    `websockets` writes with `socket.sendall` while it holds the connection's
    protocol lock, and the thread that reads from the socket needs the same
    lock for every chunk it receives. A peer that does not read therefore
    stops the connection from reading as well. Here `sendall` only puts the
    bytes in a queue and returns; one thread (the writer) writes them to the
    real socket in order.

    The real socket is switched to non-blocking, on every platform and for a
    TLS socket (`ssl.SSLSocket`) as well. The writer sends what the socket
    takes and waits for it with poll(); `recv` and `settimeout` are done here
    in the same way, so the `websockets` connection sees a blocking socket
    with the timeout it set. Everything else is passed on to the real socket.

    Callers that can wait use `wait_for_room()` before they send. What
    `websockets` sends by itself (pongs, a close frame) and what must not
    wait is queued at once; `max_pending_bytes` bounds the queue for those.

    A caller that must not be the write that crosses `max_pending_bytes`
    reserves its room with `reserve_room(ticket, ...)` instead and sends
    inside `ticketed_writes(ticket)`: the check and the reservation are made
    in one hold of the socket's lock, every other write counts the room
    reserved, and the reserved write takes from it. `release_reserved_room`
    gives back what was not used.

    What is queued can be taken back until the writer gets to it: a thread
    sends inside `ticketed_writes(ticket)`, and `withdraw(ticket)` then
    removes everything queued under the ticket, or nothing. This relies on
    `websockets` calling `sendall` in the thread that called its `send`
    (true of 15.0.1, 16.1.1 and 17.4; a ticket that saw no `sendall` is
    never reported as withdrawn).

    Args:
        real_socket: The connection's socket. Its timeout becomes the timeout
            of `recv`.
        stall_timeout_seconds: If the peer's side accepts no byte for this
            long while bytes are waiting, the socket is shut down. A peer
            that takes anything at all in that time is not stalled.
        thread_name: Name of the writer thread.
        max_pending_bytes: If more than this would wait to be written, the
            socket is shut down. None means no limit.

    Attributes:
        on_stall: If set, called just before either shutdown with a few
            words on what the peer did, e.g. "took no data for 30.0 s". It
            runs in the writer thread or in the thread that was sending.
    """

    def __init__(self, real_socket, stall_timeout_seconds, thread_name="websocket-writer",
                 max_pending_bytes=None):
        self._real_socket = real_socket
        self._stall_timeout_seconds = stall_timeout_seconds
        self._max_pending_bytes = max_pending_bytes
        self.on_stall = None
        self._receive_timeout_seconds = real_socket.gettimeout()
        real_socket.setblocking(False)
        try:
            # A send is to take whatever fits, however little: where the
            # socket has a low-water mark for sending (BSD, macOS), a send
            # takes nothing while less than that is free. Linux has none
            # and refuses the option.
            real_socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDLOWAT, 1)
        except (AttributeError, OSError):
            pass
        # Held for each single read from and send to the real socket. Neither
        # waits (the socket is non-blocking), so neither holds the other up.
        # A TLS socket needs it: one that is not blocking cannot be read and
        # written at the same moment (measured: reads then end early with
        # "EOF occurred in violation of protocol").
        self._socket_use = threading.Lock()
        self._state = threading.Condition()
        # (bytes, the WriteTicket they were queued under or None) or _HALF_CLOSE.
        self._queued_writes = collections.deque()
        self._pending_bytes = 0
        # Room reserved with `reserve_room` and not used or given back yet.
        # Counted with `_pending_bytes` against `max_pending_bytes`.
        self._reserved_bytes = 0
        # The ticket of each thread that is inside `ticketed_writes`.
        self._ticket_of_thread = threading.local()
        # When the peer last took a byte or, if nothing was waiting, when
        # something began to wait. Stalling is measured from here.
        self._progress_at = time.monotonic()
        # True once nothing more will be written: closed, failed or stalled.
        self._stopped = False
        # True once a write failed because the peer has gone. What is sent
        # after that is dropped without an error, so that the `websockets`
        # connection goes on reading what the peer sent before it left; an
        # error would make it close the socket at once.
        self._peer_is_gone = False
        # True once close() was called: a read must not wait any longer.
        self._closed = False
        # True if the socket was shut down because the peer stopped reading.
        self.stalled = False
        self._writer_thread = threading.Thread(
            target=self._write_queued, name=thread_name, daemon=True
        )
        try:
            self._writer_thread.start()
        except BaseException:
            # start() can fail after the thread was launched (an interrupt
            # while it waits for the thread), and nobody holds this object
            # to close it. A writer that runs finds it stopped and ends
            # without touching the socket.
            self._stop_writing()
            raise

    def __getattr__(self, attribute_name):
        # fileno, getsockname, getpeername, setsockopt, ...
        return getattr(self._real_socket, attribute_name)

    @property
    def pending_bytes(self) -> int:
        """Bytes handed to `sendall` that the peer's side has not taken yet."""
        return self._pending_bytes

    @property
    def max_pending_bytes(self) -> int | None:
        """Bytes that may wait to be written before `sendall` fails the socket (None: no limit)."""
        return self._max_pending_bytes

    def settimeout(self, timeout_seconds) -> None:
        """Set how long `recv` waits. None waits without limit."""
        self._receive_timeout_seconds = timeout_seconds

    def gettimeout(self):
        return self._receive_timeout_seconds

    def setblocking(self, blocking: bool) -> None:
        self._receive_timeout_seconds = None if blocking else 0.0

    def recv(self, buffer_size: int) -> bytes:
        """
        Read like a blocking socket with the timeout given to `settimeout`.

        Raises:
            TimeoutError: Nothing arrived within the timeout.
            OSError: The socket failed or was closed.
        """
        receive_deadline = None
        if self._receive_timeout_seconds is not None:
            receive_deadline = time.monotonic() + self._receive_timeout_seconds
        while True:
            awaited_event = selectors.EVENT_READ
            try:
                with self._socket_use:
                    return self._real_socket.recv(buffer_size)
            except (BlockingIOError, ssl.SSLWantReadError):
                pass
            except ssl.SSLWantWriteError:
                awaited_event = selectors.EVENT_WRITE
            except InterruptedError:
                continue
            if self._closed:
                raise OSError(errno.EBADF, "the socket is closed")
            wait_seconds = _READER_POLL_SECONDS
            if receive_deadline is not None:
                seconds_left = receive_deadline - time.monotonic()
                if seconds_left <= 0:
                    raise TimeoutError("timed out")
                wait_seconds = min(wait_seconds, seconds_left)
            _socket_is_ready(self._real_socket, awaited_event, wait_seconds)

    def sendall(self, data) -> None:
        """
        Queue `data` for writing. Never waits for the peer.

        Raises:
            BrokenPipeError: Nothing is written any more, because the socket
                was closed or the peer stopped reading. Not raised once the
                peer has gone: the data is dropped then, and the end of the
                connection shows when reading from it.
        """
        write_ticket = getattr(self._ticket_of_thread, "ticket", None)
        with self._state:
            if write_ticket is not None and write_ticket.withdrawn:
                return
            if self._peer_is_gone and not self._closed:
                return
            if self._stopped:
                raise BrokenPipeError(errno.EPIPE, "the connection's writer has stopped")
            # What the ticket reserved is already counted in
            # `_reserved_bytes`: that part of `data` does not count again.
            reserved_for_this_write = 0
            if write_ticket is not None:
                reserved_for_this_write = min(len(data), write_ticket.reserved_bytes)
            queue_is_full = (
                self._max_pending_bytes is not None
                and self._pending_bytes + self._reserved_bytes
                + len(data) - reserved_for_this_write > self._max_pending_bytes
            )
            if not queue_is_full:
                if reserved_for_this_write:
                    write_ticket.reserved_bytes -= reserved_for_this_write
                    self._reserved_bytes -= reserved_for_this_write
                if not self._pending_bytes:
                    self._progress_at = time.monotonic()
                self._queued_writes.append((bytes(data), write_ticket))
                if write_ticket is not None:
                    write_ticket.queued_entry_count += 1
                self._pending_bytes += len(data)
                self._state.notify_all()
        if queue_is_full:
            self._fail(f"left more than {self._max_pending_bytes} bytes waiting to be read")
            raise BrokenPipeError(errno.EPIPE, "the connection's writer has stopped")

    def wait_for_room(self, room_limit_bytes: int, timeout_seconds: float | None = None,
                      stop_waiting=None) -> bool:
        """
        Wait until no more than `room_limit_bytes` are waiting to be written,
        for at most `timeout_seconds` (None: without limit).

        `stop_waiting`, if given, is called under the socket's lock before
        each wait; when it returns True the wait ends. Whoever makes it True
        calls `wake_room_waiters()` afterwards.

        Room reserved with `reserve_room` counts as waiting.

        Returns False if nothing will be written any more, if the time passed
        first, or if `stop_waiting` ended the wait; `is_stopped` tells the
        first apart.
        """
        wait_ends_at = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        with self._state:
            return self._wait_for_room_locked(room_limit_bytes, wait_ends_at, stop_waiting)

    def reserve_room(self, write_ticket: WriteTicket, byte_count: int, room_limit_bytes: int,
                     timeout_seconds: float | None = None, stop_waiting=None) -> bool:
        """
        Wait as `wait_for_room` does, and once there is room keep
        `byte_count` bytes of it for what the calling thread then sends inside
        `ticketed_writes(write_ticket)`, in the same hold of the socket's
        lock. Those writes take from the reservation and do not fail the
        socket for its size; every other write counts it against
        `max_pending_bytes`. So between the look and the send nothing else
        can take the room. Room is only kept where it fits under
        `max_pending_bytes` together with everything else waiting or
        reserved.

        The caller gives back what is left with `release_reserved_room`,
        whatever happens. Returns whether the room was reserved (False as
        for `wait_for_room`).

        Raises:
            ValueError: The room could never be there: `byte_count` is
                larger than `max_pending_bytes`, or the limit is below 0.
                Raised at once rather than waiting, as a wait for it would
                never end (with no timeout, the caller would hang). Not
                reserved less than asked either: the write would then cross
                the cap itself and stop the writer, dropping everything
                queued before it.
        """
        wait_ends_at = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        if self._max_pending_bytes is not None:
            room_limit_bytes = min(room_limit_bytes, self._max_pending_bytes - byte_count)
        if room_limit_bytes < 0:
            raise ValueError(
                f"no room for {byte_count} bytes can be reserved under a limit of "
                f"{room_limit_bytes} bytes (at most {self._max_pending_bytes} may wait)"
            )
        with self._state:
            if not self._wait_for_room_locked(room_limit_bytes, wait_ends_at, stop_waiting):
                return False
            # The total first, then the ticket: whatever interrupts in
            # between, the total is never less than what the tickets hold,
            # so a release can never give back room another ticket keeps.
            # At worst the room is counted reserved for good (less room, the
            # cap never crossed).
            self._reserved_bytes += byte_count
            write_ticket.reserved_bytes += byte_count
            return True

    def release_reserved_room(self, write_ticket: WriteTicket) -> None:
        """Give back what `write_ticket` reserved and did not use. May run more than once."""
        with self._state:
            released_bytes = write_ticket.reserved_bytes
            if released_bytes:
                # The ticket first, then the total (see `reserve_room`): a
                # release interrupted in between and run again gives back
                # nothing more.
                write_ticket.reserved_bytes = 0
                self._reserved_bytes = max(0, self._reserved_bytes - released_bytes)
                self._state.notify_all()

    def _wait_for_room_locked(self, room_limit_bytes: int, wait_ends_at: float | None,
                              stop_waiting) -> bool:
        """`wait_for_room` with `_state` held and the end as a `time.monotonic()` value."""
        while (
            not self._stopped
            and self._pending_bytes + self._reserved_bytes > room_limit_bytes
        ):
            if stop_waiting is not None and stop_waiting():
                return False
            if wait_ends_at is None:
                self._state.wait()
                continue
            seconds_left = wait_ends_at - time.monotonic()
            if seconds_left <= 0:
                return False
            # A longer single wait raises OverflowError.
            self._state.wait(min(seconds_left, threading.TIMEOUT_MAX))
        return not self._stopped

    def wait_until_written(self, write_tickets, timeout_seconds: float | None) -> bool:
        """
        Wait until everything queued under each of `write_tickets` has been
        written (`WriteTicket.written`), for at most `timeout_seconds` (None:
        without limit). Returns whether it has; False at once once nothing
        will be written any more.
        """
        wait_ends_at = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        with self._state:
            while not all(write_ticket.written for write_ticket in write_tickets):
                if self._stopped:
                    return False
                if wait_ends_at is None:
                    self._state.wait()
                    continue
                seconds_left = wait_ends_at - time.monotonic()
                if seconds_left <= 0:
                    return False
                self._state.wait(min(seconds_left, threading.TIMEOUT_MAX))
            return True

    def wake_room_waiters(self) -> None:
        """Have every `wait_for_room` look at its `stop_waiting` again."""
        with self._state:
            self._state.notify_all()

    @property
    def is_stopped(self) -> bool:
        """True once nothing more will be written: closed, failed or stalled."""
        return self._stopped

    @contextlib.contextmanager
    def ticketed_writes(self, write_ticket: WriteTicket):
        """
        Everything the calling thread hands to `sendall` inside this context
        is queued under `write_ticket`.
        """
        self._ticket_of_thread.ticket = write_ticket
        try:
            yield
        finally:
            self._ticket_of_thread.ticket = None

    def withdraw(self, write_ticket: WriteTicket) -> bool:
        """
        Take back what was queued under `write_ticket`, all of it or nothing.

        Returns True if it was queued and none of it will be written: it was
        still in the queue and is removed now, or was removed before (by an
        earlier call, or by the writer because the ticket had expired).
        Returns False if the writer has taken it from the queue, so that it
        was or is being written, and also if nothing has been queued under
        the ticket (yet).
        """
        with self._state:
            if write_ticket.withdrawn:
                return True
            if write_ticket.transmission_begun or not write_ticket.queued_entry_count:
                return False
            self._remove_ticketed_writes_locked(write_ticket)
            return True

    def _remove_ticketed_writes_locked(self, write_ticket: WriteTicket) -> None:
        """`_state` is held, and the writer has not begun on the ticket."""
        write_ticket.withdrawn = True
        if self._stopped:
            return  # the queue was dropped as a whole
        kept_writes = collections.deque()
        for queued_write in self._queued_writes:
            if queued_write is not _HALF_CLOSE and queued_write[1] is write_ticket:
                self._pending_bytes -= len(queued_write[0])
            else:
                kept_writes.append(queued_write)
        self._queued_writes = kept_writes
        self._state.notify_all()

    def shutdown(self, how) -> None:
        if how == socket.SHUT_WR:
            # The half-close ends a closing handshake: it has to come after
            # the close frame, which may still be in the queue.
            with self._state:
                if not self._stopped:
                    self._queued_writes.append(_HALF_CLOSE)
                    self._state.notify_all()
                    return
        else:
            self._stop_writing()
        self._real_socket.shutdown(how)

    def close(self) -> None:
        self._closed = True
        self._stop_writing()
        try:
            # Wakes the writer, and a read, if they are waiting for the peer.
            self._real_socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        # The writer must be gone before the descriptor is closed and its
        # number can be given to another socket.
        if threading.current_thread() is not self._writer_thread:
            self._writer_thread.join()
        self._real_socket.close()

    def _stop_writing(self, stalled: bool = False) -> bool:
        """Drop what is queued and wake everyone. False if already stopped."""
        with self._state:
            if self._stopped:
                return False
            self._stopped = True
            self.stalled = stalled
            self._queued_writes.clear()
            self._pending_bytes = 0
            self._reserved_bytes = 0
            self._state.notify_all()
            return True

    def _stall_description(self) -> str:
        return f"took no data for {self._stall_timeout_seconds} s"

    def _fail(self, what_the_peer_did: str | None) -> None:
        """
        Nothing more can be written: stop, and end the connection for the
        reader too. `what_the_peer_did` is given when the peer is not reading
        and None when the socket itself failed.
        """
        if not self._stop_writing(stalled=what_the_peer_did is not None):
            return
        stall_listener = self.on_stall
        if what_the_peer_did is not None and stall_listener is not None:
            try:
                stall_listener(what_the_peer_did)
            except Exception:
                logger.exception("Handling a stalled WebSocket write failed")
        try:
            self._real_socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _write_queued(self) -> None:
        """Writer thread: write the queue to the real socket, in order."""
        while True:
            with self._state:
                while not self._queued_writes and not self._stopped:
                    self._state.wait()
                if self._stopped:
                    return
                next_write = self._queued_writes[0]
                if next_write is not _HALF_CLOSE and next_write[1] is not None:
                    write_ticket = next_write[1]
                    if (
                        not write_ticket.transmission_begun
                        and write_ticket.expires_at is not None
                        and time.monotonic() >= write_ticket.expires_at
                    ):
                        self._remove_ticketed_writes_locked(write_ticket)
                        continue
                    # Decided here, in the lock hold that takes the entry: a
                    # send that took nothing may still have to be repeated
                    # with the same bytes (TLS), so from the first attempt on
                    # the entry cannot be taken back.
                    write_ticket.transmission_begun = True
            if next_write is _HALF_CLOSE:
                try:
                    with self._socket_use:
                        self._real_socket.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
            elif not self._write_all(next_write[0]):
                return
            with self._state:
                if self._queued_writes and self._queued_writes[0] is next_write:
                    self._queued_writes.popleft()
                if next_write is not _HALF_CLOSE and next_write[1] is not None:
                    # Written whole, also if the queue was dropped meanwhile.
                    next_write[1].written_entry_count += 1
                    self._state.notify_all()

    def _write_all(self, data: bytes) -> bool:
        """
        Write `data`. False if the writer stopped, failed or stalled.

        Every round tries a send, also when the socket was not reported
        writable: whatever the socket takes is the only sign that the peer's
        side is taking data, and it is what the stall time is measured by.
        """
        unsent_bytes = memoryview(data)
        reported_ready_last_round = False
        while unsent_bytes:
            if self._stopped:
                return False
            # What to wait for if this send takes nothing. None: just pause.
            awaited_event = selectors.EVENT_WRITE
            sent_byte_count = 0
            try:
                # After a send that took nothing the next one carries the
                # same bytes, as a TLS socket requires.
                with self._socket_use:
                    sent_byte_count = self._real_socket.send(
                        unsent_bytes[:_WRITE_CHUNK_BYTES]
                    )
            except (BlockingIOError, InterruptedError, ssl.SSLWantWriteError):
                pass
            except ssl.SSLWantReadError:
                # TLS has to read first (a key update). The reading thread
                # may get to it before this one sees the socket readable.
                awaited_event = selectors.EVENT_READ
            except (OSError, ValueError) as error:
                if getattr(error, "errno", None) not in _PASSING_SEND_ERRORS:
                    self._fail_after_send_error(error)
                    return False
                # The system is short of buffers for the moment; the
                # connection is intact. Try again shortly, within the same
                # stall limit.
                awaited_event = None
            if sent_byte_count:
                unsent_bytes = unsent_bytes[sent_byte_count:]
                reported_ready_last_round = False
                with self._state:
                    self._progress_at = time.monotonic()
                    if not self._stopped:
                        self._pending_bytes -= sent_byte_count
                        self._state.notify_all()
                continue
            seconds_until_stall = (
                self._progress_at + self._stall_timeout_seconds - time.monotonic()
            )
            if seconds_until_stall <= 0:
                self._fail(self._stall_description())
                return False
            wait_seconds = min(_WRITER_POLL_SECONDS, seconds_until_stall)
            if awaited_event is None or reported_ready_last_round:
                # Waiting for the socket would return at once.
                reported_ready_last_round = False
                time.sleep(min(_SEND_RETRY_PAUSE_SECONDS, wait_seconds))
                continue
            try:
                reported_ready_last_round = _socket_is_ready(
                    self._real_socket, awaited_event, wait_seconds
                )
            except OSError as error:
                self._fail_after_send_error(error)
                return False
        return True

    def _fail_after_send_error(self, error) -> None:
        """The peer is gone, or the socket was closed under the writer."""
        if getattr(error, "errno", None) in _PEER_GONE_ERRORS:
            # Only writing stops. What the peer sent before it left is still
            # to be read, and reading then ends by itself.
            logger.debug("Writing to a WebSocket peer failed: %r", error)
            with self._state:
                self._peer_is_gone = True
            self._stop_writing()
            return
        logger.warning(
            "Writing to a WebSocket peer failed (%r); ending the connection", error
        )
        self._fail(None)


def connection_with_queued_writes(connection_class, stall_timeout_seconds, thread_name,
                                  max_pending_bytes=None, on_socket_wrapped=None):
    """
    A `create_connection` argument for `websockets`' `serve()` or `connect()`
    that builds `connection_class` on a `QueuedWriteSocket`, so that the
    opening handshake is already written through the queue.

    `on_socket_wrapped`, if given, is called with the `QueuedWriteSocket`
    before the connection is built, in the thread that builds it.
    """

    def create_connection(real_socket, *connection_arguments, **connection_options):
        queued_write_socket = QueuedWriteSocket(
            real_socket, stall_timeout_seconds, thread_name, max_pending_bytes
        )
        try:
            if on_socket_wrapped is not None:
                on_socket_wrapped(queued_write_socket)
            return connection_class(
                queued_write_socket, *connection_arguments, **connection_options
            )
        except BaseException:
            queued_write_socket.close()  # also ends the writer thread
            raise

    return create_connection


class _ConnectionEnded(Exception):
    """A frame cannot be sent because nothing is sent on the connection any more."""


class _StreamCallEnded(Exception):
    """
    A frame of a stream is not queued because its call is over: it ended with
    an error (cancelled, its deadline passed), or it was finished without
    this stream thread.
    """


class _BridgedCall:
    """
    One call of a connection: its id and the gRPC call that carries it, or,
    while it waits for a place among the short calls, its request.
    """

    def __init__(self, connection, call_id: int, method_name: str, is_stream: bool):
        self.connection = connection
        self.call_id = call_id
        self.method_name = method_name
        self.is_stream = is_stream
        self.is_command = method_name == SEND_COMMAND_METHOD
        self.is_long_running = is_stream or method_name == WAIT_COMPLETE_METHOD
        # A SendCommand whose request only stops something
        # (`only_stops_things`). The bridge never cancels it because its
        # connection ended: cancelled while it waits for a thread of the
        # server's command pool, gRPC drops it before its handler runs, and
        # the stop the client sent is lost. For the same reason a `cancel`
        # frame from the client does nothing to it (`_cancel_call`), and it
        # is handed on without a deadline, whatever its `timeout_ms`. Only
        # the closing of the channel ends it early.
        self.is_stop = False
        # None until the call is handed to gRPC.
        self.grpc_call = None
        # True while the call waits in the bridge for a place. Read and
        # written under the connection's `_state`: whoever finds it True
        # there and sets it False (the dispatcher that hands the call on, a
        # cancel frame, the deadline, the end of the connection) is the one
        # that deals with the call.
        self.is_waiting = False
        # While waiting: the encoded request.
        self.waiting_request_bytes = None
        # The `time.monotonic()` value of the call's deadline, counted from
        # the arrival of its `start` frame (None: no deadline).
        self.deadline = None
        # Streams: True once the gRPC call has ended with a status other than
        # OK. A stream thread waiting to queue a frame stops waiting then.
        # Written under the connection's `_state`.
        self.ended_with_an_error = False

    def cancel(self) -> None:
        """
        Cancel the gRPC call. Does nothing once the call has ended, or while
        it has not been handed to gRPC.
        """
        if self.grpc_call is not None:
            self.grpc_call.cancel()


class _QueuedFrame:
    """
    A server frame waiting for the connection's sending thread, which encodes
    it. `not_before` is the earliest time it is sent (see
    `REFUSAL_DELAY_SECONDS`).
    """

    __slots__ = ("call_id", "response_bytes", "status", "reason", "not_before")

    def __init__(self, call_id, response_bytes=None, status=None, not_before=None, reason=""):
        self.call_id = call_id
        # One of the two is given: a `message` frame or an `end` frame.
        # Neither: a `headers` frame.
        self.response_bytes = response_bytes
        self.status = status
        # For an `end` frame: `CallEnd.reason`, the server's
        # REASON_METADATA_KEY trailing metadata, or empty.
        self.reason = reason
        self.not_before = not_before

    @property
    def byte_count(self) -> int:
        """About what the frame takes in the queue."""
        if self.response_bytes is not None:
            return len(self.response_bytes) + 16
        if self.status is not None:
            return len(self.status[1]) + len(self.reason) + 16
        return 16

    def encode(self) -> bytes:
        if self.response_bytes is not None:
            server_frame = websocket_pb2.ServerFrame(
                call_id=self.call_id, message=self.response_bytes
            )
        elif self.status is not None:
            status_code, status_message = self.status
            server_frame = websocket_pb2.ServerFrame(
                call_id=self.call_id,
                end=websocket_pb2.CallEnd(
                    status_code=status_code_number(status_code),
                    status_message=status_message,
                    reason=self.reason,
                ),
            )
        else:
            server_frame = websocket_pb2.ServerFrame(
                call_id=self.call_id, headers=websocket_pb2.CallHeaders()
            )
        return server_frame.SerializeToString()


# The statuses the server sets REASON_METADATA_KEY with: UNAVAILABLE
# ("not-connected", "linuxcnc-gone", "status-unreadable") and
# FAILED_PRECONDITION ("ini-not-read-in-cycle", GetMachineConfig). The
# metadata is read for these only, never for every status: a call the bridge
# cancels just as the server's refusal completes can end CANCELLED with the
# server's trailers recorded, and a call the bridge ended itself must not
# carry a reason.
STATUSES_THAT_CARRY_A_REASON = frozenset({
    grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.FAILED_PRECONDITION,
})


def _reason_of_finished_call(call: _BridgedCall, status_code) -> str:
    """
    The value of the REASON_METADATA_KEY trailing metadata of a gRPC call
    that finished with `status_code`, or empty. Read only for the statuses
    the server sets it with (`STATUSES_THAT_CARRY_A_REASON`). Only that key
    is read, and only a text value is taken. A failure to read the metadata
    gives empty: it never changes how the call ends.
    """
    if status_code not in STATUSES_THAT_CARRY_A_REASON:
        return ""
    try:
        trailing_metadata = call.grpc_call.trailing_metadata()
        for metadata_key, metadata_value in trailing_metadata or ():
            if metadata_key == REASON_METADATA_KEY and isinstance(metadata_value, str):
                return metadata_value
    except Exception:
        logger.debug(
            "Reading the trailing metadata of WebSocket call %s failed",
            call.method_name, exc_info=True,
        )
    return ""


# Why a call whose deadline passed before it was handed to gRPC ends.
DEADLINE_PASSED_BEFORE_HAND_OVER = (
    "The deadline passed before the WebSocket bridge could hand the call on; "
    "it was not carried out"
)
DEADLINE_PASSED_WHILE_WAITING = (
    "The deadline passed while the call waited in the WebSocket bridge; "
    "it was not carried out"
)


def _shortened_method_name(method_name: str) -> str:
    """
    A method name the bridge does not know, as its refusal repeats it: the
    first `MAX_UNKNOWN_METHOD_NAME_CHARACTERS` characters, and "..." if
    that is not all of it.
    """
    if len(method_name) <= MAX_UNKNOWN_METHOD_NAME_CHARACTERS:
        return method_name
    return method_name[:MAX_UNKNOWN_METHOD_NAME_CHARACTERS] + "..."


class _QueuedClose:
    """Stands in the queue of frames for "close the WebSocket now"."""

    def __init__(self, close_code, close_reason: str):
        self.close_code = close_code
        self.close_reason = close_reason


class _BridgeConnection:
    """
    One WebSocket connection: reads client frames and runs their calls.

    The thread that reads the frames deals with each call as its frame
    arrives, in order: a SendCommand is handed to gRPC at once, so a command
    is on its way before the next frame is looked at; a stream or WaitComplete
    is handed on or refused (`max_long_running_calls` over the bridge); any
    other unary call is handed on while fewer than `max_short_calls` of them
    are in flight over the bridge (3 by default), and otherwise waits in the
    bridge for a place (see `WebSocketBridge.add_waiting_call`): it is in
    `_calls_by_id` like any other call, and the bridge's dispatcher thread
    hands it on. That thread never sends and never waits for the client.
    Whatever is to be sent (answers, refusals, the close frame) is put in a
    queue, which the connection's sending thread works through.

    A unary call has no thread: gRPC calls `_unary_call_done` when it ends.
    A stream is forwarded by a thread of the bridge's shared pool.

    A call id belongs to its call from the `start` frame until the call's
    `end` frame is in the queue; both happen under one lock, so a later call
    with the same id has all its frames after that `end`. The counts that
    decide whether a call is admitted are separate from that: they go down
    when gRPC has finished the call, whether or not the client has read the
    answer.
    """

    def __init__(self, websocket, bridge: "WebSocketBridge"):
        self._websocket = websocket
        self._bridge = bridge
        # Guards everything below up to the blank line, and is notified when
        # any of it changes.
        self._state = threading.Condition()
        self._calls_by_id: dict[int, _BridgedCall] = {}
        # Streams and WaitComplete calls handed to gRPC and not yet finished
        # by it (see `MAX_LONG_RUNNING_CALLS_PER_CONNECTION`).
        self._long_running_call_count = 0
        self._command_count = 0
        # The short calls waiting for a place, and the bytes of their requests.
        self._waiting_call_count = 0
        self._waiting_request_bytes = 0
        # Set when the connection ends, whoever ends it. From then on no call
        # is started, whatever frames are still waiting to be read.
        self._ended = False
        self._ended_at = None
        # What the sending thread still has to send, in order.
        self._frames_to_send = collections.deque()
        self._bytes_to_send = 0
        # The one stream frame that has its turn: from the room check before
        # it is queued until it is in the writer's queue or dropped. Streams
        # take turns, so no two pass the room check on the same room.
        self._stream_frame_in_transit = None
        # The sending thread ends when the queue is empty.
        self._stop_sending_when_empty = False
        # Nothing more is sent: the sending thread has ended.
        self._sending_stopped = False

        # The connection's socket, which `_handle_connection` checked.
        self._writer: QueuedWriteSocket = websocket.socket
        self._writer.on_stall = self._end_after_write_stall
        self._sender_thread = threading.Thread(
            target=self._send_queued_frames, name="websocket-bridge-sender", daemon=True
        )
        # Set when no further frame of the client is read.
        self.reading_ended = threading.Event()
        # Set when serve() has returned.
        self.finished = threading.Event()

    def serve(self) -> None:
        """Read frames until the connection ends, then end its calls."""
        self._sender_thread.start()
        try:
            try:
                self._read_frames()
            except ConnectionClosed:
                pass
            except Exception:
                # A fault in the bridge or in `websockets`, not something the
                # client is known to have done. The connection ends as any
                # other does, by the one rule: what was read before is not
                # taken back, so the unary calls handed on get their time
                # below instead of being cancelled at once.
                logger.exception(
                    "Reading a WebSocket connection failed in the bridge; ending it"
                )
                self.end_and_close(CloseCode.INTERNAL_ERROR, "WebSocket bridge failure")
            finally:
                self.reading_ended.set()
            self.end()
            # What the client sent before the connection ended has been
            # handed to gRPC; a command among it still gets to run.
            self._let_unary_calls_finish()
        finally:
            self.end()
            with self._state:
                calls_in_flight = list(self._calls_by_id.values())
                self._stop_sending_when_empty = True
                self._state.notify_all()
            for call in calls_in_flight:
                if call.is_stop:
                    # Left to run to its answer (it has no deadline). Nothing
                    # of the connection waits for it: its answer finds the
                    # sending thread gone and is dropped, and the bridge
                    # knows it as a stop in flight until then (close() waits
                    # for those).
                    continue
                # A call still waiting for a place is dropped: it was not
                # handed on within the time the connection's calls get.
                if not self._end_waiting_call(
                    call, grpc.StatusCode.CANCELLED, "WebSocket connection closed"
                ):
                    call.cancel()
            # It ends by itself: a close it has to send takes no longer than
            # the closing handshake, and after that every send fails.
            self._sender_thread.join()

    def end(self) -> bool:
        """
        The connection has ended: start no further call on it and cancel its
        long-running calls, the streams and the WaitComplete calls. Nobody
        is left to read what they would answer, and cancelling a wait
        changes nothing on the machine: it only stops watching a command
        that runs on. The other unary calls are left running (see
        `_let_unary_calls_finish`), and a stop is never cancelled for the
        end of its connection.

        Does not touch the socket. Returns False if this was done before.
        """
        with self._state:
            if self._ended:
                return False
            self._ended = True
            self._ended_at = time.monotonic()
            long_running_calls_in_flight = [
                call for call in self._calls_by_id.values() if call.is_long_running
            ]
            self._state.notify_all()
        for long_running_call in long_running_calls_in_flight:
            long_running_call.cancel()
        return True

    def end_and_close(self, close_code, close_reason: str) -> None:
        """
        End the connection and have the sending thread close the WebSocket
        after what is already queued. Returns at once.
        """
        self.end()
        with self._state:
            if not self._sending_stopped:
                self._frames_to_send.append(_QueuedClose(close_code, close_reason))
                self._state.notify_all()

    def shut_socket_down(self) -> None:
        """End the connection without a closing handshake."""
        try:
            self._websocket.socket.shutdown(socket.SHUT_RDWR)
        except (AttributeError, OSError):
            pass

    def _end_after_write_stall(self, what_the_client_did: str) -> None:
        """Called by the connection's `QueuedWriteSocket`, which then shuts the socket down."""
        logger.warning(
            "A WebSocket client %s; ending its connection", what_the_client_did
        )
        self.end()

    def _unary_grace_is_over_locked(self, now: float) -> bool:
        """
        The connection has ended and the time its unary calls get after the
        end has passed: nothing more of it is handed on. `_state` is held.
        """
        return (
            self._ended_at is not None
            and now >= self._ended_at + self._bridge.peer_end_unary_grace_seconds
        )

    def _let_unary_calls_finish(self) -> None:
        """
        After the connection has ended: give its short unary calls (every
        unary call but WaitComplete, which `end()` cancelled with the
        streams) a bounded time, counted from when it ended, to finish on
        the gRPC server; those that wait for a place are still handed on
        during it. The caller cancels what is left, except stops, and drops
        what is still waiting.
        """
        grace_deadline = self._ended_at + self._bridge.peer_end_unary_grace_seconds
        with self._state:
            # Not the long-running calls: they were cancelled at the end, and
            # the wait must not depend on when gRPC reports that.
            while any(not call.is_long_running for call in self._calls_by_id.values()):
                seconds_left = grace_deadline - time.monotonic()
                if seconds_left <= 0:
                    break
                self._state.wait(seconds_left)

    # ---- reading ----

    def _read_frames(self) -> None:
        while True:
            websocket_message = self._receive_message()
            # A call's deadline counts from here, before the frame is decoded.
            received_at = time.monotonic()
            if self._ended:
                return
            if websocket_message is None:
                self.end_and_close(
                    CloseCode.POLICY_VIOLATION, "message in too many fragments"
                )
                return
            if isinstance(websocket_message, str):
                self.end_and_close(CloseCode.UNSUPPORTED_DATA, "binary frames only")
                return
            client_frame = websocket_pb2.ClientFrame()
            try:
                client_frame.ParseFromString(websocket_message)
            except DecodeError:
                self.end_and_close(CloseCode.INVALID_DATA, "not a ClientFrame")
                return
            frame_kind = client_frame.WhichOneof("kind")
            if frame_kind == "start":
                if not self._start_call(client_frame.call_id, client_frame.start, received_at):
                    return
            elif frame_kind == "cancel":
                self._cancel_call(client_frame.call_id)
            else:
                # Neither start nor cancel: nothing says what the client wants
                # and no call to answer on.
                self.end_and_close(
                    CloseCode.INVALID_DATA, "ClientFrame without start or cancel"
                )
                return

    def _receive_message(self):
        """
        The next WebSocket message, or None if it came in more fragments than
        a message may (see `MAX_MESSAGE_FRAGMENTS`).

        Read fragment by fragment, so that the fragments are counted here
        instead of piling up inside `websockets`.

        Raises:
            ConnectionClosed: The connection has closed.
        """
        fragments = []
        fragment_byte_count = 0
        for fragment in self._websocket.recv_streaming():
            fragments.append(fragment)
            fragment_byte_count += len(fragment)
            fragments_allowed = (
                MAX_MESSAGE_FRAGMENTS + fragment_byte_count // _MIN_AVERAGE_FRAGMENT_BYTES
            )
            if len(fragments) > fragments_allowed:
                return None
        if not fragments:
            return b""
        if len(fragments) == 1:
            return fragments[0]
        return type(fragments[0])().join(fragments)

    def _start_call(self, call_id: int, call_start, received_at: float) -> bool:
        """
        Hand the call to gRPC, or refuse it with an `end` frame.
        `received_at` is the `time.monotonic()` value at which the frame's
        message had been received.

        Returns False if the connection has ended and reading must stop.
        """
        timeout_seconds = None
        # The deadline counts from the frame's arrival, once: every hand-over
        # to gRPC passes only the time that is left of it.
        deadline = None
        if call_start.HasField("timeout_ms"):
            timeout_seconds = call_start.timeout_ms / 1000.0
            deadline = received_at + timeout_seconds

        method_name = call_start.method
        is_stream = self._bridge.is_server_stream_by_method.get(method_name)
        is_command = method_name == SEND_COMMAND_METHOD
        is_long_running = bool(is_stream) or method_name == WAIT_COMPLETE_METHOD
        # Decoded once, here: a request too large to be forwarded is refused
        # below whatever it says.
        is_stop = (
            is_command
            and len(call_start.request) <= self._bridge.max_request_bytes(method_name)
            and encoded_request_only_stops_things(call_start.request)
        )
        call = None
        # Decided under the lock and not read from the call afterwards: the
        # dispatcher may hand a waiting call on the moment the lock is free.
        call_waits = False
        refusal = None
        refusal_is_delayed = False
        call_id_in_use = False
        with self._state:
            if self._ended:
                return False
            if call_id in self._calls_by_id:
                call_id_in_use = True
            elif timeout_seconds == 0 and not is_stop:
                # A deadline counts from when the frame arrives, so this one
                # has passed. (Handed to gRPC, a timeout of 0 would mean no
                # deadline at all.) Not for a stop, which has no deadline
                # here (see below).
                refusal = (
                    grpc.StatusCode.DEADLINE_EXCEEDED,
                    "timeout_ms is 0: the deadline passed when the call arrived, "
                    "and it was not carried out",
                )
            elif is_stream is None:
                refusal = (
                    grpc.StatusCode.UNIMPLEMENTED,
                    f"Unknown method: {_shortened_method_name(method_name)}",
                )
            elif len(call_start.request) > self._bridge.max_request_bytes(method_name):
                refusal = (
                    grpc.StatusCode.RESOURCE_EXHAUSTED,
                    f"The request of {len(call_start.request)} bytes is larger than "
                    f"the WebSocket bridge forwards for {method_name} (the limit is "
                    f"{self._bridge.max_request_bytes(method_name)} bytes)",
                )
            elif (
                is_command
                and self._command_count >= MAX_COMMANDS_PER_CONNECTION
                and not is_stop
            ):
                refusal = (
                    grpc.StatusCode.RESOURCE_EXHAUSTED,
                    f"Too many SendCommand calls on this connection (the limit is "
                    f"{MAX_COMMANDS_PER_CONNECTION})",
                )
            elif (
                is_long_running
                and self._long_running_call_count >= MAX_LONG_RUNNING_CALLS_PER_CONNECTION
            ):
                refusal = (
                    grpc.StatusCode.RESOURCE_EXHAUSTED,
                    f"Too many streams and WaitComplete calls on this connection "
                    f"(the limit is {MAX_LONG_RUNNING_CALLS_PER_CONNECTION})",
                )
            else:
                call = _BridgedCall(self, call_id, method_name, is_stream)
                # A stop gets no deadline, whatever `timeout_ms` says: one
                # that passes while the stop waits for one of the server's
                # command threads makes gRPC drop it before its handler runs,
                # and a stop must never be dropped. Its `end` is the server's
                # answer, whenever that comes; ending the call for its caller
                # at the timeout is the client's matter. None here, so that
                # nothing downstream can use the timeout by mistake.
                call.deadline = None if is_stop else deadline
                call.is_stop = is_stop
                if self._bridge.take_call_slot(is_command, is_long_running):
                    # Inside the lock: a call that exists is in
                    # `_calls_by_id`, so whoever ends the connection finds
                    # it. Nothing here waits for the server.
                    refusal = self._hand_call_to_grpc_locked(
                        call, call_start.request, DEADLINE_PASSED_BEFORE_HAND_OVER
                    )
                    if refusal is not None:
                        self._bridge.release_call_slot(is_command, is_long_running, None)
                elif is_long_running:
                    refusal = (
                        grpc.StatusCode.RESOURCE_EXHAUSTED,
                        self._bridge.long_running_limit_message(),
                    )
                    refusal_is_delayed = True
                else:
                    # A short call waits for a place. This thread does not:
                    # the bridge's dispatcher hands the call on later.
                    refusal = self._reason_not_to_wait_locked(len(call_start.request))
                    if refusal is not None:
                        refusal_is_delayed = True
                    else:
                        call.is_waiting = True
                        call.waiting_request_bytes = call_start.request
                        self._waiting_call_count += 1
                        self._waiting_request_bytes += len(call_start.request)
                        self._calls_by_id[call_id] = call
                        self._bridge.add_waiting_call(call)
                        call_waits = True
                if refusal is not None:
                    call = None
            if refusal is not None:
                self._queue_frame_locked(
                    _QueuedFrame(
                        call_id,
                        status=refusal,
                        not_before=(
                            time.monotonic() + REFUSAL_DELAY_SECONDS
                            if refusal_is_delayed else None
                        ),
                    )
                )

        if call_id_in_use:
            # Answering on the id would give the client two `end` frames for
            # one id and no way to tell which call each belongs to.
            self.end_and_close(
                CloseCode.POLICY_VIOLATION,
                f"call_id {call_id} belongs to a call that is still running",
            )
            return False
        if refusal is not None:
            self._end_if_too_much_is_queued()
            return True
        if call_waits:
            return True  # the dispatcher has it, or has handed it on already
        # Outside the lock: either may run its part at once, in this thread.
        if not call.is_stream:
            call.grpc_call.add_done_callback(
                functools.partial(self._unary_call_done, call)
            )
            return True
        try:
            self._bridge.stream_threads.submit(self._forward_stream, call)
        except Exception as error:
            logger.exception("No thread for WebSocket stream %s", call.method_name)
            call.cancel()
            self._finish_call(
                call,
                grpc.StatusCode.INTERNAL,
                f"WebSocket bridge failure: {type(error).__name__}: {error}",
            )
        return True

    def _hand_call_to_grpc_locked(self, call: _BridgedCall, request_bytes: bytes,
                                  deadline_passed_message: str):
        """
        Hand a call that has its place to gRPC, with what is left of its
        deadline, and enter it in the connection's counts; `_state` is held.
        Returns None, or the status to refuse the call with; the caller then
        gives the place back.

        The last checks are made here, right before the gRPC call is created
        and in the same hold of `_state`: a call whose deadline has passed is
        refused with `deadline_passed_message`, and one whose connection's
        time for unary calls is over is dropped. Neither is forwarded. A
        stop has no deadline (`call.deadline` is None) and is never dropped.
        """
        now = time.monotonic()
        # Never for a stop, which is not cancelled because its connection
        # ended (`_start_call` refuses nothing once the connection has ended
        # anyway, so this only hardens the rule).
        if not call.is_stop and self._unary_grace_is_over_locked(now):
            return (grpc.StatusCode.CANCELLED, "WebSocket connection closed")
        timeout_seconds = None
        if call.deadline is not None:
            timeout_seconds = call.deadline - now
            if timeout_seconds <= 0:
                return (grpc.StatusCode.DEADLINE_EXCEEDED, deadline_passed_message)
        try:
            call.grpc_call = self._bridge.start_grpc_call(
                call.method_name, call.is_stream, request_bytes, timeout_seconds
            )
        except Exception as error:
            logger.exception("Starting WebSocket call %s failed", call.method_name)
            return (
                grpc.StatusCode.INTERNAL,
                f"WebSocket bridge failure: {type(error).__name__}: {error}",
            )
        self._calls_by_id[call.call_id] = call
        if call.is_command:
            self._command_count += 1
        if call.is_long_running:
            self._long_running_call_count += 1
        if call.is_stop:
            # The connection's lock before the bridge's, as for the counts.
            self._bridge.watch_stop_in_flight(call.grpc_call)
        return None

    def _reason_not_to_wait_locked(self, request_byte_count: int):
        """The status to refuse one more waiting call with, or None; `_state` is held."""
        if self._waiting_call_count >= MAX_WAITING_CALLS_PER_CONNECTION:
            return (
                grpc.StatusCode.RESOURCE_EXHAUSTED,
                f"Too many calls of this connection are waiting in the WebSocket "
                f"bridge (the limit is {MAX_WAITING_CALLS_PER_CONNECTION})",
            )
        # One request may always wait, whatever its size.
        waiting_bytes_limit = self._bridge.max_waiting_request_bytes
        if (
            self._waiting_call_count
            and self._waiting_request_bytes + request_byte_count > waiting_bytes_limit
        ):
            return (
                grpc.StatusCode.RESOURCE_EXHAUSTED,
                f"The requests of this connection that are waiting in the WebSocket "
                f"bridge would take more than {waiting_bytes_limit} bytes",
            )
        return None

    def _stop_waiting_locked(self, call: _BridgedCall) -> bool:
        """
        Claim a call that waits for a place; `_state` is held. False if
        someone else has dealt with it already, or it never waited.
        """
        if not call.is_waiting:
            return False
        call.is_waiting = False
        self._waiting_call_count -= 1
        self._waiting_request_bytes -= len(call.waiting_request_bytes)
        return True

    def _end_waiting_call(self, call: _BridgedCall, status_code, status_message: str) -> bool:
        """
        End a call that still waits for a place, without handing it on.
        False, and nothing done, if it does not wait (any more).
        """
        with self._state:
            if not self._stop_waiting_locked(call):
                return False
            call.waiting_request_bytes = None
            self._queue_frame_locked(
                _QueuedFrame(call.call_id, status=(status_code, status_message))
            )
            del self._calls_by_id[call.call_id]
            self._state.notify_all()
        self._bridge.forget_waiting_call(call)
        self._end_if_too_much_is_queued()
        return True

    def end_waiting_call_at_its_deadline(self, call: _BridgedCall) -> None:
        """Dispatcher thread: the deadline of a call passed while it waited."""
        self._end_waiting_call(
            call,
            grpc.StatusCode.DEADLINE_EXCEEDED,
            DEADLINE_PASSED_WHILE_WAITING,
        )

    def hand_on_waiting_call(self, call: _BridgedCall) -> bool:
        """
        Dispatcher thread: a place among the short calls has been taken for
        this call. Hand the call to gRPC, with the time its deadline leaves.

        Returns False if the place was not used, because the call waits no
        longer, its deadline has passed, its connection ended longer ago than
        `peer_end_unary_grace_seconds`, or gRPC could not start it: the caller
        gives the place back. True if the call has the place now.
        """
        refusal = None
        with self._state:
            if not self._stop_waiting_locked(call):
                return False
            request_bytes = call.waiting_request_bytes
            call.waiting_request_bytes = None
            # Also drops the call if the connection's time for its unary
            # calls is over: its own thread drops the calls still waiting.
            refusal = self._hand_call_to_grpc_locked(
                call, request_bytes, DEADLINE_PASSED_WHILE_WAITING
            )
            if refusal is not None:
                self._queue_frame_locked(_QueuedFrame(call.call_id, status=refusal))
                del self._calls_by_id[call.call_id]
                self._state.notify_all()
        if refusal is not None:
            self._end_if_too_much_is_queued()
            return False
        # Outside the lock: runs at once, in this thread, if the call is over.
        call.grpc_call.add_done_callback(functools.partial(self._unary_call_done, call))
        return True

    def _cancel_call(self, call_id: int) -> None:
        with self._state:
            call = self._calls_by_id.get(call_id)
        if call is None:
            return
        if call.is_stop:
            # A stop is not taken back, by a `cancel` frame no more than by
            # the end of its connection: cancelled while it still waits for
            # one of the server's command threads, gRPC drops it before its
            # handler runs, and it never reaches LinuxCNC. It runs on to its
            # answer (it has no deadline), and its `end` is that answer. (A
            # stop never waits in the bridge: `take_call_slot` hands every
            # SendCommand on at once.)
            return
        if not self._end_waiting_call(
            call, grpc.StatusCode.CANCELLED, "Cancelled while the call waited in the WebSocket bridge"
        ):
            call.cancel()

    # ---- answers ----

    def _unary_call_done(self, call: _BridgedCall, finished_grpc_call) -> None:
        """
        Called by gRPC when a unary call has ended, in a thread all calls of
        the channel share: it must not wait for anything.
        """
        response_bytes = None
        reason = ""
        try:
            status_code = call.grpc_call.code()
            if status_code is grpc.StatusCode.OK:
                status_message = ""
                response_bytes = call.grpc_call.result()
            else:
                status_message = call.grpc_call.details() or ""
                reason = _reason_of_finished_call(call, status_code)
        except Exception as error:
            logger.exception("WebSocket call %s failed in the bridge", call.method_name)
            status_code = grpc.StatusCode.INTERNAL
            status_message = f"WebSocket bridge failure: {type(error).__name__}: {error}"
            response_bytes = None
            reason = ""
        try:
            self._finish_call(call, status_code, status_message, response_bytes, reason)
        except Exception:
            logger.exception(
                "Ending WebSocket call %s failed in the bridge", call.method_name
            )

    def _forward_stream(self, call: _BridgedCall) -> None:
        """Pool thread: forward what the stream sends and its `end`, whatever happens."""
        with self._state:
            if self._calls_by_id.get(call.call_id) is not call:
                # Finished without this thread: the pool kept the work after
                # it failed to start a thread for it, and the call was ended
                # then. Its id may belong to a newer call by now.
                return
        # Runs at once, in this thread, if the call is over already.
        call.grpc_call.add_done_callback(functools.partial(self._stream_call_done, call))
        status_code = grpc.StatusCode.INTERNAL
        status_message = ""
        reason = ""
        try:
            status_code, status_message, reason = self._forward_stream_messages(call)
        except _ConnectionEnded:
            # The client is gone; the `end` cannot be delivered either.
            status_code = grpc.StatusCode.CANCELLED
            status_message = "WebSocket connection closed"
            reason = ""
        except Exception as error:
            logger.exception("WebSocket call %s failed in the bridge", call.method_name)
            status_code = grpc.StatusCode.INTERNAL
            status_message = f"WebSocket bridge failure: {type(error).__name__}: {error}"
            reason = ""
        finally:
            # A stream that stopped early (the client went away) must not go
            # on running on the gRPC server.
            call.cancel()
            try:
                self._finish_call(call, status_code, status_message, reason=reason)
            except Exception:
                logger.exception(
                    "Ending WebSocket call %s failed in the bridge", call.method_name
                )

    def _stream_call_done(self, call: _BridgedCall, finished_grpc_call) -> None:
        """
        Called by gRPC when a stream's call has ended, in a thread all calls
        of the channel share: it must not wait for anything. An error (a
        cancel, the deadline, the end of the connection) ends the stream
        thread's wait to queue a frame.
        """
        try:
            if finished_grpc_call.code() is grpc.StatusCode.OK:
                return  # what the server sent is still forwarded, to the end
            with self._state:
                call.ended_with_an_error = True
                self._state.notify_all()
            self._writer.wake_room_waiters()
        except Exception:
            logger.exception("Ending WebSocket call %s failed in the bridge", call.method_name)

    def _forward_stream_messages(self, call: _BridgedCall):
        grpc_call = call.grpc_call
        try:
            # Returns when the server's response headers arrive or, without
            # any, when the call ends. Only a call that failed outright has
            # ended with an error at this point, and that one sends just
            # `end`.
            grpc_call.initial_metadata()
            failed_before_headers = (
                grpc_call.done() and grpc_call.code() is not grpc.StatusCode.OK
            )
            if not failed_before_headers:
                self._queue_stream_frame(call, _QueuedFrame(call.call_id))

            try:
                # A client that reads slowly makes this thread wait for room
                # before each message; gRPC flow control then holds the
                # server side.
                for response_bytes in grpc_call:
                    self._queue_stream_frame(
                        call, _QueuedFrame(call.call_id, response_bytes=response_bytes)
                    )
            except grpc.RpcError:
                pass  # the status is read from the call below
        except _StreamCallEnded:
            pass  # the frame that waited is dropped; the call's status says why
        status_code = grpc_call.code()
        if status_code is grpc.StatusCode.OK:
            return status_code, "", ""
        return (
            status_code, grpc_call.details() or "", _reason_of_finished_call(call, status_code)
        )

    def _finish_call(self, call: _BridgedCall, status_code, status_message: str,
                     response_bytes: bytes | None = None, reason: str = "") -> None:
        """
        The call is over on the gRPC side: give back its place in the counts,
        queue its last frames and, in the same lock hold, free its id.
        `reason` goes into `CallEnd.reason`. Only
        the first caller for a call does this, while the call is the one in
        `_calls_by_id` under its id; for anyone else it does nothing. Does
        not wait.
        """
        with self._state:
            if self._calls_by_id.get(call.call_id) is not call:
                return
            # Under `_state`, as in `_start_call`: the connection's lock
            # before the bridge's.
            self._bridge.release_call_slot(call.is_command, call.is_long_running, status_code)
            if call.is_command:
                self._command_count -= 1
            if call.is_long_running:
                self._long_running_call_count -= 1
            if response_bytes is not None:
                self._queue_frame_locked(
                    _QueuedFrame(call.call_id, response_bytes=response_bytes)
                )
            self._queue_frame_locked(
                _QueuedFrame(call.call_id, status=(status_code, status_message), reason=reason)
            )
            del self._calls_by_id[call.call_id]
            self._state.notify_all()
        self._end_if_too_much_is_queued()

    # ---- sending ----

    def _queue_frame_locked(self, queued_frame: _QueuedFrame) -> None:
        """Put a frame in the queue; `_state` is held. Dropped if nothing is sent any more."""
        if self._sending_stopped:
            return
        self._frames_to_send.append(queued_frame)
        self._bytes_to_send += queued_frame.byte_count
        self._state.notify_all()

    def _queue_stream_frame(self, call: _BridgedCall, queued_frame: _QueuedFrame) -> None:
        """
        Queue a frame of the stream `call`, from the stream's thread, waiting
        while the client is behind, but not once the call is over.

        The streams of a connection take turns: a frame waits until the
        connection's queue is empty and no other stream frame is in transit,
        then takes the turn (`_stream_frame_in_transit`) and keeps it through
        the writer's room check until the sending thread has handed it to
        the writer, or until it is dropped.

        Raises:
            _StreamCallEnded: The call ended with an error, or was finished,
                before the frame was queued; the frame is dropped.
            _ConnectionEnded: Nothing is sent on the connection any more.
        """
        with self._state:
            while (
                (self._bytes_to_send > 0 or self._stream_frame_in_transit is not None)
                and not self._sending_stopped
                and not call.ended_with_an_error
            ):
                self._state.wait()
            self._raise_if_stream_frame_cannot_be_queued_locked(call)
            self._stream_frame_in_transit = queued_frame
        frame_is_queued = False
        try:
            room_available = self._writer.wait_for_room(
                self._bridge.send_buffer_bytes,
                stop_waiting=lambda: call.ended_with_an_error,
            )
            with self._state:
                self._raise_if_stream_frame_cannot_be_queued_locked(call)
                if not room_available:
                    raise _ConnectionEnded()
                self._queue_frame_locked(queued_frame)
                frame_is_queued = True
        finally:
            if not frame_is_queued:
                self._end_stream_frame_transit(queued_frame)

    def _end_stream_frame_transit(self, queued_frame: _QueuedFrame) -> None:
        """`queued_frame` is in the writer's queue or dropped: the next stream frame's turn."""
        with self._state:
            if self._stream_frame_in_transit is queued_frame:
                self._stream_frame_in_transit = None
                self._state.notify_all()

    def _raise_if_stream_frame_cannot_be_queued_locked(self, call: _BridgedCall) -> None:
        """`_state` is held. See `_queue_stream_frame`."""
        if call.ended_with_an_error or self._calls_by_id.get(call.call_id) is not call:
            raise _StreamCallEnded()
        if self._sending_stopped:
            raise _ConnectionEnded()

    def _end_if_too_much_is_queued(self) -> None:
        """
        The queue normally empties into the socket's own queue at once, and
        that one ends the connection when the client lets too much pile up.
        This is for the time the sending thread is held (in a closing
        handshake).
        """
        with self._state:
            too_much_is_queued = self._bytes_to_send > self._bridge.max_unsent_bytes
        if too_much_is_queued and self.end():
            logger.warning(
                "A WebSocket client left more than %s bytes of answers waiting; "
                "ending its connection", self._bridge.max_unsent_bytes,
            )
            self.shut_socket_down()

    def _send_queued_frames(self) -> None:
        """
        Sending thread: send what is queued, in order. The only place that
        sends on the WebSocket or closes it, because either can wait for the
        closing handshake.
        """
        try:
            while True:
                with self._state:
                    while True:
                        if self._frames_to_send:
                            next_item = self._frames_to_send[0]
                            seconds_until_due = 0.0
                            if getattr(next_item, "not_before", None) is not None:
                                seconds_until_due = next_item.not_before - time.monotonic()
                            if seconds_until_due <= 0:
                                break
                            self._state.wait(seconds_until_due)
                        elif self._stop_sending_when_empty:
                            return
                        else:
                            self._state.wait()
                    self._frames_to_send.popleft()
                    if isinstance(next_item, _QueuedFrame):
                        self._bytes_to_send -= next_item.byte_count
                        self._state.notify_all()
                if isinstance(next_item, _QueuedClose):
                    self._websocket.close(next_item.close_code, next_item.close_reason)
                    return
                try:
                    self._websocket.send(next_item.encode())
                finally:
                    self._end_stream_frame_transit(next_item)
        except ConnectionClosed:
            pass
        except Exception:
            logger.exception("Sending on a WebSocket connection failed; ending it")
            self.end()
            self.shut_socket_down()
        finally:
            with self._state:
                self._sending_stopped = True
                self._frames_to_send.clear()
                self._bytes_to_send = 0
                self._stream_frame_in_transit = None
                self._state.notify_all()


class WebSocketBridge:
    """
    Serves the gRPC API of `grpc_target` over WebSocket on `host`:`port`.

    Args:
        grpc_target: Address of the gRPC server to forward to, e.g.
            "127.0.0.1:50051".
        host: Address to listen on.
        port: Port to listen on; 0 picks a free one (see `bound_port`).
        allowed_origins: Values of the `Origin` header to accept. None or
            empty accepts every origin. With a list, those origins are
            accepted and so is a request without an `Origin` header (a client
            that is not a browser).
        max_message_bytes: Largest WebSocket message accepted, and the send
            and receive limit of the channel to the gRPC server. Only an
            UploadFile request may be that large (see `max_request_bytes`).
        max_long_running_calls: Server streams (health Watch included) and
            WaitComplete calls forwarded at once, over all connections. Each
            holds a thread of the gRPC server's general pool, and the server
            has a limit of its own for them, so this should be a share of
            that limit (`server.websocket_call_limits`). Default:
            `DEFAULT_MAX_LONG_RUNNING_CALLS`.
        max_short_calls: Other calls, SendCommand excluded, in flight at
            once, over all connections. One more waits in the bridge until a
            place is free, up to `MAX_WAITING_CALLS_PER_CONNECTION` per
            connection. Each can hold a thread of the gRPC server's general
            pool too, so this, `max_long_running_calls` and the server's
            health watchers together should leave one of them free.
            Default: `DEFAULT_MAX_SHORT_CALLS`.
        max_connections: Connections at once. One more is refused with
            HTTP 503. Default: `DEFAULT_MAX_CONNECTIONS`.
        write_stall_timeout_seconds: A client that takes no data at all for
            this long while frames wait for it is disconnected. Default:
            `WRITE_STALL_TIMEOUT_SECONDS`.
        peer_end_unary_grace_seconds: How long the unary calls of a
            connection that has ended may still run before they are
            cancelled. close() waits that long for them too. A SendCommand
            that only stops something is not cancelled then; close() waits
            for its answer up to `STOP_ANSWER_WAIT_SECONDS`. Default:
            `PEER_END_UNARY_GRACE_SECONDS`.
        open_timeout_seconds: How long a client has to send its handshake.
            Default: `OPEN_TIMEOUT_SECONDS`.
        send_buffer_bytes: Bytes that may wait to be written to one client
            before its streams wait with their next message. Default:
            `SEND_BUFFER_BYTES`.
    """

    def __init__(
        self,
        grpc_target: str,
        host: str,
        port: int,
        allowed_origins=None,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        max_long_running_calls: int | None = None,
        max_short_calls: int | None = None,
        max_connections: int | None = None,
        write_stall_timeout_seconds: float | None = None,
        peer_end_unary_grace_seconds: float | None = None,
        open_timeout_seconds: float | None = None,
        send_buffer_bytes: int | None = None,
    ):
        def given_or(given_value, default_value):
            return default_value if given_value is None else given_value

        self._grpc_target = grpc_target
        self._host = host
        self._port = port
        self._allowed_origins = list(allowed_origins) if allowed_origins else None
        self.max_message_bytes = max_message_bytes
        self.max_long_running_calls = given_or(
            max_long_running_calls, DEFAULT_MAX_LONG_RUNNING_CALLS
        )
        self.max_short_calls = given_or(max_short_calls, DEFAULT_MAX_SHORT_CALLS)
        self.max_connections = given_or(max_connections, DEFAULT_MAX_CONNECTIONS)
        self.write_stall_timeout_seconds = given_or(
            write_stall_timeout_seconds, WRITE_STALL_TIMEOUT_SECONDS
        )
        self.peer_end_unary_grace_seconds = given_or(
            peer_end_unary_grace_seconds, PEER_END_UNARY_GRACE_SECONDS
        )
        self.send_buffer_bytes = given_or(send_buffer_bytes, SEND_BUFFER_BYTES)
        # Bytes that may wait to be written to one client; one more ends its
        # connection. Room for what the streams may queue, for the largest
        # message a call can add, and for what is queued without waiting.
        self.max_unsent_bytes = (
            self.send_buffer_bytes + self.max_message_bytes + UNWAITED_WRITE_BUFFER_BYTES
        )
        # Bytes the waiting requests of one connection may take together
        # (one request may always wait): the largest message, so an upload
        # can wait, and several can only if they are small.
        self.max_waiting_request_bytes = self.max_message_bytes
        self._open_timeout_seconds = given_or(open_timeout_seconds, OPEN_TIMEOUT_SECONDS)
        self.is_server_stream_by_method = build_method_table()
        # The channel to the gRPC server; None before start().
        self.channel = None
        # The channel's callable for each method; requests and responses stay
        # encoded bytes (no serializers).
        self._grpc_callable_by_method = {}
        # The threads that forward streams, for all connections. A stream
        # keeps its place among the long-running calls until its thread is
        # done, so there are never more streams than threads.
        self.stream_threads = futures.ThreadPoolExecutor(
            max_workers=max(1, self.max_long_running_calls),
            thread_name_prefix="websocket-bridge-stream",
        )

        self._lock = threading.Lock()
        self._connections: set[_BridgeConnection] = set()
        # One thread per accepted socket, from accept() until the connection
        # is over. `websockets` 16 keeps no record of its own, and close()
        # has to wait for every one of them.
        self._handler_threads: set[threading.Thread] = set()
        # Each of those threads' socket: the accepted one until `websockets`
        # builds the connection, the `QueuedWriteSocket` around it after.
        self._socket_by_handler_thread: dict[threading.Thread, object] = {}
        # The threads still in the opening handshake, which close() ends by
        # shutting their socket down.
        self._handshaking_threads: set[threading.Thread] = set()
        # The threads whose only job is to answer HTTP 503.
        self._refusing_threads: set[threading.Thread] = set()
        self._long_running_call_count = 0
        # When each place among the long-running calls that a cancelled call
        # still keeps becomes free (see `LONG_RUNNING_SLOT_LINGER_SECONDS`).
        self._lingering_slot_free_times = collections.deque()
        self._short_call_count = 0
        # The short calls waiting for a place, per connection in the order
        # they arrived. The connections take turns: the first one gets the
        # next place and moves to the end.
        self._waiting_calls_by_connection = collections.OrderedDict()
        # (deadline, sequence number, call) for the waiting calls that have a
        # deadline, as a heap. Calls that wait no longer are left in it until
        # their deadline comes, or until they outnumber the waiting ones.
        self._waiting_call_deadlines = []
        self._deadline_sequence = itertools.count()
        # The gRPC calls of the stops handed on and not yet answered, whether
        # or not their connection is still there. close() waits for them
        # before it closes the channel. The condition shares `_lock`.
        self._stops_in_flight = set()
        # The multiple of `STOPS_IN_FLIGHT_WARNING_STEP` last warned about;
        # lowered once the number falls a whole step below it.
        self._stops_in_flight_warned_at = 0
        self._stop_answered = threading.Condition(self._lock)
        self._stop_answer_wait_seconds = STOP_ANSWER_WAIT_SECONDS
        # Wakes the dispatcher thread; shares `_lock`.
        self._dispatcher_wake = threading.Condition(self._lock)
        self._dispatcher_thread = None
        self._dispatcher_stopped = False
        # Ends the accepting thread without close(): set when start() fails
        # half-way.
        self._accepting_stopped = False
        self._closing = False
        # True from the end of a bind() that succeeded until the port is
        # given back: the listening socket and the wake pair are open and
        # `_bound_port` is set. start() binds only if this is False.
        self._is_bound = False
        self._closing_started = threading.Event()
        self._websocket_server = None
        self._listening_socket = None
        self._accept_wake_receiver = None
        self._accept_wake_sender = None
        self._accept_thread = None
        # Set by the accepting thread when it ends; None while there is none.
        self._accepting_ended = None
        self._bound_port = None
        # Held for the whole of close(), so a second caller returns only when
        # the first has finished.
        self._close_lock = threading.Lock()
        self._close_finished = False

    @property
    def bound_port(self):
        """The port being listened on, or None before bind() or start()."""
        return self._bound_port

    def max_request_bytes(self, method_name: str) -> int:
        """The largest request the bridge forwards for `method_name`."""
        if method_name == UPLOAD_FILE_METHOD:
            return self.max_message_bytes
        if method_name == SEND_COMMAND_METHOD:
            return MAX_COMMAND_REQUEST_BYTES
        return MAX_REQUEST_BYTES

    def take_call_slot(self, is_command: bool, is_long_running: bool) -> bool:
        """
        Count one more call in flight. Returns True if there is room for it.
        Without room a long-running call is refused (`long_running_limit_message`)
        and a short call waits (`add_waiting_call`). A SendCommand always has
        room here.
        """
        if is_command:
            return True
        with self._lock:
            if not is_long_running:
                # Not ahead of calls that are waiting already.
                if (
                    self._waiting_calls_by_connection
                    or self._short_call_count >= self.max_short_calls
                ):
                    return False
                self._short_call_count += 1
                return True
            now = time.monotonic()
            while (
                self._lingering_slot_free_times
                and self._lingering_slot_free_times[0] <= now
            ):
                self._lingering_slot_free_times.popleft()
            slots_taken = self._long_running_call_count + len(self._lingering_slot_free_times)
            if slots_taken >= self.max_long_running_calls:
                return False
            self._long_running_call_count += 1
            return True

    def long_running_limit_message(self) -> str:
        """The status text of a long-running call refused by `take_call_slot`."""
        return (
            f"Too many streams and WaitComplete calls through the WebSocket "
            f"bridge (the limit is {self.max_long_running_calls})"
        )

    def release_call_slot(self, is_command: bool, is_long_running: bool, status_code) -> None:
        """
        A call counted by `take_call_slot` is over. `status_code` is how it
        ended, or None if it was never handed to gRPC.
        """
        if is_command:
            return
        with self._lock:
            if not is_long_running:
                self._short_call_count -= 1
                self._dispatcher_wake.notify_all()
                return
            self._long_running_call_count -= 1
            if status_code in (
                grpc.StatusCode.CANCELLED, grpc.StatusCode.DEADLINE_EXCEEDED
            ):
                # The handler may still be holding its worker thread.
                self._lingering_slot_free_times.append(
                    time.monotonic() + LONG_RUNNING_SLOT_LINGER_SECONDS
                )

    def add_waiting_call(self, call: _BridgedCall) -> None:
        """
        A short call found no place: the dispatcher hands it on when one is
        free. Called with the connection's `_state` held and `call.is_waiting`
        set, so the dispatcher gets to the call only once it is registered.
        """
        with self._lock:
            waiting_calls = self._waiting_calls_by_connection.get(call.connection)
            if waiting_calls is None:
                waiting_calls = collections.deque()
                self._waiting_calls_by_connection[call.connection] = waiting_calls
            waiting_calls.append(call)
            if call.deadline is not None:
                heapq.heappush(
                    self._waiting_call_deadlines,
                    (call.deadline, next(self._deadline_sequence), call),
                )
            self._dispatcher_wake.notify_all()

    def forget_waiting_call(self, call: _BridgedCall) -> None:
        """A waiting call has ended without being handed on."""
        with self._lock:
            waiting_calls = self._waiting_calls_by_connection.get(call.connection)
            if waiting_calls is None:
                return
            try:
                waiting_calls.remove(call)
            except ValueError:
                return  # the dispatcher took it at the same moment
            if not waiting_calls:
                del self._waiting_calls_by_connection[call.connection]

    def _dispatch_waiting_calls(self) -> None:
        """
        Thread `websocket-bridge-dispatcher`: hand each waiting short call to
        gRPC when a place is free, the connections taking turns, and end the
        ones whose deadline passes first. The only place a waiting call is
        handed on. Ends when told to, and once it is no longer the bridge's
        dispatcher (a start() interrupted after launching it gave it up).
        """
        dispatcher_thread = threading.current_thread()
        while True:
            expired_calls = []
            call_to_hand_on = None
            try:
                with self._dispatcher_wake:
                    while True:
                        if (
                            self._dispatcher_stopped
                            or self._dispatcher_thread is not dispatcher_thread
                        ):
                            return
                        # On every pass, not only before sleeping: while a
                        # place is always free the dispatcher never sleeps,
                        # and the heap would keep every call it hands on.
                        # May replace the heap, so it is read after.
                        self._drop_stale_deadlines_locked()
                        now = time.monotonic()
                        call_deadlines = self._waiting_call_deadlines
                        while call_deadlines and call_deadlines[0][0] <= now:
                            expired_calls.append(heapq.heappop(call_deadlines)[2])
                        if expired_calls:
                            break
                        if (
                            self._waiting_calls_by_connection
                            and self._short_call_count < self.max_short_calls
                        ):
                            call_to_hand_on = self._next_waiting_call_locked()
                            self._short_call_count += 1
                            break
                        self._dispatcher_wake.wait(
                            min(call_deadlines[0][0] - now, threading.TIMEOUT_MAX)
                            if call_deadlines else None
                        )
                # Outside the bridge's lock: these take the connection's. One
                # by one, so a failure with one does not leave the others
                # waiting past their deadline: they are off the heap now, and
                # would end only when their turn for a place came.
                for expired_call in expired_calls:
                    try:
                        expired_call.connection.end_waiting_call_at_its_deadline(expired_call)
                    except Exception:
                        logger.exception("Ending a waiting WebSocket call at its deadline failed")
                if call_to_hand_on is not None:
                    place_was_used = False
                    try:
                        place_was_used = call_to_hand_on.connection.hand_on_waiting_call(
                            call_to_hand_on
                        )
                    finally:
                        if not place_was_used:
                            with self._lock:
                                self._short_call_count -= 1
            except Exception:
                logger.exception("Handing on a waiting WebSocket call failed")

    def _next_waiting_call_locked(self) -> _BridgedCall:
        """Take the next waiting call, from the connection whose turn it is; `_lock` is held."""
        connection, waiting_calls = next(iter(self._waiting_calls_by_connection.items()))
        next_call = waiting_calls.popleft()
        if waiting_calls:
            self._waiting_calls_by_connection.move_to_end(connection)
        else:
            del self._waiting_calls_by_connection[connection]
        return next_call

    def _drop_stale_deadlines_locked(self) -> None:
        """Keep the heap of deadlines from growing with calls that wait no longer; `_lock` is held."""
        waiting_call_count = sum(
            len(waiting_calls) for waiting_calls in self._waiting_calls_by_connection.values()
        )
        if len(self._waiting_call_deadlines) > 2 * waiting_call_count + 64:
            self._waiting_call_deadlines = [
                deadline_entry for deadline_entry in self._waiting_call_deadlines
                if deadline_entry[2].is_waiting
            ]
            heapq.heapify(self._waiting_call_deadlines)

    def watch_stop_in_flight(self, stop_grpc_call) -> None:
        """
        A stop has been handed to gRPC: keep it until gRPC has finished it,
        so close() can wait for it (`_wait_for_stops_in_flight`). Does not
        wait; the bridge's lock is not held by the caller.
        """
        with self._lock:
            self._stops_in_flight.add(stop_grpc_call)
            stops_in_flight = len(self._stops_in_flight)
            warn_now = (
                stops_in_flight >= self._stops_in_flight_warned_at + STOPS_IN_FLIGHT_WARNING_STEP
            )
            if warn_now:
                self._stops_in_flight_warned_at = (
                    stops_in_flight // STOPS_IN_FLIGHT_WARNING_STEP * STOPS_IN_FLIGHT_WARNING_STEP
                )
        # Runs at once, in this thread, if the call is over already. Before
        # the warning, so that a log handler that raises cannot leave an
        # answered stop in `_stops_in_flight` (close() would wait for it).
        stop_grpc_call.add_done_callback(
            functools.partial(self._forget_stop_in_flight, stop_grpc_call)
        )
        if warn_now:
            # Logged outside the lock.
            logger.warning(
                "%d stops handed to the gRPC server are not answered yet. Each holds tens "
                "of KiB in this bridge (and about as much in the server) until it is. The "
                "server is not answering stops: LinuxCNC's task has stopped, or a client "
                "sends stops faster than LinuxCNC takes them",
                stops_in_flight,
            )

    def _forget_stop_in_flight(self, stop_grpc_call, finished_grpc_call=None) -> None:
        """Called by gRPC when a stop has ended, in a thread all calls share."""
        with self._lock:
            self._stops_in_flight.discard(stop_grpc_call)
            stops_in_flight = len(self._stops_in_flight)
            if stops_in_flight <= self._stops_in_flight_warned_at - STOPS_IN_FLIGHT_WARNING_STEP:
                # A whole step below: the next multiple reached warns again.
                # Not at once below it, or a number that goes up and down
                # around a multiple would warn at every answer.
                self._stops_in_flight_warned_at = (
                    stops_in_flight // STOPS_IN_FLIGHT_WARNING_STEP * STOPS_IN_FLIGHT_WARNING_STEP
                )
            self._stop_answered.notify_all()

    def _wait_for_stops_in_flight(self, wait_deadline: float) -> None:
        """
        close(), before the channel is closed: wait until gRPC has finished
        every stop the bridge handed on, or until `wait_deadline`
        (`time.monotonic()`).
        """
        with self._lock:
            while self._stops_in_flight:
                seconds_left = wait_deadline - time.monotonic()
                if seconds_left <= 0:
                    logger.warning(
                        "%d stop(s) sent through the WebSocket bridge had no answer from "
                        "the gRPC server %s s after the bridge began closing; closing the "
                        "channel cancels them",
                        len(self._stops_in_flight), self._stop_answer_wait_seconds,
                    )
                    return
                self._stop_answered.wait(seconds_left)

    def start_grpc_call(self, method_name: str, is_stream: bool, request_bytes: bytes,
                        timeout_seconds):
        """Hand a call to gRPC without waiting for the server. Returns the gRPC call."""
        grpc_callable = self._grpc_callable_by_method[method_name]
        if is_stream:
            return grpc_callable(request_bytes, timeout=timeout_seconds)
        return grpc_callable.future(request_bytes, timeout=timeout_seconds)

    def bind(self) -> None:
        """
        Bind the port and listen on it, without accepting anything yet;
        `bound_port` is known afterwards. start() then begins to accept.

        For a caller that must know the port can be had before it starts
        what the bridge forwards to: `serve()` binds before it starts the
        gRPC server, so a port in use ends the process before a single call
        was served. A client that connects in between waits in the
        listening socket's backlog until start(). close() gives the port
        back, also without start().

        Raises:
            OSError: The port cannot be bound. Nothing is left open.
            RuntimeError: Already bound or started, or closed.
        """
        # As start(): never at the same time as close().
        with self._close_lock:
            self._bind_once()

    def _bind_once(self) -> None:
        """The work of bind(); `_close_lock` is held."""
        with self._lock:
            if self._closing:
                raise RuntimeError("The WebSocket bridge has been closed")
            if self._is_bound:
                raise RuntimeError("The WebSocket bridge has already been bound")
            if self._websocket_server is not None or self.channel is not None:
                raise RuntimeError(
                    "Undoing a failed start() of the WebSocket bridge was interrupted: "
                    "call close()"
                )

            if self._allowed_origins is None:
                logger.warning(
                    "WebSocket bridge: every origin is allowed. Any web page open on a "
                    "machine that can reach this port can use the API. Restrict it with "
                    "--websocket-origin."
                )
                accepted_origins = None
            else:
                # None lets a request without an Origin header through.
                accepted_origins = [*self._allowed_origins, None]

            # What is opened goes into the bridge's fields as soon as it
            # exists, so a rollback that is interrupted leaves it to close()
            # (`_close_what_start_acquired`). Until start() returns, only
            # bind(), start() and close() look at them, and never two at once.
            binding_failure = None
            try:
                listen_host, socket_options = _listen_address(self._host)
                # Only used to bind the port and to build the function that
                # runs one connection. Its serve_forever() is not: it returns
                # for good when accept() fails, and in `websockets` 16 it
                # keeps no record of the threads it starts.
                websocket_server = serve_websocket(
                    self._handle_connection,
                    listen_host,
                    self._port,
                    origins=accepted_origins,
                    subprotocols=[WEBSOCKET_SUBPROTOCOL],
                    # Status at 10 Hz on a controller CPU: not worth deflating.
                    compression=None,
                    max_size=self.max_message_bytes,
                    open_timeout=self._open_timeout_seconds,
                    close_timeout=CONNECTION_CLOSE_TIMEOUT_SECONDS,
                    process_request=self._refuse_handshake_when_full,
                    create_connection=connection_with_queued_writes(
                        ServerConnection,
                        self.write_stall_timeout_seconds,
                        thread_name="websocket-bridge-writer",
                        max_pending_bytes=self.max_unsent_bytes,
                        on_socket_wrapped=self._remember_wrapped_socket,
                    ),
                    **socket_options,
                )
                self._websocket_server = websocket_server
                self._listening_socket = websocket_server.socket
                # accept() must not wait for a client that connected and went
                # away again before the accepting thread got to it.
                websocket_server.socket.setblocking(False)
                self._accept_wake_receiver, self._accept_wake_sender = socket.socketpair()
                self._bound_port = websocket_server.socket.getsockname()[1]
                # Last: only a bridge that has all of it is bound.
                self._is_bound = True
            except BaseException as failure:
                # Closed below, outside `_lock`: no thread was started.
                binding_failure = failure
        if binding_failure is not None:
            self._close_what_start_acquired()
            raise binding_failure

    def start(self) -> None:
        """
        Start accepting connections (thread `websocket-bridge`), binding the
        port first unless bind() has done so. If it fails, nothing is left
        open, the port bind() bound included.
        """
        # start() and close() never run at the same time, so whichever runs
        # is the only one that closes the descriptors, a failed start()'s
        # rollback included.
        with self._close_lock:
            self._start_once()

    def _start_once(self) -> None:
        """The work of start(); `_close_lock` is held."""
        with self._lock:
            if self._closing:
                raise RuntimeError("The WebSocket bridge has been closed")
            if self._websocket_server is not None and self._accept_thread is not None:
                raise RuntimeError("The WebSocket bridge has already been started")
            is_bound = self._is_bound
        if not is_bound:
            # Refuses a bridge whose failed start() was not undone to the
            # end, and closes what it opened if it fails.
            self._bind_once()
        with self._lock:
            # What start() opens goes into the bridge's fields as soon as it
            # exists, as in bind().
            acquiring_failure = None
            thread_start_failure = None
            try:
                channel = self.channel = grpc.insecure_channel(
                    self._grpc_target,
                    options=[
                        ("grpc.max_send_message_length", self.max_message_bytes),
                        ("grpc.max_receive_message_length", self.max_message_bytes),
                        # The target is this machine; never through a proxy.
                        ("grpc.enable_http_proxy", 0),
                    ],
                )
                grpc_callable_by_method = {
                    method_name: (
                        channel.unary_stream(method_name)
                        if is_server_stream else channel.unary_unary(method_name)
                    )
                    for method_name, is_server_stream in self.is_server_stream_by_method.items()
                }
                # Set by the accepting thread itself on its way out: from then
                # on it touches no descriptor.
                accepting_ended = threading.Event()
                accept_thread = threading.Thread(
                    target=self._accept_connections,
                    args=(accepting_ended,),
                    name="websocket-bridge",
                    daemon=True,
                )
                dispatcher_thread = threading.Thread(
                    target=self._dispatch_waiting_calls,
                    name="websocket-bridge-dispatcher",
                    daemon=True,
                )
            except BaseException as failure:
                # Closed below, outside `_lock`: no thread was started.
                acquiring_failure = failure

            if acquiring_failure is None:
                try:
                    self._grpc_callable_by_method = grpc_callable_by_method
                    self._accept_thread = accept_thread
                    self._accepting_ended = accepting_ended
                    self._dispatcher_thread = dispatcher_thread
                    self._dispatcher_thread.start()
                    self._accept_thread.start()
                except BaseException as start_failure:
                    thread_start_failure = start_failure
                    # Whichever of them did start ends at once.
                    self._dispatcher_stopped = True
                    self._accepting_stopped = True
                    self._dispatcher_wake.notify_all()
        if acquiring_failure is not None:
            self._close_what_start_acquired()
            raise acquiring_failure
        if thread_start_failure is not None:
            # Outside `_lock`, which the dispatcher needs to see that it is to end.
            self._undo_partial_start(
                accept_thread, accepting_ended, (accept_thread, dispatcher_thread)
            )
            raise thread_start_failure
        logger.info(
            "WebSocket bridge listening on %s:%s, forwarding to %s",
            self._host, self._bound_port, self._grpc_target,
        )

    def close(self) -> None:
        """
        Stop accepting, end every connection, close the channel and join
        every thread. Streams and WaitComplete calls are cancelled at once;
        the other unary calls already handed to gRPC get
        `peer_end_unary_grace_seconds` to finish, and close() waits for them. A SendCommand that only stops something is
        not cancelled then: close() waits for its answer, until
        `STOP_ANSWER_WAIT_SECONDS` after it began, before it closes the
        channel. Safe to call more than once, and before or
        without start(). Must not be called from a connection's own thread.
        """
        with self._close_lock:
            if self._close_finished:
                return
            self._close_once()
            # Only once every step has run: a close() that was interrupted
            # is taken up again by the next one.
            self._close_finished = True

    def _close_once(self) -> None:
        """
        The work of close(). Every step can be run again. Whatever fails, the
        dispatcher is told to stop and the channel is closed, and so are the
        descriptors unless the accepting thread is still running (a later
        close() has to be able to wake it).
        """
        stop_wait_deadline = time.monotonic() + self._stop_answer_wait_seconds
        with self._lock:
            # From here on no connection is accepted, and one that
            # finishes its handshake is closed at once instead of served.
            self._closing = True
            accept_thread = self._accept_thread
            accepting_ended = self._accepting_ended
        self._closing_started.set()
        try:
            try:
                self._end_accepting_and_connections(accept_thread, accepting_ended)
            finally:
                # After the connections: until each has ended, the calls it
                # has waiting are still handed on. Also when ending them was
                # interrupted, so the dispatcher never outlives the bridge.
                with self._lock:
                    self._dispatcher_stopped = True
                    self._dispatcher_wake.notify_all()
            dispatcher_thread = self._dispatcher_thread
            if dispatcher_thread is not None and dispatcher_thread.is_alive():
                dispatcher_thread.join()
        finally:
            # The accepting thread's own word, not is_alive(): a join that was
            # interrupted can leave is_alive() false while the thread runs.
            if accepting_ended is None or accepting_ended.is_set():
                self._close_listening_descriptors()
            if self.channel is not None:
                try:
                    # The connections have ended and their other calls are
                    # over or cancelled; the stops they sent may still be on
                    # their way to a thread of the server's command pool.
                    self._wait_for_stops_in_flight(stop_wait_deadline)
                finally:
                    # Cancels whatever is still in flight, which ends the
                    # threads that forward streams.
                    self.channel.close()
            self.stream_threads.shutdown(wait=True)

    def _end_accepting_and_connections(self, accept_thread, accepting_ended) -> None:
        """Stop accepting, then end every connection and join its thread."""
        if accepting_ended is not None and not accepting_ended.is_set():
            # The descriptors are still open: they are closed only once the
            # accepting thread has ended.
            self._accept_wake_sender.send(b"x")
            accept_thread.join()
            accepting_ended.wait()
        self._close_listening_descriptors()

        # No new thread can appear now.
        with self._lock:
            connections = list(self._connections)
            handshaking_sockets = [
                self._socket_by_handler_thread[handshaking_thread]
                for handshaking_thread in self._handshaking_threads
            ]
            handler_threads = list(self._handler_threads)
        # A client that has not sent its handshake request would keep its
        # thread for the rest of the open timeout.
        for handshaking_socket in handshaking_sockets:
            try:
                handshaking_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self._close_connections(connections)

        join_deadline = time.monotonic() + HANDLER_JOIN_TIMEOUT_SECONDS
        for handler_thread in handler_threads:
            handler_thread.join(max(0.0, join_deadline - time.monotonic()))
            if handler_thread.is_alive():
                logger.error(
                    "A WebSocket connection thread did not end within %s s of "
                    "its socket being shut down",
                    HANDLER_JOIN_TIMEOUT_SECONDS,
                )

    def _undo_partial_start(self, accept_thread, accepting_ended, bridge_threads) -> None:
        """
        start() failed after it bound the port: one of its threads did not
        start, or start() was interrupted. End the threads that are running,
        close what start() opened and leave the bridge as it was before
        start(). `_lock` is not held.

        A thread whose start() was interrupted may have been launched all the
        same and run later. It is not waited for: it ends by itself once it
        sees that it is no longer the bridge's thread, before it touches a
        descriptor.
        """
        # Before the join: one that is interrupted can leave is_alive() false
        # while the thread runs. A thread not alive now either never runs or
        # runs late, and then touches nothing.
        accepting_was_running = accept_thread.is_alive()
        try:
            with contextlib.suppress(OSError):
                self._accept_wake_sender.send(b"x")
            for bridge_thread in bridge_threads:
                if bridge_thread.is_alive():
                    bridge_thread.join()
        finally:
            # The accepting thread may be in select() on the descriptors:
            # they are closed only once it says it has ended. It was woken
            # and told to stop, so it ends at once; the limit is for a fault.
            accepting_has_ended = (
                not accepting_was_running
                or accepting_ended.wait(HANDLER_JOIN_TIMEOUT_SECONDS)
            )
            if not accepting_has_ended:
                # The bridge keeps the thread and the descriptors: close()
                # wakes and joins it, then closes them.
                logger.error(
                    "The WebSocket bridge's accepting thread did not end within %s s "
                    "of a failed start(); close() closes the port",
                    HANDLER_JOIN_TIMEOUT_SECONDS,
                )
            else:
                with self._lock:
                    # The threads are given up in the same lock hold that
                    # clears the stop flags.
                    self._accept_thread = None
                    self._accepting_ended = None
                    self._dispatcher_thread = None
                    self._dispatcher_stopped = False
                    self._accepting_stopped = False
                self._close_what_start_acquired()

    def _close_what_start_acquired(self) -> None:
        """
        Close what start() opened, from the bridge's fields, once no thread
        of the bridge uses it: the listening socket, the wake pair and what
        `websockets` opened beside them, then the channel. Each field is
        cleared only after what it holds is closed, so if this is interrupted
        close() finishes it; `_websocket_server` is cleared last, and until
        then start() refuses to run.
        """
        with self._lock:
            # First: a bridge that has lost any of it is not bound.
            self._is_bound = False
        self._close_listening_descriptors()
        with self._lock:
            channel = self.channel
        if channel is not None:
            channel.close()
            with self._lock:
                self.channel = None
        with self._lock:
            self._grpc_callable_by_method = {}
            self._bound_port = None
            self._websocket_server = None

    def _close_listening_descriptors(self) -> None:
        """
        Close the listening socket, the socket pair that wakes the accepting
        thread and what `websockets` opened beside them. Once the accepting
        thread is gone or never started. Only close() and a failed start()
        call it, under `_close_lock`. Each descriptor is closed once: a socket's field is
        cleared only after it is closed, so a call that was interrupted is
        finished by the next one (closing a socket object again does
        nothing), and see `_close_unused_library_descriptors` for the
        others.
        """
        for field_name in ("_listening_socket", "_accept_wake_sender", "_accept_wake_receiver"):
            with self._lock:
                open_socket = getattr(self, field_name)
            if open_socket is None:
                continue
            with contextlib.suppress(OSError):
                open_socket.close()
            with self._lock:
                setattr(self, field_name, None)
        _close_unused_library_descriptors(self._websocket_server)

    def _close_connections(self, connections) -> None:
        # Frees the gRPC server's threads of the streams and waits at once, keeps
        # frames that are still to be read from starting anything, and has
        # each connection's sending thread close its WebSocket.
        for connection in connections:
            connection.end_and_close(CloseCode.GOING_AWAY, "server shutting down")

        # One second more than the closing handshake itself is given.
        handshake_deadline = time.monotonic() + CONNECTION_CLOSE_TIMEOUT_SECONDS + 1.0
        for connection in connections:
            if not connection.reading_ended.wait(
                max(0.0, handshake_deadline - time.monotonic())
            ):
                logger.warning(
                    "A WebSocket connection did not close in time; shutting its socket down"
                )
                connection.shut_socket_down()
        # With its socket shut down a connection stops reading at once, and
        # then waits no longer than the grace time for its unary calls. The
        # limit on top is for a fault in that, so close() returns whatever
        # happens.
        end_deadline = (
            time.monotonic() + self.peer_end_unary_grace_seconds + HANDLER_JOIN_TIMEOUT_SECONDS
        )
        for connection in connections:
            if not connection.finished.wait(max(0.0, end_deadline - time.monotonic())):
                logger.error(
                    "A WebSocket connection did not end within %s s of its socket "
                    "being shut down",
                    self.peer_end_unary_grace_seconds + HANDLER_JOIN_TIMEOUT_SECONDS,
                )

    def _accept_connections(self, accepting_ended: threading.Event) -> None:
        """
        Thread `websocket-bridge`: accept connections until close().

        A failure does not end the thread: it is logged, and after a pause
        the thread accepts again.

        It also ends once it is no longer the bridge's accepting thread: a
        start() that was interrupted after launching it has given it up.
        Sets `accepting_ended` on its way out, after its last use of a
        descriptor.
        """
        try:
            accepting_thread = threading.current_thread()

            def accepting_is_over():
                return (
                    self._closing
                    or self._accepting_stopped
                    or self._accept_thread is not accepting_thread
                )

            ready_poller = None
            last_failure_logged_at = None
            while not accepting_is_over():
                try:
                    if ready_poller is None:
                        # Used only once both sockets are in it: one without the
                        # wake socket would never see close().
                        new_poller = selectors.DefaultSelector()
                        try:
                            new_poller.register(self._listening_socket, selectors.EVENT_READ)
                            new_poller.register(self._accept_wake_receiver, selectors.EVENT_READ)
                        except BaseException:
                            new_poller.close()
                            raise
                        ready_poller = new_poller
                    ready_poller.select()
                    if accepting_is_over():
                        break
                    try:
                        accepted_socket, client_address = self._listening_socket.accept()
                    except (BlockingIOError, InterruptedError, ConnectionAbortedError):
                        continue
                    # On BSD and macOS an accepted socket inherits the listening
                    # socket's non-blocking mode; `websockets` needs it blocking.
                    accepted_socket.setblocking(True)
                    self._start_handler_thread(accepted_socket, client_address)
                    if last_failure_logged_at is not None:
                        logger.info("WebSocket bridge: accepting connections again")
                        last_failure_logged_at = None
                except Exception as error:
                    # Typically OSError: no file descriptor left. The connection
                    # stays in the listen queue and is taken when one is free.
                    now = time.monotonic()
                    if (
                        last_failure_logged_at is None
                        or now - last_failure_logged_at >= ACCEPT_FAILURE_LOG_INTERVAL_SECONDS
                    ):
                        last_failure_logged_at = now
                        logger.error(
                            "WebSocket bridge: accepting a connection failed (%s: %s); "
                            "trying again every %s s",
                            type(error).__name__, error, ACCEPT_RETRY_PAUSE_SECONDS,
                        )
                    self._closing_started.wait(ACCEPT_RETRY_PAUSE_SECONDS)
            if ready_poller is not None:
                ready_poller.close()
        finally:
            accepting_ended.set()

    def _start_handler_thread(self, accepted_socket, client_address) -> None:
        handler_thread = threading.Thread(
            target=self._run_handler,
            args=(accepted_socket, client_address),
            name="websocket-bridge-connection",
            daemon=True,
        )
        with self._lock:
            # start() may have been undone while this thread waited for the
            # lock: no handler is started on what it rolled back.
            admission_refused = (
                self._accepting_stopped or self._accept_thread is not threading.current_thread()
            )
            served_connection_count = len(self._handler_threads) - len(self._refusing_threads)
            over_the_limit = served_connection_count >= self.max_connections
            answer_with_503 = (
                over_the_limit and len(self._refusing_threads) < REFUSED_HANDSHAKES_AT_ONCE
            )
            if not admission_refused and (not over_the_limit or answer_with_503):
                self._handler_threads.add(handler_thread)
                self._socket_by_handler_thread[handler_thread] = accepted_socket
                self._handshaking_threads.add(handler_thread)
                if answer_with_503:
                    self._refusing_threads.add(handler_thread)
        if admission_refused:
            accepted_socket.close()
            return
        if over_the_limit:
            logger.warning(
                "WebSocket bridge: refusing a connection from %s, %s are open "
                "(the limit)", client_address, self.max_connections,
            )
            if not answer_with_503:
                accepted_socket.close()
                return
        try:
            handler_thread.start()
        except RuntimeError:
            # No thread to be had. The accepting thread logs it and pauses.
            self._forget_handler_thread(handler_thread)
            accepted_socket.close()
            raise

    def _forget_handler_thread(self, handler_thread) -> None:
        with self._lock:
            self._handler_threads.discard(handler_thread)
            self._socket_by_handler_thread.pop(handler_thread, None)
            self._handshaking_threads.discard(handler_thread)
            self._refusing_threads.discard(handler_thread)

    def _remember_wrapped_socket(self, queued_write_socket) -> None:
        """Runs in a handler thread when `websockets` builds its connection."""
        with self._lock:
            self._socket_by_handler_thread[threading.current_thread()] = queued_write_socket

    def _run_handler(self, accepted_socket, client_address) -> None:
        """
        A connection's thread: the `websockets` handshake, then
        `_handle_connection`, then the closing handshake. `websockets` closes
        the socket.
        """
        handler_thread = threading.current_thread()
        try:
            self._websocket_server.handler(accepted_socket, client_address)
        except Exception:
            logger.exception("A WebSocket connection thread failed")
        finally:
            with self._lock:
                handler_socket = self._socket_by_handler_thread.get(handler_thread)
            # `websockets` has closed it on every path it expects. Closing
            # again does nothing; on any other path this ends the writer
            # thread and frees the descriptor.
            try:
                handler_socket.close()
            except OSError:
                pass
            self._forget_handler_thread(handler_thread)

    def _refuse_handshake_when_full(self, websocket, handshake_request):
        """Called by `websockets` with each handshake request. None accepts it."""
        with self._lock:
            refuse = threading.current_thread() in self._refusing_threads
        if refuse:
            return websocket.respond(503, "Too many WebSocket connections\n")
        return None

    def _handle_connection(self, websocket) -> None:
        """Runs in the connection's own thread, after the opening handshake."""
        if not isinstance(websocket.socket, QueuedWriteSocket):
            # Without it a client that stops reading stops the bridge from
            # reading its frames, a stop included.
            logger.error(
                "This version of the websockets package did not build the connection "
                "on the bridge's socket; refusing the WebSocket connection"
            )
            try:
                websocket.close(CloseCode.INTERNAL_ERROR, "unsupported websockets version")
            except Exception:
                logger.debug("Closing a WebSocket connection failed", exc_info=True)
            return
        connection = None
        with self._lock:
            # close() no longer has to end this thread by its socket.
            self._handshaking_threads.discard(threading.current_thread())
            refuse_connection = self._closing
            if not refuse_connection:
                connection = _BridgeConnection(websocket, self)
                self._connections.add(connection)
        if refuse_connection:
            try:
                websocket.close(CloseCode.GOING_AWAY, "server shutting down")
            except Exception:
                logger.debug("Closing a WebSocket connection failed", exc_info=True)
            return
        try:
            # Read once: the address cannot be asked for after the socket closed.
            try:
                client_address = websocket.remote_address
            except OSError:
                client_address = None
            logger.info("WebSocket client connected: %s", client_address)
            connection.serve()
            logger.info("WebSocket client disconnected: %s", client_address)
        finally:
            with self._lock:
                self._connections.discard(connection)
            connection.finished.set()


def _close_unused_library_descriptors(websocket_server) -> None:
    """
    Close what a `websockets` server object opened for its own
    serve_forever() and shutdown(), which the bridge does not use: a pipe in
    `websockets` 16, a socket pair in 17. Safe to call again: a plain
    descriptor number is forgotten before it is closed (another file may get
    the number once it is closed), a socket object after.
    """
    if websocket_server is None:
        return
    for attribute_name in ("shutdown_watcher", "shutdown_notifier"):
        unused_descriptor = getattr(websocket_server, attribute_name, None)
        if unused_descriptor is None:
            continue
        try:
            if isinstance(unused_descriptor, int):
                setattr(websocket_server, attribute_name, None)
                os.close(unused_descriptor)
            else:
                unused_descriptor.close()
                setattr(websocket_server, attribute_name, None)
        except OSError:
            pass


def _listen_address(host: str):
    """
    Turn a host as given to the gRPC server into what `socket.create_server`
    takes: the host without brackets, and the socket options IPv6 needs.
    """
    if host in _ALL_INTERFACES_IPV6_HOSTS:
        socket_options = {"family": socket.AF_INET6}
        if socket.has_dualstack_ipv6():
            # As gRPC does for "[::]": IPv4 clients are served too.
            socket_options["dualstack_ipv6"] = True
        return "::", socket_options
    unbracketed_host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if ":" in unbracketed_host:
        return unbracketed_host, {"family": socket.AF_INET6}
    return unbracketed_host, {}
