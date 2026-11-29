"""
The share-out of worker threads, the interceptor that caps long-lived calls
and the one that gives SendCommand its own executor (call_budget), on a real
gRPC server with stand-in handlers.
"""

import threading
import time
from concurrent import futures

import grpc
import pytest

from linuxcnc_grpc.call_budget import (
    COMMAND_POOL_THREAD_PREFIX,
    HEALTH_WATCH_METHOD,
    MIN_COMMAND_WORKERS,
    SHORT_CALL_WORKERS_LEFT,
    STOP_WORKERS_RESERVED,
    CommandPoolRouter,
    LongLivedCallBudget,
    new_command_pool,
    worker_budget,
)

THREAD_WAIT_TIMEOUT = 20.0  # seconds


@pytest.mark.parametrize(
    "max_workers, expected_budget",
    [(1, (0, 0, 4, 2)), (2, (0, 0, 4, 2)), (3, (0, 1, 4, 2)), (4, (1, 1, 4, 2)),
     (10, (4, 4, 5, 3)), (32, (4, 26, 16, 14))],
)
def test_the_budget_for_each_worker_count(max_workers, expected_budget):
    assert tuple(worker_budget(max_workers)) == expected_budget


@pytest.mark.parametrize("max_workers", range(1, 65))
def test_the_budget_leaves_threads_in_both_pools(max_workers):
    budget = worker_budget(max_workers)
    assert budget.health_watchers + budget.long_lived_calls <= max(
        0, max_workers - SHORT_CALL_WORKERS_LEFT
    )
    assert budget.command_workers >= MIN_COMMAND_WORKERS
    assert budget.commands == budget.command_workers - STOP_WORKERS_RESERVED
    assert min(budget) >= 0


class StreamsUntilReleased:
    """Stand-in handlers: a stream that sends one message and then waits."""

    def __init__(self):
        self.release = threading.Event()
        self.ended = []

    def stream(self, request, context):
        yield b"first"
        self.release.wait(THREAD_WAIT_TIMEOUT)
        self.ended.append(1)

    def unary(self, request, context):
        return b"done"


def identity(message):
    return message


@pytest.fixture
def budget_server():
    """A server with one long-lived call allowed, its handlers and a channel."""
    handlers = StreamsUntilReleased()
    budget = LongLivedCallBudget(long_lived_call_limit=1)
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=8), interceptors=[budget])

    def stream_handler():
        return grpc.unary_stream_rpc_method_handler(
            handlers.stream, request_deserializer=identity, response_serializer=identity
        )

    server.add_generic_rpc_handlers((
        grpc.method_handlers_generic_handler("linuxcnc.LinuxCNCService", {
            "StreamStatus": stream_handler(),
            "ListFiles": grpc.unary_unary_rpc_method_handler(
                handlers.unary, request_deserializer=identity, response_serializer=identity
            ),
        }),
        grpc.method_handlers_generic_handler("grpc.health.v1.Health", {
            "Watch": stream_handler(),
        }),
    ))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    yield budget, handlers, channel
    handlers.release.set()
    channel.close()
    server.stop(0).wait(THREAD_WAIT_TIMEOUT)


def open_stream(channel, method):
    call = channel.unary_stream(method, request_serializer=identity,
                                response_deserializer=identity)(b"")
    return call, next(call)


def wait_for(condition):
    give_up_at = time.monotonic() + THREAD_WAIT_TIMEOUT
    while not condition():
        if time.monotonic() >= give_up_at:
            return False
        time.sleep(0.01)
    return True


class TestLongLivedCallBudget:
    def test_a_call_beyond_the_budget_is_refused(self, budget_server):
        budget, _, channel = budget_server
        first, _ = open_stream(channel, "/linuxcnc.LinuxCNCService/StreamStatus")

        with pytest.raises(grpc.RpcError) as refused:
            open_stream(channel, "/linuxcnc.LinuxCNCService/StreamStatus")

        assert refused.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
        assert "limit of 1" in refused.value.details()
        assert budget.calls_in_progress() == (1, 0)
        first.cancel()

    def test_a_cancelled_call_gives_its_place_back(self, budget_server):
        budget, _, channel = budget_server
        first, _ = open_stream(channel, "/linuxcnc.LinuxCNCService/StreamStatus")

        first.cancel()
        assert wait_for(lambda: budget.calls_in_progress() == (0, 0))
        second, message = open_stream(channel, "/linuxcnc.LinuxCNCService/StreamStatus")

        assert message == b"first"
        second.cancel()

    def test_a_call_that_ends_gives_its_place_back(self, budget_server):
        budget, handlers, channel = budget_server
        first, _ = open_stream(channel, "/linuxcnc.LinuxCNCService/StreamStatus")
        handlers.release.set()

        assert list(first) == []
        assert wait_for(lambda: budget.calls_in_progress() == (0, 0))

    def test_health_watchers_are_counted_and_never_refused(self, budget_server):
        """The health servicer's own limit answers first (UNIMPLEMENTED)."""
        budget, _, channel = budget_server
        stream, _ = open_stream(channel, "/linuxcnc.LinuxCNCService/StreamStatus")
        watchers = [open_stream(channel, HEALTH_WATCH_METHOD)[0] for _ in range(3)]

        assert budget.calls_in_progress() == (1, 3)
        for call in [stream] + watchers:
            call.cancel()

    def test_other_calls_are_not_counted(self, budget_server):
        budget, _, channel = budget_server
        stream, _ = open_stream(channel, "/linuxcnc.LinuxCNCService/StreamStatus")

        answer = channel.unary_unary(
            "/linuxcnc.LinuxCNCService/ListFiles",
            request_serializer=identity, response_deserializer=identity,
        )(b"", timeout=5)

        assert answer == b"done"
        assert budget.calls_in_progress() == (1, 0)
        stream.cancel()


class TestCommandPoolRouter:
    """SendCommand runs in the command pool; everything else in the general one."""

    @pytest.fixture
    def routed_server(self):
        threads_by_method = {}

        def recording_handler(method_name):
            def behaviour(request, context):
                threads_by_method[method_name] = threading.current_thread().name
                return b"done"

            return grpc.unary_unary_rpc_method_handler(
                behaviour, request_deserializer=identity, response_serializer=identity
            )

        command_pool = new_command_pool(MIN_COMMAND_WORKERS)
        server = grpc.server(
            futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="general"),
            interceptors=[CommandPoolRouter(command_pool), LongLivedCallBudget(1)],
        )
        server.add_generic_rpc_handlers((
            grpc.method_handlers_generic_handler("linuxcnc.LinuxCNCService", {
                "SendCommand": recording_handler("SendCommand"),
                "GetStatus": recording_handler("GetStatus"),
            }),
        ))
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        yield channel, threads_by_method
        channel.close()
        server.stop(0).wait(THREAD_WAIT_TIMEOUT)
        command_pool.shutdown(wait=False)

    def test_send_command_runs_in_the_command_pool(self, routed_server):
        channel, threads_by_method = routed_server
        for method_name in ("SendCommand", "GetStatus"):
            channel.unary_unary(
                f"/linuxcnc.LinuxCNCService/{method_name}",
                request_serializer=identity, response_deserializer=identity,
            )(b"", timeout=THREAD_WAIT_TIMEOUT)

        assert threads_by_method["SendCommand"].startswith(COMMAND_POOL_THREAD_PREFIX)
        assert threads_by_method["GetStatus"].startswith("general")

    def test_a_handler_outside_the_pool_is_reported_once(self, caplog):
        router = CommandPoolRouter(new_command_pool(MIN_COMMAND_WORKERS))
        handler = grpc.unary_unary_rpc_method_handler(lambda request, context: b"done")

        class Details:
            method = "/linuxcnc.LinuxCNCService/SendCommand"

        routed = router.intercept_service(lambda details: handler, Details())
        routed.unary_unary(b"", None)
        routed.unary_unary(b"", None)

        reports = [record for record in caplog.records if "not in the command pool" in record.message]
        assert len(reports) == 1
