"""
How the server's worker threads are shared, so that a stop finds one.

Every RPC in progress holds a worker thread, and an RPC that finds none free
waits in its executor's queue before its handler runs, where nothing of the
server sees it. A stop that waited there behind streams and blocked calls
would miss its answer bound or the client's deadline before the scheduler
could put it first. So the server has two executors:

* The command pool, for SendCommand alone (CommandPoolRouter sends it
  there). Commands that are not stops are limited by SendCommand itself
  (max_concurrent_commands) to the pool's size less STOP_WORKERS_RESERVED;
  stops are never counted or refused. So the threads of the pool that
  commands may not take are free for stops, whatever the other RPCs do.
* The general pool (max_workers), for every other RPC. The calls that can
  last there (streams, WaitComplete, health watchers) are capped so that
  SHORT_CALL_WORKERS_LEFT threads stay free for the short unary calls:

      health watchers + long-lived calls <= max_workers - SHORT_CALL_WORKERS_LEFT

  Health watchers keep their own limit (health_service). The other long-lived
  calls are limited by an interceptor (LongLivedCallBudget) that refuses one
  beyond its budget with RESOURCE_EXHAUSTED.

What this does not bound. The executor runs calls in the order they arrive,
and the router cannot tell a stop from any other SendCommand: it runs before
the request is read. A command refused over the limit still needs a command
pool thread for the moment its handler takes to refuse it. So a client that
sends SendCommand calls faster than they are refused can fill the command
pool's queue (without --token-file any client can; with it, only one that
holds the token, since auth.TokenInterceptor refuses the others in the
general pool), and a stop sent then
waits behind them before its handler runs. The general pool's unary calls
other than WaitComplete are not counted either. Those that read LinuxCNC's
status (GetStatus, GetMachineConfig, ResolveFile) take the servicer's state
lock, and a read of a status buffer whose semaphore LinuxCNC's task holds
lasts the read timeout, while LinuxCNC's binding holds the interpreter lock:
the whole process, both pools included, stands still for it. Measured on
the simulator with a 10 s read timeout: an E-stop's handler started when
the read ended (9.5 s, the remaining read).

Where an interceptor runs (grpc/_server.py, _find_method_handler): on the
server's serving thread, before the call is given to an executor. It can
only choose the handler, and through the handler's behaviour attribute
experimental_thread_pool, the executor (grpc's
_select_thread_pool_for_behavior). A refusal is a handler too and needs a
worker thread for a moment, so the count is taken inside the handler, when
the call has its worker, and given back when the handler ends or the call
does (gRPC's callback), whichever comes first; a call cancelled while it
waited in the queue never counted.
"""

from __future__ import annotations

import logging
import threading
from concurrent import futures
from typing import NamedTuple

import grpc

from .health_service import MAX_HEALTH_WATCHERS

logger = logging.getLogger(__name__)

# Command pool threads that commands that are not stops may not take (two,
# so that a stop and the call that follows it, or two clients' stops, both
# find one when no flood of calls is queued ahead of them).
STOP_WORKERS_RESERVED = 2
# The command pool's size: half the general pool, and at least this.
MIN_COMMAND_WORKERS = 4
# General pool threads not given to health watchers or long-lived calls.
SHORT_CALL_WORKERS_LEFT = 2
# The command pool's threads are named with this prefix; SendCommand checks
# it (see command_pool_in_effect).
COMMAND_POOL_THREAD_PREFIX = "linuxcnc-command"

COMMAND_METHOD = "/linuxcnc.LinuxCNCService/SendCommand"
# The calls that can last, apart from health Watch (limited by the health
# servicer). SendCommand is limited by the servicer, in its own pool.
LONG_LIVED_METHODS = frozenset((
    "/linuxcnc.LinuxCNCService/StreamStatus",
    "/linuxcnc.LinuxCNCService/StreamErrors",
    "/linuxcnc.LinuxCNCService/WaitComplete",
    "/hal.HalService/StreamStatus",
    "/hal.HalService/WatchValues",
))
# Counted with them, but never refused here: the health servicer answers a
# watcher beyond its own limit with UNIMPLEMENTED, which is what health
# clients understand (they fall back to Check), and that answer must come
# first.
HEALTH_WATCH_METHOD = "/grpc.health.v1.Health/Watch"

LONG_LIVED_CALLS_REFUSED_MESSAGE = (
    "The server's limit of {limit} streams and WaitComplete calls in progress "
    "is reached; try again when one has ended"
)


class WorkerBudget(NamedTuple):
    """How the two pools are sized and shared (see worker_budget)."""

    health_watchers: int
    long_lived_calls: int
    command_workers: int
    commands: int


def worker_budget(max_workers: int) -> WorkerBudget:
    """
    Size the command pool and share out both pools.

    General pool (max_workers threads): health watchers get at most half of
    the threads not left for short calls, never more than
    MAX_HEALTH_WATCHERS; streams and WaitComplete calls get the rest of
    them. Command pool: max_workers // 2 threads, at least
    MIN_COMMAND_WORKERS; commands that are not stops may take all but
    STOP_WORKERS_RESERVED of them. 1 worker gives (0, 0, 4, 2), 10 give
    (4, 4, 5, 3) and 32 give (4, 26, 16, 14).
    """
    usable_general_workers = max(0, max_workers - SHORT_CALL_WORKERS_LEFT)
    health_watchers = min(MAX_HEALTH_WATCHERS, usable_general_workers // 2)
    long_lived_calls = usable_general_workers - health_watchers
    command_workers = max(MIN_COMMAND_WORKERS, max_workers // 2)
    commands = command_workers - STOP_WORKERS_RESERVED
    return WorkerBudget(health_watchers, long_lived_calls, command_workers, commands)


class ShutdownTolerantExecutor(futures.ThreadPoolExecutor):
    """
    A thread pool whose submit() does not raise once it has been shut down.

    gRPC calls submit() on its serving thread, and an exception there
    escapes its event loop. The server keeps both pools until the
    transport has terminated (see server.create_server), so this should
    not happen; should a call still arrive, it is refused: the future
    returned is already cancelled, and the call ends with the transport.
    """

    def submit(self, function, /, *arguments, **keyword_arguments):
        try:
            return super().submit(function, *arguments, **keyword_arguments)
        except RuntimeError as submit_error:
            logger.warning(f"A call arrived after its thread pool was shut down: {submit_error}")
            refused = futures.Future()
            refused.cancel()
            return refused


def new_command_pool(command_workers: int) -> futures.ThreadPoolExecutor:
    """The executor SendCommand runs on (see CommandPoolRouter)."""
    return ShutdownTolerantExecutor(
        max_workers=command_workers, thread_name_prefix=COMMAND_POOL_THREAD_PREFIX
    )


def new_general_pool(max_workers: int) -> futures.ThreadPoolExecutor:
    """The executor every other RPC runs on."""
    return ShutdownTolerantExecutor(max_workers=max_workers)


def running_in_the_command_pool() -> bool:
    """Whether the calling thread is one of a command pool's."""
    return threading.current_thread().name.startswith(COMMAND_POOL_THREAD_PREFIX)


class CommandPoolRouter(grpc.ServerInterceptor):
    """
    Gives SendCommand its own executor. It must be the first interceptor:
    gRPC reads the executor from the handler the pipeline finally returns.
    The behaviour is wrapped in a plain function, which can carry the
    attribute (a bound method cannot).
    """

    def __init__(self, command_pool: futures.ThreadPoolExecutor):
        self._command_pool = command_pool
        self._not_used_reported = False

    def _report_command_pool_not_used(self) -> None:
        # A gRPC that does not read experimental_thread_pool runs SendCommand
        # in the general pool, where streams and other calls can take every
        # thread before a stop. Said once, as an error: nothing else shows it.
        if self._not_used_reported:
            return
        self._not_used_reported = True
        logger.error(
            f"SendCommand ran on thread {threading.current_thread().name!r}, not in the "
            "command pool: this gRPC version does not honour experimental_thread_pool, so "
            "stops share the general worker threads with every other call"
        )

    def intercept_service(self, continuation, handler_call_details):
        handler = continuation(handler_call_details)
        if (
            handler is None
            or handler_call_details.method != COMMAND_METHOD
            or handler.unary_unary is None
        ):
            return handler
        inner_behaviour = handler.unary_unary

        def command_behaviour(request, context):
            if not running_in_the_command_pool():
                self._report_command_pool_not_used()
            return inner_behaviour(request, context)

        command_behaviour.experimental_thread_pool = self._command_pool
        return grpc.unary_unary_rpc_method_handler(
            command_behaviour,
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer,
        )


class _CountedCall:
    """One counted call; gives its count back exactly once."""

    def __init__(self, budget: "LongLivedCallBudget", refusable: bool):
        self._budget = budget
        self._refusable = refusable
        self._given_back = False

    def give_back(self) -> None:
        self._budget._give_back(self)


class LongLivedCallBudget(grpc.ServerInterceptor):
    """
    Refuses a call of LONG_LIVED_METHODS beyond long_lived_call_limit with
    RESOURCE_EXHAUSTED; counts health watchers without refusing them. See
    the module docstring for where it runs and when a call counts.
    """

    def __init__(self, long_lived_call_limit: int):
        if long_lived_call_limit < 0:
            raise ValueError("long_lived_call_limit must not be negative")
        self._long_lived_call_limit = long_lived_call_limit
        self._lock = threading.Lock()
        self._refusable_calls_in_progress = 0
        self._health_watchers_in_progress = 0

    @property
    def long_lived_call_limit(self) -> int:
        return self._long_lived_call_limit

    def calls_in_progress(self) -> tuple[int, int]:
        """(calls of LONG_LIVED_METHODS, health watchers) in progress."""
        with self._lock:
            return self._refusable_calls_in_progress, self._health_watchers_in_progress

    def _take(self, refusable: bool) -> _CountedCall | None:
        with self._lock:
            if refusable:
                if self._refusable_calls_in_progress >= self._long_lived_call_limit:
                    return None
                self._refusable_calls_in_progress += 1
            else:
                self._health_watchers_in_progress += 1
            return _CountedCall(self, refusable)

    def _give_back(self, counted_call: _CountedCall) -> None:
        with self._lock:
            if counted_call._given_back:
                return
            counted_call._given_back = True
            if counted_call._refusable:
                self._refusable_calls_in_progress -= 1
            else:
                self._health_watchers_in_progress -= 1

    def _enter(self, context: grpc.ServicerContext, refusable: bool) -> _CountedCall:
        """Count the call, or abort it with RESOURCE_EXHAUSTED (abort raises)."""
        counted_call = self._take(refusable)
        if counted_call is None:
            context.abort(
                grpc.StatusCode.RESOURCE_EXHAUSTED,
                LONG_LIVED_CALLS_REFUSED_MESSAGE.format(limit=self._long_lived_call_limit),
            )
        # Given back when the call ends for any reason, also if the handler
        # never returns from a wait gRPC is about to end.
        if not context.add_callback(counted_call.give_back):
            counted_call.give_back()
        return counted_call

    def intercept_service(self, continuation, handler_call_details):
        handler = continuation(handler_call_details)
        method = handler_call_details.method
        if handler is None or (
            method not in LONG_LIVED_METHODS and method != HEALTH_WATCH_METHOD
        ):
            return handler
        refusable = method in LONG_LIVED_METHODS
        if handler.unary_unary is not None:
            return self._counted_unary_unary(handler, refusable)
        if handler.unary_stream is not None:
            return self._counted_unary_stream(handler, refusable)
        return handler

    def _counted_unary_unary(self, handler, refusable: bool):
        inner_behaviour = handler.unary_unary

        def counted_behaviour(request, context):
            counted_call = self._enter(context, refusable)
            try:
                return inner_behaviour(request, context)
            finally:
                counted_call.give_back()

        return grpc.unary_unary_rpc_method_handler(
            counted_behaviour,
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer,
        )

    def _counted_unary_stream(self, handler, refusable: bool):
        inner_behaviour = handler.unary_stream

        def counted_behaviour(request, context):
            # A generator: the body runs when gRPC asks for the first
            # response, on the call's worker thread.
            counted_call = self._enter(context, refusable)
            try:
                yield from inner_behaviour(request, context)
            finally:
                counted_call.give_back()

        return grpc.unary_stream_rpc_method_handler(
            counted_behaviour,
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer,
        )
