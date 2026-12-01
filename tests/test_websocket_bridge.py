"""
The WebSocket bridge and its Python client, in front of the mock servicers.

Nearly every test runs the gRPC server and the bridge in this process, on free
ports, so it can see the server side of a call (was it cancelled?) and check
that no thread is left behind. One test starts `tests/mock_server.py` as a
child process to check its `--websocket-port` flag.
"""

import collections
import contextlib
import errno
import fcntl
import functools
import gc
import inspect
import itertools
import logging
import pickle
import queue
import random
import selectors
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import termios
import threading
import time
import types
from concurrent import futures
from pathlib import Path

import grpc
import pytest
from grpc_health.v1 import health, health_pb2, health_pb2_grpc
from websockets.exceptions import ConnectionClosed, InvalidHandshake
from websockets.frames import CloseCode
from websockets.sync.client import connect as connect_websocket
from websockets.sync.server import serve as serve_websocket

import mock_server
from linuxcnc_pb import hal_pb2, hal_pb2_grpc, linuxcnc_pb2, linuxcnc_pb2_grpc, websocket_pb2
from linuxcnc_grpc import websocket_bridge
from linuxcnc_grpc.call_budget import (
    CommandPoolRouter,
    LongLivedCallBudget,
    new_command_pool,
    worker_budget,
)
from linuxcnc_grpc.health_service import HealthServicer
from linuxcnc_grpc.websocket_bridge import (
    DEFAULT_MAX_MESSAGE_BYTES,
    MAX_COMMAND_REQUEST_BYTES,
    MAX_COMMANDS_PER_CONNECTION,
    MAX_MESSAGE_FRAGMENTS,
    MAX_REQUEST_BYTES,
    MAX_LONG_RUNNING_CALLS_PER_CONNECTION,
    MAX_WAITING_CALLS_PER_CONNECTION,
    REFUSAL_DELAY_SECONDS,
    WEBSOCKET_ENVELOPE_BYTES,
    WEBSOCKET_SUBPROTOCOL,
    WebSocketBridge,
    build_method_table,
)
from linuxcnc_grpc.websocket_client import (
    HalWebSocketStub,
    HealthWebSocketStub,
    LinuxCNCWebSocketStub,
    WebSocketClient,
    WebSocketRpcError,
    WebSocketStream,
)
from linuxcnc_grpc import websocket_client

MOCK_SERVER_PATH = Path(__file__).parent / "mock_server.py"

# As the real server: the upload cap, and the gRPC receive limit above it.
UPLOAD_LIMIT_CHARACTERS = 10 * 1024 * 1024
GRPC_RECEIVE_LIMIT_BYTES = DEFAULT_MAX_MESSAGE_BYTES - WEBSOCKET_ENVELOPE_BYTES

# A WaitComplete carrying this serial blocks in the test servicer.
BLOCKING_WAIT_SERIAL = 424242

# Longest any single step of a test may take before it counts as failed.
STEP_TIMEOUT_SECONDS = 10.0

# What "promptly" means for a stop: far above what a working bridge needs on
# a loaded test machine, far below every timeout the bridge itself has.
PROMPT_SECONDS = 2.0

GET_STATUS_METHOD = "/linuxcnc.LinuxCNCService/GetStatus"
WAIT_COMPLETE_METHOD = "/linuxcnc.LinuxCNCService/WaitComplete"
STREAM_STATUS_METHOD = "/linuxcnc.LinuxCNCService/StreamStatus"
STREAM_ERRORS_METHOD = "/linuxcnc.LinuxCNCService/StreamErrors"
WATCH_VALUES_METHOD = "/hal.HalService/WatchValues"
SEND_COMMAND_METHOD = "/linuxcnc.LinuxCNCService/SendCommand"
READ_FILE_METHOD = "/linuxcnc.LinuxCNCService/ReadFile"
LIST_FILES_METHOD = "/linuxcnc.LinuxCNCService/ListFiles"
GET_MACHINE_CONFIG_METHOD = "/linuxcnc.LinuxCNCService/GetMachineConfig"

# A call without a deadline reports more seconds remaining than this (a year).
SECONDS_REMAINING_WITHOUT_A_DEADLINE = 365 * 24 * 3600.0
UPLOAD_FILE_METHOD = "/linuxcnc.LinuxCNCService/UploadFile"

# ReadFile calls, of 1 MiB each, that `fill_the_socket_of` has answered to a
# client that does not read: more than the socket buffers hold (Linux lets
# the bridge's send buffer grow to 4 MiB; the client's receive buffer is kept
# small by `open_connection_that_never_reads`), so the bridge's writes stop,
# and less than the bridge lets wait for one client.
SOCKET_FILLING_CALL_COUNT = 10

# Short calls the bridges of these tests have in flight at once, unless a test
# says otherwise: room for `fill_the_socket_of` and a few more.
TEST_BRIDGE_SHORT_CALLS = SOCKET_FILLING_CALL_COUNT + 6

# Names of the threads the bridge, the client and `websockets` start, and of
# the worker threads of the gRPC server these tests put behind the bridge.
BRIDGE_THREAD_NAME_PARTS = (
    "websocket", "conn_handler", "sock_handler", "recv_events", "keepalive"
)
GRPC_BACKEND_THREAD_NAME = "test-grpc-backend"


class BridgeTestLinuxCNCServicer(mock_server.MockLinuxCNCServicer):
    """The mock servicer plus a blocking call, an upload and cancellation records."""

    def __init__(self):
        super().__init__()
        self.release_blocked_waits = threading.Event()
        self.blocked_wait_started = threading.Semaphore(0)
        self.blocked_wait_cancelled = threading.Event()
        self.error_stream_ended = threading.Event()
        self.read_file_answered = threading.Semaphore(0)
        self._records_lock = threading.Lock()
        # `serial` of every SendCommand request, in the order they arrived,
        # and what each had left of its deadline.
        self.received_command_serials = []
        self.command_seconds_remaining = []
        self.command_received = threading.Semaphore(0)
        self.status_streams_running = 0
        self.status_streams_started = 0
        # While set, SendCommand answers only when the blocked waits are released.
        self.hold_commands = threading.Event()
        # `serial` of every SendCommand whose call was over (cancelled) by the
        # time it was let go.
        self.held_commands_cancelled = []
        # `serial` of every SendCommand whose RPC gRPC has ended (answered,
        # cancelled or past its deadline), in the order gRPC ended them.
        self.command_rpcs_ended = []
        # While set, GetStatus answers only when the blocked waits are released.
        self.hold_status = threading.Event()
        self.status_received = threading.Semaphore(0)
        # Set when a held GetStatus found its call over (cancelled) before
        # the blocked waits were released.
        self.held_status_cancelled = threading.Event()
        # "status" or "list" for every GetStatus and ListFiles, in the order
        # they arrived, and what each GetStatus had left of its deadline
        # (without a deadline gRPC reports centuries).
        self.short_calls_received = []
        self.status_seconds_remaining = []
        # While set, GetMachineConfig is refused FAILED_PRECONDITION, with
        # this value as the reason metadata unless it is empty.
        self.machine_config_refusal_reason = None

    def SendCommand(self, request, context):
        with self._records_lock:
            self.received_command_serials.append(request.serial)
            self.command_seconds_remaining.append(context.time_remaining())
        context.add_callback(functools.partial(self._record_command_rpc_ended, request.serial))
        self.command_received.release()
        if self.hold_commands.is_set():
            self.release_blocked_waits.wait(STEP_TIMEOUT_SECONDS)
            if not context.is_active():
                with self._records_lock:
                    self.held_commands_cancelled.append(request.serial)
        return super().SendCommand(request, context)

    def _record_command_rpc_ended(self, serial):
        with self._records_lock:
            self.command_rpcs_ended.append(serial)

    def GetMachineConfig(self, request, context):
        if self.machine_config_refusal_reason is None:
            return super().GetMachineConfig(request, context)
        if self.machine_config_refusal_reason:
            context.set_trailing_metadata(
                ((websocket_bridge.REASON_METADATA_KEY, self.machine_config_refusal_reason),)
            )
        context.abort(grpc.StatusCode.FAILED_PRECONDITION, "INI not read in cycle")

    def ListFiles(self, request, context):
        with self._records_lock:
            self.short_calls_received.append("list")
        return super().ListFiles(request, context)

    def GetStatus(self, request, context):
        with self._records_lock:
            self.short_calls_received.append("status")
            self.status_seconds_remaining.append(context.time_remaining())
        self.status_received.release()
        if self.hold_status.is_set():
            held_until = time.monotonic() + STEP_TIMEOUT_SECONDS
            while not self.release_blocked_waits.wait(0.02):
                if not context.is_active():
                    self.held_status_cancelled.set()
                    break
                if time.monotonic() >= held_until:
                    break
        return super().GetStatus(request, context)

    def StreamStatus(self, request, context):
        with self._records_lock:
            self.status_streams_running += 1
            self.status_streams_started += 1
        try:
            yield from super().StreamStatus(request, context)
        finally:
            with self._records_lock:
                self.status_streams_running -= 1

    def ReadFile(self, request, context):
        try:
            return super().ReadFile(request, context)
        finally:
            self.read_file_answered.release()

    def WaitComplete(self, request, context):
        if request.serial != BLOCKING_WAIT_SERIAL:
            return super().WaitComplete(request, context)
        rpc_ended = threading.Event()
        context.add_callback(rpc_ended.set)
        self.blocked_wait_started.release()
        while not self.release_blocked_waits.is_set():
            if rpc_ended.wait(0.02):
                self.blocked_wait_cancelled.set()
                break
        return linuxcnc_pb2.CommandResponse(
            serial=request.serial, status=linuxcnc_pb2.RCS_DONE
        )

    def StreamErrors(self, request, context):
        context.add_callback(self.error_stream_ended.set)
        yield from super().StreamErrors(request, context)

    def UploadFile(self, request, context):
        if len(request.content) > UPLOAD_LIMIT_CHARACTERS:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"File content exceeds maximum size of {UPLOAD_LIMIT_CHARACTERS} characters",
            )
        return linuxcnc_pb2.UploadFileResponse(path=request.filename)


CARRIED_SERVICE_DESCRIPTORS = (
    linuxcnc_pb2.DESCRIPTOR.services_by_name["LinuxCNCService"],
    hal_pb2.DESCRIPTOR.services_by_name["HalService"],
    health_pb2.DESCRIPTOR.services_by_name["Health"],
)


def thread_names_containing(name_parts):
    return sorted(
        thread.name
        for thread in threading.enumerate()
        if any(name_part in thread.name for name_part in name_parts)
    )


def bridge_thread_names():
    return thread_names_containing(BRIDGE_THREAD_NAME_PARTS)


def threads_started_by_a_test():
    return thread_names_containing((*BRIDGE_THREAD_NAME_PARTS, GRPC_BACKEND_THREAD_NAME))


@pytest.fixture
def no_threads_left_behind():
    """Fails a test that leaves a bridge, client, connection or server thread running."""
    yield
    deadline = time.monotonic() + STEP_TIMEOUT_SECONDS
    while threads_started_by_a_test() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert threads_started_by_a_test() == []


# General worker threads of the real server (`create_server`'s default,
# `server.DEFAULT_MAX_WORKERS`).
REAL_SERVER_WORKER_COUNT = 32

# Streams and WaitCompletes a bridge forwards at once unless told otherwise:
# half of what the real server allows with its default workers.
DEFAULT_LONG_RUNNING_LIMIT = 13


@contextlib.contextmanager
def running_grpc_backend(worker_count, built_like_the_real_server=False):
    """
    The mock gRPC server on a free port: (servicer, "127.0.0.1:<port>").

    With `built_like_the_real_server` it has what `create_server` gives the
    real one for `worker_count` workers (call_budget): SendCommand in a
    command pool of its own, the limit on streams and WaitComplete calls, and
    the server's health servicer with its limit on watchers. The mock
    servicer has no limit on commands, so commands that are not stops can
    take every thread of the command pool.
    """
    linuxcnc_servicer = BridgeTestLinuxCNCServicer()
    grpc_workers = futures.ThreadPoolExecutor(
        max_workers=worker_count,
        thread_name_prefix=GRPC_BACKEND_THREAD_NAME,
    )
    command_pool = None
    interceptors = []
    if built_like_the_real_server:
        budget = worker_budget(worker_count)
        command_pool = new_command_pool(budget.command_workers)
        interceptors = [
            CommandPoolRouter(command_pool), LongLivedCallBudget(budget.long_lived_calls)
        ]
    grpc_server = grpc.server(
        grpc_workers,
        interceptors=interceptors,
        options=[("grpc.max_receive_message_length", GRPC_RECEIVE_LIMIT_BYTES)],
    )
    # Blocking Watch: grpcio-health-checking's default (non-blocking) Watch
    # sends its first answer while holding the servicer's lock, and the
    # callback that ends another Watch takes that lock in the server's only
    # event thread. Watches started and cancelled at once from several
    # threads then wedge the whole server (measured with 1.76.0: every time,
    # within 100 tries with 8 threads, no bridge involved), and the backend
    # never stops. That is not the bridge's to test here; the random test
    # below starts and cancels Health/Watch through it.
    if built_like_the_real_server:
        health_servicer = HealthServicer(max_concurrent_watchers=budget.health_watchers)
    else:
        health_servicer = health.HealthServicer(experimental_non_blocking=False)
    health_servicer.set("", health_pb2.HealthCheckResponse.SERVING)
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, grpc_server)
    linuxcnc_pb2_grpc.add_LinuxCNCServiceServicer_to_server(linuxcnc_servicer, grpc_server)
    hal_pb2_grpc.add_HalServiceServicer_to_server(mock_server.MockHalServicer(), grpc_server)
    grpc_port = grpc_server.add_insecure_port("127.0.0.1:0")
    grpc_server.start()
    try:
        yield linuxcnc_servicer, f"127.0.0.1:{grpc_port}"
    finally:
        linuxcnc_servicer.release_blocked_waits.set()
        grpc_server.stop(grace=0).wait()
        # Stopping the server leaves its worker threads running.
        grpc_workers.shutdown(wait=True)
        if command_pool is not None:
            command_pool.shutdown(wait=True)


@pytest.fixture
def grpc_backend(no_threads_left_behind):
    """A backend with more workers than these tests' bridges have calls in flight."""
    with running_grpc_backend(TEST_BRIDGE_SHORT_CALLS + 16) as backend:
        yield backend


@pytest.fixture
def real_server_bridge(no_threads_left_behind):
    """
    A backend built like the real server with its default workers, and a
    bridge with its default limits (the ones the real server gives its
    bridge) in front of it: (servicer, bridge, "127.0.0.1:<port>").
    """
    with running_grpc_backend(
        REAL_SERVER_WORKER_COUNT, built_like_the_real_server=True
    ) as (servicer, grpc_target):
        bridge = WebSocketBridge(grpc_target, "127.0.0.1", 0)
        bridge.start()
        try:
            yield servicer, bridge, grpc_target
        finally:
            # close() waits for unary calls that are still running.
            servicer.release_blocked_waits.set()
            bridge.close()


@pytest.fixture
def linuxcnc_servicer(grpc_backend):
    return grpc_backend[0]


@pytest.fixture
def start_bridge(grpc_backend):
    """Starts bridges in front of the gRPC server; all are closed afterwards."""
    started_bridges = []

    def start(**bridge_options):
        bridge_options.setdefault("max_short_calls", TEST_BRIDGE_SHORT_CALLS)
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0, **bridge_options)
        started_bridges.append(bridge)
        bridge.start()
        return bridge

    yield start
    # close() waits for unary calls that are still running.
    grpc_backend[0].release_blocked_waits.set()
    for bridge in started_bridges:
        bridge.close()


@pytest.fixture
def bridge(start_bridge):
    return start_bridge()


@pytest.fixture
def client(bridge):
    with WebSocketClient(bridge_url(bridge)) as websocket_client:
        yield websocket_client


def bridge_url(bridge):
    return f"ws://127.0.0.1:{bridge.bound_port}"


def open_raw_connection(bridge, **connect_options):
    """A bare WebSocket connection, for tests that send and read frames themselves."""
    connect_options.setdefault("subprotocols", [WEBSOCKET_SUBPROTOCOL])
    connect_options.setdefault("compression", None)
    connect_options.setdefault("max_size", DEFAULT_MAX_MESSAGE_BYTES)
    # Often not used as a context manager, which newer `websockets` want to be told.
    if "legacy" in inspect.signature(connect_websocket).parameters:
        connect_options.setdefault("legacy", True)
    return connect_websocket(bridge_url(bridge), **connect_options)


def send_start(raw_connection, call_id, method, request=None, timeout_ms=None):
    call_start = websocket_pb2.CallStart(
        method=method,
        request=request.SerializeToString() if request is not None else b"",
    )
    if timeout_ms is not None:
        call_start.timeout_ms = timeout_ms
    raw_connection.send(
        websocket_pb2.ClientFrame(call_id=call_id, start=call_start).SerializeToString()
    )


class EncodedRequest:
    """Request bytes written out by a test, where `send_start` takes a message."""

    def __init__(self, request_bytes):
        self._request_bytes = request_bytes

    def SerializeToString(self):
        return self._request_bytes


PADDING_FIELD_TAG = b"\xc2\x3e"  # field 1000, length-delimited: (1000 << 3) | 2
EMPTY_PADDING_FIELD = PADDING_FIELD_TAG + b"\x00"
LONGEST_VARINT_BYTES = 5


def encoded_varint(value):
    encoded = bytearray()
    while True:
        seven_bits = value & 0x7F
        value >>= 7
        encoded.append(seven_bits | (0x80 if value else 0))
        if not value:
            return bytes(encoded)


def padding_of(padding_size_bytes):
    """
    Unknown-field bytes exactly `padding_size_bytes` long: one field 1000 or,
    where no single field has that length, an empty one followed by another.
    """
    if padding_size_bytes == 0:
        return b""
    for length_varint_size in range(1, LONGEST_VARINT_BYTES + 1):
        payload_length = padding_size_bytes - len(PADDING_FIELD_TAG) - length_varint_size
        if payload_length < 0:
            break
        length_varint = encoded_varint(payload_length)
        if len(length_varint) == length_varint_size:
            return PADDING_FIELD_TAG + length_varint + bytes(payload_length)
    if padding_size_bytes >= 2 * len(EMPTY_PADDING_FIELD):
        # 131, 16388, 2097157, 268435462: the payload length that fits needs a longer
        # varint, and the next shorter one a shorter varint.
        return EMPTY_PADDING_FIELD + padding_of(padding_size_bytes - len(EMPTY_PADDING_FIELD))
    raise AssertionError(f"no padding is {padding_size_bytes} bytes long")


def padded_request(request_message, encoded_size_bytes):
    """
    `request_message` made exactly `encoded_size_bytes` long with a field the
    receiver does not know (number 1000, length-delimited) and ignores.
    """
    request_bytes = request_message.SerializeToString()
    return EncodedRequest(request_bytes + padding_of(encoded_size_bytes - len(request_bytes)))


def connections_of(bridge):
    """The bridge's connection objects, for tests that wait on their state."""
    with bridge._lock:
        return list(bridge._connections)


def stops_in_flight_of(bridge):
    with bridge._lock:
        return len(bridge._stops_in_flight)


def bridge_thread_names_of_connections():
    return thread_names_containing(
        ("websocket-bridge-connection", "websocket-bridge-sender", "websocket-bridge-writer")
    )


# Serials of the stop and of the other command that
# `stop_queued_behind_busy_command_threads` sends through the bridge.
QUEUED_STOP_SERIAL = 99
QUEUED_COMMAND_SERIAL = 98


@contextlib.contextmanager
def stop_queued_behind_busy_command_threads(stop_timeout_ms=None):
    """
    A backend built like the real server (8 workers: a command pool of 4
    threads), every command thread held by a command a gRPC client sent, and
    a bridge whose one connection has sent a command that is not a stop and
    then a stop (with `stop_timeout_ms`, if given): both wait in gRPC's
    queue for a command thread.
    Gives (servicer, bridge, raw_connection). The bridge's grace time for
    the unary calls of a connection that ended is 0.2 s.
    """
    worker_count = 8
    command_thread_count = worker_budget(worker_count).command_workers
    with running_grpc_backend(worker_count, built_like_the_real_server=True) as (
        servicer, grpc_target
    ):
        servicer.hold_commands.set()
        bridge = WebSocketBridge(
            grpc_target, "127.0.0.1", 0, peer_end_unary_grace_seconds=0.2
        )
        bridge.start()
        native_channel = grpc.insecure_channel(grpc_target)
        try:
            native_stub = linuxcnc_pb2_grpc.LinuxCNCServiceStub(native_channel)
            held_commands = [
                native_stub.SendCommand.future(machine_on_command(serial=serial))
                for serial in range(1, command_thread_count + 1)
            ]
            for _ in held_commands:
                assert servicer.command_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            raw_connection = open_raw_connection(bridge)
            send_start(
                raw_connection, 1, SEND_COMMAND_METHOD,
                machine_on_command(serial=QUEUED_COMMAND_SERIAL),
            )
            send_start(
                raw_connection, 2, SEND_COMMAND_METHOD, estop_command(serial=QUEUED_STOP_SERIAL),
                timeout_ms=stop_timeout_ms,
            )
            assert wait_until(lambda: stops_in_flight_of(bridge) == 1)
            # Neither has a thread: the pool's are all held.
            assert not servicer.command_received.acquire(timeout=0.3)
            try:
                yield servicer, bridge, raw_connection
            finally:
                with contextlib.suppress(Exception):
                    raw_connection.close()
        finally:
            servicer.release_blocked_waits.set()
            bridge.close()
            native_channel.close()


def no_call_is_running_on(bridge):
    # Under each connection's lock: the bridge enters a call in the table
    # after it has handed it to gRPC, in one lock hold, and the server may
    # have answered by then.
    for connection in connections_of(bridge):
        with connection._state:
            if connection._calls_by_id:
                return False
    return True


def send_cancel(raw_connection, call_id):
    raw_connection.send(
        websocket_pb2.ClientFrame(
            call_id=call_id, cancel=websocket_pb2.CallCancel()
        ).SerializeToString()
    )


def receive_frame(raw_connection):
    received = raw_connection.recv(timeout=STEP_TIMEOUT_SECONDS)
    assert isinstance(received, bytes), "the bridge must only send binary frames"
    return websocket_pb2.ServerFrame.FromString(received)


def receive_frames_until_end(raw_connection, call_id):
    """Every frame up to and including the `end` of `call_id`."""
    received_frames = []
    while True:
        server_frame = receive_frame(raw_connection)
        received_frames.append(server_frame)
        if server_frame.call_id == call_id and server_frame.WhichOneof("kind") == "end":
            return received_frames


def frame_kinds(server_frames):
    return [server_frame.WhichOneof("kind") for server_frame in server_frames]


def status_code_number(status_code):
    return status_code.value[0]


def blocking_wait_request():
    return linuxcnc_pb2.WaitCompleteRequest(serial=BLOCKING_WAIT_SERIAL)


def start_held_status_call(raw_connection, call_id, linuxcnc_servicer):
    """
    Start a short unary call (GetStatus) that stays in flight on the server
    until the blocked waits are released: the stand-in for a unary call the
    end of its connection does not cancel. (WaitComplete is no such call: it
    is cancelled with the streams.)
    """
    linuxcnc_servicer.hold_status.set()
    send_start(raw_connection, call_id, GET_STATUS_METHOD)
    assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)


def estop_command(serial=0):
    return linuxcnc_pb2.LinuxCNCCommand(
        serial=serial, state=linuxcnc_pb2.StateCommand(state=linuxcnc_pb2.STATE_ESTOP)
    )


def machine_on_command(serial=0):
    """A command that is not a stop."""
    return linuxcnc_pb2.LinuxCNCCommand(
        serial=serial, state=linuxcnc_pb2.StateCommand(state=linuxcnc_pb2.STATE_ON)
    )


def large_read_request():
    """A ReadFile whose answer is a full 1 MiB chunk."""
    return linuxcnc_pb2.ReadFileRequest(filename=mock_server.MOCK_LARGE_PROGRAM_NAME)


def wait_until(condition, timeout=STEP_TIMEOUT_SECONDS):
    """Poll `condition` until it is true; return whether it became true."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def outcome_within(seconds, function):
    """
    Run `function` in a thread. Return ("returned", value) or ("raised",
    exception); fail the test if it is still running after `seconds`.
    """
    outcome = []

    def run():
        try:
            outcome.append(("returned", function()))
        except BaseException as error:
            outcome.append(("raised", error))

    runner = threading.Thread(target=run, name="test-time-limited", daemon=True)
    runner.start()
    runner.join(seconds)
    assert outcome, f"still blocked after {seconds} s"
    return outcome[0]


def open_connection_that_never_reads(bridge):
    """
    A connection whose client stops taking data from the socket after the
    first frame, because the test never calls recv() (max_queue=1). The short
    close_timeout is for this client's own close at the end.

    Its socket has a small receive buffer of a fixed size. Left alone, Linux
    lets that buffer grow to several megabytes, and then the megabytes a test
    has the bridge send would all fit in the buffers: nothing would be left
    waiting in the bridge.
    """
    small_buffer_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        small_buffer_socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
        small_buffer_socket.connect(("127.0.0.1", bridge.bound_port))
        return open_raw_connection(
            bridge, sock=small_buffer_socket, max_queue=1, close_timeout=0.5,
            ping_interval=None,
        )
    except BaseException:
        small_buffer_socket.close()
        raise


def wait_until_everything_written_has_arrived(sending_socket):
    """
    Wait until the other side's system has acknowledged every byte written
    to `sending_socket`, so that those bytes have arrived there whatever the
    socket's owner does next. A client that drops its connection while its
    own system still holds bytes to send loses them itself: Linux discards
    them when data arrives for a socket that was shut down for reading.
    """
    if sys.platform.startswith("linux"):
        def unacknowledged_byte_count():
            return struct.unpack(
                "i", fcntl.ioctl(sending_socket.fileno(), termios.TIOCOUTQ, bytes(4))
            )[0]
    elif sys.platform == "darwin":
        socket_option_unsent_bytes = 0x1024  # SO_NWRITE
        def unacknowledged_byte_count():
            return sending_socket.getsockopt(socket.SOL_SOCKET, socket_option_unsent_bytes)
    else:
        time.sleep(0.2)
        return
    assert wait_until(lambda: unacknowledged_byte_count() == 0)


def fill_the_socket_of(raw_connection, linuxcnc_servicer, first_call_id=1):
    """
    Have the bridge answer 10 MiB to a client that does not read: more than
    the socket buffers hold, so the bridge's writes to it stop.

    Waits until the gRPC server has answered every one of the calls, which
    means the bridge went on reading the client's frames while it could not
    write to it. The calls have the ids from `first_call_id` on.
    """
    for call_id in range(first_call_id, first_call_id + SOCKET_FILLING_CALL_COUNT):
        send_start(raw_connection, call_id, READ_FILE_METHOD, large_read_request())
    for _ in range(SOCKET_FILLING_CALL_COUNT):
        assert linuxcnc_servicer.read_file_answered.acquire(timeout=STEP_TIMEOUT_SECONDS)


class HandMadeWebSocket:
    """
    A WebSocket client written out by hand, for what no well-behaved client
    does: ignoring a close frame, flooding pings, never reading.
    """

    def __init__(self, bridge, complete_handshake=True):
        self.socket = socket.create_connection(
            ("127.0.0.1", bridge.bound_port), timeout=STEP_TIMEOUT_SECONDS
        )
        self._received_bytes = b""
        if complete_handshake:
            self.socket.sendall(self.handshake_request())
            while b"\r\n\r\n" not in self._received_bytes:
                self._received_bytes += self.socket.recv(4096)
            response_head, self._received_bytes = self._received_bytes.split(b"\r\n\r\n", 1)
            assert response_head.startswith(b"HTTP/1.1 101"), response_head

    @staticmethod
    def handshake_request():
        return (
            b"GET / HTTP/1.1\r\nHost: bridge\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            b"Sec-WebSocket-Version: 13\r\n"
            b"Sec-WebSocket-Protocol: " + WEBSOCKET_SUBPROTOCOL.encode() + b"\r\n\r\n"
        )

    @staticmethod
    def encoded_frame(opcode, payload, final=True):
        """One frame, masked with the all-zero key (which changes nothing)."""
        if len(payload) < 126:
            length_bytes = bytes([0x80 | len(payload)])
        elif len(payload) < 65536:
            length_bytes = bytes([0x80 | 126]) + struct.pack("!H", len(payload))
        else:
            length_bytes = bytes([0x80 | 127]) + struct.pack("!Q", len(payload))
        first_byte = (0x80 if final else 0x00) | opcode
        return bytes([first_byte]) + length_bytes + b"\x00\x00\x00\x00" + payload

    @classmethod
    def encoded_client_frame(cls, client_frame):
        return cls.encoded_frame(0x2, client_frame.SerializeToString())

    def receive_close_code_and_reason(self):
        """Read until the bridge's close frame; return its code and reason."""
        while True:
            opcode, payload = self.receive_frame()
            if opcode == 0x8:
                return struct.unpack("!H", payload[:2])[0], payload[2:].decode()

    def send_client_frame(self, client_frame):
        self.socket.sendall(self.encoded_frame(0x2, client_frame.SerializeToString()))

    def _read_exactly(self, byte_count):
        while len(self._received_bytes) < byte_count:
            received = self.socket.recv(65536)
            assert received, "the bridge closed the TCP connection"
            self._received_bytes += received
        taken, self._received_bytes = (
            self._received_bytes[:byte_count], self._received_bytes[byte_count:]
        )
        return taken

    def receive_frame(self):
        """The next frame from the bridge: (opcode, payload)."""
        first_byte, second_byte = self._read_exactly(2)
        payload_length = second_byte & 0x7F
        if payload_length == 126:
            (payload_length,) = struct.unpack("!H", self._read_exactly(2))
        elif payload_length == 127:
            (payload_length,) = struct.unpack("!Q", self._read_exactly(8))
        return first_byte & 0x0F, self._read_exactly(payload_length)

    def close(self):
        self.socket.close()


def write_until_the_peer_takes_no_more(sending_socket, data, quiet_seconds=0.5):
    """Send `data` until it is all sent, the peer closes, or nothing is taken for a while."""
    sending_socket.setblocking(False)
    unsent_data = memoryview(data)
    give_up_at = time.monotonic() + STEP_TIMEOUT_SECONDS
    last_taken_at = time.monotonic()
    while unsent_data and time.monotonic() < give_up_at:
        try:
            unsent_data = unsent_data[sending_socket.send(unsent_data):]
            last_taken_at = time.monotonic()
        except BlockingIOError:
            if time.monotonic() - last_taken_at > quiet_seconds:
                break
            time.sleep(0.01)
        except OSError:
            break  # the peer ended the connection


def start_frame(call_id, method, request=None):
    return websocket_pb2.ClientFrame(
        call_id=call_id,
        start=websocket_pb2.CallStart(
            method=method,
            request=request.SerializeToString() if request is not None else b"",
        ),
    )


def wait_for_close_code(raw_connection):
    """Read until the server closes the connection; return the close code."""
    with pytest.raises(ConnectionClosed) as closed:
        while True:
            raw_connection.recv(timeout=STEP_TIMEOUT_SECONDS)
    return closed.value.rcvd.code


class TestPaddedRequest:
    """The test helper itself: the gap sizes are where its arithmetic would break."""

    @pytest.mark.parametrize(
        "encoded_size_bytes",
        [3, 130, 131, 132, 16387, 16388, 16389, 2097156, 2097157, 2097158],
    )
    def test_request_has_the_asked_length_and_parses(self, encoded_size_bytes):
        request_bytes = padded_request(
            linuxcnc_pb2.GetStatusRequest(), encoded_size_bytes
        ).SerializeToString()
        assert len(request_bytes) == encoded_size_bytes
        # It parses, and the padding is only an unknown field.
        assert linuxcnc_pb2.GetStatusRequest.FromString(request_bytes).ListFields() == []

    @pytest.mark.parametrize("padding_size_bytes", [131, 16388, 2097157])
    def test_a_size_no_single_field_has_starts_with_an_empty_field(self, padding_size_bytes):
        padding = padding_of(padding_size_bytes)
        assert len(padding) == padding_size_bytes
        assert padding.startswith(EMPTY_PADDING_FIELD)
        # Its neighbours are one field each.
        for neighbour_size_bytes in (padding_size_bytes - 1, padding_size_bytes + 1):
            assert not padding_of(neighbour_size_bytes).startswith(EMPTY_PADDING_FIELD)

    def test_a_padded_message_keeps_its_own_fields(self):
        request_message = linuxcnc_pb2.WaitCompleteRequest(serial=7, timeout=2.5)
        request_bytes = padded_request(request_message, 500).SerializeToString()
        assert len(request_bytes) == 500
        assert linuxcnc_pb2.WaitCompleteRequest.FromString(request_bytes).ListFields() == (
            request_message.ListFields()
        )


# =============================================================================
# Calls
# =============================================================================


class TestUnaryCalls:
    def test_unary_call_returns_the_response(self, client):
        status = LinuxCNCWebSocketStub(client).GetStatus(linuxcnc_pb2.GetStatusRequest())

        assert isinstance(status, linuxcnc_pb2.LinuxCNCStatus)
        assert status.task.task_mode == linuxcnc_pb2.MODE_MANUAL

    def test_hal_service_is_carried(self, client):
        system_status = HalWebSocketStub(client).GetSystemStatus(
            hal_pb2.GetSystemStatusRequest()
        )

        assert [pin.name for pin in system_status.pins] == [
            pin["name"] for pin in mock_server.MOCK_HAL_PINS
        ]

    def test_unary_call_is_one_message_then_end(self, bridge):
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 5, GET_STATUS_METHOD)
            received_frames = receive_frames_until_end(raw_connection, 5)

        assert frame_kinds(received_frames) == ["message", "end"]
        assert {server_frame.call_id for server_frame in received_frames} == {5}
        assert received_frames[-1].end.status_code == 0
        assert received_frames[-1].end.status_message == ""
        linuxcnc_pb2.LinuxCNCStatus.FromString(received_frames[0].message)

    def test_call_id_can_be_used_again_after_end(self, bridge):
        with open_raw_connection(bridge) as raw_connection:
            for _ in range(50):
                send_start(raw_connection, 1, GET_STATUS_METHOD)
                received_frames = receive_frames_until_end(raw_connection, 1)
                assert frame_kinds(received_frames) == ["message", "end"]
                assert received_frames[-1].end.status_code == 0

    def test_health_service_is_carried(self, client):
        health_stub = HealthWebSocketStub(client)

        health_response = health_stub.Check(health_pb2.HealthCheckRequest())
        assert health_response.status == health_pb2.HealthCheckResponse.SERVING

        with health_stub.Watch(health_pb2.HealthCheckRequest()) as health_updates:
            assert next(health_updates).status == health_pb2.HealthCheckResponse.SERVING

    def test_method_table_lists_every_rpc_with_its_kind(self):
        is_server_stream_by_method = build_method_table()

        assert is_server_stream_by_method[GET_STATUS_METHOD] is False
        assert is_server_stream_by_method[STREAM_STATUS_METHOD] is True
        assert is_server_stream_by_method[WATCH_VALUES_METHOD] is True
        assert is_server_stream_by_method["/hal.HalService/GetValue"] is False
        assert is_server_stream_by_method["/grpc.health.v1.Health/Check"] is False
        assert is_server_stream_by_method["/grpc.health.v1.Health/Watch"] is True
        # Every RPC of the three services, each with the kind its descriptor has.
        kind_by_method_in_the_descriptors = {
            f"/{service_descriptor.full_name}/{method_descriptor.name}":
                method_descriptor.server_streaming
            for service_descriptor in CARRIED_SERVICE_DESCRIPTORS
            for method_descriptor in service_descriptor.methods
        }
        assert is_server_stream_by_method == kind_by_method_in_the_descriptors
        # 21 RPCs of this project's two services, GetServerInfo among them,
        # plus the health service's: 2, or 3 with a grpcio-health-checking
        # that has Health/List.
        own_methods = [
            method_name for method_name in is_server_stream_by_method
            if not method_name.startswith("/grpc.health.v1.Health/")
        ]
        assert len(own_methods) == 21
        assert len(is_server_stream_by_method) - len(own_methods) in (2, 3)

    def test_get_server_info_is_carried_as_a_short_call(self, bridge, client):
        get_server_info_method = "/linuxcnc.LinuxCNCService/GetServerInfo"
        assert bridge.is_server_stream_by_method[get_server_info_method] is False
        assert bridge.max_request_bytes(get_server_info_method) == MAX_REQUEST_BYTES

        server_info = LinuxCNCWebSocketStub(client).GetServerInfo(
            linuxcnc_pb2.GetServerInfoRequest(), timeout=STEP_TIMEOUT_SECONDS
        )
        assert isinstance(server_info, linuxcnc_pb2.ServerInfo)
        # Counted among the short calls while it ran, and not any more.
        with bridge._lock:
            assert bridge._short_call_count == 0
            assert bridge._long_running_call_count == 0

    def test_client_stubs_have_every_rpc_with_its_kind(self, client):
        stubs = (
            LinuxCNCWebSocketStub(client), HalWebSocketStub(client), HealthWebSocketStub(client)
        )
        for stub, service_descriptor in zip(stubs, CARRIED_SERVICE_DESCRIPTORS):
            for method_descriptor in service_descriptor.methods:
                stub_method = getattr(stub, method_descriptor.name)
                if not method_descriptor.server_streaming:
                    continue
                # A stream method returns at once with a stream, which this
                # then ends: cancelled, or refused by the mock for its
                # empty request.
                request_type = websocket_client.message_factory.GetMessageClass(
                    method_descriptor.input_type
                )
                with stub_method(request_type()) as stream:
                    assert isinstance(stream, WebSocketStream), method_descriptor.name
                with pytest.raises(WebSocketRpcError):
                    for _ in stream:
                        pass

        # And a unary method returns the response message itself.
        assert isinstance(
            stubs[1].GetSystemStatus(hal_pb2.GetSystemStatusRequest()), hal_pb2.HalSystemStatus
        )
        assert isinstance(
            stubs[2].Check(health_pb2.HealthCheckRequest()), health_pb2.HealthCheckResponse
        )

    def test_unknown_method_is_unimplemented(self, bridge):
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 9, "/linuxcnc.LinuxCNCService/NoSuchMethod")
            received_frames = receive_frames_until_end(raw_connection, 9)

        assert frame_kinds(received_frames) == ["end"]
        assert received_frames[0].end.status_code == status_code_number(
            grpc.StatusCode.UNIMPLEMENTED
        )
        assert "NoSuchMethod" in received_frames[0].end.status_message

    def test_unknown_method_with_a_long_name_is_answered_with_the_start_of_it(self, bridge):
        """The name comes from the client and can be as long as a frame."""
        long_method_name = "/linuxcnc.LinuxCNCService/" + "N" * 100_000
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 9, long_method_name)
            received_frames = receive_frames_until_end(raw_connection, 9)

        assert websocket_bridge.MAX_UNKNOWN_METHOD_NAME_CHARACTERS == 200
        assert received_frames[0].end.status_code == status_code_number(
            grpc.StatusCode.UNIMPLEMENTED
        )
        assert received_frames[0].end.status_message == (
            "Unknown method: " + long_method_name[:200] + "..."
        )

    def test_unknown_method_name_of_200_characters_is_answered_whole(self, bridge):
        method_name_at_the_limit = "/" + "N" * 199
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 9, method_name_at_the_limit)
            received_frames = receive_frames_until_end(raw_connection, 9)

        assert received_frames[0].end.status_message == (
            "Unknown method: " + method_name_at_the_limit
        )

    def test_timeout_ms_is_the_deadline_of_a_unary_call(self, client, linuxcnc_servicer):
        with pytest.raises(WebSocketRpcError) as error:
            LinuxCNCWebSocketStub(client).WaitComplete(blocking_wait_request(), timeout=0.2)

        assert error.value.code is grpc.StatusCode.DEADLINE_EXCEEDED
        assert linuxcnc_servicer.blocked_wait_cancelled.wait(STEP_TIMEOUT_SECONDS)

    def test_cancel_frame_cancels_a_unary_call(self, bridge, linuxcnc_servicer):
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 3, WAIT_COMPLETE_METHOD, blocking_wait_request())
            assert linuxcnc_servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_cancel(raw_connection, 3)
            received_frames = receive_frames_until_end(raw_connection, 3)

        assert frame_kinds(received_frames) == ["end"]
        assert received_frames[0].end.status_code == status_code_number(
            grpc.StatusCode.CANCELLED
        )
        assert linuxcnc_servicer.blocked_wait_cancelled.wait(STEP_TIMEOUT_SECONDS)

    def test_cancel_for_an_unknown_call_is_ignored(self, bridge):
        with open_raw_connection(bridge) as raw_connection:
            send_cancel(raw_connection, 77)
            send_start(raw_connection, 78, GET_STATUS_METHOD)
            received_frames = receive_frames_until_end(raw_connection, 78)

        assert frame_kinds(received_frames) == ["message", "end"]


class TestStreams:
    def test_stream_delivers_messages(self, client):
        stub = LinuxCNCWebSocketStub(client)
        with stub.StreamStatus(linuxcnc_pb2.StreamStatusRequest(interval_ms=10)) as stream:
            received_statuses = [next(stream) for _ in range(3)]

        assert all(
            isinstance(status, linuxcnc_pb2.LinuxCNCStatus) for status in received_statuses
        )

    def test_stream_frames_are_headers_messages_and_one_end(self, bridge):
        with open_raw_connection(bridge) as raw_connection:
            send_start(
                raw_connection,
                4,
                STREAM_STATUS_METHOD,
                linuxcnc_pb2.StreamStatusRequest(interval_ms=10),
            )
            first_frames = [receive_frame(raw_connection) for _ in range(3)]
            send_cancel(raw_connection, 4)
            remaining_frames = receive_frames_until_end(raw_connection, 4)

            # Nothing follows `end`: the next frame belongs to the next call.
            send_start(raw_connection, 6, GET_STATUS_METHOD)
            frames_of_next_call = receive_frames_until_end(raw_connection, 6)

        all_stream_frames = first_frames + remaining_frames
        kinds_received = frame_kinds(all_stream_frames)
        assert kinds_received[0] == "headers"
        assert kinds_received[-1] == "end"
        assert set(kinds_received[1:-1]) == {"message"}
        assert all_stream_frames[-1].end.status_code == status_code_number(
            grpc.StatusCode.CANCELLED
        )
        assert {server_frame.call_id for server_frame in frames_of_next_call} == {6}

    def test_headers_arrive_before_any_message(self, bridge):
        """StreamErrors with replay sends its headers at once and then a message."""
        with open_raw_connection(bridge) as raw_connection:
            send_start(
                raw_connection,
                8,
                STREAM_ERRORS_METHOD,
                linuxcnc_pb2.StreamErrorsRequest(replay_buffered=True),
            )
            first_two_frames = [receive_frame(raw_connection) for _ in range(2)]

        assert frame_kinds(first_two_frames) == ["headers", "message"]
        replayed_error = linuxcnc_pb2.ErrorMessage.FromString(first_two_frames[1].message)
        assert replayed_error.message == mock_server.MOCK_BUFFERED_ERROR_TEXT

    def test_wait_for_headers_is_true_once_the_subscription_is_live(
        self, client, linuxcnc_servicer
    ):
        """StreamErrors without replay sends its headers at once and then nothing."""
        stub = LinuxCNCWebSocketStub(client)
        with stub.StreamErrors(linuxcnc_pb2.StreamErrorsRequest()) as stream:
            assert stream.wait_for_headers(STEP_TIMEOUT_SECONDS) is True
        assert linuxcnc_servicer.error_stream_ended.wait(STEP_TIMEOUT_SECONDS)

    def test_cancel_ends_the_stream_with_cancelled(self, client, linuxcnc_servicer):
        stub = LinuxCNCWebSocketStub(client)
        stream = stub.StreamErrors(linuxcnc_pb2.StreamErrorsRequest())
        assert stream.wait_for_headers(STEP_TIMEOUT_SECONDS)

        stream.cancel()
        with pytest.raises(WebSocketRpcError) as error:
            next(stream)

        assert error.value.code is grpc.StatusCode.CANCELLED
        assert linuxcnc_servicer.error_stream_ended.wait(STEP_TIMEOUT_SECONDS)
        # The stream has ended: iterating again stops, cancelling again does nothing.
        assert list(stream) == []
        stream.cancel()

    def test_error_code_and_details_pass_through(self, client):
        stream = HalWebSocketStub(client).WatchValues(
            hal_pb2.WatchRequest(names=["no.such.pin"])
        )

        with pytest.raises(WebSocketRpcError) as error:
            next(stream)

        assert error.value.code is grpc.StatusCode.INVALID_ARGUMENT
        assert error.value.details == (
            "Cannot watch 'no.such.pin': no pin, signal or parameter has that name"
        )

    def test_stream_that_fails_at_once_sends_only_end(self, bridge):
        with open_raw_connection(bridge) as raw_connection:
            send_start(
                raw_connection,
                2,
                WATCH_VALUES_METHOD,
                hal_pb2.WatchRequest(names=["no.such.pin"]),
            )
            received_frames = receive_frames_until_end(raw_connection, 2)

        assert frame_kinds(received_frames) == ["end"]
        assert received_frames[0].end.status_code == status_code_number(
            grpc.StatusCode.INVALID_ARGUMENT
        )

    def test_timeout_ms_is_the_deadline_of_a_stream(self, client):
        stub = LinuxCNCWebSocketStub(client)
        stream = stub.StreamStatus(
            linuxcnc_pb2.StreamStatusRequest(interval_ms=10), timeout=0.3
        )

        with pytest.raises(WebSocketRpcError) as error:
            for _ in stream:
                pass

        assert error.value.code is grpc.StatusCode.DEADLINE_EXCEEDED


# =============================================================================
# The server's linuxcnc-grpc-reason trailing metadata (CallEnd.reason)
# =============================================================================


class TestReasonMetadata:
    @pytest.fixture
    def disconnected_servicer(self, linuxcnc_servicer):
        """The mock answers as a server still waiting for LinuxCNC (`--disconnected`)."""
        linuxcnc_servicer._linuxcnc_connected = False
        return linuxcnc_servicer

    def test_unary_call_carries_the_reason(self, client, disconnected_servicer):
        with pytest.raises(WebSocketRpcError) as error:
            LinuxCNCWebSocketStub(client).GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=5)

        assert error.value.code is grpc.StatusCode.UNAVAILABLE
        assert error.value.details == mock_server.MOCK_LINUXCNC_UNAVAILABLE_MESSAGE
        assert error.value.reason == mock_server.MOCK_REASON_NOT_CONNECTED == "not-connected"

    def test_stream_carries_the_reason(self, client, disconnected_servicer):
        stream = LinuxCNCWebSocketStub(client).StreamStatus(
            linuxcnc_pb2.StreamStatusRequest(interval_ms=10), timeout=5
        )

        with pytest.raises(WebSocketRpcError) as error:
            next(stream)

        assert error.value.code is grpc.StatusCode.UNAVAILABLE
        assert error.value.reason == "not-connected"

    def test_reason_is_in_the_end_frame(self, bridge, disconnected_servicer):
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 3, GET_STATUS_METHOD, linuxcnc_pb2.GetStatusRequest())
            received_frames = receive_frames_until_end(raw_connection, 3)

        assert frame_kinds(received_frames) == ["end"]
        assert received_frames[0].end.status_code == status_code_number(
            grpc.StatusCode.UNAVAILABLE
        )
        assert received_frames[0].end.reason == "not-connected"

    def test_errors_without_the_metadata_have_no_reason(self, client):
        with pytest.raises(WebSocketRpcError) as server_error:
            next(HalWebSocketStub(client).WatchValues(hal_pb2.WatchRequest(names=["no.such.pin"])))
        with pytest.raises(WebSocketRpcError) as bridge_refusal:
            client.call_unary(
                "/linuxcnc.LinuxCNCService/NoSuchMethod",
                linuxcnc_pb2.GetStatusRequest(),
                linuxcnc_pb2.LinuxCNCStatus,
                timeout=5,
            )

        assert server_error.value.code is grpc.StatusCode.INVALID_ARGUMENT
        assert server_error.value.reason == ""
        assert bridge_refusal.value.code is grpc.StatusCode.UNIMPLEMENTED
        assert bridge_refusal.value.reason == ""

    def test_a_failure_to_read_the_metadata_gives_no_reason(self):
        class CallWhoseMetadataCannotBeRead:
            def trailing_metadata(self):
                raise RuntimeError("no metadata")

        class CallWithOtherMetadata:
            def trailing_metadata(self):
                return (("other-key", "x"), (websocket_bridge.REASON_METADATA_KEY + "-bin", b"y"))

        class CallWithTheReason:
            def trailing_metadata(self):
                return (("other-key", "x"), (websocket_bridge.REASON_METADATA_KEY, "linuxcnc-gone"))

        def reason_of(grpc_call):
            return websocket_bridge._reason_of_finished_call(
                types.SimpleNamespace(grpc_call=grpc_call, method_name="/test/Method"),
                grpc.StatusCode.UNAVAILABLE,
            )

        assert reason_of(CallWhoseMetadataCannotBeRead()) == ""
        assert reason_of(CallWithOtherMetadata()) == ""
        assert reason_of(CallWithTheReason()) == "linuxcnc-gone"

    def test_only_the_statuses_the_server_sets_it_with_carry_the_reason(self):
        # A call the bridge cancels just as the server's refusal completes
        # can end CANCELLED with the server's trailers recorded, so the
        # metadata is read only for the statuses the server sets it with.
        class FinishedCall:
            def __init__(self, status_code):
                self.status_code = status_code

            def code(self):
                return self.status_code

            def details(self):
                return "details"

            def trailing_metadata(self):
                return ((websocket_bridge.REASON_METADATA_KEY, "the-reason"),)

            def __iter__(self):
                # A stream that sent no message before it ended.
                return iter(())

            def initial_metadata(self):
                return ()

            def done(self):
                return True

        finished_calls = []

        class RecordingConnection:
            def _finish_call(self, call, status_code, status_message,
                             response_bytes=None, reason=""):
                finished_calls.append((status_code, reason))

        connection_class = None
        for candidate in vars(websocket_bridge).values():
            if isinstance(candidate, type) and "_unary_call_done" in vars(candidate):
                connection_class = candidate
        assert connection_class is not None
        assert websocket_bridge.STATUSES_THAT_CARRY_A_REASON == {
            grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.FAILED_PRECONDITION,
        }
        reason_by_status = {}
        stream_reason_by_status = {}
        for status_code in grpc.StatusCode:
            if status_code is grpc.StatusCode.OK:
                continue
            grpc_call = FinishedCall(status_code)
            bridged_call = types.SimpleNamespace(
                grpc_call=grpc_call, method_name="/test/Method", call_id=1
            )
            finished_calls.clear()
            connection_class._unary_call_done(RecordingConnection(), bridged_call, grpc_call)
            ((finished_status, reason),) = finished_calls
            assert finished_status is status_code
            reason_by_status[status_code] = reason
            # A stream that failed before its headers reads the reason the
            # same way.
            stream_status, _, stream_reason = connection_class._forward_stream_messages(
                RecordingConnection(), bridged_call
            )
            assert stream_status is status_code
            stream_reason_by_status[status_code] = stream_reason
        expected_reason_by_status = {
            status_code: (
                "the-reason"
                if status_code in (
                    grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.FAILED_PRECONDITION
                ) else ""
            )
            for status_code in grpc.StatusCode
            if status_code is not grpc.StatusCode.OK
        }
        assert reason_by_status == expected_reason_by_status
        assert stream_reason_by_status == expected_reason_by_status
        assert reason_by_status[grpc.StatusCode.CANCELLED] == ""
        assert reason_by_status[grpc.StatusCode.DEADLINE_EXCEEDED] == ""

    def test_failed_precondition_carries_the_reason(self, bridge, linuxcnc_servicer):
        """
        GetMachineConfig while the INI has not been read (the machine was in
        cycle at the connect): FAILED_PRECONDITION with the reason
        "ini-not-read-in-cycle", as the server sets it.
        """
        linuxcnc_servicer.machine_config_refusal_reason = "ini-not-read-in-cycle"
        with open_raw_connection(bridge) as raw_connection:
            send_start(
                raw_connection, 3, GET_MACHINE_CONFIG_METHOD,
                linuxcnc_pb2.GetMachineConfigRequest(),
            )
            received_frames = receive_frames_until_end(raw_connection, 3)

        assert frame_kinds(received_frames) == ["end"]
        assert received_frames[0].end.status_code == status_code_number(
            grpc.StatusCode.FAILED_PRECONDITION
        )
        assert received_frames[0].end.status_message == "INI not read in cycle"
        assert received_frames[0].end.reason == "ini-not-read-in-cycle"

    def test_failed_precondition_without_the_metadata_has_no_reason(
        self, bridge, linuxcnc_servicer
    ):
        """As StreamErrors answers when the server does not read the error channel."""
        linuxcnc_servicer.machine_config_refusal_reason = ""
        with open_raw_connection(bridge) as raw_connection:
            send_start(
                raw_connection, 3, GET_MACHINE_CONFIG_METHOD,
                linuxcnc_pb2.GetMachineConfigRequest(),
            )
            received_frames = receive_frames_until_end(raw_connection, 3)

        assert received_frames[0].end.status_code == status_code_number(
            grpc.StatusCode.FAILED_PRECONDITION
        )
        assert received_frames[0].end.reason == ""

    def test_metadata_key_matches_the_services(self, mock_hal_module, mock_linuxcnc_module):
        import importlib
        from unittest.mock import patch

        assert websocket_bridge.REASON_METADATA_KEY == mock_server.MOCK_REASON_METADATA_KEY
        with patch.dict(sys.modules, {"hal": mock_hal_module, "linuxcnc": mock_linuxcnc_module}):
            sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)
            try:
                linuxcnc_service = importlib.import_module("linuxcnc_grpc.linuxcnc_service")
                assert websocket_bridge.REASON_METADATA_KEY == linuxcnc_service.REASON_METADATA_KEY
            finally:
                sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)


# =============================================================================
# Several calls on one connection
# =============================================================================


class TestConcurrentCalls:
    def test_unary_call_is_answered_while_a_stream_and_a_wait_run(
        self, client, linuxcnc_servicer
    ):
        """A stop must get through: no call waits behind another on the socket."""
        stub = LinuxCNCWebSocketStub(client)
        wait_outcome = []
        waiting_thread = threading.Thread(
            target=lambda: wait_outcome.append(stub.WaitComplete(blocking_wait_request())),
            name="test-blocked-wait",
        )
        with stub.StreamStatus(linuxcnc_pb2.StreamStatusRequest(interval_ms=10)) as stream:
            next(stream)
            waiting_thread.start()
            try:
                assert linuxcnc_servicer.blocked_wait_started.acquire(
                    timeout=STEP_TIMEOUT_SECONDS
                )

                command_response = stub.SendCommand(
                    linuxcnc_pb2.LinuxCNCCommand(
                        state=linuxcnc_pb2.StateCommand(state=linuxcnc_pb2.STATE_ESTOP)
                    ),
                    timeout=STEP_TIMEOUT_SECONDS,
                )

                assert command_response.status == linuxcnc_pb2.RCS_DONE
                assert wait_outcome == [], "the wait must still be blocked"
                next(stream)
            finally:
                linuxcnc_servicer.release_blocked_waits.set()
                waiting_thread.join(STEP_TIMEOUT_SECONDS)
        assert len(wait_outcome) == 1

    def test_call_id_of_a_running_call_closes_the_connection(self, bridge, linuxcnc_servicer):
        """
        Answering on the id would give the client two `end` frames for one id
        and no way to tell which call each belongs to.
        """
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 7, STREAM_ERRORS_METHOD)
            assert receive_frame(raw_connection).WhichOneof("kind") == "headers"

            send_start(raw_connection, 7, SEND_COMMAND_METHOD, estop_command(serial=5))

            with pytest.raises(ConnectionClosed) as closed:
                while True:
                    # Nothing more for id 7 except, at most, the first call's end.
                    server_frame = receive_frame(raw_connection)
                    assert server_frame.WhichOneof("kind") == "end"
            assert closed.value.rcvd.code == 1008
            assert "call_id 7" in closed.value.rcvd.reason

        # The second start was not run, and the first call, a stream, was cancelled.
        assert linuxcnc_servicer.error_stream_ended.wait(STEP_TIMEOUT_SECONDS)
        assert linuxcnc_servicer.received_command_serials == []

    def test_stream_limit(self, bridge):
        with open_raw_connection(bridge) as raw_connection:
            for call_id in range(1, MAX_LONG_RUNNING_CALLS_PER_CONNECTION + 1):
                send_start(raw_connection, call_id, STREAM_ERRORS_METHOD)
                assert receive_frame(raw_connection).WhichOneof("kind") == "headers"

            one_too_many = MAX_LONG_RUNNING_CALLS_PER_CONNECTION + 1
            send_start(raw_connection, one_too_many, STREAM_ERRORS_METHOD)
            refusal = receive_frame(raw_connection)
            assert refusal.call_id == one_too_many
            assert refusal.end.status_code == status_code_number(
                grpc.StatusCode.RESOURCE_EXHAUSTED
            )
            assert refusal.end.status_message == (
                "Too many streams and WaitComplete calls on this connection (the limit is 4)"
            )

            # A WaitComplete counts with the streams.
            send_start(raw_connection, 200, WAIT_COMPLETE_METHOD, blocking_wait_request())
            wait_refusal = receive_frame(raw_connection)
            assert wait_refusal.call_id == 200
            assert wait_refusal.end.status_message == refusal.end.status_message

            # A short unary call does not, and still runs.
            send_start(raw_connection, 100, GET_STATUS_METHOD)
            assert frame_kinds(receive_frames_until_end(raw_connection, 100)) == [
                "message",
                "end",
            ]

            # Ending one stream makes room for another.
            send_cancel(raw_connection, 1)
            assert receive_frame(raw_connection).WhichOneof("kind") == "end"
            send_start(raw_connection, one_too_many, STREAM_ERRORS_METHOD)
            assert receive_frame(raw_connection).WhichOneof("kind") == "headers"

    def test_one_connection_cannot_take_every_long_running_place_with_waits(
        self, real_server_bridge
    ):
        """
        WaitComplete can run as long as a stream. Without a count per
        connection, 13 of them on one page took every place the bridge has,
        and every other page's streams were refused.
        """
        servicer, bridge, _ = real_server_bridge
        resource_exhausted = status_code_number(grpc.StatusCode.RESOURCE_EXHAUSTED)
        with open_raw_connection(bridge) as greedy_connection, \
                open_raw_connection(bridge) as other_connection:
            for call_id in range(1, DEFAULT_LONG_RUNNING_LIMIT + 1):
                send_start(
                    greedy_connection, call_id, WAIT_COMPLETE_METHOD, blocking_wait_request()
                )
            refusals = [
                receive_frame(greedy_connection)
                for _ in range(DEFAULT_LONG_RUNNING_LIMIT - MAX_LONG_RUNNING_CALLS_PER_CONNECTION)
            ]
            assert all(refusal.end.status_code == resource_exhausted for refusal in refusals)
            assert {refusal.end.status_message for refusal in refusals} == {
                "Too many streams and WaitComplete calls on this connection (the limit is 4)"
            }
            assert sorted(refusal.call_id for refusal in refusals) == list(
                range(MAX_LONG_RUNNING_CALLS_PER_CONNECTION + 1, DEFAULT_LONG_RUNNING_LIMIT + 1)
            )
            for _ in range(MAX_LONG_RUNNING_CALLS_PER_CONNECTION):
                assert servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)
            # No more than one connection's share reached the server.
            assert not servicer.blocked_wait_started.acquire(timeout=0.2)

            # Another page still gets its streams and its wait.
            send_start(other_connection, 1, STREAM_ERRORS_METHOD)
            assert receive_frame(other_connection).WhichOneof("kind") == "headers"
            send_start(other_connection, 2, WAIT_COMPLETE_METHOD, blocking_wait_request())
            assert servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)

            # A wait that ends makes room for another on its connection.
            send_cancel(greedy_connection, 1)
            cancelled_wait = receive_frame(greedy_connection)
            assert cancelled_wait.call_id == 1
            assert cancelled_wait.end.status_code == status_code_number(
                grpc.StatusCode.CANCELLED
            )
            # Its place on the connection was given back before its `end`
            # was queued.
            send_start(greedy_connection, 50, WAIT_COMPLETE_METHOD, blocking_wait_request())
            assert servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)

    def test_send_command_does_not_wait_behind_short_calls(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=3)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as first_connection, \
                open_raw_connection(bridge) as second_connection:
            send_start(first_connection, 1, GET_STATUS_METHOD)
            send_start(first_connection, 2, GET_STATUS_METHOD)
            send_start(second_connection, 1, GET_STATUS_METHOD)
            for _ in range(3):
                assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)

            # One more, on either connection, waits in the bridge.
            send_start(second_connection, 2, GET_STATUS_METHOD)
            assert not linuxcnc_servicer.status_received.acquire(timeout=0.2)

            # A command is not counted and does not wait: it goes through,
            # several at once too.
            for call_id in range(200, 210):
                send_start(second_connection, call_id, SEND_COMMAND_METHOD, estop_command())
            answered_command_ids = set()
            while len(answered_command_ids) < 10:
                server_frame = receive_frame(second_connection)
                assert server_frame.call_id >= 200
                if server_frame.WhichOneof("kind") == "end":
                    assert server_frame.end.status_code == 0
                    answered_command_ids.add(server_frame.call_id)
            assert answered_command_ids == set(range(200, 210))

            # Each of the other calls still gets its message and one end.
            linuxcnc_servicer.release_blocked_waits.set()
            for raw_connection in (first_connection, second_connection):
                kinds_by_call_id = {1: [], 2: []}
                for _ in range(4):
                    server_frame = receive_frame(raw_connection)
                    kinds_by_call_id[server_frame.call_id].append(
                        server_frame.WhichOneof("kind")
                    )
                assert kinds_by_call_id == {1: ["message", "end"], 2: ["message", "end"]}


    def test_stream_that_gets_no_thread_ends_and_frees_its_place(self, bridge, monkeypatch):
        def no_thread_to_be_had(*submit_arguments, **submit_options):
            raise RuntimeError("can't start new thread")

        started_grpc_calls = []
        real_start_grpc_call = bridge.start_grpc_call

        def recording_start_grpc_call(*call_arguments, **call_options):
            grpc_call = real_start_grpc_call(*call_arguments, **call_options)
            started_grpc_calls.append(grpc_call)
            return grpc_call

        with open_raw_connection(bridge) as raw_connection:
            with monkeypatch.context() as patched:
                patched.setattr(bridge, "start_grpc_call", recording_start_grpc_call)
                patched.setattr(bridge.stream_threads, "submit", no_thread_to_be_had)
                send_start(raw_connection, 1, STREAM_ERRORS_METHOD)
                only_frame = receive_frame(raw_connection)
            assert only_frame.call_id == 1
            assert only_frame.end.status_code == status_code_number(grpc.StatusCode.INTERNAL)
            assert "can't start new thread" in only_frame.end.status_message
            # The call the bridge had already opened on the server does not
            # run on. Its own gRPC call, not the servicer's handler: the
            # cancel can come before the server ever calls the handler.
            # (Here, in the connection: its end would cancel the call anyway.)
            [grpc_call_without_a_thread] = started_grpc_calls
            assert wait_until(grpc_call_without_a_thread.done, PROMPT_SECONDS)
            assert grpc_call_without_a_thread.code() is grpc.StatusCode.CANCELLED

            # Neither the id nor a place among the streams is still taken.
            for call_id in range(1, MAX_LONG_RUNNING_CALLS_PER_CONNECTION + 1):
                send_start(raw_connection, call_id, STREAM_ERRORS_METHOD)
                assert receive_frame(raw_connection).WhichOneof("kind") == "headers"

    def test_stream_whose_thread_did_not_start_is_not_forwarded_by_a_later_thread(
        self, bridge, monkeypatch
    ):
        """
        `ThreadPoolExecutor.submit()` queues the work before it starts a
        thread. When the thread does not start, the work stays queued, and
        the next thread the pool starts runs it, long after its call ended
        and while a newer call may have its id.
        """
        real_thread_start = threading.Thread.start

        def start_any_thread_but_a_stream_thread(thread):
            if thread.name.startswith("websocket-bridge-stream"):
                raise RuntimeError("can't start new thread")
            real_thread_start(thread)

        with open_raw_connection(bridge) as raw_connection:
            with monkeypatch.context() as patched:
                patched.setattr(threading.Thread, "start", start_any_thread_but_a_stream_thread)
                send_start(raw_connection, 1, STREAM_ERRORS_METHOD)
                only_frame = receive_frame(raw_connection)
            assert only_frame.end.status_code == status_code_number(grpc.StatusCode.INTERNAL)

            # The pool's first thread takes the stale work before this call's.
            send_start(raw_connection, 1, STREAM_ERRORS_METHOD)
            assert receive_frame(raw_connection).WhichOneof("kind") == "headers"
            with pytest.raises(TimeoutError):
                raw_connection.recv(timeout=0.5)
            (connection,) = connections_of(bridge)
            with connection._state:
                assert list(connection._calls_by_id) == [1]
                assert connection._long_running_call_count == 1
            with bridge._lock:
                assert bridge._long_running_call_count == 1

            send_cancel(raw_connection, 1)
            final_frames = receive_frames_until_end(raw_connection, 1)
            assert frame_kinds(final_frames) == ["end"]
            assert final_frames[0].end.status_code == status_code_number(grpc.StatusCode.CANCELLED)
            assert wait_until(lambda: no_call_is_running_on(bridge))
            with bridge._lock:
                assert bridge._long_running_call_count == 0

    def test_a_connection_has_four_bridge_threads_however_many_calls_it_makes(
        self, bridge, linuxcnc_servicer
    ):
        """No thread per call, and no thread pool per connection."""
        def bridge_thread_counts():
            return collections.Counter(
                name.rstrip("_0123456789")
                for name in bridge_thread_names()
                if name.startswith("websocket-bridge")
            )

        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            receive_frames_until_end(raw_connection, 1)
            threads_of_an_idle_connection = {
                "websocket-bridge": 1,
                "websocket-bridge-dispatcher": 1,
                "websocket-bridge-connection": 1,
                "websocket-bridge-sender": 1,
                "websocket-bridge-writer": 1,
            }
            assert bridge_thread_counts() == threads_of_an_idle_connection

            linuxcnc_servicer.hold_commands.set()
            for call_id in range(100, 120):
                send_start(raw_connection, call_id, SEND_COMMAND_METHOD, estop_command())
            for _ in range(20):
                assert linuxcnc_servicer.command_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, STREAM_ERRORS_METHOD)
            assert receive_frame(raw_connection).WhichOneof("kind") == "headers"

            # 20 commands in flight and a stream: one thread more, the stream's.
            assert bridge_thread_counts() == {
                **threads_of_an_idle_connection, "websocket-bridge-stream": 1,
            }
            linuxcnc_servicer.release_blocked_waits.set()

    def test_calls_from_several_threads_share_one_connection(self, client):
        """Each caller gets the answer to its own request, not to another's."""
        stub = LinuxCNCWebSocketStub(client)
        request_serials = list(range(1000, 1064))
        with futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="test-caller") as callers:
            response_serials = list(
                callers.map(
                    lambda serial: stub.SendCommand(estop_command(serial=serial)).serial,
                    request_serials,
                )
            )

        assert response_serials == request_serials


# =============================================================================
# The connection going away
# =============================================================================


def answers_by_call_id(raw_connection, expected_call_count):
    """The frames of `expected_call_count` calls, up to the last one's `end`: {call id: frames}."""
    frames_by_call_id = {}
    ended_call_count = 0
    while ended_call_count < expected_call_count:
        server_frame = receive_frame(raw_connection)
        frames_by_call_id.setdefault(server_frame.call_id, []).append(server_frame)
        if server_frame.WhichOneof("kind") == "end":
            ended_call_count += 1
    return frames_by_call_id


def waiting_call_count_of(bridge):
    with bridge._lock:
        return sum(
            len(waiting_calls) for waiting_calls in bridge._waiting_calls_by_connection.values()
        )


class TestShortCallsWait:
    """A short call that finds every place taken waits in the bridge."""

    def test_eight_calls_at_once_on_one_connection_are_all_answered(
        self, real_server_bridge
    ):
        """A page that asks eight things when it loads gets eight answers."""
        servicer, bridge, _ = real_server_bridge
        servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            for call_id in range(1, 9):
                send_start(raw_connection, call_id, GET_STATUS_METHOD)
            # Three are in flight, as many as the bridge has places; five wait.
            for _ in range(bridge.max_short_calls):
                assert servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            assert not servicer.status_received.acquire(timeout=0.2)
            assert waiting_call_count_of(bridge) == 8 - bridge.max_short_calls

            servicer.release_blocked_waits.set()
            frames_by_call_id = answers_by_call_id(raw_connection, 8)

        assert sorted(frames_by_call_id) == list(range(1, 9))
        for server_frames in frames_by_call_id.values():
            assert frame_kinds(server_frames) == ["message", "end"]
            assert server_frames[-1].end.status_code == 0

    def test_eight_calls_at_once_on_each_of_two_connections_are_all_answered(
        self, real_server_bridge
    ):
        servicer, bridge, _ = real_server_bridge
        servicer.hold_status.set()
        with open_raw_connection(bridge) as first_connection, \
                open_raw_connection(bridge) as second_connection:
            for call_id in range(1, 9):
                send_start(first_connection, call_id, GET_STATUS_METHOD)
                send_start(second_connection, call_id, GET_STATUS_METHOD)
            for _ in range(bridge.max_short_calls):
                assert servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            assert not servicer.status_received.acquire(timeout=0.2)

            servicer.release_blocked_waits.set()
            for raw_connection in (first_connection, second_connection):
                frames_by_call_id = answers_by_call_id(raw_connection, 8)
                assert sorted(frames_by_call_id) == list(range(1, 9))
                for server_frames in frames_by_call_id.values():
                    assert frame_kinds(server_frames) == ["message", "end"]
                    assert server_frames[-1].end.status_code == 0
        assert waiting_call_count_of(bridge) == 0

    def test_connections_take_turns_and_each_keeps_its_order(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as busy_connection, \
                open_raw_connection(bridge) as other_connection:
            send_start(busy_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            for call_id in (2, 3, 4):
                send_start(busy_connection, call_id, GET_STATUS_METHOD)
            assert wait_until(lambda: waiting_call_count_of(bridge) == 3)
            send_start(other_connection, 1, LIST_FILES_METHOD, linuxcnc_pb2.ListFilesRequest())
            assert wait_until(lambda: waiting_call_count_of(bridge) == 4)

            linuxcnc_servicer.release_blocked_waits.set()
            assert sorted(answers_by_call_id(busy_connection, 4)) == [1, 2, 3, 4]
            assert sorted(answers_by_call_id(other_connection, 1)) == [1]

        # The other connection's call did not wait behind all of the busy
        # connection's: it came second among the waiting ones.
        assert linuxcnc_servicer.short_calls_received == [
            "status", "status", "list", "status", "status"
        ]

    def test_call_that_arrives_while_others_wait_does_not_go_ahead_of_them(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD)
            send_start(raw_connection, 3, LIST_FILES_METHOD, linuxcnc_pb2.ListFilesRequest())
            assert wait_until(lambda: waiting_call_count_of(bridge) == 2)
            linuxcnc_servicer.release_blocked_waits.set()
            answers_by_call_id(raw_connection, 3)

        assert linuxcnc_servicer.short_calls_received == ["status", "status", "list"]

    def test_call_handed_on_the_moment_it_began_to_wait_is_answered_once(
        self, start_bridge, linuxcnc_servicer
    ):
        """
        A place becomes free just as a call is put among the waiting ones:
        the dispatcher hands it on before the thread that read its `start`
        has gone on. That thread must leave the call to the dispatcher.
        """
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        calls_that_began_to_wait = []
        real_add_waiting_call = bridge.add_waiting_call

        def add_waiting_call_and_record(call):
            real_add_waiting_call(call)
            calls_that_began_to_wait.append(call)

        bridge.add_waiting_call = add_waiting_call_and_record

        class LockThatLetsTheDispatcherInFirst:
            """
            The connection's lock. When the reading thread releases it after
            putting a call among the waiting ones, the place in use is freed
            and the thread goes on only once the dispatcher has handed the
            call on.
            """

            def __init__(self, connection_lock):
                self._connection_lock = connection_lock

            def __getattr__(self, attribute_name):
                return getattr(self._connection_lock, attribute_name)

            def __enter__(self):
                return self._connection_lock.__enter__()

            def __exit__(self, *exception_details):
                self._connection_lock.__exit__(*exception_details)
                if calls_that_began_to_wait and (
                    threading.current_thread().name == "websocket-bridge-connection"
                ):
                    waiting_call = calls_that_began_to_wait.pop()
                    linuxcnc_servicer.release_blocked_waits.set()
                    assert wait_until(lambda: waiting_call.grpc_call is not None)

        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            (connection,) = connections_of(bridge)
            connection._state = LockThatLetsTheDispatcherInFirst(connection._state)

            send_start(raw_connection, 2, GET_STATUS_METHOD)
            frames_by_call_id = answers_by_call_id(raw_connection, 2)
            # Nothing follows: no second answer for the call that waited.
            with pytest.raises(TimeoutError):
                raw_connection.recv(timeout=0.3)

        assert frame_kinds(frames_by_call_id[1]) == ["message", "end"]
        assert frame_kinds(frames_by_call_id[2]) == ["message", "end"]
        assert wait_until(lambda: not connections_of(bridge))
        with bridge._lock:
            assert bridge._short_call_count == 0

    def test_deadline_that_passes_while_waiting_ends_the_call_unforwarded(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            waiting_call_sent_at = time.monotonic()
            send_start(raw_connection, 2, GET_STATUS_METHOD, timeout_ms=200)

            deadline_end = receive_frame(raw_connection)
            seconds_until_the_end = time.monotonic() - waiting_call_sent_at
            assert deadline_end.call_id == 2
            assert deadline_end.end.status_code == status_code_number(
                grpc.StatusCode.DEADLINE_EXCEEDED
            )
            assert "waited" in deadline_end.end.status_message
            assert 0.19 <= seconds_until_the_end < PROMPT_SECONDS
            assert waiting_call_count_of(bridge) == 0

            # Its id is free again, and the call is never handed on.
            send_start(raw_connection, 2, LIST_FILES_METHOD, linuxcnc_pb2.ListFilesRequest())
            linuxcnc_servicer.release_blocked_waits.set()
            answers_by_call_id(raw_connection, 2)

        assert linuxcnc_servicer.short_calls_received == ["status", "list"]

    def test_deadline_of_a_call_that_waited_counts_from_when_it_arrived(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD, timeout_ms=5000)
            assert wait_until(lambda: waiting_call_count_of(bridge) == 1)
            time.sleep(0.5)
            linuxcnc_servicer.release_blocked_waits.set()
            frames_by_call_id = answers_by_call_id(raw_connection, 2)

        assert frames_by_call_id[2][-1].end.status_code == 0
        seconds_left_without_waiting, seconds_left_after_waiting = (
            linuxcnc_servicer.status_seconds_remaining
        )
        assert seconds_left_without_waiting > SECONDS_REMAINING_WITHOUT_A_DEADLINE
        assert 3.0 < seconds_left_after_waiting <= 4.5

    def test_cancel_frame_ends_a_waiting_call_unforwarded(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD)
            send_cancel(raw_connection, 2)

            cancelled_end = receive_frame(raw_connection)
            assert cancelled_end.call_id == 2
            assert cancelled_end.end.status_code == status_code_number(
                grpc.StatusCode.CANCELLED
            )
            assert waiting_call_count_of(bridge) == 0

            send_start(raw_connection, 2, LIST_FILES_METHOD, linuxcnc_pb2.ListFilesRequest())
            linuxcnc_servicer.release_blocked_waits.set()
            answers_by_call_id(raw_connection, 2)

        assert linuxcnc_servicer.short_calls_received == ["status", "list"]

    def test_call_id_of_a_waiting_call_is_taken(self, start_bridge, linuxcnc_servicer):
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD)
            assert wait_until(lambda: waiting_call_count_of(bridge) == 1)
            send_start(raw_connection, 2, GET_STATUS_METHOD)
            assert wait_for_close_code(raw_connection) == CloseCode.POLICY_VIOLATION

    def test_one_more_than_the_waiting_calls_a_connection_may_have_is_refused(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection, \
                open_raw_connection(bridge) as other_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            for call_id in range(2, 2 + MAX_WAITING_CALLS_PER_CONNECTION):
                send_start(raw_connection, call_id, GET_STATUS_METHOD)
            assert wait_until(
                lambda: waiting_call_count_of(bridge) == MAX_WAITING_CALLS_PER_CONNECTION
            )

            one_too_many = 2 + MAX_WAITING_CALLS_PER_CONNECTION
            refused_call_sent_at = time.monotonic()
            send_start(raw_connection, one_too_many, GET_STATUS_METHOD)
            refusal = receive_frame(raw_connection)
            assert refusal.call_id == one_too_many
            assert refusal.end.status_code == status_code_number(
                grpc.StatusCode.RESOURCE_EXHAUSTED
            )
            assert "waiting" in refusal.end.status_message
            assert f"the limit is {MAX_WAITING_CALLS_PER_CONNECTION}" in refusal.end.status_message
            assert time.monotonic() - refused_call_sent_at >= 0.9 * REFUSAL_DELAY_SECONDS

            # The limit is the connection's own: another one's call waits.
            send_start(other_connection, 1, GET_STATUS_METHOD)
            assert wait_until(
                lambda: waiting_call_count_of(bridge) == MAX_WAITING_CALLS_PER_CONNECTION + 1
            )

            # Everything that waited is answered.
            linuxcnc_servicer.release_blocked_waits.set()
            frames_by_call_id = answers_by_call_id(
                raw_connection, 1 + MAX_WAITING_CALLS_PER_CONNECTION
            )
            assert sorted(frames_by_call_id) == list(range(1, one_too_many))
            assert all(
                server_frames[-1].end.status_code == 0
                for server_frames in frames_by_call_id.values()
            )
            assert answers_by_call_id(other_connection, 1)[1][-1].end.status_code == 0

    def test_waiting_requests_of_a_connection_are_bounded_in_bytes(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=1)
        bridge.max_waiting_request_bytes = 3000
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            # One request may wait whatever its size; the next ones only
            # while all of them fit.
            send_start(
                raw_connection, 2, GET_STATUS_METHOD,
                padded_request(linuxcnc_pb2.GetStatusRequest(), 4000),
            )
            send_start(raw_connection, 3, GET_STATUS_METHOD)
            refusal = receive_frame(raw_connection)
            assert refusal.call_id == 3
            assert refusal.end.status_code == status_code_number(
                grpc.StatusCode.RESOURCE_EXHAUSTED
            )
            assert "3000 bytes" in refusal.end.status_message
            assert waiting_call_count_of(bridge) == 1

            linuxcnc_servicer.release_blocked_waits.set()
            assert sorted(answers_by_call_id(raw_connection, 2)) == [1, 2]
        assert connections_of(bridge) == [] or all(
            connection._waiting_request_bytes == 0 for connection in connections_of(bridge)
        )

    def test_request_size_limit_applies_when_the_call_arrives(
        self, start_bridge, linuxcnc_servicer
    ):
        # Built before call 1 is held: nothing slow sits between the hold and call 2.
        request_over_the_limit = padded_request(
            linuxcnc_pb2.GetStatusRequest(), MAX_REQUEST_BYTES + 1
        )
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD, request_over_the_limit)
            refusal = receive_frame(raw_connection)
            assert refusal.call_id == 2
            assert refusal.end.status_code == status_code_number(
                grpc.StatusCode.RESOURCE_EXHAUSTED
            )
            assert "larger than" in refusal.end.status_message
            assert waiting_call_count_of(bridge) == 0

    def test_calls_waiting_when_the_connection_ends_are_still_handed_on(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD)
            send_start(raw_connection, 3, GET_STATUS_METHOD)
            assert wait_until(lambda: waiting_call_count_of(bridge) == 2)
        # The client has left. A `start` after that is not acted on, but what
        # arrived before is carried out as places become free.
        assert wait_until(lambda: all(c._ended for c in connections_of(bridge)))
        linuxcnc_servicer.release_blocked_waits.set()
        for _ in range(2):
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
        assert wait_until(lambda: not connections_of(bridge))
        assert waiting_call_count_of(bridge) == 0

    def test_calls_still_waiting_when_the_time_after_the_end_is_over_are_dropped(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=1, peer_end_unary_grace_seconds=0.3)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD)
            send_start(raw_connection, 3, GET_STATUS_METHOD)
            assert wait_until(lambda: waiting_call_count_of(bridge) == 2)

        # The connection is over once its time for unary calls has passed.
        assert wait_until(lambda: not connections_of(bridge))
        assert waiting_call_count_of(bridge) == 0
        linuxcnc_servicer.release_blocked_waits.set()
        assert not linuxcnc_servicer.status_received.acquire(timeout=0.3)
        with bridge._lock:
            assert bridge._short_call_count == 0

    def test_close_of_the_bridge_hands_on_what_waits_before_it_returns(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD)
            assert wait_until(lambda: waiting_call_count_of(bridge) == 1)
            closing = threading.Thread(target=bridge.close, name="test-bridge-closer")
            closing.start()
            try:
                assert wait_for_close_code(raw_connection) == CloseCode.GOING_AWAY
                linuxcnc_servicer.release_blocked_waits.set()
                assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            finally:
                closing.join(STEP_TIMEOUT_SECONDS)
            assert not closing.is_alive()

    def test_streams_and_wait_complete_over_the_limit_are_still_refused(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_long_running_calls=1)
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, WAIT_COMPLETE_METHOD, blocking_wait_request())
            assert linuxcnc_servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, WAIT_COMPLETE_METHOD, blocking_wait_request())
            refusal = receive_frame(raw_connection)
            assert refusal.call_id == 2
            assert refusal.end.status_code == status_code_number(
                grpc.StatusCode.RESOURCE_EXHAUSTED
            )
            assert waiting_call_count_of(bridge) == 0

    def test_connection_that_keeps_its_64_calls_waiting_does_not_hold_up_another(
        self, start_bridge, linuxcnc_servicer
    ):
        """
        One connection keeps the most calls it may have waiting, and replaces
        each that ends with a new one. Another connection's call, which began
        to wait after all of them, is still the second to be handed on.
        """
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as busy_connection, \
                open_raw_connection(bridge) as other_connection:
            send_start(busy_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            for call_id in range(2, 2 + MAX_WAITING_CALLS_PER_CONNECTION):
                send_start(busy_connection, call_id, GET_STATUS_METHOD)
            assert wait_until(
                lambda: waiting_call_count_of(bridge) == MAX_WAITING_CALLS_PER_CONNECTION
            )
            send_start(other_connection, 1, LIST_FILES_METHOD, linuxcnc_pb2.ListFilesRequest())
            assert wait_until(
                lambda: waiting_call_count_of(bridge) == MAX_WAITING_CALLS_PER_CONNECTION + 1
            )

            # The busy connection gives up waiting calls and starts new ones,
            # so it has its 64 waiting again and again.
            next_call_id = 2 + MAX_WAITING_CALLS_PER_CONNECTION
            for cancelled_call_id in range(2, 12):
                send_cancel(busy_connection, cancelled_call_id)
                cancelled_end = receive_frame(busy_connection)
                assert cancelled_end.call_id == cancelled_call_id
                assert cancelled_end.end.status_code == status_code_number(
                    grpc.StatusCode.CANCELLED
                )
                send_start(busy_connection, next_call_id, GET_STATUS_METHOD)
                next_call_id += 1
            assert wait_until(
                lambda: waiting_call_count_of(bridge) == MAX_WAITING_CALLS_PER_CONNECTION + 1
            )

            linuxcnc_servicer.release_blocked_waits.set()
            # (The mock has no ListFiles: it answers UNIMPLEMENTED.)
            assert list(answers_by_call_id(other_connection, 1)) == [1]
            answers_by_call_id(busy_connection, 1 + MAX_WAITING_CALLS_PER_CONNECTION)

        # The call in flight, one waiting call of the busy connection, then
        # the other connection's: the two connections took turns.
        assert linuxcnc_servicer.short_calls_received[:3] == ["status", "status", "list"]
        assert linuxcnc_servicer.short_calls_received.count("list") == 1

    def test_call_whose_deadline_passes_as_its_turn_comes_is_not_forwarded(
        self, start_bridge, linuxcnc_servicer
    ):
        """
        The dispatcher has taken a place for a waiting call, and the call's
        deadline passes before the call is handed on: it ends with
        DEADLINE_EXCEEDED, unforwarded, and the place is given back.
        """
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD)
            assert wait_until(lambda: waiting_call_count_of(bridge) == 1)
            (connection,) = connections_of(bridge)

            # What the dispatcher does when a place is free. The place in use
            # stays taken, so the dispatcher itself does not get to the call.
            with bridge._lock:
                waiting_call = bridge._next_waiting_call_locked()
                bridge._short_call_count += 1
            waiting_call.deadline = time.monotonic() - 1.0
            place_was_used = connection.hand_on_waiting_call(waiting_call)
            with bridge._lock:
                if not place_was_used:
                    bridge._short_call_count -= 1
            assert not place_was_used

            deadline_end = receive_frame(raw_connection)
            assert deadline_end.call_id == 2
            assert deadline_end.end.status_code == status_code_number(
                grpc.StatusCode.DEADLINE_EXCEEDED
            )
            assert "it was not carried out" in deadline_end.end.status_message
            # The id is free again.
            send_start(raw_connection, 2, LIST_FILES_METHOD, linuxcnc_pb2.ListFilesRequest())
            linuxcnc_servicer.release_blocked_waits.set()
            answers_by_call_id(raw_connection, 2)

        assert linuxcnc_servicer.short_calls_received == ["status", "list"]
        assert wait_until(lambda: not connections_of(bridge))
        with bridge._lock:
            assert bridge._short_call_count == 0

    def test_call_the_dispatcher_holds_when_the_connection_is_over_is_dropped_once(
        self, start_bridge, linuxcnc_servicer
    ):
        """
        The dispatcher has taken a waiting call off the queue when the
        connection's time for its unary calls runs out, and the connection
        drops the call first. The dispatcher must then neither forward it
        nor keep its place.
        """
        bridge = start_bridge(max_short_calls=1, peer_end_unary_grace_seconds=0.3)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD)
            assert wait_until(lambda: waiting_call_count_of(bridge) == 1)
            (connection,) = connections_of(bridge)
            real_hand_on_waiting_call = connection.hand_on_waiting_call
            dispatcher_holds_the_call = threading.Event()
            hand_on_outcomes = []

            def hand_on_once_the_connection_is_over(call):
                dispatcher_holds_the_call.set()
                assert connection.finished.wait(STEP_TIMEOUT_SECONDS)
                hand_on_outcomes.append(real_hand_on_waiting_call(call))
                return hand_on_outcomes[-1]

            connection.hand_on_waiting_call = hand_on_once_the_connection_is_over
            # Call 1 ends, and the dispatcher takes call 2 for its place.
            linuxcnc_servicer.release_blocked_waits.set()
            assert dispatcher_holds_the_call.wait(STEP_TIMEOUT_SECONDS)
            assert waiting_call_count_of(bridge) == 0

        assert wait_until(lambda: not connections_of(bridge))
        assert wait_until(lambda: hand_on_outcomes == [False])
        assert wait_until(lambda: bridge._short_call_count == 0)
        time.sleep(0.2)
        assert linuxcnc_servicer.short_calls_received == ["status"]

    def test_call_handed_on_after_the_time_after_the_end_is_not_forwarded(
        self, start_bridge, linuxcnc_servicer
    ):
        """
        The connection's time for its unary calls is over, and its thread has
        not yet dropped the calls still waiting when the dispatcher takes one
        for a place. The dispatcher must drop it too, unforwarded, and give
        its place back.
        """
        bridge = start_bridge(max_short_calls=1, peer_end_unary_grace_seconds=0.3)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD)
            assert wait_until(lambda: waiting_call_count_of(bridge) == 1)
            (connection,) = connections_of(bridge)
            real_let_unary_calls_finish = connection._let_unary_calls_finish
            time_after_the_end_is_over = threading.Event()
            connection_may_clean_up = threading.Event()

            def hold_the_clean_up():
                real_let_unary_calls_finish()
                time_after_the_end_is_over.set()
                assert connection_may_clean_up.wait(STEP_TIMEOUT_SECONDS)

            connection._let_unary_calls_finish = hold_the_clean_up
        try:
            assert time_after_the_end_is_over.wait(STEP_TIMEOUT_SECONDS)
            # What the dispatcher does when a place is free. Call 1 keeps its
            # place, so the dispatcher itself does not get to call 2.
            with bridge._lock:
                waiting_call = bridge._next_waiting_call_locked()
                bridge._short_call_count += 1
            place_was_used = connection.hand_on_waiting_call(waiting_call)
            with bridge._lock:
                if not place_was_used:
                    bridge._short_call_count -= 1
            assert not place_was_used
            with connection._state:
                assert 2 not in connection._calls_by_id
        finally:
            connection_may_clean_up.set()
        linuxcnc_servicer.release_blocked_waits.set()
        assert wait_until(lambda: not connections_of(bridge))
        assert wait_until(lambda: bridge._short_call_count == 0)
        assert linuxcnc_servicer.short_calls_received == ["status"]

    def test_failure_with_one_expired_call_does_not_keep_the_others_waiting(
        self, start_bridge, linuxcnc_servicer
    ):
        bridge = start_bridge(max_short_calls=1)
        linuxcnc_servicer.hold_status.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert linuxcnc_servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 2, GET_STATUS_METHOD)
            send_start(raw_connection, 3, GET_STATUS_METHOD, timeout_ms=150)
            send_start(raw_connection, 4, GET_STATUS_METHOD, timeout_ms=150)
            assert wait_until(lambda: waiting_call_count_of(bridge) == 3)
            (connection,) = connections_of(bridge)

            # The dispatcher is held while handing on call 2, so that the
            # deadlines of 3 and 4 have both passed when it next looks.
            real_hand_on_waiting_call = connection.hand_on_waiting_call
            dispatcher_may_go_on = threading.Event()
            dispatcher_holds_a_call = threading.Event()

            def hand_on_when_let_go(call):
                dispatcher_holds_a_call.set()
                assert dispatcher_may_go_on.wait(STEP_TIMEOUT_SECONDS)
                return real_hand_on_waiting_call(call)

            real_end_at_deadline = connection.end_waiting_call_at_its_deadline
            calls_ended_at_their_deadline = []

            def fail_for_the_first_call(call):
                calls_ended_at_their_deadline.append(call.call_id)
                if len(calls_ended_at_their_deadline) == 1:
                    raise RuntimeError("failure made by the test")
                real_end_at_deadline(call)

            connection.hand_on_waiting_call = hand_on_when_let_go
            connection.end_waiting_call_at_its_deadline = fail_for_the_first_call
            linuxcnc_servicer.release_blocked_waits.set()
            assert dispatcher_holds_a_call.wait(STEP_TIMEOUT_SECONDS)
            time.sleep(0.4)
            dispatcher_may_go_on.set()

            # Call 3, whose ending failed, ends all the same when its turn
            # for a place comes (its deadline has passed by then).
            frames_by_call_id = answers_by_call_id(raw_connection, 4)
            # Without the fix the failure would skip call 4 here as well.
            assert calls_ended_at_their_deadline == [3, 4]
            for expired_call_id in (3, 4):
                assert frame_kinds(frames_by_call_id[expired_call_id]) == ["end"]
                assert frames_by_call_id[expired_call_id][0].end.status_code == (
                    status_code_number(grpc.StatusCode.DEADLINE_EXCEEDED)
                )
            assert frames_by_call_id[2][-1].end.status_code == 0

        assert linuxcnc_servicer.short_calls_received == ["status", "status"]

    def test_deadlines_of_calls_handed_on_do_not_pile_up_while_a_place_is_always_free(self):
        """
        Under steady load the dispatcher never sleeps: each call it hands on
        ends at once and another one is waiting already. The deadlines of
        the calls it handed on must not stay in its heap.
        """
        bridge = WebSocketBridge("127.0.0.1:1", "127.0.0.1", 0, max_short_calls=1)
        hand_on_count = 2000
        heap_sizes_seen = []
        calls_handed_on = []
        all_handed_on = threading.Event()

        class ConnectionStandIn:
            def hand_on_waiting_call(self, call):
                call.is_waiting = False
                heap_sizes_seen.append(len(bridge._waiting_call_deadlines))
                calls_handed_on.append(call)
                if len(calls_handed_on) + 1 < hand_on_count:
                    add_a_waiting_call()
                # The call is over at once: its place is free again.
                bridge.release_call_slot(False, False, grpc.StatusCode.OK)
                if len(calls_handed_on) == hand_on_count:
                    all_handed_on.set()
                return True

        connection_stand_in = ConnectionStandIn()
        call_ids = itertools.count(1)

        def add_a_waiting_call():
            call = websocket_bridge._BridgedCall(
                connection_stand_in, next(call_ids), GET_STATUS_METHOD, False
            )
            call.is_waiting = True
            call.deadline = time.monotonic() + 3600.0
            bridge.add_waiting_call(call)

        add_a_waiting_call()
        add_a_waiting_call()
        dispatcher_thread = threading.Thread(
            target=bridge._dispatch_waiting_calls, name="websocket-bridge-dispatcher", daemon=True
        )
        bridge._dispatcher_thread = dispatcher_thread
        dispatcher_thread.start()
        try:
            assert all_handed_on.wait(STEP_TIMEOUT_SECONDS)
        finally:
            with bridge._lock:
                bridge._dispatcher_stopped = True
                bridge._dispatcher_wake.notify_all()
            dispatcher_thread.join(STEP_TIMEOUT_SECONDS)
        assert not dispatcher_thread.is_alive()
        # Two calls wait at any time: the heap is pruned once it holds more
        # than 2 * 2 + 64 entries. Without pruning it would hold them all.
        assert max(heap_sizes_seen) <= 2 * 2 + 64 + 1


class TestTimeoutOfZero:
    """`timeout_ms = 0` is a deadline that has passed, not "no deadline"."""

    @pytest.mark.parametrize(
        "method, request_message",
        [
            (GET_STATUS_METHOD, linuxcnc_pb2.GetStatusRequest()),
            (SEND_COMMAND_METHOD, machine_on_command(serial=7)),
            (STREAM_STATUS_METHOD, linuxcnc_pb2.StreamStatusRequest(interval_ms=20)),
        ],
    )
    def test_explicit_zero_ends_the_call_without_forwarding_it(
        self, bridge, linuxcnc_servicer, method, request_message
    ):
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 5, method, request_message, timeout_ms=0)
            received_frames = receive_frames_until_end(raw_connection, 5)
            assert frame_kinds(received_frames) == ["end"]
            assert received_frames[0].end.status_code == status_code_number(
                grpc.StatusCode.DEADLINE_EXCEEDED
            )
            assert "timeout_ms is 0" in received_frames[0].end.status_message

            # The id is free again, and a call without the field has no deadline.
            send_start(raw_connection, 5, GET_STATUS_METHOD)
            assert frame_kinds(receive_frames_until_end(raw_connection, 5)) == [
                "message", "end"
            ]

        assert linuxcnc_servicer.received_command_serials == []
        assert linuxcnc_servicer.status_streams_started == 0
        assert linuxcnc_servicer.short_calls_received == ["status"]
        (seconds_remaining,) = linuxcnc_servicer.status_seconds_remaining
        assert seconds_remaining > SECONDS_REMAINING_WITHOUT_A_DEADLINE

    def test_a_stop_with_zero_is_forwarded_without_a_deadline(self, bridge, linuxcnc_servicer):
        """
        The bridge does not apply `timeout_ms` to a stop, 0 included: a
        computed budget that reached 0 in a cleanup path must not drop the
        jog stop it was sending.
        """
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 5, SEND_COMMAND_METHOD, estop_command(serial=7), timeout_ms=0)
            received_frames = receive_frames_until_end(raw_connection, 5)
        assert frame_kinds(received_frames) == ["message", "end"]
        assert received_frames[-1].end.status_code == status_code_number(grpc.StatusCode.OK)
        assert linuxcnc_pb2.CommandResponse.FromString(received_frames[0].message).serial == 7
        assert linuxcnc_servicer.received_command_serials == [7]
        (seconds_remaining,) = linuxcnc_servicer.command_seconds_remaining
        assert seconds_remaining > SECONDS_REMAINING_WITHOUT_A_DEADLINE

    def test_zero_on_an_id_that_is_in_use_is_still_a_protocol_violation(
        self, bridge, linuxcnc_servicer
    ):
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 3, WAIT_COMPLETE_METHOD, blocking_wait_request())
            assert linuxcnc_servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)
            send_start(raw_connection, 3, GET_STATUS_METHOD, timeout_ms=0)
            assert wait_for_close_code(raw_connection) == CloseCode.POLICY_VIOLATION


class ClockAheadOfTime:
    """
    `time` for the bridge module, with a `monotonic()` a test can move
    forward, and stop (`frozen_at`) so that only the test moves it.
    """

    def __init__(self):
        self.seconds_ahead = 0.0
        self.frozen_at = None

    def monotonic(self):
        base = time.monotonic() if self.frozen_at is None else self.frozen_at
        return base + self.seconds_ahead

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def bridge_clock(monkeypatch):
    clock = ClockAheadOfTime()
    monkeypatch.setattr(websocket_bridge, "time", clock)
    return clock


def move_clock_on_while_admitting(bridge, clock, seconds):
    """Every call the bridge admits spends `seconds` in admission, by its clock."""
    real_take_call_slot = bridge.take_call_slot

    def take_call_slot_slowly(is_command, is_long_running):
        slot_was_taken = real_take_call_slot(is_command, is_long_running)
        clock.seconds_ahead += seconds
        return slot_was_taken

    bridge.take_call_slot = take_call_slot_slowly


class TestDeadlineCountsFromArrival:
    """A call's deadline counts from its `start` frame, however it is handed on."""

    @pytest.mark.parametrize(
        "method, request_message",
        [
            (GET_STATUS_METHOD, linuxcnc_pb2.GetStatusRequest()),
            (SEND_COMMAND_METHOD, machine_on_command(serial=7)),
            (WAIT_COMPLETE_METHOD, blocking_wait_request()),
        ],
    )
    def test_call_whose_deadline_passes_in_admission_is_not_forwarded(
        self, bridge, linuxcnc_servicer, bridge_clock, method, request_message
    ):
        move_clock_on_while_admitting(bridge, bridge_clock, 1.0)
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 5, method, request_message, timeout_ms=10)
            received_frames = receive_frames_until_end(raw_connection, 5)
            assert frame_kinds(received_frames) == ["end"]
            assert received_frames[0].end.status_code == status_code_number(
                grpc.StatusCode.DEADLINE_EXCEEDED
            )
            assert "not carried out" in received_frames[0].end.status_message

            # The id and the place are free again.
            send_start(raw_connection, 5, GET_STATUS_METHOD)
            assert frame_kinds(receive_frames_until_end(raw_connection, 5)) == [
                "message", "end"
            ]

        assert linuxcnc_servicer.received_command_serials == []
        assert not linuxcnc_servicer.blocked_wait_started.acquire(timeout=0)
        assert linuxcnc_servicer.short_calls_received == ["status"]
        with bridge._lock:
            assert bridge._short_call_count == 0
            assert bridge._long_running_call_count == 0

    def test_stop_whose_deadline_passes_in_admission_is_forwarded_without_one(
        self, bridge, linuxcnc_servicer, bridge_clock
    ):
        """A stop has no deadline in the bridge, so a late hand-over refuses nothing."""
        move_clock_on_while_admitting(bridge, bridge_clock, 1.0)
        timeouts_handed_to_grpc = []
        real_start_grpc_call = bridge.start_grpc_call

        def record_the_timeout(method_name, is_stream, request_bytes, timeout_seconds):
            timeouts_handed_to_grpc.append(timeout_seconds)
            return real_start_grpc_call(method_name, is_stream, request_bytes, timeout_seconds)

        bridge.start_grpc_call = record_the_timeout
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 5, SEND_COMMAND_METHOD, estop_command(serial=7), timeout_ms=1)
            received_frames = receive_frames_until_end(raw_connection, 5)
        assert frame_kinds(received_frames) == ["message", "end"]
        assert received_frames[-1].end.status_code == status_code_number(grpc.StatusCode.OK)
        assert timeouts_handed_to_grpc == [None]
        assert linuxcnc_servicer.received_command_serials == [7]
        (seconds_remaining,) = linuxcnc_servicer.command_seconds_remaining
        assert seconds_remaining > SECONDS_REMAINING_WITHOUT_A_DEADLINE

    def test_stop_whose_timeout_passes_while_it_waits_for_a_command_thread_is_carried_out(
        self, no_threads_left_behind
    ):
        """
        With every command thread of the server busy, a stop of 50 ms waits
        in gRPC's queue for 0.5 s. With a deadline gRPC would drop it there;
        it is carried out, and its `end` is the server's answer.
        """
        with stop_queued_behind_busy_command_threads(stop_timeout_ms=50) as (
            servicer, bridge, raw_connection
        ):
            time.sleep(0.5)
            assert QUEUED_STOP_SERIAL not in servicer.received_command_serials
            servicer.release_blocked_waits.set()
            frames_by_call_id = answers_by_call_id(raw_connection, 2)
            stop_frames = frames_by_call_id[2]
            assert frame_kinds(stop_frames) == ["message", "end"]
            assert stop_frames[-1].end.status_code == status_code_number(grpc.StatusCode.OK)
            assert linuxcnc_pb2.CommandResponse.FromString(
                stop_frames[0].message
            ).serial == QUEUED_STOP_SERIAL
            assert QUEUED_STOP_SERIAL in servicer.received_command_serials
            assert wait_until(lambda: stops_in_flight_of(bridge) == 0)

    def test_call_handed_on_at_once_gets_only_what_is_left_of_its_deadline(
        self, bridge, linuxcnc_servicer, bridge_clock, monkeypatch
    ):
        """
        Time spent decoding the frame and in admission counts. The clock
        moves only when the test moves it: 1.0 s while the frame is decoded,
        1.5 s in admission, so a call of 5 s is handed on with exactly 2.5 s.
        """
        real_websocket_pb2 = websocket_bridge.websocket_pb2

        class FramesDecodedSlowly:
            def ClientFrame(self):
                bridge_clock.seconds_ahead += 1.0
                return real_websocket_pb2.ClientFrame()

            def __getattr__(self, name):
                return getattr(real_websocket_pb2, name)

        monkeypatch.setattr(websocket_bridge, "websocket_pb2", FramesDecodedSlowly())
        move_clock_on_while_admitting(bridge, bridge_clock, 1.5)
        timeouts_handed_to_grpc = []
        real_start_grpc_call = bridge.start_grpc_call

        def record_the_timeout(method_name, is_stream, request_bytes, timeout_seconds):
            timeouts_handed_to_grpc.append(timeout_seconds)
            return real_start_grpc_call(method_name, is_stream, request_bytes, timeout_seconds)

        bridge.start_grpc_call = record_the_timeout
        with open_raw_connection(bridge) as raw_connection:
            bridge_clock.frozen_at = time.monotonic()
            try:
                send_start(raw_connection, 1, GET_STATUS_METHOD, timeout_ms=5000)
                send_start(raw_connection, 2, GET_STATUS_METHOD)
                answers = answers_by_call_id(raw_connection, 2)
            finally:
                bridge_clock.frozen_at = None
        assert [frames[-1].end.status_code for frames in answers.values()] == [0, 0]
        # Without the field there is still no deadline.
        assert timeouts_handed_to_grpc == [pytest.approx(2.5, abs=1e-6), None]


class TestConnectionEnd:
    def test_closing_the_socket_cancels_its_calls(self, bridge, linuxcnc_servicer):
        websocket_client = WebSocketClient(bridge_url(bridge))
        stub = LinuxCNCWebSocketStub(websocket_client)
        stream = stub.StreamErrors(linuxcnc_pb2.StreamErrorsRequest())
        assert stream.wait_for_headers(STEP_TIMEOUT_SECONDS)
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, WAIT_COMPLETE_METHOD, blocking_wait_request())
            assert linuxcnc_servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)

        websocket_client.close()

        assert linuxcnc_servicer.error_stream_ended.wait(STEP_TIMEOUT_SECONDS)
        assert linuxcnc_servicer.blocked_wait_cancelled.wait(STEP_TIMEOUT_SECONDS)

    def test_calls_end_unavailable_when_the_connection_closes(self, bridge):
        websocket_client = WebSocketClient(bridge_url(bridge))
        stub = LinuxCNCWebSocketStub(websocket_client)
        stream = stub.StreamErrors(linuxcnc_pb2.StreamErrorsRequest())
        assert stream.wait_for_headers(STEP_TIMEOUT_SECONDS)

        websocket_client.close()

        with pytest.raises(WebSocketRpcError) as stream_error:
            next(stream)
        assert stream_error.value.code is grpc.StatusCode.UNAVAILABLE
        with pytest.raises(WebSocketRpcError) as call_error:
            stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert call_error.value.code is grpc.StatusCode.UNAVAILABLE

    def test_text_frame_closes_the_connection(self, bridge):
        with open_raw_connection(bridge) as raw_connection:
            raw_connection.send("this is text")

            assert wait_for_close_code(raw_connection) == 1003

    @pytest.mark.parametrize(
        "unreadable_frame",
        [
            pytest.param(b"\xff\xff\xff", id="not-protobuf"),
            pytest.param(b"", id="neither-start-nor-cancel"),
            pytest.param(
                websocket_pb2.ClientFrame(call_id=3).SerializeToString(), id="call-id-only"
            ),
        ],
    )
    def test_frame_that_is_not_a_client_frame_closes_the_connection(
        self, bridge, unreadable_frame
    ):
        with open_raw_connection(bridge) as raw_connection:
            raw_connection.send(unreadable_frame)

            assert wait_for_close_code(raw_connection) == 1007

    def test_bad_frame_ends_the_streams_and_lets_unary_calls_finish(
        self, bridge, linuxcnc_servicer
    ):
        """A connection the bridge ends is ended like any other."""
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, STREAM_ERRORS_METHOD)
            assert receive_frame(raw_connection).WhichOneof("kind") == "headers"
            send_start(raw_connection, 2, WAIT_COMPLETE_METHOD, blocking_wait_request())
            assert linuxcnc_servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)
            start_held_status_call(raw_connection, 3, linuxcnc_servicer)
            raw_connection.send("this is text")

            assert wait_for_close_code(raw_connection) == 1003
        # The stream and the WaitComplete end with the connection.
        assert linuxcnc_servicer.error_stream_ended.wait(PROMPT_SECONDS)
        assert linuxcnc_servicer.blocked_wait_cancelled.wait(PROMPT_SECONDS)
        # The short unary call was handed on before the bad frame: it runs on.
        assert not linuxcnc_servicer.held_status_cancelled.wait(0.5)

    def test_stop_followed_at_once_by_a_bad_frame_is_carried_out(
        self, bridge, linuxcnc_servicer
    ):
        """The stop was received first, so it is handed on, every time."""
        trial_count = 30
        for serial in range(1, trial_count + 1):
            with open_raw_connection(bridge) as raw_connection:
                send_start(raw_connection, 2, SEND_COMMAND_METHOD, estop_command(serial=serial))
                raw_connection.send("this is text")
                assert wait_for_close_code(raw_connection) == 1003

        assert wait_until(
            lambda: len(linuxcnc_servicer.received_command_serials) == trial_count
        ), sorted(linuxcnc_servicer.received_command_serials)
        assert sorted(linuxcnc_servicer.received_command_serials) == list(
            range(1, trial_count + 1)
        )

    @pytest.mark.parametrize(
        "bad_frame",
        [
            pytest.param(HandMadeWebSocket.encoded_frame(0x1, b"text"), id="text-frame"),
            pytest.param(HandMadeWebSocket.encoded_frame(0x2, b"\xff\xff\xff"), id="not-protobuf"),
            # Refused by the WebSocket library itself, before the bridge sees it.
            pytest.param(HandMadeWebSocket.encoded_frame(0x3, b""), id="reserved-opcode"),
        ],
    )
    def test_start_before_a_bad_frame_runs_and_start_after_it_does_not(
        self, bridge, linuxcnc_servicer, bad_frame
    ):
        """All three frames arrive in one write, so the bridge has read all of them at once."""
        hand_made_client = HandMadeWebSocket(bridge)
        try:
            hand_made_client.socket.sendall(
                HandMadeWebSocket.encoded_client_frame(
                    start_frame(1, SEND_COMMAND_METHOD, estop_command(serial=1))
                )
                + bad_frame
                + HandMadeWebSocket.encoded_client_frame(
                    start_frame(2, SEND_COMMAND_METHOD, estop_command(serial=2))
                )
            )

            assert linuxcnc_servicer.command_received.acquire(timeout=PROMPT_SECONDS)
            assert not linuxcnc_servicer.command_received.acquire(timeout=0.5)
            assert linuxcnc_servicer.received_command_serials == [1]
        finally:
            hand_made_client.close()


# =============================================================================
# Message sizes
# =============================================================================


def upload_request_of_encoded_size(encoded_size_bytes):
    upload_request = linuxcnc_pb2.UploadFileRequest(filename="big.ngc")
    upload_request.content = "a" * (encoded_size_bytes - 64)
    upload_request.content += "a" * (encoded_size_bytes - upload_request.ByteSize())
    assert upload_request.ByteSize() == encoded_size_bytes
    return upload_request


class TestMessageSizes:
    def test_upload_at_the_limit_passes_and_one_over_is_refused_by_the_handler(self, client):
        stub = LinuxCNCWebSocketStub(client)

        upload_response = stub.UploadFile(
            linuxcnc_pb2.UploadFileRequest(
                filename="at_limit.ngc", content="a" * UPLOAD_LIMIT_CHARACTERS
            )
        )
        assert upload_response.path == "at_limit.ngc"

        # One character more reaches UploadFile's own check; neither the
        # WebSocket nor the channel behind it refuses it first.
        with pytest.raises(WebSocketRpcError) as error:
            stub.UploadFile(
                linuxcnc_pb2.UploadFileRequest(
                    filename="over_limit.ngc", content="a" * (UPLOAD_LIMIT_CHARACTERS + 1)
                )
            )
        assert error.value.code is grpc.StatusCode.INVALID_ARGUMENT
        assert "exceeds maximum size" in error.value.details

    def test_request_as_large_as_the_grpc_limit_fits_in_a_frame(self, client):
        """The envelope has room around the largest request gRPC itself takes."""
        largest_request = upload_request_of_encoded_size(GRPC_RECEIVE_LIMIT_BYTES)

        with pytest.raises(WebSocketRpcError) as error:
            LinuxCNCWebSocketStub(client).UploadFile(largest_request)

        # The handler's answer, so the request arrived there.
        assert error.value.code is grpc.StatusCode.INVALID_ARGUMENT
        assert "exceeds maximum size" in error.value.details

    def test_frame_over_the_websocket_limit_closes_the_connection(self, start_bridge):
        small_limit_bytes = 4096
        bridge = start_bridge(max_message_bytes=small_limit_bytes)

        with open_raw_connection(bridge) as raw_connection:
            raw_connection.send(b"\x00" * (small_limit_bytes + 1))

            assert wait_for_close_code(raw_connection) == 1009

    @pytest.mark.parametrize(
        "method, request_message, largest_request_bytes",
        [
            pytest.param(
                SEND_COMMAND_METHOD, estop_command(serial=9), MAX_COMMAND_REQUEST_BYTES,
                id="SendCommand",
            ),
            pytest.param(
                GET_STATUS_METHOD, linuxcnc_pb2.GetStatusRequest(), MAX_REQUEST_BYTES,
                id="GetStatus",
            ),
        ],
    )
    def test_request_larger_than_its_method_needs_is_refused_and_not_forwarded(
        self, bridge, linuxcnc_servicer, method, request_message, largest_request_bytes
    ):
        """Only UploadFile may fill a whole message."""
        with open_raw_connection(bridge) as raw_connection:
            send_start(
                raw_connection, 1, method,
                padded_request(request_message, largest_request_bytes + 1),
            )
            refusal = receive_frame(raw_connection)
            assert refusal.call_id == 1
            assert refusal.end.status_code == status_code_number(
                grpc.StatusCode.RESOURCE_EXHAUSTED
            )
            assert f"the limit is {largest_request_bytes} bytes" in refusal.end.status_message
            assert method in refusal.end.status_message

            # At the limit it is forwarded, and the refusal left the id free.
            send_start(
                raw_connection, 1, method, padded_request(request_message, largest_request_bytes)
            )
            assert frame_kinds(receive_frames_until_end(raw_connection, 1)) == ["message", "end"]

        forwarded_call_count = (
            len(linuxcnc_servicer.received_command_serials)
            if method == SEND_COMMAND_METHOD
            else linuxcnc_servicer.status_received._value
        )
        assert forwarded_call_count == 1

    def test_request_limits_fit_what_the_methods_carry(self):
        # An MDI line of the 10000 characters the server accepts, each four bytes long.
        longest_mdi_command = linuxcnc_pb2.LinuxCNCCommand(
            mdi=linuxcnc_pb2.MdiCommand(command="\U0001F600" * 10000)
        )
        assert longest_mdi_command.ByteSize() <= MAX_COMMAND_REQUEST_BYTES
        # A WatchValues with as many names as the server accepts, each as
        # long as a HAL name can be.
        largest_watch = hal_pb2.WatchRequest(names=["n" * 127] * 1000)
        assert largest_watch.ByteSize() <= MAX_REQUEST_BYTES

    def test_message_in_fragments_is_put_together(self, bridge, linuxcnc_servicer):
        encoded_start = start_frame(
            1, SEND_COMMAND_METHOD, estop_command(serial=3)
        ).SerializeToString()
        hand_made_client = HandMadeWebSocket(bridge)
        try:
            hand_made_client.socket.sendall(
                HandMadeWebSocket.encoded_frame(0x2, encoded_start[:5], final=False)
                + HandMadeWebSocket.encoded_frame(0x0, b"", final=False)
                + HandMadeWebSocket.encoded_frame(0x0, encoded_start[5:9], final=False)
                + HandMadeWebSocket.encoded_frame(0x0, encoded_start[9:], final=True)
            )

            assert linuxcnc_servicer.command_received.acquire(timeout=PROMPT_SECONDS)
            assert linuxcnc_servicer.received_command_serials == [3]
        finally:
            hand_made_client.close()

    def test_large_message_in_many_fragments_is_accepted(self, bridge):
        """More fragments than a small message may have, each carrying its share."""
        upload_request = upload_request_of_encoded_size(300 * 1024)
        encoded_start = start_frame(1, UPLOAD_FILE_METHOD, upload_request).SerializeToString()
        fragment_bytes = 1024
        pieces = [
            encoded_start[offset:offset + fragment_bytes]
            for offset in range(0, len(encoded_start), fragment_bytes)
        ]
        assert len(pieces) > MAX_MESSAGE_FRAGMENTS
        hand_made_client = HandMadeWebSocket(bridge)
        try:
            hand_made_client.socket.sendall(
                b"".join(
                    HandMadeWebSocket.encoded_frame(
                        0x2 if piece_index == 0 else 0x0,
                        piece,
                        final=piece_index == len(pieces) - 1,
                    )
                    for piece_index, piece in enumerate(pieces)
                )
            )

            opcode, payload = hand_made_client.receive_frame()
            assert opcode == 0x2
            assert websocket_pb2.ServerFrame.FromString(payload).WhichOneof("kind") == "message"
        finally:
            hand_made_client.close()

    def test_message_of_empty_fragments_without_end_closes_the_connection(
        self, bridge, linuxcnc_servicer
    ):
        """
        `websockets` before 17.4 keeps every fragment of an unfinished
        message; a client must not be able to make it keep them without end.
        """
        hand_made_client = HandMadeWebSocket(bridge)
        try:
            hand_made_client.socket.sendall(
                HandMadeWebSocket.encoded_frame(0x2, b"", final=False)
                + HandMadeWebSocket.encoded_frame(0x0, b"", final=False)
                * (MAX_MESSAGE_FRAGMENTS + 10)
            )

            close_code, close_reason = hand_made_client.receive_close_code_and_reason()
            assert close_code == 1008
            assert "fragments" in close_reason

            # Nothing the client sends after that is acted on.
            with contextlib.suppress(OSError):
                hand_made_client.socket.sendall(
                    HandMadeWebSocket.encoded_frame(0x0, b"", final=True)
                    + HandMadeWebSocket.encoded_client_frame(
                        start_frame(1, SEND_COMMAND_METHOD, estop_command(serial=1))
                    )
                )
            assert not linuxcnc_servicer.command_received.acquire(timeout=0.3)
        finally:
            hand_made_client.close()

    def test_large_response_is_delivered(self, client):
        """A full ReadFile chunk is over the 1 MiB default of the WebSocket library."""
        read_response = LinuxCNCWebSocketStub(client).ReadFile(
            linuxcnc_pb2.ReadFileRequest(filename=mock_server.MOCK_LARGE_PROGRAM_NAME)
        )

        assert len(read_response.content) == mock_server.MOCK_MAX_READ_CHUNK_BYTES


# =============================================================================
# Handshake: subprotocol and origins
# =============================================================================


class TestHandshake:
    def test_subprotocol_is_selected(self, bridge):
        with open_raw_connection(bridge) as raw_connection:
            assert raw_connection.subprotocol == WEBSOCKET_SUBPROTOCOL

    @pytest.mark.parametrize("offered_subprotocols", [None, ["some-other-protocol"]])
    def test_connection_without_the_subprotocol_is_refused(self, bridge, offered_subprotocols):
        with pytest.raises(InvalidHandshake):
            with open_raw_connection(bridge, subprotocols=offered_subprotocols):
                pass

    def test_messages_are_not_compressed(self, bridge):
        with open_raw_connection(bridge, compression="deflate") as raw_connection:
            assert raw_connection.protocol.extensions == []

    def test_no_allowlist_accepts_any_origin_and_warns(self, start_bridge, caplog):
        with caplog.at_level("WARNING", logger=websocket_bridge.logger.name):
            bridge = start_bridge()

        assert "every origin is allowed" in caplog.text
        for origin in ("http://anywhere.example", None):
            with WebSocketClient(bridge_url(bridge), origin=origin) as websocket_client:
                LinuxCNCWebSocketStub(websocket_client).GetStatus(
                    linuxcnc_pb2.GetStatusRequest()
                )

    def test_allowlist_accepts_listed_origins_and_a_missing_origin(self, start_bridge, caplog):
        with caplog.at_level("WARNING", logger=websocket_bridge.logger.name):
            bridge = start_bridge(
                allowed_origins=["http://panel.example:3000", "http://other.example"]
            )

        assert "every origin is allowed" not in caplog.text
        for origin in ("http://panel.example:3000", "http://other.example", None):
            with WebSocketClient(bridge_url(bridge), origin=origin) as websocket_client:
                LinuxCNCWebSocketStub(websocket_client).GetStatus(
                    linuxcnc_pb2.GetStatusRequest()
                )

    @pytest.mark.parametrize(
        "refused_origin",
        ["http://evil.example", "http://panel.example", "https://panel.example:3000"],
    )
    def test_allowlist_refuses_other_origins(self, start_bridge, refused_origin):
        bridge = start_bridge(allowed_origins=["http://panel.example:3000"])

        with pytest.raises(InvalidHandshake) as refusal:
            WebSocketClient(bridge_url(bridge), origin=refused_origin)

        assert refusal.value.response.status_code == 403

    def test_empty_allowlist_means_no_check(self, start_bridge):
        bridge = start_bridge(allowed_origins=[])

        with WebSocketClient(bridge_url(bridge), origin="http://anywhere.example"):
            pass


class TestListenAddress:
    @pytest.mark.parametrize(
        "host, expected_listen_host, expected_family",
        [
            ("0.0.0.0", "0.0.0.0", None),
            ("127.0.0.1", "127.0.0.1", None),
            ("localhost", "localhost", None),
            ("::", "::", socket.AF_INET6),
            ("[::]", "::", socket.AF_INET6),
            ("::1", "::1", socket.AF_INET6),
            ("[::1]", "::1", socket.AF_INET6),
        ],
    )
    def test_listen_address(self, host, expected_listen_host, expected_family):
        listen_host, socket_options = websocket_bridge._listen_address(host)

        assert listen_host == expected_listen_host
        assert socket_options.get("family") == expected_family
        # Only "every interface" also takes IPv4 clients, as gRPC's "[::]" does.
        wants_dual_stack = host in ("::", "[::]") and socket.has_dualstack_ipv6()
        assert socket_options.get("dualstack_ipv6", False) == wants_dual_stack

    @pytest.mark.skipif(not socket.has_ipv6, reason="needs IPv6")
    @pytest.mark.parametrize(
        "host, client_hosts",
        [
            ("[::1]", ["[::1]"]),
            ("::", ["[::1]", "127.0.0.1"] if socket.has_dualstack_ipv6() else ["[::1]"]),
            ("[::]", ["[::1]"]),
        ],
    )
    def test_bridge_listens_on_ipv6_hosts(self, grpc_backend, host, client_hosts):
        bridge = WebSocketBridge(grpc_backend[1], host, 0)
        try:
            bridge.start()
            for client_host in client_hosts:
                with WebSocketClient(f"ws://{client_host}:{bridge.bound_port}") as websocket_client:
                    LinuxCNCWebSocketStub(websocket_client).GetStatus(
                        linuxcnc_pb2.GetStatusRequest()
                    )
        finally:
            bridge.close()


# =============================================================================
# close()
# =============================================================================


class TestClose:
    def test_close_ends_connections_and_streams_and_joins_every_thread(
        self, grpc_backend, linuxcnc_servicer, monkeypatch
    ):
        # close() gives the WaitComplete below this long before it cancels it.
        monkeypatch.setattr(websocket_bridge, "PEER_END_UNARY_GRACE_SECONDS", 0.5)
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        bridge.start()
        bound_port = bridge.bound_port
        assert "websocket-bridge" in bridge_thread_names()

        websocket_client = WebSocketClient(bridge_url(bridge))
        stub = LinuxCNCWebSocketStub(websocket_client)
        stream = stub.StreamErrors(linuxcnc_pb2.StreamErrorsRequest())
        assert stream.wait_for_headers(STEP_TIMEOUT_SECONDS)
        with open_raw_connection(bridge) as raw_connection:
            start_held_status_call(raw_connection, 1, linuxcnc_servicer)

            close_started = time.monotonic()
            bridge.close()
            close_duration = time.monotonic() - close_started

            # Closed by the server with "going away".
            assert wait_for_close_code(raw_connection) == 1001

        # The unary call got its time, and no more than that.
        assert 0.4 < close_duration < 0.5 + PROMPT_SECONDS
        assert linuxcnc_servicer.error_stream_ended.wait(STEP_TIMEOUT_SECONDS)
        assert linuxcnc_servicer.held_status_cancelled.wait(STEP_TIMEOUT_SECONDS)
        with pytest.raises(WebSocketRpcError):
            next(stream)
        websocket_client.close()
        # Nothing of the bridge or of the client is left, and nothing listens
        # any more.
        assert bridge_thread_names() == []
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", bound_port), timeout=1).close()

        bridge.close()  # a second close does nothing

    def test_close_does_not_wait_for_a_wait_complete(self, start_bridge, linuxcnc_servicer):
        """
        A WaitComplete that does not return is cancelled when the bridge
        closes, like a stream, and close() does not give it the time the
        other unary calls get: the server behind the bridge is stopped only
        once close() has returned.
        """
        bridge = start_bridge(peer_end_unary_grace_seconds=30.0)
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, WAIT_COMPLETE_METHOD, blocking_wait_request())
            assert linuxcnc_servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)

            close_started = time.monotonic()
            bridge.close()
            close_duration = time.monotonic() - close_started

            assert wait_for_close_code(raw_connection) == 1001
        assert close_duration < PROMPT_SECONDS
        assert linuxcnc_servicer.blocked_wait_cancelled.wait(PROMPT_SECONDS)

    def test_close_waits_for_a_command_that_was_handed_on(
        self, start_bridge, linuxcnc_servicer
    ):
        """A server that shuts down still carries out the stop it had received."""
        bridge = start_bridge()
        linuxcnc_servicer.hold_commands.set()
        closing_thread = threading.Thread(target=bridge.close, name="test-closer")
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, SEND_COMMAND_METHOD, estop_command(serial=4))
            assert linuxcnc_servicer.command_received.acquire(timeout=STEP_TIMEOUT_SECONDS)

            closing_thread.start()
            assert wait_for_close_code(raw_connection) == 1001
            closing_thread.join(0.3)
            assert closing_thread.is_alive(), "close() did not wait for the command"

            linuxcnc_servicer.release_blocked_waits.set()
            closing_thread.join(PROMPT_SECONDS)
            assert not closing_thread.is_alive()
        assert linuxcnc_servicer.held_commands_cancelled == []

    def test_close_with_hostile_connections_is_bounded_and_leaves_no_thread(
        self, grpc_backend, monkeypatch
    ):
        """Every kind of connection that does not behave, all at once."""
        monkeypatch.setattr(websocket_bridge, "CONNECTION_CLOSE_TIMEOUT_SECONDS", 0.5)
        bridge = WebSocketBridge(
            grpc_backend[1], "127.0.0.1", 0, max_short_calls=TEST_BRIDGE_SHORT_CALLS
        )
        bridge.start()
        open_sockets = []
        stop_flooding = threading.Event()
        flooding_threads = []

        def flood(flooding_socket, flood_bytes):
            with contextlib.suppress(OSError):
                while not stop_flooding.is_set():
                    flooding_socket.sendall(flood_bytes)

        def connect_and_flood(flood_bytes):
            hand_made_client = HandMadeWebSocket(bridge)
            open_sockets.append(hand_made_client.socket)
            flooding_thread = threading.Thread(
                target=flood, args=(hand_made_client.socket, flood_bytes), name="test-flooder"
            )
            flooding_threads.append(flooding_thread)
            flooding_thread.start()

        def client_frames(client_frame_list):
            return b"".join(
                HandMadeWebSocket.encoded_client_frame(client_frame)
                for client_frame in client_frame_list
            )

        try:
            # Never sends a handshake; sends half of one.
            for _ in range(3):
                open_sockets.append(socket.create_connection(("127.0.0.1", bridge.bound_port)))
            open_sockets[-1].sendall(b"GET / HTTP/1.1\r\nHost: bridge\r\n")
            # Streams running, never reads.
            for _ in range(2):
                hand_made_client = HandMadeWebSocket(bridge)
                open_sockets.append(hand_made_client.socket)
                hand_made_client.socket.sendall(
                    client_frames(
                        start_frame(
                            call_id, STREAM_STATUS_METHOD,
                            linuxcnc_pb2.StreamStatusRequest(interval_ms=1),
                        )
                        for call_id in range(3)
                    )
                )
            # Floods of pings, of calls over the limit and of commands; never reads.
            connect_and_flood(HandMadeWebSocket.encoded_frame(0x9, b"p" * 100) * 200)
            connect_and_flood(
                client_frames(start_frame(call_id, GET_STATUS_METHOD) for call_id in range(200))
            )
            connect_and_flood(
                client_frames(
                    start_frame(call_id, SEND_COMMAND_METHOD, estop_command())
                    for call_id in range(100)
                )
            )
            # An unfinished fragmented message; half a frame header.
            hand_made_client = HandMadeWebSocket(bridge)
            open_sockets.append(hand_made_client.socket)
            hand_made_client.socket.sendall(
                HandMadeWebSocket.encoded_frame(0x2, b"abc", final=False)
            )
            hand_made_client = HandMadeWebSocket(bridge)
            open_sockets.append(hand_made_client.socket)
            hand_made_client.socket.sendall(b"\x82")
            # Sent a close frame and keeps the TCP connection open.
            hand_made_client = HandMadeWebSocket(bridge)
            open_sockets.append(hand_made_client.socket)
            hand_made_client.socket.sendall(
                HandMadeWebSocket.encoded_frame(0x8, struct.pack("!H", 1000))
            )
            time.sleep(0.5)

            close_started = time.monotonic()
            bridge.close()
            close_duration = time.monotonic() - close_started

            # The closing handshake's time, the second on top of it that
            # close() gives, and room for a loaded machine.
            assert close_duration < 0.5 + 1.0 + PROMPT_SECONDS
            assert [name for name in bridge_thread_names() if "bridge" in name] == []
        finally:
            stop_flooding.set()
            bridge.close()
            for open_socket in open_sockets:
                open_socket.close()
            for flooding_thread in flooding_threads:
                flooding_thread.join(STEP_TIMEOUT_SECONDS)

    def test_close_without_start_and_start_after_close(self, grpc_backend):
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        assert bridge.bound_port is None

        bridge.close()
        bridge.close()

        with pytest.raises(RuntimeError):
            bridge.start()
        assert bridge_thread_names() == []

    def test_start_twice_is_refused(self, bridge):
        with pytest.raises(RuntimeError):
            bridge.start()

    def test_port_in_use_fails_start_and_leaves_nothing_behind(self, bridge, grpc_backend):
        second_bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", bridge.bound_port)

        with pytest.raises(OSError):
            second_bridge.start()

        second_bridge.close()
        assert bridge_thread_names() == ["websocket-bridge", "websocket-bridge-dispatcher"]

    @pytest.mark.parametrize(
        "thread_that_does_not_start", ["websocket-bridge-dispatcher", "websocket-bridge"]
    )
    def test_thread_that_does_not_start_fails_start_and_leaves_nothing_behind(
        self, grpc_backend, monkeypatch, thread_that_does_not_start
    ):
        with socket.create_server(("127.0.0.1", 0)) as port_finder:
            free_port = port_finder.getsockname()[1]
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", free_port)
        real_thread_start = threading.Thread.start

        def start_any_thread_but_one(thread):
            if thread.name == thread_that_does_not_start:
                raise RuntimeError("can't start new thread")
            real_thread_start(thread)

        try:
            with monkeypatch.context() as patched:
                patched.setattr(threading.Thread, "start", start_any_thread_but_one)
                with pytest.raises(RuntimeError, match="can't start new thread"):
                    bridge.start()

            assert wait_until(lambda: bridge_thread_names() == [])
            assert bridge.channel is None
            # The port is free again.
            with socket.create_server(("127.0.0.1", free_port)):
                pass
            # The bridge is as before start(): it can be started and closed.
            bridge.start()
            with WebSocketClient(bridge_url(bridge)) as websocket_client_under_test:
                LinuxCNCWebSocketStub(websocket_client_under_test).GetStatus(
                    linuxcnc_pb2.GetStatusRequest()
                )
        finally:
            bridge.close()
            bridge.close()
        assert bridge_thread_names() == []

    def test_close_after_a_start_that_failed_half_way_does_not_fail(
        self, grpc_backend, monkeypatch
    ):
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        real_thread_start = threading.Thread.start

        def start_any_thread_but_the_accepting_one(thread):
            if thread.name == "websocket-bridge":
                raise RuntimeError("can't start new thread")
            real_thread_start(thread)

        with monkeypatch.context() as patched:
            patched.setattr(threading.Thread, "start", start_any_thread_but_the_accepting_one)
            with pytest.raises(RuntimeError):
                bridge.start()
        bridge.close()
        bridge.close()
        assert bridge_thread_names() == []

    def test_concurrent_closes_all_return(self, start_bridge):
        bridge = start_bridge()
        with WebSocketClient(bridge_url(bridge)) as websocket_client:
            LinuxCNCWebSocketStub(websocket_client).GetStatus(linuxcnc_pb2.GetStatusRequest())
            closing_threads = [
                threading.Thread(target=bridge.close, name="test-closer") for _ in range(4)
            ]
            for closing_thread in closing_threads:
                closing_thread.start()
            for closing_thread in closing_threads:
                closing_thread.join(STEP_TIMEOUT_SECONDS)

            assert not any(closing_thread.is_alive() for closing_thread in closing_threads)

    def test_close_ends_a_connection_whose_client_stopped_reading(
        self, grpc_backend, linuxcnc_servicer, monkeypatch
    ):
        """The close frame waits behind 10 MiB the client does not take."""
        monkeypatch.setattr(websocket_bridge, "CONNECTION_CLOSE_TIMEOUT_SECONDS", 0.3)
        bridge = WebSocketBridge(
            grpc_backend[1], "127.0.0.1", 0, max_short_calls=TEST_BRIDGE_SHORT_CALLS
        )
        bridge.start()
        raw_connection = open_connection_that_never_reads(bridge)
        try:
            fill_the_socket_of(raw_connection, linuxcnc_servicer)

            close_started = time.monotonic()
            bridge.close()
            close_duration = time.monotonic() - close_started

            assert close_duration < PROMPT_SECONDS
            assert [name for name in bridge_thread_names() if "bridge" in name] == []
        finally:
            bridge.close()
            raw_connection.close()

    def test_close_shuts_the_socket_of_a_connection_that_does_not_close(
        self, grpc_backend, monkeypatch, caplog
    ):
        """If the closing handshake itself hangs, close() still returns."""
        monkeypatch.setattr(websocket_bridge, "CONNECTION_CLOSE_TIMEOUT_SECONDS", 0.2)
        # A closing handshake that never happens: the connection is ended
        # and its WebSocket is left open.
        monkeypatch.setattr(
            websocket_bridge._BridgeConnection,
            "end_and_close",
            lambda connection, close_code, close_reason: connection.end(),
        )
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        bridge.start()
        try:
            with open_raw_connection(bridge) as raw_connection:
                send_start(raw_connection, 1, GET_STATUS_METHOD)
                receive_frames_until_end(raw_connection, 1)

                close_started = time.monotonic()
                with caplog.at_level("WARNING", logger=websocket_bridge.logger.name):
                    bridge.close()
                close_duration = time.monotonic() - close_started

            assert close_duration < 0.2 + 1.0 + PROMPT_SECONDS
            assert "did not close in time" in caplog.text
        finally:
            bridge.close()

    def test_close_ends_a_connection_that_never_sent_its_handshake(self, grpc_backend):
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        bridge.start()
        silent_socket = socket.create_connection(("127.0.0.1", bridge.bound_port))
        try:
            # Its connection thread is waiting for the handshake request.
            assert wait_until(lambda: len(bridge_thread_names()) > 1)

            close_started = time.monotonic()
            bridge.close()
            close_duration = time.monotonic() - close_started

            assert close_duration < PROMPT_SECONDS
            # Complete: not one thread of the bridge is left when close() returns.
            assert bridge_thread_names() == []
        finally:
            bridge.close()
            silent_socket.close()

    def test_close_is_not_held_up_by_a_ping_flood_from_a_client_that_never_reads(
        self, grpc_backend
    ):
        """
        Every ping is answered with a pong the client does not take. That
        must not block the connection, the bridge or close().
        """
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        bridge.start()
        flooding_socket = socket.create_connection(("127.0.0.1", bridge.bound_port))
        try:
            ping_flood = HandMadeWebSocket.handshake_request() + (
                HandMadeWebSocket.encoded_frame(0x9, b"p" * 100) * 200_000
            )
            write_until_the_peer_takes_no_more(flooding_socket, ping_flood)

            with WebSocketClient(bridge_url(bridge)) as websocket_client:
                kind, _ = outcome_within(
                    PROMPT_SECONDS,
                    lambda: LinuxCNCWebSocketStub(websocket_client).GetStatus(
                        linuxcnc_pb2.GetStatusRequest()
                    ),
                )
                assert kind == "returned"

            close_started = time.monotonic()
            bridge.close()
            assert time.monotonic() - close_started < 2 * PROMPT_SECONDS
            assert bridge_thread_names() == []
        finally:
            bridge.close()
            flooding_socket.close()


# =============================================================================
# A stop always gets through
# =============================================================================


class TestClientThatDoesNotRead:
    def test_stop_is_forwarded_while_the_client_does_not_read(self, bridge, linuxcnc_servicer):
        """A blocked write to the client must not keep the bridge from reading it."""
        raw_connection = open_connection_that_never_reads(bridge)
        try:
            fill_the_socket_of(raw_connection, linuxcnc_servicer)

            send_start(raw_connection, 1000, SEND_COMMAND_METHOD, estop_command(serial=9))

            assert linuxcnc_servicer.command_received.acquire(timeout=PROMPT_SECONDS)
            assert linuxcnc_servicer.received_command_serials == [9]
        finally:
            raw_connection.close()

    def test_refusals_do_not_wait_for_a_client_that_does_not_read(
        self, bridge, linuxcnc_servicer
    ):
        """Refused calls are answered too; those answers must not hold up a stop."""
        raw_connection = open_connection_that_never_reads(bridge)
        try:
            fill_the_socket_of(raw_connection, linuxcnc_servicer)
            for call_id in range(2000, 2040):
                send_start(raw_connection, call_id, "/linuxcnc.LinuxCNCService/NoSuchMethod")

            send_start(raw_connection, 3000, SEND_COMMAND_METHOD, estop_command(serial=9))

            assert linuxcnc_servicer.command_received.acquire(timeout=PROMPT_SECONDS)
        finally:
            raw_connection.close()

    def test_stop_is_not_refused_because_earlier_answers_were_not_read(
        self, bridge, linuxcnc_servicer
    ):
        """
        A command counts against the limit on commands until gRPC has
        answered it, not until the client has read the answer.
        """
        command_count = MAX_COMMANDS_PER_CONNECTION + 44
        raw_connection = open_connection_that_never_reads(bridge)
        try:
            fill_the_socket_of(raw_connection, linuxcnc_servicer)

            for serial in range(1, command_count + 1):
                send_start(
                    raw_connection, 1000 + serial, SEND_COMMAND_METHOD,
                    estop_command(serial=serial),
                )

            assert wait_until(
                lambda: len(linuxcnc_servicer.received_command_serials) == command_count,
                PROMPT_SECONDS,
            ), len(linuxcnc_servicer.received_command_serials)
            assert sorted(linuxcnc_servicer.received_command_serials) == list(
                range(1, command_count + 1)
            )
        finally:
            raw_connection.close()

    def test_call_id_stays_taken_until_the_end_of_its_call_is_queued(
        self, bridge, linuxcnc_servicer
    ):
        """
        A client that uses an id again before it has read the `end` of the
        call before gets the frames of the two calls in order, not mixed.
        """
        not_found = status_code_number(grpc.StatusCode.NOT_FOUND)
        unimplemented = status_code_number(grpc.StatusCode.UNIMPLEMENTED)
        raw_connection = open_connection_that_never_reads(bridge)
        try:
            fill_the_socket_of(raw_connection, linuxcnc_servicer)
            # Fails at once; its `end` waits behind the 10 MiB.
            send_start(
                raw_connection, 500, READ_FILE_METHOD,
                linuxcnc_pb2.ReadFileRequest(filename="no-such-file.ngc"),
            )
            assert linuxcnc_servicer.read_file_answered.acquire(timeout=STEP_TIMEOUT_SECONDS)
            assert wait_until(lambda: no_call_is_running_on(bridge))

            send_start(raw_connection, 500, "/linuxcnc.LinuxCNCService/NoSuchMethod")

            end_status_codes_of_the_id = []
            while len(end_status_codes_of_the_id) < 2:
                server_frame = receive_frame(raw_connection)
                if server_frame.call_id == 500:
                    assert server_frame.WhichOneof("kind") == "end"
                    end_status_codes_of_the_id.append(server_frame.end.status_code)
            assert end_status_codes_of_the_id == [not_found, unimplemented]
        finally:
            raw_connection.close()

    def test_refusals_on_a_connection_that_is_closing_do_not_delay_a_stop(
        self, bridge, linuxcnc_servicer
    ):
        """
        Refused calls, a stop and a close frame arrive in one write, from a
        client that then neither reads nor closes. The WebSocket is closing
        by the time the first refusal is due, and sending on a closing
        WebSocket waits for the closing handshake (2 s): the thread that
        reads the frames must not be the one that sends.
        """
        hand_made_client = HandMadeWebSocket(bridge)
        try:
            hand_made_client.socket.sendall(
                b"".join(
                    HandMadeWebSocket.encoded_client_frame(
                        start_frame(100 + call_number, "/linuxcnc.LinuxCNCService/NoSuchMethod")
                    )
                    for call_number in range(300)
                )
                + HandMadeWebSocket.encoded_client_frame(
                    start_frame(1, SEND_COMMAND_METHOD, estop_command(serial=7))
                )
                + HandMadeWebSocket.encoded_frame(0x8, struct.pack("!H", 1000))
            )

            assert linuxcnc_servicer.command_received.acquire(timeout=1.0)
            assert linuxcnc_servicer.received_command_serials == [7]
        finally:
            hand_made_client.close()

    def test_client_that_stops_reading_is_disconnected(
        self, start_bridge, linuxcnc_servicer, monkeypatch, caplog
    ):
        monkeypatch.setattr(websocket_bridge, "WRITE_STALL_TIMEOUT_SECONDS", 0.4, raising=False)
        bridge = start_bridge()
        raw_connection = open_connection_that_never_reads(bridge)
        try:
            send_start(raw_connection, 500, STREAM_ERRORS_METHOD)
            start_held_status_call(raw_connection, 501, linuxcnc_servicer)
            with caplog.at_level("WARNING", logger=websocket_bridge.logger.name):
                fill_the_socket_of(raw_connection, linuxcnc_servicer)

                # Its stream is cancelled and its writer ends.
                assert linuxcnc_servicer.error_stream_ended.wait(STEP_TIMEOUT_SECONDS)
                assert wait_until(lambda: bridge_thread_names().count("websocket-bridge-writer") == 0)
            assert "took no data" in caplog.text
            # The unary call that was handed on before is not cancelled with it.
            assert not linuxcnc_servicer.held_status_cancelled.wait(0.5)

            # What the client sends now reaches nothing.
            with contextlib.suppress(ConnectionClosed):
                send_start(raw_connection, 1000, SEND_COMMAND_METHOD, estop_command(serial=9))
            assert not linuxcnc_servicer.command_received.acquire(timeout=0.3)
        finally:
            raw_connection.close()

    def test_client_that_lets_too_many_answers_wait_is_disconnected(
        self, start_bridge, linuxcnc_servicer, monkeypatch, caplog
    ):
        """
        Answers of unary calls do not wait for room, so what bounds them is
        the number of bytes that may wait for one client. Its unary calls
        that were handed on are not cancelled.
        """
        monkeypatch.setattr(
            websocket_bridge, "UNWAITED_WRITE_BUFFER_BYTES", 64 * 1024, raising=False
        )
        # Room for 64 KiB + 2 MiB + 64 KiB to wait; 10 MiB of answers asked for.
        bridge = start_bridge(send_buffer_bytes=64 * 1024, max_message_bytes=2 * 1024 * 1024)
        raw_connection = open_connection_that_never_reads(bridge)
        try:
            send_start(raw_connection, 500, STREAM_ERRORS_METHOD)
            start_held_status_call(raw_connection, 501, linuxcnc_servicer)
            with caplog.at_level("WARNING", logger=websocket_bridge.logger.name):
                for call_id in range(1, SOCKET_FILLING_CALL_COUNT + 1):
                    send_start(raw_connection, call_id, READ_FILE_METHOD, large_read_request())

                assert linuxcnc_servicer.error_stream_ended.wait(STEP_TIMEOUT_SECONDS)
                assert wait_until(lambda: bridge_thread_names().count("websocket-bridge-writer") == 0)
            assert "left more than" in caplog.text
            assert not linuxcnc_servicer.held_status_cancelled.wait(0.5)
        finally:
            raw_connection.close()

    def test_client_that_reads_slowly_is_not_disconnected(
        self, start_bridge, monkeypatch
    ):
        """Slow is not stalled: the limit is on time without any progress."""
        stall_timeout_seconds = 1.0
        monkeypatch.setattr(
            websocket_bridge, "WRITE_STALL_TIMEOUT_SECONDS", stall_timeout_seconds, raising=False
        )
        bridge = start_bridge()
        answered_call_count = SOCKET_FILLING_CALL_COUNT
        with open_raw_connection(bridge, max_queue=1) as raw_connection:
            for call_id in range(1, answered_call_count + 1):
                send_start(raw_connection, call_id, READ_FILE_METHOD, large_read_request())
            end_frame_count = 0
            reading_started = time.monotonic()
            # One 1 MiB frame every 0.25 s: several times the stall limit in
            # all, and never close to it between two frames.
            while end_frame_count < answered_call_count:
                time.sleep(0.125)
                server_frame = receive_frame(raw_connection)
                if server_frame.WhichOneof("kind") == "end":
                    assert server_frame.end.status_code == 0
                    end_frame_count += 1
            assert time.monotonic() - reading_started > 2 * stall_timeout_seconds

    @contextlib.contextmanager
    def stream_waiting_for_room(self, start_bridge, linuxcnc_servicer, timeout_ms=None):
        """
        A bridge with one place for long-running calls, and a connection whose
        client reads nothing, with 10 MiB of answers waiting for it and a
        StreamErrors (call id 500) whose `headers` frame waits behind them.
        Yields (bridge, raw connection, the bridge's connection).
        """
        bridge = start_bridge(max_long_running_calls=1)
        raw_connection = open_connection_that_never_reads(bridge)
        try:
            fill_the_socket_of(raw_connection, linuxcnc_servicer)
            (connection,) = connections_of(bridge)
            stream_waits_for_room = threading.Event()
            real_wait_for_room = connection._writer.wait_for_room

            def wait_for_room_seen_by_the_test(*wait_arguments, **wait_options):
                stream_waits_for_room.set()
                return real_wait_for_room(*wait_arguments, **wait_options)

            connection._writer.wait_for_room = wait_for_room_seen_by_the_test
            send_start(raw_connection, 500, STREAM_ERRORS_METHOD, timeout_ms=timeout_ms)
            assert stream_waits_for_room.wait(STEP_TIMEOUT_SECONDS)
            yield bridge, raw_connection, connection
        finally:
            raw_connection.close()

    @staticmethod
    def call_is_over(connection, call_id):
        with connection._state:
            return call_id not in connection._calls_by_id

    @staticmethod
    def assert_the_only_frame_of_the_stream_is_one_end(raw_connection, expected_status):
        """Read past the answers the client left waiting, up to the stream's `end`."""
        stream_frames = []
        while frame_kinds(stream_frames)[-1:] != ["end"]:
            server_frame = receive_frame(raw_connection)
            if server_frame.call_id == 500:
                stream_frames.append(server_frame)
        assert frame_kinds(stream_frames) == ["end"]
        assert stream_frames[0].end.status_code == status_code_number(expected_status)
        with pytest.raises(TimeoutError):
            raw_connection.recv(timeout=0.3)

    def test_stream_waiting_for_a_client_that_is_behind_ends_at_a_cancel(
        self, start_bridge, linuxcnc_servicer
    ):
        """
        A stream whose next frame waits because its client is behind with
        reading still ends when its call is cancelled, and gives back its id
        and its place among the long-running calls. Otherwise a few streams
        of a client that reads too slowly to keep up, but not so slowly that
        it is disconnected, take every place of the bridge.
        """
        with self.stream_waiting_for_room(start_bridge, linuxcnc_servicer) as (
            bridge, raw_connection, connection,
        ):
            send_cancel(raw_connection, 500)
            assert wait_until(lambda: self.call_is_over(connection, 500))
            assert linuxcnc_servicer.error_stream_ended.wait(STEP_TIMEOUT_SECONDS)
            with connection._state:
                assert connection._long_running_call_count == 0

            # Once the cancelled call's place is free (it lingers), another
            # connection gets the only place.
            time.sleep(websocket_bridge.LONG_RUNNING_SLOT_LINGER_SECONDS + 0.1)
            with open_raw_connection(bridge) as other_connection:
                send_start(other_connection, 1, STREAM_ERRORS_METHOD)
                assert receive_frame(other_connection).WhichOneof("kind") == "headers"
                send_cancel(other_connection, 1)
                assert frame_kinds(receive_frames_until_end(other_connection, 1)) == ["end"]

            self.assert_the_only_frame_of_the_stream_is_one_end(
                raw_connection, grpc.StatusCode.CANCELLED
            )

    def test_stream_waiting_for_a_client_that_is_behind_ends_at_its_deadline(
        self, start_bridge, linuxcnc_servicer
    ):
        with self.stream_waiting_for_room(start_bridge, linuxcnc_servicer, timeout_ms=3000) as (
            bridge, raw_connection, connection,
        ):
            assert wait_until(lambda: self.call_is_over(connection, 500))
            with connection._state:
                assert connection._long_running_call_count == 0
            with bridge._lock:
                assert bridge._long_running_call_count == 0

            self.assert_the_only_frame_of_the_stream_is_one_end(
                raw_connection, grpc.StatusCode.DEADLINE_EXCEEDED
            )

    def test_failure_while_reading_ends_the_connection_like_any_other_end(
        self, start_bridge, linuxcnc_servicer, monkeypatch, caplog
    ):
        """
        An exception out of the reading loop that is not the connection
        closing (a fault in the bridge or in `websockets`) ends the
        connection by the one rule: streams and waits cancelled, the unary
        calls handed on given their time, a stop never cancelled.
        """
        grace_seconds = 1.5
        bridge = start_bridge(peer_end_unary_grace_seconds=grace_seconds)

        def fail_while_reading(connection, call_id):
            raise RuntimeError("fault while reading")

        monkeypatch.setattr(
            websocket_bridge._BridgeConnection, "_cancel_call", fail_while_reading
        )
        linuxcnc_servicer.hold_commands.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, STREAM_ERRORS_METHOD)
            assert receive_frame(raw_connection).WhichOneof("kind") == "headers"
            send_start(raw_connection, 2, WAIT_COMPLETE_METHOD, blocking_wait_request())
            assert linuxcnc_servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)
            start_held_status_call(raw_connection, 3, linuxcnc_servicer)
            send_start(raw_connection, 4, SEND_COMMAND_METHOD, machine_on_command(serial=41))
            send_start(raw_connection, 5, SEND_COMMAND_METHOD, estop_command(serial=42))
            for _ in range(2):
                assert linuxcnc_servicer.command_received.acquire(timeout=STEP_TIMEOUT_SECONDS)

            with caplog.at_level("ERROR", logger=websocket_bridge.logger.name):
                send_cancel(raw_connection, 99)
                failed_at = time.monotonic()
                assert wait_for_close_code(raw_connection) == CloseCode.INTERNAL_ERROR
            assert "Reading a WebSocket connection failed in the bridge" in caplog.text

        # The stream and the wait end at once.
        assert linuxcnc_servicer.error_stream_ended.wait(PROMPT_SECONDS)
        assert linuxcnc_servicer.blocked_wait_cancelled.wait(PROMPT_SECONDS)
        # The unary calls handed on before the failure are not cancelled
        # with them: they have the time every ended connection's calls get.
        assert not linuxcnc_servicer.held_status_cancelled.wait(0.5)
        assert linuxcnc_servicer.command_rpcs_ended == []
        # After it they are cancelled, except the stop.
        assert linuxcnc_servicer.held_status_cancelled.wait(STEP_TIMEOUT_SECONDS)
        assert time.monotonic() - failed_at > grace_seconds - 0.1
        assert wait_until(lambda: linuxcnc_servicer.command_rpcs_ended == [41])
        time.sleep(0.2)
        assert linuxcnc_servicer.command_rpcs_ended == [41]
        linuxcnc_servicer.release_blocked_waits.set()
        assert wait_until(lambda: sorted(linuxcnc_servicer.command_rpcs_ended) == [41, 42])
        # Both handlers wake together; each records after it has looked.
        assert wait_until(lambda: linuxcnc_servicer.held_commands_cancelled == [41])
        time.sleep(0.1)
        assert linuxcnc_servicer.held_commands_cancelled == [41]

    def test_frames_sent_after_the_bridge_began_closing_start_nothing(
        self, grpc_backend, linuxcnc_servicer, monkeypatch
    ):
        """A client that ignores the close frame and goes on sending commands."""
        monkeypatch.setattr(websocket_bridge, "CONNECTION_CLOSE_TIMEOUT_SECONDS", 0.5)
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        bridge.start()
        hand_made_client = HandMadeWebSocket(bridge)
        closing_thread = threading.Thread(target=bridge.close, name="test-closer")
        # The command must be over before close(), which would wait for it.
        try:
            hand_made_client.send_client_frame(
                start_frame(1, SEND_COMMAND_METHOD, estop_command(serial=1))
            )
            assert linuxcnc_servicer.command_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            assert wait_until(lambda: no_call_is_running_on(bridge))

            closing_thread.start()
            close_frame_opcode = 0x8
            while hand_made_client.receive_frame()[0] != close_frame_opcode:
                pass
            for serial in range(2, 12):
                hand_made_client.send_client_frame(
                    start_frame(serial, SEND_COMMAND_METHOD, estop_command(serial=serial))
                )
            closing_thread.join(STEP_TIMEOUT_SECONDS)
            assert not closing_thread.is_alive()

            assert not linuxcnc_servicer.command_received.acquire(timeout=0.3)
            assert linuxcnc_servicer.received_command_serials == [1]
        finally:
            hand_made_client.close()
            if closing_thread.ident is not None:
                closing_thread.join()
            bridge.close()


    def test_pongs_for_a_client_that_never_reads_do_not_pile_up_without_end(
        self, start_bridge, monkeypatch, caplog
    ):
        """Every ping is answered; a client that reads no answer is disconnected."""
        monkeypatch.setattr(websocket_bridge, "WRITE_STALL_TIMEOUT_SECONDS", 30.0, raising=False)
        monkeypatch.setattr(websocket_bridge, "SEND_BUFFER_BYTES", 64 * 1024, raising=False)
        monkeypatch.setattr(
            websocket_bridge, "UNWAITED_WRITE_BUFFER_BYTES", 64 * 1024, raising=False
        )
        small_message_limit_bytes = 64 * 1024
        bridge = start_bridge(max_message_bytes=small_message_limit_bytes)
        hand_made_client = HandMadeWebSocket(bridge)
        try:
            # 12 MiB of pongs to come, with room for 192 KiB of them to wait.
            ping_flood = HandMadeWebSocket.encoded_frame(0x9, b"p" * 100) * 120_000
            with caplog.at_level("WARNING", logger=websocket_bridge.logger.name):
                write_until_the_peer_takes_no_more(hand_made_client.socket, ping_flood)
                assert wait_until(
                    lambda: bridge_thread_names().count("websocket-bridge-writer") == 0
                )
            assert "bytes waiting to be read" in caplog.text
        finally:
            hand_made_client.close()


class TestCancelAndLeaving:
    def test_cancel_right_after_start_gives_exactly_one_end(self, bridge):
        """
        Calls are handed to gRPC in the order of their frames, so the command
        may have run before the cancel; either way there is one `end`.
        """
        command_count = 50
        command_call_ids = list(range(1, command_count + 1))
        received_frames = []
        with open_raw_connection(bridge) as raw_connection:
            for call_id in command_call_ids:
                send_start(raw_connection, call_id, SEND_COMMAND_METHOD, estop_command())
                send_cancel(raw_connection, call_id)
            # Read until every command has ended ...
            ended_call_ids = set()
            while ended_call_ids != set(command_call_ids):
                server_frame = receive_frame(raw_connection)
                received_frames.append(server_frame)
                if server_frame.WhichOneof("kind") == "end":
                    ended_call_ids.add(server_frame.call_id)
            # ... and on to a point after which nothing of them can follow:
            # no call is left on the connection that could send a frame, and
            # frames are sent in the order they were queued, so whatever the
            # commands sent comes before the answer to a call made now.
            assert wait_until(lambda: no_call_is_running_on(bridge))
            send_start(raw_connection, 9999, GET_STATUS_METHOD)
            received_frames += receive_frames_until_end(raw_connection, 9999)

        kinds_by_call_id = {}
        end_status_by_call_id = {}
        for server_frame in received_frames:
            kinds_by_call_id.setdefault(server_frame.call_id, []).append(
                server_frame.WhichOneof("kind")
            )
            if server_frame.WhichOneof("kind") == "end":
                end_status_by_call_id[server_frame.call_id] = server_frame.end.status_code
        assert kinds_by_call_id.pop(9999) == ["message", "end"]
        assert sorted(kinds_by_call_id) == command_call_ids
        cancelled = status_code_number(grpc.StatusCode.CANCELLED)
        for call_id, kinds in kinds_by_call_id.items():
            if end_status_by_call_id[call_id] == cancelled:
                assert kinds == ["end"]
            else:
                assert end_status_by_call_id[call_id] == 0
                assert kinds == ["message", "end"]

    @pytest.mark.parametrize("way_of_leaving", ["close-frame", "tcp-drop"])
    def test_command_sent_just_before_leaving_is_forwarded(
        self, bridge, linuxcnc_servicer, way_of_leaving, monkeypatch, caplog
    ):
        """A page sends its stop and leaves, with a status stream still open."""
        # 40 streams one after the other: none is to wait for the place of
        # the one before, which a cancelled stream keeps for a moment.
        monkeypatch.setattr(websocket_bridge, "LONG_RUNNING_SLOT_LINGER_SECONDS", 0.0)
        departure_count = 40
        # What is known about a departure whose shutdown() failed, to tell
        # what happened if a command should ever be missing.
        failed_shutdown_reports = []
        with caplog.at_level("DEBUG", logger=websocket_bridge.logger.name):
            for serial in range(1, departure_count + 1):
                raw_connection = open_raw_connection(bridge, close_timeout=1)
                send_start(
                    raw_connection, 1, STREAM_STATUS_METHOD,
                    linuxcnc_pb2.StreamStatusRequest(interval_ms=1),
                )
                assert receive_frame(raw_connection).WhichOneof("kind") == "headers"
                send_start(raw_connection, 2, SEND_COMMAND_METHOD, estop_command(serial=serial))
                if way_of_leaving == "tcp-drop":
                    wait_until_everything_written_has_arrived(raw_connection.socket)
                    try:
                        raw_connection.socket.shutdown(socket.SHUT_RDWR)
                    except OSError as shutdown_error:
                        # The socket is gone already. Whatever ended it, the
                        # command was sent before, and the check below holds.
                        failed_shutdown_reports.append(
                            f"serial {serial}: shutdown() raised {shutdown_error!r}; "
                            f"protocol state {raw_connection.protocol.state.name}, "
                            f"close code {raw_connection.protocol.close_code}, "
                            f"receive-thread exception "
                            f"{getattr(raw_connection, 'recv_exc', None)!r} / "
                            f"{getattr(raw_connection.protocol, 'parser_exc', None)!r}, "
                            f"receive thread alive "
                            f"{raw_connection.recv_events_thread.is_alive()}"
                        )
                with contextlib.suppress(Exception):
                    raw_connection.close()

            all_arrived = wait_until(
                lambda: len(linuxcnc_servicer.received_command_serials) >= departure_count
            )
        if failed_shutdown_reports:
            print("\n".join(failed_shutdown_reports))
            print("Bridge log:\n" + caplog.text)
        assert all_arrived, (
            f"arrived: {sorted(linuxcnc_servicer.received_command_serials)}; "
            f"failed shutdowns: {failed_shutdown_reports}; bridge log:\n{caplog.text}"
        )
        assert sorted(linuxcnc_servicer.received_command_serials) == list(
            range(1, departure_count + 1)
        )
        # And the streams of the pages that left are gone.
        assert wait_until(lambda: linuxcnc_servicer.status_streams_running == 0)

    def test_commands_of_clients_that_do_not_read_or_leave_arrive_exactly_once(
        self, bridge, linuxcnc_servicer
    ):
        """
        Clients that never read, with a stream nobody reads piling up frames
        for them; some leave right after their last command, by a close frame
        or by dropping the connection.
        """
        commands_per_client = 100
        ways_of_leaving = ["stay", "stay", "close-frame", "tcp-drop"]
        sent_serials = []
        sent_serials_lock = threading.Lock()

        def run_client(client_index, way_of_leaving):
            raw_connection = open_connection_that_never_reads(bridge)
            send_start(
                raw_connection, 1, STREAM_STATUS_METHOD,
                linuxcnc_pb2.StreamStatusRequest(interval_ms=1),
            )
            for command_number in range(commands_per_client):
                serial = 1_000_000 * (client_index + 1) + command_number
                send_start(
                    raw_connection, 100 + command_number, SEND_COMMAND_METHOD,
                    estop_command(serial=serial),
                )
                with sent_serials_lock:
                    sent_serials.append(serial)
            if way_of_leaving == "stay":
                time.sleep(0.5)
            # The commands have arrived at the bridge's system; from here on
            # it is the bridge's part to hand every one of them on.
            wait_until_everything_written_has_arrived(raw_connection.socket)
            if way_of_leaving != "close-frame":
                with contextlib.suppress(OSError):
                    raw_connection.socket.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(Exception):
                raw_connection.close()

        client_threads = [
            threading.Thread(
                target=run_client, args=(client_index, way_of_leaving), name="test-client"
            )
            for client_index, way_of_leaving in enumerate(ways_of_leaving)
        ]
        for client_thread in client_threads:
            client_thread.start()
        for client_thread in client_threads:
            client_thread.join(STEP_TIMEOUT_SECONDS)
            assert not client_thread.is_alive()

        expected_command_count = commands_per_client * len(ways_of_leaving)
        assert len(sent_serials) == expected_command_count
        assert wait_until(
            lambda: len(linuxcnc_servicer.received_command_serials) >= expected_command_count
        ), len(linuxcnc_servicer.received_command_serials)
        # None missing, and (after a moment for a straggler) none twice.
        time.sleep(0.3)
        assert sorted(linuxcnc_servicer.received_command_serials) == sorted(sent_serials)

    def test_when_a_client_leaves_streams_end_at_once_and_unary_calls_may_finish(
        self, bridge, linuxcnc_servicer
    ):
        raw_connection = open_raw_connection(bridge)
        send_start(raw_connection, 1, STREAM_ERRORS_METHOD)
        assert receive_frame(raw_connection).WhichOneof("kind") == "headers"
        send_start(raw_connection, 2, WAIT_COMPLETE_METHOD, blocking_wait_request())
        assert linuxcnc_servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)
        start_held_status_call(raw_connection, 3, linuxcnc_servicer)

        raw_connection.close()

        # The WaitComplete ends with the stream: nobody is left to read its
        # answer, and cancelling it changes nothing on the machine.
        assert linuxcnc_servicer.error_stream_ended.wait(PROMPT_SECONDS)
        assert linuxcnc_servicer.blocked_wait_cancelled.wait(PROMPT_SECONDS)
        # The short unary call was sent before the client left: it is not
        # cancelled with them. (It is, when the test's bridge is closed.)
        assert not linuxcnc_servicer.held_status_cancelled.wait(0.5)

    def test_unary_call_of_a_client_that_left_is_cancelled_after_the_grace_time(
        self, start_bridge, linuxcnc_servicer, monkeypatch
    ):
        """A call that does not return must not hold a server thread for a page that is gone."""
        monkeypatch.setattr(
            websocket_bridge, "PEER_END_UNARY_GRACE_SECONDS", 0.5, raising=False
        )
        bridge = start_bridge()
        raw_connection = open_raw_connection(bridge)
        start_held_status_call(raw_connection, 2, linuxcnc_servicer)
        [connection] = connections_of(bridge)

        raw_connection.close()

        # The wait bounds how late the cancel may come; only "not before the
        # grace time" is asserted, on the bridge's own clock: the servicer
        # sees the cancel after the bridge made it, so no tolerance is needed.
        assert linuxcnc_servicer.held_status_cancelled.wait(STEP_TIMEOUT_SECONDS)
        assert connection._ended_at is not None
        assert time.monotonic() - connection._ended_at >= bridge.peer_end_unary_grace_seconds

    def test_wait_complete_of_a_client_that_left_is_cancelled_at_once(
        self, start_bridge, linuxcnc_servicer
    ):
        """
        An endless WaitComplete gives its place and its server thread back
        when its page goes, not after the time the other unary calls get.
        """
        bridge = start_bridge(peer_end_unary_grace_seconds=30.0)
        raw_connection = open_raw_connection(bridge)
        send_start(raw_connection, 2, WAIT_COMPLETE_METHOD, blocking_wait_request())
        assert linuxcnc_servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)

        raw_connection.close()

        assert linuxcnc_servicer.blocked_wait_cancelled.wait(PROMPT_SECONDS)
        # And the connection does not wait out the time for unary calls.
        assert wait_until(lambda: connections_of(bridge) == [], PROMPT_SECONDS)

    def test_command_of_a_client_that_left_is_still_active_within_the_grace_time(
        self, start_bridge, linuxcnc_servicer
    ):
        """
        The bridge is the gRPC client of the command. While the grace time
        runs it does not cancel, so the server sees a client that is still
        there and sends the command. (A grace time of 30 s: the assertions
        would have to be that late to race it.)
        """
        bridge = start_bridge(peer_end_unary_grace_seconds=30.0)
        linuxcnc_servicer.hold_commands.set()
        raw_connection = open_raw_connection(bridge)
        send_start(raw_connection, 1, SEND_COMMAND_METHOD, machine_on_command(serial=31))
        assert linuxcnc_servicer.command_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
        raw_connection.close()
        assert wait_until(lambda: all(c._ended for c in connections_of(bridge)))

        assert connections_of(bridge) and not no_call_is_running_on(bridge)
        assert linuxcnc_servicer.held_commands_cancelled == []
        linuxcnc_servicer.release_blocked_waits.set()
        # It runs to its answer, uncancelled.
        assert wait_until(lambda: 31 in linuxcnc_servicer.command_rpcs_ended)
        assert linuxcnc_servicer.held_commands_cancelled == []

    def test_command_of_a_client_that_left_is_cancelled_after_the_grace_time(
        self, start_bridge, linuxcnc_servicer
    ):
        """
        After the grace time the bridge cancels, and the server (from 1.2)
        does not send a command that has not begun, unless it only stops
        something.
        """
        bridge = start_bridge(peer_end_unary_grace_seconds=0.2)
        linuxcnc_servicer.hold_commands.set()
        raw_connection = open_raw_connection(bridge)
        send_start(raw_connection, 1, SEND_COMMAND_METHOD, machine_on_command(serial=31))
        assert linuxcnc_servicer.command_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
        [connection] = connections_of(bridge)
        raw_connection.close()

        # The bridge forgets the connection once it has cancelled what was left.
        assert wait_until(lambda: not connections_of(bridge))
        assert connection._ended_at is not None
        assert time.monotonic() - connection._ended_at >= bridge.peer_end_unary_grace_seconds
        linuxcnc_servicer.release_blocked_waits.set()
        assert wait_until(lambda: linuxcnc_servicer.held_commands_cancelled == [31])

    def test_stop_of_a_client_that_left_is_not_cancelled_after_the_grace_time(
        self, start_bridge, linuxcnc_servicer
    ):
        """The connection is over and forgotten; the stop runs on to its answer."""
        bridge = start_bridge(peer_end_unary_grace_seconds=0.2)
        linuxcnc_servicer.hold_commands.set()
        raw_connection = open_raw_connection(bridge)
        send_start(raw_connection, 1, SEND_COMMAND_METHOD, estop_command(serial=32))
        assert linuxcnc_servicer.command_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
        raw_connection.close()

        # The connection does not wait for the stop beyond the grace time.
        assert wait_until(lambda: not connections_of(bridge), PROMPT_SECONDS)
        assert wait_until(lambda: bridge_thread_names_of_connections() == [], PROMPT_SECONDS)
        time.sleep(0.2)
        assert stops_in_flight_of(bridge) == 1
        linuxcnc_servicer.release_blocked_waits.set()
        assert wait_until(lambda: stops_in_flight_of(bridge) == 0)
        assert linuxcnc_servicer.held_commands_cancelled == []

    def test_stop_waiting_for_a_command_thread_survives_the_end_of_its_connection(
        self, no_threads_left_behind
    ):
        """
        Every thread of the server's command pool is busy, so a stop sent
        through the bridge waits in gRPC's queue, where a cancelled call is
        dropped before its handler runs. The page goes away and the grace
        time passes: the stop must still reach its handler when a thread is
        free. A command that is not a stop, sent with it, is cancelled as
        before and never runs.
        """
        with stop_queued_behind_busy_command_threads() as (servicer, bridge, raw_connection):
            raw_connection.close()
            assert wait_until(lambda: not connections_of(bridge), PROMPT_SECONDS)
            # Well past the grace time, and still not started.
            time.sleep(0.3)
            assert QUEUED_STOP_SERIAL not in servicer.received_command_serials

            servicer.release_blocked_waits.set()
            assert wait_until(lambda: QUEUED_STOP_SERIAL in servicer.received_command_serials)
            assert wait_until(lambda: stops_in_flight_of(bridge) == 0)
            assert QUEUED_STOP_SERIAL not in servicer.held_commands_cancelled
            assert QUEUED_COMMAND_SERIAL not in servicer.received_command_serials

    def test_a_warning_is_logged_every_thousand_stops_in_flight(
        self, no_threads_left_behind, monkeypatch, caplog
    ):
        """
        Stops in flight are not bounded; each time their number reaches a
        multiple of `STOPS_IN_FLIGHT_WARNING_STEP` (3 here) above the last
        one warned about, one WARNING. Their answers warn about nothing.
        """
        monkeypatch.setattr(websocket_bridge, "STOPS_IN_FLIGHT_WARNING_STEP", 3)
        with caplog.at_level("WARNING", logger=websocket_bridge.__name__):
            with stop_queued_behind_busy_command_threads() as (
                servicer, bridge, raw_connection
            ):
                for call_id in range(3, 9):
                    send_start(
                        raw_connection, call_id, SEND_COMMAND_METHOD,
                        estop_command(serial=QUEUED_STOP_SERIAL + call_id),
                    )
                assert wait_until(lambda: stops_in_flight_of(bridge) == 7)
                in_flight_warnings = [
                    record.getMessage() for record in caplog.records
                    if "are not answered yet" in record.getMessage()
                ]
                assert [warning.split(" ")[0] for warning in in_flight_warnings] == ["3", "6"]
                servicer.release_blocked_waits.set()
                assert wait_until(lambda: stops_in_flight_of(bridge) == 0)
        in_flight_warnings = [
            record.getMessage() for record in caplog.records
            if "are not answered yet" in record.getMessage()
        ]
        assert len(in_flight_warnings) == 2

    def test_the_warning_is_rearmed_only_a_whole_step_below(self, monkeypatch, caplog):
        """
        A number of stops in flight that goes up and down around a multiple
        does not warn at every answer; once it is a whole step below the
        last warning, the next multiple warns again. (A bridge that was
        never started, and stand-ins for the gRPC calls.)
        """
        monkeypatch.setattr(websocket_bridge, "STOPS_IN_FLIGHT_WARNING_STEP", 3)
        bridge = WebSocketBridge("127.0.0.1:1", "127.0.0.1", 0)

        class StopCallStandIn:
            def add_done_callback(self, callback):
                self.end = callback

        stops_in_flight = []

        def add_stops(count):
            for _ in range(count):
                stop_call = StopCallStandIn()
                bridge.watch_stop_in_flight(stop_call)
                stops_in_flight.append(stop_call)

        def answer_stops(count):
            for _ in range(count):
                stops_in_flight.pop().end(None)

        def warned_counts():
            return [
                int(record.getMessage().split(" ")[0]) for record in caplog.records
                if "are not answered yet" in record.getMessage()
            ]

        with caplog.at_level("WARNING", logger=websocket_bridge.__name__):
            add_stops(3)
            assert warned_counts() == [3]
            # Around the multiple: no new warning.
            answer_stops(1)
            add_stops(1)
            answer_stops(2)
            add_stops(2)
            assert warned_counts() == [3]
            add_stops(3)
            assert warned_counts() == [3, 6]
            answer_stops(1)
            add_stops(1)
            assert warned_counts() == [3, 6]
            # 6 -> 3, a whole step below 6: 6 warns again.
            answer_stops(3)
            add_stops(3)
            assert warned_counts() == [3, 6, 6]
            # Down to 0: 3 warns again.
            answer_stops(6)
            add_stops(3)
            assert warned_counts() == [3, 6, 6, 3]
        assert bridge._stops_in_flight_warned_at == 3

    def test_a_log_handler_that_raises_leaves_no_answered_stop_in_flight(self, monkeypatch):
        """
        The stop's done callback is added before the WARNING is logged: a
        log handler that raises cannot leave an answered stop counted as in
        flight, which close() would wait for until its stop answer time ran
        out. (A bridge that was never started, and a stand-in for a gRPC
        call that is over already, whose callback runs at once.)
        """
        monkeypatch.setattr(websocket_bridge, "STOPS_IN_FLIGHT_WARNING_STEP", 1)
        bridge = WebSocketBridge("127.0.0.1:1", "127.0.0.1", 0)

        class AnsweredStopCall:
            def add_done_callback(self, callback):
                callback(self)

        class RaisingHandler(logging.Handler):
            def emit(self, record):
                raise RuntimeError("the log handler failed")

        raising_handler = RaisingHandler(level=logging.WARNING)
        bridge_logger = logging.getLogger(websocket_bridge.__name__)
        bridge_logger.addHandler(raising_handler)
        try:
            with pytest.raises(RuntimeError, match="the log handler failed"):
                bridge.watch_stop_in_flight(AnsweredStopCall())
        finally:
            bridge_logger.removeHandler(raising_handler)
        assert stops_in_flight_of(bridge) == 0

    def test_close_waits_for_a_stop_that_waits_for_a_command_thread(
        self, no_threads_left_behind
    ):
        """
        close() ends by closing the channel, which cancels what is in flight.
        A stop still waiting for a thread of the command pool would be
        dropped by that, so close() waits for the stops first.
        """
        with stop_queued_behind_busy_command_threads() as (servicer, bridge, raw_connection):
            closing_thread = threading.Thread(target=bridge.close, name="test-closer")
            closing_thread.start()
            try:
                assert wait_for_close_code(raw_connection) == 1001
                # Past the grace time for the connection's unary calls.
                closing_thread.join(0.6)
                assert closing_thread.is_alive(), "close() did not wait for the stop"
                assert QUEUED_STOP_SERIAL not in servicer.received_command_serials

                servicer.release_blocked_waits.set()
                closing_thread.join(PROMPT_SECONDS)
                assert not closing_thread.is_alive()
            finally:
                servicer.release_blocked_waits.set()
                closing_thread.join(STEP_TIMEOUT_SECONDS)
            assert QUEUED_STOP_SERIAL in servicer.received_command_serials
            assert QUEUED_STOP_SERIAL not in servicer.held_commands_cancelled
            assert QUEUED_COMMAND_SERIAL not in servicer.received_command_serials

    def test_close_does_not_wait_for_a_stop_without_end(
        self, start_bridge, linuxcnc_servicer, monkeypatch, caplog
    ):
        """A server that never answers a stop does not keep close() from returning."""
        monkeypatch.setattr(websocket_bridge, "STOP_ANSWER_WAIT_SECONDS", 0.5)
        bridge = start_bridge(peer_end_unary_grace_seconds=0.1)
        linuxcnc_servicer.hold_commands.set()
        with open_raw_connection(bridge) as raw_connection:
            send_start(raw_connection, 1, SEND_COMMAND_METHOD, estop_command(serial=33))
            assert linuxcnc_servicer.command_received.acquire(timeout=STEP_TIMEOUT_SECONDS)

            close_began_at = time.monotonic()
            with caplog.at_level("WARNING", logger=websocket_bridge.logger.name):
                bridge.close()
            seconds_to_close = time.monotonic() - close_began_at
        assert 0.5 <= seconds_to_close < PROMPT_SECONDS
        assert "1 stop(s) sent through the WebSocket bridge had no answer" in caplog.text
        # Closing the channel cancelled it. The server learns of the cancel
        # on its own time: the handler is let go only once it has.
        assert wait_until(lambda: 33 in linuxcnc_servicer.command_rpcs_ended)
        linuxcnc_servicer.release_blocked_waits.set()
        assert wait_until(lambda: linuxcnc_servicer.held_commands_cancelled == [33])

    def test_stop_answer_wait_covers_two_waits_of_linuxcnc(self):
        # The message being written ahead of a stop and the stop's own: 5 s
        # each with a task that does not answer (see STOP_ANSWER_WAIT_SECONDS).
        assert websocket_bridge.STOP_ANSWER_WAIT_SECONDS == 12.0
        assert websocket_bridge.STOP_ANSWER_WAIT_SECONDS > 2 * 5.0

    def test_cancel_frame_wins_over_the_grace_time(self, bridge, linuxcnc_servicer):
        raw_connection = open_raw_connection(bridge)
        start_held_status_call(raw_connection, 2, linuxcnc_servicer)

        send_cancel(raw_connection, 2)
        raw_connection.close()

        assert linuxcnc_servicer.held_status_cancelled.wait(PROMPT_SECONDS)


class TestReservedCapacity:
    def test_send_command_is_answered_while_streams_and_waits_fill_the_bridge(
        self, real_server_bridge
    ):
        """
        Six pages ask for 24 streams and WaitCompletes, each as many as one
        connection may have, more than the bridge forwards. A stop from a
        seventh page and from a native gRPC client must still be answered at
        once.
        """
        servicer, bridge, grpc_target = real_server_bridge
        assert MAX_LONG_RUNNING_CALLS_PER_CONNECTION == 4
        greedy_connections = [open_raw_connection(bridge) for _ in range(6)]
        frames_of_greedy_connections = []

        def collect_frames(raw_connection):
            with contextlib.suppress(ConnectionClosed, TimeoutError):
                while True:
                    frames_of_greedy_connections.append(receive_frame(raw_connection))

        collectors = [
            threading.Thread(target=collect_frames, args=(raw_connection,), name="test-collector")
            for raw_connection in greedy_connections
        ]
        try:
            for raw_connection in greedy_connections:
                for call_id in range(1, 3):
                    send_start(
                        raw_connection, call_id, STREAM_STATUS_METHOD,
                        linuxcnc_pb2.StreamStatusRequest(interval_ms=20),
                    )
                for call_id in range(11, 13):
                    send_start(
                        raw_connection, call_id, WAIT_COMPLETE_METHOD, blocking_wait_request()
                    )
            for collector in collectors:
                collector.start()

            def refused_call_count():
                return sum(
                    server_frame.WhichOneof("kind") == "end"
                    and server_frame.end.status_code
                    == status_code_number(grpc.StatusCode.RESOURCE_EXHAUSTED)
                    for server_frame in list(frames_of_greedy_connections)
                )

            # 24 asked for, 13 forwarded, 11 refused.
            long_running_limit = DEFAULT_LONG_RUNNING_LIMIT
            assert wait_until(
                lambda: refused_call_count() == 24 - long_running_limit, PROMPT_SECONDS
            )

            with open_raw_connection(bridge) as stopping_connection:
                stop_sent_at = time.monotonic()
                send_start(stopping_connection, 1, SEND_COMMAND_METHOD, estop_command(serial=77))
                stop_frames = receive_frames_until_end(stopping_connection, 1)
                assert time.monotonic() - stop_sent_at < PROMPT_SECONDS
            assert frame_kinds(stop_frames) == ["message", "end"]
            assert stop_frames[-1].end.status_code == 0

            with grpc.insecure_channel(grpc_target) as native_channel:
                native_response = linuxcnc_pb2_grpc.LinuxCNCServiceStub(native_channel).SendCommand(
                    estop_command(serial=78), timeout=PROMPT_SECONDS
                )
            assert native_response.status == linuxcnc_pb2.RCS_DONE
            assert sorted(servicer.received_command_serials) == [77, 78]
            assert refused_call_count() == 24 - long_running_limit
            refusal_messages = {
                server_frame.end.status_message
                for server_frame in frames_of_greedy_connections
                if server_frame.WhichOneof("kind") == "end"
            }
            assert all(
                f"the limit is {long_running_limit}" in message for message in refusal_messages
            )
        finally:
            for raw_connection in greedy_connections:
                with contextlib.suppress(Exception):
                    raw_connection.close()
            for collector in collectors:
                if collector.ident is not None:
                    collector.join(STEP_TIMEOUT_SECONDS)

    def test_more_waits_than_the_bridge_forwards_do_not_keep_a_stop_from_being_answered(
        self, real_server_bridge
    ):
        servicer, bridge, _ = real_server_bridge
        # One connection may have 4, so the waits come from five of them: 20
        # asked for, 13 forwarded.
        with contextlib.ExitStack() as open_connections:
            waiting_connections = [
                open_connections.enter_context(open_raw_connection(bridge)) for _ in range(5)
            ]
            raw_connection = waiting_connections[0]
            for waiting_connection in waiting_connections:
                for call_id in range(1, MAX_LONG_RUNNING_CALLS_PER_CONNECTION + 1):
                    send_start(
                        waiting_connection, call_id, WAIT_COMPLETE_METHOD,
                        blocking_wait_request(),
                    )
            for _ in range(DEFAULT_LONG_RUNNING_LIMIT):
                assert servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)

            stop_sent_at = time.monotonic()
            send_start(raw_connection, 100, SEND_COMMAND_METHOD, estop_command(serial=5))
            stop_frames = [
                server_frame
                for server_frame in receive_frames_until_end(raw_connection, 100)
                if server_frame.call_id == 100
            ]

            assert time.monotonic() - stop_sent_at < PROMPT_SECONDS
            assert frame_kinds(stop_frames) == ["message", "end"]
            # No more than the limit ever reached the server.
            assert not servicer.blocked_wait_started.acquire(timeout=0.2)

    def test_stop_finds_a_worker_while_waits_and_slow_short_calls_fill_the_bridge(
        self, real_server_bridge
    ):
        """
        WaitCompletes and short calls whose handlers do not return (a
        ReadFile on storage that does not answer) fill every place the
        bridge has. A stop through the bridge and one on the gRPC port must
        still find a worker: they run in the server's command pool.
        """
        servicer, bridge, grpc_target = real_server_bridge
        servicer.hold_status.set()
        with contextlib.ExitStack() as open_connections:
            # One connection may have 4 WaitCompletes, so 13 take four.
            busy_connections = [
                open_connections.enter_context(open_raw_connection(bridge)) for _ in range(4)
            ]
            busy_connection = busy_connections[0]
            stopping_connection = open_connections.enter_context(open_raw_connection(bridge))
            for wait_number in range(DEFAULT_LONG_RUNNING_LIMIT):
                send_start(
                    busy_connections[wait_number % len(busy_connections)],
                    wait_number + 1, WAIT_COMPLETE_METHOD, blocking_wait_request(),
                )
            for _ in range(DEFAULT_LONG_RUNNING_LIMIT):
                assert servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)
            for call_id in range(101, 109):
                send_start(busy_connection, call_id, GET_STATUS_METHOD)
            for _ in range(bridge.max_short_calls):
                assert servicer.status_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            assert wait_until(
                lambda: waiting_call_count_of(bridge) == 8 - bridge.max_short_calls
            )
            assert DEFAULT_LONG_RUNNING_LIMIT + bridge.max_short_calls < REAL_SERVER_WORKER_COUNT

            send_start(
                stopping_connection, 1, SEND_COMMAND_METHOD, estop_command(serial=77),
                timeout_ms=int(PROMPT_SECONDS * 1000),
            )
            stop_frames = receive_frames_until_end(stopping_connection, 1)
            assert frame_kinds(stop_frames) == ["message", "end"]
            assert stop_frames[-1].end.status_code == 0
            with grpc.insecure_channel(grpc_target) as native_channel:
                native_response = linuxcnc_pb2_grpc.LinuxCNCServiceStub(
                    native_channel
                ).SendCommand(estop_command(serial=78), timeout=PROMPT_SECONDS)
            assert native_response.status == linuxcnc_pb2.RCS_DONE
            assert sorted(servicer.received_command_serials) == [77, 78]
            # No more short calls than the bridge's places reached the server.
            assert not servicer.status_received.acquire(timeout=0)

    def test_long_running_slot_is_free_again_soon_after_its_call_was_cancelled(
        self, start_bridge, monkeypatch
    ):
        """
        Not at once: the handler of a cancelled call holds its worker thread
        until it notices, and the bridge cannot see when that is.
        """
        linger_seconds = 0.5
        monkeypatch.setattr(
            websocket_bridge, "LONG_RUNNING_SLOT_LINGER_SECONDS", linger_seconds
        )
        long_running_limit = 6
        bridge = start_bridge(max_long_running_calls=long_running_limit)
        resource_exhausted = status_code_number(grpc.StatusCode.RESOURCE_EXHAUSTED)
        with open_raw_connection(bridge) as first_connection, \
                open_raw_connection(bridge) as second_connection:
            for call_id in range(1, 5):
                send_start(first_connection, call_id, STREAM_ERRORS_METHOD)
                assert receive_frame(first_connection).WhichOneof("kind") == "headers"
            for call_id in range(1, long_running_limit - 4 + 1):
                send_start(second_connection, call_id, STREAM_ERRORS_METHOD)
                assert receive_frame(second_connection).WhichOneof("kind") == "headers"

            send_start(second_connection, 50, WAIT_COMPLETE_METHOD, blocking_wait_request())
            refusal = receive_frame(second_connection)
            assert refusal.end.status_code == resource_exhausted
            assert "WaitComplete" in refusal.end.status_message

            send_cancel(first_connection, 1)
            assert receive_frame(first_connection).WhichOneof("kind") == "end"
            cancelled_at = time.monotonic()
            send_start(second_connection, 51, STREAM_ERRORS_METHOD)
            answer_right_after = receive_frame(second_connection)
            if time.monotonic() - cancelled_at < linger_seconds:
                assert answer_right_after.end.status_code == resource_exhausted

            time.sleep(max(0.0, cancelled_at + linger_seconds + 0.1 - time.monotonic()))
            send_start(second_connection, 52, STREAM_ERRORS_METHOD)
            assert receive_frame(second_connection).WhichOneof("kind") == "headers"

    def test_cancelled_streams_started_over_and_over_do_not_take_every_worker(
        self, real_server_bridge
    ):
        """
        Clients that start a stream and cancel it, again and again, as fast
        as they can. However fast: the handlers that have not noticed yet
        and the streams running never add up to more than the bridge's limit,
        so the server's other workers stay free for a stop.
        """
        servicer, bridge, grpc_target = real_server_bridge
        stop_cycling = threading.Event()

        def start_and_cancel_streams():
            with open_raw_connection(bridge) as raw_connection:
                for call_id in itertools.count(1):
                    if stop_cycling.is_set():
                        return
                    send_start(raw_connection, call_id, STREAM_ERRORS_METHOD)
                    while True:
                        server_frame = receive_frame(raw_connection)
                        if server_frame.WhichOneof("kind") == "headers":
                            send_cancel(raw_connection, call_id)
                        elif server_frame.WhichOneof("kind") == "end":
                            break

        cycling_threads = [
            threading.Thread(target=start_and_cancel_streams, name="test-cycler")
            for _ in range(6)
        ]
        for cycling_thread in cycling_threads:
            cycling_thread.start()
        try:
            time.sleep(0.5)
            with grpc.insecure_channel(grpc_target) as native_channel:
                native_stub = linuxcnc_pb2_grpc.LinuxCNCServiceStub(native_channel)
                slowest_stop_seconds = 0.0
                for serial in range(1, 21):
                    stop_sent_at = time.monotonic()
                    native_stub.SendCommand(estop_command(serial=serial), timeout=PROMPT_SECONDS)
                    slowest_stop_seconds = max(
                        slowest_stop_seconds, time.monotonic() - stop_sent_at
                    )
                    time.sleep(0.02)
            # The mock's handler notices a cancel after up to 0.1 s; a stop
            # that had to wait for one would take about that long.
            assert slowest_stop_seconds < 0.05
        finally:
            stop_cycling.set()
            for cycling_thread in cycling_threads:
                cycling_thread.join(STEP_TIMEOUT_SECONDS)

    def test_commands_have_a_limit_of_their_own_which_never_refuses_a_stop(
        self, start_bridge, linuxcnc_servicer, monkeypatch
    ):
        monkeypatch.setattr(websocket_bridge, "MAX_COMMANDS_PER_CONNECTION", 2, raising=False)
        bridge = start_bridge()
        linuxcnc_servicer.hold_commands.set()
        with open_raw_connection(bridge) as raw_connection:
            for call_id in (1, 2):
                send_start(
                    raw_connection, call_id, SEND_COMMAND_METHOD,
                    machine_on_command(serial=call_id),
                )
                assert linuxcnc_servicer.command_received.acquire(timeout=STEP_TIMEOUT_SECONDS)

            send_start(raw_connection, 3, SEND_COMMAND_METHOD, machine_on_command(serial=3))
            refusal = receive_frame(raw_connection)
            assert refusal.call_id == 3
            assert refusal.end.status_code == status_code_number(
                grpc.StatusCode.RESOURCE_EXHAUSTED
            )
            assert "SendCommand" in refusal.end.status_message
            # A request that does not decode is not a stop.
            send_start(raw_connection, 4, SEND_COMMAND_METHOD, EncodedRequest(b"\xff"))
            undecodable_refusal = receive_frame(raw_connection)
            assert undecodable_refusal.call_id == 4
            assert undecodable_refusal.end.status_code == status_code_number(
                grpc.StatusCode.RESOURCE_EXHAUSTED
            )
            # A stop is forwarded at the limit, and counted like any command.
            send_start(raw_connection, 5, SEND_COMMAND_METHOD, estop_command(serial=5))
            assert linuxcnc_servicer.command_received.acquire(timeout=STEP_TIMEOUT_SECONDS)
            # Other calls are counted apart from the commands.
            send_start(raw_connection, 6, GET_STATUS_METHOD)
            assert frame_kinds(receive_frames_until_end(raw_connection, 6)) == ["message", "end"]

            linuxcnc_servicer.release_blocked_waits.set()
            frames_by_call_id = answers_by_call_id(raw_connection, 3)
            assert frames_by_call_id[5][-1].end.status_code == 0
        assert linuxcnc_servicer.received_command_serials == [1, 2, 5]

    def test_limits_on_calls(self):
        assert websocket_bridge.MAX_COMMANDS_PER_CONNECTION == 256
        assert websocket_bridge.DEFAULT_MAX_SHORT_CALLS == 3
        assert websocket_bridge.MAX_LONG_RUNNING_CALLS_PER_CONNECTION == 4
        # The real server's StreamErrors looks for a cancel every 0.25 s.
        assert websocket_bridge.LONG_RUNNING_SLOT_LINGER_SECONDS > 0.25

    def test_connection_limit_refuses_the_handshake_with_503(
        self, start_bridge, monkeypatch, caplog
    ):
        monkeypatch.setattr(websocket_bridge, "DEFAULT_MAX_CONNECTIONS", 2, raising=False)
        bridge = start_bridge()
        with open_raw_connection(bridge), open_raw_connection(bridge) as second_connection:
            with caplog.at_level("WARNING", logger=websocket_bridge.logger.name):
                with pytest.raises(InvalidHandshake) as refusal:
                    open_raw_connection(bridge, open_timeout=PROMPT_SECONDS)
            assert refusal.value.response.status_code == 503
            assert "refusing a connection" in caplog.text

            # The two that are open are not affected.
            send_start(second_connection, 1, GET_STATUS_METHOD)
            assert frame_kinds(receive_frames_until_end(second_connection, 1)) == [
                "message", "end",
            ]

        # A place is free again once a connection has gone.
        def connects():
            try:
                with open_raw_connection(bridge, open_timeout=PROMPT_SECONDS):
                    return True
            except InvalidHandshake:
                return False

        assert wait_until(connects)

    def test_bridge_limits_are_well_below_a_file_descriptor_limit(self):
        # Measured: a connection takes 4 descriptors with websockets 17 and 1
        # with 16, before any call.
        assert websocket_bridge.DEFAULT_MAX_LONG_RUNNING_CALLS == DEFAULT_LONG_RUNNING_LIMIT
        assert websocket_bridge.DEFAULT_MAX_CONNECTIONS == 64
        assert websocket_bridge.DEFAULT_MAX_CONNECTIONS * 4 <= 1024 // 2


class TestAccepting:
    def test_accepting_resumes_after_accept_fails(self, start_bridge, monkeypatch, caplog):
        """As when the process is out of file descriptors for a while."""
        monkeypatch.setattr(websocket_bridge, "ACCEPT_RETRY_PAUSE_SECONDS", 0.05, raising=False)
        bridge = start_bridge()
        failures_left = [3]
        real_accept = socket.socket.accept

        def accept_failing_at_first(listening_socket):
            if failures_left[0] > 0 and listening_socket.getsockname()[1] == bridge.bound_port:
                failures_left[0] -= 1
                raise OSError(errno.EMFILE, "Too many open files")
            return real_accept(listening_socket)

        monkeypatch.setattr(socket.socket, "accept", accept_failing_at_first)

        with caplog.at_level("ERROR", logger=websocket_bridge.logger.name):
            with WebSocketClient(bridge_url(bridge), open_timeout=5) as websocket_client:
                LinuxCNCWebSocketStub(websocket_client).GetStatus(linuxcnc_pb2.GetStatusRequest())

        assert failures_left == [0]
        # Said once, at error level, not once per attempt.
        assert caplog.text.count("accepting a connection failed") == 1
        assert "Too many open files" in caplog.text
        assert "websocket-bridge" in bridge_thread_names()

    def test_accepted_sockets_block_whatever_the_listening_socket_does(self, bridge):
        """`websockets` 16 reads with a plain recv(), which needs a blocking socket."""
        with open_raw_connection(bridge) as raw_connection:
            time.sleep(0.2)  # an idle moment, in which a non-blocking recv would fail
            send_start(raw_connection, 1, GET_STATUS_METHOD)
            assert frame_kinds(receive_frames_until_end(raw_connection, 1)) == [
                "message", "end",
            ]


def a_free_port():
    with socket.create_server(("127.0.0.1", 0)) as port_finder:
        return port_finder.getsockname()[1]


class TestStartAndCloseWhenInterrupted:
    @pytest.mark.parametrize("failing_registration", ["listening socket", "wake socket"])
    def test_accepting_watches_both_sockets_after_a_registration_failed(
        self, grpc_backend, monkeypatch, failing_registration
    ):
        monkeypatch.setattr(websocket_bridge, "ACCEPT_RETRY_PAUSE_SECONDS", 0.05)
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        failures_left = [1]

        class SelectorFailingOnce(selectors.DefaultSelector):
            def register(self, file_object, events, data=None):
                failing_socket = (
                    bridge._listening_socket if failing_registration == "listening socket"
                    else bridge._accept_wake_receiver
                )
                if (
                    failures_left[0]
                    and failing_socket is not None
                    and file_object is failing_socket
                ):
                    failures_left[0] -= 1
                    raise OSError(errno.ENOMEM, "Cannot allocate memory")
                return super().register(file_object, events, data)

        monkeypatch.setattr(selectors, "DefaultSelector", SelectorFailingOnce)
        bridge.start()
        assert wait_until(lambda: failures_left == [0])

        with WebSocketClient(bridge_url(bridge), open_timeout=5) as websocket_client_under_test:
            LinuxCNCWebSocketStub(websocket_client_under_test).GetStatus(
                linuxcnc_pb2.GetStatusRequest()
            )
        # The wake byte of close() reaches the accepting thread.
        assert outcome_within(STEP_TIMEOUT_SECONDS, bridge.close)[0] == "returned"
        assert bridge_thread_names() == []

    def test_close_interrupted_while_ending_connections_is_finished_by_the_next_close(
        self, grpc_backend, monkeypatch
    ):
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        bridge.start()
        dispatcher_thread = bridge._dispatcher_thread
        real_close_connections = bridge._close_connections
        interruptions_left = [1]

        def close_connections_interrupted_once(connections):
            if interruptions_left[0]:
                interruptions_left[0] -= 1
                raise KeyboardInterrupt
            real_close_connections(connections)

        monkeypatch.setattr(bridge, "_close_connections", close_connections_interrupted_once)
        with WebSocketClient(bridge_url(bridge)) as websocket_client_under_test:
            stub = LinuxCNCWebSocketStub(websocket_client_under_test)
            stub.GetStatus(linuxcnc_pb2.GetStatusRequest())

            with pytest.raises(KeyboardInterrupt):
                bridge.close()
            # Told to stop although the connections were not dealt with.
            dispatcher_thread.join(STEP_TIMEOUT_SECONDS)
            assert not dispatcher_thread.is_alive()

            # The second close() ends the connection the first one left open.
            assert outcome_within(STEP_TIMEOUT_SECONDS, bridge.close)[0] == "returned"
            with pytest.raises(WebSocketRpcError) as call_error:
                stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=STEP_TIMEOUT_SECONDS)
            assert call_error.value.code is grpc.StatusCode.UNAVAILABLE
        bridge.close()
        assert wait_until(lambda: bridge_thread_names() == [])

    @pytest.mark.parametrize("thread_name", ["websocket-bridge-dispatcher", "websocket-bridge"])
    @pytest.mark.parametrize("launched", ["after the rollback", "after a later start"])
    def test_thread_launched_by_an_interrupted_start_ends_by_itself(
        self, grpc_backend, monkeypatch, thread_name, launched
    ):
        """
        Thread.start() can be interrupted after the thread was launched and
        before it was marked as started; the thread then runs late.
        """
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        real_thread_start = threading.Thread.start
        interrupted_threads = []

        def start_interrupted_once(thread):
            if thread.name == thread_name and not interrupted_threads:
                interrupted_threads.append(thread)
                raise KeyboardInterrupt
            real_thread_start(thread)

        try:
            with monkeypatch.context() as patched:
                patched.setattr(threading.Thread, "start", start_interrupted_once)
                with pytest.raises(KeyboardInterrupt):
                    bridge.start()
            late_thread = interrupted_threads[0]
            if launched == "after a later start":
                bridge.start()
            real_thread_start(late_thread)
            late_thread.join(STEP_TIMEOUT_SECONDS)
            assert not late_thread.is_alive()

            if launched == "after a later start":
                assert bridge_thread_names() == [
                    "websocket-bridge", "websocket-bridge-dispatcher",
                ]
                with WebSocketClient(bridge_url(bridge)) as websocket_client_under_test:
                    LinuxCNCWebSocketStub(websocket_client_under_test).GetStatus(
                        linuxcnc_pb2.GetStatusRequest()
                    )
        finally:
            bridge.close()
        assert bridge_thread_names() == []

    @pytest.mark.parametrize("failing_step", ["callable table", "thread construction"])
    def test_start_that_fails_after_binding_closes_every_descriptor(
        self, grpc_backend, monkeypatch, failing_step
    ):
        free_port = a_free_port()
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", free_port)
        wake_socket_pairs = []
        real_socketpair = socket.socketpair

        def recorded_socketpair(*arguments):
            socket_pair = real_socketpair(*arguments)
            wake_socket_pairs.append(socket_pair)
            return socket_pair

        class MethodTableThatFails(dict):
            def items(self):
                raise RuntimeError("building the callable table failed")

        real_thread_class = threading.Thread

        def thread_that_cannot_be_built(*arguments, **options):
            if options.get("name") == "websocket-bridge-dispatcher":
                raise RuntimeError("building a thread failed")
            return real_thread_class(*arguments, **options)

        with monkeypatch.context() as patched:
            patched.setattr(socket, "socketpair", recorded_socketpair)
            if failing_step == "callable table":
                patched.setattr(
                    bridge, "is_server_stream_by_method",
                    MethodTableThatFails(bridge.is_server_stream_by_method),
                )
            else:
                patched.setattr(threading, "Thread", thread_that_cannot_be_built)
            with pytest.raises(RuntimeError, match="failed") as start_failure:
                bridge.start()

        # `start_failure` keeps the failed frame alive: what it held must be
        # closed, not just unreferenced.
        assert start_failure.value is not None
        # The bridge's wake pair, and in `websockets` 17 the library's own.
        assert wake_socket_pairs
        assert [
            opened_socket.fileno()
            for socket_pair in wake_socket_pairs
            for opened_socket in socket_pair
        ] == [-1] * (2 * len(wake_socket_pairs))
        with socket.create_server(("127.0.0.1", free_port)):
            pass
        assert bridge.channel is None
        assert bridge.bound_port is None

        bridge.start()
        try:
            with WebSocketClient(bridge_url(bridge)) as websocket_client_under_test:
                LinuxCNCWebSocketStub(websocket_client_under_test).GetStatus(
                    linuxcnc_pb2.GetStatusRequest()
                )
        finally:
            bridge.close()
        assert bridge_thread_names() == []


class TestBindBeforeStart:
    """bind() takes the port without accepting; start() then accepts."""

    def test_bind_takes_the_port_and_starts_no_thread(self, grpc_backend):
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        try:
            bridge.bind()

            bound_port = bridge.bound_port
            assert bound_port
            assert bridge_thread_names() == []
            assert bridge.channel is None
            # The port is taken: nobody else can have it.
            with pytest.raises(OSError):
                socket.create_server(("127.0.0.1", bound_port)).close()

            bridge.start()
            assert bridge.bound_port == bound_port
            with WebSocketClient(bridge_url(bridge)) as websocket_client_under_test:
                LinuxCNCWebSocketStub(websocket_client_under_test).GetStatus(
                    linuxcnc_pb2.GetStatusRequest()
                )
        finally:
            bridge.close()
        assert bridge_thread_names() == []

    def test_client_that_connects_before_start_is_served_after_it(
        self, grpc_backend, linuxcnc_servicer
    ):
        """Between bind() and start() a client waits; its stop is not lost."""
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        call_outcome = []

        def connect_and_stop():
            try:
                with WebSocketClient(
                    bridge_url(bridge), open_timeout=STEP_TIMEOUT_SECONDS
                ) as early_client:
                    call_outcome.append(
                        LinuxCNCWebSocketStub(early_client).SendCommand(
                            estop_command(serial=7), timeout=STEP_TIMEOUT_SECONDS
                        )
                    )
            except Exception as failure:
                call_outcome.append(failure)

        try:
            bridge.bind()
            early_client_thread = threading.Thread(target=connect_and_stop, name="test-early")
            early_client_thread.start()
            # Nothing accepts it yet.
            early_client_thread.join(0.3)
            assert early_client_thread.is_alive()
            assert linuxcnc_servicer.received_command_serials == []

            bridge.start()
            early_client_thread.join(STEP_TIMEOUT_SECONDS)
            assert not early_client_thread.is_alive()
        finally:
            bridge.close()
        (command_response,) = call_outcome
        assert isinstance(command_response, linuxcnc_pb2.CommandResponse), command_response
        assert linuxcnc_servicer.received_command_serials == [7]

    def test_bind_to_a_port_in_use_fails_and_leaves_nothing_open(
        self, grpc_backend, monkeypatch
    ):
        wake_socket_pairs = []
        real_socketpair = socket.socketpair

        def recorded_socketpair(*arguments):
            socket_pair = real_socketpair(*arguments)
            wake_socket_pairs.append(socket_pair)
            return socket_pair

        with socket.create_server(("127.0.0.1", 0)) as port_holder:
            busy_port = port_holder.getsockname()[1]
            bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", busy_port)
            with monkeypatch.context() as patched:
                patched.setattr(socket, "socketpair", recorded_socketpair)
                with pytest.raises(OSError):
                    bridge.bind()
            assert bridge.bound_port is None
            assert bridge.channel is None
            assert bridge_thread_names() == []
            assert all(
                opened_socket.fileno() == -1
                for socket_pair in wake_socket_pairs
                for opened_socket in socket_pair
            )
            # start() tries the port itself and fails the same way.
            with pytest.raises(OSError):
                bridge.start()
            assert bridge_thread_names() == []
        # Once the port is free the same bridge binds and starts.
        try:
            bridge.bind()
            bridge.start()
            assert bridge.bound_port == busy_port
        finally:
            bridge.close()
        assert bridge_thread_names() == []

    def test_close_gives_back_a_port_that_was_only_bound(self, grpc_backend):
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        bridge.bind()
        bound_port = bridge.bound_port

        bridge.close()

        with socket.create_server(("127.0.0.1", bound_port)):
            pass
        assert bridge_thread_names() == []
        with pytest.raises(RuntimeError, match="has been closed"):
            bridge.bind()
        with pytest.raises(RuntimeError, match="has been closed"):
            bridge.start()
        bridge.close()  # a second close does nothing

    def test_bind_is_refused_once_bound_or_started(self, grpc_backend):
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        try:
            bridge.bind()
            with pytest.raises(RuntimeError, match="already been bound"):
                bridge.bind()
            bridge.start()
            with pytest.raises(RuntimeError, match="already been bound"):
                bridge.bind()
            with pytest.raises(RuntimeError, match="already been started"):
                bridge.start()
            with WebSocketClient(bridge_url(bridge)) as websocket_client_under_test:
                LinuxCNCWebSocketStub(websocket_client_under_test).GetStatus(
                    linuxcnc_pb2.GetStatusRequest()
                )
        finally:
            bridge.close()

    def test_start_that_fails_after_bind_gives_the_port_back(self, grpc_backend, monkeypatch):
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        bridge.bind()
        bound_port = bridge.bound_port

        def channel_that_cannot_be_made(*arguments, **options):
            raise RuntimeError("no channel")

        try:
            with monkeypatch.context() as patched:
                patched.setattr(
                    websocket_bridge.grpc, "insecure_channel", channel_that_cannot_be_made
                )
                with pytest.raises(RuntimeError, match="no channel"):
                    bridge.start()
            assert bridge.bound_port is None
            assert bridge_thread_names() == []
            with socket.create_server(("127.0.0.1", bound_port)):
                pass
            # Undone completely: the bridge binds and starts again.
            bridge.bind()
            bridge.start()
            with WebSocketClient(bridge_url(bridge)) as websocket_client_under_test:
                LinuxCNCWebSocketStub(websocket_client_under_test).GetStatus(
                    linuxcnc_pb2.GetStatusRequest()
                )
        finally:
            bridge.close()
        assert bridge_thread_names() == []


class OwnerRecordingLock:
    """A lock that says which thread holds it and which threads have asked for it."""

    def __init__(self):
        self._lock = threading.Lock()
        self.owner = None
        self.threads_that_asked = set()

    def __enter__(self):
        self.threads_that_asked.add(threading.current_thread().name)
        self._lock.acquire()
        self.owner = threading.current_thread()
        return self

    def __exit__(self, *exception_details):
        self.owner = None
        self._lock.release()


class TestStartAndCloseOwnTheDescriptors:
    def test_close_during_a_failed_start_waits_for_its_rollback(
        self, grpc_backend, monkeypatch
    ):
        """Only one of them closes the descriptors, never both."""
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        bridge._close_lock = OwnerRecordingLock()
        real_thread_start = threading.Thread.start
        real_close_what_start_acquired = bridge._close_what_start_acquired
        closing_thread = threading.Thread(target=bridge.close, name="test-closer")
        rollback_owned_the_descriptors = []

        def start_closing_then_fail(thread):
            if thread.name != "websocket-bridge":
                real_thread_start(thread)
                return
            real_thread_start(closing_thread)
            assert wait_until(lambda: "test-closer" in bridge._close_lock.threads_that_asked)
            raise RuntimeError("can't start new thread")

        def close_what_start_acquired_seen_by_the_test():
            rollback_owned_the_descriptors.append(
                bridge._close_lock.owner is threading.current_thread()
                and not bridge._closing
            )
            real_close_what_start_acquired()

        with monkeypatch.context() as patched:
            patched.setattr(threading.Thread, "start", start_closing_then_fail)
            patched.setattr(
                bridge, "_close_what_start_acquired", close_what_start_acquired_seen_by_the_test
            )
            with pytest.raises(RuntimeError, match="can't start new thread"):
                bridge.start()
            closing_thread.join(STEP_TIMEOUT_SECONDS)

        assert not closing_thread.is_alive()
        assert rollback_owned_the_descriptors == [True]
        assert bridge_thread_names() == []

    @pytest.mark.parametrize("failing_step", ["callable table", "accepting thread start"])
    def test_close_after_an_interrupted_rollback_closes_what_start_opened(
        self, grpc_backend, monkeypatch, failing_step
    ):
        """
        The rollback of a failed start() is interrupted after it closed the
        bridge's wake sender: the bridge still owns the rest, and close()
        closes it.
        """
        free_port = a_free_port()
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", free_port)
        wake_socket_pairs = []
        real_socketpair = socket.socketpair
        opened_channels = []
        channel_close_counts = []
        real_insecure_channel = grpc.insecure_channel

        def recorded_socketpair(*arguments):
            socket_pair = real_socketpair(*arguments)
            wake_socket_pairs.append(socket_pair)
            return socket_pair

        def recorded_channel(*arguments, **options):
            channel = real_insecure_channel(*arguments, **options)
            real_channel_close = channel.close
            channel_close_counts.append(0)

            def counted_close():
                channel_close_counts[-1] += 1
                real_channel_close()

            channel.close = counted_close
            opened_channels.append(channel)
            return channel

        class MethodTableThatFails(dict):
            def items(self):
                raise RuntimeError("building the callable table failed")

        real_thread_start = threading.Thread.start

        def start_any_thread_but_the_accepting_one(thread):
            if thread.name == "websocket-bridge":
                raise RuntimeError("can't start new thread")
            real_thread_start(thread)

        real_socket_close = socket.socket.close
        interruptions_left = [1]

        def close_interrupted_after_the_wake_sender(open_socket):
            real_socket_close(open_socket)
            # The bridge's pair is the last one made: in `websockets` 17 the
            # library makes one of its own first.
            if interruptions_left[0] and open_socket is wake_socket_pairs[-1][1]:
                interruptions_left[0] -= 1
                raise KeyboardInterrupt

        with monkeypatch.context() as patched:
            patched.setattr(socket, "socketpair", recorded_socketpair)
            patched.setattr(grpc, "insecure_channel", recorded_channel)
            if failing_step == "callable table":
                patched.setattr(
                    bridge, "is_server_stream_by_method",
                    MethodTableThatFails(bridge.is_server_stream_by_method),
                )
            else:
                patched.setattr(
                    threading.Thread, "start", start_any_thread_but_the_accepting_one
                )
            patched.setattr(socket.socket, "close", close_interrupted_after_the_wake_sender)
            # `start_failure` keeps the failed frame alive: what it held must
            # be closed, not just unreferenced.
            with pytest.raises(KeyboardInterrupt) as start_failure:
                bridge.start()
        assert start_failure.value is not None
        assert interruptions_left == [0]
        assert channel_close_counts == [0]

        # What is left belongs to close(), not to another start().
        with pytest.raises(RuntimeError, match="call close"):
            bridge.start()
        bridge.close()

        assert channel_close_counts == [1]
        assert [
            opened_socket.fileno()
            for socket_pair in wake_socket_pairs
            for opened_socket in socket_pair
        ] == [-1] * (2 * len(wake_socket_pairs))
        for attribute_name in ("shutdown_watcher", "shutdown_notifier"):
            assert getattr(bridge._websocket_server, attribute_name, None) is None
        with socket.create_server(("127.0.0.1", free_port)):
            pass
        bridge.close()
        assert channel_close_counts == [1]
        assert bridge_thread_names() == []

    def test_rollback_whose_join_is_interrupted_keeps_the_sockets_until_accepting_ends(
        self, grpc_backend, monkeypatch
    ):
        """
        start() fails once the accepting thread runs, and the rollback's join
        of it is interrupted (with is_alive() false, as on CPython 3.12). The
        listening socket stays open until the thread has left select().
        """
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", a_free_port())
        accept_loop_in_select = threading.Event()
        hold_the_accept_loop = threading.Event()
        accept_loop_held = threading.Event()
        let_the_accept_loop_go = threading.Event()

        class SelectorHoldingTheAcceptLoop(selectors.DefaultSelector):
            def select(self, timeout=None):
                is_accept_loop = threading.current_thread().name == "websocket-bridge"
                if is_accept_loop:
                    accept_loop_in_select.set()
                ready = super().select(timeout)
                if is_accept_loop and hold_the_accept_loop.is_set():
                    accept_loop_held.set()
                    assert let_the_accept_loop_go.wait(STEP_TIMEOUT_SECONDS)
                return ready

        real_thread_start = threading.Thread.start
        listening_sockets = []

        def start_accepting_then_interrupt(thread):
            real_thread_start(thread)
            if thread.name != "websocket-bridge":
                return
            listening_sockets.append(bridge._listening_socket)
            # The loop is in select() on the listening socket when start() fails.
            assert accept_loop_in_select.wait(STEP_TIMEOUT_SECONDS)
            hold_the_accept_loop.set()

            def join_interrupted(timeout=None):
                thread.is_alive = lambda: False
                raise KeyboardInterrupt

            thread.join = join_interrupted
            raise KeyboardInterrupt

        filenos_while_held = []

        def watch_the_held_loop():
            if not accept_loop_held.wait(STEP_TIMEOUT_SECONDS):
                return
            filenos_while_held.append(listening_sockets[0].fileno())
            # Time for a rollback that does not wait to close it.
            time.sleep(0.3)
            filenos_while_held.append(listening_sockets[0].fileno())
            let_the_accept_loop_go.set()

        watcher = threading.Thread(target=watch_the_held_loop, name="test-watcher")
        watcher.start()
        try:
            with monkeypatch.context() as patched:
                patched.setattr(selectors, "DefaultSelector", SelectorHoldingTheAcceptLoop)
                patched.setattr(threading.Thread, "start", start_accepting_then_interrupt)
                with pytest.raises(KeyboardInterrupt):
                    bridge.start()
        finally:
            let_the_accept_loop_go.set()
            watcher.join(STEP_TIMEOUT_SECONDS)

        assert len(filenos_while_held) == 2
        assert -1 not in filenos_while_held
        assert listening_sockets[0].fileno() == -1
        # Undone completely: the bridge starts again.
        bridge.start()
        try:
            with WebSocketClient(bridge_url(bridge)) as websocket_client_under_test:
                LinuxCNCWebSocketStub(websocket_client_under_test).GetStatus(
                    linuxcnc_pb2.GetStatusRequest()
                )
        finally:
            bridge.close()
        assert wait_until(lambda: bridge_thread_names() == [])

    def test_close_interrupted_while_the_accepting_thread_still_runs_keeps_its_sockets(
        self, grpc_backend, monkeypatch
    ):
        """
        On CPython 3.12 a join() that is interrupted can leave is_alive()
        false while the thread still runs; this stands in for that.
        """
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        accept_loop_held = threading.Event()
        let_the_accept_loop_go = threading.Event()

        class SelectorHoldingTheAcceptLoop(selectors.DefaultSelector):
            def select(self, timeout=None):
                ready = super().select(timeout)
                if threading.current_thread().name == "websocket-bridge" and bridge._closing:
                    accept_loop_held.set()
                    assert let_the_accept_loop_go.wait(STEP_TIMEOUT_SECONDS)
                return ready

        monkeypatch.setattr(selectors, "DefaultSelector", SelectorHoldingTheAcceptLoop)
        bridge.start()
        accept_thread = bridge._accept_thread
        listening_socket = bridge._listening_socket

        def join_interrupted(timeout=None):
            accept_thread.is_alive = lambda: False
            raise KeyboardInterrupt

        accept_thread.join = join_interrupted
        try:
            with pytest.raises(KeyboardInterrupt):
                bridge.close()
            # Woken by close(), and kept from ending.
            assert accept_loop_held.wait(STEP_TIMEOUT_SECONDS)
            assert listening_socket.fileno() != -1
            assert bridge._listening_socket is listening_socket
        finally:
            del accept_thread.join
            del accept_thread.is_alive
            let_the_accept_loop_go.set()

        assert outcome_within(STEP_TIMEOUT_SECONDS, bridge.close)[0] == "returned"
        assert listening_socket.fileno() == -1
        assert bridge_thread_names() == []

    def test_connection_accepted_while_start_was_undone_gets_no_handler(
        self, grpc_backend, monkeypatch
    ):
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", a_free_port())
        real_thread_start = threading.Thread.start
        started_thread_names = []
        client_socket = None

        def start_accepting_then_interrupt(thread):
            nonlocal client_socket
            started_thread_names.append(thread.name)
            real_thread_start(thread)
            if thread.name != "websocket-bridge":
                return
            acceptor_is_admitting = threading.Event()
            real_start_handler_thread = bridge._start_handler_thread

            def start_handler_thread_seen_by_the_test(*arguments):
                acceptor_is_admitting.set()
                real_start_handler_thread(*arguments)

            bridge._start_handler_thread = start_handler_thread_seen_by_the_test
            client_socket = socket.create_connection(("127.0.0.1", bridge._bound_port))
            # start() still holds the bridge's lock, which admission needs.
            assert acceptor_is_admitting.wait(STEP_TIMEOUT_SECONDS)
            raise KeyboardInterrupt

        try:
            with monkeypatch.context() as patched:
                patched.setattr(threading.Thread, "start", start_accepting_then_interrupt)
                with pytest.raises(KeyboardInterrupt):
                    bridge.start()
            assert "websocket-bridge-connection" not in started_thread_names
            client_socket.settimeout(STEP_TIMEOUT_SECONDS)
            assert client_socket.recv(1) == b""
        finally:
            if client_socket is not None:
                client_socket.close()
            bridge.close()
        assert bridge_thread_names() == []

    def test_close_interrupted_while_closing_the_descriptors_closes_every_one(
        self, grpc_backend, monkeypatch
    ):
        bridge = WebSocketBridge(grpc_backend[1], "127.0.0.1", 0)
        bridge.start()
        listening_socket = bridge._listening_socket
        wake_sockets = (bridge._accept_wake_sender, bridge._accept_wake_receiver)
        websocket_server = bridge._websocket_server
        real_socket_close = socket.socket.close
        interruptions_left = [1]

        def close_interrupted_once(open_socket):
            real_socket_close(open_socket)
            if open_socket is wake_sockets[0] and interruptions_left[0]:
                interruptions_left[0] -= 1
                raise KeyboardInterrupt

        with monkeypatch.context() as patched:
            patched.setattr(socket.socket, "close", close_interrupted_once)
            with pytest.raises(KeyboardInterrupt):
                bridge.close()
        bridge.close()

        assert interruptions_left == [0]
        assert [
            open_socket.fileno() for open_socket in (listening_socket, *wake_sockets)
        ] == [-1, -1, -1]
        for attribute_name in ("shutdown_watcher", "shutdown_notifier"):
            assert getattr(websocket_server, attribute_name, None) is None
        assert bridge_thread_names() == []


class RecordingCondition(threading.Condition):
    """A Condition that notes which threads have waited on it."""

    def __init__(self):
        super().__init__()
        self.threads_that_waited = set()

    def wait(self, timeout=None):
        self.threads_that_waited.add(threading.current_thread().name)
        return super().wait(timeout)


class WebSocketStandIn:
    """What `_BridgeConnection` uses of a `websockets` connection."""

    def __init__(self, queued_write_socket):
        self.socket = queued_write_socket
        self.frames_sent = []
        self._frames_sent_lock = threading.Lock()

    def send(self, encoded_frame):
        self.socket.sendall(encoded_frame)
        with self._frames_sent_lock:
            self.frames_sent.append(websocket_pb2.ServerFrame.FromString(encoded_frame))

    def call_ids_sent(self):
        with self._frames_sent_lock:
            return [server_frame.call_id for server_frame in self.frames_sent]

    def close(self, close_code, close_reason):
        pass


# The stall time of the test connection's writer: much longer than any
# step of a test, so a writer that is held back never gives up.
WRITER_THAT_NEVER_STALLS_SECONDS = 3600.0


@contextlib.contextmanager
def connection_on_a_socket_pair(send_buffer_bytes=1024 * 1024):
    """A `_BridgeConnection` writing to a socket pair whose other end is not read."""
    writing_end, reading_end = tcp_socket_pair()
    queued_write_socket = websocket_bridge.QueuedWriteSocket(
        writing_end, WRITER_THAT_NEVER_STALLS_SECONDS, thread_name="websocket-test-writer"
    )
    bridge_stand_in = types.SimpleNamespace(
        send_buffer_bytes=send_buffer_bytes,
        max_unsent_bytes=64 * 1024 * 1024,
    )
    websocket_stand_in = WebSocketStandIn(queued_write_socket)
    connection = websocket_bridge._BridgeConnection(websocket_stand_in, bridge_stand_in)
    connection._state = RecordingCondition()
    try:
        yield connection, websocket_stand_in
    finally:
        with connection._state:
            connection._stop_sending_when_empty = True
            connection._state.notify_all()
        if connection._sender_thread.ident is not None:
            connection._sender_thread.join(STEP_TIMEOUT_SECONDS)
        queued_write_socket.close()
        reading_end.close()


def stream_call_of(connection, call_id):
    call = websocket_bridge._BridgedCall(connection, call_id, STREAM_STATUS_METHOD, True)
    connection._calls_by_id[call_id] = call
    return call


class TestStreamFramesTakeTurns:
    def test_second_stream_looks_for_room_only_once_the_first_frame_is_written(self):
        """
        Two streams that both found the queue empty must not both pass the
        writer's room check before either frame reaches the writer.
        """
        with connection_on_a_socket_pair() as (connection, websocket_stand_in):
            first_call = stream_call_of(connection, 1)
            second_call = stream_call_of(connection, 2)
            writer = connection._writer
            real_wait_for_room = writer.wait_for_room
            first_stream_in_room_check = threading.Event()
            let_the_first_stream_go_on = threading.Event()
            first_frame_written_when_the_second_looked = []

            def wait_for_room_seen_by_the_test(*wait_arguments, **wait_options):
                if threading.current_thread().name == "test-first-stream":
                    first_stream_in_room_check.set()
                    assert let_the_first_stream_go_on.wait(STEP_TIMEOUT_SECONDS)
                else:
                    first_frame_written_when_the_second_looked.append(
                        1 in websocket_stand_in.call_ids_sent()
                    )
                return real_wait_for_room(*wait_arguments, **wait_options)

            writer.wait_for_room = wait_for_room_seen_by_the_test
            connection._sender_thread.start()

            def queue_one_frame(call):
                connection._queue_stream_frame(
                    call, websocket_bridge._QueuedFrame(call.call_id, response_bytes=b"x" * 1000)
                )

            first_stream = threading.Thread(
                target=queue_one_frame, args=(first_call,), name="test-first-stream"
            )
            second_stream = threading.Thread(
                target=queue_one_frame, args=(second_call,), name="test-second-stream"
            )
            first_stream.start()
            assert first_stream_in_room_check.wait(STEP_TIMEOUT_SECONDS)
            second_stream.start()
            # The second stream is either at the room check or waiting its turn.
            assert wait_until(
                lambda: first_frame_written_when_the_second_looked
                or "test-second-stream" in connection._state.threads_that_waited
            )
            let_the_first_stream_go_on.set()
            first_stream.join(STEP_TIMEOUT_SECONDS)
            second_stream.join(STEP_TIMEOUT_SECONDS)

            assert first_frame_written_when_the_second_looked == [True]
            assert wait_until(lambda: websocket_stand_in.call_ids_sent() == [1, 2])

    def test_stream_whose_call_ends_while_it_has_its_turn_gives_the_turn_on(self):
        """The first stream waits for room the client does not make, and is then cancelled."""
        with connection_on_a_socket_pair(send_buffer_bytes=0) as (connection, _):
            first_call = stream_call_of(connection, 1)
            second_call = stream_call_of(connection, 2)
            writer = connection._writer
            real_wait_for_room = writer.wait_for_room
            blocked_in_room_wait = {
                "test-first-stream": threading.Event(),
                "test-second-stream": threading.Event(),
            }

            def wait_for_room_seen_by_the_test(room_limit_bytes, timeout_seconds=None,
                                               stop_waiting=None):
                thread_name = threading.current_thread().name

                def stop_waiting_seen_by_the_test():
                    # Asked under the writer's lock right before each wait,
                    # so a wake-up sent after this is seen is not lost.
                    blocked_in_room_wait[thread_name].set()
                    return stop_waiting()

                return real_wait_for_room(
                    room_limit_bytes, timeout_seconds, stop_waiting_seen_by_the_test
                )

            outcomes = {}

            def queue_one_frame(call):
                try:
                    connection._queue_stream_frame(
                        call, websocket_bridge._QueuedFrame(call.call_id, response_bytes=b"x")
                    )
                    outcomes[call.call_id] = "queued"
                except websocket_bridge._StreamCallEnded:
                    outcomes[call.call_id] = "dropped"

            def end_with_an_error(call):
                # As `_stream_call_done` does when a stream is cancelled.
                with connection._state:
                    call.ended_with_an_error = True
                    connection._state.notify_all()
                writer.wake_room_waiters()

            first_stream = threading.Thread(
                target=queue_one_frame, args=(first_call,), name="test-first-stream"
            )
            second_stream = threading.Thread(
                target=queue_one_frame, args=(second_call,), name="test-second-stream"
            )
            # While the test holds it the writer sends nothing, so the bytes
            # below stay in its queue and the streams find no room.
            with writer._socket_use:
                writer.sendall(b"x" * 1024)
                writer.wait_for_room = wait_for_room_seen_by_the_test
                connection._sender_thread.start()

                first_stream.start()
                assert blocked_in_room_wait["test-first-stream"].wait(STEP_TIMEOUT_SECONDS)
                second_stream.start()
                assert wait_until(
                    lambda: "test-second-stream" in connection._state.threads_that_waited
                    or blocked_in_room_wait["test-second-stream"].is_set()
                )
                assert not blocked_in_room_wait["test-second-stream"].is_set()

                end_with_an_error(first_call)
                first_stream.join(STEP_TIMEOUT_SECONDS)
                assert outcomes == {1: "dropped"}
                # The second stream now has its turn, and waits for room itself.
                assert blocked_in_room_wait["test-second-stream"].wait(STEP_TIMEOUT_SECONDS)

                end_with_an_error(second_call)
                second_stream.join(STEP_TIMEOUT_SECONDS)
                assert outcomes == {1: "dropped", 2: "dropped"}


# =============================================================================
# The Python client
# =============================================================================


class ScriptedServer:
    """
    A WebSocket server that does what a test tells it, in place of the
    bridge: `handler(scripted_server, websocket)` runs for each connection.
    """

    def __init__(self, handler, **serve_options):
        self._handler = handler
        # Every ClientFrame a handler read with read_client_frame().
        self.frames_received = []
        # Set when the test is over, for handlers that wait.
        self.released = threading.Event()
        self._websocket_server = serve_websocket(
            self._run_handler,
            "127.0.0.1",
            0,
            subprotocols=[WEBSOCKET_SUBPROTOCOL],
            compression=None,
            max_size=DEFAULT_MAX_MESSAGE_BYTES,
            **serve_options,
        )
        self.url = f"ws://127.0.0.1:{self._websocket_server.socket.getsockname()[1]}"
        self._serve_thread = threading.Thread(
            target=self._websocket_server.serve_forever, name="websocket-scripted-server"
        )
        self._serve_thread.start()

    def _run_handler(self, websocket):
        with contextlib.suppress(ConnectionClosed):
            self._handler(self, websocket)

    def read_client_frame(self, websocket):
        client_frame = websocket_pb2.ClientFrame.FromString(websocket.recv())
        self.frames_received.append(client_frame)
        return client_frame

    def kinds_received(self):
        return [client_frame.WhichOneof("kind") for client_frame in self.frames_received]

    def stop(self):
        self.released.set()
        self._websocket_server.shutdown()
        self._serve_thread.join()


def reads_and_never_answers(scripted_server, websocket):
    while True:
        scripted_server.read_client_frame(websocket)


def never_reads(scripted_server, websocket):
    scripted_server.released.wait()
    # Now take what piled up: `websockets` 16 cannot close a connection whose
    # receiving side is waiting for room.
    while True:
        websocket.recv()


def send_server_frame(websocket, **frame_fields):
    websocket.send(websocket_pb2.ServerFrame(**frame_fields).SerializeToString())


def end_of_call(status_code=grpc.StatusCode.OK, status_message=""):
    return websocket_pb2.CallEnd(
        status_code=status_code_number(status_code), status_message=status_message
    )


@pytest.fixture
def scripted_server(no_threads_left_behind):
    """Starts `ScriptedServer`s; all are stopped afterwards."""
    started_servers = []

    def start(handler, **serve_options):
        started_server = ScriptedServer(handler, **serve_options)
        started_servers.append(started_server)
        return started_server

    yield start
    for started_server in started_servers:
        started_server.stop()


def get_status_through(websocket_client, **call_options):
    return websocket_client.call_unary(
        GET_STATUS_METHOD,
        linuxcnc_pb2.GetStatusRequest(),
        linuxcnc_pb2.LinuxCNCStatus,
        **call_options,
    )


class TestClientClose:
    def test_close_joins_the_threads_of_the_client(self, bridge):
        websocket_client = WebSocketClient(bridge_url(bridge))
        LinuxCNCWebSocketStub(websocket_client).GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert "websocket-client-reader" in bridge_thread_names()

        websocket_client.close()

        # At once, without waiting: close() has joined them.
        assert thread_names_containing(("websocket-client",)) == []

    def test_close_returns_when_the_server_does_not_read(self, scripted_server, monkeypatch):
        """Uploads are stuck behind a server that takes nothing; close() must not be."""
        monkeypatch.setattr(
            websocket_client, "CLOSE_HANDSHAKE_TIMEOUT_SECONDS", 0.3, raising=False
        )
        server = scripted_server(never_reads, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        stub = LinuxCNCWebSocketStub(websocket_client_under_test)
        upload_error_codes = []

        def upload():
            try:
                stub.UploadFile(
                    linuxcnc_pb2.UploadFileRequest(
                        filename="big.ngc", content="a" * UPLOAD_LIMIT_CHARACTERS
                    )
                )
            except WebSocketRpcError as error:
                upload_error_codes.append(error.code)

        uploaders = [
            threading.Thread(target=upload, name="test-uploader", daemon=True) for _ in range(3)
        ]
        for uploader in uploaders:
            uploader.start()
        # Time for the uploads to get stuck. The test holds without it too.
        time.sleep(0.3)

        outcome_kind, _ = outcome_within(2 * PROMPT_SECONDS, websocket_client_under_test.close)

        assert outcome_kind == "returned"
        for uploader in uploaders:
            uploader.join(STEP_TIMEOUT_SECONDS)
            assert not uploader.is_alive()
        assert upload_error_codes == [grpc.StatusCode.UNAVAILABLE] * 3

    def test_close_while_another_thread_is_inside_a_call(self, bridge, linuxcnc_servicer):
        websocket_client_under_test = WebSocketClient(bridge_url(bridge))
        stub = LinuxCNCWebSocketStub(websocket_client_under_test)
        call_outcome = []

        def wait_for_completion():
            try:
                call_outcome.append(stub.WaitComplete(blocking_wait_request()))
            except WebSocketRpcError as error:
                call_outcome.append(error)

        waiting_thread = threading.Thread(target=wait_for_completion, name="test-blocked-wait")
        waiting_thread.start()
        assert linuxcnc_servicer.blocked_wait_started.acquire(timeout=STEP_TIMEOUT_SECONDS)

        websocket_client_under_test.close()
        waiting_thread.join(STEP_TIMEOUT_SECONDS)

        assert not waiting_thread.is_alive()
        assert len(call_outcome) == 1
        assert call_outcome[0].code is grpc.StatusCode.UNAVAILABLE
        assert "this client closed it with code 1000" in call_outcome[0].details


class TestClientWhenTheConnectionEnds:
    def test_close_code_and_reason_are_in_the_details(self, bridge):
        """The bridge closes with 1003 on a text frame; the calls say so."""
        with WebSocketClient(bridge_url(bridge)) as websocket_client_under_test:
            stub = LinuxCNCWebSocketStub(websocket_client_under_test)
            stream = stub.StreamErrors(linuxcnc_pb2.StreamErrorsRequest())
            assert stream.wait_for_headers(STEP_TIMEOUT_SECONDS)

            websocket_client_under_test._websocket.send("text is not allowed")

            with pytest.raises(WebSocketRpcError) as stream_error:
                next(stream)
            assert stream_error.value.code is grpc.StatusCode.UNAVAILABLE
            assert "1003" in stream_error.value.details
            assert "binary frames only" in stream_error.value.details
            # A later call fails with the same explanation.
            with pytest.raises(WebSocketRpcError) as later_error:
                stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
            assert later_error.value.details == stream_error.value.details

    @pytest.mark.parametrize(
        "unreadable_message, expected_details",
        [
            pytest.param("some text", "the server sent a text frame", id="text"),
            pytest.param(b"\xff\xff\xff", "not a ServerFrame", id="not-protobuf"),
        ],
    )
    def test_frame_the_client_cannot_read_ends_the_connection(
        self, scripted_server, unreadable_message, expected_details
    ):
        def answers_with_something_unreadable(server, websocket):
            server.read_client_frame(websocket)
            websocket.send(unreadable_message)
            with contextlib.suppress(ConnectionClosed):
                while True:
                    websocket.recv()

        server = scripted_server(answers_with_something_unreadable)
        with WebSocketClient(server.url) as websocket_client_under_test:
            outcome_kind, call_error = outcome_within(
                PROMPT_SECONDS, lambda: get_status_through(websocket_client_under_test)
            )

            assert outcome_kind == "raised"
            assert call_error.code is grpc.StatusCode.UNAVAILABLE
            assert expected_details in call_error.details

    def test_tcp_connection_dropped_without_a_close_frame(self, scripted_server):
        def drops_the_connection(server, websocket):
            server.read_client_frame(websocket)
            websocket.socket.shutdown(socket.SHUT_RDWR)

        server = scripted_server(drops_the_connection)
        with WebSocketClient(server.url) as websocket_client_under_test:
            outcome_kind, call_error = outcome_within(
                PROMPT_SECONDS, lambda: get_status_through(websocket_client_under_test)
            )

            assert outcome_kind == "raised"
            assert call_error.code is grpc.StatusCode.UNAVAILABLE
            assert "the connection was lost" in call_error.details

    def test_send_that_fails_does_not_leave_the_call_registered(self, client, monkeypatch):
        def failing_send(encoded_frame):
            raise RuntimeError("the send failed")

        with monkeypatch.context() as patched:
            patched.setattr(client._websocket, "send", failing_send)
            # A send failure is reported as the call's error, not as itself.
            with pytest.raises(WebSocketRpcError, match="RuntimeError: the send failed") as error:
                get_status_through(client)
            assert error.value.code is grpc.StatusCode.UNAVAILABLE

        assert client._pending_calls_by_id == {}
        # The connection itself is untouched.
        get_status_through(client)


class TestClientHeaders:
    def test_wait_for_headers_raises_when_the_stream_fails_without_headers(self, client):
        stream = HalWebSocketStub(client).WatchValues(
            hal_pb2.WatchRequest(names=["no.such.pin"])
        )

        outcome_kind, headers_error = outcome_within(
            PROMPT_SECONDS, lambda: stream.wait_for_headers(STEP_TIMEOUT_SECONDS)
        )

        assert outcome_kind == "raised"
        assert headers_error.code is grpc.StatusCode.INVALID_ARGUMENT
        # Iterating reports the same error; waiting did not use it up.
        with pytest.raises(WebSocketRpcError) as iteration_error:
            next(stream)
        assert iteration_error.value.code is grpc.StatusCode.INVALID_ARGUMENT

    def test_wait_for_headers_is_false_when_the_time_passes(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = websocket_client_under_test.call_stream(
                STREAM_STATUS_METHOD,
                linuxcnc_pb2.StreamStatusRequest(),
                linuxcnc_pb2.LinuxCNCStatus,
            )

            assert stream.wait_for_headers(0.1) is False

    def test_wait_for_headers_wakes_when_the_connection_closes(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        stream = websocket_client_under_test.call_stream(
            STREAM_STATUS_METHOD, linuxcnc_pb2.StreamStatusRequest(), linuxcnc_pb2.LinuxCNCStatus
        )
        closing_thread = threading.Thread(
            target=websocket_client_under_test.close, name="test-closer"
        )

        closing_thread.start()
        outcome_kind, headers_error = outcome_within(
            2 * PROMPT_SECONDS, lambda: stream.wait_for_headers(STEP_TIMEOUT_SECONDS)
        )
        closing_thread.join(STEP_TIMEOUT_SECONDS)

        assert outcome_kind == "raised"
        assert headers_error.code is grpc.StatusCode.UNAVAILABLE


class TestClientStreams:
    def test_stream_that_is_dropped_is_cancelled(self, client, linuxcnc_servicer):
        """As with a gRPC stream: nobody holds it, so it must not run on."""
        stub = LinuxCNCWebSocketStub(client)
        for _ in range(MAX_LONG_RUNNING_CALLS_PER_CONNECTION + 2):
            first_status = next(
                stub.StreamStatus(linuxcnc_pb2.StreamStatusRequest(interval_ms=10))
            )
            assert isinstance(first_status, linuxcnc_pb2.LinuxCNCStatus)
            gc.collect()
            assert wait_until(lambda: linuxcnc_servicer.status_streams_running == 0)
        assert linuxcnc_servicer.status_streams_started == MAX_LONG_RUNNING_CALLS_PER_CONNECTION + 2
        # The ids are free again and nothing is left registered.
        assert wait_until(lambda: client._pending_calls_by_id == {})

    def test_stream_that_is_not_read_is_cancelled_when_its_buffer_is_full(
        self, scripted_server, monkeypatch
    ):
        monkeypatch.setattr(
            websocket_client, "DEFAULT_MAX_BUFFERED_STREAM_MESSAGES", 10, raising=False
        )
        flood_message_count = 50
        cancelled_call_ids = []

        def floods_a_stream(server, websocket):
            while True:
                client_frame = server.read_client_frame(websocket)
                frame_kind = client_frame.WhichOneof("kind")
                call_id = client_frame.call_id
                if frame_kind == "cancel":
                    cancelled_call_ids.append(call_id)
                    send_server_frame(
                        websocket, call_id=call_id, end=end_of_call(grpc.StatusCode.CANCELLED)
                    )
                elif client_frame.start.method == STREAM_STATUS_METHOD:
                    send_server_frame(websocket, call_id=call_id, headers=websocket_pb2.CallHeaders())
                    for message_number in range(flood_message_count):
                        send_server_frame(
                            websocket,
                            call_id=call_id,
                            message=linuxcnc_pb2.LinuxCNCStatus(
                                timestamp=message_number
                            ).SerializeToString(),
                        )
                else:
                    send_server_frame(
                        websocket,
                        call_id=call_id,
                        message=linuxcnc_pb2.LinuxCNCStatus(timestamp=4711).SerializeToString(),
                    )
                    send_server_frame(websocket, call_id=call_id, end=end_of_call())

        server = scripted_server(floods_a_stream)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = websocket_client_under_test.call_stream(
                STREAM_STATUS_METHOD,
                linuxcnc_pb2.StreamStatusRequest(),
                linuxcnc_pb2.LinuxCNCStatus,
            )

            # The client cancels the call by itself ...
            assert wait_until(lambda: cancelled_call_ids == [1], PROMPT_SECONDS)
            # ... and its other calls were never held up.
            assert get_status_through(websocket_client_under_test).timestamp == 4711

            received_timestamps = []
            with pytest.raises(WebSocketRpcError) as overflow:
                for status in stream:
                    received_timestamps.append(status.timestamp)
            # What was kept is delivered first, then the error.
            assert received_timestamps == list(range(10))
            assert overflow.value.code is grpc.StatusCode.RESOURCE_EXHAUSTED
            assert "10 messages" in overflow.value.details

    def test_two_threads_reading_one_stream_both_see_its_end(self, client):
        stub = LinuxCNCWebSocketStub(client)
        stream = stub.StreamStatus(linuxcnc_pb2.StreamStatusRequest(interval_ms=5))
        next(stream)
        reader_outcomes = []

        def read_to_the_end():
            try:
                for _ in stream:
                    pass
                reader_outcomes.append("ended")
            except WebSocketRpcError as error:
                reader_outcomes.append(error.code)

        readers = [
            threading.Thread(target=read_to_the_end, name="test-stream-reader") for _ in range(2)
        ]
        for reader in readers:
            reader.start()
        time.sleep(0.05)
        stream.cancel()
        for reader in readers:
            reader.join(STEP_TIMEOUT_SECONDS)

        assert not any(reader.is_alive() for reader in readers)
        # The error is reported once; the other reader just sees the end.
        assert sorted(reader_outcomes, key=str) == [grpc.StatusCode.CANCELLED, "ended"]

    def test_call_ids_wrap_around_and_skip_ids_in_use(self, scripted_server):
        def answers_unary_calls(server, websocket):
            while True:
                client_frame = server.read_client_frame(websocket)
                if client_frame.WhichOneof("kind") != "start":
                    continue
                if client_frame.start.method == GET_STATUS_METHOD:
                    send_server_frame(
                        websocket,
                        call_id=client_frame.call_id,
                        message=linuxcnc_pb2.LinuxCNCStatus(
                            timestamp=client_frame.call_id
                        ).SerializeToString(),
                    )
                    send_server_frame(websocket, call_id=client_frame.call_id, end=end_of_call())

        server = scripted_server(answers_unary_calls)
        with WebSocketClient(server.url) as websocket_client_under_test:
            # Call id 1 stays in use: this stream is never answered.
            unanswered_stream = websocket_client_under_test.call_stream(
                STREAM_STATUS_METHOD,
                linuxcnc_pb2.StreamStatusRequest(),
                linuxcnc_pb2.LinuxCNCStatus,
            )
            websocket_client_under_test._call_id_counter = itertools.count(
                websocket_client.MAX_CALL_ID
            )

            # The answer carries the call id the client chose.
            call_ids_used = [
                get_status_through(websocket_client_under_test).timestamp for _ in range(3)
            ]

            assert not unanswered_stream._pending_call.is_over

        assert call_ids_used == [websocket_client.MAX_CALL_ID, 2, 3]


class TestClientDeadlines:
    def test_call_with_a_timeout_gives_up_when_the_bridge_never_answers(
        self, scripted_server, monkeypatch
    ):
        monkeypatch.setattr(
            websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 0.2, raising=False
        )
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            call_started = time.monotonic()
            outcome_kind, call_error = outcome_within(
                PROMPT_SECONDS, lambda: get_status_through(websocket_client_under_test, timeout=0.2)
            )

            assert outcome_kind == "raised"
            assert call_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
            # Not before the server had its chance: the timeout plus the margin.
            assert time.monotonic() - call_started >= 0.4
            # The server was told the deadline, and then to cancel.
            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            assert server.frames_received[0].start.timeout_ms == 200
            assert server.frames_received[1].call_id == server.frames_received[0].call_id

            # The id is not used again while the server has not ended the call.
            stream = websocket_client_under_test.call_stream(
                STREAM_STATUS_METHOD,
                linuxcnc_pb2.StreamStatusRequest(),
                linuxcnc_pb2.LinuxCNCStatus,
                timeout=0.2,
            )
            outcome_kind, stream_error = outcome_within(PROMPT_SECONDS, lambda: next(stream))
            assert outcome_kind == "raised"
            assert stream_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
            assert wait_until(lambda: len(server.frames_received) == 4)
            assert server.frames_received[2].call_id != server.frames_received[0].call_id

    def test_server_deadline_normally_arrives_first(self, client, linuxcnc_servicer):
        with pytest.raises(WebSocketRpcError) as error:
            LinuxCNCWebSocketStub(client).WaitComplete(blocking_wait_request(), timeout=0.2)

        assert error.value.code is grpc.StatusCode.DEADLINE_EXCEEDED
        # The server's own text, not this client's.
        assert "No answer from the WebSocket bridge" not in error.value.details

    def test_infinite_timeout_means_no_deadline(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = websocket_client_under_test.call_stream(
                STREAM_STATUS_METHOD,
                linuxcnc_pb2.StreamStatusRequest(),
                linuxcnc_pb2.LinuxCNCStatus,
                timeout=float("inf"),
            )

            assert wait_until(lambda: len(server.frames_received) == 1)
            assert not server.frames_received[0].start.HasField("timeout_ms")
            assert stream.wait_for_headers(0.05) is False

    @pytest.mark.parametrize("bad_timeout", [float("nan"), -1, -0.001, float("-inf")])
    def test_timeout_that_is_no_duration_is_refused(self, client, bad_timeout):
        with pytest.raises(ValueError, match="timeout"):
            get_status_through(client, timeout=bad_timeout)
        with pytest.raises(ValueError, match="timeout"):
            client.call_stream(
                STREAM_STATUS_METHOD,
                linuxcnc_pb2.StreamStatusRequest(),
                linuxcnc_pb2.LinuxCNCStatus,
                timeout=bad_timeout,
            )

        # Nothing was sent and nothing is left registered.
        assert client._pending_calls_by_id == {}
        get_status_through(client)

    @pytest.mark.parametrize(
        "timeout, expected_milliseconds",
        [
            (None, None),
            (float("inf"), None),
            (0, 0),
            (0.0004, 1),
            (0.2, 200),
            (1, 1000),
            (2.0005, 2001),
            ((2**32 - 1) / 1000, 2**32 - 1),
            (10**10, 2**32 - 1),
        ],
    )
    def test_timeout_in_milliseconds(self, timeout, expected_milliseconds):
        assert websocket_client.timeout_to_milliseconds(timeout) == expected_milliseconds


class TestClientRequestsAndErrors:
    def test_request_too_large_for_a_frame_fails_alone(self, client, linuxcnc_servicer):
        stub = LinuxCNCWebSocketStub(client)
        with stub.StreamErrors(linuxcnc_pb2.StreamErrorsRequest()) as stream:
            assert stream.wait_for_headers(STEP_TIMEOUT_SECONDS)

            with pytest.raises(WebSocketRpcError) as error:
                stub.UploadFile(
                    linuxcnc_pb2.UploadFileRequest(
                        filename="too_big.ngc", content="a" * (12 * 1024 * 1024)
                    )
                )

            assert error.value.code is grpc.StatusCode.RESOURCE_EXHAUSTED
            assert "Nothing was sent" in error.value.details
            assert str(DEFAULT_MAX_MESSAGE_BYTES) in error.value.details
            # The connection and its other calls are untouched.
            assert stub.GetStatus(linuxcnc_pb2.GetStatusRequest()).task.task_mode == (
                linuxcnc_pb2.MODE_MANUAL
            )
            assert not linuxcnc_servicer.error_stream_ended.is_set()
            assert list(client._pending_calls_by_id) == [stream._pending_call.call_id]

    def test_reads_and_uploads_at_once_do_not_block_each_other(self, client):
        """
        1 MiB answers arriving while 10 MiB requests are written: neither end
        may stop reading because it is busy writing.
        """
        stub = LinuxCNCWebSocketStub(client)
        failures = []
        answered_call_counts = {"read": 0, "upload": 0, "command": 0}
        count_lock = threading.Lock()

        def run_calls(kind, call_count, make_call):
            try:
                for _ in range(call_count):
                    make_call()
                    with count_lock:
                        answered_call_counts[kind] += 1
            except Exception as error:
                failures.append(error)

        def read_a_chunk():
            assert len(stub.ReadFile(large_read_request()).content) == (
                mock_server.MOCK_MAX_READ_CHUNK_BYTES
            )

        def upload_a_file():
            stub.UploadFile(
                linuxcnc_pb2.UploadFileRequest(
                    filename="big.ngc", content="a" * UPLOAD_LIMIT_CHARACTERS
                )
            )

        workers = [
            threading.Thread(
                target=run_calls, args=("read", 10, read_a_chunk), name="test-reader", daemon=True
            )
            for _ in range(8)
        ] + [
            threading.Thread(
                target=run_calls, args=("upload", 2, upload_a_file), name="test-uploader",
                daemon=True,
            )
            for _ in range(3)
        ]
        for worker in workers:
            worker.start()
        # A stop in the middle of it is answered at once.
        stop_started = time.monotonic()
        run_calls("command", 1, lambda: stub.SendCommand(estop_command(), timeout=PROMPT_SECONDS))
        stop_duration = time.monotonic() - stop_started
        work_deadline = time.monotonic() + 60
        for worker in workers:
            worker.join(max(0.0, work_deadline - time.monotonic()))

        assert not any(worker.is_alive() for worker in workers), answered_call_counts
        assert failures == []
        assert answered_call_counts == {"read": 80, "upload": 6, "command": 1}
        assert stop_duration < PROMPT_SECONDS

    def test_rpc_error_can_be_pickled(self):
        original_error = WebSocketRpcError(grpc.StatusCode.UNAVAILABLE, "gone away", "linuxcnc-gone")

        copied_error = pickle.loads(pickle.dumps(original_error))

        assert type(copied_error) is WebSocketRpcError
        assert copied_error.code is grpc.StatusCode.UNAVAILABLE
        assert copied_error.details == "gone away"
        assert copied_error.reason == "linuxcnc-gone"
        assert str(copied_error) == str(original_error) == "UNAVAILABLE: gone away"
        assert not isinstance(original_error, grpc.RpcError)
        assert WebSocketRpcError(grpc.StatusCode.INTERNAL, "x").reason == ""

    def test_loopback_address_is_reached_without_the_environments_proxy(
        self, bridge, monkeypatch
    ):
        """As a browser does. The proxy named here does not exist."""
        for variable_name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY",
                              "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(variable_name, "http://127.0.0.1:1")
        for variable_name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(variable_name, raising=False)

        with WebSocketClient(bridge_url(bridge), open_timeout=5) as websocket_client_under_test:
            get_status_through(websocket_client_under_test)

    @pytest.mark.parametrize(
        "url, is_loopback",
        [
            ("ws://127.0.0.1:8080", True),
            ("ws://127.9.9.9:8080", True),
            ("ws://localhost:8080", True),
            ("ws://[::1]:8080", True),
            ("ws://192.168.1.50:8080", False),
            ("ws://machine.example:8080", False),
            ("ws://localhost.example:8080", False),
        ],
    )
    def test_which_addresses_count_as_loopback(self, url, is_loopback):
        assert websocket_client._is_loopback_url(url) is is_loopback


def tcp_socket_pair(buffer_bytes=None):
    """
    Two connected TCP sockets on the loopback: (one end, the other end). With
    `buffer_bytes`, both have send and receive buffers of about that size, so
    that little data is in transit and what the reading end takes shows at
    the writing end soon.
    """
    listening_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    connecting_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if buffer_bytes is not None:
            # Before listen() and connect(): the size of the receive buffer
            # decides what the connection announces from its start.
            for buffered_socket in (listening_socket, connecting_socket):
                buffered_socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buffer_bytes)
                buffered_socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, buffer_bytes)
        listening_socket.bind(("127.0.0.1", 0))
        listening_socket.listen(1)
        connecting_socket.connect(listening_socket.getsockname())
        accepted_socket, _ = listening_socket.accept()
    except BaseException:
        connecting_socket.close()
        raise
    finally:
        listening_socket.close()
    return accepted_socket, connecting_socket


class TicketInterruptedOnItsNextUpdate(websocket_bridge.WriteTicket):
    """
    A write ticket whose next change of `reserved_bytes` raises
    KeyboardInterrupt, once `interrupt_next_update` is set to "before" (the
    change is not made) or "after" (it is made): an interrupt at either side
    of the socket's update of the ticket, i.e. between its two updates of a
    reservation whichever comes first.
    """

    __slots__ = ("_reserved", "interrupt_next_update")

    @property
    def reserved_bytes(self):
        return self._reserved

    @reserved_bytes.setter
    def reserved_bytes(self, byte_count):
        interrupt = getattr(self, "interrupt_next_update", None)
        self.interrupt_next_update = None
        if interrupt == "before":
            raise KeyboardInterrupt
        self._reserved = byte_count
        if interrupt == "after":
            raise KeyboardInterrupt


class TestReservedRoom:
    """`QueuedWriteSocket.reserve_room` and `release_reserved_room`."""

    @pytest.fixture
    def capped_socket(self):
        writing_end, reading_end = tcp_socket_pair(buffer_bytes=8 * 1024)
        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            writing_end, STEP_TIMEOUT_SECONDS, thread_name="websocket-test-writer",
            max_pending_bytes=1000,
        )
        yield queued_write_socket
        queued_write_socket.close()
        reading_end.close()

    @pytest.mark.parametrize(
        ("byte_count", "room_limit_bytes"), [(1001, 5000), (10, -1)]
    )
    def test_room_that_can_never_be_there_raises_at_once(
        self, capped_socket, byte_count, room_limit_bytes
    ):
        """With no timeout, a wait for it would never end."""
        outcome = []

        def reserve():
            try:
                outcome.append(capped_socket.reserve_room(
                    websocket_bridge.WriteTicket(), byte_count, room_limit_bytes
                ))
            except ValueError as refusal:
                outcome.append(refusal)

        reserving = threading.Thread(target=reserve, name="test-reserving", daemon=True)
        reserving.start()
        reserving.join(STEP_TIMEOUT_SECONDS)
        assert outcome, "reserve_room waited"
        assert isinstance(outcome[0], ValueError)
        assert capped_socket._reserved_bytes == 0

    def test_a_reservation_interrupted_between_its_updates_takes_no_other_tickets_room(
        self, capped_socket
    ):
        other_ticket = websocket_bridge.WriteTicket()
        assert capped_socket.reserve_room(other_ticket, 100, 1000)
        interrupted_ticket = TicketInterruptedOnItsNextUpdate()
        interrupted_ticket.interrupt_next_update = "after"
        with pytest.raises(KeyboardInterrupt):
            capped_socket.reserve_room(interrupted_ticket, 50, 1000)
        capped_socket.release_reserved_room(interrupted_ticket)
        assert capped_socket._reserved_bytes == other_ticket.reserved_bytes == 100

    def test_a_release_interrupted_between_its_updates_and_run_again_gives_back_once(
        self, capped_socket
    ):
        other_ticket = websocket_bridge.WriteTicket()
        interrupted_ticket = TicketInterruptedOnItsNextUpdate()
        assert capped_socket.reserve_room(other_ticket, 100, 1000)
        assert capped_socket.reserve_room(interrupted_ticket, 100, 1000)
        interrupted_ticket.interrupt_next_update = "before"
        with pytest.raises(KeyboardInterrupt):
            capped_socket.release_reserved_room(interrupted_ticket)
        capped_socket.release_reserved_room(interrupted_ticket)
        capped_socket.release_reserved_room(interrupted_ticket)
        assert interrupted_ticket.reserved_bytes == 0
        assert capped_socket._reserved_bytes == other_ticket.reserved_bytes == 100


class TestQueuedWriteSocket:
    def test_peer_that_reads_slowly_is_not_stalled(self):
        """
        8 MiB wait for a peer that reads about 1.3 MB/s, steadily, for three
        times the stall time. Stalled means that the peer took nothing at all
        for that long, not that much is waiting for it.

        The rate is what makes the test hold on every system: TCP shows the
        sender that the peer has read only once a good part of the peer's
        buffer is free again (about 250 kB on a macOS loopback, whatever
        buffer size is asked for), so a slower reader shows nothing for
        longer than the short stall time used here.
        """
        stall_timeout_seconds = 1.0
        writing_end, reading_end = tcp_socket_pair(buffer_bytes=8 * 1024)
        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            writing_end, stall_timeout_seconds, thread_name="websocket-test-writer"
        )
        try:
            queued_write_socket.sendall(b"x" * (8 * 1024 * 1024))
            reading_end.settimeout(STEP_TIMEOUT_SECONDS)
            received_byte_count = 0
            reading_until = time.monotonic() + 3 * stall_timeout_seconds
            while time.monotonic() < reading_until:
                received_byte_count += len(reading_end.recv(64 * 1024))
                time.sleep(0.05)

            assert not queued_write_socket.stalled
            assert queued_write_socket.pending_bytes > 0
            assert received_byte_count < 8 * 1024 * 1024
            assert queued_write_socket.wait_for_room(8 * 1024 * 1024) is True
        finally:
            queued_write_socket.close()
            reading_end.close()
        assert thread_names_containing(("websocket-test-writer",)) == []

    def writer_stalled_behind_a_silent_peer(self):
        """
        A QueuedWriteSocket whose peer takes nothing, with bytes it has begun
        to write and cannot finish: (the socket, the peer's end).
        """
        writing_end, silent_end = tcp_socket_pair(buffer_bytes=8 * 1024)
        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            writing_end, STEP_TIMEOUT_SECONDS * 6, thread_name="websocket-test-writer"
        )
        queued_write_socket.sendall(b"a" * (8 * 1024 * 1024))
        return queued_write_socket, silent_end

    @staticmethod
    def everything_the_peer_gets(queued_write_socket, reading_end, expected_byte_count):
        reading_end.settimeout(STEP_TIMEOUT_SECONDS)
        received_chunks = []
        received_byte_count = 0
        while received_byte_count < expected_byte_count:
            received_chunk = reading_end.recv(1024 * 1024)
            assert received_chunk, "the writing end closed early"
            received_chunks.append(received_chunk)
            received_byte_count += len(received_chunk)
        assert wait_until(lambda: queued_write_socket.pending_bytes == 0)
        reading_end.settimeout(0.2)
        with pytest.raises(TimeoutError):
            reading_end.recv(1)
        return b"".join(received_chunks)

    def test_wait_for_room_gives_up_after_its_timeout(self):
        queued_write_socket, silent_end = self.writer_stalled_behind_a_silent_peer()
        try:
            wait_started = time.monotonic()
            assert queued_write_socket.wait_for_room(1024, timeout_seconds=0.3) is False
            assert 0.29 <= time.monotonic() - wait_started < PROMPT_SECONDS
            # Not because writing has stopped: the time passed.
            assert not queued_write_socket.is_stopped
            assert queued_write_socket.wait_for_room(1024, timeout_seconds=0) is False
            assert queued_write_socket.wait_for_room(64 * 1024 * 1024, timeout_seconds=0) is True
        finally:
            queued_write_socket.close()
            silent_end.close()
        assert queued_write_socket.is_stopped
        assert queued_write_socket.wait_for_room(1024, timeout_seconds=5) is False

    def test_what_is_still_queued_can_be_withdrawn_whole(self):
        queued_write_socket, silent_end = self.writer_stalled_behind_a_silent_peer()
        try:
            withdrawn_ticket = websocket_bridge.WriteTicket()
            with queued_write_socket.ticketed_writes(withdrawn_ticket):
                queued_write_socket.sendall(b"w" * 1000)
                queued_write_socket.sendall(b"W" * 1000)
            queued_write_socket.sendall(b"z" * 10)
            assert withdrawn_ticket.queued_entry_count == 2
            pending_before = queued_write_socket.pending_bytes

            assert queued_write_socket.withdraw(withdrawn_ticket) is True
            assert queued_write_socket.pending_bytes == pending_before - 2000
            assert withdrawn_ticket.withdrawn and not withdrawn_ticket.transmission_begun
            # Again: still true. And what is sent under it later is dropped.
            assert queued_write_socket.withdraw(withdrawn_ticket) is True
            with queued_write_socket.ticketed_writes(withdrawn_ticket):
                queued_write_socket.sendall(b"w" * 1000)
            assert queued_write_socket.pending_bytes == pending_before - 2000

            received = self.everything_the_peer_gets(
                queued_write_socket, silent_end, 8 * 1024 * 1024 + 10
            )
            assert received == b"a" * (8 * 1024 * 1024) + b"z" * 10
        finally:
            queued_write_socket.close()
            silent_end.close()

    def test_what_the_writer_has_begun_on_is_not_withdrawn(self):
        writing_end, silent_end = tcp_socket_pair(buffer_bytes=8 * 1024)
        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            writing_end, STEP_TIMEOUT_SECONDS * 6, thread_name="websocket-test-writer"
        )
        try:
            begun_ticket = websocket_bridge.WriteTicket()
            with queued_write_socket.ticketed_writes(begun_ticket):
                queued_write_socket.sendall(b"b" * (8 * 1024 * 1024))
                # Under the same ticket and still in the queue: it stays,
                # because the ticket's bytes go out whole or not at all.
                queued_write_socket.sendall(b"B" * 10)
            assert wait_until(lambda: begun_ticket.transmission_begun)

            assert queued_write_socket.withdraw(begun_ticket) is False
            assert not begun_ticket.withdrawn
            received = self.everything_the_peer_gets(
                queued_write_socket, silent_end, 8 * 1024 * 1024 + 10
            )
            assert received == b"b" * (8 * 1024 * 1024) + b"B" * 10
        finally:
            queued_write_socket.close()
            silent_end.close()

    def test_ticket_that_saw_nothing_queued_is_not_reported_withdrawn(self):
        queued_write_socket, silent_end = self.writer_stalled_behind_a_silent_peer()
        try:
            unused_ticket = websocket_bridge.WriteTicket()
            assert queued_write_socket.withdraw(unused_ticket) is False
            # Bytes another thread queues meanwhile are not the ticket's.
            with queued_write_socket.ticketed_writes(unused_ticket):
                other_thread = threading.Thread(
                    target=queued_write_socket.sendall, args=(b"o" * 10,), name="test-other-sender"
                )
                other_thread.start()
                other_thread.join()
            assert unused_ticket.queued_entry_count == 0
            assert queued_write_socket.withdraw(unused_ticket) is False
        finally:
            queued_write_socket.close()
            silent_end.close()

    def test_writer_drops_what_has_expired_before_it_gets_to_it(self):
        queued_write_socket, silent_end = self.writer_stalled_behind_a_silent_peer()
        try:
            expiring_ticket = websocket_bridge.WriteTicket(expires_at=time.monotonic() + 0.2)
            lasting_ticket = websocket_bridge.WriteTicket(expires_at=time.monotonic() + 60)
            with queued_write_socket.ticketed_writes(expiring_ticket):
                queued_write_socket.sendall(b"e" * 1000)
            with queued_write_socket.ticketed_writes(lasting_ticket):
                queued_write_socket.sendall(b"l" * 10)
            time.sleep(0.3)

            received = self.everything_the_peer_gets(
                queued_write_socket, silent_end, 8 * 1024 * 1024 + 10
            )
            assert received == b"a" * (8 * 1024 * 1024) + b"l" * 10
            assert expiring_ticket.withdrawn and not expiring_ticket.transmission_begun
            assert queued_write_socket.withdraw(expiring_ticket) is True
            assert lasting_ticket.transmission_begun
            assert queued_write_socket.withdraw(lasting_ticket) is False
        finally:
            queued_write_socket.close()
            silent_end.close()

    def test_peer_that_takes_nothing_is_stalled_after_the_stall_time(self):
        stall_timeout_seconds = 0.5
        writing_end, silent_end = tcp_socket_pair()
        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            writing_end, stall_timeout_seconds, thread_name="websocket-test-writer"
        )
        what_the_peer_did = []
        queued_write_socket.on_stall = what_the_peer_did.append
        try:
            started_at = time.monotonic()
            queued_write_socket.sendall(b"x" * (32 * 1024 * 1024))

            outcome_kind, has_room = outcome_within(
                STEP_TIMEOUT_SECONDS, lambda: queued_write_socket.wait_for_room(1024)
            )

            # The socket buffers take the first megabytes; the time counts
            # from the last byte they took.
            assert time.monotonic() - started_at >= stall_timeout_seconds
            assert (outcome_kind, has_room) == ("returned", False)
            assert queued_write_socket.stalled
            assert what_the_peer_did == ["took no data for 0.5 s"]
            with pytest.raises(OSError):
                queued_write_socket.sendall(b"more")
        finally:
            queued_write_socket.close()
            silent_end.close()
        assert thread_names_containing(("websocket-test-writer",)) == []

    def test_socket_that_is_writable_but_takes_nothing_is_not_tried_without_pause(self):
        """Reported writable, and each send says "would block": no busy loop."""
        writing_end, reading_end = socket.socketpair()
        send_attempt_times = []

        class SocketThatTakesNothingAtFirst:
            def __getattr__(self, attribute_name):
                return getattr(writing_end, attribute_name)

            def send(self, data, flags=0):
                send_attempt_times.append(time.monotonic())
                if send_attempt_times[-1] - send_attempt_times[0] < 0.3:
                    raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
                return writing_end.send(data, flags)

        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            SocketThatTakesNothingAtFirst(), 5.0, thread_name="websocket-test-writer"
        )
        try:
            queued_write_socket.sendall(b"delivered in the end")

            reading_end.settimeout(STEP_TIMEOUT_SECONDS)
            assert reading_end.recv(1024) == b"delivered in the end"
            # 0.3 s of refused sends: a pause of 10 ms after every second one
            # gives about 60; a loop without pause gives many thousands.
            assert 3 <= len(send_attempt_times) <= 200
        finally:
            queued_write_socket.close()
            reading_end.close()
        assert thread_names_containing(("websocket-test-writer",)) == []

    def test_recv_waits_like_a_blocking_socket_with_the_timeout_that_was_set(self):
        """The real socket does not block; `websockets` must not notice."""
        writing_end, peer_end = socket.socketpair()
        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            writing_end, 5.0, thread_name="websocket-test-writer"
        )
        try:
            assert writing_end.getblocking() is False
            assert queued_write_socket.gettimeout() is None

            # Without a timeout it waits for data that comes later.
            threading.Timer(0.2, peer_end.sendall, args=(b"late",)).start()
            assert outcome_within(
                PROMPT_SECONDS, lambda: queued_write_socket.recv(1024)
            ) == ("returned", b"late")

            # With one it gives up when the time has passed.
            queued_write_socket.settimeout(0.2)
            assert queued_write_socket.gettimeout() == 0.2
            waiting_started = time.monotonic()
            with pytest.raises(TimeoutError):
                queued_write_socket.recv(1024)
            assert 0.15 < time.monotonic() - waiting_started < PROMPT_SECONDS

            # The end of the stream is an empty read, as on any socket.
            queued_write_socket.settimeout(None)
            peer_end.close()
            assert queued_write_socket.recv(1024) == b""
        finally:
            queued_write_socket.close()
            peer_end.close()
        assert thread_names_containing(("websocket-test-writer",)) == []

    def test_close_ends_a_read_that_is_waiting(self):
        writing_end, peer_end = socket.socketpair()
        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            writing_end, 5.0, thread_name="websocket-test-writer"
        )
        read_outcomes = []

        def read_once():
            try:
                read_outcomes.append(queued_write_socket.recv(1024))
            except OSError as read_error:
                read_outcomes.append(read_error)

        reading_thread = threading.Thread(target=read_once, name="test-reader")
        try:
            reading_thread.start()
            time.sleep(0.1)

            queued_write_socket.close()

            reading_thread.join(PROMPT_SECONDS)
            assert not reading_thread.is_alive()
            assert read_outcomes[0] == b"" or isinstance(read_outcomes[0], OSError)
        finally:
            queued_write_socket.close()
            peer_end.close()
            reading_thread.join()

    def test_sends_after_the_peer_left_are_dropped_so_that_reading_goes_on(self):
        """
        `websockets` closes the socket when a send fails. After the peer has
        left, what it sent before must still be read.
        """
        writing_end, leaving_end = tcp_socket_pair()
        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            writing_end, 5.0, thread_name="websocket-test-writer"
        )
        try:
            leaving_end.sendall(b"sent before leaving")
            leaving_end.shutdown(socket.SHUT_RDWR)
            leaving_end.close()

            # Writing fails sooner or later (the first bytes may still be
            # taken); sendall never raises for it.
            for _ in range(50):
                queued_write_socket.sendall(b"y" * 65536)
                time.sleep(0.01)
            assert queued_write_socket.wait_for_room(0) is False
            assert not queued_write_socket.stalled

            queued_write_socket.settimeout(STEP_TIMEOUT_SECONDS)
            assert queued_write_socket.recv(1024) == b"sent before leaving"
        finally:
            queued_write_socket.close()
        assert thread_names_containing(("websocket-test-writer",)) == []

    def test_more_than_the_limit_waiting_ends_the_connection(self):
        """What is queued without waiting (pongs, refusals) cannot grow without end."""
        writing_end, silent_end = socket.socketpair()
        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            writing_end, 30.0, thread_name="websocket-test-writer",
            max_pending_bytes=8 * 1024 * 1024,
        )
        what_the_peer_did = []
        queued_write_socket.on_stall = what_the_peer_did.append
        try:
            with pytest.raises(OSError):
                for _ in range(64):
                    queued_write_socket.sendall(b"z" * (1024 * 1024))

            assert queued_write_socket.stalled
            assert what_the_peer_did == ["left more than 8388608 bytes waiting to be read"]
            assert queued_write_socket.wait_for_room(0) is False
        finally:
            queued_write_socket.close()
            silent_end.close()
        assert thread_names_containing(("websocket-test-writer",)) == []

    def test_passing_shortage_of_buffers_does_not_end_the_connection(self, monkeypatch):
        """macOS answers a send on a busy loopback with ENOBUFS now and then."""
        writing_end, reading_end = socket.socketpair()
        sends_refused = []

        class SocketShortOfBuffersAtFirst:
            def __getattr__(self, attribute_name):
                return getattr(writing_end, attribute_name)

            def send(self, data, flags=0):
                if len(sends_refused) < 3:
                    sends_refused.append(len(data))
                    raise OSError(errno.ENOBUFS, "No buffer space available")
                return writing_end.send(data, flags)

        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            SocketShortOfBuffersAtFirst(), 5.0, thread_name="websocket-test-writer"
        )
        try:
            queued_write_socket.sendall(b"still delivered")

            reading_end.settimeout(STEP_TIMEOUT_SECONDS)
            assert reading_end.recv(1024) == b"still delivered"
            assert len(sends_refused) == 3
            assert queued_write_socket.wait_for_room(0) is True
        finally:
            queued_write_socket.close()
            reading_end.close()
        assert thread_names_containing(("websocket-test-writer",)) == []

    def test_half_close_waits_for_what_is_queued(self):
        writing_end, reading_end = socket.socketpair()
        queued_write_socket = websocket_bridge.QueuedWriteSocket(
            writing_end, 5.0, thread_name="websocket-test-writer"
        )
        try:
            payload = b"y" * (4 * 1024 * 1024)
            queued_write_socket.sendall(payload)
            queued_write_socket.shutdown(socket.SHUT_WR)

            received_bytes = bytearray()
            reading_end.settimeout(STEP_TIMEOUT_SECONDS)
            while True:
                received = reading_end.recv(1024 * 1024)
                if not received:
                    break
                received_bytes += received

            assert bytes(received_bytes) == payload
            assert queued_write_socket.pending_bytes == 0
        finally:
            queued_write_socket.close()
            reading_end.close()
        assert thread_names_containing(("websocket-test-writer",)) == []

    @pytest.mark.parametrize("writer_launched", ["before the interrupt", "after the interrupt"])
    def test_writer_of_a_socket_whose_construction_was_interrupted_ends(
        self, monkeypatch, writer_launched
    ):
        """
        Thread.start() can be interrupted after the thread was launched, and
        nobody then holds the half-built socket to close it.
        """
        writing_end, reading_end = socket.socketpair()
        real_thread_start = threading.Thread.start
        interrupted_writers = []

        def start_interrupted(thread):
            if thread.name != "websocket-test-writer":
                real_thread_start(thread)
                return
            interrupted_writers.append(thread)
            if writer_launched == "before the interrupt":
                real_thread_start(thread)
            raise KeyboardInterrupt

        try:
            with monkeypatch.context() as patched:
                patched.setattr(threading.Thread, "start", start_interrupted)
                with pytest.raises(KeyboardInterrupt):
                    websocket_bridge.QueuedWriteSocket(
                        writing_end, 5.0, thread_name="websocket-test-writer"
                    )
            writer_thread = interrupted_writers[0]
            if writer_launched == "after the interrupt":
                real_thread_start(writer_thread)
            writer_thread.join(STEP_TIMEOUT_SECONDS)
            assert not writer_thread.is_alive()
        finally:
            writing_end.close()
            reading_end.close()

    def test_failed_connection_construction_ends_the_writer(self):
        writing_end, reading_end = socket.socketpair()

        def connection_that_cannot_be_built(queued_write_socket, *arguments, **options):
            raise RuntimeError("building the connection failed")

        create_connection = websocket_bridge.connection_with_queued_writes(
            connection_that_cannot_be_built, 5.0, thread_name="websocket-test-writer"
        )
        try:
            with pytest.raises(RuntimeError, match="building the connection failed"):
                create_connection(writing_end)
            assert thread_names_containing(("websocket-test-writer",)) == []
            assert writing_end.fileno() == -1
        finally:
            writing_end.close()
            reading_end.close()


# =============================================================================
# TLS (wss://) from the Python client
# =============================================================================


@pytest.fixture(scope="module")
def localhost_certificate(tmp_path_factory):
    """
    A self-signed certificate for "localhost", made with the `openssl`
    program: (certificate file, key file). Nothing in the standard library
    makes one.
    """
    openssl_program = shutil.which("openssl")
    if openssl_program is None:
        pytest.skip("needs the openssl program to make a test certificate")
    certificate_directory = tmp_path_factory.mktemp("tls")
    certificate_path = certificate_directory / "certificate.pem"
    key_path = certificate_directory / "key.pem"
    subprocess.run(
        [
            openssl_program, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_path), "-out", str(certificate_path),
            "-days", "2", "-subj", "/CN=localhost",
            "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return certificate_path, key_path


class TestClientOverTls:
    def test_calls_over_wss_carry_large_messages_both_ways_at_once(
        self, scripted_server, localhost_certificate, monkeypatch
    ):
        """
        For a wss:// address the client's writer is given a TLS socket. A
        TLS socket takes no flags on send(), and one that does not block
        cannot be read and written at the same moment; both once broke this.
        """
        certificate_path, key_path = localhost_certificate
        server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_tls.load_cert_chain(certificate_path, key_path)
        # The client verifies the server against the default trust store.
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate_path))
        answer_content = b"r" * (512 * 1024)

        def answers_every_call_with_half_a_megabyte(server, websocket):
            for websocket_message in websocket:
                client_frame = websocket_pb2.ClientFrame.FromString(websocket_message)
                send_server_frame(
                    websocket,
                    call_id=client_frame.call_id,
                    message=linuxcnc_pb2.ReadFileResponse(
                        content=answer_content
                    ).SerializeToString(),
                )
                send_server_frame(websocket, call_id=client_frame.call_id, end=end_of_call())

        server = scripted_server(answers_every_call_with_half_a_megabyte, ssl=server_tls)
        secure_url = server.url.replace("ws://127.0.0.1", "wss://localhost")
        calls_per_thread = 8
        with WebSocketClient(secure_url) as websocket_client:
            def upload_and_read():
                answer_sizes = []
                for _ in range(calls_per_thread):
                    read_response = websocket_client.call_unary(
                        READ_FILE_METHOD,
                        # 600 kB up for every 512 KiB down.
                        linuxcnc_pb2.UploadFileRequest(
                            filename="up.ngc", content="G0 X0\n" * 100_000
                        ),
                        linuxcnc_pb2.ReadFileResponse,
                        timeout=STEP_TIMEOUT_SECONDS,
                    )
                    answer_sizes.append(len(read_response.content))
                return answer_sizes

            with futures.ThreadPoolExecutor(
                max_workers=4, thread_name_prefix="test-caller"
            ) as callers:
                answer_sizes_per_thread = [
                    caller.result(timeout=4 * STEP_TIMEOUT_SECONDS)
                    for caller in [callers.submit(upload_and_read) for _ in range(4)]
                ]

        assert answer_sizes_per_thread == [[len(answer_content)] * calls_per_thread] * 4


# =============================================================================
# Random frames
# =============================================================================


class TestRandomStartsAndCancels:
    @pytest.mark.parametrize("random_seed", [0, 1])
    def test_every_call_gets_frames_in_order_and_exactly_one_end(
        self, real_server_bridge, random_seed
    ):
        _, bridge, _ = real_server_bridge
        self.check_random_starts_and_cancels(bridge, random_seed)

    @pytest.mark.parametrize("random_seed", [2, 3])
    def test_every_call_gets_exactly_one_end_while_short_calls_wait(
        self, start_bridge, random_seed
    ):
        """The same with one place for short calls, so most of them wait."""
        bridge = start_bridge(max_short_calls=1)
        waiting_call_count = itertools.count()
        real_add_waiting_call = bridge.add_waiting_call

        def add_waiting_call_and_count(call):
            next(waiting_call_count)
            real_add_waiting_call(call)

        bridge.add_waiting_call = add_waiting_call_and_count
        self.check_random_starts_and_cancels(bridge, random_seed)
        assert next(waiting_call_count) > 10

    @staticmethod
    def check_random_starts_and_cancels(bridge, random_seed):
        """
        Starts of every kind and cancels in a random order, fixed by the
        seed, with ids reused as soon as their call has ended. Per call:
        nothing for an id that is not running, `headers` only first, and
        every call ends.

        Few streams get to send `headers` here, in some runs none: most
        refusals are of long-running calls and are sent 50 ms late, a
        stream's frame waits until the connection's queue is empty, and a
        stream cancelled meanwhile sends only its `end`. So the count of
        `headers` is not checked; `TestStreams` checks them.
        """
        methods_requests_and_timeouts = [
            (GET_STATUS_METHOD, None, None),
            (GET_STATUS_METHOD, None, 1),
            (GET_STATUS_METHOD, None, 0),
            (LIST_FILES_METHOD, None, None),
            (SEND_COMMAND_METHOD, estop_command(), 0),
            (SEND_COMMAND_METHOD, estop_command(), None),
            (SEND_COMMAND_METHOD, EncodedRequest(b"\xff\xff"), None),
            (STREAM_STATUS_METHOD, linuxcnc_pb2.StreamStatusRequest(interval_ms=1), None),
            (STREAM_STATUS_METHOD, None, 3),
            (STREAM_ERRORS_METHOD, None, None),
            (STREAM_ERRORS_METHOD, None, 2),
            (WAIT_COMPLETE_METHOD, None, None),
            (WAIT_COMPLETE_METHOD, blocking_wait_request(), 50),
            ("/linuxcnc.LinuxCNCService/NoSuchMethod", None, None),
            (WATCH_VALUES_METHOD, None, None),
            ("/grpc.health.v1.Health/Watch", None, None),
        ]
        random_choices = random.Random(random_seed)
        rule_violations = []
        state_lock = threading.Lock()
        # call id -> "started", "headers" or "messages"
        phase_by_running_call_id = {}
        free_call_ids = list(range(40))
        sending_is_over = threading.Event()
        frame_count_by_kind = collections.Counter()

        with open_raw_connection(bridge) as raw_connection:
            def check_received_frames():
                try:
                    while True:
                        server_frame = receive_frame(raw_connection)
                        frame_kind = server_frame.WhichOneof("kind")
                        with state_lock:
                            frame_count_by_kind[frame_kind] += 1
                            phase = phase_by_running_call_id.get(server_frame.call_id)
                            if phase is None:
                                rule_violations.append(
                                    f"{frame_kind} for call {server_frame.call_id}, "
                                    "which is not running"
                                )
                            elif frame_kind == "headers":
                                if phase != "started":
                                    rule_violations.append(f"headers after {phase}")
                                phase_by_running_call_id[server_frame.call_id] = "headers"
                            elif frame_kind == "message":
                                phase_by_running_call_id[server_frame.call_id] = "messages"
                            else:
                                del phase_by_running_call_id[server_frame.call_id]
                                free_call_ids.append(server_frame.call_id)
                            if sending_is_over.is_set() and not phase_by_running_call_id:
                                return
                except Exception as receive_error:
                    rule_violations.append(f"the connection ended: {receive_error!r}")

            checking_thread = threading.Thread(target=check_received_frames, name="test-checker")
            checking_thread.start()
            try:
                sending_until = time.monotonic() + 1.5
                while time.monotonic() < sending_until and checking_thread.is_alive():
                    with state_lock:
                        if random_choices.random() < 0.6 and free_call_ids:
                            call_id = free_call_ids.pop(
                                random_choices.randrange(len(free_call_ids))
                            )
                            method, request, timeout_ms = random_choices.choice(
                                methods_requests_and_timeouts
                            )
                            phase_by_running_call_id[call_id] = "started"
                            send_start(raw_connection, call_id, method, request, timeout_ms)
                        elif phase_by_running_call_id:
                            send_cancel(
                                raw_connection,
                                random_choices.choice(sorted(phase_by_running_call_id)),
                            )
                        else:
                            send_cancel(raw_connection, random_choices.randrange(1000))
                    if random_choices.random() < 0.3:
                        time.sleep(random_choices.random() * 0.003)
                with state_lock:
                    sending_is_over.set()
                    calls_left_running = sorted(phase_by_running_call_id)
                    for call_id in calls_left_running:
                        send_cancel(raw_connection, call_id)
                if not calls_left_running:
                    # Nothing to wait for; the checker ends with the connection.
                    raw_connection.close()
                checking_thread.join(STEP_TIMEOUT_SECONDS)
                with state_lock:
                    assert not phase_by_running_call_id, (
                        f"no end for calls {sorted(phase_by_running_call_id)} after their cancel"
                    )
            finally:
                raw_connection.close()
                checking_thread.join()

        if not calls_left_running:
            rule_violations = [
                violation for violation in rule_violations
                if not violation.startswith("the connection ended")
            ]
        assert rule_violations == []
        # It did exercise calls of each outcome.
        assert frame_count_by_kind["end"] > 50
        assert frame_count_by_kind["message"] > 0


# =============================================================================
# Imports and the mock server's flag
# =============================================================================


def test_bridge_and_client_import_without_linuxcnc_or_the_server():
    import_check = (
        "import sys\n"
        "sys.modules['linuxcnc'] = None\n"
        "sys.modules['hal'] = None\n"
        "import linuxcnc_grpc.websocket_bridge\n"
        "import linuxcnc_grpc.websocket_client\n"
        "loaded = [name for name in ('linuxcnc_grpc.server', 'linuxcnc_grpc.linuxcnc_service',\n"
        "          'linuxcnc_grpc.hal_service') if name in sys.modules]\n"
        "assert not loaded, loaded\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", import_check],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PYTHONPATH": str(Path(websocket_bridge.__file__).parent.parent), "PATH": ""},
    )

    assert completed.returncode == 0, completed.stderr


class MockServerProcess:
    """
    `tests/mock_server.py` as a child process. A context manager, so the
    process is under cleanup from the moment it exists; the ports from its
    READY lines are waited for inside, with one time limit for both.
    """

    def __init__(self, host):
        self.process = subprocess.Popen(
            [
                sys.executable, str(MOCK_SERVER_PATH),
                "--host", host,
                # Port 0 for both: the mock reports the ports it was given.
                "--port", "0",
                "--websocket-port", "0",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self._output_lines = queue.SimpleQueue()
        self._output_reader = threading.Thread(
            target=self._read_output, name="test-mock-output", daemon=True
        )
        self._output_reader.start()

    def _read_output(self):
        for output_line in self.process.stdout:
            self._output_lines.put(output_line)
        self._output_lines.put(None)  # the process closed its output

    def __enter__(self):
        return self

    def __exit__(self, exception_type, exception, traceback):
        self.stop()
        return False

    def wait_for_ports(self):
        """
        The (gRPC port, WebSocket port) from the two lines test runners in
        every language wait for, in this order.
        """
        ready_deadline = time.monotonic() + STEP_TIMEOUT_SECONDS
        ports = []
        for line_prefix in ("READY:", "WEBSOCKET_READY:"):
            try:
                ready_line = self._output_lines.get(
                    timeout=max(0.0, ready_deadline - time.monotonic())
                )
            except queue.Empty:
                raise AssertionError(
                    f"the mock server printed no {line_prefix} line within "
                    f"{STEP_TIMEOUT_SECONDS} s"
                ) from None
            assert ready_line is not None, (
                f"the mock server ended (exit status {self.process.wait()}) "
                f"before its {line_prefix} line"
            )
            assert ready_line.startswith(line_prefix), ready_line
            ports.append(int(ready_line.removeprefix(line_prefix)))
        return tuple(ports)

    def stop(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        self._output_reader.join()
        self.process.stdout.close()


@pytest.mark.parametrize("stopping_signal", [signal.SIGTERM, signal.SIGINT])
def test_mock_server_websocket_port_flag(no_threads_left_behind, stopping_signal):
    with MockServerProcess("127.0.0.1") as mock_server_process:
        grpc_port, websocket_port = mock_server_process.wait_for_ports()
        assert grpc_port > 0
        assert websocket_port > 0

        # The gRPC port in the READY line is the one that answers.
        with grpc.insecure_channel(f"127.0.0.1:{grpc_port}") as native_channel:
            linuxcnc_pb2_grpc.LinuxCNCServiceStub(native_channel).GetStatus(
                linuxcnc_pb2.GetStatusRequest(), timeout=STEP_TIMEOUT_SECONDS
            )

        with WebSocketClient(f"ws://127.0.0.1:{websocket_port}") as websocket_client:
            stub = LinuxCNCWebSocketStub(websocket_client)
            status = stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
            assert status.task.task_mode == linuxcnc_pb2.MODE_MANUAL
            # A request above gRPC's default limit of 4 MiB gets through the
            # mock's bridge and to the mock server, as on the real server
            # (the mock has no UploadFile).
            with pytest.raises(WebSocketRpcError) as upload_error:
                stub.UploadFile(
                    linuxcnc_pb2.UploadFileRequest(
                        filename="large.ngc", content="x" * (5 * 1024 * 1024)
                    ),
                    timeout=STEP_TIMEOUT_SECONDS,
                )
            assert upload_error.value.code is grpc.StatusCode.UNIMPLEMENTED
            # Left running: the mock server must still stop promptly.
            stream = stub.StreamStatus(linuxcnc_pb2.StreamStatusRequest(interval_ms=10))
            next(stream)

            mock_server_process.process.send_signal(stopping_signal)
            assert mock_server_process.process.wait(timeout=STEP_TIMEOUT_SECONDS) == 0
            with pytest.raises(WebSocketRpcError) as stream_error:
                for _ in stream:
                    pass
            assert stream_error.value.code in (
                grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.CANCELLED
            )


@pytest.mark.skipif(not socket.has_ipv6, reason="needs IPv6")
def test_mock_server_bridge_reaches_a_server_bound_to_an_ipv6_address(no_threads_left_behind):
    with MockServerProcess("[::1]") as mock_server_process:
        _, websocket_port = mock_server_process.wait_for_ports()
        with WebSocketClient(f"ws://[::1]:{websocket_port}") as websocket_client:
            status = LinuxCNCWebSocketStub(websocket_client).GetStatus(
                linuxcnc_pb2.GetStatusRequest(), timeout=STEP_TIMEOUT_SECONDS
            )
            assert status.task.task_mode == linuxcnc_pb2.MODE_MANUAL


# =============================================================================
# A `cancel` frame for a stop
# =============================================================================


class TestCancelFrameForAStop:
    """
    A `cancel` frame from the client does nothing to a stop: cancelled while
    it waits for one of the server's command threads, gRPC would drop it
    before its handler runs, and the stop would never reach LinuxCNC.
    """

    def test_cancel_frame_does_not_drop_a_stop_that_waits_for_a_command_thread(
        self, no_threads_left_behind
    ):
        with stop_queued_behind_busy_command_threads() as (servicer, bridge, raw_connection):
            send_cancel(raw_connection, 2)  # the stop
            send_cancel(raw_connection, 1)  # the command that is not a stop
            # The bridge reads frames in order, so once this call has ended
            # it has acted on both cancels.
            send_start(raw_connection, 3, GET_STATUS_METHOD)
            frames_before_the_release = receive_frames_until_end(raw_connection, 3)
            assert 2 not in [server_frame.call_id for server_frame in frames_before_the_release]
            assert stops_in_flight_of(bridge) == 1

            servicer.release_blocked_waits.set()
            frames_after_the_release = receive_frames_until_end(raw_connection, 2)
            assert wait_until(lambda: QUEUED_STOP_SERIAL in servicer.received_command_serials)
            assert QUEUED_STOP_SERIAL not in servicer.held_commands_cancelled

            frames_by_call_id = collections.defaultdict(list)
            for server_frame in frames_before_the_release + frames_after_the_release:
                frames_by_call_id[server_frame.call_id].append(server_frame)
            # The stop's `end` is its own answer, not CANCELLED.
            assert frame_kinds(frames_by_call_id[2]) == ["message", "end"]
            assert frames_by_call_id[2][-1].end.status_code == status_code_number(
                grpc.StatusCode.OK
            )
            stop_response = linuxcnc_pb2.CommandResponse.FromString(
                frames_by_call_id[2][0].message
            )
            assert stop_response.serial == QUEUED_STOP_SERIAL
            # The command that is not a stop is cancelled as before.
            if not frames_by_call_id[1]:
                frames_by_call_id[1] = receive_frames_until_end(raw_connection, 1)
            assert frames_by_call_id[1][-1].end.status_code == status_code_number(
                grpc.StatusCode.CANCELLED
            )
            assert wait_until(lambda: stops_in_flight_of(bridge) == 0)
            assert QUEUED_COMMAND_SERIAL not in servicer.received_command_serials
