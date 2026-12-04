"""
The command helper process, the two servicer locks, and the two
CommandResponse fields that describe what became of a command.

The helper processes started here are the real script
(command_helper_process.py). Their ``linuxcnc`` module is the stand-in in
tests/helper_stand_in, steered through the ``helper_stand_in`` fixture, so
no LinuxCNC is needed. Ordering between threads and processes is fixed with
events and FIFOs, never with sleeps.
"""

import importlib
import os
import pathlib
import select
import signal
import sys
import threading
import time
from concurrent import futures
from unittest.mock import MagicMock, patch

import grpc
import pytest

from linuxcnc_grpc import command_helper
from linuxcnc_grpc.command_helper import (
    COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE,
    LINUXCNC_NOT_SUPPORTED_MESSAGE,
    CommandHelperLost,
    CommandHelperNotRunning,
    CommandNotHandedOver,
    HelperCommandChannel,
    LinuxCNCNotSupported,
)
from linuxcnc_pb import linuxcnc_pb2, linuxcnc_pb2_grpc

# Longest a test waits for another thread. Only reached when something is
# broken; a passing test never waits this long.
THREAD_WAIT_TIMEOUT = 20.0  # seconds
# The serial the stand-in LinuxCNC gives the first message it takes.
FIRST_STAND_IN_SERIAL = 101
HELPER_THAT_DOES_NOT_READ = (
    pathlib.Path(__file__).parent / "helper_stand_in" / "helper_that_does_not_read.py"
)
HELPER_WITH_UNEXPECTED_FRAMES = (
    pathlib.Path(__file__).parent / "helper_stand_in" / "helper_with_unexpected_frames.py"
)


class StandInLinuxCNCError(Exception):
    """What the channel raises here for a linuxcnc.error in the helper."""


def wait_for(condition, timeout=THREAD_WAIT_TIMEOUT) -> bool:
    """Look at condition() every 10 ms until it is true or timeout passes."""
    give_up_at = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= give_up_at:
            return False
        time.sleep(0.01)
    return True


def process_exists(process_id: int) -> bool:
    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def worker_threads():
    """A thread pool for the calls a test makes while another call is blocked."""
    pool = futures.ThreadPoolExecutor(max_workers=8)
    yield pool
    pool.shutdown(wait=False, cancel_futures=True)


@pytest.fixture
def make_channel():
    """Build helper channels and end their processes afterwards."""
    channels = []

    def _make_channel(start: bool = True) -> HelperCommandChannel:
        channel = HelperCommandChannel(linuxcnc_error_type=StandInLinuxCNCError)
        channels.append(channel)
        if start:
            channel.start()
        return channel

    yield _make_channel
    for channel in channels:
        channel.close()


def removed_linuxcnc_segment(description):
    """What the segment check reports for a removed segment with a certain key."""
    from linuxcnc_grpc.linuxcnc_instance import RemovedSegment

    return RemovedSegment(description, key_is_certain=True)


# =============================================================================
# The channel and the helper process
# =============================================================================


class TestHelperChannel:
    def test_forwards_a_call_and_reports_the_serial(self, make_channel, helper_stand_in):
        channel = make_channel()
        assert channel.serial == 0
        assert process_exists(channel.process_id)

        channel.begin_command()
        channel.mode(3)
        channel.jog(1, False, 0, 2.5)

        assert helper_stand_in.calls() == [("mode", [3]), ("jog", [1, False, 0, 2.5])]
        assert channel.serial == FIRST_STAND_IN_SERIAL + 1
        assert channel.requests_handed_over == 2

    def test_helper_runs_in_a_session_of_its_own(self, make_channel):
        channel = make_channel()
        assert os.getsid(channel.process_id) == channel.process_id
        assert os.getsid(channel.process_id) != os.getsid(0)

    def test_linuxcnc_error_in_the_helper_is_raised_as_the_given_type(
        self, make_channel, helper_stand_in
    ):
        helper_stand_in.set_behaviour("mdi", "raise_linuxcnc_error")
        channel = make_channel()
        channel.begin_command()

        with pytest.raises(StandInLinuxCNCError, match="mdi failed in LinuxCNC"):
            channel.mdi("G0 X1")
        # The helper is still there and still usable.
        channel.mode(1)
        assert helper_stand_in.calls()[-1] == ("mode", [1])
        assert len(set(helper_stand_in.process_ids())) == 1

    def test_other_exception_keeps_its_type_and_text(self, make_channel, helper_stand_in):
        helper_stand_in.set_behaviour("jog", "raise_value_error")
        channel = make_channel()
        channel.begin_command()

        with pytest.raises(ValueError, match="jog: bad argument"):
            channel.jog(1, False, 0)

    def test_serial_stays_when_linuxcnc_does_not_take_the_write(
        self, make_channel, helper_stand_in
    ):
        channel = make_channel()
        channel.begin_command()
        channel.mode(3)
        helper_stand_in.set_behaviour("feedrate", "write_fails")

        channel.feedrate(0.5)

        assert channel.serial == FIRST_STAND_IN_SERIAL

    def test_output_on_descriptor_1_does_not_break_the_protocol(
        self, make_channel, helper_stand_in, capfd
    ):
        helper_stand_in.set_behaviour("mode", "print_to_stdout")
        channel = make_channel()
        channel.begin_command()

        channel.mode(3)
        channel.mode(1)

        assert channel.serial == FIRST_STAND_IN_SERIAL + 1
        # The helper's descriptor 1 is its standard error, which it shares
        # with this process.
        assert "noise from a C library" in capfd.readouterr().err

    def test_start_fails_when_the_helper_cannot_reach_linuxcnc(
        self, make_channel, helper_stand_in
    ):
        helper_stand_in.set_behaviour("stat.poll", "raise_linuxcnc_error")
        channel = make_channel(start=False)

        with pytest.raises(CommandNotHandedOver, match="could not connect to LinuxCNC"):
            channel.start()
        assert channel.process_id is None

    def test_start_fails_when_the_helper_program_is_missing(self, make_channel, tmp_path):
        with patch.object(command_helper, "HELPER_SCRIPT_PATH", str(tmp_path / "missing.py")):
            channel = make_channel(start=False)
        with pytest.raises(CommandNotHandedOver, match="did not start"):
            channel.start()

    def test_helper_ignores_sigterm(self, make_channel, helper_stand_in):
        channel = make_channel()
        helper_process_id = channel.process_id

        os.kill(helper_process_id, signal.SIGTERM)
        channel.begin_command()
        channel.mode(3)
        channel.mode(1)

        assert helper_stand_in.process_ids() == [helper_process_id, helper_process_id]

    def test_unfinished_request_line_is_not_acted_on(self, make_channel, helper_stand_in):
        channel = make_channel()
        helper_popen = channel._process._popen

        os.write(helper_popen.stdin.fileno(), b'{"id": 1, "method": "mode", "args": [3]}')
        helper_popen.stdin.close()

        assert helper_popen.wait(timeout=THREAD_WAIT_TIMEOUT) == 0
        assert helper_stand_in.calls() == []

    def test_helper_that_died_while_idle_is_replaced_before_the_next_command(
        self, make_channel, helper_stand_in
    ):
        channel = make_channel()
        channel.begin_command()
        channel.mode(3)
        first_process_id = channel.process_id
        os.kill(first_process_id, signal.SIGKILL)
        channel._process._popen.wait(timeout=THREAD_WAIT_TIMEOUT)

        # A command that is not a stop starts no helper itself (it would
        # hold the turn meanwhile); the servicer restarts it before the turn.
        with pytest.raises(CommandHelperNotRunning):
            channel.begin_command()
        channel.restart_if_lost()
        channel.begin_command()
        # A new helper's own command.serial starts at 0; the channel's
        # serial is still the last message LinuxCNC took.
        assert channel.serial == FIRST_STAND_IN_SERIAL
        channel.mode(1)

        assert channel.process_id != first_process_id
        assert channel.helper_was_lost is False
        assert channel.serial == FIRST_STAND_IN_SERIAL + 1
        assert helper_stand_in.calls() == [("mode", [3]), ("mode", [1])]

    @pytest.mark.parametrize("how_it_dies", ["exits by itself", "is killed"])
    def test_helper_lost_during_a_call_may_have_sent_the_command(
        self, make_channel, helper_stand_in, worker_threads, how_it_dies
    ):
        helper_stand_in.set_behaviour("mode", "block")
        channel = make_channel()
        lost_process_id = channel.process_id
        channel.begin_command()

        call = worker_threads.submit(channel.mode, 3)
        assert helper_stand_in.wait_until_entered() == "mode"
        if how_it_dies == "is killed":
            os.kill(lost_process_id, signal.SIGKILL)
        else:
            helper_stand_in.release("exit")

        with pytest.raises(CommandHelperLost) as lost:
            call.result(timeout=THREAD_WAIT_TIMEOUT)
        assert str(lost.value) == COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE
        assert "may have been sent" in str(lost.value)
        assert "not sent" not in str(lost.value)
        assert channel.helper_was_lost is True
        assert channel.process_id is None
        assert not process_exists(lost_process_id)

        helper_stand_in.set_behaviour("mode", "")
        channel.restart_if_lost()
        assert channel.process_id not in (None, lost_process_id)
        channel.begin_command()
        channel.mode(1)
        assert helper_stand_in.calls()[-1] == ("mode", [1])

    def test_request_a_helper_does_not_read_is_given_up_and_not_sent(
        self, monkeypatch, tmp_path
    ):
        """
        A request larger than the pipe buffer, to a helper that has stopped
        reading, would block the write for ever. It gives up at the
        deadline; the newline never got through, so nothing was sent.
        """
        monkeypatch.setattr(command_helper, "HELPER_WRITE_TIMEOUT", 0.3)
        channel = HelperCommandChannel(
            linuxcnc_error_type=StandInLinuxCNCError,
            helper_argv=[sys.executable, str(HELPER_THAT_DOES_NOT_READ)],
        )
        try:
            channel.start()
            stuck_process_id = channel.process_id
            channel.begin_command()

            with pytest.raises(CommandNotHandedOver, match="could not be handed"):
                channel.text_msg("x" * (4 * 1024 * 1024))

            assert channel.helper_was_lost is False
            assert channel.process_id is None
            assert not process_exists(stuck_process_id)
        finally:
            channel.close()

    def test_write_deadline_holds_while_the_helper_takes_a_little_at_a_time(
        self, make_channel, helper_stand_in
    ):
        """
        Steady partial progress must not run past the deadline. Simulated
        time: each look at the clock is one second later, each write takes
        one byte.
        """
        channel = make_channel()
        process = channel._process
        simulated_seconds = iter(range(1000))
        real_write = os.write

        def write_one_byte(descriptor, data):
            return real_write(descriptor, data[:1])

        request_line = b'{"id": 1, "method": "mode", "args": [3]}\n'
        with patch.object(command_helper.time, "monotonic", lambda: next(simulated_seconds)), \
                patch.object(command_helper.os, "write", write_one_byte):
            with pytest.raises(TimeoutError, match=f"of {len(request_line)} bytes"):
                process.write_request(request_line, 5.0)
        channel.close()

        assert helper_stand_in.calls() == []

    def test_a_write_into_a_full_pipe_gives_up_when_asked(self, make_channel, helper_stand_in):
        """
        The helper is stopped and the pipe fills: the write gives up as soon
        as give_up() says so (a stop is waiting), long before its timeout,
        and no newline went out, so the helper can never act on it.
        """
        channel = make_channel()
        process = channel._process
        os.kill(process.process_id, signal.SIGSTOP)
        reasons = iter([None, None, "a stop is waiting"])
        request_line = b'{"id": 1, "method": "mdi", "args": ["' + b"X" * 1_000_000 + b'"]}\n'
        started = time.monotonic()
        try:
            with pytest.raises(TimeoutError, match="a stop is waiting"):
                process.write_request(request_line, 5.0, lambda: next(reasons))
        finally:
            os.kill(process.process_id, signal.SIGCONT)
        gave_up_after = time.monotonic() - started
        channel.close()

        assert gave_up_after < 1.0
        assert helper_stand_in.calls() == []

    def test_a_write_that_waited_for_room_asks_again_before_it_goes_on(
        self, make_channel, helper_stand_in
    ):
        """
        The pipe is full after part of the line; a stop is accepted while the
        write waits for room, and room is there when the wait ends. The write
        asks give_up() before it writes again, so the rest of the line, with
        its newline, never goes out.
        """
        channel = make_channel()
        process = channel._process
        request_descriptor = process._popen.stdin.fileno()
        request_line = b'{"id": 1, "method": "mode", "args": [3]}\n'
        real_write = os.write
        writes_to_the_helper = []
        stop_accepted = threading.Event()

        def write_that_finds_the_pipe_full_once(descriptor, data):
            if descriptor != request_descriptor:
                return real_write(descriptor, data)
            writes_to_the_helper.append(len(data))
            if len(writes_to_the_helper) == 1:
                return real_write(descriptor, data[:-10])
            if len(writes_to_the_helper) == 2:
                raise BlockingIOError
            return real_write(descriptor, data)

        class PollerThatWakesWithRoom:
            def register(self, *arguments):
                pass

            def poll(self, timeout_milliseconds):
                stop_accepted.set()
                return [(request_descriptor, select.POLLOUT)]

        def give_up():
            return "a stop is waiting" if stop_accepted.is_set() else None

        with patch.object(command_helper.os, "write", write_that_finds_the_pipe_full_once), \
                patch.object(command_helper.select, "poll", PollerThatWakesWithRoom):
            with pytest.raises(TimeoutError, match="a stop is waiting"):
                process.write_request(request_line, 5.0, give_up)
        process.end(kill_now=True)

        assert len(writes_to_the_helper) == 2
        assert helper_stand_in.calls() == []

    def test_a_write_that_took_part_of_the_line_asks_again_before_the_rest(
        self, make_channel, helper_stand_in
    ):
        """
        The first write takes only part of the line and a stop is accepted
        right then: the next write would take the rest at once, without a
        wait for room, but give_up() is asked before it.
        """
        channel = make_channel()
        process = channel._process
        request_descriptor = process._popen.stdin.fileno()
        request_line = b'{"id": 1, "method": "mode", "args": [3]}\n'
        real_write = os.write
        writes_to_the_helper = []
        stop_accepted = threading.Event()

        def write_that_takes_part_first(descriptor, data):
            if descriptor != request_descriptor:
                return real_write(descriptor, data)
            writes_to_the_helper.append(len(data))
            if len(writes_to_the_helper) == 1:
                stop_accepted.set()
                return real_write(descriptor, data[:-10])
            return real_write(descriptor, data)

        def give_up():
            return "a stop is waiting" if stop_accepted.is_set() else None

        with patch.object(command_helper.os, "write", write_that_takes_part_first):
            with pytest.raises(TimeoutError, match="a stop is waiting"):
                process.write_request(request_line, 5.0, give_up)
        process.end(kill_now=True)

        assert writes_to_the_helper == [len(request_line)]
        assert helper_stand_in.calls() == []

    @pytest.mark.parametrize("first_line_kind", ["final", "other_id", "not_json", "loose_types"])
    def test_an_unexpected_first_line_leaves_the_outcome_unknown(
        self, first_line_kind, helper_stand_in
    ):
        """
        The first line after a stop's request is not its "started" line: a
        final reply (the call may have run), a line for another request, or
        not JSON. Delivery is not known: the stop is not sent again, and it
        is not reported as not sent.
        """
        channel = HelperCommandChannel(
            linuxcnc_error_type=StandInLinuxCNCError,
            helper_argv=[sys.executable, str(HELPER_WITH_UNEXPECTED_FRAMES), first_line_kind],
        )
        try:
            channel.start()
            channel.begin_command(for_a_stop=True)
            with pytest.raises(CommandHelperLost):
                channel.state(1)
        finally:
            channel.close()
        request_log = helper_stand_in.control_directory / "unexpected_frames.log"

        assert channel.helper_was_lost
        assert not channel._call_in_flight
        assert channel._process is None
        assert len(request_log.read_text().split()) == 1

    def test_a_line_written_whole_counts_as_handed_over(self, make_channel, helper_stand_in):
        """Once the newline is written, no deadline turns it into "not sent"."""
        channel = make_channel()
        channel.begin_command()
        clock_readings = iter([0.0] + [100.0] * 1000)

        with patch.object(command_helper.time, "monotonic", lambda: next(clock_readings)):
            channel._process.write_request(b'{"id": 1, "method": "mode", "args": [3]}\n', 5.0)

        assert channel._process.read_reply(THREAD_WAIT_TIMEOUT) == {"id": 1, "started": True}
        assert channel._process.read_reply(THREAD_WAIT_TIMEOUT)["ok"] is True
        assert helper_stand_in.calls() == [("mode", [3])]

    def test_interrupt_during_the_readiness_wait_ends_the_child(self, make_channel):
        """The exception is raised as it was, and the child does not outlive it."""
        started_processes = []
        real_init = command_helper._HelperProcess.__init__

        def init_and_remember(process, helper_argv):
            real_init(process, helper_argv)
            started_processes.append(process)

        channel = make_channel(start=False)
        with patch.object(command_helper._HelperProcess, "__init__", init_and_remember), \
                patch.object(
                    command_helper._HelperProcess, "read_reply", side_effect=KeyboardInterrupt
                ):
            with pytest.raises(KeyboardInterrupt):
                channel.start()

        (started_process,) = started_processes
        assert channel.process_id is None
        assert not process_exists(started_process.process_id)
        assert started_process._popen.returncode is not None  # reaped
        assert started_process._popen.stdin.closed and started_process._popen.stdout.closed

    def test_unexpected_error_during_the_readiness_wait_is_not_made_a_start_failure(
        self, make_channel
    ):
        channel = make_channel(start=False)
        with patch.object(
            command_helper._HelperProcess, "read_reply", side_effect=MemoryError("no memory")
        ):
            with pytest.raises(MemoryError, match="no memory"):
                channel.start()
        assert channel.process_id is None

    def test_restart_during_a_call_on_a_dead_helper_leaves_no_process_behind(
        self, make_channel, helper_stand_in, worker_threads
    ):
        """
        A call waits for the reply of a helper that has died; restart_if_lost()
        runs meanwhile; then the read fails. Every helper started must still
        be ended by close().
        """
        started_processes = []
        real_init = command_helper._HelperProcess.__init__

        def init_and_remember(process, helper_argv):
            real_init(process, helper_argv)
            started_processes.append(process)

        call_is_reading = threading.Event()
        let_the_read_fail = threading.Event()
        real_read_reply = command_helper._HelperProcess.read_reply

        channels = []

        def read_reply_held(process, timeout):
            # The reply's read, not the one for the "started" line.
            if (
                channels and process is started_processes[0] and channels[0]._call_in_flight
                and timeout == command_helper.HELPER_REPLY_TIMEOUT
            ):
                call_is_reading.set()
                let_the_read_fail.wait(THREAD_WAIT_TIMEOUT)
                raise CommandHelperLost("the helper process ended")
            return real_read_reply(process, timeout)

        with patch.object(command_helper._HelperProcess, "__init__", init_and_remember), \
                patch.object(command_helper._HelperProcess, "read_reply", read_reply_held):
            channel = make_channel()
            channels.append(channel)
            channel.begin_command()
            call = worker_threads.submit(channel.mode, 3)
            assert call_is_reading.wait(THREAD_WAIT_TIMEOUT)
            dead_process = started_processes[0]
            os.kill(dead_process.process_id, signal.SIGKILL)
            dead_process._popen.wait(timeout=THREAD_WAIT_TIMEOUT)

            channel.restart_if_lost()
            let_the_read_fail.set()
            with pytest.raises(CommandHelperLost):
                call.result(timeout=THREAD_WAIT_TIMEOUT)

            # The next command gets a helper as usual.
            channel.restart_if_lost()
            channel.begin_command()
            channel.mode(1)

        channel.close()
        assert len(started_processes) >= 2
        assert not any(process_exists(process.process_id) for process in started_processes)

    def test_close_ends_an_idle_helper(self, make_channel):
        channel = make_channel()
        helper_process_id = channel.process_id

        channel.close()

        assert not process_exists(helper_process_id)
        assert channel.process_id is None
        channel.close()  # harmless a second time

    def test_close_during_a_call_leaves_the_helper_to_finish_it(
        self, make_channel, helper_stand_in, worker_threads
    ):
        helper_stand_in.set_behaviour("mode", "block")
        channel = make_channel()
        helper_process_id = channel.process_id
        channel.begin_command()
        call = worker_threads.submit(channel.mode, 3)
        helper_stand_in.wait_until_entered()

        channel.close()

        assert not call.done()
        assert process_exists(helper_process_id)
        helper_stand_in.release()
        call.result(timeout=THREAD_WAIT_TIMEOUT)
        assert channel.serial == FIRST_STAND_IN_SERIAL
        # The thread that waited for the reply ended the helper.
        assert not process_exists(helper_process_id)

    def test_a_stop_after_close_gets_a_helper_of_its_own(self, make_channel, helper_stand_in):
        channel = make_channel()
        first_process_id = channel.process_id
        channel.close()

        channel.begin_command(for_a_stop=True)
        assert channel.process_id is None  # nothing is started until a call needs it
        channel.abort()
        channel.abort()

        assert helper_stand_in.calls() == [("abort", []), ("abort", [])]
        process_ids_used = helper_stand_in.process_ids()
        assert first_process_id not in process_ids_used
        assert process_ids_used[0] != process_ids_used[1]
        assert not any(process_exists(process_id) for process_id in process_ids_used)
        assert channel.serial == FIRST_STAND_IN_SERIAL + 1


# =============================================================================
# The servicer
# =============================================================================


class InProcessCommand:
    """A linuxcnc.command() stand-in for a servicer that sends in-process."""

    def __init__(self, has_serial: bool = True):
        if has_serial:
            self.serial = 500
        self.calls = []
        self.methods_that_raise = {}
        self.methods_whose_write_fails = set()

    def __getattr__(self, method_name):
        if method_name.startswith("_") or method_name == "serial":
            raise AttributeError(method_name)

        def method(*arguments):
            self.calls.append((method_name, arguments))
            if method_name in self.methods_that_raise:
                raise self.methods_that_raise[method_name]
            if method_name in self.methods_whose_write_fails:
                return
            if "serial" in self.__dict__:
                self.serial += 1

        return method


def without_the_gone_reporter(service_module):
    """
    Keep the linuxcnc-gone-reporter thread from starting (it would close the
    old helper itself); every other thread starts.
    """
    real_start = service_module.threading.Thread.start

    def start_unless_the_gone_reporter(thread):
        if thread.name == "linuxcnc-gone-reporter":
            return None
        return real_start(thread)

    return patch.object(service_module.threading.Thread, "start", start_unless_the_gone_reporter)


def wait_until_commands_wait(service, count=1):
    """Until that many commands that are not stops wait for their turn."""
    return service._command_lock.wait_until(
        lambda scheduler: scheduler.commands_waiting >= count, THREAD_WAIT_TIMEOUT
    )


def wait_until_stops_wait(service, count=1):
    """Until that many stop jobs wait for their turn."""
    return service._command_lock.wait_until(
        lambda scheduler: scheduler.stops_waiting >= count, THREAD_WAIT_TIMEOUT
    )


@pytest.fixture
def service_module(mock_linuxcnc_module, mock_linuxcnc_stat, mock_linuxcnc_error_channel):
    """The service module bound to the mocked linuxcnc module."""
    # Requests to the helper are JSON, so every constant a handler passes on
    # has to be a real number here, as it is in LinuxCNC's module.
    for constant_number, constant_name in enumerate(
        (
            "JOG_STOP", "JOG_CONTINUOUS", "JOG_INCREMENT",
            "SPINDLE_FORWARD", "SPINDLE_REVERSE", "SPINDLE_OFF", "SPINDLE_INCREASE",
            "SPINDLE_DECREASE", "SPINDLE_CONSTANT", "BRAKE_ENGAGE", "BRAKE_RELEASE",
            "MIST_ON", "MIST_OFF", "FLOOD_ON", "FLOOD_OFF",
            "AUTO_RUN", "AUTO_PAUSE", "AUTO_RESUME", "AUTO_STEP",
        ),
        start=100,
    ):
        setattr(mock_linuxcnc_module, constant_name, constant_number)
    mock_linuxcnc_module.stat.return_value = mock_linuxcnc_stat
    # Behind the first serial either kind of channel hands out (the stand-in
    # LinuxCNC's 101, InProcessCommand's 501), as on a real LinuxCNC, where
    # the echo serial read before a send is always behind the serial that
    # send gets.
    mock_linuxcnc_stat.echo_serial_number = FIRST_STAND_IN_SERIAL - 1
    mock_linuxcnc_module.command.side_effect = InProcessCommand
    mock_linuxcnc_module.error_channel.return_value = mock_linuxcnc_error_channel
    with patch.dict(sys.modules, {"linuxcnc": mock_linuxcnc_module}):
        sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)
        yield importlib.import_module("linuxcnc_grpc.linuxcnc_service")
    sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)


@pytest.fixture
def make_service(service_module):
    """Build servicers and close them (helper included) afterwards."""
    services = []

    def _make_service(**servicer_arguments):
        servicer_arguments.setdefault("error_channel_mode", "off")
        service = service_module.LinuxCNCServiceServicer(**servicer_arguments)
        services.append(service)
        return service

    yield _make_service
    for service in services:
        service.close()


@pytest.fixture
def helper_service(make_service):
    """A connected servicer that sends through a helper process."""
    return make_service(command_helper=True)


def active_context():
    context = MagicMock(spec=grpc.ServicerContext)
    context.is_active.return_value = True
    return context


def mode_command(mode=linuxcnc_pb2.MODE_MDI):
    return linuxcnc_pb2.LinuxCNCCommand(mode=linuxcnc_pb2.ModeCommand(mode=mode))


def feedrate_command(scale=0.5):
    return linuxcnc_pb2.LinuxCNCCommand(feedrate=linuxcnc_pb2.FeedrateCommand(scale=scale))


def coolant_command():
    return linuxcnc_pb2.LinuxCNCCommand(
        coolant=linuxcnc_pb2.CoolantCommand(mist=True, flood=True)
    )


def estop_command():
    return linuxcnc_pb2.LinuxCNCCommand(
        state=linuxcnc_pb2.StateCommand(state=linuxcnc_pb2.STATE_ESTOP)
    )


def command_with_a_bad_number():
    """Refused by the handler's validation, before the command channel."""
    return feedrate_command(scale=float("nan"))


class TestHelperThatEndsWhileStarting:
    """
    A helper that ends before it writes anything (killed or crashed while
    starting) is started once more; one that answers is never retried.
    """

    @staticmethod
    def helper_that_ends_silently(tmp_path, times):
        """A helper script that ends at once, silently, the first `times` starts."""
        starts_file = tmp_path / "starts"
        script = tmp_path / "flaky_helper.py"
        script.write_text(
            "import os, runpy, sys\n"
            f"starts_file = {str(starts_file)!r}\n"
            "starts = int(open(starts_file).read()) if os.path.exists(starts_file) else 0\n"
            "open(starts_file, 'w').write(str(starts + 1))\n"
            f"if starts < {times}:\n"
            "    os._exit(0)\n"
            f"sys.argv[0] = {command_helper.HELPER_SCRIPT_PATH!r}\n"
            f"runpy.run_path({command_helper.HELPER_SCRIPT_PATH!r}, run_name='__main__')\n"
        )
        return [sys.executable, str(script)], starts_file

    def test_it_is_started_once_more(self, tmp_path, helper_stand_in):
        helper_argv, starts_file = self.helper_that_ends_silently(tmp_path, times=1)
        channel = HelperCommandChannel(
            linuxcnc_error_type=StandInLinuxCNCError, helper_argv=helper_argv
        )
        try:
            channel.start()
            channel.mode(3)
        finally:
            channel.close()

        assert starts_file.read_text() == "2"
        assert [name for name, _ in helper_stand_in.calls()] == ["mode"]

    def test_twice_in_a_row_is_not_sent(self, tmp_path, helper_stand_in):
        helper_argv, starts_file = self.helper_that_ends_silently(tmp_path, times=2)
        channel = HelperCommandChannel(
            linuxcnc_error_type=StandInLinuxCNCError, helper_argv=helper_argv
        )
        with pytest.raises(command_helper.CommandNotHandedOver, match="did not start"):
            channel.start()

        assert starts_file.read_text() == "2"

    def test_a_helper_that_says_it_cannot_connect_is_not_retried(self, make_channel, helper_stand_in):
        helper_stand_in.set_behaviour("stat.poll", "raise_linuxcnc_error")

        with pytest.raises(command_helper.CommandNotHandedOver, match="could not connect"):
            make_channel()

        assert len(set(helper_stand_in.processes_that_polled())) == 1


class TestSendingThroughTheHelper:
    def test_command_goes_through_the_helper(self, helper_service, helper_stand_in):
        response = helper_service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert response.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        assert not response.not_sent
        assert helper_stand_in.calls() == [("mode", [3])]
        assert helper_service._latest_dispatch_record.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        assert list(helper_service._issued_linuxcnc_serials) == [FIRST_STAND_IN_SERIAL]

    def test_directly_constructed_servicer_sends_in_process(
        self, make_service, helper_stand_in
    ):
        service = make_service()

        response = service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert isinstance(service._command_channel, InProcessCommand)
        assert service._command_channel.calls == [("mode", (3,))]
        assert helper_stand_in.calls() == []

    def test_linuxcnc_error_from_the_helper_keeps_its_text(
        self, helper_service, helper_stand_in
    ):
        helper_stand_in.set_behaviour("mdi", "raise_linuxcnc_error")

        response = helper_service.SendCommand(
            linuxcnc_pb2.LinuxCNCCommand(mdi=linuxcnc_pb2.MdiCommand(command="G0 X1")),
            active_context(),
        )

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == "mdi failed in LinuxCNC"

    def test_helper_is_started_before_anything_is_tried_in_process(
        self, make_service, helper_stand_in, mock_linuxcnc_module
    ):
        """A helper that cannot reach LinuxCNC fails the connect by itself."""
        helper_stand_in.set_behaviour("stat.poll", "raise_linuxcnc_error")

        with pytest.raises(CommandNotHandedOver, match="could not connect to LinuxCNC"):
            make_service(command_helper=True)

        mock_linuxcnc_module.stat.assert_not_called()

    def test_failed_in_process_connect_ends_the_new_helper(
        self, service_module, mock_linuxcnc_stat
    ):
        mock_linuxcnc_stat.poll.side_effect = RuntimeError("status channel gone")
        started_channels = []
        real_start = HelperCommandChannel.start

        def start_and_remember(channel):
            started_channels.append(channel)
            real_start(channel)
            started_channels.append(channel.process_id)

        with patch.object(HelperCommandChannel, "start", start_and_remember):
            with pytest.raises(RuntimeError, match="status channel gone"):
                service_module.LinuxCNCServiceServicer(
                    command_helper=True, error_channel_mode="off"
                )

        channel, helper_process_id = started_channels
        assert channel.process_id is None
        assert not process_exists(helper_process_id)

    def test_reconnect_replaces_the_helper_and_ends_the_old_one(self, helper_service):
        first_channel = helper_service._command_channel
        first_process_id = first_channel.process_id

        assert helper_service._connect() is True

        assert helper_service._command_channel is not first_channel
        assert process_exists(helper_service._command_channel.process_id)
        assert not process_exists(first_process_id)

    def test_connect_after_close_publishes_nothing_and_ends_its_helper(self, helper_service):
        helper_service.close()
        closed_channel = helper_service._command_channel
        generation_before = helper_service._connection_generation
        started_process_ids = []
        real_start = HelperCommandChannel.start

        def start_and_remember(channel):
            real_start(channel)
            started_process_ids.append(channel.process_id)

        with patch.object(HelperCommandChannel, "start", start_and_remember):
            assert helper_service._connect() is False

        assert helper_service._command_channel is closed_channel
        assert helper_service._connection_generation == generation_before
        # Seen before anything is started.
        assert started_process_ids == []

    def test_close_while_a_connect_prepares_publishes_nothing_and_ends_its_helper(
        self, helper_service
    ):
        closed_channel = helper_service._command_channel
        generation_before = helper_service._connection_generation
        started_process_ids = []
        real_start = HelperCommandChannel.start

        def start_and_then_close(channel):
            real_start(channel)
            started_process_ids.append(channel.process_id)
            helper_service._stop_requested.set()  # what close() does first

        with patch.object(HelperCommandChannel, "start", start_and_then_close):
            assert helper_service._connect() is False

        assert helper_service._command_channel is closed_channel
        assert helper_service._connection_generation == generation_before
        assert len(started_process_ids) == 1
        assert not process_exists(started_process_ids[0])


class TestLocks:
    """A blocked send holds the command lock and nothing else."""

    @pytest.fixture
    def blocked_send(self, helper_service, helper_stand_in, worker_threads):
        """A SendCommand whose helper call is waiting for helper_stand_in.release()."""
        helper_stand_in.set_behaviour("mode", "block")
        send = worker_threads.submit(
            helper_service.SendCommand, mode_command(), active_context()
        )
        assert helper_stand_in.wait_until_entered() == "mode"
        yield send
        if not send.done():
            helper_stand_in.release()
            send.result(timeout=THREAD_WAIT_TIMEOUT)

    def test_status_is_answered_while_a_send_is_blocked(
        self, helper_service, blocked_send, worker_threads
    ):
        status = worker_threads.submit(
            helper_service.GetStatus, linuxcnc_pb2.GetStatusRequest(), active_context()
        ).result(timeout=THREAD_WAIT_TIMEOUT)

        assert isinstance(status, linuxcnc_pb2.LinuxCNCStatus)
        assert not blocked_send.done()

    def test_state_lock_is_free_while_a_send_is_blocked(self, helper_service, blocked_send):
        """What the error reader, ResolveFile and GetMachineConfig need."""
        assert helper_service._lock.acquire(timeout=THREAD_WAIT_TIMEOUT)
        helper_service._lock.release()
        assert helper_service._poll_error_channel() is None
        assert not blocked_send.done()

    def test_stream_status_sends_updates_while_a_send_is_blocked(
        self, helper_service, blocked_send, worker_threads
    ):
        def first_update():
            stream = helper_service.StreamStatus(
                linuxcnc_pb2.StreamStatusRequest(interval_ms=10), active_context()
            )
            try:
                return next(stream)
            finally:
                stream.close()

        update = worker_threads.submit(first_update).result(timeout=THREAD_WAIT_TIMEOUT)

        assert isinstance(update, linuxcnc_pb2.LinuxCNCStatus)
        assert not blocked_send.done()

    def test_targeted_wait_on_an_earlier_command_answers_while_a_send_is_blocked(
        self, helper_service, mock_linuxcnc_stat, worker_threads, helper_stand_in
    ):
        """A wait that names a serial is not held up by the command being sent."""
        earlier = helper_service.SendCommand(feedrate_command(), active_context())
        mock_linuxcnc_stat.echo_serial_number = earlier.linuxcnc_serial
        helper_stand_in.set_behaviour("mode", "block")
        send = worker_threads.submit(helper_service.SendCommand, mode_command(), active_context())
        helper_stand_in.wait_until_entered()

        response = worker_threads.submit(
            helper_service.WaitComplete,
            linuxcnc_pb2.WaitCompleteRequest(
                timeout=30, linuxcnc_serial=earlier.linuxcnc_serial
            ),
            active_context(),
        ).result(timeout=THREAD_WAIT_TIMEOUT)

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert not send.done()
        helper_stand_in.release()
        send.result(timeout=THREAD_WAIT_TIMEOUT)

    def test_second_command_waits_for_the_first(
        self, helper_service, helper_stand_in, blocked_send, worker_threads
    ):
        second_send = worker_threads.submit(
            helper_service.SendCommand, feedrate_command(), active_context()
        )
        assert wait_until_commands_wait(helper_service)
        assert helper_stand_in.calls() == [("mode", [3])]
        assert not second_send.done()

        helper_stand_in.release()
        first_response = blocked_send.result(timeout=THREAD_WAIT_TIMEOUT)
        second_response = second_send.result(timeout=THREAD_WAIT_TIMEOUT)

        assert helper_stand_in.calls() == [("mode", [3]), ("feedrate", [0.5])]
        assert first_response.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        assert second_response.linuxcnc_serial == FIRST_STAND_IN_SERIAL + 1

    def test_messages_of_one_command_are_not_interleaved_with_another(
        self, helper_service, helper_stand_in, worker_threads
    ):
        helper_stand_in.set_behaviour("mist", "block")
        coolant_send = worker_threads.submit(
            helper_service.SendCommand, coolant_command(), active_context()
        )
        helper_stand_in.wait_until_entered()
        feedrate_send = worker_threads.submit(
            helper_service.SendCommand, feedrate_command(), active_context()
        )
        assert wait_until_commands_wait(helper_service)

        helper_stand_in.release()
        coolant_response = coolant_send.result(timeout=THREAD_WAIT_TIMEOUT)
        feedrate_send.result(timeout=THREAD_WAIT_TIMEOUT)

        assert [method_name for method_name, _ in helper_stand_in.calls()] == [
            "mist", "flood", "feedrate",
        ]
        # The serial of the last of the command's two messages.
        assert coolant_response.linuxcnc_serial == FIRST_STAND_IN_SERIAL + 1

    def test_waiting_command_whose_client_went_away_gives_up_its_place(
        self, helper_service, helper_stand_in, blocked_send, worker_threads, service_module
    ):
        context_of_a_gone_client = MagicMock(spec=grpc.ServicerContext)
        context_of_a_gone_client.is_active.return_value = False

        response = worker_threads.submit(
            helper_service.SendCommand, feedrate_command(), context_of_a_gone_client
        ).result(timeout=THREAD_WAIT_TIMEOUT)

        assert not blocked_send.done()
        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == service_module.REQUEST_NO_LONGER_ACTIVE_MESSAGE
        assert response.not_sent
        assert helper_stand_in.calls() == [("mode", [3])]

    def test_waiting_stop_is_sent_although_its_client_went_away(
        self, helper_service, helper_stand_in, blocked_send, worker_threads, service_module
    ):
        context_of_a_gone_client = MagicMock(spec=grpc.ServicerContext)
        context_of_a_gone_client.is_active.return_value = False

        stop_send = worker_threads.submit(
            helper_service.SendCommand, estop_command(), context_of_a_gone_client
        )
        assert wait_until_stops_wait(helper_service)
        assert not stop_send.done()
        helper_stand_in.release()

        assert stop_send.result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE
        assert helper_stand_in.calls()[-1][0] == "state"

    def test_connect_waits_for_a_command_and_gives_up_when_the_servicer_closes(
        self, helper_service, blocked_send, worker_threads
    ):
        """The command channel is never replaced under a command."""
        channel_in_use = helper_service._command_channel

        connect = worker_threads.submit(
            helper_service._connect_if_unchanged_since, helper_service._connection_snapshot()
        )
        # Its channels are made and read; only publishing waits for the turn.
        assert wait_for(lambda: helper_service._connects_waiting_to_publish >= 1)
        assert not connect.done()
        helper_service._stop_requested.set()

        assert connect.result(timeout=THREAD_WAIT_TIMEOUT) is False
        assert helper_service._command_channel is channel_in_use
        assert not blocked_send.done()

    def test_validation_reads_the_status_under_the_state_lock(
        self, make_service, mock_linuxcnc_stat
    ):
        """A handler's index check must not see a status another thread is polling."""
        service = make_service()
        lock_was_held_during_poll = []
        mock_linuxcnc_stat.poll.side_effect = lambda: lock_was_held_during_poll.append(
            service._lock._is_owned()
        )

        service.SendCommand(
            linuxcnc_pb2.LinuxCNCCommand(home=linuxcnc_pb2.HomeCommand(joint=0)),
            active_context(),
        )

        assert lock_was_held_during_poll
        assert all(lock_was_held_during_poll)


class TestWaitCompleteDuringASend:
    """
    An untargeted WaitComplete made while a command is being sent waits on
    that command (rule 0), as in 1.0, without holding any lock.
    """

    @pytest.fixture
    def wait_sleeping(self, service_module):
        """An event set once a WaitComplete has decided to keep waiting."""
        first_sleep_started = threading.Event()
        real_sleep = service_module.time.sleep

        def sleep_and_report(seconds):
            first_sleep_started.set()
            real_sleep(seconds)

        with patch.object(service_module.time, "sleep", sleep_and_report):
            yield first_sleep_started

    @pytest.fixture
    def blocked_mode_change(self, helper_service, helper_stand_in, worker_threads):
        helper_stand_in.set_behaviour("mode", "block")
        send = worker_threads.submit(helper_service.SendCommand, mode_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "mode"
        yield send
        if not send.done():
            helper_stand_in.release()
            send.result(timeout=THREAD_WAIT_TIMEOUT)

    def test_answers_rcs_exec_at_its_timeout_while_the_send_lasts(
        self, helper_service, blocked_mode_change, worker_threads
    ):
        response = worker_threads.submit(
            helper_service.WaitComplete,
            linuxcnc_pb2.WaitCompleteRequest(serial=5, timeout=0.3),
            active_context(),
        ).result(timeout=THREAD_WAIT_TIMEOUT)

        # Before, it answered RCS_DONE at once, about the commands before.
        assert response.status == linuxcnc_pb2.RCS_EXEC
        assert response.error_message == ""
        assert not blocked_mode_change.done()

    def test_follows_the_command_once_its_send_returns(
        self, helper_service, helper_stand_in, mock_linuxcnc_stat, blocked_mode_change,
        worker_threads, wait_sleeping, service_module,
    ):
        # The task will have echoed the mode change and finished it.
        mock_linuxcnc_stat.echo_serial_number = FIRST_STAND_IN_SERIAL
        mock_linuxcnc_stat.state = service_module.linuxcnc.RCS_DONE
        wait = worker_threads.submit(
            helper_service.WaitComplete,
            linuxcnc_pb2.WaitCompleteRequest(timeout=30),
            active_context(),
        )
        assert wait_sleeping.wait(THREAD_WAIT_TIMEOUT)
        assert not wait.done()

        helper_stand_in.release()

        assert blocked_mode_change.result(timeout=THREAD_WAIT_TIMEOUT).linuxcnc_serial == (
            FIRST_STAND_IN_SERIAL
        )
        assert wait.result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE

    def test_applies_the_rules_to_the_new_record_once_the_send_returns(
        self, helper_service, helper_stand_in, mock_linuxcnc_stat, blocked_mode_change,
        worker_threads, wait_sleeping,
    ):
        """The task has not taken the command: the wait goes on to its timeout."""
        mock_linuxcnc_stat.echo_serial_number = FIRST_STAND_IN_SERIAL - 1
        wait = worker_threads.submit(
            helper_service.WaitComplete,
            linuxcnc_pb2.WaitCompleteRequest(timeout=1.0),
            active_context(),
        )
        assert wait_sleeping.wait(THREAD_WAIT_TIMEOUT)
        helper_stand_in.release()

        assert blocked_mode_change.result(timeout=THREAD_WAIT_TIMEOUT).acknowledged is False
        assert wait.result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_EXEC

    def test_keeps_to_the_command_it_captured_when_a_later_one_also_finished(
        self, helper_service, helper_stand_in, mock_linuxcnc_stat, blocked_mode_change,
        worker_threads, service_module,
    ):
        """
        A (the blocked mode change) and then B finish before the wait looks
        again. The rules apply to A's record: the echo is past A, so DONE,
        although B, the latest, is in error.
        """
        wait_paused = threading.Event()
        let_the_wait_go_on = threading.Event()
        real_sleep = service_module.time.sleep

        def sleep_once_paused(seconds):
            if not wait_paused.is_set():
                wait_paused.set()
                let_the_wait_go_on.wait(THREAD_WAIT_TIMEOUT)
            real_sleep(seconds)

        with patch.object(service_module.time, "sleep", sleep_once_paused):
            wait = worker_threads.submit(
                helper_service.WaitComplete,
                linuxcnc_pb2.WaitCompleteRequest(timeout=30),
                active_context(),
            )
            assert wait_paused.wait(THREAD_WAIT_TIMEOUT)
            helper_stand_in.release()
            command_a = blocked_mode_change.result(timeout=THREAD_WAIT_TIMEOUT)
            command_b = helper_service.SendCommand(feedrate_command(), active_context())
            mock_linuxcnc_stat.echo_serial_number = command_b.linuxcnc_serial
            mock_linuxcnc_stat.state = service_module.linuxcnc.RCS_ERROR
            let_the_wait_go_on.set()

            response = wait.result(timeout=THREAD_WAIT_TIMEOUT)

        assert (command_a.linuxcnc_serial, command_b.linuxcnc_serial) == (
            FIRST_STAND_IN_SERIAL, FIRST_STAND_IN_SERIAL + 1
        )
        assert response.status == linuxcnc_pb2.RCS_DONE

    def test_a_wait_keeps_what_its_command_left_however_many_finish_after(
        self, helper_service
    ):
        """
        The wait holds the command itself, not a number in a history: what
        that command left stays its answer, also after many more commands.
        """
        helper_service._begin_outstanding_dispatch()
        held_by_a_wait = helper_service._outstanding_dispatch
        helper_service._finish_outstanding_dispatch()
        record_it_left = held_by_a_wait.dispatch_record
        for _ in range(200):
            helper_service.SendCommand(feedrate_command(), active_context())

        assert held_by_a_wait.finished
        assert held_by_a_wait.dispatch_record is record_it_left
        assert helper_service._latest_dispatch_record is not record_it_left

    def test_a_wait_on_a_command_lost_with_its_helper_answers_outcome_unknown(
        self, helper_service, helper_stand_in, mock_linuxcnc_stat, worker_threads,
        wait_sleeping, service_module,
    ):
        """
        What became of a command lost with its helper is not known. The mark
        is cleared and the record stays the command before, but a wait that
        had bound the lost command answers RCS_ERROR saying its outcome is
        unknown, never RCS_DONE about the command before; so does a wait
        made afterwards, until the next command is recorded.
        """
        earlier = helper_service.SendCommand(feedrate_command(), active_context())
        mock_linuxcnc_stat.echo_serial_number = earlier.linuxcnc_serial + 5
        helper_stand_in.set_behaviour("mode", "block")
        send = worker_threads.submit(helper_service.SendCommand, mode_command(), active_context())
        helper_stand_in.wait_until_entered()
        wait = worker_threads.submit(
            helper_service.WaitComplete,
            linuxcnc_pb2.WaitCompleteRequest(timeout=30),
            active_context(),
        )
        assert wait_sleeping.wait(THREAD_WAIT_TIMEOUT)

        helper_stand_in.release("exit")

        assert send.result(timeout=THREAD_WAIT_TIMEOUT).error_message == (
            COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE
        )
        bound_wait = wait.result(timeout=THREAD_WAIT_TIMEOUT)
        assert bound_wait.status == linuxcnc_pb2.RCS_ERROR
        assert bound_wait.error_message == service_module.WAIT_COMMAND_LOST_MESSAGE
        assert helper_service._outstanding_dispatch is None
        assert helper_service._latest_dispatch_record.linuxcnc_serial == earlier.linuxcnc_serial
        later_wait = helper_service.WaitComplete(
            linuxcnc_pb2.WaitCompleteRequest(timeout=1), active_context()
        )
        assert later_wait.error_message == service_module.WAIT_COMMAND_LOST_MESSAGE

        # The next command recorded ends it.
        helper_stand_in.set_behaviour("mode", "")
        mock_linuxcnc_stat.echo_serial_number = earlier.linuxcnc_serial
        next_command = helper_service.SendCommand(feedrate_command(), active_context())
        assert next_command.status == linuxcnc_pb2.RCS_DONE
        mock_linuxcnc_stat.echo_serial_number = next_command.linuxcnc_serial
        assert helper_service.WaitComplete(
            linuxcnc_pb2.WaitCompleteRequest(timeout=1), active_context()
        ).status == linuxcnc_pb2.RCS_DONE

    @pytest.mark.parametrize(
        "how_the_command_ends",
        ["dispatched", "refused by validation", "not taken", "raised", "partly sent"],
    )
    def test_mark_is_cleared_on_every_path(
        self, make_service, how_the_command_ends
    ):
        service = make_service()
        request = mode_command()
        if how_the_command_ends == "refused by validation":
            request = command_with_a_bad_number()
        elif how_the_command_ends == "not taken":
            service._command_channel.methods_whose_write_fails.add("mode")
        elif how_the_command_ends == "raised":
            service._command_channel.methods_that_raise["mode"] = RuntimeError("failed")
        elif how_the_command_ends == "partly sent":
            request = coolant_command()
            service._command_channel.methods_that_raise["flood"] = RuntimeError("failed")
        marks_seen_by_the_handler = []
        real_handlers = dict(service._command_handlers)

        def handler_that_looks(command_request):
            marks_seen_by_the_handler.append(service._outstanding_dispatch)
            real_handlers[command_request.WhichOneof("command")](command_request)

        service._command_handlers = {name: handler_that_looks for name in real_handlers}

        service.SendCommand(request, active_context())

        assert marks_seen_by_the_handler and marks_seen_by_the_handler[0] is not None
        assert service._outstanding_dispatch is None

    def test_mark_is_cleared_when_the_bookkeeping_fails(self, make_service):
        service = make_service()

        with patch.object(service, "_record_dispatch", side_effect=RuntimeError("failed")):
            service.SendCommand(mode_command(), active_context())

        assert service._outstanding_dispatch is None


def read_status_once(service, stat, echo_serial_number):
    """
    One good status read that sees this echo serial: the newest good read,
    which is what a command is checked against before its send (the
    servicer reads no status of its own before a send).
    """
    stat.echo_serial_number = echo_serial_number
    service.GetStatus(linuxcnc_pb2.GetStatusRequest(), active_context())
    assert service._newest_good_read == echo_serial_number


def echo_serials_on_successive_polls(stat, *echo_serials):
    """
    Make each status read see the next of these echo serials; the last one
    stays. With bindings that expose command.serial a command makes one
    read, after its send (the echo before it is the newest good read's, see
    read_status_once). A read is two polls (see _poll_status), so each
    value serves two polls.
    """
    remaining_echo_serials = list(echo_serials)
    polls_made = [0]

    def poll_reading_the_next_echo_serial():
        stat.echo_serial_number = remaining_echo_serials[0]
        polls_made[0] += 1
        if polls_made[0] % 2 == 0 and len(remaining_echo_serials) > 1:
            remaining_echo_serials.pop(0)

    stat.poll.side_effect = poll_reading_the_next_echo_serial


class TestAcknowledged:
    def test_true_when_the_task_has_echoed_the_serial(
        self, helper_service, mock_linuxcnc_stat
    ):
        echo_serials_on_successive_polls(mock_linuxcnc_stat, FIRST_STAND_IN_SERIAL)

        response = helper_service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert response.HasField("acknowledged")
        assert response.acknowledged is True

    def test_true_when_the_echo_has_moved_past_the_serial_during_the_send(
        self, helper_service, mock_linuxcnc_stat
    ):
        """Another client's command, sent after ours, was echoed too."""
        echo_serials_on_successive_polls(mock_linuxcnc_stat, FIRST_STAND_IN_SERIAL + 3)

        response = helper_service.SendCommand(mode_command(), active_context())

        assert response.acknowledged is True

    def test_false_when_the_task_has_not_echoed_it(
        self, helper_service, mock_linuxcnc_stat, caplog
    ):
        mock_linuxcnc_stat.echo_serial_number = FIRST_STAND_IN_SERIAL - 1

        with caplog.at_level("WARNING"):
            response = helper_service.SendCommand(mode_command(), active_context())

        # Still dispatched: the status does not change.
        assert response.status == linuxcnc_pb2.RCS_DONE
        assert response.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        assert response.HasField("acknowledged")
        assert response.acknowledged is False
        assert not response.not_sent
        assert "has not taken the command" in caplog.text

    def test_comparison_is_a_signed_32_bit_difference(self, make_service, mock_linuxcnc_stat):
        """An echo serial that wrapped past the largest int is ahead, not behind."""
        service = make_service()
        service._command_channel.serial = 2**31 - 2  # the command gets 2**31 - 1
        read_status_once(service, mock_linuxcnc_stat, 2**31 - 2)
        echo_serials_on_successive_polls(mock_linuxcnc_stat, -(2**31))

        response = service.SendCommand(mode_command(), active_context())

        assert response.linuxcnc_serial == 2**31 - 1
        assert response.acknowledged is True

    def test_describes_the_last_message_of_a_command_of_several(
        self, helper_service, mock_linuxcnc_stat
    ):
        """Coolant is two messages; the task has echoed only the first."""
        mock_linuxcnc_stat.echo_serial_number = FIRST_STAND_IN_SERIAL

        response = helper_service.SendCommand(coolant_command(), active_context())

        assert response.linuxcnc_serial == FIRST_STAND_IN_SERIAL + 1
        assert response.acknowledged is False

    def test_unset_when_nothing_was_dispatched(self, helper_service):
        response = helper_service.SendCommand(command_with_a_bad_number(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert not response.HasField("acknowledged")

    def test_unset_when_the_echo_serial_is_not_a_number(
        self, helper_service, mock_linuxcnc_stat
    ):
        mock_linuxcnc_stat.echo_serial_number = None

        response = helper_service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert not response.HasField("acknowledged")

    def test_failed_status_poll_after_the_send_does_not_fail_the_command(
        self, make_service, mock_linuxcnc_stat
    ):
        service = make_service()
        mock_linuxcnc_stat.poll.side_effect = RuntimeError("status channel gone")

        response = service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert response.linuxcnc_serial == 501
        assert not response.HasField("acknowledged")
        assert service._latest_dispatch_record.linuxcnc_serial == 501


class TestNotSent:
    """not_sent is true exactly when it is certain nothing reached LinuxCNC."""

    def test_true_for_a_request_refused_by_validation(self, make_service):
        service = make_service()

        response = service.SendCommand(command_with_a_bad_number(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert "finite" in response.error_message
        assert response.not_sent
        assert service._command_channel.calls == []

    def test_true_for_an_index_refused_before_a_command_of_several_messages(
        self, make_service
    ):
        service = make_service()

        response = service.SendCommand(
            linuxcnc_pb2.LinuxCNCCommand(
                set_limit=linuxcnc_pb2.SetLimitCommand(joint=99, min_limit=0, max_limit=1)
            ),
            active_context(),
        )

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.not_sent
        assert service._command_channel.calls == []

    def test_true_for_a_request_with_no_command(self, make_service):
        service = make_service()

        response = service.SendCommand(linuxcnc_pb2.LinuxCNCCommand(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == "Unknown command type: None"
        assert response.not_sent

    def test_true_for_a_command_refused_because_the_server_is_stopping(
        self, make_service, service_module
    ):
        service = make_service()
        service.close()

        response = service.SendCommand(mode_command(), active_context())

        assert response.error_message == service_module.SERVER_SHUTTING_DOWN_MESSAGE
        assert response.not_sent
        assert service._command_channel.calls == []

    def test_true_for_a_command_whose_client_has_gone(self, make_service, service_module):
        service = make_service()
        context_of_a_gone_client = MagicMock(spec=grpc.ServicerContext)
        context_of_a_gone_client.is_active.return_value = False

        response = service.SendCommand(mode_command(), context_of_a_gone_client)

        assert response.error_message == service_module.REQUEST_NO_LONGER_ACTIVE_MESSAGE
        assert response.not_sent

    def test_true_when_linuxcnc_did_not_take_a_single_message_command(
        self, make_service, service_module
    ):
        service = make_service()
        service._command_channel.methods_whose_write_fails.add("mode")

        response = service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == service_module.COMMAND_NOT_ACCEPTED_MESSAGE
        assert response.not_sent
        assert not response.HasField("linuxcnc_serial")
        assert service._latest_dispatch_record is None

    def test_true_when_linuxcnc_took_none_of_a_command_of_several_messages(
        self, make_service, service_module
    ):
        service = make_service()
        service._command_channel.methods_whose_write_fails.update({"mist", "flood"})

        response = service.SendCommand(coolant_command(), active_context())

        assert response.error_message == service_module.COMMAND_NOT_ACCEPTED_MESSAGE
        assert response.not_sent

    def test_true_when_the_same_happens_through_the_helper(
        self, helper_service, helper_stand_in, service_module
    ):
        helper_stand_in.set_behaviour("mode", "write_fails")

        response = helper_service.SendCommand(mode_command(), active_context())

        assert response.error_message == service_module.COMMAND_NOT_ACCEPTED_MESSAGE
        assert response.not_sent

    def test_true_when_a_command_call_fails_and_the_serial_did_not_move(self, make_service):
        """The binding refused its arguments: it raised before writing."""
        service = make_service()
        service._command_channel.methods_that_raise["mode"] = TypeError("bad arguments")

        response = service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == "bad arguments"
        assert response.not_sent

    def test_true_when_no_helper_can_be_started_for_the_command(
        self, helper_service, helper_stand_in
    ):
        helper_process_id = helper_service._command_channel.process_id
        os.kill(helper_process_id, signal.SIGKILL)
        helper_service._command_channel._process._popen.wait(timeout=THREAD_WAIT_TIMEOUT)
        helper_stand_in.set_behaviour("stat.poll", "raise_linuxcnc_error")

        response = helper_service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert "could not connect to LinuxCNC" in response.error_message
        assert response.not_sent
        assert helper_stand_in.calls() == []

    def test_true_when_the_request_could_not_be_written_to_the_helper(
        self, helper_service, helper_stand_in
    ):
        """The helper acts only on a whole line, and this one never got there."""
        with patch.object(
            command_helper._HelperProcess, "write_request",
            side_effect=BrokenPipeError("Broken pipe"),
        ):
            response = helper_service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert "could not be handed to the command helper process" in response.error_message
        assert response.not_sent
        assert helper_stand_in.calls() == []

    def test_true_when_the_helper_does_not_read_the_request(
        self, make_service, monkeypatch, service_module
    ):
        """The command lock is given back, so later commands are not stuck."""
        monkeypatch.setattr(command_helper, "HELPER_WRITE_TIMEOUT", 0.3)
        monkeypatch.setattr(command_helper, "HELPER_SCRIPT_PATH", str(HELPER_THAT_DOES_NOT_READ))
        service = make_service(command_helper=True)

        response = service.SendCommand(
            linuxcnc_pb2.LinuxCNCCommand(
                operator_message=linuxcnc_pb2.OperatorMessageCommand(
                    type=linuxcnc_pb2.OperatorMessageCommand.TEXT,
                    message="x" * (4 * 1024 * 1024),
                )
            ),
            active_context(),
        )

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert "could not be handed to the command helper process" in response.error_message
        assert response.not_sent
        assert service._outstanding_dispatch is None
        assert service._command_lock.acquire(timeout=THREAD_WAIT_TIMEOUT)
        service._command_lock.release()

    def test_true_when_linuxcnc_raised_in_the_helper_without_taking_a_message(
        self, helper_service, helper_stand_in
    ):
        helper_stand_in.set_behaviour("mdi", "raise_linuxcnc_error")

        response = helper_service.SendCommand(
            linuxcnc_pb2.LinuxCNCCommand(mdi=linuxcnc_pb2.MdiCommand(command="G0 X1")),
            active_context(),
        )

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.not_sent

    def test_unset_when_a_command_of_several_messages_fails_part_way(self, make_service):
        service = make_service()
        service._command_channel.methods_that_raise["flood"] = RuntimeError("flood failed")

        response = service.SendCommand(coolant_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == "flood failed"
        assert not response.not_sent
        # The message that did go out is what WaitComplete waits on now.
        assert service._latest_dispatch_record.linuxcnc_serial == 501

    def test_unset_when_the_bookkeeping_after_a_send_fails(self, make_service):
        """The command went out; whatever fails afterwards, it was sent."""
        service = make_service()

        with patch.object(
            service, "_record_dispatch", side_effect=RuntimeError("bookkeeping failed")
        ):
            response = service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == "bookkeeping failed"
        assert not response.not_sent
        assert service._command_channel.calls == [("mode", (3,))]

    def test_unset_for_a_dispatched_command(self, make_service):
        service = make_service()

        response = service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert not response.not_sent

    def test_unset_when_the_helper_is_lost_with_the_command(
        self, helper_service, helper_stand_in, worker_threads
    ):
        helper_stand_in.set_behaviour("mode", "block")
        send = worker_threads.submit(
            helper_service.SendCommand, mode_command(), active_context()
        )
        helper_stand_in.wait_until_entered()
        os.kill(helper_service._command_channel.process_id, signal.SIGKILL)

        response = send.result(timeout=THREAD_WAIT_TIMEOUT)

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE
        assert not response.not_sent
        assert not response.HasField("linuxcnc_serial")


class TestHelperStartWhileWaitingForLinuxCNC:
    def test_failed_helper_starts_do_not_use_up_the_connect_attempts(
        self, service_module, make_service, helper_stand_in, monkeypatch
    ):
        """
        Only the helper's own process tried to connect, so the limit for a
        process that can no longer connect does not apply.
        """
        monkeypatch.setattr(service_module, "INITIAL_RECONNECT_INTERVAL", 0.001)
        monkeypatch.setattr(service_module, "MAX_WAIT_FOR_LINUXCNC_INTERVAL", 0.001)
        failed_starts_before_success = (
            service_module.MAX_CONNECT_ATTEMPTS_AFTER_GOOD_PROBE + 2
        )
        helper_stand_in.set_behaviour("stat.poll", "raise_linuxcnc_error")
        start_attempts = []
        real_start = HelperCommandChannel.start

        def start_and_count(channel):
            start_attempts.append(channel)
            if len(start_attempts) > failed_starts_before_success:
                helper_stand_in.set_behaviour("stat.poll", "")
            real_start(channel)

        # Not reachable while the servicer is built, reachable afterwards.
        reachability_answers = iter([False])
        unrecoverable_reports = []
        connected = threading.Event()
        with patch.object(
            service_module.LinuxCNCServiceServicer, "_linuxcnc_is_reachable",
            side_effect=lambda: next(reachability_answers, True),
        ), patch.object(HelperCommandChannel, "start", start_and_count):
            service = make_service(
                command_helper=True,
                require_linuxcnc=False,
                on_unrecoverable=unrecoverable_reports.append,
                on_connection_change=lambda is_connected: connected.set(),
            )
            service.start_waiting_for_linuxcnc()
            assert connected.wait(THREAD_WAIT_TIMEOUT)

        assert unrecoverable_reports == []
        assert len(start_attempts) == failed_starts_before_success + 1
        assert process_exists(service._command_channel.process_id)


    def test_helper_that_never_starts_is_reported_as_unrecoverable(
        self, service_module, make_service, helper_stand_in, monkeypatch
    ):
        monkeypatch.setattr(service_module, "INITIAL_RECONNECT_INTERVAL", 0.001)
        monkeypatch.setattr(service_module, "MAX_WAIT_FOR_LINUXCNC_INTERVAL", 0.001)
        helper_stand_in.set_behaviour("stat.poll", "raise_linuxcnc_error")
        reachability_answers = iter([False])
        unrecoverable_reports = []
        reported = threading.Event()

        def report(text):
            unrecoverable_reports.append(text)
            reported.set()

        start_attempts = []
        real_start = HelperCommandChannel.start

        def start_and_count(channel):
            start_attempts.append(channel)
            real_start(channel)

        with patch.object(
            service_module.LinuxCNCServiceServicer, "_linuxcnc_is_reachable",
            side_effect=lambda: next(reachability_answers, True),
        ), patch.object(HelperCommandChannel, "start", start_and_count):
            service = make_service(
                command_helper=True, require_linuxcnc=False, on_unrecoverable=report
            )
            service.start_waiting_for_linuxcnc()
            assert reported.wait(THREAD_WAIT_TIMEOUT)
            service._waiting_thread.join(THREAD_WAIT_TIMEOUT)

        assert len(start_attempts) == service_module.MAX_HELPER_START_FAILURES_AFTER_GOOD_PROBE
        assert len(unrecoverable_reports) == 1
        assert "command helper process could not be started" in unrecoverable_reports[0]
        assert "cannot send commands" in unrecoverable_reports[0]
        assert not service._connected


class TestConstruction:
    def test_helper_that_fails_after_a_good_probe_leaves_the_servicer_waiting(
        self, service_module, make_service, helper_stand_in
    ):
        """
        LinuxCNC went away between the probe and the helper's own check.
        Only the helper tried, so this process can wait and connect later.
        """
        helper_stand_in.set_behaviour("stat.poll", "raise_linuxcnc_error")
        with patch.object(
            service_module.LinuxCNCServiceServicer, "_linuxcnc_is_reachable",
            return_value=True,
        ):
            service = make_service(command_helper=True, require_linuxcnc=False)

        assert not service._connected
        assert service._command_channel is None

    def test_with_require_linuxcnc_the_failed_helper_start_still_raises(
        self, make_service, helper_stand_in
    ):
        helper_stand_in.set_behaviour("stat.poll", "raise_linuxcnc_error")

        with pytest.raises(CommandNotHandedOver):
            make_service(command_helper=True, require_linuxcnc=True)

    def test_failure_after_the_connect_ends_the_helper(self, service_module):
        """Nobody gets the half-built servicer, so it cleans up itself."""
        started_process_ids = []
        real_start = HelperCommandChannel.start

        def start_and_remember(channel):
            real_start(channel)
            started_process_ids.append(channel.process_id)

        with patch.object(HelperCommandChannel, "start", start_and_remember), \
                patch.object(
                    service_module.ErrorBroker, "start",
                    side_effect=RuntimeError("can't start new thread"),
                ):
            with pytest.raises(RuntimeError, match="can't start new thread"):
                service_module.LinuxCNCServiceServicer(
                    command_helper=True, error_channel_mode="always"
                )

        assert len(started_process_ids) == 1
        assert not process_exists(started_process_ids[0])


class TestHelperLoss:
    def test_unexpected_failure_while_waiting_for_the_reply_counts_as_a_loss(
        self, make_channel, helper_stand_in, worker_threads
    ):
        """Whatever goes wrong after the hand-over, the command may have been sent."""
        channel = make_channel()
        lost_process_id = channel.process_id
        channel.begin_command()

        real_read_reply = command_helper._HelperProcess.read_reply

        def reply_read_fails(process, timeout):
            # The reply's read; the "started" line is read as usual.
            if timeout == command_helper.HELPER_REPLY_TIMEOUT:
                raise ValueError("filedescriptor out of range")
            return real_read_reply(process, timeout)

        with patch.object(command_helper._HelperProcess, "read_reply", reply_read_fails):
            with pytest.raises(CommandHelperLost, match="may have been sent"):
                channel.mode(3)

        assert channel.helper_was_lost is True
        assert not process_exists(lost_process_id)
        # Nothing is left marked as in a call: close() can end the next helper.
        channel.restart_if_lost()
        restarted_process_id = channel.process_id
        channel.close()
        assert not process_exists(restarted_process_id)

    def test_helper_lost_with_a_command_is_replaced_at_once(
        self, make_service, helper_stand_in, worker_threads
    ):
        connection_changes = []
        service = make_service(
            command_helper=True, on_connection_change=connection_changes.append
        )
        lost_process_id = service._command_channel.process_id
        helper_stand_in.set_behaviour("mode", "block")
        send = worker_threads.submit(service.SendCommand, mode_command(), active_context())
        helper_stand_in.wait_until_entered()
        os.kill(lost_process_id, signal.SIGKILL)
        send.result(timeout=THREAD_WAIT_TIMEOUT)

        # Replaced before SendCommand returned, so the next command (which
        # may be a stop) does not wait for a start.
        new_process_id = service._command_channel.process_id
        assert new_process_id not in (None, lost_process_id)
        # The connection to LinuxCNC is what it was: health does not change.
        assert connection_changes == [True]
        assert service._connected

        response = service.SendCommand(feedrate_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert response.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        assert helper_stand_in.process_ids() == [lost_process_id, new_process_id]

    def test_stop_behind_a_lost_command_does_not_wait_for_the_replacement(
        self, helper_service, helper_stand_in, worker_threads
    ):
        """
        The replacement is started after the command lock is given back. A
        stop queued meanwhile takes its turn and gets a helper of its own.
        """
        replacement_may_start = threading.Event()
        helper_was_killed = threading.Event()
        lock_held_during_restart = []
        real_restart_if_lost = HelperCommandChannel.restart_if_lost

        def restart_later(channel, **restart_options):
            # Only the restart after the loss (the lost command's own) is
            # held back; the call each command makes before its turn, and
            # anything after, goes through.
            if helper_was_killed.is_set() and not lock_held_during_restart:
                lock_held_during_restart.append(helper_service._command_lock._is_owned())
                replacement_may_start.wait(THREAD_WAIT_TIMEOUT)
            real_restart_if_lost(channel, **restart_options)

        helper_stand_in.set_behaviour("mode", "block")
        with patch.object(HelperCommandChannel, "restart_if_lost", restart_later):
            lost_send = worker_threads.submit(
                helper_service.SendCommand, mode_command(), active_context()
            )
            helper_stand_in.wait_until_entered()
            helper_was_killed.set()
            os.kill(helper_service._command_channel.process_id, signal.SIGKILL)

            stop = worker_threads.submit(
                helper_service.SendCommand, estop_command(), active_context()
            ).result(timeout=THREAD_WAIT_TIMEOUT)

            assert stop.status == linuxcnc_pb2.RCS_DONE
            assert not lost_send.done()  # still in its (held back) restart
            replacement_may_start.set()
            assert lost_send.result(timeout=THREAD_WAIT_TIMEOUT).error_message == (
                COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE
            )

        assert lock_held_during_restart[0] is False
        assert [name for name, _ in helper_stand_in.calls()] == ["mode", "state"]

    def test_loss_during_the_first_message_leaves_the_previous_record(
        self, helper_service, helper_stand_in, worker_threads
    ):
        earlier = helper_service.SendCommand(feedrate_command(), active_context())
        helper_stand_in.set_behaviour("mist", "block")
        send = worker_threads.submit(
            helper_service.SendCommand, coolant_command(), active_context()
        )
        helper_stand_in.wait_until_entered()
        helper_stand_in.release("exit")

        response = send.result(timeout=THREAD_WAIT_TIMEOUT)

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE
        assert not response.not_sent
        assert not response.HasField("linuxcnc_serial")
        assert helper_service._latest_dispatch_record.linuxcnc_serial == earlier.linuxcnc_serial
        assert list(helper_service._issued_linuxcnc_serials) == [earlier.linuxcnc_serial]

    def test_loss_during_a_later_message_records_the_message_that_went_out(
        self, helper_service, helper_stand_in, worker_threads, mock_linuxcnc_stat
    ):
        """
        Coolant: mist is answered (serial 101), then the helper is lost
        during flood. Mist went out, so it is what WaitComplete waits on.
        """
        helper_stand_in.set_behaviour("flood", "block")
        send = worker_threads.submit(
            helper_service.SendCommand, coolant_command(), active_context()
        )
        assert helper_stand_in.wait_until_entered() == "flood"
        helper_stand_in.release("exit")

        response = send.result(timeout=THREAD_WAIT_TIMEOUT)

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE
        assert not response.not_sent
        assert not response.HasField("linuxcnc_serial")
        assert [name for name, _ in helper_stand_in.calls()] == ["mist", "flood"]
        mist_serial = FIRST_STAND_IN_SERIAL
        # The serial kept across the loss is the mist message's, not the
        # replacement helper's own starting value.
        assert helper_service._command_channel.serial == mist_serial
        assert helper_service._latest_dispatch_record.linuxcnc_serial == mist_serial
        assert list(helper_service._issued_linuxcnc_serials) == [mist_serial]
        mock_linuxcnc_stat.echo_serial_number = mist_serial + 1
        targeted = helper_service.WaitComplete(
            linuxcnc_pb2.WaitCompleteRequest(timeout=5, linuxcnc_serial=mist_serial),
            active_context(),
        )
        assert targeted.status == linuxcnc_pb2.RCS_DONE

    def test_serial_baseline_is_right_after_a_helper_was_replaced(
        self, helper_service, helper_stand_in
    ):
        """
        A new helper's command.serial starts at 0. A write LinuxCNC does
        not take through it must still be seen as not taken, and one it
        takes as taken.
        """
        assert helper_service.SendCommand(mode_command(), active_context()).status == (
            linuxcnc_pb2.RCS_DONE
        )
        os.kill(helper_service._command_channel.process_id, signal.SIGKILL)
        helper_service._command_channel._process._popen.wait(timeout=THREAD_WAIT_TIMEOUT)
        helper_stand_in.set_behaviour("feedrate", "write_fails")

        refused = helper_service.SendCommand(feedrate_command(), active_context())
        taken = helper_service.SendCommand(mode_command(), active_context())

        assert refused.status == linuxcnc_pb2.RCS_ERROR
        assert refused.not_sent
        assert taken.status == linuxcnc_pb2.RCS_DONE
        assert taken.linuxcnc_serial == FIRST_STAND_IN_SERIAL + 1

    def test_helper_that_died_while_idle_costs_no_command(
        self, helper_service, helper_stand_in
    ):
        lost_process_id = helper_service._command_channel.process_id
        os.kill(lost_process_id, signal.SIGKILL)
        helper_service._command_channel._process._popen.wait(timeout=THREAD_WAIT_TIMEOUT)

        response = helper_service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert helper_stand_in.calls() == [("mode", [3])]
        assert helper_stand_in.process_ids() != [lost_process_id]


class TestShutdown:
    def test_close_is_bounded_while_a_send_is_blocked_and_leaves_no_process(
        self, helper_service, helper_stand_in, worker_threads
    ):
        helper_stand_in.set_behaviour("mode", "block")
        helper_process_id = helper_service._command_channel.process_id
        send = worker_threads.submit(
            helper_service.SendCommand, mode_command(), active_context()
        )
        helper_stand_in.wait_until_entered()

        # Returns although the send, and with it the command lock, is stuck.
        worker_threads.submit(helper_service.close).result(timeout=THREAD_WAIT_TIMEOUT)

        assert not send.done()
        assert process_exists(helper_process_id)
        helper_stand_in.release()
        response = send.result(timeout=THREAD_WAIT_TIMEOUT)
        # The command that was under way is answered as usual.
        assert response.status == linuxcnc_pb2.RCS_DONE
        assert response.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        assert not process_exists(helper_process_id)
        assert helper_service._command_channel.process_id is None

    def test_stop_flag_is_checked_after_the_helper_is_ready(
        self, helper_service, helper_stand_in, service_module
    ):
        """Starting a replacement helper takes time; close() can come meanwhile."""
        real_begin_command = HelperCommandChannel.begin_command

        def begin_command_and_meanwhile_stop(channel, **begin_arguments):
            real_begin_command(channel, **begin_arguments)
            helper_service._stop_requested.set()  # what close() does first

        with patch.object(
            HelperCommandChannel, "begin_command", begin_command_and_meanwhile_stop
        ):
            refused = helper_service.SendCommand(mode_command(), active_context())
            stop = helper_service.SendCommand(estop_command(), active_context())

        assert refused.error_message == service_module.SERVER_SHUTTING_DOWN_MESSAGE
        assert refused.not_sent
        assert stop.status == linuxcnc_pb2.RCS_DONE
        assert [method_name for method_name, _ in helper_stand_in.calls()] == ["state"]

    def test_close_ends_the_idle_helper(self, helper_service):
        helper_process_id = helper_service._command_channel.process_id

        helper_service.close()

        assert not process_exists(helper_process_id)

    def test_stop_is_still_sent_after_close_and_leaves_no_process(
        self, helper_service, helper_stand_in, service_module
    ):
        helper_service.close()

        refused = helper_service.SendCommand(mode_command(), active_context())
        stop = helper_service.SendCommand(estop_command(), active_context())

        assert refused.error_message == service_module.SERVER_SHUTTING_DOWN_MESSAGE
        assert refused.not_sent
        assert stop.status == linuxcnc_pb2.RCS_DONE
        assert [method_name for method_name, _ in helper_stand_in.calls()] == ["state"]
        assert not process_exists(helper_stand_in.process_ids()[0])
        assert helper_service._command_channel.process_id is None

    def test_rest_of_a_command_is_not_sent_when_close_comes_between_its_messages(
        self, helper_service, helper_stand_in, worker_threads
    ):
        """No helper with the status check is started after close()."""
        helper_stand_in.set_behaviour("mist", "block")
        send = worker_threads.submit(
            helper_service.SendCommand, coolant_command(), active_context()
        )
        helper_stand_in.wait_until_entered()
        helper_service.close()
        helper_stand_in.release()

        response = send.result(timeout=THREAD_WAIT_TIMEOUT)

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert not response.not_sent
        assert [method_name for method_name, _ in helper_stand_in.calls()] == ["mist"]
        assert helper_service._latest_dispatch_record.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        assert not any(
            process_exists(process_id) for process_id in helper_stand_in.process_ids()
        )


class TestServerOption:
    """create_server sends through the helper unless told otherwise."""

    @pytest.fixture
    def server_module(self, service_module, mock_hal_module):
        with patch.dict(sys.modules, {"hal": mock_hal_module}):
            sys.modules.pop("linuxcnc_grpc.server", None)
            sys.modules.pop("linuxcnc_grpc.hal_service", None)
            server_module = importlib.import_module("linuxcnc_grpc.server")
            with patch.object(
                service_module.LinuxCNCServiceServicer, "_linuxcnc_is_reachable",
                return_value=True,
            ):
                yield server_module
        sys.modules.pop("linuxcnc_grpc.server", None)
        sys.modules.pop("linuxcnc_grpc.hal_service", None)

    @staticmethod
    def _servicer_built_by(server_module, **create_server_arguments):
        built_servicers = []
        real_servicer_class = server_module.LinuxCNCServiceServicer

        def build_and_remember(**servicer_arguments):
            servicer = real_servicer_class(**servicer_arguments)
            built_servicers.append(servicer)
            return servicer

        with patch.object(server_module, "LinuxCNCServiceServicer", build_and_remember):
            server = server_module.create_server(
                host="127.0.0.1", port=0, error_channel_mode="off", **create_server_arguments
            )
        return server, built_servicers[0]

    def test_helper_is_the_default(self, server_module):
        server, servicer = self._servicer_built_by(server_module)
        try:
            server.start()
            assert isinstance(servicer._command_channel, HelperCommandChannel)
            helper_process_id = servicer._command_channel.process_id
            assert process_exists(helper_process_id)
        finally:
            server.stop(grace=None).wait(THREAD_WAIT_TIMEOUT)
        # Stopping the server ends the helper.
        assert not process_exists(helper_process_id)

    def test_opt_out_sends_in_process_and_starts_no_helper(
        self, server_module, helper_stand_in
    ):
        with patch.object(HelperCommandChannel, "start") as helper_start:
            server, servicer = self._servicer_built_by(server_module, command_helper=False)
        try:
            server.start()
            assert isinstance(servicer._command_channel, InProcessCommand)
            helper_start.assert_not_called()
        finally:
            server.stop(grace=None).wait(THREAD_WAIT_TIMEOUT)

    @pytest.mark.parametrize(
        "arguments, expected_command_helper",
        [([], True), (["--in-process-commands"], False)],
    )
    def test_command_line_flag(self, server_module, arguments, expected_command_helper):
        with patch.object(sys, "argv", ["linuxcnc-grpc", *arguments]), \
                patch.object(server_module, "serve") as serve:
            server_module.main()

        assert serve.call_args.kwargs["command_helper"] is expected_command_helper


class TestNotConnectedReason:
    """UNAVAILABLE for "not connected" carries trailing metadata saying so."""

    @pytest.fixture
    def stub_of_a_disconnected_server(self, service_module):
        with patch.object(
            service_module.LinuxCNCServiceServicer, "_linuxcnc_is_reachable",
            return_value=False,
        ):
            servicer = service_module.LinuxCNCServiceServicer(
                require_linuxcnc=False, error_channel_mode="off"
            )
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
        linuxcnc_pb2_grpc.add_LinuxCNCServiceServicer_to_server(servicer, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        try:
            yield linuxcnc_pb2_grpc.LinuxCNCServiceStub(channel)
        finally:
            channel.close()
            server.stop(grace=None).wait(THREAD_WAIT_TIMEOUT)
            servicer.close()

    @pytest.mark.parametrize(
        "rpc_name, request_message",
        [
            ("GetStatus", linuxcnc_pb2.GetStatusRequest()),
            ("SendCommand", mode_command()),
            ("WaitComplete", linuxcnc_pb2.WaitCompleteRequest(timeout=1)),
            ("GetMachineConfig", linuxcnc_pb2.GetMachineConfigRequest()),
        ],
    )
    def test_unary_rpc(
        self, stub_of_a_disconnected_server, service_module, rpc_name, request_message
    ):
        with pytest.raises(grpc.RpcError) as rpc_error:
            getattr(stub_of_a_disconnected_server, rpc_name)(request_message, timeout=10)

        assert rpc_error.value.code() == grpc.StatusCode.UNAVAILABLE
        assert rpc_error.value.details() == (
            "LinuxCNC is not running, or the server has not connected to it yet"
        )
        assert (
            service_module.REASON_METADATA_KEY, service_module.REASON_NOT_CONNECTED
        ) in rpc_error.value.trailing_metadata()
        assert service_module.REASON_METADATA_KEY == "linuxcnc-grpc-reason"
        assert service_module.REASON_NOT_CONNECTED == "not-connected"

    def test_stream(self, stub_of_a_disconnected_server):
        with pytest.raises(grpc.RpcError) as rpc_error:
            list(stub_of_a_disconnected_server.StreamStatus(
                linuxcnc_pb2.StreamStatusRequest(), timeout=10
            ))

        assert rpc_error.value.code() == grpc.StatusCode.UNAVAILABLE
        assert ("linuxcnc-grpc-reason", "not-connected") in rpc_error.value.trailing_metadata()

    def test_other_failures_carry_no_reason(self, stub_of_a_disconnected_server):
        """The key marks one condition; an unrelated error must not have it."""
        with pytest.raises(grpc.RpcError) as rpc_error:
            stub_of_a_disconnected_server.ReadFile(
                linuxcnc_pb2.ReadFileRequest(filename="../outside.ngc"), timeout=10
            )

        assert rpc_error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
        assert "linuxcnc-grpc-reason" not in dict(rpc_error.value.trailing_metadata())


# =============================================================================
# A LinuxCNC that is gone: counting taken messages, the status check, and
# what the servicer does once it finds the LinuxCNC it is attached to gone
# =============================================================================


def kill_the_helper(service):
    """End the servicer's helper process now, as a crash would."""
    helper_process = service._command_channel._process
    os.kill(helper_process.process_id, signal.SIGKILL)
    helper_process._popen.wait(timeout=THREAD_WAIT_TIMEOUT)


class TestMessagesTaken:
    """Whether a command reached LinuxCNC is counted, not read off the serial."""

    def test_channel_counts_the_messages_of_the_current_command(
        self, make_channel, helper_stand_in
    ):
        channel = make_channel()
        channel.begin_command()
        channel.mode(3)
        channel.jog(1, False, 0, 2.5)
        assert channel.messages_taken == 2

        channel.begin_command()
        assert channel.messages_taken == 0
        helper_stand_in.set_behaviour("feedrate", "write_fails")
        channel.feedrate(0.5)
        assert channel.messages_taken == 0

    def test_the_helper_that_answered_is_recorded_not_the_one_held_after(
        self, make_channel, helper_stand_in
    ):
        """
        A stop's own helper skips the status check, and a checked helper is
        not confirmed until a shared memory check made after its start
        passed, so a message either wrote is not claimed for the connection
        (CommandResponse.connection_id). That is recorded from the process
        that answered: a checked helper put on the channel afterwards
        (restart_if_lost from another command's preparation) does not change
        it.
        """
        channel = make_channel()
        channel.begin_command()
        channel.mode(3)
        assert channel.last_message_taken_through_unverified_helper is True

        channel.confirm_attachment(channel.helper_for_an_attachment_check())
        channel.begin_command()
        channel.mode(2)
        assert channel.last_message_taken_through_unverified_helper is False

        with channel._process_lock:
            checked_helper, channel._process = channel._process, None
        channel.begin_command(for_a_stop=True)
        channel.abort()
        assert channel.last_message_taken_through_unverified_helper is True

        stop_helper = channel.detach_helper_started_for_a_stop()
        assert stop_helper is not None
        with channel._process_lock:
            channel._process = checked_helper
        assert channel.last_message_taken_through_unverified_helper is True
        channel.reap_detached_helper(stop_helper)

        channel.begin_command()
        assert channel.last_message_taken_through_unverified_helper is False
        channel.mode(1)
        assert channel.last_message_taken_through_unverified_helper is False

    def test_serial_equal_to_the_previous_one_from_a_new_helper_is_taken(
        self, helper_service, helper_stand_in, mock_linuxcnc_stat
    ):
        """
        After a LinuxCNC restart a new helper can be given the very serial the
        channel had: LinuxCNC counts from the start again. Compared with the
        serial before the send, the command looked as if nothing was taken
        and was refused with not_sent, although LinuxCNC carried it out.
        """
        first = helper_service.SendCommand(mode_command(), active_context())
        assert first.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        kill_the_helper(helper_service)
        helper_stand_in.set_last_serial(FIRST_STAND_IN_SERIAL - 1)

        response = helper_service.SendCommand(feedrate_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert response.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        assert not response.not_sent
        assert len(set(helper_stand_in.process_ids())) == 2
        assert helper_service._latest_dispatch_record.linuxcnc_serial == FIRST_STAND_IN_SERIAL

    def test_part_sent_command_through_a_new_helper_is_recorded(
        self, helper_service, helper_stand_in
    ):
        """
        Coolant through a new helper whose mist gets the channel's previous
        serial, then flood fails. Mist went out, so the command is not
        "not sent" and mist is what WaitComplete waits on.
        """
        helper_service.SendCommand(mode_command(), active_context())
        kill_the_helper(helper_service)
        helper_stand_in.set_last_serial(FIRST_STAND_IN_SERIAL - 1)
        helper_stand_in.set_behaviour("flood", "raise_linuxcnc_error")
        helper_service._latest_dispatch_record = None

        response = helper_service.SendCommand(coolant_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert not response.not_sent
        assert helper_service._latest_dispatch_record.linuxcnc_serial == FIRST_STAND_IN_SERIAL

    def test_helper_that_dies_between_two_messages_leaves_the_rest_unsent(
        self, helper_service, helper_stand_in
    ):
        """
        The helper dies after mist was answered. Flood is not sent: a
        command that is not a stop starts no helper while it holds the turn.
        Mist was taken, so it is what a WaitComplete now follows.
        """
        helper_service.SendCommand(mode_command(), active_context())
        channel = helper_service._command_channel
        forward_to_the_helper = channel._forward

        def forward_then_kill_after_mist(method_name, arguments):
            forward_to_the_helper(method_name, arguments)
            if method_name == "mist":
                kill_the_helper(helper_service)

        with patch.object(channel, "_forward", forward_then_kill_after_mist):
            response = helper_service.SendCommand(coolant_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert "No command helper process" in response.error_message
        assert not response.not_sent
        assert [name for name, _ in helper_stand_in.calls()] == ["mode", "mist"]
        assert helper_service._latest_dispatch_record.linuxcnc_serial == (
            FIRST_STAND_IN_SERIAL + 1
        )
        # Replaced after the turn was given back, for the next command.
        assert channel.has_running_helper()

    def test_nothing_taken_is_still_refused_through_a_new_helper(
        self, helper_service, helper_stand_in
    ):
        helper_service.SendCommand(mode_command(), active_context())
        kill_the_helper(helper_service)
        helper_stand_in.set_behaviour("feedrate", "write_fails")

        response = helper_service.SendCommand(feedrate_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.not_sent
        assert response.error_message == (
            "The command was not accepted by LinuxCNC: the write to its command "
            "channel failed, so nothing was sent"
        )


@pytest.fixture
def unrecoverable_reports():
    """An on_unrecoverable listener that records its calls and their threads."""

    class Reports:
        def __init__(self):
            self.texts = []
            self.threads = []
            self.arrived = threading.Event()

        def __call__(self, error_text):
            self.texts.append(error_text)
            self.threads.append(threading.current_thread())
            self.arrived.set()

    return Reports()


class TestStatusFromAnotherLinuxCNC:
    """
    On one LinuxCNC the echo serial read before a send is behind the serial
    the send gets. If it is not, the status is another LinuxCNC's.
    """

    @pytest.mark.parametrize("echo_serial_before", [FIRST_STAND_IN_SERIAL, FIRST_STAND_IN_SERIAL + 3])
    def test_echo_at_or_past_the_new_serial_before_the_send(
        self, make_service, mock_linuxcnc_stat, unrecoverable_reports, echo_serial_before, caplog
    ):
        """Measured: a stale status with echo 9 while the new LinuxCNC gave serial 3."""
        service = make_service(command_helper=True, on_unrecoverable=unrecoverable_reports)
        read_status_once(service, mock_linuxcnc_stat, echo_serial_before)

        with caplog.at_level("ERROR"):
            response = service.SendCommand(mode_command(), active_context())

        # Dispatched: LinuxCNC took it, the serial says which message it was.
        assert response.status == linuxcnc_pb2.RCS_DONE
        assert response.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        # But nothing the status says can be trusted about it.
        assert not response.HasField("acknowledged")
        assert FIRST_STAND_IN_SERIAL not in service._issued_linuxcnc_serials
        assert f"had already echoed serial {echo_serial_before}" in caplog.text
        assert service._linuxcnc_gone_reason is not None
        assert unrecoverable_reports.arrived.wait(THREAD_WAIT_TIMEOUT)
        assert "is gone" in unrecoverable_reports.texts[0]

    def test_targeted_wait_on_that_serial_does_not_answer_from_the_status(
        self, make_service, mock_linuxcnc_stat
    ):
        service = make_service(command_helper=True)
        read_status_once(service, mock_linuxcnc_stat, FIRST_STAND_IN_SERIAL + 3)
        response = service.SendCommand(mode_command(), active_context())
        context = active_context()

        service.WaitComplete(
            linuxcnc_pb2.WaitCompleteRequest(timeout=1, linuxcnc_serial=response.linuxcnc_serial),
            context,
        )

        context.set_trailing_metadata.assert_called_once_with(
            (("linuxcnc-grpc-reason", "linuxcnc-gone"),)
        )
        context.abort.assert_called_once()
        assert context.abort.call_args.args[0] == grpc.StatusCode.UNAVAILABLE

    def test_echo_just_behind_the_serial_across_the_wrap_is_consistent(
        self, make_service, mock_linuxcnc_stat
    ):
        """The counter wrapped from 2**31 - 1 to -2**31 between the two."""
        service = make_service()
        service._command_channel.serial = -(2**31) - 1  # the command gets -2**31
        read_status_once(service, mock_linuxcnc_stat, 2**31 - 1)
        echo_serials_on_successive_polls(mock_linuxcnc_stat, -(2**31))

        response = service.SendCommand(mode_command(), active_context())

        assert response.linuxcnc_serial == -(2**31)
        assert response.acknowledged is True
        assert service._linuxcnc_gone_reason is None

    def test_failed_poll_before_the_send_does_not_stop_the_command(
        self, make_service, mock_linuxcnc_stat
    ):
        """A stop must go out even when the status cannot be read."""
        service = make_service()
        mock_linuxcnc_stat.poll.side_effect = SystemError("returned NULL without setting")

        response = service.SendCommand(estop_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert service._command_channel.calls == [("state", (service_linuxcnc_estop(service),))]
        assert not response.HasField("acknowledged")
        assert service._linuxcnc_gone_reason is None


def service_linuxcnc_estop(service):
    """The linuxcnc.STATE_ESTOP the servicer's module passes on."""
    return sys.modules["linuxcnc_grpc.linuxcnc_service"].linuxcnc.STATE_ESTOP


class TestLinuxCNCGone:
    """What the servicer does once the LinuxCNC it is attached to is gone."""

    def test_status_poll_failures_declare_it_gone_at_the_limit(
        self, make_service, service_module, mock_linuxcnc_stat, unrecoverable_reports
    ):
        service = make_service(on_unrecoverable=unrecoverable_reports)
        mock_linuxcnc_stat.poll.side_effect = SystemError("returned NULL without setting")
        limit = service_module.MAX_CONSECUTIVE_STATUS_POLL_FAILURES

        with patch.object(service_module, "MIN_STATUS_POLL_FAILURE_SPAN", 0):
            for _ in range(limit - 1):
                service.GetStatus(linuxcnc_pb2.GetStatusRequest(), active_context())
            assert service._linuxcnc_gone_reason is None
            service.GetStatus(linuxcnc_pb2.GetStatusRequest(), active_context())

        assert f"failed {limit} times in a row" in service._linuxcnc_gone_reason
        assert "SystemError" in service._linuxcnc_gone_reason
        assert unrecoverable_reports.arrived.wait(THREAD_WAIT_TIMEOUT)

    def test_failures_must_also_span_the_minimum_time(
        self, make_service, service_module, mock_linuxcnc_stat
    ):
        """Many failures within a moment are not enough."""
        service = make_service()
        mock_linuxcnc_stat.poll.side_effect = SystemError("returned NULL without setting")

        with patch.object(service_module, "MIN_STATUS_POLL_FAILURE_SPAN", 3600):
            for _ in range(service_module.MAX_CONSECUTIVE_STATUS_POLL_FAILURES * 3):
                service.GetStatus(linuxcnc_pb2.GetStatusRequest(), active_context())

        assert service._linuxcnc_gone_reason is None

    def test_a_successful_poll_starts_the_count_again(
        self, make_service, service_module, mock_linuxcnc_stat
    ):
        service = make_service()
        limit = service_module.MAX_CONSECUTIVE_STATUS_POLL_FAILURES
        with patch.object(service_module, "MIN_STATUS_POLL_FAILURE_SPAN", 0):
            for _ in range(3):
                mock_linuxcnc_stat.poll.side_effect = SystemError("odd")
                for _ in range(limit - 1):
                    service.GetStatus(linuxcnc_pb2.GetStatusRequest(), active_context())
                mock_linuxcnc_stat.poll.side_effect = None
                service.GetStatus(linuxcnc_pb2.GetStatusRequest(), active_context())

        assert service._linuxcnc_gone_reason is None

    def test_linuxcnc_error_and_mapper_failures_do_not_count(
        self, make_service, service_module, mock_linuxcnc_stat, mock_linuxcnc_module
    ):
        """linuxcnc.error has its own reconnect path; a mapper failure is not the channel's."""
        service = make_service()
        limit = service_module.MAX_CONSECUTIVE_STATUS_POLL_FAILURES
        with patch.object(service_module, "MIN_STATUS_POLL_FAILURE_SPAN", 0), \
                patch.object(service, "_reconnect", return_value=False):
            mock_linuxcnc_stat.poll.side_effect = mock_linuxcnc_module.error("gone")
            for _ in range(limit * 2):
                service.GetStatus(linuxcnc_pb2.GetStatusRequest(), active_context())
            mock_linuxcnc_stat.poll.side_effect = None
            with patch.object(
                service_module.LinuxCNCMapper, "map_to_proto",
                side_effect=ValueError("odd value"),
            ):
                for _ in range(limit * 2):
                    service.GetStatus(linuxcnc_pb2.GetStatusRequest(), active_context())

        assert service._linuxcnc_gone_reason is None

    def test_reported_once_from_another_thread_with_no_lock_held(
        self, make_service, unrecoverable_reports
    ):
        service = make_service(on_unrecoverable=unrecoverable_reports)
        lock_was_free = []
        recording_listener = unrecoverable_reports.__call__

        def listener_that_checks_the_lock(error_text):
            lock_was_free.append(service._lock.acquire(blocking=False))
            if lock_was_free[-1]:
                service._lock.release()
            recording_listener(error_text)

        service._on_unrecoverable = listener_that_checks_the_lock
        with service._lock, service._command_lock:
            service._declare_linuxcnc_gone("first")
            service._declare_linuxcnc_gone("second")
            assert unrecoverable_reports.arrived.wait(THREAD_WAIT_TIMEOUT)

        assert unrecoverable_reports.texts == [
            "the LinuxCNC this server was attached to is gone: first"
        ]
        assert unrecoverable_reports.threads[0] is not threading.current_thread()
        assert lock_was_free == [False]  # this thread held it; the listener did not wait
        assert service._linuxcnc_gone_reason == "first"

    def test_health_is_told_and_nothing_connects_again(self, make_service, service_module):
        connection_changes = []
        service = make_service(on_connection_change=connection_changes.append)
        connection_changes.clear()
        generation = service._connection_generation

        service._declare_linuxcnc_gone("test")

        assert connection_changes == [False]
        assert service._connect() is False
        assert service._reconnect() is False
        assert service._connection_generation == generation
        assert service._poll_error_channel() is None
        assert service.GetServerInfo(
            linuxcnc_pb2.GetServerInfoRequest(), active_context()
        ).linuxcnc_connected is False

    def test_in_process_every_command_is_refused_stops_too(self, make_service):
        """The only command channel is attached to the LinuxCNC that is gone."""
        service = make_service()
        service._declare_linuxcnc_gone("test")

        for command in (mode_command(), estop_command()):
            refused_context = active_context()
            service.SendCommand(command, refused_context)
            refused_context.abort.assert_called_once()
            assert refused_context.abort.call_args.args[0] == grpc.StatusCode.UNAVAILABLE
        assert service._command_channel.calls == []

    def test_through_the_helper_a_stop_goes_out_through_a_new_helper(
        self, helper_service, helper_stand_in
    ):
        """
        The helper there was may be attached to the LinuxCNC that is gone. A
        stop gets a helper started for it, which attaches to the LinuxCNC
        running now; every other command is refused.
        """
        helper_service.SendCommand(mode_command(), active_context())
        old_helper_process_id = helper_service._command_channel.process_id
        helper_service._declare_linuxcnc_gone("test")
        refused_context = active_context()

        helper_service.SendCommand(feedrate_command(), refused_context)
        stop = helper_service.SendCommand(estop_command(), active_context())

        refused_context.abort.assert_called_once()
        assert refused_context.abort.call_args.args[0] == grpc.StatusCode.UNAVAILABLE
        assert [name for name, _ in helper_stand_in.calls()] == ["mode", "state"]
        mode_process_id, stop_process_id = helper_stand_in.process_ids()
        assert mode_process_id == old_helper_process_id
        assert stop_process_id != old_helper_process_id
        assert not process_exists(old_helper_process_id)
        assert not process_exists(stop_process_id)  # ended after the call
        assert stop.status == linuxcnc_pb2.RCS_DONE
        assert stop.linuxcnc_serial == FIRST_STAND_IN_SERIAL + 1
        assert not stop.HasField("acknowledged")
        assert stop.linuxcnc_serial not in helper_service._issued_linuxcnc_serials

    def test_stop_with_no_linuxcnc_to_reach_is_not_sent(
        self, helper_service, helper_stand_in, service_module
    ):
        """
        A helper started for a stop makes no status check, and with no
        LinuxCNC running its command channel still opens (measured); the
        write is not taken (the serial does not move): not written.
        """
        helper_service._declare_linuxcnc_gone("test")
        helper_stand_in.set_behaviour("stat.poll", "raise_linuxcnc_error")
        helper_stand_in.set_behaviour("state", "write_fails")

        stop = helper_service.SendCommand(estop_command(), active_context())

        assert stop.status == linuxcnc_pb2.RCS_ERROR
        assert stop.not_sent
        assert stop.error_message == service_module.COMMAND_NOT_ACCEPTED_MESSAGE

    def test_stop_whose_helper_cannot_open_its_channel_is_not_sent(
        self, helper_service, helper_stand_in
    ):
        """A command channel that cannot be opened at all: the helper is not ready."""
        helper_service._declare_linuxcnc_gone("test")
        helper_stand_in.set_behaviour("command", "raise_linuxcnc_error")

        stop = helper_service.SendCommand(estop_command(), active_context())

        assert stop.status == linuxcnc_pb2.RCS_ERROR
        assert stop.not_sent
        assert helper_stand_in.calls() == []

    def test_command_waiting_for_its_turn_is_not_sent_once_gone(
        self, helper_service, helper_stand_in, worker_threads, service_module
    ):
        helper_stand_in.set_behaviour("mode", "block")
        blocked = worker_threads.submit(
            helper_service.SendCommand, mode_command(), active_context()
        )
        assert helper_stand_in.wait_until_entered() == "mode"
        waiting = worker_threads.submit(
            helper_service.SendCommand, feedrate_command(), active_context()
        )
        helper_service._declare_linuxcnc_gone("test")
        helper_stand_in.release()

        assert blocked.result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE
        refused = waiting.result(timeout=THREAD_WAIT_TIMEOUT)
        assert refused.not_sent
        assert refused.error_message == service_module.LINUXCNC_GONE_MESSAGE
        assert [name for name, _ in helper_stand_in.calls()] == ["mode"]

    def test_wait_in_progress_answers_rcs_error(
        self, make_service, mock_linuxcnc_stat, worker_threads
    ):
        service = make_service()
        echo_serials_on_successive_polls(mock_linuxcnc_stat, 500, 500)
        sent = service.SendCommand(mode_command(), active_context())
        assert sent.acknowledged is False  # the wait below keeps polling
        wait = worker_threads.submit(
            service.WaitComplete,
            linuxcnc_pb2.WaitCompleteRequest(timeout=60, linuxcnc_serial=sent.linuxcnc_serial),
            active_context(),
        )

        service._declare_linuxcnc_gone("test")

        response = wait.result(timeout=THREAD_WAIT_TIMEOUT)
        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert "outcome of the awaited command is unknown" in response.error_message

    def test_removed_segments_found_before_a_command(self, make_service, service_module):
        service = make_service()
        with patch.object(
            service_module.linuxcnc_instance, "gone_linuxcnc_segments",
            return_value=[removed_linuxcnc_segment("key 0x000003ea, shmid 27: removed")],
        ):
            response = service.SendCommand(mode_command(), active_context())

        assert response.not_sent
        assert response.error_message == service_module.LINUXCNC_GONE_MESSAGE
        assert service._command_channel.calls == []
        assert "shmid 27: removed" in service._linuxcnc_gone_reason

    @pytest.mark.parametrize("segment_check_result", [[], None])
    def test_segments_that_exist_or_cannot_be_checked_change_nothing(
        self, make_service, service_module, segment_check_result
    ):
        service = make_service()
        with patch.object(
            service_module.linuxcnc_instance, "gone_linuxcnc_segments",
            return_value=segment_check_result,
        ):
            response = service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert service._linuxcnc_gone_reason is None

    def test_connect_fails_when_only_the_first_poll_succeeds(
        self, make_service, mock_linuxcnc_stat
    ):
        """
        A process whose first poll came before LinuxCNC's tool table memory
        existed gets every later poll wrong; the connect polls twice, so it
        fails instead of publishing a status channel that never works.
        """
        service = make_service()
        generation = service._connection_generation
        mock_linuxcnc_stat.poll.side_effect = [None, SystemError("error return without exception set")]

        with pytest.raises(SystemError):
            service._connect()

        assert service._connection_generation == generation

    def test_connect_checks_the_segments_at_once(self, service_module):
        with patch.object(
            service_module.linuxcnc_instance, "gone_linuxcnc_segments",
            return_value=[removed_linuxcnc_segment("key 0x48414c32, shmid 24: removed")],
        ):
            service = service_module.LinuxCNCServiceServicer(error_channel_mode="off")
        try:
            assert "shmid 24: removed" in service._linuxcnc_gone_reason
        finally:
            service.close()

    def test_watch_thread_notices_removed_segments_with_no_rpc(
        self, make_service, service_module, unrecoverable_reports
    ):
        service = make_service(on_unrecoverable=unrecoverable_reports)
        segment_check_results = [[], [], [removed_linuxcnc_segment("key 0x000003ea, shmid 27: removed")]]

        def next_segment_check_result(linuxcnc_keys):
            return segment_check_results.pop(0) if len(segment_check_results) > 1 else (
                segment_check_results[0]
            )

        with patch.object(service_module, "LINUXCNC_INSTANCE_CHECK_INTERVAL", 0.01), \
                patch.object(
                    service_module.linuxcnc_instance, "gone_linuxcnc_segments",
                    side_effect=next_segment_check_result,
                ):
            service.start_watching_linuxcnc_instance()
            assert unrecoverable_reports.arrived.wait(THREAD_WAIT_TIMEOUT)
            service._instance_watch_thread.join(timeout=THREAD_WAIT_TIMEOUT)

        assert not service._instance_watch_thread.is_alive()
        assert "shmid 27: removed" in unrecoverable_reports.texts[0]

    def test_watch_thread_polls_the_status_with_no_rpc(
        self, make_service, service_module, mock_linuxcnc_stat, unrecoverable_reports
    ):
        """A status channel that fails for good is noticed by an idle server too."""
        service = make_service(on_unrecoverable=unrecoverable_reports)
        mock_linuxcnc_stat.poll.side_effect = SystemError("returned NULL without setting")

        with patch.object(service_module, "LINUXCNC_INSTANCE_CHECK_INTERVAL", 0.01), \
                patch.object(service_module, "MIN_STATUS_POLL_FAILURE_SPAN", 0), \
                patch.object(
                    service_module.linuxcnc_instance, "gone_linuxcnc_segments", return_value=None
                ):
            service.start_watching_linuxcnc_instance()
            assert unrecoverable_reports.arrived.wait(THREAD_WAIT_TIMEOUT)

        assert "status channel failed" in unrecoverable_reports.texts[0]

    def test_watch_thread_ends_at_close(self, make_service, service_module):
        service = make_service()
        with patch.object(
            service_module.linuxcnc_instance, "gone_linuxcnc_segments", return_value=[]
        ):
            service.start_watching_linuxcnc_instance()
            service.close()

        assert not service._instance_watch_thread.is_alive()
        assert service._linuxcnc_gone_reason is None


class TestLinuxCNCGoneReason:
    """Once LinuxCNC is found gone, UNAVAILABLE carries the linuxcnc-gone reason."""

    @pytest.fixture
    def stub_of_a_server_whose_linuxcnc_is_gone(self, service_module):
        servicer = service_module.LinuxCNCServiceServicer(error_channel_mode="off")
        servicer._declare_linuxcnc_gone("test")
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
        linuxcnc_pb2_grpc.add_LinuxCNCServiceServicer_to_server(servicer, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        try:
            yield linuxcnc_pb2_grpc.LinuxCNCServiceStub(channel)
        finally:
            channel.close()
            server.stop(grace=None).wait(THREAD_WAIT_TIMEOUT)
            servicer.close()

    @pytest.mark.parametrize(
        "rpc_name, request_message",
        [
            ("GetStatus", linuxcnc_pb2.GetStatusRequest()),
            ("SendCommand", mode_command()),
            ("WaitComplete", linuxcnc_pb2.WaitCompleteRequest(timeout=1)),
            ("GetMachineConfig", linuxcnc_pb2.GetMachineConfigRequest()),
            ("ResolveFile", linuxcnc_pb2.ResolveFileRequest(filename="part.ngc")),
        ],
    )
    def test_unary_rpc(
        self, stub_of_a_server_whose_linuxcnc_is_gone, service_module, rpc_name, request_message
    ):
        with pytest.raises(grpc.RpcError) as rpc_error:
            getattr(stub_of_a_server_whose_linuxcnc_is_gone, rpc_name)(
                request_message, timeout=10
            )

        assert rpc_error.value.code() == grpc.StatusCode.UNAVAILABLE
        assert rpc_error.value.details() == service_module.LINUXCNC_GONE_MESSAGE
        assert ("linuxcnc-grpc-reason", "linuxcnc-gone") in rpc_error.value.trailing_metadata()

    def test_stream(self, stub_of_a_server_whose_linuxcnc_is_gone):
        with pytest.raises(grpc.RpcError) as rpc_error:
            list(stub_of_a_server_whose_linuxcnc_is_gone.StreamStatus(
                linuxcnc_pb2.StreamStatusRequest(), timeout=10
            ))

        assert rpc_error.value.code() == grpc.StatusCode.UNAVAILABLE
        assert ("linuxcnc-grpc-reason", "linuxcnc-gone") in rpc_error.value.trailing_metadata()

    def test_server_info_still_answers(self, stub_of_a_server_whose_linuxcnc_is_gone):
        info = stub_of_a_server_whose_linuxcnc_is_gone.GetServerInfo(
            linuxcnc_pb2.GetServerInfoRequest(), timeout=10
        )

        assert info.linuxcnc_connected is False


class TestChannelsAreNeverDestroyed:
    """
    Destroying a linuxcnc channel of a LinuxCNC that was restarted removes a
    semaphore the restarted LinuxCNC uses (measured: no client could send it
    a command, read its status or its errors any more).
    """

    def test_helper_ends_without_destroying_its_command_object(
        self, make_channel, helper_stand_in, monkeypatch
    ):
        # A slow runner must not turn the helper's own exit into a kill.
        monkeypatch.setattr(command_helper, "HELPER_EXIT_WAIT", THREAD_WAIT_TIMEOUT)
        channel = make_channel()
        helper_process = channel._process
        channel.begin_command()
        channel.mode(3)

        channel.close()
        helper_process._popen.wait(timeout=THREAD_WAIT_TIMEOUT)

        assert helper_process._popen.returncode == 0
        assert not (helper_stand_in.control_directory / "destroyed.log").exists()

    def test_helper_that_cannot_connect_ends_the_same_way(self, make_channel, helper_stand_in):
        helper_stand_in.set_behaviour("stat.poll", "raise_linuxcnc_error")
        channel = make_channel(start=False)

        with pytest.raises(CommandNotHandedOver):
            channel.start()

        assert not (helper_stand_in.control_directory / "destroyed.log").exists()

    def test_unexpected_failure_with_a_broken_standard_error_still_ends_hard(
        self, helper_stand_in
    ):
        """
        A request line that is not JSON fails outside every expected path,
        and printing its traceback fails too (standard error is a pipe
        nobody reads any more). The helper must still end with os._exit, not
        unwind through Python's exit, which destroys its channel objects.
        """
        import subprocess

        helper_program = subprocess.Popen(
            [sys.executable, command_helper.HELPER_SCRIPT_PATH],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            helper_program.stderr.close()
            ready_line = helper_program.stdout.readline()
            assert b'"ready": true' in ready_line, ready_line
            helper_program.stdin.write(b"this is not a request\n")
            helper_program.stdin.flush()

            exit_status = helper_program.wait(timeout=THREAD_WAIT_TIMEOUT)
        finally:
            if helper_program.poll() is None:
                helper_program.kill()
                helper_program.wait()

        assert exit_status == 1
        destroyed_log = helper_stand_in.control_directory / "destroyed.log"
        assert not destroyed_log.exists(), destroyed_log.read_text()

    def test_every_channel_is_pinned_when_it_is_created(self, make_service, service_module):
        service = make_service()

        kept = service_module._CHANNELS_NEVER_DESTROYED
        for channel in (service._stat, service._error_channel, service._command_channel):
            assert any(kept_channel is channel for kept_channel in kept)

    def test_channels_of_a_connect_that_fails_are_pinned(
        self, make_service, service_module, mock_linuxcnc_stat, mock_linuxcnc_error_channel
    ):
        """A failed second poll: the channels created for it are never destroyed."""
        service = make_service()
        mock_linuxcnc_stat.poll.side_effect = [None, SystemError("error return without exception set")]
        service_module._CHANNELS_NEVER_DESTROYED.clear()

        with pytest.raises(SystemError):
            service._connect()

        kept = service_module._CHANNELS_NEVER_DESTROYED
        assert any(channel is mock_linuxcnc_stat for channel in kept)
        assert any(channel is mock_linuxcnc_error_channel for channel in kept)
        assert any(isinstance(channel, InProcessCommand) for channel in kept)

    def test_a_pinned_object_is_not_destroyed_at_interpreter_exit(self, tmp_path):
        """
        In a child interpreter (this suite's own Python): an object whose
        destructor writes a marker file, pinned with _never_destroy, then a
        normal exit. CI runs this on Python 3.12 and 3.13.
        """
        import subprocess
        import textwrap

        pinned_marker = tmp_path / "pinned-object-destroyed"
        control_marker = tmp_path / "unpinned-object-destroyed"
        child_program = textwrap.dedent(f"""
            import sys
            from unittest.mock import MagicMock
            sys.modules["linuxcnc"] = MagicMock()
            from linuxcnc_grpc.linuxcnc_service import _never_destroy

            class WritesWhenDestroyed:
                def __init__(self, marker_path):
                    self.marker_path = marker_path

                    # Kept on the object: at the interpreter's shutdown the
                    # builtins may be gone already.
                    self.write_marker = open

                def __del__(self):
                    with self.write_marker(self.marker_path, "w") as marker_file:
                        marker_file.write("destroyed")

            pinned = WritesWhenDestroyed({str(pinned_marker)!r})
            _never_destroy(pinned)
            # Dropping the last name, and then the interpreter's shutdown,
            # would each destroy an object that is not pinned.
            del pinned
            # The control shows that the destructor works in this interpreter.
            unpinned = WritesWhenDestroyed({str(control_marker)!r})
            del unpinned
        """)
        source_directory = pathlib.Path(__file__).parent.parent / "src"
        environment = dict(os.environ)
        environment["PYTHONPATH"] = os.pathsep.join([str(source_directory)] + sys.path)

        completed = subprocess.run(
            [sys.executable, "-c", child_program], env=environment,
            capture_output=True, text=True, timeout=60,
        )

        assert completed.returncode == 0, completed.stderr
        assert control_marker.exists()
        assert not pinned_marker.exists()
    def test_channels_replaced_by_a_reconnect_are_kept(self, make_service, service_module):
        service = make_service()
        replaced_command_channel = service._command_channel

        assert service._connect() is True

        assert service._command_channel is not replaced_command_channel
        assert any(
            channel is replaced_command_channel
            for channel in service_module._CHANNELS_NEVER_DESTROYED
        )


def context_whose_abort_raises():
    """A context whose abort raises, as gRPC's does, so a swallowed abort shows."""
    context = active_context()
    context.add_callback.return_value = True
    context.abort.side_effect = Exception("aborted")
    return context


class TestCommandsAdmittedBeforeGone:
    """A command admitted before LinuxCNC was found gone sends nothing more after it."""

    def test_second_message_of_a_coolant_is_not_sent_once_gone(
        self, helper_service, helper_stand_in, worker_threads, service_module
    ):
        """
        Mist is in flight when LinuxCNC is found gone. Flood must not go out:
        through a new helper it would reach a LinuxCNC started since.
        """
        helper_stand_in.set_behaviour("mist", "block")
        send = worker_threads.submit(
            helper_service.SendCommand, coolant_command(), active_context()
        )
        assert helper_stand_in.wait_until_entered() == "mist"
        helper_service._declare_linuxcnc_gone("test")
        helper_stand_in.release()

        response = send.result(timeout=THREAD_WAIT_TIMEOUT)

        assert [name for name, _ in helper_stand_in.calls()] == ["mist"]
        assert len(set(helper_stand_in.process_ids())) == 1
        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == service_module.LINUXCNC_GONE_MESSAGE
        assert not response.not_sent  # mist went out
        assert helper_service._latest_dispatch_record.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        assert FIRST_STAND_IN_SERIAL not in helper_service._issued_linuxcnc_serials

    def test_in_process_second_message_is_not_sent_once_gone(self, make_service, service_module):
        service = make_service()
        channel = service._command_channel
        real_getattr = InProcessCommand.__getattr__

        def mist_that_finds_linuxcnc_gone(command_object, method_name):
            method = real_getattr(command_object, method_name)
            if method_name != "mist":
                return method

            def mist(*arguments):
                method(*arguments)
                service._declare_linuxcnc_gone("test")

            return mist

        with patch.object(InProcessCommand, "__getattr__", mist_that_finds_linuxcnc_gone):
            response = service.SendCommand(coolant_command(), active_context())

        assert [name for name, _ in channel.calls] == ["mist"]
        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert not response.not_sent

    def test_a_stop_still_sends_every_message(
        self, helper_service, helper_stand_in, service_module
    ):
        """
        No stop has two messages, so a two-message stop is made by giving
        the state handler two sends: both arrive, neither through the old
        helper (the channel is closed by then, so each gets a helper of its
        own).
        """
        helper_service.SendCommand(mode_command(), active_context())
        old_helper_process_id = helper_service._command_channel.process_id
        helper_service._declare_linuxcnc_gone("test")

        def state_handler_sending_twice(request):
            helper_service._command.state(service_module.linuxcnc.STATE_ESTOP)
            helper_service._command.state(service_module.linuxcnc.STATE_ESTOP)

        helper_service._command_handlers["state"] = state_handler_sending_twice
        response = helper_service.SendCommand(estop_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert [name for name, _ in helper_stand_in.calls()] == ["mode", "state", "state"]
        process_ids = helper_stand_in.process_ids()
        assert process_ids[0] == old_helper_process_id
        assert old_helper_process_id not in process_ids[1:]


class GateLock:
    """
    Stands in for a helper channel's _process_lock. The n-th entry by a
    with-statement (the hand-over in _forward) first sets reached, then
    waits for go; timed acquires (close()) pass straight through.
    """

    def __init__(self, entry_to_hold: int):
        self._lock = threading.Lock()
        self._entries = 0
        self._entry_to_hold = entry_to_hold
        self.reached = threading.Event()
        self.go = threading.Event()

    def acquire(self, *arguments, **keyword_arguments):
        return self._lock.acquire(*arguments, **keyword_arguments)

    def release(self):
        self._lock.release()

    def __enter__(self):
        self._entries += 1
        if self._entries == self._entry_to_hold:
            self.reached.set()
            assert self.go.wait(THREAD_WAIT_TIMEOUT)
        self._lock.acquire()
        return self

    def __exit__(self, *exception_details):
        self._lock.release()


class TestAdmissionAtTheHandOver:
    """Whether a message goes out, and through which helper, is decided at the hand-over."""

    def test_message_waiting_at_the_hand_over_when_linuxcnc_is_found_gone_is_not_sent(
        self, helper_service, helper_stand_in, worker_threads
    ):
        """
        The mdi handler has passed every earlier check and waits for the
        channel's lock when LinuxCNC is found gone and the channel closed.
        On resuming it must not start a new helper and send.
        """
        helper_service.SendCommand(mode_command(), active_context())
        channel = helper_service._command_channel
        # Entries: begin_command (1), the mdi hand-over (2).
        gate_lock = GateLock(entry_to_hold=2)
        channel._process_lock = gate_lock
        mdi = linuxcnc_pb2.LinuxCNCCommand(mdi=linuxcnc_pb2.MdiCommand(command="G0 X1"))
        send = worker_threads.submit(helper_service.SendCommand, mdi, active_context())
        assert gate_lock.reached.wait(THREAD_WAIT_TIMEOUT)

        helper_service._declare_linuxcnc_gone("test")
        channel.close()
        gate_lock.go.set()
        response = send.result(timeout=THREAD_WAIT_TIMEOUT)

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.not_sent
        assert [name for name, _ in helper_stand_in.calls()] == ["mode"]
        assert len(set(helper_stand_in.process_ids())) == 1
        assert channel._process is None  # no helper was started for it

    def test_stop_sent_once_linuxcnc_is_gone_while_a_read_holds_the_lock_uses_a_fresh_helper(
        self, helper_service, helper_stand_in, service_module
    ):
        """
        LinuxCNC is found gone (only the reason is set yet; the reporter
        does the rest under the state lock, which a status read holds). A
        jog stop sent then does not wait for that lock and makes no check of
        its own: it reads the flag and goes through a helper started now,
        never through the old one.
        """
        mode_response = helper_service.SendCommand(mode_command(), active_context())
        assert mode_response.connection_id == helper_service._connection_identity != ""
        old_helper_process_id = helper_service._command_channel.process_id
        jog_stop = linuxcnc_pb2.LinuxCNCCommand(jog=linuxcnc_pb2.JogCommand(
            type=linuxcnc_pb2.JOG_STOP, is_joint=True, index=1
        ))
        lock_taken = threading.Event()
        give_the_lock_back = threading.Event()

        def hold_the_state_lock():
            with helper_service._lock:
                lock_taken.set()
                give_the_lock_back.wait(THREAD_WAIT_TIMEOUT)

        lock_holder = threading.Thread(target=hold_the_state_lock)
        lock_holder.start()
        assert lock_taken.wait(THREAD_WAIT_TIMEOUT)
        try:
            with without_the_gone_reporter(service_module), patch.object(
                service_module.linuxcnc_instance, "gone_linuxcnc_segments"
            ) as segment_check:
                assert helper_service._set_gone_reason("the segments were removed")
                response = helper_service.SendCommand(jog_stop, active_context())
            stop_answered_while_the_lock_was_held = lock_holder.is_alive()
        finally:
            give_the_lock_back.set()
            lock_holder.join(THREAD_WAIT_TIMEOUT)

        assert stop_answered_while_the_lock_was_held
        segment_check.assert_not_called()
        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message
        # It reached whatever LinuxCNC runs now: no connection can be named.
        assert response.HasField("linuxcnc_serial")
        assert response.connection_id == ""
        names_and_process_ids = list(zip(
            [name for name, _ in helper_stand_in.calls()], helper_stand_in.process_ids()
        ))
        assert names_and_process_ids[0] == ("mode", old_helper_process_id)
        assert names_and_process_ids[1][0] == "jog"
        assert names_and_process_ids[1][1] != old_helper_process_id

    def test_the_gate_decides_at_the_channel(self, make_channel, helper_stand_in):
        channel = make_channel()
        first_process_id = channel.process_id
        decision = [(command_helper.ADMIT_THROUGH_CURRENT_HELPER, None)]
        channel.admission_gate = lambda: decision[0]

        # A stop: only a stop is ever admitted through a fresh helper.
        channel.begin_command(for_a_stop=True)
        channel.mode(1)
        decision[0] = (command_helper.REFUSE, "refused at the gate")
        with pytest.raises(CommandNotHandedOver, match="refused at the gate"):
            channel.mode(2)
        decision[0] = (command_helper.ADMIT_THROUGH_FRESH_HELPER, None)
        channel.mode(3)
        channel.mode(4)

        assert [arguments for _, arguments in helper_stand_in.calls()] == [[1], [3], [4]]
        first, fresh, fresh_again = helper_stand_in.process_ids()
        assert first == first_process_id
        # A fresh helper replaces the older one once, and is then kept.
        assert fresh == fresh_again != first
        assert not process_exists(first_process_id)
        assert channel.requests_handed_over == 3

    def test_the_request_line_is_made_before_the_last_answer_of_the_gate(
        self, make_channel, helper_stand_in, monkeypatch
    ):
        """
        Between the gate's last answer and the write there is only the
        write: a long line is not serialized in that gap.
        """
        import json as json_module

        channel = make_channel()
        events_in_order = []

        def recording_gate():
            events_in_order.append("gate")
            return command_helper.ADMIT_THROUGH_CURRENT_HELPER, None

        class RecordingJson:
            def __getattr__(self, attribute_name):
                return getattr(json_module, attribute_name)

            def dumps(self, value, *positional, **keywords):
                if isinstance(value, dict) and "method" in value:
                    events_in_order.append("request line")
                return json_module.dumps(value, *positional, **keywords)

        channel.admission_gate = recording_gate
        monkeypatch.setattr(command_helper, "json", RecordingJson())
        channel.begin_command()
        channel.mdi("G0 X1 " + "(a long comment) " * 10)

        assert events_in_order[-1] == "gate"
        assert "request line" in events_in_order
        assert events_in_order.index("request line") < len(events_in_order) - 1
        assert helper_stand_in.calls()[-1][0] == "mdi"

    def test_a_refused_message_uses_no_request_id(self, make_channel, helper_stand_in):
        channel = make_channel()
        decision = [(command_helper.REFUSE, "refused at the gate")]
        channel.admission_gate = lambda: decision[0]
        first_request_id = channel._next_request_id

        channel.begin_command()
        with pytest.raises(CommandNotHandedOver, match="refused at the gate"):
            channel.mode(2)
        decision[0] = (command_helper.ADMIT_THROUGH_CURRENT_HELPER, None)
        channel.mode(3)

        assert channel._next_request_id == first_request_id + 1
        assert helper_stand_in.calls() == [("mode", [3])]


class TestStopThatFindsLinuxCNCGone:
    def test_stop_after_the_watch_found_it_goes_through_a_new_helper(
        self, helper_service, helper_stand_in, service_module
    ):
        """The instance watch finds it (its own check); the stop only reads the flag."""
        helper_service.SendCommand(mode_command(), active_context())
        old_helper_process_id = helper_service._command_channel.process_id
        # The reporting thread must not be what closes the old helper here.
        with without_the_gone_reporter(service_module), patch.object(
            service_module.linuxcnc_instance, "gone_linuxcnc_segments",
            return_value=[removed_linuxcnc_segment("key 0x000003ea, shmid 27: removed")],
        ):
            assert not helper_service._check_linuxcnc_instance()
            stop = helper_service.SendCommand(estop_command(), active_context())

        assert helper_service._linuxcnc_gone_reason is not None
        assert stop.status == linuxcnc_pb2.RCS_DONE
        mode_process_id, stop_process_id = helper_stand_in.process_ids()
        assert mode_process_id == old_helper_process_id
        assert stop_process_id != old_helper_process_id
        assert not process_exists(old_helper_process_id)

    def test_only_guessed_keys_do_not_declare_it_gone(
        self, helper_service, service_module, caplog
    ):
        """No NML file was read: a removed segment matching only a stock key is logged."""
        from linuxcnc_grpc.linuxcnc_instance import RemovedSegment

        guessed = RemovedSegment("status buffer, key 0x000003ea, shmid 27: removed", False)
        with patch.object(
            service_module.linuxcnc_instance, "gone_linuxcnc_segments", return_value=[guessed]
        ), caplog.at_level("WARNING"):
            response = helper_service.SendCommand(mode_command(), active_context())
            helper_service._check_linuxcnc_instance()

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert helper_service._linuxcnc_gone_reason is None
        assert caplog.text.count("matches only a guessed LinuxCNC key") == 1


class TestStopsWithoutAStatus:
    """A stop's index check depends neither on a status read nor on the old machine."""

    @pytest.fixture
    def status_that_fails(self, service_module, mock_linuxcnc_stat):
        def fail_every_poll():
            mock_linuxcnc_stat.poll.side_effect = SystemError("error return without exception set")

        with patch.object(service_module, "MIN_STATUS_POLL_FAILURE_SPAN", 3600):
            yield fail_every_poll

    @staticmethod
    def jog_stop(index):
        return linuxcnc_pb2.LinuxCNCCommand(jog=linuxcnc_pb2.JogCommand(
            type=linuxcnc_pb2.JOG_STOP, is_joint=True, index=index
        ))

    @staticmethod
    def spindle_off(index):
        return linuxcnc_pb2.LinuxCNCCommand(spindle=linuxcnc_pb2.SpindleControlCommand(
            command=linuxcnc_pb2.SPINDLE_CMD_OFF, spindle=index
        ))

    @pytest.mark.parametrize("after_gone", [False, True])
    def test_jog_stop_and_spindle_off_go_out(
        self, helper_service, helper_stand_in, status_that_fails, after_gone
    ):
        status_that_fails()
        if after_gone:
            helper_service._declare_linuxcnc_gone("test")

        jog_stop = helper_service.SendCommand(self.jog_stop(1), active_context())
        spindle_off = helper_service.SendCommand(self.spindle_off(0), active_context())

        assert jog_stop.status == linuxcnc_pb2.RCS_DONE, jog_stop.error_message
        assert spindle_off.status == linuxcnc_pb2.RCS_DONE, spindle_off.error_message
        assert [name for name, _ in helper_stand_in.calls()] == ["jog", "spindle"]

    @pytest.mark.parametrize("status_readable", [False, True])
    def test_after_gone_the_old_machines_counts_do_not_apply(
        self, helper_service, helper_stand_in, status_that_fails, status_readable
    ):
        """
        The old machine had 3 joints and 1 spindle; a restarted one may have
        more. Joint 4 and spindle 1 go out, checked against the binding's
        fixed sizes, whether the old status can still be read or not.
        """
        if not status_readable:
            status_that_fails()
        helper_service._declare_linuxcnc_gone("test")

        jog_stop = helper_service.SendCommand(self.jog_stop(4), active_context())
        spindle_off = helper_service.SendCommand(self.spindle_off(1), active_context())

        assert jog_stop.status == linuxcnc_pb2.RCS_DONE, jog_stop.error_message
        assert spindle_off.status == linuxcnc_pb2.RCS_DONE, spindle_off.error_message

    @pytest.mark.parametrize("after_gone", [False, True])
    @pytest.mark.parametrize("command_builder, bad_index", [
        ("jog_stop", 16), ("jog_stop", -1), ("jog_stop", -2),
        ("spindle_off", 8), ("spindle_off", -1), ("spindle_off", -2),
    ])
    def test_an_index_outside_the_bindings_arrays_is_refused(
        self, helper_service, helper_stand_in, status_that_fails, after_gone,
        command_builder, bad_index,
    ):
        status_that_fails()
        if after_gone:
            helper_service._declare_linuxcnc_gone("test")

        response = helper_service.SendCommand(
            getattr(self, command_builder)(bad_index), active_context()
        )

        assert response.not_sent and "out of range" in response.error_message
        assert helper_stand_in.calls() == []

    def test_a_command_that_is_not_a_stop_is_still_refused(
        self, helper_service, helper_stand_in, status_that_fails
    ):
        status_that_fails()
        jog = linuxcnc_pb2.LinuxCNCCommand(jog=linuxcnc_pb2.JogCommand(
            type=linuxcnc_pb2.JOG_CONTINUOUS, is_joint=True, index=1, velocity=1.0
        ))

        response = helper_service.SendCommand(jog, active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert helper_stand_in.calls() == []


class TestNothingPublishedAfterTheTransition:
    def test_acknowledged_is_unset_on_a_service_found_gone(self, make_service, mock_linuxcnc_stat):
        service = make_service()
        mock_linuxcnc_stat.echo_serial_number = 100
        service._declare_linuxcnc_gone("test")

        assert service._task_has_echoed(10, service._connection_generation) is None

    def test_acknowledged_is_unset_when_found_gone_during_its_poll(
        self, make_service, mock_linuxcnc_stat
    ):
        service = make_service()
        mock_linuxcnc_stat.echo_serial_number = 100
        mock_linuxcnc_stat.poll.side_effect = lambda: service._declare_linuxcnc_gone("test")

        assert service._task_has_echoed(10, service._connection_generation) is None

    def test_acknowledged_is_unset_after_a_reconnect(self, make_service, mock_linuxcnc_stat):
        """Another connection's echo says nothing about the command."""
        service = make_service()
        mock_linuxcnc_stat.echo_serial_number = 100
        sent_on = service._connection_generation
        service._connection_generation += 1
        polls_before = mock_linuxcnc_stat.poll.call_count

        assert service._task_has_echoed(10, sent_on) is None
        assert mock_linuxcnc_stat.poll.call_count == polls_before

    def test_stream_status_does_not_yield_a_read_made_as_linuxcnc_was_found_gone(
        self, make_service, mock_linuxcnc_stat, worker_threads
    ):
        service = make_service()
        mock_linuxcnc_stat.poll.side_effect = lambda: service._declare_linuxcnc_gone("test")
        context = context_whose_abort_raises()
        sent = []

        def drain():
            for status in service.StreamStatus(linuxcnc_pb2.StreamStatusRequest(), context):
                sent.append(status)

        with pytest.raises(Exception, match="aborted"):
            worker_threads.submit(drain).result(timeout=THREAD_WAIT_TIMEOUT)
        assert sent == []
        assert context.abort.call_args.args[0] == grpc.StatusCode.UNAVAILABLE


class TestStatusRPCsRacingTheTransition:
    """
    LinuxCNC found gone after an RPC's first check but before its poll: the
    RPC aborts with the reason (in the poll's lock hold) and does not poll.
    """

    @pytest.fixture
    def service_gone_after_its_first_check(self, make_service, mock_linuxcnc_stat, tmp_path):
        service = make_service(nc_files_dir=str(tmp_path))
        service._declare_linuxcnc_gone("test")
        mock_linuxcnc_stat.poll.reset_mock()
        with patch.object(service, "_abort_if_disconnected", return_value=False):
            yield service
        mock_linuxcnc_stat.poll.assert_not_called()

    @pytest.mark.parametrize("rpc_name, request_message", [
        ("GetStatus", linuxcnc_pb2.GetStatusRequest()),
        ("ResolveFile", linuxcnc_pb2.ResolveFileRequest(filename="part.ngc")),
        ("GetMachineConfig", linuxcnc_pb2.GetMachineConfigRequest()),
    ])
    def test_unary(self, service_gone_after_its_first_check, rpc_name, request_message):
        context = context_whose_abort_raises()

        with pytest.raises(Exception, match="aborted"):
            getattr(service_gone_after_its_first_check, rpc_name)(request_message, context)

        context.abort.assert_called_once()
        assert context.abort.call_args.args[0] == grpc.StatusCode.UNAVAILABLE
        context.set_trailing_metadata.assert_called_once_with(
            (("linuxcnc-grpc-reason", "linuxcnc-gone"),)
        )

    def test_stream_status(self, service_gone_after_its_first_check, worker_threads):
        context = context_whose_abort_raises()
        stream = service_gone_after_its_first_check.StreamStatus(
            linuxcnc_pb2.StreamStatusRequest(), context
        )

        # In a worker, with a timeout: a stream that does not end would
        # otherwise hang the suite.
        with pytest.raises(Exception, match="aborted"):
            worker_threads.submit(list, stream).result(timeout=THREAD_WAIT_TIMEOUT)

        context.abort.assert_called_once()
        assert context.abort.call_args.args[0] == grpc.StatusCode.UNAVAILABLE


class TestOpenStreamsWhenGone:
    def test_stream_status_ends_with_unavailable(self, make_service, worker_threads):
        service = make_service()
        context = context_whose_abort_raises()
        stream = service.StreamStatus(
            linuxcnc_pb2.StreamStatusRequest(interval_ms=60_000), context
        )
        next(stream)  # now waiting out its interval
        finished = worker_threads.submit(list, stream)

        service._declare_linuxcnc_gone("test")

        with pytest.raises(Exception, match="aborted"):
            finished.result(timeout=THREAD_WAIT_TIMEOUT)
        assert context.abort.call_args.args[0] == grpc.StatusCode.UNAVAILABLE
        assert not service._stream_wake_events

    def test_stream_errors_ends_and_sends_no_old_message(
        self, make_service, worker_threads, service_module
    ):
        service = make_service(error_channel_mode="on-demand")
        context = context_whose_abort_raises()
        service._error_broker._publish(11, "from before")
        stream = service.StreamErrors(
            linuxcnc_pb2.StreamErrorsRequest(replay_buffered=True), context
        )
        assert next(stream).message == "from before"
        # Read, but not yet sent, when LinuxCNC is found gone.
        service._error_broker._publish(11, "read just before the transition")
        service._declare_linuxcnc_gone("test")

        sent_after = []

        def drain():
            for message in stream:
                sent_after.append(message)

        # In a worker, with a timeout: a stream that does not end would
        # otherwise hang the suite.
        with pytest.raises(Exception, match="aborted"):
            worker_threads.submit(drain).result(timeout=THREAD_WAIT_TIMEOUT)

        assert sent_after == []
        context.abort.assert_called_once()
        assert context.abort.call_args.args[0] == grpc.StatusCode.UNAVAILABLE
        assert service._error_broker.subscriber_count == 0

    def test_stream_errors_waiting_is_woken_at_once(self, make_service, worker_threads):
        service = make_service(error_channel_mode="on-demand")
        context = context_whose_abort_raises()
        stream = service.StreamErrors(linuxcnc_pb2.StreamErrorsRequest(), context)
        finished = worker_threads.submit(list, stream)
        for _ in range(500):
            if service._error_broker.subscriber_count:
                break
            threading.Event().wait(0.01)

        service._declare_linuxcnc_gone("test")

        with pytest.raises(Exception, match="aborted"):
            finished.result(timeout=THREAD_WAIT_TIMEOUT)


class TestTransitionsInsideTheHandOver:
    """LinuxCNC found gone while the hand-over is under way."""

    @staticmethod
    def helper_start_that_finds_linuxcnc_gone(service, started_process_ids):
        """
        The helper is killed right after begin_command, so the hand-over has
        to start one; LinuxCNC is found gone during that start.
        """
        real_begin_command = HelperCommandChannel.begin_command
        real_start_process = HelperCommandChannel._start_process

        def begin_command_then_lose_the_helper(channel, *call_arguments, **call_keyword_arguments):
            real_begin_command(channel, *call_arguments, **call_keyword_arguments)
            if channel._process is not None:
                kill_the_helper(service)

        def start_process_while_linuxcnc_is_found_gone(channel, *call_arguments, **call_keyword_arguments):
            if not started_process_ids:
                service._declare_linuxcnc_gone("found during the helper start")
            real_start_process(channel, *call_arguments, **call_keyword_arguments)
            started_process_ids.append(channel._process.process_id)

        return (
            patch.object(HelperCommandChannel, "begin_command", begin_command_then_lose_the_helper),
            patch.object(HelperCommandChannel, "_start_process", start_process_while_linuxcnc_is_found_gone),
        )

    def test_non_stop_whose_helper_dies_under_the_turn_starts_none_there(
        self, helper_service, helper_stand_in
    ):
        """
        A command that is not a stop does not start a helper in the
        hand-over (it holds the turn): it is not sent, and the helper is
        replaced only after the turn has passed.
        """
        helper_service.SendCommand(mode_command(), active_context())
        started_process_ids = []
        begin_patch, start_patch = self.helper_start_that_finds_linuxcnc_gone(
            helper_service, started_process_ids
        )
        mdi = linuxcnc_pb2.LinuxCNCCommand(mdi=linuxcnc_pb2.MdiCommand(command="G0 X1"))

        with begin_patch, start_patch:
            response = helper_service.SendCommand(mdi, active_context())

        assert started_process_ids == []
        assert [name for name, _ in helper_stand_in.calls()] == ["mode"]
        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.not_sent

    def test_stop_gets_a_helper_started_after_the_transition(
        self, helper_service, helper_stand_in, service_module
    ):
        """
        The helper prepared when LinuxCNC was found gone may predate the
        transition, so the stop goes through one started after it.
        """
        helper_service.SendCommand(mode_command(), active_context())
        started_process_ids = []
        begin_patch, start_patch = self.helper_start_that_finds_linuxcnc_gone(
            helper_service, started_process_ids
        )

        with begin_patch, start_patch, without_the_gone_reporter(service_module):
            stop = helper_service.SendCommand(estop_command(), active_context())

        assert stop.status == linuxcnc_pb2.RCS_DONE, stop.error_message
        prepared_during_the_transition, started_after_it = started_process_ids
        assert [name for name, _ in helper_stand_in.calls()] == ["mode", "state"]
        assert helper_stand_in.process_ids()[1] == started_after_it
        assert not process_exists(prepared_during_the_transition)


class TestStopsAreCheckedAgainstTheFixedBounds:
    """
    A stop's index is checked against the binding's fixed array sizes,
    never against a status read, so neither a read that waits nor the
    counts of a LinuxCNC that is gone can hold it up. LinuxCNC does nothing
    with a stop for a joint or spindle the machine does not have.
    """

    @pytest.mark.parametrize("stop_command", [
        linuxcnc_pb2.LinuxCNCCommand(jog=linuxcnc_pb2.JogCommand(
            type=linuxcnc_pb2.JOG_STOP, is_joint=True, index=4
        )),
        linuxcnc_pb2.LinuxCNCCommand(spindle=linuxcnc_pb2.SpindleControlCommand(
            command=linuxcnc_pb2.SPINDLE_CMD_OFF, spindle=1
        )),
    ], ids=["jog stop of joint 4", "spindle off of spindle 1"])
    def test_an_index_the_machine_does_not_have_is_sent(
        self, helper_service, helper_stand_in, mock_linuxcnc_stat, stop_command
    ):
        mock_linuxcnc_stat.joints = 3
        mock_linuxcnc_stat.spindles = 1
        polls_before = mock_linuxcnc_stat.poll.call_count

        response = helper_service.SendCommand(stop_command, active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message
        assert len(helper_stand_in.calls()) == 1
        # The only reads are the watcher's, after the stop's call returned.
        assert mock_linuxcnc_stat.poll.call_count - polls_before <= 4

    @pytest.mark.parametrize("stop_command, error_text", [
        (linuxcnc_pb2.LinuxCNCCommand(jog=linuxcnc_pb2.JogCommand(
            type=linuxcnc_pb2.JOG_STOP, is_joint=True, index=16
        )), "joint index 16 out of range (0..15)"),
        (linuxcnc_pb2.LinuxCNCCommand(jog=linuxcnc_pb2.JogCommand(
            type=linuxcnc_pb2.JOG_STOP, is_joint=False, index=9
        )), "axis index 9 out of range (0..8)"),
        (linuxcnc_pb2.LinuxCNCCommand(spindle=linuxcnc_pb2.SpindleControlCommand(
            command=linuxcnc_pb2.SPINDLE_CMD_OFF, spindle=8
        )), "spindle index 8 out of range (0..7)"),
    ], ids=["joint 16", "axis 9", "spindle 8"])
    def test_an_index_beyond_the_fixed_bound_is_refused(
        self, helper_service, helper_stand_in, stop_command, error_text
    ):
        response = helper_service.SendCommand(stop_command, active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.not_sent
        assert response.error_message == error_text
        assert helper_stand_in.calls() == []


class TestNoCheckedHelperAfterClose:
    def test_a_command_under_way_when_the_channel_closes_starts_no_helper(
        self, helper_service, helper_stand_in, service_module
    ):
        """
        The channel is closed while a command that is not a stop is under
        way and its helper has gone: its call starts no helper (only a stop
        gets one after close), and nothing is sent.
        """
        helper_service.SendCommand(mode_command(), active_context())
        channel = helper_service._command_channel
        started_process_ids = []
        real_begin_command = HelperCommandChannel.begin_command
        real_start_process = HelperCommandChannel._start_process

        def begin_command_then_lose_the_helper(channel_object, *call_arguments, **call_keyword_arguments):
            real_begin_command(channel_object, *call_arguments, **call_keyword_arguments)
            if channel_object._process is not None:
                kill_the_helper(helper_service)
                # Closed (as the server's shutdown does) with the command
                # under way: its call starts a helper of its own.
                channel_object.close()

        def start_process_while_linuxcnc_is_found_gone_and_closed(channel_object, *call_arguments, **call_keyword_arguments):
            real_start_process(channel_object, *call_arguments, **call_keyword_arguments)
            started_process_ids.append(channel_object._process.process_id)

        mdi = linuxcnc_pb2.LinuxCNCCommand(mdi=linuxcnc_pb2.MdiCommand(command="G0 X1"))
        with patch.object(HelperCommandChannel, "begin_command", begin_command_then_lose_the_helper), \
                patch.object(
                    HelperCommandChannel, "_start_process",
                    start_process_while_linuxcnc_is_found_gone_and_closed,
                ), without_the_gone_reporter(service_module):
            response = helper_service.SendCommand(mdi, active_context())

        assert response.not_sent
        assert channel.closed
        assert started_process_ids == []
        assert channel._process is None
        assert [name for name, _ in helper_stand_in.calls()] == ["mode"]


# =============================================================================
# A LinuxCNC whose Python module has no command.serial
# =============================================================================


class TestLinuxCNCWithoutACommandSerial:
    """
    The server tells commands apart by LinuxCNC's command serial, and does
    not connect without it. Checked where a command channel is made: the
    helper's ready message and, in-process, the command object.
    """

    def test_a_helper_without_a_serial_is_refused(self, make_channel, helper_stand_in):
        helper_stand_in.set_behaviour("command", "no_serial")
        channel = make_channel(start=False)

        with pytest.raises(LinuxCNCNotSupported) as refused:
            channel.start()

        assert str(refused.value) == LINUXCNC_NOT_SUPPORTED_MESSAGE
        assert channel.process_id is None

    def test_the_servicer_raises_when_linuxcnc_is_required(self, make_service, helper_stand_in):
        helper_stand_in.set_behaviour("command", "no_serial")

        with pytest.raises(LinuxCNCNotSupported):
            make_service(command_helper=True)

    def test_otherwise_it_is_reported_as_unrecoverable_and_stays_disconnected(
        self, make_service, helper_stand_in, service_module
    ):
        helper_stand_in.set_behaviour("command", "no_serial")
        reports = []
        with patch.object(
            service_module.LinuxCNCServiceServicer, "_linuxcnc_is_reachable", return_value=True
        ):
            service = make_service(
                command_helper=True, require_linuxcnc=False, on_unrecoverable=reports.append
            )

        assert reports == [LINUXCNC_NOT_SUPPORTED_MESSAGE]
        assert not service._connected

    def test_the_waiting_thread_reports_it_and_ends(
        self, make_service, service_module, mock_linuxcnc_module
    ):
        mock_linuxcnc_module.command.side_effect = lambda: InProcessCommand(has_serial=False)
        reports = []
        reported = threading.Event()

        def record_report(error_text):
            reports.append(error_text)
            reported.set()

        with patch.object(
            service_module.LinuxCNCServiceServicer, "_linuxcnc_is_reachable", return_value=False
        ):
            service = make_service(require_linuxcnc=False, on_unrecoverable=record_report)
        with patch.object(
            service_module.LinuxCNCServiceServicer, "_linuxcnc_is_reachable", return_value=True
        ):
            service.start_waiting_for_linuxcnc()
            assert reported.wait(THREAD_WAIT_TIMEOUT)
            service._waiting_thread.join(THREAD_WAIT_TIMEOUT)

        assert reports == [LINUXCNC_NOT_SUPPORTED_MESSAGE]
        assert not service._connected
        assert not service._waiting_thread.is_alive()


# =============================================================================
# A reply whose serial cannot be used
# =============================================================================


class TestMalformedReplySerial:
    """
    After the hand-over the reply is the only evidence of what LinuxCNC did
    with the request: a reply without a signed 32-bit serial is an unknown
    outcome, never "not sent", and never None in the bookkeeping.
    """

    @pytest.mark.parametrize("bad_serial", [None, "102", True, 2**31, -(2**31) - 1, 1.5])
    def test_the_channel_reports_the_helper_lost(self, make_channel, helper_stand_in, bad_serial):
        channel = make_channel()
        process = channel._process
        real_read_reply = process.read_reply

        def reply_with_a_bad_serial(timeout):
            reply = real_read_reply(timeout)
            reply["serial"] = bad_serial
            return reply

        process.read_reply = reply_with_a_bad_serial
        channel.begin_command()

        with pytest.raises(CommandHelperLost):
            channel.mode(3)

        assert channel.helper_was_lost
        assert channel.messages_taken == 0
        assert channel.serial == process.command_serial  # unchanged, still an int

    def test_the_servicer_answers_may_have_been_sent(self, helper_service, service_module):
        process = helper_service._command_channel._process
        real_read_reply = process.read_reply

        def reply_without_a_serial(timeout):
            reply = real_read_reply(timeout)
            if not reply.get("started"):
                del reply["serial"]
            return reply

        process.read_reply = reply_without_a_serial

        response = helper_service.SendCommand(mode_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert not response.not_sent
        assert response.error_message == COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE
        assert helper_service._latest_outcome_unknown == service_module.WAIT_COMMAND_LOST_MESSAGE


# =============================================================================
# gRPC's fork handlers in the children the server starts
# =============================================================================

FORKED_CHILD_THREADS_PROBE = r"""
import os, subprocess, sys, time
os.environ.pop("GRPC_ENABLE_FORK_SUPPORT", None)
IMPORT_LINE  # sets the default before grpc is imported
from concurrent import futures
import grpc
server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
server.add_insecure_port("127.0.0.1:0")
server.start()
child = os.fork()
if child == 0:
    time.sleep(1.5)
    os._exit(0)
time.sleep(0.7)
if os.path.isdir(f"/proc/{child}/task"):
    threads = len(os.listdir(f"/proc/{child}/task"))
else:
    threads = subprocess.run(["ps", "-M", str(child)], capture_output=True, text=True).stdout.count("\n") - 1
os.waitpid(child, 0)
server.stop(0)
print(os.environ["GRPC_ENABLE_FORK_SUPPORT"], threads)
"""


class TestNoGrpcForkHandlersInChildren:
    @pytest.mark.parametrize("import_line", [
        "import linuxcnc_grpc",
        # What `python -m linuxcnc_grpc.server` does before it runs the
        # module: the package is imported first.
        "import runpy; runpy._get_module_details('linuxcnc_grpc.server')",
    ], ids=["package import", "CLI entry point"])
    def test_a_forked_child_of_a_running_server_has_only_its_own_thread(self, import_line):
        """
        With gRPC's fork support on, a child forked by a process running a
        gRPC server starts about 17 gRPC threads before it can exec, and one
        stuck on a gRPC lock there never reaches exec (seen while starting a
        command helper). Importing linuxcnc_grpc turns it off by default.
        """
        import subprocess

        environment = dict(os.environ)
        environment.pop("GRPC_ENABLE_FORK_SUPPORT", None)
        result = subprocess.run(
            [sys.executable, "-c", FORKED_CHILD_THREADS_PROBE.replace("IMPORT_LINE", import_line)],
            capture_output=True, text=True, timeout=60, env=environment,
        )

        assert result.returncode == 0, result.stderr
        fork_support, threads = result.stdout.split()
        assert fork_support == "false"
        assert int(threads) == 1
