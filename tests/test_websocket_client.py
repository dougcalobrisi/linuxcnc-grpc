"""
The Python WebSocket client against scripted servers: deadlines, interrupted
sends, cancels and call ids, close().

The rule these tests hold the client to (proto/websocket.proto): a call id is
in use from its `start` until its `end` arrives or the connection ends, and a
`start` with an id still in use makes the server close the connection. So the
client must never free an id whose `start` may have gone out before that
call's `end`, and must never send a `cancel` that could reach a newer call
with the same id. Every wait of a caller must end: on the end of the call, on
the end of the connection, at the call's deadline or with close().

Helpers are copied from tests/test_websocket_bridge.py, which tests the bridge
and the client together.
"""

import base64
import contextlib
import gc
import hashlib
import itertools
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import weakref
from pathlib import Path

import grpc
import pytest
from websockets.exceptions import ConnectionClosed
from websockets.frames import Frame, Opcode
from websockets.sync.server import serve as serve_websocket

from linuxcnc_pb import linuxcnc_pb2, websocket_pb2
from linuxcnc_grpc import websocket_client
from linuxcnc_grpc.websocket_bridge import DEFAULT_MAX_MESSAGE_BYTES, WEBSOCKET_SUBPROTOCOL
from linuxcnc_grpc.websocket_client import WebSocketClient, WebSocketRpcError

# Longest any single step of a test may take before it counts as failed.
STEP_TIMEOUT_SECONDS = 10.0

# What "promptly" means: far above what a working client needs on a loaded
# test machine, far below the waits a broken one would sit in.
PROMPT_SECONDS = 2.0

GET_STATUS_METHOD = "/linuxcnc.LinuxCNCService/GetStatus"
STREAM_STATUS_METHOD = "/linuxcnc.LinuxCNCService/StreamStatus"
UPLOAD_FILE_METHOD = "/linuxcnc.LinuxCNCService/UploadFile"

# A timeout far beyond what a frame can carry and what a thread can wait for.
HUGE_TIMEOUT_SECONDS = 10**10

CLIENT_THREAD_NAME_PARTS = ("websocket", "recv_events", "keepalive")


def client_thread_names():
    return sorted(
        thread.name
        for thread in threading.enumerate()
        if any(name_part in thread.name for name_part in CLIENT_THREAD_NAME_PARTS)
    )


@pytest.fixture
def no_threads_left_behind():
    """Fails a test that leaves a client, connection or server thread running."""
    yield
    deadline = time.monotonic() + STEP_TIMEOUT_SECONDS
    while client_thread_names() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert client_thread_names() == []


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


class BackgroundCall:
    """Runs `function` in a thread and keeps what it returned or raised."""

    def __init__(self, function):
        self.outcome = []
        self._thread = threading.Thread(target=self._run, args=(function,),
                                        name="test-background-call", daemon=True)
        self._thread.start()

    def _run(self, function):
        try:
            self.outcome.append(("returned", function()))
        except BaseException as error:
            self.outcome.append(("raised", error))

    def is_running(self):
        return self._thread.is_alive()

    def result_within(self, seconds):
        self._thread.join(seconds)
        assert self.outcome, f"still blocked after {seconds} s"
        return self.outcome[0]


class ScriptedServer:
    """
    A WebSocket server that does what a test tells it, in place of the
    bridge: `handler(scripted_server, websocket)` runs for each connection.
    """

    def __init__(self, handler, **serve_options):
        self._handler = handler
        # Every ClientFrame a handler read with read_client_frame().
        self.frames_received = []
        # The connection of the last client, for tests that send from outside
        # the handler.
        self.connection = None
        # Set when the test is over, for handlers that wait.
        self.released = threading.Event()
        # Set by a test to let `reads_nothing_until_told` begin to read.
        self.may_read = threading.Event()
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
        self.connection = websocket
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
        self.may_read.set()
        self._websocket_server.shutdown()
        self._serve_thread.join()


def reads_and_never_answers(scripted_server, websocket):
    while True:
        scripted_server.read_client_frame(websocket)


def reads_nothing_until_told(scripted_server, websocket):
    """
    A slow server: takes nothing until the test sets `may_read` (stopping
    the server sets it too), however long that takes. Start the server with
    max_queue=1, so that `websockets` stops taking data from the socket as
    well once one frame waits for this handler.
    """
    scripted_server.may_read.wait()
    reads_and_never_answers(scripted_server, websocket)


class ClockThatCanBeStopped:
    """
    Stands in for the `time` module of `websocket_client`, so that a test
    decides when a deadline has passed for the client: `monotonic()` is the
    real one until `stop_at(moment)`, and that moment from then on. Waits
    still take real time.
    """

    def __init__(self):
        self._stopped_at = None

    def monotonic(self):
        if self._stopped_at is not None:
            return self._stopped_at
        return time.monotonic()

    def stop_at(self, moment, pending_call):
        """Stop the clock at `moment` and wake whoever waits for `pending_call`."""
        self._stopped_at = moment
        with pending_call._state:
            pending_call._state.notify_all()

    def __getattr__(self, attribute_name):
        return getattr(time, attribute_name)


def stays_pending(writer, seconds=0.3):
    """Whether bytes wait in the writer's queue for all of `seconds`."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not writer.pending_bytes:
            return False
        time.sleep(0.01)
    return True


def stall_the_writer(websocket_client_under_test):
    """
    Start calls on a server that reads nothing until the socket takes no
    more and bytes stay in the client's writer queue, fewer than the client
    lets wait before it holds further requests back. Returns the streams of
    those calls, to be kept (a dropped stream is cancelled).
    """
    filler_request = linuxcnc_pb2.UploadFileRequest(filename="filler.ngc", content="x" * 200_000)
    filler_streams = []
    for _ in range(400):
        filler_streams.append(
            websocket_client_under_test.call_stream(
                UPLOAD_FILE_METHOD, filler_request, linuxcnc_pb2.UploadFileResponse
            )
        )
        if stays_pending(websocket_client_under_test._writer):
            assert websocket_client_under_test._writer.pending_bytes <= 1024 * 1024
            return filler_streams
    raise AssertionError("the server went on taking data")


def newest_pending_call(websocket_client_under_test):
    with websocket_client_under_test._lock:
        return max(
            websocket_client_under_test._pending_calls_by_id.values(),
            key=lambda pending_call: pending_call.call_id,
        )


def start_is_in_the_writer_queue(pending_call):
    write_ticket = pending_call.write_ticket
    return write_ticket is not None and write_ticket.queued_entry_count > 0


def send_server_frame(websocket, **frame_fields):
    websocket.send(websocket_pb2.ServerFrame(**frame_fields).SerializeToString())


def end_of_call(status_code=grpc.StatusCode.OK, status_message=""):
    return websocket_pb2.CallEnd(
        status_code=status_code.value[0], status_message=status_message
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


def get_status_through(websocket_client_under_test, **call_options):
    return websocket_client_under_test.call_unary(
        GET_STATUS_METHOD,
        linuxcnc_pb2.GetStatusRequest(),
        linuxcnc_pb2.LinuxCNCStatus,
        **call_options,
    )


def start_status_stream(websocket_client_under_test, **call_options):
    return websocket_client_under_test.call_stream(
        STREAM_STATUS_METHOD,
        linuxcnc_pb2.StreamStatusRequest(),
        linuxcnc_pb2.LinuxCNCStatus,
        **call_options,
    )


def frame_kind(encoded_client_frame):
    return websocket_pb2.ClientFrame.FromString(encoded_client_frame).WhichOneof("kind")


def interrupt_the_main_thread():
    """
    Ctrl+C for the test's main thread. A real signal, so that it also wakes a
    wait without a timeout (`_thread.interrupt_main()` would not).
    """
    signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)


class MainThreadInterrupts:
    """
    SIGINT for a test that sends itself one: a KeyboardInterrupt only inside
    `expected()`. One that lands anywhere else is recorded and fails the test,
    instead of reaching pytest, which takes it for the user's Ctrl+C and ends
    the whole session.
    """

    def __init__(self):
        self.expecting_interrupt = False
        self.stray_interrupts = 0

    def handle(self, signal_number, frame):
        if self.expecting_interrupt:
            raise KeyboardInterrupt
        self.stray_interrupts += 1

    @contextlib.contextmanager
    def expected(self):
        self.expecting_interrupt = True
        try:
            yield
        finally:
            self.expecting_interrupt = False


@pytest.fixture
def main_thread_interrupts():
    interrupts = MainThreadInterrupts()
    previous_handler = signal.signal(signal.SIGINT, interrupts.handle)
    try:
        yield interrupts
    finally:
        signal.signal(signal.SIGINT, previous_handler)
    if interrupts.stray_interrupts:
        pytest.fail(
            f"{interrupts.stray_interrupts} SIGINT arrived outside the block that expected it"
        )


def hold_the_room_until(websocket_client_under_test, monkeypatch, room_given):
    """
    Make the client's writer report no room until `room_given` is set, as
    when the server is far behind with reading. Returns an event that is set
    once a send has begun to wait; its `waits_in_progress` list has one entry
    for every wait that has not returned. A wait ends without room, as the
    real one does, once its `stop_waiting` returns True (the client is
    closing), which it looks at every 10 ms.

    Only waits for the room a start needs before close()
    (`SEND_BUFFER_BYTES`) are held: the server is behind, but by less than
    the writer can hold. A wait for more room (a stop flushed by close())
    is the real one. A stop's `reserve_room` is held the same way, and then
    reserves for real.
    """
    writer = websocket_client_under_test._writer
    real_wait_for_room = writer.wait_for_room
    real_reserve_room = writer.reserve_room
    waiting_for_room = threading.Event()
    waiting_for_room.waits_in_progress = []

    def reserve_room_held_by_the_test(write_ticket, byte_count, room_limit_bytes,
                                      timeout_seconds=None, stop_waiting=None):
        if not wait_for_room_held_by_the_test(room_limit_bytes, timeout_seconds, stop_waiting):
            return False
        return real_reserve_room(
            write_ticket, byte_count, room_limit_bytes, timeout_seconds, stop_waiting
        )

    def wait_for_room_held_by_the_test(room_limit_bytes, timeout_seconds=None,
                                       stop_waiting=None):
        if room_limit_bytes > websocket_client.SEND_BUFFER_BYTES:
            return real_wait_for_room(room_limit_bytes, timeout_seconds, stop_waiting)
        waiting_for_room.waits_in_progress.append(timeout_seconds)
        waiting_for_room.set()
        try:
            wait_ends_at = time.monotonic() + (
                STEP_TIMEOUT_SECONDS if timeout_seconds is None
                else min(timeout_seconds, STEP_TIMEOUT_SECONDS)
            )
            while not room_given.is_set():
                if stop_waiting is not None and stop_waiting():
                    return False
                seconds_left = wait_ends_at - time.monotonic()
                if seconds_left <= 0:
                    return False
                room_given.wait(min(0.01, seconds_left))
            return real_wait_for_room(room_limit_bytes, timeout_seconds, stop_waiting)
        finally:
            waiting_for_room.waits_in_progress.pop()

    monkeypatch.setattr(writer, "wait_for_room", wait_for_room_held_by_the_test)
    monkeypatch.setattr(writer, "reserve_room", reserve_room_held_by_the_test)
    return waiting_for_room


class TestTimeoutBoundsTheSend:
    def test_start_still_waiting_for_room_at_its_timeout_is_never_sent(
        self, scripted_server, monkeypatch
    ):
        """A command must not be dispatched after its timeout."""
        # A call that ends before this has ended at its timeout.
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 60.0)
        server = scripted_server(reads_and_never_answers)
        room_given = threading.Event()
        with WebSocketClient(server.url) as websocket_client_under_test:
            waiting_for_room = hold_the_room_until(
                websocket_client_under_test, monkeypatch, room_given
            )
            try:
                call_started = time.monotonic()
                outcome_kind, call_error = outcome_within(
                    STEP_TIMEOUT_SECONDS,
                    lambda: get_status_through(websocket_client_under_test, timeout=0.3),
                )
                seconds_taken = time.monotonic() - call_started
                # No room has come, and the sender thread does not go on
                # waiting for it on behalf of the call that has expired.
                assert wait_until(lambda: not waiting_for_room.waits_in_progress)
            finally:
                # After the timeout and long before the local deadline.
                room_given.set()

            assert outcome_kind == "raised"
            assert call_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
            # A call made now goes out, and the expired one never did.
            kept_stream = start_status_stream(websocket_client_under_test)  # held, or it is cancelled
            assert wait_until(lambda: len(server.frames_received) >= 1)
            time.sleep(0.2)
            assert [
                client_frame.start.method for client_frame in server.frames_received
            ] == [STREAM_STATUS_METHOD]
            assert "Nothing was sent" in call_error.details
            assert seconds_taken >= 0.3
            assert websocket_client_under_test._pending_calls_by_id == {
                kept_stream._pending_call.call_id: kept_stream._pending_call
            }

    def test_timeout_bounds_the_wait_behind_another_call_that_waits_for_room(
        self, scripted_server, monkeypatch
    ):
        server = scripted_server(reads_and_never_answers)
        room_given = threading.Event()
        with WebSocketClient(server.url) as websocket_client_under_test:
            waiting_for_room = hold_the_room_until(
                websocket_client_under_test, monkeypatch, room_given
            )
            try:
                # Has no timeout: waits for room as long as it takes.
                call_without_timeout = BackgroundCall(
                    lambda: start_status_stream(websocket_client_under_test)
                )
                assert waiting_for_room.wait(STEP_TIMEOUT_SECONDS)

                outcome_kind, call_error = outcome_within(
                    PROMPT_SECONDS,
                    lambda: get_status_through(websocket_client_under_test, timeout=0.3),
                )
                assert outcome_kind == "raised"
                assert call_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
                assert call_without_timeout.is_running()
            finally:
                room_given.set()

            outcome_kind, _ = call_without_timeout.result_within(STEP_TIMEOUT_SECONDS)
            assert outcome_kind == "returned"
            assert wait_until(lambda: len(server.frames_received) >= 1)
            time.sleep(0.2)
            assert [
                client_frame.start.method for client_frame in server.frames_received
            ] == [STREAM_STATUS_METHOD]

    def test_zero_timeout_fails_with_nothing_sent(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            with pytest.raises(WebSocketRpcError) as call_error:
                get_status_through(websocket_client_under_test, timeout=0)

            assert call_error.value.code is grpc.StatusCode.DEADLINE_EXCEEDED
            kept_stream = start_status_stream(websocket_client_under_test)  # held, or it is cancelled
            assert wait_until(lambda: len(server.frames_received) >= 1)
            time.sleep(0.2)
            assert [
                client_frame.start.method for client_frame in server.frames_received
            ] == [STREAM_STATUS_METHOD]

    def test_time_spent_waiting_to_send_is_not_taken_off_the_deadline_sent(
        self, scripted_server, monkeypatch
    ):
        server = scripted_server(reads_and_never_answers)
        room_given = threading.Event()
        with WebSocketClient(server.url) as websocket_client_under_test:
            hold_the_room_until(websocket_client_under_test, monkeypatch, room_given)
            room_timer = threading.Timer(0.5, room_given.set)
            room_timer.start()
            try:
                kept_stream = start_status_stream(websocket_client_under_test, timeout=30)  # held
            finally:
                room_timer.join()

            assert wait_until(lambda: len(server.frames_received) == 1)
            assert server.frames_received[0].start.timeout_ms == 30000
            assert not kept_stream._pending_call.is_over


class TestStartBehindASlowServer:
    """
    The `start` frame is with the connection, in its writer's queue behind
    bytes a slow server has not taken. A real server that does not read; the
    socket decides what has gone out.
    """

    def frames_the_server_reads_up_to_a_marker_call(self, server, websocket_client_under_test):
        """Let the server read; return every frame it got up to a call started now."""
        marker_stream = start_status_stream(websocket_client_under_test)
        server.may_read.set()
        marker_call_id = marker_stream._pending_call.call_id
        assert wait_until(
            lambda: any(
                client_frame.call_id == marker_call_id for client_frame in server.frames_received
            )
        )
        time.sleep(0.2)
        return marker_stream, list(server.frames_received)

    def test_start_still_queued_at_its_timeout_is_taken_back_and_never_sent(
        self, scripted_server, monkeypatch
    ):
        client_clock = ClockThatCanBeStopped()
        monkeypatch.setattr(websocket_client, "time", client_clock)
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        with WebSocketClient(server.url) as websocket_client_under_test:
            filler_streams = stall_the_writer(websocket_client_under_test)
            filler_call_ids = {stream._pending_call.call_id for stream in filler_streams}

            # Far longer than the hand-over below can take; the test makes
            # it pass on the client's clock.
            call_with_timeout = BackgroundCall(
                lambda: get_status_through(websocket_client_under_test, timeout=60)
            )
            # It is handed to the connection, not held back for lack of
            # room, and `websockets` wrote it in the thread that sent it.
            assert wait_until(
                lambda: len(websocket_client_under_test._pending_calls_by_id)
                == len(filler_call_ids) + 1
            )
            expiring_call = newest_pending_call(websocket_client_under_test)
            assert wait_until(
                lambda: start_is_in_the_writer_queue(expiring_call)
                and expiring_call.start_outcome is websocket_client._START_SENT
            )
            bytes_waiting_with_the_start = websocket_client_under_test._writer.pending_bytes

            # Past the timeout, and short of the local deadline a second later.
            client_clock.stop_at(
                (expiring_call.send_deadline + expiring_call.local_deadline) / 2,
                expiring_call,
            )
            outcome_kind, call_error = call_with_timeout.result_within(STEP_TIMEOUT_SECONDS)
            assert outcome_kind == "raised"
            assert call_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
            assert "Nothing was sent" in call_error.details
            # Its id is free and its bytes are out of the queue.
            assert set(websocket_client_under_test._pending_calls_by_id) == filler_call_ids
            assert expiring_call.write_ticket.withdrawn
            assert not expiring_call.write_ticket.transmission_begun
            assert websocket_client_under_test._writer.pending_bytes < bytes_waiting_with_the_start

            marker_stream, frames_read = self.frames_the_server_reads_up_to_a_marker_call(
                server, websocket_client_under_test
            )
            # Neither the expired `start` nor a cancel for it ever arrives.
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == (
                ["start"] * (len(filler_streams) + 1)
            )
            assert [client_frame.start.method for client_frame in frames_read] == (
                [UPLOAD_FILE_METHOD] * len(filler_streams) + [STREAM_STATUS_METHOD]
            )
            del marker_stream

    def test_queued_start_of_a_stream_nobody_waits_for_is_dropped_at_its_timeout(
        self, scripted_server
    ):
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        with WebSocketClient(server.url) as websocket_client_under_test:
            filler_streams = stall_the_writer(websocket_client_under_test)
            filler_call_ids = {stream._pending_call.call_id for stream in filler_streams}

            unread_stream = start_status_stream(websocket_client_under_test, timeout=0.3)
            assert start_is_in_the_writer_queue(unread_stream._pending_call)
            time.sleep(0.5)  # nobody iterates the stream while its timeout passes

            marker_stream, frames_read = self.frames_the_server_reads_up_to_a_marker_call(
                server, websocket_client_under_test
            )
            assert [client_frame.start.method for client_frame in frames_read] == (
                [UPLOAD_FILE_METHOD] * len(filler_streams) + [STREAM_STATUS_METHOD]
            )
            assert frames_read[-1].call_id == marker_stream._pending_call.call_id
            assert not frames_read[-1].start.HasField("timeout_ms")

            with pytest.raises(WebSocketRpcError) as stream_error:
                next(unread_stream)
            assert stream_error.value.code is grpc.StatusCode.DEADLINE_EXCEEDED
            assert "Nothing was sent" in stream_error.value.details
            assert set(websocket_client_under_test._pending_calls_by_id) == filler_call_ids | {
                marker_stream._pending_call.call_id
            }
            time.sleep(0.2)
            assert len(server.frames_received) == len(frames_read)  # no cancel either

    def test_cancel_of_a_start_still_queued_takes_it_back(self, scripted_server):
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        with WebSocketClient(server.url) as websocket_client_under_test:
            filler_streams = stall_the_writer(websocket_client_under_test)
            filler_call_ids = {stream._pending_call.call_id for stream in filler_streams}

            cancelled_stream = start_status_stream(websocket_client_under_test)
            assert start_is_in_the_writer_queue(cancelled_stream._pending_call)
            cancelled_stream.cancel()

            with pytest.raises(WebSocketRpcError) as stream_error:
                next(cancelled_stream)
            assert stream_error.value.code is grpc.StatusCode.CANCELLED
            assert "before its request was sent" in stream_error.value.details
            assert set(websocket_client_under_test._pending_calls_by_id) == filler_call_ids

            marker_stream, frames_read = self.frames_the_server_reads_up_to_a_marker_call(
                server, websocket_client_under_test
            )
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == (
                ["start"] * (len(filler_streams) + 1)
            )
            assert frames_read[-1].call_id == marker_stream._pending_call.call_id

    def test_start_that_has_left_the_queue_at_its_timeout_keeps_its_id_and_is_cancelled(
        self, scripted_server
    ):
        """
        The writer has begun on the frame, so it goes out whole however late
        the server takes it; the call is cancelled, not taken back.
        """
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        with WebSocketClient(server.url) as websocket_client_under_test:
            # Small frames, which leave the client at once, until the server
            # side takes no more frames in.
            small_streams = [
                start_status_stream(websocket_client_under_test) for _ in range(4)
            ]
            assert wait_until(lambda: not websocket_client_under_test._writer.pending_bytes)
            time.sleep(0.2)

            # The writer's queue is empty, so the writer begins on this
            # frame at once. It is far larger than the socket buffers.
            large_request = linuxcnc_pb2.UploadFileRequest(
                filename="large.ngc", content="x" * (10 * 1024 * 1024)
            )
            call_started = time.monotonic()
            large_call = BackgroundCall(
                lambda: websocket_client_under_test.call_unary(
                    UPLOAD_FILE_METHOD, large_request, linuxcnc_pb2.UploadFileResponse,
                    timeout=0.4,
                )
            )
            assert wait_until(
                lambda: len(websocket_client_under_test._pending_calls_by_id) == 5
            )
            large_pending_call = newest_pending_call(websocket_client_under_test)
            assert wait_until(
                lambda: large_pending_call.write_ticket is not None
                and large_pending_call.write_ticket.transmission_begun
            )

            # Past the timeout the call is still running: the server may
            # have it. It is given up at the local deadline.
            time.sleep(max(0.0, 0.4 + 0.3 - (time.monotonic() - call_started)))
            assert large_call.is_running()
            outcome_kind, call_error = large_call.result_within(PROMPT_SECONDS)
            assert outcome_kind == "raised"
            assert call_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
            assert "Nothing was sent" not in call_error.details
            assert time.monotonic() - call_started >= 1.39
            assert not large_pending_call.write_ticket.withdrawn
            # No `end` has come: the id stays taken.
            assert (
                websocket_client_under_test._pending_calls_by_id[large_pending_call.call_id]
                is large_pending_call
            )

            server.may_read.set()
            assert wait_until(lambda: len(server.frames_received) == 6)
            large_start, cancel_of_the_large_call = server.frames_received[4:]
            assert large_start.call_id == large_pending_call.call_id
            assert len(large_start.start.request) > 10 * 1024 * 1024
            assert large_start.start.timeout_ms == 400
            assert cancel_of_the_large_call.WhichOneof("kind") == "cancel"
            assert cancel_of_the_large_call.call_id == large_pending_call.call_id
            del small_streams

    def test_start_still_queued_when_its_send_is_interrupted_is_taken_back(
        self, scripted_server, monkeypatch
    ):
        """
        The sending thread is interrupted once the frame is in the writer's
        queue: the frame provably has not gone out, so it is removed and the
        id is free, where a frame that may have gone out keeps its id.
        """
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        with WebSocketClient(server.url) as websocket_client_under_test:
            filler_streams = stall_the_writer(websocket_client_under_test)
            filler_call_ids = {stream._pending_call.call_id for stream in filler_streams}
            real_send = websocket_client_under_test._websocket.send

            def send_then_interrupt(encoded_frame):
                real_send(encoded_frame)
                raise KeyboardInterrupt

            with monkeypatch.context() as patched:
                patched.setattr(websocket_client_under_test._websocket, "send", send_then_interrupt)
                with pytest.raises(KeyboardInterrupt):
                    get_status_through(websocket_client_under_test)

            assert wait_until(
                lambda: set(websocket_client_under_test._pending_calls_by_id) == filler_call_ids
            )
            marker_stream, frames_read = self.frames_the_server_reads_up_to_a_marker_call(
                server, websocket_client_under_test
            )
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == (
                ["start"] * (len(filler_streams) + 1)
            )
            assert frames_read[-1].call_id == marker_stream._pending_call.call_id

    def test_timeout_bounds_the_wait_for_a_hand_over_that_does_not_return(
        self, scripted_server, monkeypatch
    ):
        """
        Handing the frame to `websockets` can wait (for a closing handshake
        that holds the connection's lock). The caller's timeout bounds it.
        """
        # A call that ends before this has ended at its timeout.
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 60.0)
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_send = websocket_client_under_test._websocket.send
            send_may_go_on = threading.Event()

            def send_that_waits_first(encoded_frame):
                if frame_kind(encoded_frame) == "start":
                    send_may_go_on.wait(STEP_TIMEOUT_SECONDS)
                real_send(encoded_frame)

            monkeypatch.setattr(websocket_client_under_test._websocket, "send", send_that_waits_first)
            try:
                call_started = time.monotonic()
                outcome_kind, call_error = outcome_within(
                    STEP_TIMEOUT_SECONDS,
                    lambda: get_status_through(websocket_client_under_test, timeout=0.3),
                )
                seconds_taken = time.monotonic() - call_started
            finally:
                send_may_go_on.set()

            assert outcome_kind == "raised"
            assert call_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
            assert "being sent" in call_error.details
            assert seconds_taken >= 0.29
            # The frame went to the writer after its timeout. The writer
            # dropped it there, or the caller's cancel took it back.
            assert wait_until(lambda: websocket_client_under_test._pending_calls_by_id == {})
            time.sleep(0.2)
            assert server.frames_received == []


class TestInterruptedSend:
    def test_start_interrupted_once_handed_over_keeps_its_id_and_is_cancelled(
        self, scripted_server, monkeypatch
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_send = websocket_client_under_test._websocket.send

            def send_then_interrupt(encoded_frame):
                real_send(encoded_frame)
                if frame_kind(encoded_frame) == "start":
                    # Once the frame has left the writer's queue. (While it
                    # is there, the cancel takes it back instead.)
                    assert wait_until(lambda: not websocket_client_under_test._writer.pending_bytes)
                    raise KeyboardInterrupt

            with monkeypatch.context() as patched:
                patched.setattr(websocket_client_under_test._websocket, "send", send_then_interrupt)
                with pytest.raises(KeyboardInterrupt):
                    start_status_stream(websocket_client_under_test)

            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            interrupted_call_id = server.frames_received[0].call_id
            assert server.frames_received[1].call_id == interrupted_call_id
            # The server has not ended the call: its id stays taken.
            assert interrupted_call_id in websocket_client_under_test._pending_calls_by_id
            websocket_client_under_test._call_id_counter = itertools.count(interrupted_call_id)
            kept_stream = start_status_stream(websocket_client_under_test)  # held, or it is cancelled
            assert wait_until(lambda: len(server.frames_received) == 3)
            assert server.frames_received[2].call_id != interrupted_call_id

            # Once the server ends it, the id is free again.
            send_server_frame(
                server.connection,
                call_id=interrupted_call_id,
                end=end_of_call(grpc.StatusCode.CANCELLED),
            )
            assert wait_until(
                lambda: interrupted_call_id
                not in websocket_client_under_test._pending_calls_by_id
            )

    def test_caller_interrupted_while_its_start_is_handed_over_cancels_the_call(
        self, scripted_server, monkeypatch, main_thread_interrupts
    ):
        """Ctrl+C in the calling thread while the frame is on its way."""
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_send = websocket_client_under_test._websocket.send
            interrupt_caught = threading.Event()

            def send_and_interrupt_the_caller(encoded_frame):
                real_send(encoded_frame)
                if frame_kind(encoded_frame) == "start":
                    assert wait_until(lambda: not websocket_client_under_test._writer.pending_bytes)
                    interrupt_the_main_thread()
                    # Old code ran this in the caller's own thread: there the
                    # interrupt arrives inside this wait.
                    interrupt_caught.wait(STEP_TIMEOUT_SECONDS)

            with monkeypatch.context() as patched:
                patched.setattr(
                    websocket_client_under_test._websocket, "send", send_and_interrupt_the_caller
                )
                try:
                    with pytest.raises(KeyboardInterrupt), main_thread_interrupts.expected():
                        start_status_stream(websocket_client_under_test)
                finally:
                    interrupt_caught.set()

                assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            interrupted_call_id = server.frames_received[0].call_id
            assert server.frames_received[1].call_id == interrupted_call_id
            assert interrupted_call_id in websocket_client_under_test._pending_calls_by_id

    def test_caller_interrupted_before_its_start_went_out_frees_the_id_and_sends_nothing(
        self, scripted_server, monkeypatch, main_thread_interrupts
    ):
        server = scripted_server(reads_and_never_answers)
        room_given = threading.Event()
        with WebSocketClient(server.url) as websocket_client_under_test:
            writer = websocket_client_under_test._writer
            real_wait_for_room = writer.wait_for_room

            def interrupt_the_caller_while_there_is_no_room(
                room_limit_bytes, timeout_seconds=None, stop_waiting=None
            ):
                interrupt_the_main_thread()
                room_given.wait(STEP_TIMEOUT_SECONDS)
                return real_wait_for_room(room_limit_bytes, timeout_seconds, stop_waiting)

            with monkeypatch.context() as patched:
                patched.setattr(
                    writer, "wait_for_room", interrupt_the_caller_while_there_is_no_room
                )
                try:
                    with pytest.raises(KeyboardInterrupt), main_thread_interrupts.expected():
                        start_status_stream(websocket_client_under_test)
                finally:
                    room_given.set()

            assert websocket_client_under_test._pending_calls_by_id == {}
            get_status_stream = start_status_stream(websocket_client_under_test)
            assert wait_until(lambda: len(server.frames_received) >= 1)
            time.sleep(0.2)
            assert server.kinds_received() == ["start"]
            assert server.frames_received[0].call_id == get_status_stream._pending_call.call_id

    @pytest.mark.parametrize("make_the_call", [get_status_through, start_status_stream])
    def test_interrupt_as_the_sent_call_is_handed_to_its_caller_cancels_it(
        self, scripted_server, monkeypatch, make_the_call
    ):
        """
        Ctrl+C at the return from `_start_call`, before the caller holds the
        call: for a stream there is no WebSocketStream yet whose finalizer
        could cancel it.
        """
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_start_call = websocket_client_under_test._start_call

            def start_call_interrupted_on_its_return(*start_arguments, **start_options):
                real_start_call(*start_arguments, **start_options)
                # Once the frame has left the writer's queue. (While it is
                # there, the cancel takes it back instead and sends nothing.)
                assert wait_until(lambda: not websocket_client_under_test._writer.pending_bytes)
                raise KeyboardInterrupt

            monkeypatch.setattr(
                websocket_client_under_test, "_start_call", start_call_interrupted_on_its_return
            )
            with pytest.raises(KeyboardInterrupt):
                make_the_call(websocket_client_under_test)

            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            interrupted_call_id = server.frames_received[0].call_id
            assert server.frames_received[1].call_id == interrupted_call_id
            # No `end` has come: the id stays taken, and the call is over here.
            interrupted_call = websocket_client_under_test._pending_calls_by_id[interrupted_call_id]
            assert interrupted_call.final_status[0] is grpc.StatusCode.CANCELLED

    def test_interrupt_while_waiting_for_the_answer_cancels_the_call(
        self, scripted_server, main_thread_interrupts
    ):
        def interrupts_the_caller_once_the_call_started(server, websocket):
            server.read_client_frame(websocket)
            interrupt_the_main_thread()
            reads_and_never_answers(server, websocket)

        server = scripted_server(interrupts_the_caller_once_the_call_started)
        with WebSocketClient(server.url) as websocket_client_under_test:
            with pytest.raises(KeyboardInterrupt), main_thread_interrupts.expected():
                get_status_through(websocket_client_under_test)

            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            assert server.frames_received[1].call_id == server.frames_received[0].call_id


class TestWaitForHeadersDeadline:
    def test_wait_for_headers_without_a_timeout_ends_at_the_call_deadline(
        self, scripted_server, monkeypatch
    ):
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 0.2)
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test, timeout=0.2)
            call_started = time.monotonic()

            outcome_kind, headers_error = outcome_within(
                PROMPT_SECONDS, lambda: stream.wait_for_headers(None)
            )

            assert outcome_kind == "raised"
            assert headers_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
            assert time.monotonic() - call_started < 0.4 + PROMPT_SECONDS / 2
            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            # Iterating reports the same end.
            with pytest.raises(WebSocketRpcError) as stream_error:
                next(stream)
            assert stream_error.value.code is grpc.StatusCode.DEADLINE_EXCEEDED

    def test_wait_for_headers_longer_than_the_call_deadline_ends_at_the_deadline(
        self, scripted_server, monkeypatch
    ):
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 0.2)
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test, timeout=0.2)

            outcome_kind, headers_error = outcome_within(
                PROMPT_SECONDS, lambda: stream.wait_for_headers(STEP_TIMEOUT_SECONDS)
            )

            assert outcome_kind == "raised"
            assert headers_error.code is grpc.StatusCode.DEADLINE_EXCEEDED

    def test_wait_for_headers_shorter_than_the_call_deadline_returns_false(
        self, scripted_server
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test, timeout=30)

            assert stream.wait_for_headers(0.1) is False
            assert server.kinds_received() == ["start"]

    @pytest.mark.parametrize(
        ("bad_timeout", "expected_error"),
        [
            (float("nan"), ValueError),
            (-1, ValueError),
            (-0.5, ValueError),
            (-(10**1000), ValueError),
            (True, TypeError),
            ("1", TypeError),
        ],
    )
    def test_wait_for_headers_refuses_a_timeout_a_call_would_refuse(
        self, scripted_server, bad_timeout, expected_error
    ):
        """
        NaN would hide the call's deadline and make the wait spin for ever;
        the others are refused by a call's timeout too.
        """
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test, timeout=30)

            outcome_kind, headers_error = outcome_within(
                PROMPT_SECONDS, lambda: stream.wait_for_headers(bad_timeout)
            )

            assert outcome_kind == "raised"
            assert type(headers_error) is expected_error
            # The stream itself is untouched.
            assert not stream._pending_call.is_over
            assert stream.wait_for_headers(0.05) is False

    def test_wait_for_headers_with_a_nan_timeout_still_ends_at_the_call_deadline(
        self, scripted_server, monkeypatch
    ):
        """The NaN refused before any wait, not after the call deadline was hidden."""
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 0.2)
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test, timeout=0.2)
            with pytest.raises(ValueError):
                stream.wait_for_headers(float("nan"))

            outcome_kind, headers_error = outcome_within(
                PROMPT_SECONDS, lambda: stream.wait_for_headers(None)
            )
            assert outcome_kind == "raised"
            assert headers_error.code is grpc.StatusCode.DEADLINE_EXCEEDED

    def test_wait_on_refuses_to_wait_until_nan(self):
        condition = threading.Condition()

        def wait_until_nan():
            with condition:
                return websocket_client._wait_on(condition, lambda: False, float("nan"))

        outcome_kind, wait_error = outcome_within(PROMPT_SECONDS, wait_until_nan)
        assert outcome_kind == "raised"
        assert isinstance(wait_error, ValueError)

    def test_two_waiters_at_the_timeout_wait_on_until_the_local_deadline(
        self, scripted_server, monkeypatch
    ):
        """
        `next(stream)` and `wait_for_headers()` both reach the timeout. The
        first to deal with it moves the call on to its local deadline; the
        second must then wait on, not give the call up.
        """
        client_clock = ClockThatCanBeStopped()
        monkeypatch.setattr(websocket_client, "time", client_clock)
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_deadline_reached = websocket_client_under_test._deadline_reached
            arrival_lock = threading.Lock()
            arrival_count = itertools.count()
            both_at_the_timeout = threading.Barrier(2, timeout=STEP_TIMEOUT_SECONDS)
            first_one_done = threading.Event()
            both_done = threading.Semaphore(0)

            def deadline_reached_one_after_the_other(pending_call):
                with arrival_lock:
                    arrival_index = next(arrival_count)
                if arrival_index >= 2:
                    return real_deadline_reached(pending_call)
                # Both waited for the timeout; then one deals with it, and
                # after it the other.
                both_at_the_timeout.wait()
                if arrival_index == 1:
                    assert first_one_done.wait(STEP_TIMEOUT_SECONDS)
                try:
                    return real_deadline_reached(pending_call)
                finally:
                    first_one_done.set()
                    both_done.release()

            monkeypatch.setattr(
                websocket_client_under_test, "_deadline_reached", deadline_reached_one_after_the_other
            )
            # Far longer than the test takes; the test makes it pass on the
            # client's clock, which then stays short of the local deadline.
            stream = start_status_stream(websocket_client_under_test, timeout=60)
            message_waiter = BackgroundCall(lambda: next(stream))
            headers_waiter = BackgroundCall(lambda: stream.wait_for_headers())
            pending_call = stream._pending_call
            client_clock.stop_at(
                (pending_call.send_deadline + pending_call.local_deadline) / 2, pending_call
            )
            for _ in range(2):
                assert both_done.acquire(timeout=STEP_TIMEOUT_SECONDS)

            assert not stream._pending_call.is_over
            # The answer comes after the timeout and well before the local deadline.
            call_id = stream._pending_call.call_id
            send_server_frame(server.connection, call_id=call_id, headers=websocket_pb2.CallHeaders())
            send_server_frame(
                server.connection,
                call_id=call_id,
                message=linuxcnc_pb2.LinuxCNCStatus(timestamp=7).SerializeToString(),
            )
            assert headers_waiter.result_within(STEP_TIMEOUT_SECONDS) == ("returned", True)
            outcome_kind, status = message_waiter.result_within(STEP_TIMEOUT_SECONDS)
            assert outcome_kind == "returned", status
            assert status.timestamp == 7
            assert server.kinds_received() == ["start"]


class TestCancelReachesOnlyItsOwnCall:
    def test_queued_cancel_of_a_dropped_stream_does_not_reach_a_newer_call_with_its_id(
        self, scripted_server, monkeypatch
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_send_cancel = websocket_client_under_test._send_cancel
            cancel_held = threading.Event()
            cancel_released = threading.Event()
            cancel_done = threading.Event()

            def send_cancel_late(*cancel_arguments):
                cancel_held.set()
                cancel_released.wait(STEP_TIMEOUT_SECONDS)
                try:
                    return real_send_cancel(*cancel_arguments)
                finally:
                    cancel_done.set()

            monkeypatch.setattr(websocket_client_under_test, "_send_cancel", send_cancel_late)
            try:
                dropped_stream = start_status_stream(websocket_client_under_test)
                assert wait_until(lambda: len(server.frames_received) == 1)
                reused_call_id = server.frames_received[0].call_id
                del dropped_stream
                gc.collect()
                assert cancel_held.wait(STEP_TIMEOUT_SECONDS)

                # The server ends the dropped stream, and a new call takes its id.
                send_server_frame(
                    server.connection,
                    call_id=reused_call_id,
                    end=end_of_call(grpc.StatusCode.CANCELLED),
                )
                assert wait_until(
                    lambda: reused_call_id not in websocket_client_under_test._pending_calls_by_id
                )
                websocket_client_under_test._call_id_counter = itertools.count(reused_call_id)
                newer_stream = start_status_stream(websocket_client_under_test)
                assert wait_until(lambda: len(server.frames_received) == 2)
                assert server.frames_received[1].call_id == reused_call_id
            finally:
                cancel_released.set()
            assert cancel_done.wait(STEP_TIMEOUT_SECONDS)

            # Anything the canceller sent is queued before this start.
            kept_stream = start_status_stream(websocket_client_under_test)  # held, or it is cancelled
            assert wait_until(lambda: len(server.frames_received) >= 3)
            time.sleep(0.1)
            assert server.kinds_received() == ["start", "start", "start"]
            assert not newer_stream._pending_call.is_over

    def test_id_with_a_cancel_on_its_way_is_not_given_to_a_new_call(
        self, scripted_server, monkeypatch
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_send = websocket_client_under_test._websocket.send
            cancel_held = threading.Event()
            cancel_released = threading.Event()

            def send_with_cancels_held(encoded_frame):
                if frame_kind(encoded_frame) == "cancel":
                    cancel_held.set()
                    cancel_released.wait(STEP_TIMEOUT_SECONDS)
                real_send(encoded_frame)

            monkeypatch.setattr(
                websocket_client_under_test._websocket, "send", send_with_cancels_held
            )
            cancelled_stream = start_status_stream(websocket_client_under_test)
            assert wait_until(lambda: len(server.frames_received) == 1)
            cancelled_call_id = server.frames_received[0].call_id
            cancelling = BackgroundCall(cancelled_stream.cancel)
            try:
                assert cancel_held.wait(STEP_TIMEOUT_SECONDS)
                # The end arrives while the cancel is still on its way.
                send_server_frame(
                    server.connection,
                    call_id=cancelled_call_id,
                    end=end_of_call(grpc.StatusCode.CANCELLED),
                )
                assert wait_until(lambda: cancelled_stream._pending_call.is_over)
                websocket_client_under_test._call_id_counter = itertools.count(cancelled_call_id)

                newer_stream = start_status_stream(websocket_client_under_test)

                assert newer_stream._pending_call.call_id != cancelled_call_id
            finally:
                cancel_released.set()
            assert cancelling.result_within(STEP_TIMEOUT_SECONDS)[0] == "returned"


class TestLargeTimeout:
    def test_unanswered_call_with_a_huge_timeout_waits_until_the_connection_ends(
        self, scripted_server
    ):
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        try:
            unanswered_call = BackgroundCall(
                lambda: get_status_through(websocket_client_under_test, timeout=HUGE_TIMEOUT_SECONDS)
            )
            assert wait_until(lambda: len(server.frames_received) == 1)
            assert server.frames_received[0].start.timeout_ms == websocket_client.MAX_TIMEOUT_MILLISECONDS
            time.sleep(0.3)
            assert unanswered_call.is_running(), unanswered_call.outcome
            assert len(websocket_client_under_test._pending_calls_by_id) == 1
        finally:
            websocket_client_under_test.close()

        outcome_kind, call_error = unanswered_call.result_within(STEP_TIMEOUT_SECONDS)
        assert outcome_kind == "raised"
        assert isinstance(call_error, WebSocketRpcError)
        assert call_error.code is grpc.StatusCode.UNAVAILABLE

    def test_stream_with_a_huge_timeout_waits_until_the_connection_ends(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        try:
            stream = start_status_stream(websocket_client_under_test, timeout=HUGE_TIMEOUT_SECONDS)
            waiting_for_headers = BackgroundCall(
                lambda: stream.wait_for_headers(HUGE_TIMEOUT_SECONDS)
            )
            waiting_for_a_message = BackgroundCall(lambda: next(stream))
            time.sleep(0.3)
            assert waiting_for_headers.is_running(), waiting_for_headers.outcome
            assert waiting_for_a_message.is_running(), waiting_for_a_message.outcome
        finally:
            websocket_client_under_test.close()

        for waiting_call in (waiting_for_headers, waiting_for_a_message):
            outcome_kind, call_error = waiting_call.result_within(STEP_TIMEOUT_SECONDS)
            assert outcome_kind == "raised"
            assert isinstance(call_error, WebSocketRpcError)
            assert call_error.code is grpc.StatusCode.UNAVAILABLE


    def test_wait_for_headers_with_an_integer_beyond_a_float_waits_until_the_connection_ends(
        self, scripted_server
    ):
        """An int too large for a float counts as the longest timeout, not an OverflowError."""
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        try:
            stream = start_status_stream(websocket_client_under_test)
            waiting_for_headers = BackgroundCall(lambda: stream.wait_for_headers(10**1000))
            time.sleep(0.3)
            assert waiting_for_headers.is_running(), waiting_for_headers.outcome
        finally:
            websocket_client_under_test.close()

        outcome_kind, call_error = waiting_for_headers.result_within(STEP_TIMEOUT_SECONDS)
        assert outcome_kind == "raised"
        assert isinstance(call_error, WebSocketRpcError)
        assert call_error.code is grpc.StatusCode.UNAVAILABLE

    def test_huge_open_timeout_opens_the_connection(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        for open_timeout in (10**1000, HUGE_TIMEOUT_SECONDS, float("inf"), None):
            with WebSocketClient(server.url, open_timeout=open_timeout) as websocket_client_under_test:
                stream = start_status_stream(websocket_client_under_test)
                assert stream.wait_for_headers(0.05) is False


class TestOpenTimeoutChecked:
    @pytest.mark.parametrize(
        ("bad_open_timeout", "expected_error"),
        [
            (float("nan"), ValueError),
            (-1, ValueError),
            (-(10**1000), ValueError),
            (True, TypeError),
            ("10", TypeError),
        ],
    )
    def test_bad_open_timeout_is_refused_before_anything_is_built(
        self, no_threads_left_behind, monkeypatch, bad_open_timeout, expected_error
    ):
        def connect_that_must_not_run(*connect_arguments, **connect_options):
            raise AssertionError("a connection was begun")

        monkeypatch.setattr(websocket_client, "connect_websocket", connect_that_must_not_run)
        with pytest.raises(expected_error) as open_error:
            WebSocketClient("ws://127.0.0.1:9", open_timeout=bad_open_timeout)
        assert "open_timeout" in str(open_error.value)
        assert client_thread_names() == []


# A field 1 that says 5 bytes follow, with 2 there: no message parses it.
UNDECODABLE_MESSAGE_BYTES = b"\x0a\x05ab"


def answers_with_an_undecodable_message(end_the_call):
    """
    Answers the first `start` with headers, a message that does not parse
    and a good one; with `end_the_call`, ends the call OK too. Then reads
    frames until the client leaves.
    """
    def handler(scripted_server, websocket):
        start_frame = scripted_server.read_client_frame(websocket)
        call_id = start_frame.call_id
        send_server_frame(websocket, call_id=call_id, headers=websocket_pb2.CallHeaders())
        send_server_frame(websocket, call_id=call_id, message=UNDECODABLE_MESSAGE_BYTES)
        send_server_frame(
            websocket,
            call_id=call_id,
            message=linuxcnc_pb2.LinuxCNCStatus().SerializeToString(),
        )
        if end_the_call:
            send_server_frame(websocket, call_id=call_id, end=end_of_call())
        reads_and_never_answers(scripted_server, websocket)

    return handler


class TestUndecodableStreamMessage:
    def test_undecodable_message_fails_the_stream_with_internal_and_cancels_it(
        self, scripted_server
    ):
        server = scripted_server(answers_with_an_undecodable_message(end_the_call=False))
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test)
            assert stream.wait_for_headers(STEP_TIMEOUT_SECONDS) is True
            pending_call = stream._pending_call
            # Both messages are with the client before the first is read.
            assert wait_until(lambda: len(pending_call._buffered_messages) == 2)

            with pytest.raises(WebSocketRpcError) as stream_error:
                next(stream)

            assert stream_error.value.code is grpc.StatusCode.INTERNAL
            assert stream_error.value.details.startswith("Could not decode a response message: ")
            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            assert server.frames_received[1].call_id == pending_call.call_id
            # The good message after it is let go, and the iteration is over.
            assert len(pending_call._buffered_messages) == 0
            with pytest.raises(StopIteration):
                next(stream)
            # The id stays taken until the server's `end`.
            assert websocket_client_under_test._pending_calls_by_id[pending_call.call_id] is (
                pending_call
            )
            send_server_frame(
                server.connection,
                call_id=pending_call.call_id,
                end=end_of_call(grpc.StatusCode.CANCELLED),
            )
            assert wait_until(lambda: websocket_client_under_test._pending_calls_by_id == {})
            with pytest.raises(StopIteration):
                next(stream)

    def test_undecodable_unary_response_fails_with_internal(self, scripted_server):
        def answers_with_one_undecodable_message(scripted_server, websocket):
            call_id = scripted_server.read_client_frame(websocket).call_id
            send_server_frame(websocket, call_id=call_id, headers=websocket_pb2.CallHeaders())
            send_server_frame(websocket, call_id=call_id, message=UNDECODABLE_MESSAGE_BYTES)
            send_server_frame(websocket, call_id=call_id, end=end_of_call())
            reads_and_never_answers(scripted_server, websocket)

        server = scripted_server(answers_with_one_undecodable_message)
        with WebSocketClient(server.url) as websocket_client_under_test:
            with pytest.raises(WebSocketRpcError) as call_error:
                get_status_through(websocket_client_under_test, timeout=STEP_TIMEOUT_SECONDS)

            assert call_error.value.code is grpc.StatusCode.INTERNAL
            assert call_error.value.details.startswith("Could not decode a response message: ")
            assert websocket_client_under_test._pending_calls_by_id == {}
            # The call had ended: no cancel goes out for it, and the client works on.
            time.sleep(0.2)
            assert server.kinds_received() == ["start"]

    def test_undecodable_message_of_a_call_that_ended_ok_still_fails_it(
        self, scripted_server
    ):
        """The browser decodes on arrival, so the end cannot hide the error there either."""
        server = scripted_server(answers_with_an_undecodable_message(end_the_call=True))
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test)
            assert wait_until(lambda: stream._pending_call.is_over)

            with pytest.raises(WebSocketRpcError) as stream_error:
                next(stream)

            assert stream_error.value.code is grpc.StatusCode.INTERNAL
            with pytest.raises(StopIteration):
                next(stream)
            # The call had ended: no cancel goes out for it.
            time.sleep(0.2)
            assert server.kinds_received() == ["start"]


class TestCloseFallback:
    def test_close_shuts_the_socket_down_when_the_closing_handshake_does_not_return(
        self, scripted_server, monkeypatch
    ):
        """Only the fallback can end this close(): the handshake never returns by itself."""
        monkeypatch.setattr(websocket_client, "CLOSE_TIMEOUT_SECONDS", 0.3)
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        real_close = websocket_client_under_test._websocket.close

        def close_that_returns_only_once_the_connection_is_gone(*close_arguments):
            # Stands in for a handshake that hangs: returns when the reader
            # thread has seen the connection end, which nothing but a
            # shutdown of the socket brings about here.
            websocket_client_under_test._reader_thread.join(STEP_TIMEOUT_SECONDS)

        monkeypatch.setattr(
            websocket_client_under_test._websocket,
            "close",
            close_that_returns_only_once_the_connection_is_gone,
        )
        try:
            close_started = time.monotonic()
            outcome_kind, _ = outcome_within(PROMPT_SECONDS, websocket_client_under_test.close)
            seconds_taken = time.monotonic() - close_started
        finally:
            real_close()

        assert outcome_kind == "returned"
        assert seconds_taken >= 0.3
        assert not websocket_client_under_test._reader_thread.is_alive()
        with pytest.raises(WebSocketRpcError) as call_error:
            get_status_through(websocket_client_under_test)
        assert call_error.value.code is grpc.StatusCode.UNAVAILABLE


class TestInterruptedOpen:
    def test_interrupt_during_the_opening_handshake_leaves_no_thread_or_socket(
        self, no_threads_left_behind, monkeypatch
    ):
        """
        The connection's writer thread and socket exist before the handshake.
        `websockets` cleans up after an Exception there, not after an
        interrupt such as KeyboardInterrupt.
        """
        def handshake_interrupted(*handshake_arguments, **handshake_options):
            raise KeyboardInterrupt

        monkeypatch.setattr(websocket_client.ClientConnection, "handshake", handshake_interrupted)
        with socket.create_server(("127.0.0.1", 0)) as listening_socket:
            listening_socket.settimeout(STEP_TIMEOUT_SECONDS)
            bridge_port = listening_socket.getsockname()[1]
            with pytest.raises(KeyboardInterrupt):
                WebSocketClient(f"ws://127.0.0.1:{bridge_port}")

            accepted_socket, _ = listening_socket.accept()
            with accepted_socket:
                accepted_socket.settimeout(STEP_TIMEOUT_SECONDS)
                # The client closed its socket: end of stream, nothing sent.
                assert accepted_socket.recv(1) == b""
        assert wait_until(lambda: client_thread_names() == [], timeout=PROMPT_SECONDS)


class TestTimeoutToMilliseconds:
    def test_integer_beyond_the_range_of_a_float_is_sent_as_the_longest_timeout(self):
        assert websocket_client.timeout_to_milliseconds(10**1000) == (
            websocket_client.MAX_TIMEOUT_MILLISECONDS
        )

    def test_negative_integer_beyond_the_range_of_a_float_is_refused(self):
        with pytest.raises(ValueError):
            websocket_client.timeout_to_milliseconds(-(10**1000))

    @pytest.mark.parametrize("bad_timeout", [True, False, "1", b"1", [1]])
    def test_what_is_not_a_number_is_refused_with_type_error(self, bad_timeout):
        with pytest.raises(TypeError):
            websocket_client.timeout_to_milliseconds(bad_timeout)

    @pytest.mark.parametrize(
        ("timeout", "expected_seconds"),
        [
            (None, None),
            (float("inf"), None),
            (0, 0),
            (2.5, 2.5),
            (10**1000, websocket_client.MAX_TIMEOUT_MILLISECONDS / 1000.0),
            (1e300, websocket_client.MAX_TIMEOUT_MILLISECONDS / 1000.0),
        ],
    )
    def test_checked_timeout_seconds_follows_the_call_timeout_rules(
        self, timeout, expected_seconds
    ):
        assert websocket_client._checked_timeout_seconds(timeout) == expected_seconds

    @pytest.mark.parametrize(
        ("timeout", "expected_milliseconds"),
        [(0, 0), (3, 3000), (2**32, websocket_client.MAX_TIMEOUT_MILLISECONDS)],
    )
    def test_integer_seconds(self, timeout, expected_milliseconds):
        assert websocket_client.timeout_to_milliseconds(timeout) == expected_milliseconds


def raw_peer_answers_the_opening_handshake(accepted_socket):
    """Answer a client's opening handshake by hand, with the bridge's subprotocol."""
    request_bytes = b""
    while b"\r\n\r\n" not in request_bytes:
        received_bytes = accepted_socket.recv(4096)
        assert received_bytes, "the client left during the handshake"
        request_bytes += received_bytes
    request_lines = request_bytes.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
    request_headers = {
        header_name.strip().lower(): header_value.strip()
        for header_name, header_value in (
            request_line.split(":", 1) for request_line in request_lines[1:]
        )
    }
    accept_key = base64.b64encode(
        hashlib.sha1(
            (request_headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11")
            .encode("ascii")
        ).digest()
    ).decode("ascii")
    accepted_socket.sendall(
        (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept_key}\r\n"
            f"Sec-WebSocket-Protocol: {WEBSOCKET_SUBPROTOCOL}\r\n"
            "\r\n"
        ).encode("ascii")
    )


def raw_peer_reads_one_client_frame(accepted_socket):
    """Read one masked client frame (no fragments); return its opcode and payload."""

    def read_exactly(byte_count):
        received_bytes = b""
        while len(received_bytes) < byte_count:
            more_bytes = accepted_socket.recv(byte_count - len(received_bytes))
            assert more_bytes, "the client left"
            received_bytes += more_bytes
        return received_bytes

    first_byte, second_byte = read_exactly(2)
    payload_length = second_byte & 0x7F
    if payload_length == 126:
        payload_length = int.from_bytes(read_exactly(2), "big")
    elif payload_length == 127:
        payload_length = int.from_bytes(read_exactly(8), "big")
    masking_key = read_exactly(4)
    masked_payload = read_exactly(payload_length)
    payload = bytes(
        masked_byte ^ masking_key[byte_index % 4]
        for byte_index, masked_byte in enumerate(masked_payload)
    )
    return first_byte & 0x0F, payload


WEBSOCKET_OPCODE_CLOSE = 0x8
# A server Close frame (unmasked): code 1000, no reason.
NORMAL_CLOSE_FRAME_FROM_THE_SERVER = b"\x88\x02\x03\xe8"


class TestLocalDeadlineDuringAClosingHandshake:
    def test_local_deadline_returns_while_the_server_holds_the_closing_handshake(
        self, no_threads_left_behind, monkeypatch
    ):
        """
        The server sends Close and then keeps the connection open: every
        send on it waits for the closing handshake. The caller's local
        deadline must not wait with it; the cancel goes out from the
        canceller thread, which is still held by the handshake when the
        caller has its answer.
        """
        # Longer than any wait of the test: only the peer ends the handshake.
        monkeypatch.setattr(
            websocket_client, "CLOSE_HANDSHAKE_TIMEOUT_SECONDS", 3 * STEP_TIMEOUT_SECONDS
        )
        client_clock = ClockThatCanBeStopped()
        monkeypatch.setattr(websocket_client, "time", client_clock)
        with socket.create_server(("127.0.0.1", 0)) as listening_socket:
            listening_socket.settimeout(STEP_TIMEOUT_SECONDS)
            bridge_port = listening_socket.getsockname()[1]
            opening = BackgroundCall(lambda: WebSocketClient(f"ws://127.0.0.1:{bridge_port}"))
            accepted_socket, _ = listening_socket.accept()
            with accepted_socket:
                accepted_socket.settimeout(STEP_TIMEOUT_SECONDS)
                raw_peer_answers_the_opening_handshake(accepted_socket)
                outcome_kind, websocket_client_under_test = opening.result_within(
                    STEP_TIMEOUT_SECONDS
                )
                assert outcome_kind == "returned"
                real_send = websocket_client_under_test._websocket.send
                cancel_send_entered = threading.Event()
                cancel_send_returned = threading.Event()
                threads_that_sent_the_cancel = []

                def send_that_reports_the_cancel(encoded_frame):
                    if frame_kind(encoded_frame) != "cancel":
                        return real_send(encoded_frame)
                    threads_that_sent_the_cancel.append(threading.current_thread().name)
                    cancel_send_entered.set()
                    try:
                        return real_send(encoded_frame)
                    finally:
                        cancel_send_returned.set()

                monkeypatch.setattr(
                    websocket_client_under_test._websocket, "send", send_that_reports_the_cancel
                )
                try:
                    call_started = time.monotonic()
                    unanswered_call = BackgroundCall(
                        lambda: get_status_through(websocket_client_under_test, timeout=60)
                    )
                    _, start_payload = raw_peer_reads_one_client_frame(accepted_socket)
                    assert frame_kind(start_payload) == "start"
                    accepted_socket.sendall(NORMAL_CLOSE_FRAME_FROM_THE_SERVER)
                    # The client answers the Close; the peer keeps the
                    # connection open and does not end the handshake.
                    opcode, _ = raw_peer_reads_one_client_frame(accepted_socket)
                    assert opcode == WEBSOCKET_OPCODE_CLOSE
                    assert unanswered_call.is_running()

                    # Past the timeout and the local deadline, for the client.
                    client_clock.stop_at(
                        call_started + 1000.0, newest_pending_call(websocket_client_under_test)
                    )
                    outcome_kind, call_error = unanswered_call.result_within(PROMPT_SECONDS)
                    assert outcome_kind == "raised"
                    assert call_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
                    assert "No answer" in call_error.details
                    # The cancel is on its way, from the canceller, and held
                    # by the handshake: the caller did not wait for it.
                    assert cancel_send_entered.wait(PROMPT_SECONDS)
                    assert threads_that_sent_the_cancel == ["websocket-client-canceller"]
                    assert not cancel_send_returned.is_set()
                finally:
                    # Ends the closing handshake for the client.
                    with contextlib.suppress(OSError):
                        accepted_socket.shutdown(socket.SHUT_RDWR)
                assert cancel_send_returned.wait(PROMPT_SECONDS)
            websocket_client_under_test.close()


def reads_until_the_client_leaves(client_left):
    def handler(scripted_server, websocket):
        try:
            reads_and_never_answers(scripted_server, websocket)
        finally:
            client_left.set()

    return handler


def client_worker_threads_are_gone():
    return not [
        thread for thread in threading.enumerate() if thread.name.startswith("websocket-client")
    ]


def make_thread_start_fail_for(monkeypatch, thread_name, start_then_raise):
    """
    Make `Thread.start` of the client thread called `thread_name` do
    `start_then_raise(real_start, thread)` instead. Other threads start as
    usual.
    """
    real_start = threading.Thread.start

    def start_that_fails_for_one_thread(thread):
        if thread.name == thread_name:
            return start_then_raise(real_start, thread)
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start_that_fails_for_one_thread)


class TestFailedConstruction:
    """
    Once the connection is open the constructor starts the client's threads.
    If that fails, nothing the caller could close was returned, so the
    constructor must close the connection and end every thread it started.
    """

    def test_thread_that_cannot_start_closes_the_connection_and_ends_the_others(
        self, scripted_server, monkeypatch
    ):
        client_left = threading.Event()
        server = scripted_server(reads_until_the_client_leaves(client_left))

        def cannot_start(real_start, thread):
            raise RuntimeError("can't start new thread")

        make_thread_start_fail_for(monkeypatch, "websocket-client-canceller", cannot_start)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            WebSocketClient(server.url)
        # Checked before the server is stopped, which would end the
        # connection anyway.
        assert client_left.wait(PROMPT_SECONDS)
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)

    @staticmethod
    def gate_the_worker(monkeypatch, thread_name):
        """
        Hold the client thread called `thread_name` after it was launched
        and before its body runs, until the returned gate is set. Returns
        the gate and an event set if the thread's real work ever begins.
        """
        gate = threading.Event()
        work_began = threading.Event()
        real_run_worker = websocket_client._run_client_worker

        def run_worker_behind_the_gate(
            client_reference, worker_loop, loop_arguments, has_begun_to_run
        ):
            if threading.current_thread().name != thread_name:
                return real_run_worker(
                    client_reference, worker_loop, loop_arguments, has_begun_to_run
                )
            assert gate.wait(STEP_TIMEOUT_SECONDS)

            def recorded_worker_loop(*worker_loop_arguments):
                work_began.set()
                worker_loop(*worker_loop_arguments)

            return real_run_worker(
                client_reference, recorded_worker_loop, loop_arguments, has_begun_to_run
            )

        monkeypatch.setattr(websocket_client, "_run_client_worker", run_worker_behind_the_gate)
        return gate, work_began

    def test_interrupt_after_launch_waits_for_a_thread_that_has_not_run_yet(
        self, scripted_server, monkeypatch
    ):
        """
        `Thread.start` was interrupted after the thread was launched but
        before it ran: the rollback waits for it to run, then joins it.
        """
        client_left = threading.Event()
        server = scripted_server(reads_until_the_client_leaves(client_left))
        gate, _ = self.gate_the_worker(monkeypatch, "websocket-client-sender")
        start_interrupted = threading.Event()

        def launch_then_interrupt(real_start, thread):
            real_start(thread)  # launched; held at the gate, not yet running
            start_interrupted.set()
            raise KeyboardInterrupt

        make_thread_start_fail_for(monkeypatch, "websocket-client-sender", launch_then_interrupt)
        # Opens the gate only once the start has been interrupted, while the
        # rollback waits.
        gate_opener = BackgroundCall(
            lambda: start_interrupted.wait(STEP_TIMEOUT_SECONDS) and gate.set()
        )
        with pytest.raises(KeyboardInterrupt):
            WebSocketClient(server.url)
        gate_opener.result_within(STEP_TIMEOUT_SECONDS)
        # Joined before the constructor raised.
        assert client_worker_threads_are_gone()
        assert client_left.wait(PROMPT_SECONDS)

    def test_thread_that_runs_only_after_the_wait_does_no_work(
        self, scripted_server, monkeypatch
    ):
        """
        The documented bound: a thread launched but not running by the end of
        `WORKER_LAUNCH_WAIT_SECONDS` is left behind by the constructor, and
        returns without doing anything once it runs.
        """
        monkeypatch.setattr(websocket_client, "WORKER_LAUNCH_WAIT_SECONDS", 0.2)
        client_left = threading.Event()
        server = scripted_server(reads_until_the_client_leaves(client_left))
        gate, work_began = self.gate_the_worker(monkeypatch, "websocket-client-sender")

        def launch_then_interrupt(real_start, thread):
            real_start(thread)
            raise KeyboardInterrupt

        make_thread_start_fail_for(monkeypatch, "websocket-client-sender", launch_then_interrupt)
        try:
            with pytest.raises(KeyboardInterrupt):
                WebSocketClient(server.url)
            assert client_left.wait(PROMPT_SECONDS)
            sender_threads = [
                thread for thread in threading.enumerate()
                if thread.name == "websocket-client-sender"
            ]
            assert len(sender_threads) == 1
        finally:
            gate.set()
        sender_threads[0].join(PROMPT_SECONDS)
        assert not sender_threads[0].is_alive()
        assert not work_began.is_set()
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)

    def test_interrupt_right_after_the_connection_was_built_closes_it(
        self, no_threads_left_behind, monkeypatch
    ):
        """
        Between `websockets` building the connection (its threads running)
        and the constructor getting it back: the connection is known from
        the moment it began to be built.
        """
        real_connection_with_queued_writes = websocket_client.connection_with_queued_writes

        def factory_interrupted_after_it_returns(*factory_arguments, **factory_options):
            real_factory = real_connection_with_queued_writes(
                *factory_arguments, **factory_options
            )

            def build_then_interrupt(*connection_arguments, **connection_options):
                real_factory(*connection_arguments, **connection_options)
                raise KeyboardInterrupt

            return build_then_interrupt

        monkeypatch.setattr(
            websocket_client, "connection_with_queued_writes", factory_interrupted_after_it_returns
        )
        with socket.create_server(("127.0.0.1", 0)) as listening_socket:
            listening_socket.settimeout(STEP_TIMEOUT_SECONDS)
            bridge_port = listening_socket.getsockname()[1]
            with pytest.raises(KeyboardInterrupt):
                WebSocketClient(f"ws://127.0.0.1:{bridge_port}")
            accepted_socket, _ = listening_socket.accept()
            with accepted_socket:
                accepted_socket.settimeout(STEP_TIMEOUT_SECONDS)
                assert accepted_socket.recv(1) == b""
        # Writer and receiving thread included.
        assert wait_until(lambda: client_thread_names() == [], timeout=PROMPT_SECONDS)

    def test_interrupt_before_a_thread_was_launched_does_not_wait_for_it_for_ever(
        self, scripted_server, monkeypatch
    ):
        monkeypatch.setattr(websocket_client, "WORKER_LAUNCH_WAIT_SECONDS", 0.2)
        client_left = threading.Event()
        server = scripted_server(reads_until_the_client_leaves(client_left))

        def interrupted_before_launching(real_start, thread):
            raise KeyboardInterrupt

        make_thread_start_fail_for(
            monkeypatch, "websocket-client-canceller", interrupted_before_launching
        )
        outcome_kind, construction_error = outcome_within(
            PROMPT_SECONDS, lambda: WebSocketClient(server.url)
        )
        assert outcome_kind == "raised"
        assert isinstance(construction_error, KeyboardInterrupt)
        assert client_left.wait(PROMPT_SECONDS)
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)


def answers_get_status_with(response_messages_to_send, may_send_the_second_message=None):
    """
    A handler that answers each unary start with the given number of
    response messages, then OK. With `may_send_the_second_message`, it waits
    for that event before every message after the first.
    """

    def handler(scripted_server, websocket):
        while True:
            client_frame = scripted_server.read_client_frame(websocket)
            if client_frame.WhichOneof("kind") != "start":
                continue
            for message_index in range(response_messages_to_send):
                if message_index > 0 and may_send_the_second_message is not None:
                    assert may_send_the_second_message.wait(STEP_TIMEOUT_SECONDS)
                send_server_frame(
                    websocket,
                    call_id=client_frame.call_id,
                    message=linuxcnc_pb2.LinuxCNCStatus(
                        version=f"answer {message_index + 1}"
                    ).SerializeToString(),
                )
            send_server_frame(websocket, call_id=client_frame.call_id, end=end_of_call())

    return handler


class TestUnaryResponseCount:
    """A unary call must end OK with exactly one response message, however fast they come."""

    def test_one_response_is_returned(self, scripted_server):
        server = scripted_server(answers_get_status_with(1))
        with WebSocketClient(server.url) as websocket_client_under_test:
            assert get_status_through(websocket_client_under_test).version == "answer 1"

    def test_no_response_is_internal(self, scripted_server):
        server = scripted_server(answers_get_status_with(0))
        with WebSocketClient(server.url) as websocket_client_under_test:
            with pytest.raises(WebSocketRpcError) as call_error:
                get_status_through(websocket_client_under_test)
        assert call_error.value.code is grpc.StatusCode.INTERNAL
        assert "0 response messages instead of one" in call_error.value.details

    def test_two_responses_that_arrive_before_the_caller_reads_are_internal(
        self, scripted_server, monkeypatch
    ):
        server = scripted_server(answers_get_status_with(2))
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_next_frame = websocket_client._PendingCall.next_frame

            def next_frame_once_the_call_has_ended(pending_call, *wait_arguments):
                # Everything the server sent is with the client before the
                # caller reads anything.
                assert wait_until(lambda: pending_call.is_over)
                return real_next_frame(pending_call, *wait_arguments)

            monkeypatch.setattr(
                websocket_client._PendingCall, "next_frame", next_frame_once_the_call_has_ended
            )
            with pytest.raises(WebSocketRpcError) as call_error:
                get_status_through(websocket_client_under_test)
            time.sleep(0.1)
            # Not cancelled as an overflowing stream would be.
            assert server.kinds_received() == ["start"]
        assert call_error.value.code is grpc.StatusCode.INTERNAL
        assert "2 response messages instead of one" in call_error.value.details

    def test_two_responses_read_one_after_the_other_are_internal(
        self, scripted_server, monkeypatch
    ):
        may_send_the_second_message = threading.Event()
        server = scripted_server(answers_get_status_with(2, may_send_the_second_message))
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_next_frame = websocket_client._PendingCall.next_frame

            def next_frame_that_lets_the_second_message_come(pending_call, *wait_arguments):
                received_frame = real_next_frame(pending_call, *wait_arguments)
                if received_frame is not None and received_frame[0] == websocket_client._FRAME_MESSAGE:
                    # The first message has been taken from the buffer.
                    may_send_the_second_message.set()
                return received_frame

            monkeypatch.setattr(
                websocket_client._PendingCall,
                "next_frame",
                next_frame_that_lets_the_second_message_come,
            )
            with pytest.raises(WebSocketRpcError) as call_error:
                get_status_through(websocket_client_under_test)
        assert may_send_the_second_message.is_set()
        assert call_error.value.code is grpc.StatusCode.INTERNAL
        assert "2 response messages instead of one" in call_error.value.details


def answers_streams_with_messages(message_count, message_bytes):
    """A handler that sends `message_count` messages on every stream it is asked for."""

    def handler(scripted_server, websocket):
        while True:
            client_frame = scripted_server.read_client_frame(websocket)
            if client_frame.WhichOneof("kind") != "start":
                continue
            for message_index in range(message_count):
                send_server_frame(
                    websocket,
                    call_id=client_frame.call_id,
                    message=linuxcnc_pb2.LinuxCNCStatus(
                        version=str(message_index) + "x" * message_bytes
                    ).SerializeToString(),
                )

    return handler


def buffered_message_count(pending_call):
    with pending_call._state:
        return len(pending_call._buffered_messages)


class TestDroppedStreamMemory:
    """Messages nobody will read are not kept, by the call or by an idle client thread."""

    def test_dropped_stream_is_freed_once_its_end_arrives(self, scripted_server):
        server = scripted_server(answers_streams_with_messages(8, 64 * 1024))
        with WebSocketClient(server.url) as websocket_client_under_test:
            dropped_stream = start_status_stream(websocket_client_under_test)
            pending_call = dropped_stream._pending_call
            call_id = pending_call.call_id
            assert wait_until(lambda: buffered_message_count(pending_call) == 8)
            pending_call_reference = weakref.ref(pending_call)
            del pending_call, dropped_stream
            gc.collect()
            # The cancel went out, and the server ends the call.
            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            send_server_frame(
                server.connection, call_id=call_id, end=end_of_call(grpc.StatusCode.CANCELLED)
            )
            assert wait_until(lambda: websocket_client_under_test._pending_calls_by_id == {})
            # The client's threads are idle now, each waiting for its next item.
            assert wait_until(lambda: (gc.collect(), pending_call_reference() is None)[1],
                              timeout=PROMPT_SECONDS)

    def test_dropped_stream_lets_go_of_its_messages_before_its_end_arrives(
        self, scripted_server
    ):
        server = scripted_server(answers_streams_with_messages(8, 64 * 1024))
        with WebSocketClient(server.url) as websocket_client_under_test:
            dropped_stream = start_status_stream(websocket_client_under_test)
            pending_call = dropped_stream._pending_call
            assert wait_until(lambda: buffered_message_count(pending_call) == 8)
            del dropped_stream
            gc.collect()
            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            # No `end` yet: the call keeps its id, but not its messages.
            assert websocket_client_under_test._pending_calls_by_id == {
                pending_call.call_id: pending_call
            }
            assert buffered_message_count(pending_call) == 0

    def test_overflowed_stream_still_read_keeps_its_messages(self, scripted_server):
        server = scripted_server(answers_streams_with_messages(4, 16))
        with WebSocketClient(server.url) as websocket_client_under_test:
            overflowed_stream = start_status_stream(
                websocket_client_under_test, max_buffered_messages=3
            )
            # The canceller has dealt with the call; its reader is still there.
            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            versions_read = []
            with pytest.raises(WebSocketRpcError) as stream_error:
                for status in overflowed_stream:
                    versions_read.append(status.version[:1])
            assert versions_read == ["0", "1", "2"]
            assert stream_error.value.code is grpc.StatusCode.RESOURCE_EXHAUSTED

    def test_overflowed_stream_that_is_dropped_lets_go_of_its_messages(self, scripted_server):
        server = scripted_server(answers_streams_with_messages(4, 64 * 1024))
        with WebSocketClient(server.url) as websocket_client_under_test:
            overflowed_stream = start_status_stream(
                websocket_client_under_test, max_buffered_messages=3
            )
            pending_call = overflowed_stream._pending_call
            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            assert buffered_message_count(pending_call) == 3
            del overflowed_stream
            gc.collect()
            assert buffered_message_count(pending_call) == 0

    def test_stream_interrupted_as_its_start_returns_lets_go_of_its_messages(
        self, scripted_server, monkeypatch
    ):
        """
        The start went out and the reader kept the first answers, but the
        caller is interrupted before it gets the stream: no stream object
        exists that a finalizer could clear.
        """
        server = scripted_server(answers_streams_with_messages(8, 64 * 1024))
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_wait_until_start_sent = websocket_client_under_test._wait_until_start_sent
            interrupted_calls = []

            def wait_then_interrupt_once_answers_are_kept(pending_call, send_deadline):
                real_wait_until_start_sent(pending_call, send_deadline)
                assert wait_until(lambda: buffered_message_count(pending_call) == 8)
                interrupted_calls.append(pending_call)
                raise KeyboardInterrupt

            monkeypatch.setattr(
                websocket_client_under_test,
                "_wait_until_start_sent",
                wait_then_interrupt_once_answers_are_kept,
            )
            with pytest.raises(KeyboardInterrupt):
                start_status_stream(websocket_client_under_test)
            assert buffered_message_count(interrupted_calls[0]) == 0
            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])


class TestCancelAfterTheCancellerEnded:
    def test_cancel_queue_keeps_nothing_put_after_it_stopped(self):
        cancel_queue = websocket_client._CancelQueue()
        cancel_queue.put("queued before the stop")
        cancel_queue.stop()
        cancel_queue.put("queued after the stop")
        assert cancel_queue._queue.empty()

    def test_call_given_up_after_the_connection_ended_is_not_kept(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        websocket_client_under_test.close()
        assert not websocket_client_under_test._canceller_thread.is_alive()

        late_call = websocket_client._PendingCall(1, 1)
        late_call_reference = weakref.ref(late_call)
        websocket_client_under_test._give_up_locally(late_call)
        del late_call
        gc.collect()
        assert late_call_reference() is None


BAD_COUNTS = [
    (0, ValueError),
    (-1, ValueError),
    (True, TypeError),
    ("10", TypeError),
    (10.0, TypeError),
]


class TestCountOptionsChecked:
    """
    Counts of messages and bytes are checked where they are given. Used
    unchecked, a bad one failed only in the reader thread, at the first
    message, and took every other call on the connection with it.
    """

    @pytest.mark.parametrize(
        ("option_name", "bad_count", "expected_error"),
        [
            (option_name, bad_count, expected_error)
            for option_name in ("max_message_bytes", "max_buffered_stream_messages")
            for bad_count, expected_error in BAD_COUNTS
        ]
        # None means the default for the buffer, but there is no default
        # in place of a given max_message_bytes.
        + [("max_message_bytes", None, TypeError)],
    )
    def test_bad_client_option_is_refused_before_anything_is_built(
        self, no_threads_left_behind, monkeypatch, option_name, bad_count, expected_error
    ):
        def connect_that_must_not_run(*connect_arguments, **connect_options):
            raise AssertionError("a connection was begun")

        monkeypatch.setattr(websocket_client, "connect_websocket", connect_that_must_not_run)
        with pytest.raises(expected_error) as option_error:
            WebSocketClient("ws://127.0.0.1:9", **{option_name: bad_count})
        assert option_name in str(option_error.value)
        assert client_thread_names() == []

    @pytest.mark.parametrize(("bad_count", "expected_error"), BAD_COUNTS)
    def test_bad_max_buffered_messages_is_refused_with_nothing_sent(
        self, scripted_server, bad_count, expected_error
    ):
        server = scripted_server(answers_streams_with_messages(2, 16))
        with WebSocketClient(server.url) as websocket_client_under_test:
            running_stream = start_status_stream(websocket_client_under_test)
            with pytest.raises(expected_error) as option_error:
                start_status_stream(websocket_client_under_test, max_buffered_messages=bad_count)
            assert "max_buffered_messages" in str(option_error.value)
            # The other stream and the connection are untouched.
            assert [status.version[:1] for status in itertools.islice(running_stream, 2)] == [
                "0", "1"
            ]
            assert server.kinds_received() == ["start"]
            assert websocket_client_under_test._pending_calls_by_id.keys() == {
                running_stream._pending_call.call_id
            }


class TestReaderThreadFailure:
    def test_unexpected_reader_failure_fails_the_calls_and_closes_the_connection(
        self, scripted_server, monkeypatch, caplog
    ):
        connection_closed_for_the_server = threading.Event()
        server_saw_close_code = []

        def answers_once_then_waits_for_the_close(scripted_server, websocket):
            client_frame = scripted_server.read_client_frame(websocket)
            send_server_frame(websocket, call_id=client_frame.call_id, message=b"")
            try:
                while True:
                    scripted_server.read_client_frame(websocket)
            except ConnectionClosed as connection_closed:
                server_saw_close_code.append(connection_closed.rcvd and connection_closed.rcvd.code)
                connection_closed_for_the_server.set()
                raise

        server = scripted_server(answers_once_then_waits_for_the_close)
        with WebSocketClient(server.url) as websocket_client_under_test:

            def route_that_fails(server_frame):
                raise RuntimeError("a bug in the reader")

            monkeypatch.setattr(websocket_client_under_test, "_route_frame", route_that_fails)
            with caplog.at_level("ERROR", logger=websocket_client.__name__):
                stream = start_status_stream(websocket_client_under_test)
                outcome_kind, stream_error = outcome_within(PROMPT_SECONDS, lambda: next(stream))
            assert outcome_kind == "raised"
            assert stream_error.code is grpc.StatusCode.UNAVAILABLE
            assert "reader thread failed (RuntimeError: a bug in the reader)" in (
                stream_error.details
            )
            assert any("reader thread failed" in record.message for record in caplog.records)
            # The server is told, rather than left sending into a connection
            # nobody reads.
            assert connection_closed_for_the_server.wait(PROMPT_SECONDS)
            assert server_saw_close_code == [1011]
            with pytest.raises(WebSocketRpcError) as later_error:
                get_status_through(websocket_client_under_test)
            assert later_error.value.code is grpc.StatusCode.UNAVAILABLE
            assert "reader thread failed" in later_error.value.details


class TestCancelEndsTheStreamAtOnce:
    """`cancel()` ends a stream for its caller at once, as in gRPC."""

    def test_buffered_messages_are_not_yielded_after_cancel(self, scripted_server):
        server = scripted_server(answers_streams_with_messages(8, 16))
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test)
            pending_call = stream._pending_call
            assert wait_until(lambda: buffered_message_count(pending_call) == 8)
            assert next(stream).version[:1] == "0"

            stream.cancel()
            with pytest.raises(WebSocketRpcError) as stream_error:
                next(stream)
            assert stream_error.value.code is grpc.StatusCode.CANCELLED
            assert buffered_message_count(pending_call) == 0
            assert list(stream) == []
            # The server is told; the id stays taken until its `end`.
            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])
            assert pending_call.call_id in websocket_client_under_test._pending_calls_by_id

    def test_stream_without_a_timeout_whose_server_never_ends_it_does_not_hang(
        self, scripted_server
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test)
            # Else the start may still be in the writer's queue, and is taken back.
            assert wait_until(lambda: server.kinds_received() == ["start"])
            stream.cancel()
            outcome_kind, stream_error = outcome_within(PROMPT_SECONDS, lambda: next(stream))
            assert outcome_kind == "raised"
            assert stream_error.code is grpc.StatusCode.CANCELLED
            assert wait_until(lambda: server.kinds_received() == ["start", "cancel"])

    def test_cancel_wakes_a_reader_waiting_in_another_thread(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test)
            waiting_reader = BackgroundCall(lambda: next(stream))
            time.sleep(0.1)
            assert waiting_reader.is_running()
            stream.cancel()
            outcome_kind, stream_error = waiting_reader.result_within(PROMPT_SECONDS)
            assert outcome_kind == "raised"
            assert stream_error.code is grpc.StatusCode.CANCELLED

    def test_cancel_after_the_end_arrived_changes_nothing(self, scripted_server):
        def answers_and_ends(scripted_server, websocket):
            client_frame = scripted_server.read_client_frame(websocket)
            send_server_frame(websocket, call_id=client_frame.call_id, message=b"")
            send_server_frame(websocket, call_id=client_frame.call_id, end=end_of_call())
            reads_and_never_answers(scripted_server, websocket)

        server = scripted_server(answers_and_ends)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test)
            assert wait_until(lambda: stream._pending_call.is_over)
            stream.cancel()
            # The message that came before the end is still read, and nothing is sent.
            assert len(list(stream)) == 1
            time.sleep(0.1)
            assert server.kinds_received() == ["start"]


class TestCancelDuringAClosingHandshake:
    """
    The server sends Close and keeps the connection open: every send on it
    waits for the closing handshake. Neither `cancel()` nor leaving a
    stream's `with` block may wait with it; the cancel goes out from the
    canceller thread.
    """

    @pytest.mark.parametrize("how_the_stream_is_left", ["cancel", "with block"])
    def test_leaving_a_stream_does_not_wait_for_the_handshake(
        self, no_threads_left_behind, monkeypatch, how_the_stream_is_left
    ):
        # Longer than any wait of the test: only the peer ends the handshake.
        monkeypatch.setattr(
            websocket_client, "CLOSE_HANDSHAKE_TIMEOUT_SECONDS", 3 * STEP_TIMEOUT_SECONDS
        )
        with socket.create_server(("127.0.0.1", 0)) as listening_socket:
            listening_socket.settimeout(STEP_TIMEOUT_SECONDS)
            bridge_port = listening_socket.getsockname()[1]
            opening = BackgroundCall(lambda: WebSocketClient(f"ws://127.0.0.1:{bridge_port}"))
            accepted_socket, _ = listening_socket.accept()
            with accepted_socket:
                accepted_socket.settimeout(STEP_TIMEOUT_SECONDS)
                raw_peer_answers_the_opening_handshake(accepted_socket)
                outcome_kind, websocket_client_under_test = opening.result_within(
                    STEP_TIMEOUT_SECONDS
                )
                assert outcome_kind == "returned"
                real_send = websocket_client_under_test._websocket.send
                cancel_send_entered = threading.Event()
                threads_that_sent_the_cancel = []

                def send_that_reports_the_cancel(encoded_frame):
                    if frame_kind(encoded_frame) == "cancel":
                        threads_that_sent_the_cancel.append(threading.current_thread().name)
                        cancel_send_entered.set()
                    return real_send(encoded_frame)

                monkeypatch.setattr(
                    websocket_client_under_test._websocket, "send", send_that_reports_the_cancel
                )
                try:
                    stream = start_status_stream(websocket_client_under_test)
                    _, start_payload = raw_peer_reads_one_client_frame(accepted_socket)
                    assert frame_kind(start_payload) == "start"
                    accepted_socket.sendall(NORMAL_CLOSE_FRAME_FROM_THE_SERVER)
                    opcode, _ = raw_peer_reads_one_client_frame(accepted_socket)
                    assert opcode == WEBSOCKET_OPCODE_CLOSE

                    def leave_the_stream():
                        if how_the_stream_is_left == "cancel":
                            stream.cancel()
                        else:
                            with stream:
                                pass

                    outcome_kind, _ = outcome_within(PROMPT_SECONDS, leave_the_stream)
                    assert outcome_kind == "returned"
                    assert cancel_send_entered.wait(PROMPT_SECONDS)
                    assert threads_that_sent_the_cancel == ["websocket-client-canceller"]
                finally:
                    with contextlib.suppress(OSError):
                        accepted_socket.shutdown(socket.SHUT_RDWR)
            websocket_client_under_test.close()


class TestSendFailuresAreRpcErrors:
    """A send that fails for a reason of its own is UNAVAILABLE, not a raw exception."""

    def test_send_error_is_unavailable_with_its_cause(self, scripted_server, monkeypatch):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            send_error = OSError("the send failed")

            def send_that_fails(encoded_frame):
                raise send_error

            monkeypatch.setattr(websocket_client_under_test._websocket, "send", send_that_fails)
            for start_call in (get_status_through, start_status_stream):
                with pytest.raises(WebSocketRpcError) as call_error:
                    start_call(websocket_client_under_test, timeout=STEP_TIMEOUT_SECONDS)
                assert call_error.value.code is grpc.StatusCode.UNAVAILABLE
                assert "OSError: the send failed" in call_error.value.details
                assert "Nothing was sent" in call_error.value.details
                assert call_error.value.__cause__ is send_error
            assert websocket_client_under_test._pending_calls_by_id == {}

    def test_error_while_waiting_for_room_is_unavailable_with_its_cause(
        self, scripted_server, monkeypatch
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            room_error = RuntimeError("no room to look at")

            def wait_for_room_that_fails(room_limit_bytes, timeout_seconds=None,
                                         stop_waiting=None):
                raise room_error

            monkeypatch.setattr(
                websocket_client_under_test._writer, "wait_for_room", wait_for_room_that_fails
            )
            with pytest.raises(WebSocketRpcError) as call_error:
                get_status_through(websocket_client_under_test)
            assert call_error.value.code is grpc.StatusCode.UNAVAILABLE
            assert call_error.value.__cause__ is room_error
            assert server.kinds_received() == []

    def test_failed_cancel_does_not_replace_the_error_of_the_with_block(
        self, scripted_server, monkeypatch, caplog
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stream = start_status_stream(websocket_client_under_test)

            def cancel_that_fails():
                raise RuntimeError("the cancel failed")

            monkeypatch.setattr(stream, "cancel", cancel_that_fails)
            with caplog.at_level("ERROR", logger=websocket_client.__name__):
                with pytest.raises(LookupError, match="the with block's own error"):
                    with stream:
                        raise LookupError("the with block's own error")
            assert any("Could not cancel" in record.message for record in caplog.records)
            # Without an error of its own the block reports the failed cancel.
            with pytest.raises(RuntimeError, match="the cancel failed"):
                with stream:
                    pass


# Makes every import of `websockets` fail as if it were not installed.
WITHOUT_WEBSOCKETS = "import sys; sys.modules['websockets'] = None; "

WEBSOCKET_STATUS_EXAMPLE = (
    Path(__file__).resolve().parent.parent / "examples" / "python" / "websocket_status.py"
)


def run_python_without_websockets(code):
    """Run `code` in a child interpreter in which `websockets` cannot be imported."""
    return subprocess.run(
        [sys.executable, "-c", WITHOUT_WEBSOCKETS + code],
        capture_output=True,
        text=True,
        timeout=60,
    )


class TestWithoutTheWebsocketsPackage:
    def test_import_names_the_extra_to_install(self):
        child = run_python_without_websockets(
            "import linuxcnc_grpc.websocket_client"
        )
        assert child.returncode != 0
        last_line = child.stderr.strip().splitlines()[-1]
        assert last_line.startswith("ModuleNotFoundError: linuxcnc_grpc.websocket_client needs")
        assert "pip install 'linuxcnc-grpc[websocket]'" in last_line

    def test_the_example_says_what_to_install_without_a_traceback(self):
        child = run_python_without_websockets(
            "import runpy; "
            f"sys.argv = ['websocket_status.py', '--url', 'ws://127.0.0.1:9']; "
            f"runpy.run_path({str(WEBSOCKET_STATUS_EXAMPLE)!r}, run_name='__main__')"
        )
        assert child.returncode == 1
        assert "Traceback" not in child.stderr
        assert "pip install 'linuxcnc-grpc[websocket]'" in child.stderr


def floods_every_stream(scripted_server, websocket):
    """Sends messages on the first call for as long as the connection lasts."""
    client_frame = scripted_server.read_client_frame(websocket)
    status_message = linuxcnc_pb2.LinuxCNCStatus(version="x" * 1000).SerializeToString()
    while not scripted_server.released.is_set():
        send_server_frame(websocket, call_id=client_frame.call_id, message=status_message)


class TestCloseUnderAStreamNobodyReads:
    """
    `websockets` stops reading the socket once 16 frames wait for `recv()`,
    and its closing handshake then waits the close timeout. The client's
    reader takes every frame at once whatever the caller does, so close()
    does not wait for that, with the stream's buffer room left or overflowed.
    """

    @pytest.mark.parametrize("max_buffered_messages", [10**6, None])
    def test_close_is_prompt_while_the_server_floods_an_unread_stream(
        self, scripted_server, max_buffered_messages
    ):
        server = scripted_server(floods_every_stream)
        websocket_client_under_test = WebSocketClient(server.url)
        unread_stream = start_status_stream(
            websocket_client_under_test, max_buffered_messages=max_buffered_messages
        )
        pending_call = unread_stream._pending_call
        if max_buffered_messages is None:
            assert wait_until(lambda: pending_call.is_over)  # overflowed
        else:
            assert wait_until(lambda: buffered_message_count(pending_call) > 2000)
        close_started = time.monotonic()
        websocket_client_under_test.close()
        # Far below the 2 s handshake timeout the close would otherwise wait.
        assert time.monotonic() - close_started < 1.0


def answers_get_status_and_reports_the_close(connection_closed_for_the_server):
    """Answers every GetStatus; sets the event when the client closes the connection."""

    def handler(scripted_server, websocket):
        try:
            while True:
                client_frame = scripted_server.read_client_frame(websocket)
                if client_frame.WhichOneof("kind") != "start":
                    continue
                if client_frame.start.method == GET_STATUS_METHOD:
                    send_server_frame(
                        websocket,
                        call_id=client_frame.call_id,
                        message=linuxcnc_pb2.LinuxCNCStatus().SerializeToString(),
                    )
                    send_server_frame(websocket, call_id=client_frame.call_id, end=end_of_call())
        except ConnectionClosed:
            connection_closed_for_the_server.set()
            raise

    return handler


class TestClientDroppedWithoutClose:
    """
    A client nobody refers to closes its connection when it is collected,
    as a gRPC channel does, and its threads end. Whatever still uses it (a
    stub, a stream) keeps it alive.
    """

    def test_dropped_client_closes_its_connection_and_its_threads_end(self, scripted_server):
        connection_closed_for_the_server = threading.Event()
        server = scripted_server(
            answers_get_status_and_reports_the_close(connection_closed_for_the_server)
        )
        dropped_client = WebSocketClient(server.url)
        get_status_through(dropped_client, timeout=STEP_TIMEOUT_SECONDS)
        dropped_client_reference = weakref.ref(dropped_client)
        del dropped_client
        # The reader may hold it for a moment more, while it routes a frame.
        assert wait_until(
            lambda: (gc.collect(), dropped_client_reference() is None)[1],
            timeout=PROMPT_SECONDS,
        )
        assert connection_closed_for_the_server.wait(PROMPT_SECONDS)
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)

    def test_a_stub_and_a_stream_keep_the_client_alive(self, scripted_server):
        connection_closed_for_the_server = threading.Event()
        server = scripted_server(
            answers_get_status_and_reports_the_close(connection_closed_for_the_server)
        )
        stub = websocket_client.LinuxCNCWebSocketStub(WebSocketClient(server.url))
        gc.collect()
        stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=STEP_TIMEOUT_SECONDS)
        stream = stub.StreamStatus(linuxcnc_pb2.StreamStatusRequest())
        del stub
        gc.collect()
        time.sleep(0.1)
        assert not connection_closed_for_the_server.is_set()
        assert not stream._pending_call.is_over

        del stream
        gc.collect()
        assert connection_closed_for_the_server.wait(PROMPT_SECONDS)
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)

    def test_closed_client_leaves_nothing_for_the_finalizer(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        close_when_dropped = websocket_client_under_test._close_when_dropped
        assert close_when_dropped.alive
        websocket_client_under_test.close()
        assert not close_when_dropped.alive

    def test_client_whose_last_reference_is_in_its_canceller_closes_once_it_lets_go(
        self, scripted_server, monkeypatch
    ):
        """
        The finalizer then runs in the canceller itself, in the middle of a
        send: it must only queue the close, which the canceller does next.
        """
        connection_closed_for_the_server = threading.Event()
        server = scripted_server(
            answers_get_status_and_reports_the_close(connection_closed_for_the_server)
        )
        dropped_client = WebSocketClient(server.url)
        websocket = dropped_client._websocket
        real_send = websocket.send
        cancel_send_entered = threading.Event()
        cancel_may_go_on = threading.Event()

        # Refers to the connection only, never to the client.
        def send_that_holds_the_cancel(encoded_frame):
            if frame_kind(encoded_frame) == "cancel":
                cancel_send_entered.set()
                assert cancel_may_go_on.wait(STEP_TIMEOUT_SECONDS)
            return real_send(encoded_frame)

        monkeypatch.setattr(websocket, "send", send_that_holds_the_cancel)
        stream = start_status_stream(dropped_client)
        assert wait_until(lambda: server.kinds_received() == ["start"])
        dropped_client_reference = weakref.ref(dropped_client)
        stream.cancel()
        assert cancel_send_entered.wait(PROMPT_SECONDS)
        del stream, dropped_client
        gc.collect()
        # The canceller, inside `_send_cancel`, holds the client.
        assert dropped_client_reference() is not None
        time.sleep(0.1)
        assert not connection_closed_for_the_server.is_set()

        cancel_may_go_on.set()
        assert wait_until(
            lambda: (gc.collect(), dropped_client_reference() is None)[1],
            timeout=PROMPT_SECONDS,
        )
        assert connection_closed_for_the_server.wait(PROMPT_SECONDS)
        assert server.kinds_received() == ["start", "cancel"]
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)


# =============================================================================
# A stop is sent whatever its caller does
# =============================================================================

SEND_COMMAND_METHOD = "/linuxcnc.LinuxCNCService/SendCommand"

STOP_SERIAL = 99


def estop_command(serial=STOP_SERIAL):
    return linuxcnc_pb2.LinuxCNCCommand(
        serial=serial, state=linuxcnc_pb2.StateCommand(state=linuxcnc_pb2.STATE_ESTOP)
    )


def send_stop_through(websocket_client_under_test, **call_options):
    return websocket_client_under_test.call_unary(
        SEND_COMMAND_METHOD, estop_command(), linuxcnc_pb2.CommandResponse, **call_options
    )


def start_stop_stream(websocket_client_under_test, **call_options):
    """A stop made with `call_stream`, as a caller of the generic API can."""
    return websocket_client_under_test.call_stream(
        SEND_COMMAND_METHOD, estop_command(), linuxcnc_pb2.CommandResponse, **call_options
    )


def stop_starts_received(server):
    return [
        client_frame
        for client_frame in server.frames_received
        if client_frame.WhichOneof("kind") == "start"
        and client_frame.start.method == SEND_COMMAND_METHOD
    ]


def frames_up_to_a_cancelled_marker(server, websocket_client_under_test):
    """
    Every frame the server has read once a marker stream, started now, has
    arrived and its cancel has followed it. Cancels go out from one thread,
    in the order they were queued, so a cancel queued for a call before
    this would be among the frames.
    """
    marker_stream = start_status_stream(websocket_client_under_test)
    marker_call_id = marker_stream._pending_call.call_id

    def marker_frame_arrived(kind):
        return any(
            client_frame.call_id == marker_call_id and client_frame.WhichOneof("kind") == kind
            for client_frame in server.frames_received
        )

    assert wait_until(lambda: marker_frame_arrived("start"))
    marker_stream.cancel()
    assert wait_until(lambda: marker_frame_arrived("cancel"))
    return [
        client_frame for client_frame in server.frames_received
        if client_frame.call_id != marker_call_id
    ]


def assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call):
    """The stop's id is not given to a new call until the server ends the stop."""
    stop_call_id = stop_call.call_id
    assert websocket_client_under_test._pending_calls_by_id.get(stop_call_id) is stop_call
    websocket_client_under_test._call_id_counter = itertools.count(stop_call_id)
    kept_stream = start_status_stream(websocket_client_under_test)  # held, or it is cancelled
    assert kept_stream._pending_call.call_id != stop_call_id
    send_server_frame(server.connection, call_id=stop_call_id, end=end_of_call())
    assert wait_until(
        lambda: stop_call_id not in websocket_client_under_test._pending_calls_by_id
    )
    return kept_stream


class TestStopIsJudgedLikeTheBridge:
    """The client and the bridge use one judgement of an encoded request."""

    def test_the_client_uses_the_shared_judgement(self):
        from linuxcnc_grpc import stop_commands, websocket_bridge

        assert websocket_client.encoded_request_only_stops_things is (
            stop_commands.encoded_request_only_stops_things
        )
        assert websocket_bridge.encoded_request_only_stops_things is (
            stop_commands.encoded_request_only_stops_things
        )

    def test_the_shared_judgement_gives_the_recorded_answers(self):
        import json

        from linuxcnc_grpc.stop_commands import encoded_request_only_stops_things

        vectors_path = Path(__file__).parent / "fixtures" / "stop_command_vectors.json"
        for case in json.loads(vectors_path.read_text(encoding="utf-8"))["cases"]:
            assert (
                encoded_request_only_stops_things(bytes.fromhex(case["hex"]))
                is case["only_stops_things"]
            ), case["name"]

    def test_only_a_send_command_stop_counts_whatever_its_timeout(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stop_stream = start_stop_stream(websocket_client_under_test)
            try:
                # Raises DEADLINE_EXCEEDED unless its start was handed over at once.
                zero_timeout_stop_stream = start_stop_stream(websocket_client_under_test, timeout=0)
            except WebSocketRpcError as call_error:
                assert "it is still sent" in call_error.details
                zero_timeout_stop_stream = None
            assert newest_pending_call(websocket_client_under_test).is_stop
            del zero_timeout_stop_stream
            command_stream = websocket_client_under_test.call_stream(
                SEND_COMMAND_METHOD,
                linuxcnc_pb2.LinuxCNCCommand(
                    state=linuxcnc_pb2.StateCommand(state=linuxcnc_pb2.STATE_ON)
                ),
                linuxcnc_pb2.CommandResponse,
            )
            status_stream = start_status_stream(websocket_client_under_test)
            assert stop_stream._pending_call.is_stop
            assert not command_stream._pending_call.is_stop
            assert not status_stream._pending_call.is_stop


class TestStopIsSentWhateverItsCallerDoes:
    """
    Nothing the caller does after making a stop decides whether it is sent:
    a timeout, an interrupt, `cancel()`, leaving a `with` block or dropping a
    stream only decide whether the caller hears the answer. No `cancel`
    frame is sent for a stop, and its id stays taken until its `end`.
    """

    def test_stop_whose_timeout_passes_while_it_waits_for_room_is_still_sent(
        self, scripted_server, monkeypatch
    ):
        server = scripted_server(reads_and_never_answers)
        room_given = threading.Event()
        with WebSocketClient(server.url) as websocket_client_under_test:
            waiting_for_room = hold_the_room_until(
                websocket_client_under_test, monkeypatch, room_given
            )
            try:
                call_started = time.monotonic()
                outcome_kind, call_error = outcome_within(
                    STEP_TIMEOUT_SECONDS,
                    lambda: send_stop_through(websocket_client_under_test, timeout=0.3),
                )
                seconds_taken = time.monotonic() - call_started
                assert outcome_kind == "raised"
                assert call_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
                assert "it is still sent" in call_error.details
                assert "Nothing was sent" not in call_error.details
                assert seconds_taken >= 0.3
                # The sender waits on for room, without a deadline.
                assert waiting_for_room.waits_in_progress == [None]
                stop_call = newest_pending_call(websocket_client_under_test)
                assert stop_call.is_stop
                assert not stop_call.start_withdrawn
            finally:
                room_given.set()

            assert wait_until(lambda: len(stop_starts_received(server)) == 1)
            [stop_start] = stop_starts_received(server)
            assert stop_start.call_id == stop_call.call_id
            assert stop_start.start.timeout_ms == 300
            assert linuxcnc_pb2.LinuxCNCCommand.FromString(
                stop_start.start.request
            ).serial == STOP_SERIAL
            assert stop_call.write_ticket.expires_at is None
            frames_read = frames_up_to_a_cancelled_marker(server, websocket_client_under_test)
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == ["start"]
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)

    def test_stop_still_in_the_writer_queue_at_its_timeout_is_not_taken_back(
        self, scripted_server, monkeypatch
    ):
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 0.2)
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        with WebSocketClient(server.url) as websocket_client_under_test:
            filler_streams = stall_the_writer(websocket_client_under_test)
            stop_call_in_the_background = BackgroundCall(
                lambda: send_stop_through(websocket_client_under_test, timeout=0.3)
            )
            assert wait_until(
                lambda: len(websocket_client_under_test._pending_calls_by_id)
                == len(filler_streams) + 1
            )
            stop_call = newest_pending_call(websocket_client_under_test)
            assert wait_until(lambda: start_is_in_the_writer_queue(stop_call))

            outcome_kind, call_error = stop_call_in_the_background.result_within(
                STEP_TIMEOUT_SECONDS
            )
            assert outcome_kind == "raised"
            assert call_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
            assert "it is still sent" in call_error.details
            assert not stop_call.write_ticket.withdrawn
            assert websocket_client_under_test._pending_calls_by_id[stop_call.call_id] is stop_call

            server.may_read.set()
            frames_read = frames_up_to_a_cancelled_marker(server, websocket_client_under_test)
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == (
                ["start"] * (len(filler_streams) + 1)
            )
            assert frames_read[-1].call_id == stop_call.call_id
            assert frames_read[-1].start.method == SEND_COMMAND_METHOD
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)
            del filler_streams

    def test_stop_given_up_at_its_local_deadline_is_not_cancelled(
        self, scripted_server, monkeypatch
    ):
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 0.2)
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            outcome_kind, call_error = outcome_within(
                STEP_TIMEOUT_SECONDS,
                lambda: send_stop_through(websocket_client_under_test, timeout=0.2),
            )
            assert outcome_kind == "raised"
            assert call_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
            assert "No answer" in call_error.details
            assert "it is still sent" in call_error.details
            stop_call = newest_pending_call(websocket_client_under_test)

            frames_read = frames_up_to_a_cancelled_marker(server, websocket_client_under_test)
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == ["start"]
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)

    def test_stop_interrupted_while_it_waits_for_room_is_still_sent(
        self, scripted_server, monkeypatch
    ):
        server = scripted_server(reads_and_never_answers)
        room_given = threading.Event()
        with WebSocketClient(server.url) as websocket_client_under_test:
            waiting_for_room = hold_the_room_until(
                websocket_client_under_test, monkeypatch, room_given
            )

            def interrupted_once_the_sender_waits(pending_call, until, or_final_status):
                assert waiting_for_room.wait(STEP_TIMEOUT_SECONDS)
                raise KeyboardInterrupt

            try:
                with monkeypatch.context() as patched:
                    patched.setattr(
                        websocket_client._PendingCall,
                        "wait_for_start_outcome",
                        interrupted_once_the_sender_waits,
                    )
                    with pytest.raises(KeyboardInterrupt):
                        send_stop_through(websocket_client_under_test)
                stop_call = newest_pending_call(websocket_client_under_test)
                assert not stop_call.start_withdrawn
                assert stop_call.final_status[0] is grpc.StatusCode.CANCELLED
                assert "it is still sent" in stop_call.final_status[1]
            finally:
                room_given.set()

            assert wait_until(lambda: len(stop_starts_received(server)) == 1)
            frames_read = frames_up_to_a_cancelled_marker(server, websocket_client_under_test)
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == ["start"]
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)

    def test_stop_interrupted_before_it_was_queued_is_queued_again(
        self, scripted_server, monkeypatch
    ):
        """
        Interrupted between the queue's `put` and the flag that says it was
        queued: put again, and sent once.
        """
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            starts_to_send = websocket_client_under_test._starts_to_send
            stop_in_the_queue = []

            class QueueThatInterruptsAfterTheStop:
                """The sender's queue, whose first `put` of a stop raises once it has put."""

                def put(self, queued_start):
                    starts_to_send.put(queued_start)
                    if not stop_in_the_queue and queued_start and queued_start[0].is_stop:
                        stop_in_the_queue.append(queued_start[0])
                        raise KeyboardInterrupt

            with monkeypatch.context() as patched:
                patched.setattr(
                    websocket_client_under_test, "_starts_to_send", QueueThatInterruptsAfterTheStop()
                )
                with pytest.raises(KeyboardInterrupt):
                    send_stop_through(websocket_client_under_test)
            [stop_call] = stop_in_the_queue
            assert stop_call.start_queued

            frames_read = frames_up_to_a_cancelled_marker(server, websocket_client_under_test)
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == ["start"]
            assert frames_read[0].call_id == stop_call.call_id
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)

    def test_stop_interrupted_while_it_waits_for_its_answer_is_not_cancelled(
        self, scripted_server, monkeypatch
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_next_frame = websocket_client._PendingCall.next_frame

            def interrupted_once_the_stop_arrived(pending_call, local_deadline=None):
                if pending_call.is_stop:
                    assert wait_until(lambda: len(stop_starts_received(server)) == 1)
                    raise KeyboardInterrupt
                return real_next_frame(pending_call, local_deadline)

            with monkeypatch.context() as patched:
                patched.setattr(
                    websocket_client._PendingCall, "next_frame", interrupted_once_the_stop_arrived
                )
                with pytest.raises(KeyboardInterrupt):
                    send_stop_through(websocket_client_under_test)
            stop_call = newest_pending_call(websocket_client_under_test)
            assert stop_call.final_status[0] is grpc.StatusCode.CANCELLED
            assert "it is still sent" in stop_call.final_status[1]

            frames_read = frames_up_to_a_cancelled_marker(server, websocket_client_under_test)
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == ["start"]
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)

    @pytest.mark.parametrize("make_the_call", [send_stop_through, start_stop_stream])
    def test_stop_interrupted_as_it_is_handed_to_its_caller_is_not_cancelled(
        self, scripted_server, monkeypatch, make_the_call
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_start_call = websocket_client_under_test._start_call

            def start_call_interrupted_on_its_return(*start_arguments, **start_options):
                real_start_call(*start_arguments, **start_options)
                raise KeyboardInterrupt

            with monkeypatch.context() as patched:
                patched.setattr(
                    websocket_client_under_test, "_start_call", start_call_interrupted_on_its_return
                )
                with pytest.raises(KeyboardInterrupt):
                    make_the_call(websocket_client_under_test)
            stop_call = newest_pending_call(websocket_client_under_test)
            assert stop_call.final_status[0] is grpc.StatusCode.CANCELLED

            frames_read = frames_up_to_a_cancelled_marker(server, websocket_client_under_test)
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == ["start"]
            assert frames_read[0].call_id == stop_call.call_id
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)

    @pytest.mark.parametrize("leave_the_stream", ["cancel", "with block", "drop"])
    def test_stream_of_a_stop_left_by_its_caller_sends_no_cancel(
        self, scripted_server, leave_the_stream
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stop_stream = start_stop_stream(websocket_client_under_test)
            stop_call = stop_stream._pending_call
            assert wait_until(lambda: len(stop_starts_received(server)) == 1)
            if leave_the_stream == "cancel":
                stop_stream.cancel()
                with pytest.raises(WebSocketRpcError) as stream_error:
                    next(stop_stream)
                assert stream_error.value.code is grpc.StatusCode.CANCELLED
                assert "it is still sent" in stream_error.value.details
            elif leave_the_stream == "with block":
                with stop_stream:
                    pass
                assert stop_call.final_status[0] is grpc.StatusCode.CANCELLED
            else:
                stop_stream_reference = weakref.ref(stop_stream)
            del stop_stream
            if leave_the_stream == "drop":
                gc.collect()
                assert stop_stream_reference() is None
                assert stop_call.reader_gone

            frames_read = frames_up_to_a_cancelled_marker(server, websocket_client_under_test)
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == ["start"]
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)

    def test_stop_with_a_timeout_of_0_is_still_sent(self, scripted_server, monkeypatch):
        """
        A computed budget that reached 0 must not drop the stop: it goes out
        with `timeout_ms` 0 (the bridge applies no deadline to a stop), and
        its caller is treated like any caller whose deadline has passed.
        """
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 0.2)
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            with pytest.raises(WebSocketRpcError) as call_error:
                send_stop_through(websocket_client_under_test, timeout=0)
            assert call_error.value.code is grpc.StatusCode.DEADLINE_EXCEEDED
            assert "it is still sent" in call_error.value.details
            assert "Nothing was sent" not in call_error.value.details
            stop_call = newest_pending_call(websocket_client_under_test)
            assert stop_call.is_stop
            assert wait_until(lambda: len(stop_starts_received(server)) == 1)
            [stop_start] = stop_starts_received(server)
            assert stop_start.start.HasField("timeout_ms")
            assert stop_start.start.timeout_ms == 0
            frames_read = frames_up_to_a_cancelled_marker(server, websocket_client_under_test)
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == ["start"]
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)

    def test_command_that_is_not_a_stop_with_a_timeout_of_0_is_not_sent(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            with pytest.raises(WebSocketRpcError) as call_error:
                websocket_client_under_test.call_unary(
                    SEND_COMMAND_METHOD,
                    linuxcnc_pb2.LinuxCNCCommand(
                        state=linuxcnc_pb2.StateCommand(state=linuxcnc_pb2.STATE_ON)
                    ),
                    linuxcnc_pb2.CommandResponse,
                    timeout=0,
                )
            assert call_error.value.code is grpc.StatusCode.DEADLINE_EXCEEDED
            assert "Nothing was sent" in call_error.value.details
            assert websocket_client_under_test._pending_calls_by_id == {}
            assert frames_up_to_a_cancelled_marker(server, websocket_client_under_test) == []


def _function_node(function):
    """`function`'s AST node and the line its source starts at."""
    import ast
    import inspect
    import textwrap

    source_lines, first_line = inspect.getsourcelines(function)
    return ast.parse(textwrap.dedent("".join(source_lines))).body[0], first_line


def _lines_of_statements(statements, first_line):
    """The line of every statement in `statements` and below, but `try` and `pass` lines."""
    import ast

    line_numbers = set()
    for statement in statements:
        for inner in ast.walk(statement):
            # A try or pass line runs no code (see test_stop_priority.py).
            if isinstance(inner, ast.stmt) and not isinstance(
                inner, (ast.FunctionDef, ast.Try, ast.Pass)
            ):
                # An `if (` whose condition starts on the next line runs no
                # code on its own line either: its first line event is the
                # condition's.
                first_code_line = (
                    inner.test.lineno if isinstance(inner, (ast.If, ast.While)) else inner.lineno
                )
                line_numbers.add(first_line + first_code_line - 1)
    return line_numbers


def statement_lines_of(function):
    """The line of every statement of `function` but its docstring, `try` and `pass` lines."""
    import ast

    function_node, first_line = _function_node(function)
    body = function_node.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    return sorted(_lines_of_statements(body, first_line))


def statement_lines_under(function, branch_of):
    """
    The statement lines of `function` in the branches `branch_of(node)` names
    for each of its AST nodes (a list of statements, or None).
    """
    import ast

    function_node, first_line = _function_node(function)
    line_numbers = set()
    for node in ast.walk(function_node):
        statements = branch_of(node)
        if statements:
            line_numbers |= _lines_of_statements(statements, first_line)
    return line_numbers


def first_line_containing(function, text):
    """The line number of the first line of `function`'s source that contains `text`."""
    import inspect

    source_lines, first_line = inspect.getsourcelines(function)
    for offset, source_line in enumerate(source_lines):
        if text in source_line:
            return first_line + offset
    raise AssertionError(f"{text!r} is not in {function.__name__}")


# Injecting more than one interrupt needs `sys.monitoring` (Python 3.12+): a
# `sys.settrace` tracer that raises is removed for its thread, so a second
# injection through it never fires.
MONITORING_AVAILABLE = sys.version_info >= (3, 12)
needs_monitoring = pytest.mark.skipif(
    not MONITORING_AVAILABLE,
    reason="injecting a second interrupt needs sys.monitoring (Python 3.12+)",
)


@contextlib.contextmanager
def keyboard_interrupts_at(interrupt_points, thread_name):
    """
    While the block runs, raise KeyboardInterrupt in the thread named
    `thread_name` at each (function, line) of `interrupt_points`, the first
    time that line runs, in that order. Yields the list of the points that
    raised, as (function name, line).

    Uses `sys.monitoring` on a free tool id where it exists (not the
    debugger's, nor the one coverage.py uses); below Python 3.12 a line
    tracer, which can inject one interrupt only.
    """
    points_left = list(interrupt_points)
    raised_at = []

    def raise_at_the_next_point(code, line_number):
        if not points_left or threading.current_thread().name != thread_name:
            return
        function, point_line = points_left[0]
        if code is function.__code__ and line_number == point_line:
            points_left.pop(0)
            raised_at.append((function.__name__, line_number))
            raise KeyboardInterrupt(f"injected at {function.__name__}:{line_number}")

    if not MONITORING_AVAILABLE:
        assert len(interrupt_points) <= 1, "a line tracer can inject one interrupt only"

        def line_tracer(frame, event, _argument):
            if event == "line":
                raise_at_the_next_point(frame.f_code, frame.f_lineno)
            return line_tracer

        def thread_tracer(frame, event, _argument):
            if threading.current_thread().name != thread_name or not points_left:
                return None
            return line_tracer

        previous_tracer = threading.gettrace()
        threading.settrace(thread_tracer)
        try:
            yield raised_at
        finally:
            threading.settrace(previous_tracer)
        return

    monitoring = sys.monitoring
    tool_id = next(
        candidate_id
        for candidate_id in (monitoring.PROFILER_ID, monitoring.OPTIMIZER_ID, 3, 4)
        if monitoring.get_tool(candidate_id) is None
    )
    monitored_code = {function.__code__ for function, _ in interrupt_points}
    monitoring.use_tool_id(tool_id, "test interrupt injection")
    try:
        monitoring.register_callback(tool_id, monitoring.events.LINE, raise_at_the_next_point)
        for code in monitored_code:
            monitoring.set_local_events(tool_id, code, monitoring.events.LINE)
        yield raised_at
    finally:
        for code in monitored_code:
            monitoring.set_local_events(tool_id, code, monitoring.events.NO_EVENTS)
        monitoring.register_callback(tool_id, monitoring.events.LINE, None)
        monitoring.free_tool_id(tool_id)


START_CALL = websocket_client.WebSocketClient._start_call
KEEP_STOP = websocket_client.WebSocketClient._keep_stop_whose_caller_left
# Where `_start_call` registers a stop and where it queues it.
STOP_REGISTERED_LINE = first_line_containing(
    START_CALL, "self._pending_calls_by_id[call_id] = pending_call"
)
STOP_QUEUED_LINE = first_line_containing(START_CALL, "self._starts_to_send.put((pending_call, None")
# The statement that runs right after a stop was registered.
LINE_AFTER_STOP_REGISTERED = min(
    line_number for line_number in statement_lines_of(START_CALL)
    if line_number > STOP_REGISTERED_LINE
)


def _branch_a_stop_without_timeout_skips(node):
    """The branches of `_start_call` a stop made with no timeout on an open client never runs."""
    import ast

    if isinstance(node, ast.ExceptHandler):
        return node.body  # nothing failed
    if isinstance(node, ast.If):
        condition = ast.unparse(node.test)
        if condition in (
            "self._connection_closed or self._closing",  # the refusal
            "self._lock._is_owned()",  # called from code that interrupted the client
            "timeout_milliseconds is not None",
            "not is_stop",
        ):
            return node.body
        if condition == "is_stop":
            return node.orelse
    return None


# The statements of `_start_call` that do not run for the stops the sweep makes.
START_CALL_LINES_A_STOP_SKIPS = statement_lines_under(
    START_CALL, _branch_a_stop_without_timeout_skips
)
# The early return of `_keep_stop_whose_caller_left`, for a stop that is not
# registered: the recovery of a registered stop never runs it.
KEEP_STOP_RETURN_LINE = first_line_containing(KEEP_STOP, "return  # never registered")


def make_a_stop_interrupted_at(websocket_client_under_test, interrupt_points,
                               points_expected_to_fire=None):
    """
    Make a stop (`call_stream`, which returns once the start is with the
    connection) in a thread of its own that gets KeyboardInterrupt at each
    (function, line) of `interrupt_points`, the first time that line runs, in
    that order. Fails unless exactly `points_expected_to_fire` raised (by
    default every point), so that no test passes with an injection that did
    not fire. Returns (the points that raised, what the call returned or
    raised).
    """
    if points_expected_to_fire is None:
        points_expected_to_fire = interrupt_points
    outcome = []

    def make_the_stop():
        try:
            outcome.append(("returned", start_stop_stream(websocket_client_under_test)))
        except BaseException as error:
            outcome.append(("raised", error))

    with keyboard_interrupts_at(interrupt_points, "test-stop-caller") as raised_at:
        caller = threading.Thread(target=make_the_stop, name="test-stop-caller", daemon=True)
        caller.start()
        caller.join(STEP_TIMEOUT_SECONDS)
    assert not caller.is_alive()
    assert raised_at == [
        (function.__name__, line_number) for function, line_number in points_expected_to_fire
    ]
    return raised_at, outcome[0]


_STOP_STILL_SENT_TEXT = "it is still sent"


def record_the_calls_made(monkeypatch):
    """A list that gets every `_PendingCall` the client makes from now on."""
    calls_made = []

    class RecordedPendingCall(websocket_client._PendingCall):
        def __init__(self, *call_arguments, **call_options):
            super().__init__(*call_arguments, **call_options)
            calls_made.append(self)

    monkeypatch.setattr(websocket_client, "_PendingCall", RecordedPendingCall)
    return calls_made


def registered_stops_of(websocket_client_under_test):
    with websocket_client_under_test._lock:
        return [
            pending_call
            for pending_call in websocket_client_under_test._pending_calls_by_id.values()
            if pending_call.is_stop
        ]


class TestARegisteredStopHasItsFrame:
    """
    An interrupt at any statement of `_start_call` of a stop leaves one of
    two outcomes and nothing else: the stop is sent once, while the
    connection is open, and its id is taken until its `end`; or it was never
    registered, and nothing is sent. Never "registered and not sent".
    """

    @pytest.mark.parametrize("line_number", statement_lines_of(START_CALL))
    def test_an_interrupt_at_any_statement_of_start_call(
        self, scripted_server, monkeypatch, line_number
    ):
        server = scripted_server(reads_and_never_answers)
        calls_made = record_the_calls_made(monkeypatch)
        with WebSocketClient(server.url) as websocket_client_under_test:
            interrupt_points = [(START_CALL, line_number)]
            raised_at, (outcome_kind, outcome_value) = make_a_stop_interrupted_at(
                websocket_client_under_test,
                interrupt_points,
                points_expected_to_fire=(
                    [] if line_number in START_CALL_LINES_A_STOP_SKIPS else interrupt_points
                ),
            )
            if raised_at:
                assert outcome_kind == "raised"
                assert isinstance(outcome_value, KeyboardInterrupt)
            del outcome_value  # its traceback holds the caller's frames
            registered_stops = registered_stops_of(websocket_client_under_test)
            if not registered_stops:
                # Its caller was not told it is still sent.
                for pending_call in calls_made:
                    assert pending_call.final_status is None or (
                        _STOP_STILL_SENT_TEXT not in pending_call.final_status[1]
                    )
                assert frames_up_to_a_cancelled_marker(server, websocket_client_under_test) == []
                return
            [stop_call] = registered_stops
            assert wait_until(lambda: len(stop_starts_received(server)) == 1)
            frames_read = frames_up_to_a_cancelled_marker(server, websocket_client_under_test)
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == ["start"]
            assert frames_read[0].call_id == stop_call.call_id
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)

    def test_an_interrupt_right_after_the_stop_was_registered_still_sends_it(
        self, scripted_server
    ):
        """
        The interrupt lands at the statement after the one that registered
        the stop (the queue's `put`; before the fix, the
        encoding of the frame, after which the stop was withdrawn unsent).
        """
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            raised_at, (outcome_kind, _) = make_a_stop_interrupted_at(
                websocket_client_under_test, [(START_CALL, LINE_AFTER_STOP_REGISTERED)]
            )
            assert raised_at == [("_start_call", LINE_AFTER_STOP_REGISTERED)]
            assert outcome_kind == "raised"
            [stop_call] = registered_stops_of(websocket_client_under_test)
            assert stop_call.final_status[0] is grpc.StatusCode.CANCELLED
            assert "it is still sent" in stop_call.final_status[1]
            assert wait_until(lambda: len(stop_starts_received(server)) == 1)
            assert stop_starts_received(server)[0].call_id == stop_call.call_id
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)


class TestStopThatCannotBeSent:
    """Only the end of the connection keeps a stop from going out, and the caller is told."""

    def test_stop_on_a_closed_connection_says_it_was_not_sent(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        websocket_client_under_test.close()
        with pytest.raises(WebSocketRpcError) as call_error:
            send_stop_through(websocket_client_under_test)
        assert call_error.value.code is grpc.StatusCode.UNAVAILABLE
        assert call_error.value.details.endswith("This stop was not sent")
        # A call that is not a stop says nothing of the kind.
        with pytest.raises(WebSocketRpcError) as status_error:
            get_status_through(websocket_client_under_test)
        assert "stop" not in status_error.value.details

    def test_stop_whose_caller_left_and_that_could_not_be_written_is_logged(
        self, scripted_server, monkeypatch, caplog
    ):
        """
        A server that takes nothing: the stop is handed over behind what the
        writer holds and never written. close() gives up on it after the
        flush time (a WARNING), its caller had left (DEADLINE_EXCEEDED,
        "still sent"), so that is logged too, and close() returns.
        """
        monkeypatch.setattr(websocket_client, "STOP_FLUSH_TIMEOUT_SECONDS", 0.3)
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 0.1)
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        filler_streams = stall_the_writer(websocket_client_under_test)
        with pytest.raises(WebSocketRpcError) as call_error:
            send_stop_through(websocket_client_under_test, timeout=0.2)
        assert "it is still sent" in call_error.value.details
        del call_error
        stop_call = newest_pending_call(websocket_client_under_test)
        assert stop_call.start_handed_over
        with caplog.at_level("WARNING", logger=websocket_client.__name__):
            assert outcome_within(
                STEP_TIMEOUT_SECONDS, websocket_client_under_test.close
            )[0] == "returned"
        warnings = [record.getMessage() for record in caplog.records]
        assert any("1 stop(s) were not written" in warning for warning in warnings)
        assert any(
            f"A stop (call {stop_call.call_id})" in warning and "was not sent" in warning
            for warning in warnings
        )
        server.may_read.set()
        time.sleep(0.2)
        assert stop_starts_received(server) == []
        del filler_streams


class TestCloseFlushesTheStops:
    """
    close(), leaving the client's `with` block, the finalizer of a client
    dropped without close() and an unreadable frame from the server first
    let the stops still queued out, and wait for them to be written, up to
    `STOP_FLUSH_TIMEOUT_SECONDS`. Requests that are not stops are not sent.
    """

    def test_stop_still_waiting_for_room_when_the_client_closes_is_sent(
        self, scripted_server, monkeypatch
    ):
        server = scripted_server(reads_and_never_answers)
        room_given = threading.Event()
        websocket_client_under_test = WebSocketClient(server.url)
        try:
            waiting_for_room = hold_the_room_until(
                websocket_client_under_test, monkeypatch, room_given
            )
            stop_call_in_the_background = BackgroundCall(
                lambda: send_stop_through(websocket_client_under_test)
            )
            assert waiting_for_room.wait(STEP_TIMEOUT_SECONDS)
            closing = BackgroundCall(websocket_client_under_test.close)
            outcome_kind, call_error = stop_call_in_the_background.result_within(
                STEP_TIMEOUT_SECONDS
            )
            assert closing.result_within(STEP_TIMEOUT_SECONDS)[0] == "returned"
        finally:
            room_given.set()
        # Handed over at the close: the room wait that held it ended, and the
        # closing rule (room under the writer's cap) found room at once.
        assert waiting_for_room.waits_in_progress == []
        assert outcome_kind == "raised"
        assert call_error.code is grpc.StatusCode.UNAVAILABLE
        assert "This stop was not sent" not in call_error.details
        assert wait_until(lambda: len(stop_starts_received(server)) == 1)

    def test_stop_that_timed_out_while_queued_is_sent_when_the_with_block_ends(
        self, scripted_server, monkeypatch
    ):
        """A stop told DEADLINE_EXCEEDED "still sent", then the `with` block ends."""
        server = scripted_server(reads_and_never_answers)
        room_given = threading.Event()
        try:
            with WebSocketClient(server.url) as websocket_client_under_test:
                hold_the_room_until(websocket_client_under_test, monkeypatch, room_given)
                with pytest.raises(WebSocketRpcError) as call_error:
                    send_stop_through(websocket_client_under_test, timeout=0.2)
                assert call_error.value.code is grpc.StatusCode.DEADLINE_EXCEEDED
                assert "it is still sent" in call_error.value.details
                assert stop_starts_received(server) == []
        finally:
            room_given.set()
        # The server read it before the close frame: it reads until then.
        assert wait_until(lambda: len(stop_starts_received(server)) == 1)
        assert stop_starts_received(server)[0].start.timeout_ms == 200

    def test_stop_handed_over_behind_a_backlog_is_written_before_the_close(
        self, scripted_server
    ):
        """
        The server reads again 3 s after close() began, later than the 2 s
        closing handshake: the stop the writer held is still written, then
        the connection is closed.
        """
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        filler_streams = stall_the_writer(websocket_client_under_test)
        stop_stream = start_stop_stream(websocket_client_under_test)
        stop_call = stop_stream._pending_call
        assert start_is_in_the_writer_queue(stop_call)
        closing = BackgroundCall(websocket_client_under_test.close)
        time.sleep(3.0)
        assert closing.is_running()
        server.may_read.set()
        assert closing.result_within(STEP_TIMEOUT_SECONDS)[0] == "returned"
        assert wait_until(lambda: len(stop_starts_received(server)) == 1)
        assert stop_starts_received(server)[0].call_id == stop_call.call_id
        del filler_streams, stop_stream

    def test_queued_start_that_is_not_a_stop_is_not_sent_and_fails_at_once(
        self, scripted_server, monkeypatch
    ):
        monkeypatch.setattr(websocket_client, "STOP_FLUSH_TIMEOUT_SECONDS", 30.0)
        server = scripted_server(reads_and_never_answers)
        room_given = threading.Event()
        websocket_client_under_test = WebSocketClient(server.url)
        try:
            waiting_for_room = hold_the_room_until(
                websocket_client_under_test, monkeypatch, room_given
            )
            status_call = BackgroundCall(lambda: get_status_through(websocket_client_under_test))
            assert waiting_for_room.wait(STEP_TIMEOUT_SECONDS)
            close_started = time.monotonic()
            closing = BackgroundCall(websocket_client_under_test.close)
            outcome_kind, call_error = status_call.result_within(PROMPT_SECONDS)
            assert closing.result_within(STEP_TIMEOUT_SECONDS)[0] == "returned"
            close_seconds = time.monotonic() - close_started
        finally:
            room_given.set()
        assert outcome_kind == "raised"
        assert call_error.code is grpc.StatusCode.UNAVAILABLE
        assert call_error.details == (
            "The client closed the WebSocket connection before the request was sent. "
            "Nothing was sent"
        )
        # No stop was unwritten, so none of the 30 s flush time was spent.
        assert close_seconds < PROMPT_SECONDS
        time.sleep(0.2)
        assert server.kinds_received() == []

    def test_stop_made_after_close_began_is_not_sent(self, scripted_server, monkeypatch):
        monkeypatch.setattr(websocket_client, "STOP_FLUSH_TIMEOUT_SECONDS", 1.0)
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        filler_streams = stall_the_writer(websocket_client_under_test)
        first_stop_stream = start_stop_stream(websocket_client_under_test)
        closing = BackgroundCall(websocket_client_under_test.close)
        # close() waits for the first stop to be written, which it is not.
        assert wait_until(lambda: websocket_client_under_test._closing)
        with pytest.raises(WebSocketRpcError) as call_error:
            send_stop_through(websocket_client_under_test)
        assert call_error.value.code is grpc.StatusCode.UNAVAILABLE
        assert call_error.value.details == (
            "The client is closing the WebSocket connection. This stop was not sent"
        )
        assert closing.result_within(STEP_TIMEOUT_SECONDS)[0] == "returned"
        server.may_read.set()
        del filler_streams, first_stop_stream

    def test_close_after_the_server_closed_the_connection_is_prompt(self, scripted_server):
        def closes_at_once(scripted_server, websocket):
            websocket.close()

        server = scripted_server(closes_at_once)
        websocket_client_under_test = WebSocketClient(server.url)
        assert wait_until(lambda: websocket_client_under_test._connection_closed)
        close_started = time.monotonic()
        websocket_client_under_test.close()
        assert time.monotonic() - close_started < PROMPT_SECONDS

    def test_close_with_no_stop_unwritten_spends_none_of_the_flush_time(
        self, scripted_server, monkeypatch
    ):
        """A writer full of requests that are not stops: close() takes what it took before."""
        monkeypatch.setattr(websocket_client, "STOP_FLUSH_TIMEOUT_SECONDS", 30.0)
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        filler_streams = stall_the_writer(websocket_client_under_test)
        close_started = time.monotonic()
        websocket_client_under_test.close()
        assert time.monotonic() - close_started < websocket_client.CLOSE_TIMEOUT_SECONDS + 1.0
        server.may_read.set()
        del filler_streams

    def test_stop_queued_behind_the_item_of_a_dropped_client_is_sent(
        self, scripted_server, monkeypatch
    ):
        """
        The sender holds the client while it waits for room for one stop;
        a second one waits behind it. Dropped without close(), the client
        is collected once the sender lets go, and the second stop, which the
        sender then finds with no client, is sent before the connection is
        closed.
        """
        connection_closed_for_the_server = threading.Event()

        def reads_and_reports_the_close(scripted_server, websocket):
            try:
                reads_and_never_answers(scripted_server, websocket)
            except ConnectionClosed:
                connection_closed_for_the_server.set()
                raise

        server = scripted_server(reads_and_reports_the_close)
        room_given = threading.Event()
        dropped_client = WebSocketClient(server.url)
        waiting_for_room = hold_the_room_until(dropped_client, monkeypatch, room_given)
        try:
            for _ in range(2):
                try:
                    send_stop_through(dropped_client, timeout=0.1)
                except WebSocketRpcError:
                    pass
            assert waiting_for_room.waits_in_progress == [None]
            dropped_client_reference = weakref.ref(dropped_client)
            del dropped_client
            gc.collect()
            # The sender, waiting for room for the first stop, holds it.
            assert dropped_client_reference() is not None
        finally:
            room_given.set()
        assert wait_until(lambda: (gc.collect(), dropped_client_reference() is None)[1])
        assert connection_closed_for_the_server.wait(STEP_TIMEOUT_SECONDS)
        assert len(stop_starts_received(server)) == 2
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)

    @pytest.mark.parametrize("unreadable_frame", ["a text frame", b"\xff\xff\xff"])
    def test_stop_queued_when_the_server_sends_an_unreadable_frame_is_sent(
        self, scripted_server, monkeypatch, unreadable_frame
    ):
        server = scripted_server(reads_and_never_answers)
        room_given = threading.Event()
        try:
            with WebSocketClient(server.url) as websocket_client_under_test:
                hold_the_room_until(websocket_client_under_test, monkeypatch, room_given)
                with pytest.raises(WebSocketRpcError):
                    send_stop_through(websocket_client_under_test, timeout=0.1)
                stop_call = newest_pending_call(websocket_client_under_test)
                server.connection.send(unreadable_frame)
                assert wait_until(lambda: websocket_client_under_test._connection_closed)
                assert stop_call.start_handed_over
        finally:
            room_given.set()
        assert wait_until(lambda: len(stop_starts_received(server)) == 1)

    @needs_monitoring
    @pytest.mark.parametrize(
        "line_number",
        [line for line in statement_lines_of(KEEP_STOP) if line != KEEP_STOP_RETURN_LINE],
    )
    def test_a_second_interrupt_in_the_recovery_leaves_the_stop_to_the_flush(
        self, scripted_server, line_number
    ):
        """
        Interrupted right after it was registered and again at any statement
        of the recovery: a registered stop is sent by close() at the latest.
        """
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            raised_at, (outcome_kind, outcome_value) = make_a_stop_interrupted_at(
                websocket_client_under_test,
                [(START_CALL, LINE_AFTER_STOP_REGISTERED), (KEEP_STOP, line_number)],
            )
            assert outcome_kind == "raised"
            # The second interrupt left the recovery of the first.
            assert str(outcome_value) == f"injected at _keep_stop_whose_caller_left:{line_number}"
            assert isinstance(outcome_value.__context__, KeyboardInterrupt)
            del outcome_value
            registered_stops = registered_stops_of(websocket_client_under_test)
        assert len(registered_stops) == 1
        assert wait_until(lambda: len(stop_starts_received(server)) == 1)
        assert stop_starts_received(server)[0].call_id == registered_stops[0].call_id


class PutRaisesTwice:
    """
    Stands in for a client's `_starts_to_send`: `put` raises KeyboardInterrupt
    (before it puts) on its first two calls (or `raise_count`), then
    forwards. The sender and the finalizer hold the real queue, so only the
    client's own puts go through this. Exact where a line tracer is not: a
    tracer that raises is removed for its thread, so a second injection
    through it never fires.
    """

    def __init__(self, real_queue, raise_count=2):
        self.real_queue = real_queue
        self.raise_count = raise_count
        self.raised = []

    def put(self, queued_item):
        if len(self.raised) < self.raise_count:
            self.raised.append(queued_item)
            raise KeyboardInterrupt(f"put #{len(self.raised)}")
        self.real_queue.put(queued_item)

    def __getattr__(self, attribute_name):
        return getattr(self.real_queue, attribute_name)


def make_a_stop_registered_in_no_queue(websocket_client_under_test):
    """
    A stop whose `put` in `_start_call` is interrupted, and whose recovery's
    `put` is interrupted again: it is registered with its frame and in no
    queue. Made in a caller thread of its own; the interrupts (whose
    tracebacks hold frames that refer to the client) are let go here.
    Returns the stop's `_PendingCall`.
    """
    put_raises_twice = PutRaisesTwice(websocket_client_under_test._starts_to_send)
    websocket_client_under_test._starts_to_send = put_raises_twice
    outcome = []

    def make_the_stop():
        try:
            send_stop_through(websocket_client_under_test)
        except BaseException as error:
            outcome.append(error)

    caller = threading.Thread(target=make_the_stop, name="test-stop-caller", daemon=True)
    caller.start()
    caller.join(STEP_TIMEOUT_SECONDS)
    assert not caller.is_alive()
    [raised] = outcome
    assert len(put_raises_twice.raised) == 2
    assert isinstance(raised, KeyboardInterrupt) and str(raised) == "put #2"
    assert isinstance(raised.__context__, KeyboardInterrupt)
    assert str(raised.__context__) == "put #1"
    del raised, outcome
    [stop_call] = registered_stops_of(websocket_client_under_test)
    assert stop_call.encoded_start_frame is not None
    assert not stop_call.start_queued
    assert not stop_call.start_handed_over
    return stop_call


def make_stops_registered_in_no_queue(websocket_client_under_test, stop_count):
    """
    `stop_count` stops, each left registered with its frame and in no queue
    by two interrupts (see `make_a_stop_registered_in_no_queue`), made with
    a timeout of 0 in a caller thread of their own. Returns their calls.
    """
    real_queue = websocket_client_under_test._starts_to_send
    put_raises = PutRaisesTwice(real_queue, raise_count=2 * stop_count)
    websocket_client_under_test._starts_to_send = put_raises
    interrupts = []

    def make_the_stops():
        for _ in range(stop_count):
            try:
                send_stop_through(websocket_client_under_test, timeout=0)
            except KeyboardInterrupt:
                interrupts.append(None)  # the interrupt itself is let go

    caller = threading.Thread(target=make_the_stops, name="test-stop-caller", daemon=True)
    caller.start()
    caller.join(STEP_TIMEOUT_SECONDS)
    assert not caller.is_alive()
    websocket_client_under_test._starts_to_send = real_queue
    assert len(interrupts) == stop_count
    stop_calls = registered_stops_of(websocket_client_under_test)
    assert len(stop_calls) == stop_count
    assert not any(stop_call.start_queued for stop_call in stop_calls)
    return stop_calls


class TestAStopRegisteredInNoQueue:
    """
    Two interrupts, one at `_start_call`'s `put` and one at the recovery's,
    leave a stop registered with its frame and in no queue. close() and the
    finalizer of a client dropped without close() both send it.
    """

    def test_close_sends_it(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        stop_call = make_a_stop_registered_in_no_queue(websocket_client_under_test)
        websocket_client_under_test.close()
        assert wait_until(lambda: len(stop_starts_received(server)) == 1)
        time.sleep(0.2)
        assert [frame.call_id for frame in stop_starts_received(server)] == [stop_call.call_id]

    def test_a_dropped_client_sends_it(self, scripted_server):
        connection_closed_for_the_server = threading.Event()

        def reads_and_reports_the_close(scripted_server, websocket):
            try:
                reads_and_never_answers(scripted_server, websocket)
            except ConnectionClosed:
                connection_closed_for_the_server.set()
                raise

        server = scripted_server(reads_and_reports_the_close)
        dropped_client = WebSocketClient(server.url)
        stop_call = make_a_stop_registered_in_no_queue(dropped_client)
        dropped_client_reference = weakref.ref(dropped_client)
        del dropped_client
        # The registry handed to the sender does not keep the client alive.
        assert wait_until(lambda: (gc.collect(), dropped_client_reference() is None)[1])
        assert connection_closed_for_the_server.wait(STEP_TIMEOUT_SECONDS)
        assert [frame.call_id for frame in stop_starts_received(server)] == [stop_call.call_id]
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)


def stop_handed_over_behind_a_backlog(websocket_client_under_test):
    """
    On a server that reads nothing until told (`reads_nothing_until_told`,
    max_queue=1): a stop stream whose start is in the writer's queue behind
    the filler requests. Returns (filler streams, stop stream), both to be
    kept (a dropped stream is cancelled).
    """
    filler_streams = stall_the_writer(websocket_client_under_test)
    stop_stream = start_stop_stream(websocket_client_under_test)
    assert start_is_in_the_writer_queue(stop_stream._pending_call)
    return filler_streams, stop_stream


# Longer than the closing handshake (2 s), shorter than the flush (5 s).
SECONDS_PAST_THE_HANDSHAKE = 3.0


class TestOverlappingClose:
    """
    The flush is shared: every closer, the reader included, waits for the
    same flush up to the deadline the first one fixed before it begins the
    closing handshake, which would otherwise cut the stops off.
    """

    def test_second_close_waits_for_the_first_ones_flush(self, scripted_server, monkeypatch):
        server = scripted_server(reads_and_never_answers)
        room_given = threading.Event()
        websocket_client_under_test = WebSocketClient(server.url)
        try:
            waiting_for_room = hold_the_room_until(
                websocket_client_under_test, monkeypatch, room_given
            )
            stop_call_in_the_background = BackgroundCall(
                lambda: send_stop_through(websocket_client_under_test)
            )
            assert waiting_for_room.wait(STEP_TIMEOUT_SECONDS)
            first_close = BackgroundCall(websocket_client_under_test.close)
            assert wait_until(lambda: websocket_client_under_test._closing)
            second_close = BackgroundCall(websocket_client_under_test.close)
            close_bound = (
                websocket_client.STOP_FLUSH_TIMEOUT_SECONDS
                + websocket_client.CLOSE_TIMEOUT_SECONDS + PROMPT_SECONDS
            )
            assert second_close.result_within(close_bound)[0] == "returned"
            assert first_close.result_within(close_bound)[0] == "returned"
            outcome_kind, call_error = stop_call_in_the_background.result_within(
                STEP_TIMEOUT_SECONDS
            )
        finally:
            room_given.set()
        assert outcome_kind == "raised"
        assert "This stop was not sent" not in call_error.details
        assert wait_until(lambda: len(stop_starts_received(server)) == 1)
        time.sleep(0.2)
        assert len(stop_starts_received(server)) == 1

    def test_unreadable_frame_during_a_user_close_does_not_cut_its_flush(
        self, scripted_server
    ):
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        filler_streams, stop_stream = stop_handed_over_behind_a_backlog(
            websocket_client_under_test
        )
        stop_call = stop_stream._pending_call
        closing = BackgroundCall(websocket_client_under_test.close)
        assert wait_until(lambda: websocket_client_under_test._closing)
        server.connection.send("a text frame")
        time.sleep(SECONDS_PAST_THE_HANDSHAKE)
        server.may_read.set()
        assert closing.result_within(STEP_TIMEOUT_SECONDS)[0] == "returned"
        assert wait_until(lambda: len(stop_starts_received(server)) == 1)
        assert stop_starts_received(server)[0].call_id == stop_call.call_id
        assert "This stop was not sent" not in stop_call.final_status[1]
        del filler_streams, stop_stream

    def test_user_close_during_the_readers_flush_waits_for_it(self, scripted_server):
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        filler_streams, stop_stream = stop_handed_over_behind_a_backlog(
            websocket_client_under_test
        )
        stop_call = stop_stream._pending_call
        server.connection.send("a text frame")
        # The reader began the flush.
        assert wait_until(lambda: websocket_client_under_test._closing)
        closing = BackgroundCall(websocket_client_under_test.close)
        time.sleep(SECONDS_PAST_THE_HANDSHAKE)
        server.may_read.set()
        assert closing.result_within(STEP_TIMEOUT_SECONDS)[0] == "returned"
        assert wait_until(lambda: len(stop_starts_received(server)) == 1)
        assert stop_starts_received(server)[0].call_id == stop_call.call_id
        assert "This stop was not sent" not in stop_call.final_status[1]
        del filler_streams, stop_stream

    def test_flush_warning_is_logged_once_with_two_closers(
        self, scripted_server, monkeypatch, caplog
    ):
        monkeypatch.setattr(websocket_client, "STOP_FLUSH_TIMEOUT_SECONDS", 0.5)
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        filler_streams, stop_stream = stop_handed_over_behind_a_backlog(
            websocket_client_under_test
        )
        with caplog.at_level("WARNING", logger=websocket_client.__name__):
            closes = [BackgroundCall(websocket_client_under_test.close) for _ in range(2)]
            for close_call in closes:
                assert close_call.result_within(STEP_TIMEOUT_SECONDS)[0] == "returned"
        flush_warnings = [
            record.getMessage() for record in caplog.records
            if "stop(s) were not written" in record.getMessage()
        ]
        # Handed over, so not called dropped: the writer may still write it
        # during the closing handshake.
        assert flush_warnings == [
            "1 stop(s) were not written to the connection within 0.5 s of close(): "
            "0 not handed to the connection's writer, which are not sent, 0 being handed to "
            "it and 1 waiting in the writer, both of which may still be written while the "
            "connection closes"
        ]
        assert "This stop was not sent" in stop_stream._pending_call.final_status[1]
        server.may_read.set()
        del filler_streams, stop_stream


CLOSE = websocket_client.WebSocketClient.close
FLUSH = websocket_client.WebSocketClient._flush_queued_stops
ABORT_CLOSE = websocket_client.WebSocketClient._abort_close
# close()'s call of the flush: the first statement of its `try`.
CLOSE_FLUSH_CALL_LINE = first_line_containing(CLOSE, "self._flush_queued_stops()")


def _close_branches_that_do_not_run(node):
    """
    The branches of close() and the flush that a close with a stop unwritten
    and a closing handshake slower than CLOSE_TIMEOUT_SECONDS does not run.
    """
    import ast

    if isinstance(node, ast.ExceptHandler):
        return node.body  # nothing was interrupted
    if isinstance(node, ast.If) and ast.unparse(node.test) in (
        "self._lock._is_owned()",  # called from a thread that holds the lock
        "self._connection_closed or self._writer.is_stopped",
        "threading.current_thread() is self._sender_thread",
    ):
        return node.body
    return None


def _except_handler_body(node):
    import ast

    return node.body if isinstance(node, ast.ExceptHandler) else None


def _close_try_body(node):
    import ast

    return node.body if isinstance(node, ast.Try) else None


# One interrupt: at every statement of close() and of the flush.
SINGLE_CLOSE_INTERRUPTS = [
    [(function, line)]
    for function in (CLOSE, FLUSH)
    for line in statement_lines_of(function)
]
CLOSE_LINES_NOT_RUN = (
    statement_lines_under(CLOSE, _close_branches_that_do_not_run)
    | statement_lines_under(FLUSH, _close_branches_that_do_not_run)
)
# Where an interrupt is followed by close()'s abort: anywhere in its `try`,
# the flush included.
LINES_FOLLOWED_BY_THE_ABORT = statement_lines_under(CLOSE, _close_try_body) | set(
    statement_lines_of(FLUSH)
)
# Two interrupts: one in the flush, then one at every statement of close()'s
# handler and of the abort (the only way those run).
DOUBLE_CLOSE_INTERRUPTS = [
    [(CLOSE, CLOSE_FLUSH_CALL_LINE), (function, line)]
    for function, lines in (
        (CLOSE, sorted(statement_lines_under(CLOSE, _except_handler_body))),
        (ABORT_CLOSE, statement_lines_of(ABORT_CLOSE)),
    )
    for line in lines
]


def interrupt_ids(interrupt_points):
    return "+".join(f"{function.__name__}:{line}" for function, line in interrupt_points)


class TestInterruptedClose:
    """
    An interrupt anywhere in close() is the caller's way out: the socket is
    shut down, the client's threads end, a stop left unwritten is reported
    as not sent (never dropped silently), a second close() returns at once,
    and the finalizer stays armed until a close() has finished.
    """

    def _close_interrupted_at(self, scripted_server, monkeypatch, interrupt_points,
                              points_expected_to_fire):
        monkeypatch.setattr(websocket_client, "STOP_FLUSH_TIMEOUT_SECONDS", 0.3)
        # Shorter than the closing handshake (2 s, which waits behind the
        # backlog), so that close() also runs its shutdown fallback.
        monkeypatch.setattr(websocket_client, "CLOSE_TIMEOUT_SECONDS", 0.5)
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        filler_streams, stop_stream = stop_handed_over_behind_a_backlog(
            websocket_client_under_test
        )
        stop_call = stop_stream._pending_call
        close_when_dropped = websocket_client_under_test._close_when_dropped
        outcome = []

        def close_the_client():
            try:
                websocket_client_under_test.close()
                outcome.append("returned")
            except KeyboardInterrupt:
                outcome.append("interrupted")

        with keyboard_interrupts_at(interrupt_points, "test-closer") as raised_at:
            closer = threading.Thread(target=close_the_client, name="test-closer", daemon=True)
            closer.start()
            closer.join(STEP_TIMEOUT_SECONDS)
        assert not closer.is_alive()
        assert raised_at == [
            (function.__name__, line) for function, line in points_expected_to_fire
        ]
        close_was_interrupted = bool(raised_at)
        assert outcome == ["interrupted" if close_was_interrupted else "returned"]
        # The finalizer stays armed until a close() has finished.
        assert close_when_dropped.alive is close_was_interrupted
        if not close_was_interrupted or (
            len(raised_at) == 1 and raised_at[0][1] in LINES_FOLLOWED_BY_THE_ABORT
        ):
            # Nothing is left running, without a second close().
            assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS + 1.0)
        assert outcome_within(PROMPT_SECONDS, websocket_client_under_test.close)[0] == "returned"
        assert not close_when_dropped.alive
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS + 1.0)
        server.may_read.set()
        # Nothing silent: the stop was received, or its caller was told.
        assert wait_until(
            lambda: stop_starts_received(server)
            or "This stop was not sent" in stop_call.final_status[1]
        )
        del filler_streams, stop_stream

    @pytest.mark.parametrize("interrupt_points", SINGLE_CLOSE_INTERRUPTS, ids=interrupt_ids)
    def test_an_interrupt_at_any_statement_of_close(
        self, scripted_server, monkeypatch, interrupt_points
    ):
        [(_, line)] = interrupt_points
        self._close_interrupted_at(
            scripted_server, monkeypatch, interrupt_points,
            [] if line in CLOSE_LINES_NOT_RUN else interrupt_points,
        )

    @needs_monitoring
    @pytest.mark.parametrize("interrupt_points", DOUBLE_CLOSE_INTERRUPTS, ids=interrupt_ids)
    def test_a_second_interrupt_in_the_abort(
        self, scripted_server, monkeypatch, interrupt_points
    ):
        self._close_interrupted_at(
            scripted_server, monkeypatch, interrupt_points, interrupt_points
        )

    def test_interrupt_between_closing_and_the_marker_does_not_strand_the_client(
        self, scripted_server, monkeypatch
    ):
        """At the writer wake: `_closing` is set and the marker queued, nothing waited for yet."""
        wake_line = first_line_containing(FLUSH, "self._writer.wake_room_waiters()")
        self._close_interrupted_at(
            scripted_server, monkeypatch, [(FLUSH, wake_line)], [(FLUSH, wake_line)]
        )


# Stops made while the server reads nothing, more than fit in the writer's
# room as the tests below cut it down.
STOP_BACKLOG_COUNT = 40
# What the tests below leave of `UNWAITED_WRITE_BUFFER_BYTES`: far less than
# the stop backlog takes, enough for a few cancels and the close frame.
SMALL_UNWAITED_RESERVE_BYTES = 512


def encoded_stop_frame_bytes(call_id=1, timeout_ms=0):
    return len(websocket_pb2.ClientFrame(
        call_id=call_id,
        start=websocket_pb2.CallStart(
            method=SEND_COMMAND_METHOD,
            request=estop_command().SerializeToString(),
            timeout_ms=timeout_ms,
        ),
    ).SerializeToString())


def cut_the_writers_room_to_ten_stops(websocket_client_under_test, monkeypatch):
    """
    With the writer stalled: shrink its cap to what is waiting, plus a small
    reserve for unwaited writes, plus room for about ten stops, so that a
    flush of `STOP_BACKLOG_COUNT` stops handed over without pacing fails it.
    """
    writer = websocket_client_under_test._writer
    monkeypatch.setattr(
        websocket_client, "UNWAITED_WRITE_BUFFER_BYTES", SMALL_UNWAITED_RESERVE_BYTES
    )
    monkeypatch.setattr(
        writer,
        "_max_pending_bytes",
        writer.pending_bytes + SMALL_UNWAITED_RESERVE_BYTES
        + 10 * encoded_stop_frame_bytes(call_id=2**32 - 1),
    )
    return writer


def record_the_writes(writer):
    """
    From now on, record each `sendall` the writer gets as (byte count, the
    write ticket of the calling thread or None). Returns the list.
    """
    writes = []
    real_sendall = writer.sendall

    def recording_sendall(data):
        writes.append((len(data), getattr(writer._ticket_of_thread, "ticket", None)))
        return real_sendall(data)

    writer.sendall = recording_sendall
    return writes


def receives_and_discards(scripted_server, websocket):
    while True:
        websocket.recv()


class TestClientFrameBytes:
    """`_client_frame_bytes` is the size `websockets` writes for a client frame."""

    @pytest.mark.parametrize(
        ("payload_length", "frame_bytes"),
        [(0, 6), (125, 131), (126, 134), (65535, 65543), (65536, 65550)],
    )
    def test_frame_size_is_what_websockets_writes(
        self, scripted_server, payload_length, frame_bytes
    ):
        server = scripted_server(receives_and_discards)
        with WebSocketClient(server.url) as websocket_client_under_test:
            writes = record_the_writes(websocket_client_under_test._writer)
            websocket_client_under_test._websocket.send(b"x" * payload_length)
            assert [written_bytes for written_bytes, _ in writes] == [frame_bytes]
        assert websocket_client._client_frame_bytes(payload_length) == frame_bytes


class TestFlushNeverFailsTheWriter:
    """
    A stop flushed at close() (or by a client dropped without close()) waits
    for room under the writer's cap less `UNWAITED_WRITE_BUFFER_BYTES`, until
    the flush deadline: the flush never overflows the writer, which would
    drop every stop handed over before.
    """

    def test_flush_of_a_stop_backlog_never_fails_the_writer(
        self, scripted_server, monkeypatch, caplog
    ):
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        filler_streams = stall_the_writer(websocket_client_under_test)
        # Before close(): no stop is handed over while anything waits.
        monkeypatch.setattr(websocket_client, "SEND_BUFFER_BYTES", 0)
        writer = cut_the_writers_room_to_ten_stops(websocket_client_under_test, monkeypatch)
        calls_made = record_the_calls_made(monkeypatch)
        for _ in range(STOP_BACKLOG_COUNT):
            with pytest.raises(WebSocketRpcError):
                send_stop_through(websocket_client_under_test, timeout=0)
        assert len(calls_made) == STOP_BACKLOG_COUNT
        assert not any(stop_call.start_handed_over for stop_call in calls_made)
        with caplog.at_level("WARNING", logger=websocket_client.__name__):
            closing = BackgroundCall(websocket_client_under_test.close)
            time.sleep(1.0)
            server.may_read.set()
            assert closing.result_within(STEP_TIMEOUT_SECONDS)[0] == "returned"
        assert not writer.stalled
        assert wait_until(lambda: len(stop_starts_received(server)) == STOP_BACKLOG_COUNT)
        assert [frame.call_id for frame in stop_starts_received(server)] == [
            stop_call.call_id for stop_call in calls_made
        ]
        assert not [record for record in caplog.records if "stop" in record.getMessage()]
        del filler_streams

    def test_stops_left_at_the_flush_deadline_are_reported_not_sent(
        self, scripted_server, monkeypatch, caplog
    ):
        monkeypatch.setattr(websocket_client, "STOP_FLUSH_TIMEOUT_SECONDS", 1.0)
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        filler_streams = stall_the_writer(websocket_client_under_test)
        monkeypatch.setattr(websocket_client, "SEND_BUFFER_BYTES", 0)
        writer = cut_the_writers_room_to_ten_stops(websocket_client_under_test, monkeypatch)
        calls_made = record_the_calls_made(monkeypatch)
        for _ in range(STOP_BACKLOG_COUNT):
            with pytest.raises(WebSocketRpcError):
                send_stop_through(websocket_client_under_test, timeout=0)
        with caplog.at_level("WARNING", logger=websocket_client.__name__):
            websocket_client_under_test.close()
        # The flush filled the room it had and never failed the writer.
        assert not writer.stalled
        handed_over_count = sum(stop_call.start_handed_over for stop_call in calls_made)
        assert 0 < handed_over_count < STOP_BACKLOG_COUNT
        warnings = [record.getMessage() for record in caplog.records]
        [flush_warning] = [
            warning for warning in warnings if "stop(s) were not written" in warning
        ]
        counts = re.fullmatch(
            f"{STOP_BACKLOG_COUNT} stop\\(s\\) were not written to the connection within 1.0 s "
            f"of close\\(\\): {STOP_BACKLOG_COUNT - handed_over_count} not handed to the "
            "connection's writer, which are not sent, (\\d+) being handed to it and (\\d+) "
            "waiting in the writer, both of which may still be written while the "
            "connection closes",
            flush_warning,
        )
        assert counts is not None, flush_warning
        # A stop handed over just before the deadline may still be on its way
        # into the writer when the WARNING counts.
        assert int(counts[1]) + int(counts[2]) == handed_over_count
        not_sent_warnings = [
            warning for warning in warnings
            if "whose caller had stopped waiting for its answer was not sent" in warning
        ]
        assert len(not_sent_warnings) == STOP_BACKLOG_COUNT
        for stop_call in calls_made:
            assert stop_call.final_status[0] is grpc.StatusCode.DEADLINE_EXCEEDED
        server.may_read.set()
        del filler_streams

    def test_largest_stop_frame_fits_the_closing_room(self, scripted_server):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url, max_message_bytes=4096) as websocket_client_under_test:
            writer = websocket_client_under_test._writer
            assert writer.max_pending_bytes == (
                websocket_client.SEND_BUFFER_BYTES + 4096
                + websocket_client.UNWAITED_WRITE_BUFFER_BYTES
            )
            # A frame is never larger than max_message_bytes, so even the
            # largest one fits once the queue holds no more than the room a
            # start needs before close().
            assert websocket_client._room_limit_for_a_flushed_stop(writer, 4096) == (
                websocket_client.SEND_BUFFER_BYTES
            )

    @pytest.mark.parametrize(
        "deadline_passes", ["before the room wait", "after the room was reserved"]
    )
    def test_nothing_is_handed_over_once_the_flush_deadline_has_passed(
        self, scripted_server, monkeypatch, caplog, deadline_passes
    ):
        """
        With room in the writer all along, a stop the sender gets to only
        after the deadline (a wait of 0 s would still find room), or whose
        room it reserved just before it, is not handed over: it stays
        registered, the WARNING counts it as not handed over, and its
        reservation is given back.
        """
        monkeypatch.setattr(websocket_client, "STOP_FLUSH_TIMEOUT_SECONDS", 0.5)
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        writer = websocket_client_under_test._writer
        [stop_call] = make_stops_registered_in_no_queue(websocket_client_under_test, 1)
        real_wait_for_room_for_stop = websocket_client_under_test._wait_for_room_for_stop
        real_hand_over = websocket_client_under_test._hand_over_stop_when_there_is_room
        room_results = []
        reserved_after_the_hand_over = []
        sender_is_done = threading.Event()

        def until_the_flush_deadline_has_passed():
            while time.monotonic() <= websocket_client_under_test._flush_deadline:
                time.sleep(0.01)

        def wait_for_room_with_the_deadline_passing(*call_arguments):
            if deadline_passes == "before the room wait":
                until_the_flush_deadline_has_passed()
            room_reserved = real_wait_for_room_for_stop(*call_arguments)
            room_results.append(room_reserved)
            if deadline_passes == "after the room was reserved":
                until_the_flush_deadline_has_passed()
            return room_reserved

        def hand_over_and_report(*call_arguments):
            try:
                real_hand_over(*call_arguments)
                reserved_after_the_hand_over.append(writer._reserved_bytes)
            finally:
                sender_is_done.set()

        real_close_websocket = websocket_client_under_test._close_websocket

        def close_once_the_sender_is_done():
            # The closing handshake would stop the writer under the sender.
            sender_is_done.wait(STEP_TIMEOUT_SECONDS)
            real_close_websocket()

        websocket_client_under_test._wait_for_room_for_stop = (
            wait_for_room_with_the_deadline_passing
        )
        websocket_client_under_test._hand_over_stop_when_there_is_room = hand_over_and_report
        websocket_client_under_test._close_websocket = close_once_the_sender_is_done
        with caplog.at_level("WARNING", logger=websocket_client.__name__):
            websocket_client_under_test.close()
        assert room_results == (
            [False] if deadline_passes == "before the room wait" else [True]
        )
        assert reserved_after_the_hand_over == [0]
        assert not stop_call.start_handed_over
        assert (
            "1 stop(s) were not written to the connection within 0.5 s of close(): "
            "1 not handed to the connection's writer, which are not sent, 0 being handed to "
            "it and 0 waiting in the writer, both of which may still be written while the "
            "connection closes"
        ) in [record.getMessage() for record in caplog.records]
        assert "This stop was not sent" in stop_call.final_status[1]
        time.sleep(0.2)
        assert stop_starts_received(server) == []
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)

    def test_a_stop_still_being_handed_over_is_not_counted_in_the_writer(
        self, scripted_server, monkeypatch, caplog
    ):
        """
        At the flush deadline the sender has marked the stop handed over but
        waits for the WebSocket library's send lock, so its frame is not in
        the writer yet. The WARNING counts it as being handed over (it may
        still be written), not as waiting in the writer and not as not sent.
        """
        monkeypatch.setattr(websocket_client, "STOP_FLUSH_TIMEOUT_SECONDS", 0.5)
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        [stop_call] = make_stops_registered_in_no_queue(websocket_client_under_test, 1)
        protocol_mutex = websocket_client_under_test._websocket.protocol_mutex

        def flush_warnings():
            return [
                record.getMessage() for record in caplog.records
                if "stop(s) were not written" in record.getMessage()
            ]

        with caplog.at_level("WARNING", logger=websocket_client.__name__):
            assert protocol_mutex.acquire(timeout=STEP_TIMEOUT_SECONDS)
            try:
                closing = BackgroundCall(websocket_client_under_test.close)
                assert wait_until(flush_warnings)
                assert stop_call.start_handed_over
                assert not start_is_in_the_writer_queue(stop_call)
            finally:
                protocol_mutex.release()
            assert closing.result_within(STEP_TIMEOUT_SECONDS)[0] == "returned"
        assert flush_warnings() == [
            "1 stop(s) were not written to the connection within 0.5 s of close(): "
            "0 not handed to the connection's writer, which are not sent, 1 being handed to "
            "it and 0 waiting in the writer, both of which may still be written while the "
            "connection closes"
        ]
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)

    def test_writes_made_while_a_stop_is_handed_over_cannot_make_it_cross_the_cap(
        self, scripted_server, monkeypatch
    ):
        """
        Between the stop's look for room and its hand-over, another thread
        writes cancels until the writer itself refuses one: the writer's own
        decision, not the test's arithmetic, says where the cap is. The
        stop's room was reserved in the same lock hold as the look and every
        other write counts it, so the stop still fits and the writer,
        holding it and every stop before it, never fails. The peer reads
        nothing until the writer has taken the stop, so nothing drains in
        between.
        """
        server = scripted_server(reads_nothing_until_told, max_queue=1)
        websocket_client_under_test = WebSocketClient(server.url)
        filler_streams = stall_the_writer(websocket_client_under_test)
        writer = cut_the_writers_room_to_ten_stops(websocket_client_under_test, monkeypatch)
        stop_calls = make_stops_registered_in_no_queue(websocket_client_under_test, 3)
        real_hand_over_if_wanted = websocket_client_under_test._hand_over_if_wanted
        # A whole masked frame, as `websockets` would write it, so that the
        # server can read it later.
        cancel_wire_frame = Frame(
            Opcode.BINARY,
            websocket_pb2.ClientFrame(
                call_id=websocket_client.MAX_CALL_ID, cancel=websocket_pb2.CallCancel()
            ).SerializeToString(),
        ).serialize(mask=True)
        cancels_sent = []
        refusals = []

        def write_cancels_until_the_writer_refuses_one():
            # The refusal would stop the writer (`_fail`); recorded instead,
            # so the test goes on with the writer as it was.
            writer._fail = refusals.append
            try:
                while True:
                    try:
                        writer.sendall(cancel_wire_frame)
                    except BrokenPipeError:
                        return
                    cancels_sent.append(None)
            finally:
                del writer._fail

        def hand_over_after_the_cancels(*call_arguments):
            if not cancels_sent:
                cancelling = threading.Thread(
                    target=write_cancels_until_the_writer_refuses_one,
                    name="test-canceller",
                    daemon=True,
                )
                cancelling.start()
                cancelling.join(STEP_TIMEOUT_SECONDS)
                assert not cancelling.is_alive()
                assert cancels_sent
                assert len(refusals) == 1
            return real_hand_over_if_wanted(*call_arguments)

        websocket_client_under_test._hand_over_if_wanted = hand_over_after_the_cancels
        closing = BackgroundCall(websocket_client_under_test.close)
        assert wait_until(
            lambda: start_is_in_the_writer_queue(stop_calls[0]) or writer.is_stopped
        )
        assert not writer.is_stopped
        assert start_is_in_the_writer_queue(stop_calls[0])
        # Nothing went past the cap unnoticed either: the cancels left the
        # stop's room, and the stop used no more than that.
        assert writer.pending_bytes <= writer.max_pending_bytes
        server.may_read.set()
        assert closing.result_within(STEP_TIMEOUT_SECONDS)[0] == "returned"
        assert not writer.stalled
        assert wait_until(lambda: len(stop_starts_received(server)) == len(stop_calls))
        assert [frame.call_id for frame in stop_starts_received(server)] == [
            stop_call.call_id for stop_call in stop_calls
        ]
        del filler_streams

    def test_a_reservation_leaves_exactly_the_room_the_stop_does_not_use(
        self, scripted_server, monkeypatch
    ):
        """
        A stop reserves its frame's exact size. With the cap cut, while the
        stop's room is reserved, to that size plus one cancel, the cancel
        still fits (a reservation even a byte larger would make it cross the
        cap and stop the writer), and so does the stop: it fills the cap to
        the byte.
        """
        server = scripted_server(reads_and_never_answers)
        websocket_client_under_test = WebSocketClient(server.url)
        writer = websocket_client_under_test._writer
        real_hand_over_if_wanted = websocket_client_under_test._hand_over_if_wanted
        cancel_frame = websocket_pb2.ClientFrame(
            call_id=websocket_client.MAX_CALL_ID, cancel=websocket_pb2.CallCancel()
        ).SerializeToString()
        stop_wire_frames = []
        room_reserved = threading.Event()
        may_hand_over = threading.Event()

        def hand_over_once_told(pending_call, *call_arguments):
            if pending_call.is_stop and not stop_wire_frames:
                # The frame as `websockets` will write it, measured apart
                # from the client's own reckoning.
                stop_wire_frames.append(
                    Frame(Opcode.BINARY, pending_call.encoded_start_frame).serialize(mask=True)
                )
                room_reserved.set()
                assert may_hand_over.wait(STEP_TIMEOUT_SECONDS)
            return real_hand_over_if_wanted(pending_call, *call_arguments)

        websocket_client_under_test._hand_over_if_wanted = hand_over_once_told
        writes = record_the_writes(writer)
        stop_caller = BackgroundCall(
            lambda: send_stop_through(websocket_client_under_test, timeout=STEP_TIMEOUT_SECONDS)
        )
        try:
            assert room_reserved.wait(STEP_TIMEOUT_SECONDS)
            stop_wire_bytes = len(stop_wire_frames[0])
            assert writer._reserved_bytes == stop_wire_bytes
            assert wait_until(lambda: writer.pending_bytes == 0)
            cancel_wire_bytes = len(Frame(Opcode.BINARY, cancel_frame).serialize(mask=True))
            monkeypatch.setattr(writer, "_max_pending_bytes", stop_wire_bytes + cancel_wire_bytes)
            websocket_client_under_test._websocket.send(cancel_frame)
            assert not writer.is_stopped
            may_hand_over.set()
            assert wait_until(lambda: len(stop_starts_received(server)) == 1)
            assert not writer.is_stopped
            stop_writes = [
                written_bytes for written_bytes, write_ticket in writes
                if write_ticket is not None and write_ticket.queued_entry_count
            ]
            assert stop_writes == [stop_wire_bytes]
            assert writer._reserved_bytes == 0
        finally:
            may_hand_over.set()
            websocket_client_under_test.close()
        stop_caller.result_within(STEP_TIMEOUT_SECONDS)

    def test_dropped_client_stops_are_paced(self, scripted_server, monkeypatch, caplog):
        connection_closed_for_the_server = threading.Event()

        def reads_when_told_and_reports_the_close(scripted_server, websocket):
            try:
                reads_nothing_until_told(scripted_server, websocket)
            except ConnectionClosed:
                connection_closed_for_the_server.set()
                raise

        server = scripted_server(reads_when_told_and_reports_the_close, max_queue=1)
        dropped_client = WebSocketClient(server.url)
        filler_streams = stall_the_writer(dropped_client)
        writer = cut_the_writers_room_to_ten_stops(dropped_client, monkeypatch)
        stop_call_ids = [
            stop_call.call_id
            for stop_call in make_stops_registered_in_no_queue(dropped_client, STOP_BACKLOG_COUNT)
        ]
        dropped_client_reference = weakref.ref(dropped_client)
        with caplog.at_level("WARNING", logger=websocket_client.__name__):
            del dropped_client, filler_streams
            assert wait_until(lambda: (gc.collect(), dropped_client_reference() is None)[1])
            time.sleep(1.0)
            server.may_read.set()
            assert wait_until(
                lambda: len(stop_starts_received(server)) == STOP_BACKLOG_COUNT
            )
            assert connection_closed_for_the_server.wait(STEP_TIMEOUT_SECONDS)
        assert not writer.stalled
        assert sorted(frame.call_id for frame in stop_starts_received(server)) == sorted(
            stop_call_ids
        )
        assert not [
            record for record in caplog.records if "could not be sent" in record.getMessage()
        ]
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)


@contextlib.contextmanager
def close_on_sigusr1(websocket_client_under_test):
    """While the block runs, SIGUSR1 calls the client's close() in the handler."""
    previous_handler = signal.signal(
        signal.SIGUSR1, lambda signal_number, frame: websocket_client_under_test.close()
    )
    try:
        yield
    finally:
        signal.signal(signal.SIGUSR1, previous_handler)


def sigusr1_to_this_thread():
    """
    SIGUSR1 to the calling thread (the main thread, the only one whose
    handlers Python runs), so that the handler runs before its next statement.
    """
    signal.pthread_kill(threading.get_ident(), signal.SIGUSR1)


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="no SIGUSR1 on this platform")
class TestCloseFromASignalHandler:
    """
    close() called by a signal handler that interrupted the client's own
    code holding the client's lock raises RuntimeError and changes nothing:
    raised from the handler, it unwinds the interrupted code like any
    interrupt, and the `with` block's close() then works. (Waiting there
    would hang: the threads close() waits for need that lock.)
    """

    def test_close_from_a_handler_inside_the_client_raises_and_the_with_exit_flushes(
        self, scripted_server
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_queue = websocket_client_under_test._starts_to_send

            class PutThatSignalsOnce:
                signalled = False

                def put(self, queued_item):
                    if not PutThatSignalsOnce.signalled and queued_item is not None:
                        # Inside `_start_call`'s lock hold, after the stop
                        # was registered: the handler runs before the put.
                        PutThatSignalsOnce.signalled = True
                        sigusr1_to_this_thread()
                    real_queue.put(queued_item)

                def __getattr__(self, attribute_name):
                    return getattr(real_queue, attribute_name)

            websocket_client_under_test._starts_to_send = PutThatSignalsOnce()
            with close_on_sigusr1(websocket_client_under_test):
                with pytest.raises(RuntimeError, match="interrupted the client"):
                    send_stop_through(websocket_client_under_test)
            assert PutThatSignalsOnce.signalled
            assert not websocket_client_under_test._closing
            # The lock was let go when the RuntimeError left `_start_call`.
            assert not websocket_client_under_test._lock._is_owned()
            [stop_call] = registered_stops_of(websocket_client_under_test)
        # The `with` block's close() sent the stop.
        assert wait_until(lambda: len(stop_starts_received(server)) == 1)
        time.sleep(0.2)
        assert [frame.call_id for frame in stop_starts_received(server)] == [stop_call.call_id]
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)

    def test_close_from_a_handler_before_the_stop_exists_sends_nothing(
        self, scripted_server
    ):
        """In `_encoded_start_frame`, which for a stop runs before it is registered."""
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_encoded_start_frame = websocket_client_under_test._encoded_start_frame

            def encoded_start_frame_that_signals(*call_arguments):
                sigusr1_to_this_thread()
                return real_encoded_start_frame(*call_arguments)

            websocket_client_under_test._encoded_start_frame = encoded_start_frame_that_signals
            with close_on_sigusr1(websocket_client_under_test):
                with pytest.raises(RuntimeError, match="interrupted the client"):
                    send_stop_through(websocket_client_under_test)
            assert registered_stops_of(websocket_client_under_test) == []
        time.sleep(0.2)
        assert stop_starts_received(server) == []
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)

    def test_lock_is_reentrant_only_for_the_guard(self, scripted_server):
        """The private method the guard uses exists on the lock's type."""
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            assert not websocket_client_under_test._lock._is_owned()
            with websocket_client_under_test._lock:
                assert websocket_client_under_test._lock._is_owned()
                with pytest.raises(RuntimeError, match="interrupted the client"):
                    websocket_client_under_test.close()
            assert not websocket_client_under_test._closing


@contextlib.contextmanager
def run_on_sigusr1(action):
    """While the block runs, SIGUSR1 runs `action` in the handler."""
    previous_handler = signal.signal(signal.SIGUSR1, lambda signal_number, frame: action())
    try:
        yield
    finally:
        signal.signal(signal.SIGUSR1, previous_handler)


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="no SIGUSR1 on this platform")
class TestACallFromASignalHandler:
    """
    A call made by a signal handler that interrupted the client's own code
    holding the client's lock raises RuntimeError before it makes or changes
    anything. Made, it would wait for the sender, which needs that lock to
    hand its start over: a stop sent from the handler would go out only
    after the handler returned, or never.
    """

    @pytest.mark.parametrize("handler_call", ["stop", "stream"])
    def test_a_call_from_a_handler_inside_the_client_raises_and_makes_nothing(
        self, scripted_server, handler_call
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_queue = websocket_client_under_test._starts_to_send

            class PutThatSignalsOnce:
                signalled = False

                def put(self, queued_item):
                    if not PutThatSignalsOnce.signalled and queued_item is not None:
                        # Inside `_start_call`'s lock hold, after the stop
                        # was registered: the handler runs before the put.
                        PutThatSignalsOnce.signalled = True
                        sigusr1_to_this_thread()
                    real_queue.put(queued_item)

                def __getattr__(self, attribute_name):
                    return getattr(real_queue, attribute_name)

            def call_from_the_handler():
                if handler_call == "stop":
                    send_stop_through(websocket_client_under_test, timeout=1.0)
                else:
                    start_status_stream(websocket_client_under_test)

            websocket_client_under_test._starts_to_send = PutThatSignalsOnce()
            with run_on_sigusr1(call_from_the_handler):
                with pytest.raises(RuntimeError, match="interrupted the client"):
                    send_stop_through(websocket_client_under_test)
            assert PutThatSignalsOnce.signalled
            assert not websocket_client_under_test._lock._is_owned()
            # Only the interrupted stop is registered: the handler's call made
            # nothing.
            [stop_call] = registered_stops_of(websocket_client_under_test)
            assert list(websocket_client_under_test._pending_calls_by_id) == [stop_call.call_id]
        # The `with` block's close() sent the interrupted stop, once, and
        # nothing else went out.
        assert wait_until(lambda: len(stop_starts_received(server)) == 1)
        time.sleep(0.2)
        assert [frame.call_id for frame in server.frames_received] == [stop_call.call_id]
        assert wait_until(client_worker_threads_are_gone, timeout=PROMPT_SECONDS)


def leave_a_stop_by(how, websocket_client_under_test, server, monkeypatch):
    """
    Make a stop and stop waiting for it in the way `how` names, once its
    start has reached the server. Returns the call and what keeps it (a
    stream, which is not dropped here).
    """
    if how == "timeout":
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 0.1)
        with pytest.raises(WebSocketRpcError) as call_error:
            send_stop_through(websocket_client_under_test, timeout=0.1)
        assert call_error.value.code is grpc.StatusCode.DEADLINE_EXCEEDED
        return newest_pending_call(websocket_client_under_test), None
    if how == "interrupt":
        real_next_frame = websocket_client._PendingCall.next_frame

        def interrupted_once_the_stop_arrived(pending_call, local_deadline=None):
            if pending_call.is_stop:
                assert wait_until(lambda: len(stop_starts_received(server)) == 1)
                raise KeyboardInterrupt
            return real_next_frame(pending_call, local_deadline)

        with monkeypatch.context() as patched:
            patched.setattr(
                websocket_client._PendingCall, "next_frame", interrupted_once_the_stop_arrived
            )
            with pytest.raises(KeyboardInterrupt):
                send_stop_through(websocket_client_under_test)
        return newest_pending_call(websocket_client_under_test), None
    stop_stream = start_stop_stream(websocket_client_under_test)
    stop_stream.cancel()
    return stop_stream._pending_call, stop_stream


def answer_the_call(server, call_id, answer):
    if answer == "unavailable":
        send_server_frame(
            server.connection,
            call_id=call_id,
            end=websocket_pb2.CallEnd(
                status_code=grpc.StatusCode.UNAVAILABLE.value[0],
                status_message="LinuxCNC is not connected",
                reason="not-connected",
            ),
        )
        return
    send_server_frame(
        server.connection,
        call_id=call_id,
        message=linuxcnc_pb2.CommandResponse(
            serial=STOP_SERIAL,
            status=linuxcnc_pb2.RCS_ERROR if answer == "rcs_error" else linuxcnc_pb2.RCS_DONE,
            error_message="Command was not accepted" if answer == "rcs_error" else "",
            not_sent=answer == "rcs_error",
        ).SerializeToString(),
    )
    send_server_frame(server.connection, call_id=call_id, end=end_of_call())


def get_status_answered_after(server, websocket_client_under_test):
    """Start a stream, end it from the server and wait until the client has its end."""
    marker_stream = start_status_stream(websocket_client_under_test)
    send_server_frame(
        server.connection, call_id=marker_stream._pending_call.call_id, end=end_of_call()
    )
    return wait_until(lambda: marker_stream._pending_call.is_over)


class TestAnswerOfAStopWhoseCallerLeft:
    """
    A stop whose caller stopped waiting is still sent, and nobody hears its
    answer: one that says it may not have been carried out is logged at
    WARNING, an RCS_DONE is not (nor is `acknowledged`, which the server
    reads only opportunistically for a stop).
    """

    @pytest.mark.parametrize("how", ["timeout", "interrupt", "cancel"])
    @pytest.mark.parametrize(
        "answer, expected_warning",
        [
            ("unavailable", "ended with UNAVAILABLE: LinuxCNC is not connected (reason 'not-connected')"),
            ("rcs_error", "was answered RCS_ERROR (not_sent True): Command was not accepted"),
            ("rcs_done", None),
        ],
    )
    def test_its_answer_is_logged_unless_it_is_done(
        self, scripted_server, monkeypatch, caplog, how, answer, expected_warning
    ):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stop_call, kept_stream = leave_a_stop_by(
                how, websocket_client_under_test, server, monkeypatch
            )
            assert stop_call.is_over
            assert wait_until(lambda: len(stop_starts_received(server)) == 1)
            with caplog.at_level("DEBUG", logger=websocket_client.__name__):
                answer_the_call(server, stop_call.call_id, answer)
                # The reader logs right after it has ended the call.
                assert wait_until(lambda: any(
                    f"A stop (call {stop_call.call_id})" in record.getMessage()
                    for record in caplog.records
                ))
                warnings = [
                    record.getMessage() for record in caplog.records
                    if record.levelname == "WARNING"
                ]
            if expected_warning is None:
                assert warnings == []
                assert any("was answered with status 1" in record.getMessage()
                           for record in caplog.records)
            else:
                assert len(warnings) == 1
                assert warnings[0].startswith(
                    f"A stop (call {stop_call.call_id}) whose caller had stopped waiting"
                )
                assert expected_warning in warnings[0]
            del kept_stream

    def test_a_dropped_stop_stream_is_reported_too(self, scripted_server, caplog):
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stop_stream = start_stop_stream(websocket_client_under_test)
            stop_call = stop_stream._pending_call
            del stop_stream
            gc.collect()
            assert stop_call.reader_gone
            with caplog.at_level("WARNING", logger=websocket_client.__name__):
                answer_the_call(server, stop_call.call_id, "rcs_error")
                assert wait_until(lambda: any(
                    "was answered RCS_ERROR" in record.getMessage() for record in caplog.records
                ))

    def test_an_answer_that_arrived_before_the_caller_left_is_not_reported_missing(
        self, scripted_server, caplog
    ):
        """The `message` comes, the caller cancels, then the `end`: RCS_DONE, no warning."""
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            stop_stream = start_stop_stream(websocket_client_under_test)
            stop_call = stop_stream._pending_call
            assert wait_until(lambda: len(stop_starts_received(server)) == 1)
            send_server_frame(
                server.connection,
                call_id=stop_call.call_id,
                message=linuxcnc_pb2.CommandResponse(
                    serial=STOP_SERIAL, status=linuxcnc_pb2.RCS_DONE
                ).SerializeToString(),
            )
            assert wait_until(lambda: buffered_message_count(stop_call) == 1)
            stop_stream.cancel()
            with caplog.at_level("DEBUG", logger=websocket_client.__name__):
                send_server_frame(server.connection, call_id=stop_call.call_id, end=end_of_call())
                assert wait_until(lambda: any(
                    f"A stop (call {stop_call.call_id})" in record.getMessage()
                    for record in caplog.records
                ))
            assert [record for record in caplog.records if record.levelname == "WARNING"] == []
            assert any("was answered with status 1" in record.getMessage()
                       for record in caplog.records)
            del stop_stream

    def test_a_call_that_is_not_a_stop_left_the_same_way_logs_nothing(
        self, scripted_server, monkeypatch, caplog
    ):
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 0.1)
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            with pytest.raises(WebSocketRpcError):
                get_status_through(websocket_client_under_test, timeout=0.1)
            status_call = newest_pending_call(websocket_client_under_test)
            with caplog.at_level("DEBUG", logger=websocket_client.__name__):
                answer_the_call(server, status_call.call_id, "unavailable")
                # Its end is routed, and logged if it were, before the
                # end of a later call on the same connection.
                assert get_status_answered_after(server, websocket_client_under_test)
            assert [record for record in caplog.records if "stop" in record.getMessage()] == []


MALFORMED_URLS = ["ws://[::1", "ws://host:abc/"]


class TestMalformedUrl:
    """A URL that cannot be parsed is a ValueError from the constructor, before anything is tried."""

    @pytest.mark.parametrize("malformed_url", MALFORMED_URLS)
    def test_constructor_raises_value_error_and_starts_no_thread(
        self, malformed_url, no_threads_left_behind
    ):
        with pytest.raises(ValueError):
            WebSocketClient(malformed_url, open_timeout=PROMPT_SECONDS)
        assert client_thread_names() == []

    @pytest.mark.parametrize("malformed_url", MALFORMED_URLS)
    def test_the_example_says_so_without_a_traceback(self, malformed_url):
        child = subprocess.run(
            [sys.executable, str(WEBSOCKET_STATUS_EXAMPLE), "--url", malformed_url],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert child.returncode == 1
        assert "Traceback" not in child.stderr
        assert f"Not a WebSocket URL: {malformed_url}: " in child.stderr
        assert "Could not connect" not in child.stderr


class TestStopWhoseTimeoutPassesDuringItsHandOver:
    def test_stop_whose_hand_over_does_not_return_by_its_timeout_is_still_sent(
        self, scripted_server, monkeypatch
    ):
        """
        Handing the frame to `websockets` can wait (for a closing handshake).
        At the timeout the caller is told, and the frame still goes out.
        """
        monkeypatch.setattr(websocket_client, "LOCAL_DEADLINE_MARGIN_SECONDS", 60.0)
        server = scripted_server(reads_and_never_answers)
        with WebSocketClient(server.url) as websocket_client_under_test:
            real_send = websocket_client_under_test._websocket.send
            send_may_go_on = threading.Event()

            def send_that_waits_first(encoded_frame):
                if frame_kind(encoded_frame) == "start":
                    send_may_go_on.wait(STEP_TIMEOUT_SECONDS)
                real_send(encoded_frame)

            monkeypatch.setattr(websocket_client_under_test._websocket, "send", send_that_waits_first)
            try:
                outcome_kind, call_error = outcome_within(
                    STEP_TIMEOUT_SECONDS,
                    lambda: send_stop_through(websocket_client_under_test, timeout=0.3),
                )
                stop_call = newest_pending_call(websocket_client_under_test)
            finally:
                send_may_go_on.set()

            assert outcome_kind == "raised"
            assert call_error.code is grpc.StatusCode.DEADLINE_EXCEEDED
            assert "being sent" in call_error.details
            assert "it is still sent" in call_error.details
            assert wait_until(lambda: len(stop_starts_received(server)) == 1)
            assert stop_call.write_ticket.expires_at is None
            frames_read = frames_up_to_a_cancelled_marker(server, websocket_client_under_test)
            assert [client_frame.WhichOneof("kind") for client_frame in frames_read] == ["start"]
            assert_id_taken_until_its_end(server, websocket_client_under_test, stop_call)
