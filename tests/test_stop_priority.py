"""
Stops first, in the servicer: a stop written by its own RPC ahead of the
waiting commands, the refusal of what it overtakes, the hold after a
written stop, the worker limit, and a stop's way to LinuxCNC without a
status read or a wait for the state lock.

The scheduler on its own is tested in test_command_scheduler. The servicer
is tested here with the real command helper process and the
stand-in linuxcnc module (tests/helper_stand_in), or in-process with a
stand-in command object. LinuxCNC's task is modelled by the status's
echo serial: it follows the serials handed out unless the task is frozen.
A call LinuxCNC's task does not answer is a helper call with the "block"
behaviour, released by the test. Ordering is fixed with events and the
scheduler's own wait_until, not with sleeps; the few waits that are timed
are the bounds under test, made short.
"""

import importlib
import os
import signal
import sys
import threading
import time
from concurrent import futures
from unittest.mock import patch

import pytest

from linuxcnc_grpc.command_scheduler import (
    STOP_CUT_COMMAND_MESSAGE,
    STOP_LOST_MESSAGE,
    STOP_NOT_TAKEN_MESSAGE,
    STOP_OVERTOOK_COMMAND_MESSAGE,
)
from linuxcnc_pb import linuxcnc_pb2

from test_command_scheduler import hold_the_turn
from test_command_helper import (  # noqa: F401  (fixtures)
    FIRST_STAND_IN_SERIAL,
    kill_the_helper,
    THREAD_WAIT_TIMEOUT,
    InProcessCommand,
    active_context,
    coolant_command,
    estop_command,
    feedrate_command,
    helper_service,
    make_service,
    mode_command,
    service_module,
    worker_threads,
    without_the_gone_reporter,
)

# A bound long enough never to be reached by a passing test.
NEVER = 30.0
# A bound short enough to be waited out by the tests that check it.
SHORT_BOUND = 0.3


def jog_stop(index=0, is_joint=False, velocity=0.0):
    return linuxcnc_pb2.LinuxCNCCommand(
        jog=linuxcnc_pb2.JogCommand(
            type=linuxcnc_pb2.JOG_STOP, is_joint=is_joint, index=index, velocity=velocity
        )
    )


def jog_start(index=0, velocity=1.0):
    return linuxcnc_pb2.LinuxCNCCommand(
        jog=linuxcnc_pb2.JogCommand(
            type=linuxcnc_pb2.JOG_CONTINUOUS, is_joint=False, index=index, velocity=velocity
        )
    )


def machine_off():
    return linuxcnc_pb2.LinuxCNCCommand(
        state=linuxcnc_pb2.StateCommand(state=linuxcnc_pb2.STATE_OFF)
    )


def program_abort():
    return linuxcnc_pb2.LinuxCNCCommand(program=linuxcnc_pb2.ProgramCommand(abort=True))


def spindle_off(spindle=0, speed=0.0):
    return linuxcnc_pb2.LinuxCNCCommand(
        spindle=linuxcnc_pb2.SpindleControlCommand(
            command=linuxcnc_pb2.SPINDLE_CMD_OFF, spindle=spindle, speed=speed
        )
    )


def never_give_up():
    return None


def pause_request():
    return linuxcnc_pb2.LinuxCNCCommand(program=linuxcnc_pb2.ProgramCommand(pause=True))


def age_untaken_stops(scheduler, seconds):
    """Make every stop not yet taken look as if it was written that much earlier."""
    from collections import deque

    with scheduler._mutex:
        scheduler._untaken_stops = deque(
            untaken._replace(written_at=untaken.written_at - seconds)
            for untaken in scheduler._untaken_stops
        )
        scheduler._lost_stops = [
            lost._replace(lost_at=lost.lost_at - seconds) for lost in scheduler._lost_stops
        ]


# =============================================================================
# The servicer
# =============================================================================


class StandInTask:
    """
    LinuxCNC's task as the server's status shows it: each poll moves the echo
    serial to the newest serial handed out, unless the task is frozen.
    """

    def __init__(self, stat, newest_serial):
        self.stat = stat
        self.newest_serial = newest_serial
        self.frozen = False
        stat.poll.side_effect = self.poll

    def poll(self):
        if not self.frozen:
            newest_serial = self.newest_serial()
            if newest_serial is not None:
                self.stat.echo_serial_number = newest_serial


def newest_stand_in_serial(helper_stand_in):
    serial_file = helper_stand_in.control_directory / "serial"

    def newest_serial():
        # The helper rewrites the file on every write; a read that catches
        # it empty (truncated, not yet written) leaves the echo where it is.
        try:
            return int(serial_file.read_text())
        except (FileNotFoundError, ValueError):
            return None

    return newest_serial


@pytest.fixture
def task(mock_linuxcnc_stat, helper_stand_in):
    return StandInTask(mock_linuxcnc_stat, newest_stand_in_serial(helper_stand_in))


@pytest.fixture
def bounds(service_module, monkeypatch):
    """Set the hold wait (before the servicer is made: it is read then)."""

    def set_bounds(hold_wait=NEVER):
        monkeypatch.setattr(service_module, "STOP_HOLD_WAIT", hold_wait)

    return set_bounds


@pytest.fixture
def stop_service(make_service, task, bounds):
    """A servicer sending through the helper, the task answering, no bound reached."""
    bounds()
    return make_service(command_helper=True)


def names_of_calls(helper_stand_in):
    return [method_name for method_name, _ in helper_stand_in.calls()]


def wait_until(service, condition):
    assert service._command_lock.wait_until(condition, THREAD_WAIT_TIMEOUT)


def wait_until_held(task, polls_before):
    """A command held behind a stop reads the status itself while it waits."""
    give_up_at = time.monotonic() + THREAD_WAIT_TIMEOUT
    while task.stat.poll.call_count < polls_before + 4:
        assert time.monotonic() < give_up_at, "the command was not held"
        time.sleep(0.01)


def block_next_call(helper_stand_in, method_name):
    helper_stand_in.set_behaviour(method_name, "block")


def answer_the_command_ahead_before_the_stop(helper_stand_in, stop_method, command_ahead):
    """
    Release the blocked command ahead of a stop, and hold the stop's own call
    until that command has answered; then let the stop's call go on.

    The command ahead reads the status once more after it gives the turn
    back, waiting for the state lock. The stop behind it only tries for that
    lock after its call, and leaves acknowledged unset if the lock is taken
    (by design). Without this the two reads can meet, and a test asserting
    the stop's acknowledged true fails now and then. Returns the response of
    the command ahead.
    """
    block_next_call(helper_stand_in, stop_method)
    helper_stand_in.release()
    command_ahead_response = command_ahead.result(timeout=THREAD_WAIT_TIMEOUT)
    assert helper_stand_in.wait_until_entered() == stop_method
    helper_stand_in.set_behaviour(stop_method, "")
    helper_stand_in.release()
    return command_ahead_response


class TestStopsFirst:
    def test_a_stop_is_written_next_ahead_of_waiting_commands(
        self, stop_service, helper_stand_in, worker_threads, service_module
    ):
        block_next_call(helper_stand_in, "mode")
        blocked = worker_threads.submit(stop_service.SendCommand, mode_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "mode"
        waiting = [
            worker_threads.submit(stop_service.SendCommand, feedrate_command(scale), active_context())
            for scale in (0.5, 0.6)
        ]
        wait_until(stop_service, lambda s: s.commands_waiting == 2)
        helper_stand_in.set_behaviour("mode", "")

        stop = worker_threads.submit(stop_service.SendCommand, estop_command(), active_context())
        refused = [send.result(timeout=THREAD_WAIT_TIMEOUT) for send in waiting]
        blocked_response = answer_the_command_ahead_before_the_stop(
            helper_stand_in, "state", blocked
        )

        assert blocked_response.status == linuxcnc_pb2.RCS_DONE
        stop_response = stop.result(timeout=THREAD_WAIT_TIMEOUT)
        assert stop_response.status == linuxcnc_pb2.RCS_DONE
        assert stop_response.acknowledged is True
        for response in refused:
            assert response.status == linuxcnc_pb2.RCS_ERROR
            assert response.not_sent
            assert response.error_message == STOP_OVERTOOK_COMMAND_MESSAGE
        assert names_of_calls(helper_stand_in) == ["mode", "state"]

    def test_e_stop_goes_ahead_of_a_jog_stop_that_waited_longer(
        self, stop_service, helper_stand_in, worker_threads
    ):
        block_next_call(helper_stand_in, "mode")
        blocked = worker_threads.submit(stop_service.SendCommand, mode_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "mode"
        helper_stand_in.set_behaviour("mode", "")
        first_jog_stop = worker_threads.submit(stop_service.SendCommand, jog_stop(0), active_context())
        wait_until(stop_service, lambda s: s.stops_waiting == 1)
        second_jog_stop = worker_threads.submit(stop_service.SendCommand, jog_stop(1), active_context())
        wait_until(stop_service, lambda s: s.stops_waiting == 2)
        e_stop = worker_threads.submit(stop_service.SendCommand, estop_command(), active_context())
        wait_until(stop_service, lambda s: s.stops_waiting == 3)

        helper_stand_in.release()
        for send in (blocked, first_jog_stop, second_jog_stop, e_stop):
            assert send.result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE

        calls = helper_stand_in.calls()
        assert [name for name, _ in calls] == ["mode", "state", "jog", "jog"]
        assert [arguments[2] for name, arguments in calls if name == "jog"] == [0, 1]

    def test_identical_stops_waiting_together_are_each_written(
        self, stop_service, helper_stand_in, worker_threads
    ):
        """Each RPC writes its own stop; a second identical message is harmless."""
        block_next_call(helper_stand_in, "mode")
        blocked = worker_threads.submit(stop_service.SendCommand, mode_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "mode"
        helper_stand_in.set_behaviour("mode", "")
        # Same axis, different velocity (a jog stop does not forward it) and
        # different request serials: the same message.
        stops = [
            worker_threads.submit(
                stop_service.SendCommand,
                linuxcnc_pb2.LinuxCNCCommand(
                    serial=request_serial,
                    jog=linuxcnc_pb2.JogCommand(
                        type=linuxcnc_pb2.JOG_STOP, index=2, velocity=velocity
                    ),
                ),
                active_context(),
            )
            for request_serial, velocity in ((41, 0.0), (42, 3.5))
        ]
        wait_until(stop_service, lambda s: s.stops_waiting == 2)
        other_axis = worker_threads.submit(stop_service.SendCommand, jog_stop(1), active_context())
        wait_until(stop_service, lambda s: s.stops_waiting == 3)

        # One call at a time, each stop answered before the next call
        # returns, so no stop's status read meets another read (see
        # answer_the_command_ahead_before_the_stop). The two identical stops
        # may go in either order.
        block_next_call(helper_stand_in, "jog")
        helper_stand_in.release()
        blocked.result(timeout=THREAD_WAIT_TIMEOUT)
        unanswered = {*stops, other_axis}
        for _ in range(3):
            assert helper_stand_in.wait_until_entered() == "jog"
            helper_stand_in.release()
            answered, unanswered = futures.wait(
                unanswered, timeout=THREAD_WAIT_TIMEOUT, return_when=futures.FIRST_COMPLETED
            )
            assert len(answered) == 1
            # Every answered call, the other axis's stop included: an
            # exception in any of them fails the test here.
            for send in answered:
                assert send.result().status == linuxcnc_pb2.RCS_DONE
        assert not unanswered
        first, second = [send.result() for send in stops]

        assert names_of_calls(helper_stand_in) == ["mode", "jog", "jog", "jog"]
        assert (first.serial, second.serial) == (41, 42)
        assert first.linuxcnc_serial != second.linuxcnc_serial
        assert first.acknowledged and second.acknowledged

    def test_a_stop_refused_by_its_own_check_holds_and_refuses_nothing(
        self, stop_service, helper_stand_in, worker_threads, service_module
    ):
        block_next_call(helper_stand_in, "mode")
        blocked = worker_threads.submit(stop_service.SendCommand, mode_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "mode"
        helper_stand_in.set_behaviour("mode", "")
        waiting = worker_threads.submit(stop_service.SendCommand, feedrate_command(), active_context())
        wait_until(stop_service, lambda s: s.commands_waiting == 1)

        bad_stop = stop_service.SendCommand(jog_stop(index=12), active_context())

        assert bad_stop.status == linuxcnc_pb2.RCS_ERROR
        assert bad_stop.not_sent
        assert "out of range" in bad_stop.error_message
        assert stop_service._command_lock.stops_accepted == 0
        helper_stand_in.release()
        blocked.result(timeout=THREAD_WAIT_TIMEOUT)
        assert waiting.result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE
        assert names_of_calls(helper_stand_in) == ["mode", "feedrate"]


class TestWhatAStopOvertakes:
    def test_the_counter_is_read_before_anything_that_waits(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        """
        A jog start whose status read (made before it waits for the turn)
        waits for the state lock, held here as a status read would hold it.
        A real pause RPC arriving meanwhile does not wait for that lock: it
        is handed over while the lock is still held, and the jog start it
        overtook is refused.
        """
        bounds()
        service = make_service(command_helper=True)
        state_lock_taken = threading.Event()
        give_back_the_state_lock = threading.Event()

        def hold_the_state_lock():
            with service._lock:
                state_lock_taken.set()
                give_back_the_state_lock.wait(THREAD_WAIT_TIMEOUT)

        holder = threading.Thread(target=hold_the_state_lock)
        holder.start()
        assert state_lock_taken.wait(THREAD_WAIT_TIMEOUT)
        status_read_reached = threading.Event()
        real_read = service._read_bounds_before_the_turn

        def read_that_reports(*arguments, **keyword_arguments):
            # Reached after the counter was read; it waits for the state lock.
            status_read_reached.set()
            return real_read(*arguments, **keyword_arguments)

        service._read_bounds_before_the_turn = read_that_reports
        try:
            command = worker_threads.submit(service.SendCommand, jog_start(), active_context())
            assert status_read_reached.wait(THREAD_WAIT_TIMEOUT)
            pause = worker_threads.submit(
                service.SendCommand,
                linuxcnc_pb2.LinuxCNCCommand(program=linuxcnc_pb2.ProgramCommand(pause=True)),
                active_context(),
            )
            handed_over_while_the_lock_was_held = wait_for_call(
                helper_stand_in, "auto", THREAD_WAIT_TIMEOUT
            )
        finally:
            give_back_the_state_lock.set()
            holder.join(THREAD_WAIT_TIMEOUT)

        response = command.result(timeout=THREAD_WAIT_TIMEOUT)

        assert handed_over_while_the_lock_was_held
        assert pause.result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE
        assert response.error_message == STOP_OVERTOOK_COMMAND_MESSAGE
        assert response.not_sent
        assert names_of_calls(helper_stand_in) == ["auto"]

    def test_a_stop_during_the_helper_start_refuses_the_command(
        self, stop_service, helper_stand_in, service_module, worker_threads
    ):
        """The last check before the handler compares the counter again."""
        channel = stop_service._command_channel
        real_begin_command = channel.begin_command
        pauses = []

        def begin_command_while_a_stop_arrives(**begin_arguments):
            real_begin_command(**begin_arguments)
            if not begin_arguments.get("for_a_stop"):
                # The command's own begin, with the turn held: a pause RPC
                # arrives and waits for the turn.
                pauses.append(worker_threads.submit(
                    stop_service.SendCommand, pause_request(), active_context()
                ))
                wait_until(stop_service, lambda s: s.stops_waiting == 1)

        channel.begin_command = begin_command_while_a_stop_arrives
        response = stop_service.SendCommand(feedrate_command(), active_context())

        assert response.error_message == STOP_OVERTOOK_COMMAND_MESSAGE
        assert response.not_sent
        # Only the pause is written, once the refused command gave the turn back.
        assert pauses[0].result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE
        assert names_of_calls(helper_stand_in) == ["auto"]

    def test_a_stop_after_the_last_check_is_still_caught_at_the_hand_over(
        self, stop_service, helper_stand_in, worker_threads, service_module
    ):
        """
        The gap between the command's own check (in _command) and its write:
        a stop accepted there refuses the message at the helper's admission
        gate, and nothing of the command is written.
        """
        real_gate = stop_service._admit_helper_message
        pauses = []

        def gate_while_a_stop_arrives():
            if not stop_service._sending_only_a_stop and not pauses:
                pauses.append(worker_threads.submit(
                    stop_service.SendCommand, pause_request(), active_context()
                ))
                wait_until(stop_service, lambda s: s.stops_waiting == 1)
            return real_gate()

        stop_service._command_channel.admission_gate = gate_while_a_stop_arrives
        response = stop_service.SendCommand(feedrate_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.error_message == STOP_OVERTOOK_COMMAND_MESSAGE
        assert response.not_sent
        assert pauses[0].result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE
        assert names_of_calls(helper_stand_in) == ["auto"]

    def test_a_jog_start_waiting_when_a_jog_stop_arrives_is_never_written(
        self, stop_service, helper_stand_in, worker_threads, mock_linuxcnc_stat
    ):
        block_next_call(helper_stand_in, "feedrate")
        busy = worker_threads.submit(stop_service.SendCommand, feedrate_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "feedrate"
        helper_stand_in.set_behaviour("feedrate", "")
        start = worker_threads.submit(stop_service.SendCommand, jog_start(), active_context())
        wait_until(stop_service, lambda s: s.commands_waiting == 1)
        stop = worker_threads.submit(stop_service.SendCommand, jog_stop(), active_context())

        start_response = start.result(timeout=THREAD_WAIT_TIMEOUT)
        answer_the_command_ahead_before_the_stop(helper_stand_in, "jog", busy)
        stop_response = stop.result(timeout=THREAD_WAIT_TIMEOUT)

        assert start_response.error_message == STOP_OVERTOOK_COMMAND_MESSAGE
        assert start_response.not_sent
        assert stop_response.acknowledged is True
        assert names_of_calls(helper_stand_in) == ["feedrate", "jog"]
        assert helper_stand_in.calls()[-1][1][0] == 100  # JOG_STOP in the fixture

    def test_a_stop_between_two_messages_cuts_the_command(
        self, stop_service, helper_stand_in, worker_threads, task
    ):
        block_next_call(helper_stand_in, "mist")
        coolant = worker_threads.submit(stop_service.SendCommand, coolant_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "mist"
        stop = worker_threads.submit(stop_service.SendCommand, estop_command(), active_context())
        wait_until(stop_service, lambda s: s.stops_waiting == 1)

        helper_stand_in.release()
        coolant_response = coolant.result(timeout=THREAD_WAIT_TIMEOUT)
        stop_response = stop.result(timeout=THREAD_WAIT_TIMEOUT)

        assert coolant_response.status == linuxcnc_pb2.RCS_ERROR
        assert coolant_response.error_message == STOP_CUT_COMMAND_MESSAGE
        assert not coolant_response.not_sent
        assert names_of_calls(helper_stand_in) == ["mist", "state"]
        # The mist message went out: it was recorded, and the stop after it.
        assert stop_response.linuxcnc_serial == FIRST_STAND_IN_SERIAL + 1
        assert FIRST_STAND_IN_SERIAL in stop_service._issued_linuxcnc_serials

    def test_program_open_is_one_call_and_is_not_cut(
        self, stop_service, helper_stand_in, worker_threads, tmp_path
    ):
        """The binding sends close and open in one call: a stop goes after it."""
        (tmp_path / "part.ngc").write_text("M2\n")
        stop_service._nc_files_dir = str(tmp_path)
        block_next_call(helper_stand_in, "program_open")
        program_open = worker_threads.submit(
            stop_service.SendCommand,
            linuxcnc_pb2.LinuxCNCCommand(program=linuxcnc_pb2.ProgramCommand(open="part.ngc")),
            active_context(),
        )
        assert helper_stand_in.wait_until_entered() == "program_open"
        stop = worker_threads.submit(stop_service.SendCommand, estop_command(), active_context())
        wait_until(stop_service, lambda s: s.stops_waiting == 1)

        open_response = answer_the_command_ahead_before_the_stop(
            helper_stand_in, "state", program_open
        )
        stop_response = stop.result(timeout=THREAD_WAIT_TIMEOUT)

        assert open_response.status == linuxcnc_pb2.RCS_DONE, open_response.error_message
        assert stop_response.acknowledged is True
        assert names_of_calls(helper_stand_in) == ["program_open", "state"]


class TestTheHold:
    def frozen_after_a_written_stop(self, service, helper_stand_in, task, worker_threads):
        """The task freezes; an E-stop is written and not taken."""
        task.frozen = True
        response = service.SendCommand(estop_command(), active_context())
        assert response.status == linuxcnc_pb2.RCS_DONE
        assert response.HasField("linuxcnc_serial")
        assert response.acknowledged is False
        return response

    def test_a_command_waits_for_the_stop_and_then_goes(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        bounds(hold_wait=NEVER)
        service = make_service(command_helper=True)
        self.frozen_after_a_written_stop(service, helper_stand_in, task, worker_threads)
        polls_before = task.stat.poll.call_count
        command = worker_threads.submit(service.SendCommand, feedrate_command(), active_context())
        wait_until_held(task, polls_before)
        assert not command.done()
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 1

        task.frozen = False  # the held command's next read sees the echo
        response = command.result(timeout=THREAD_WAIT_TIMEOUT)

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert names_of_calls(helper_stand_in) == ["state", "feedrate"]
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 0

    def test_a_command_is_refused_when_the_stop_is_not_taken_in_time(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        bounds(hold_wait=SHORT_BOUND)
        service = make_service(command_helper=True)
        self.frozen_after_a_written_stop(service, helper_stand_in, task, worker_threads)
        started = time.monotonic()

        response = service.SendCommand(feedrate_command(), active_context())

        assert response.error_message == STOP_NOT_TAKEN_MESSAGE
        assert response.not_sent
        assert time.monotonic() - started >= SHORT_BOUND * 0.9
        assert names_of_calls(helper_stand_in) == ["state"]

    def test_once_the_oldest_stop_is_untaken_for_the_wait_a_command_is_refused_at_once(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        # A wait far longer than the test: a command that waited would take
        # NEVER seconds, so finishing well within it shows it did not wait.
        bounds(hold_wait=NEVER)
        service = make_service(command_helper=True)
        self.frozen_after_a_written_stop(service, helper_stand_in, task, worker_threads)
        age_untaken_stops(service._command_lock, NEVER)
        started = time.monotonic()

        response = service.SendCommand(feedrate_command(), active_context())

        assert response.error_message == STOP_NOT_TAKEN_MESSAGE
        assert time.monotonic() - started < NEVER / 2

    def test_stops_are_never_held(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        bounds(hold_wait=SHORT_BOUND)
        service = make_service(command_helper=True)
        self.frozen_after_a_written_stop(service, helper_stand_in, task, worker_threads)
        age_untaken_stops(service._command_lock, SHORT_BOUND)

        response = service.SendCommand(program_abort(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert names_of_calls(helper_stand_in) == ["state", "abort"]

    def test_a_reconnect_to_the_same_linuxcnc_keeps_the_hold(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        """
        A fresh status channel of the same LinuxCNC still shows the echo
        behind the stop: the stop may still be in its queue, and holds.
        """
        bounds(hold_wait=SHORT_BOUND)
        service = make_service(command_helper=True)
        self.frozen_after_a_written_stop(service, helper_stand_in, task, worker_threads)

        assert service._connect() is True

        assert service.GetServerInfo(None, active_context()).stops_not_taken == 1
        refused = service.SendCommand(feedrate_command(), active_context())
        assert refused.error_message == STOP_NOT_TAKEN_MESSAGE
        task.frozen = False
        # A held command reads the status itself, sees the stop taken, and goes.
        # Still sending (the feed override would block again in the stand-in).
        assert service.SendCommand(mode_command(), active_context()).status == (
            linuxcnc_pb2.RCS_DONE
        )
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 0

    def test_a_read_on_the_old_channel_during_the_connect_does_not_end_the_hold(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        """
        The connect reads the new channel, then waits to publish; meanwhile
        the old channel reads a higher echo serial (commands other clients
        wrote before the stop were echoed). The new read is compared with
        the newest read from before it, so this is still the same LinuxCNC
        and the stop, not yet taken, keeps holding.
        """
        bounds(hold_wait=SHORT_BOUND)
        service = make_service(command_helper=True)
        (helper_stand_in.control_directory / "serial").write_text("200")
        self.frozen_after_a_written_stop(service, helper_stand_in, task, worker_threads)
        real_publish = service._publish_connection

        def publish_after_the_old_channel_read_on(*arguments, **keyword_arguments):
            service._newest_good_read = 150
            return real_publish(*arguments, **keyword_arguments)

        service._publish_connection = publish_after_the_old_channel_read_on
        with service._lock:
            assert service._connect() is True

        assert service.GetServerInfo(None, active_context()).stops_not_taken == 1

    def test_a_reconnect_to_a_linuxcnc_that_started_again_ends_the_hold(
        self, make_service, bounds, task, helper_stand_in, worker_threads, mock_linuxcnc_stat
    ):
        """Its echo serial went backwards: the stops written before are moot."""
        bounds(hold_wait=SHORT_BOUND)
        service = make_service(command_helper=True)
        self.frozen_after_a_written_stop(service, helper_stand_in, task, worker_threads)
        # Under the state lock, so no read can see the new LinuxCNC's echo
        # through the old channel first (the stand-in has one stat object
        # for every channel; a real old channel keeps the old one's).
        with service._lock:
            mock_linuxcnc_stat.echo_serial_number = 3
            assert service._connect() is True

        assert service.GetServerInfo(None, active_context()).stops_not_taken == 0

    def test_a_stop_linuxcnc_did_not_take_holds_nothing(
        self, stop_service, helper_stand_in
    ):
        helper_stand_in.set_behaviour("state", "write_fails")

        stop = stop_service.SendCommand(estop_command(), active_context())

        assert stop.status == linuxcnc_pb2.RCS_ERROR
        assert stop.not_sent
        assert stop_service.GetServerInfo(None, active_context()).stops_not_taken == 0
        assert stop_service.SendCommand(feedrate_command(), active_context()).status == (
            linuxcnc_pb2.RCS_DONE
        )

    def test_a_lost_stop_holds_until_a_later_stop_is_taken(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        bounds(hold_wait=SHORT_BOUND)
        service = make_service(command_helper=True)
        block_next_call(helper_stand_in, "state")
        stop = worker_threads.submit(service.SendCommand, estop_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "state"
        helper_stand_in.set_behaviour("state", "")
        helper_stand_in.release("exit")  # the helper dies holding the stop
        lost = stop.result(timeout=THREAD_WAIT_TIMEOUT)
        wait_until(service, lambda s: s.stops_not_taken == 1 and s.lost_stop_outstanding)

        refused = service.SendCommand(feedrate_command(), active_context())
        later_stop = service.SendCommand(program_abort(), active_context())
        accepted = service.SendCommand(feedrate_command(), active_context())

        assert lost.status == linuxcnc_pb2.RCS_ERROR
        assert not lost.not_sent
        assert refused.error_message == STOP_LOST_MESSAGE
        assert refused.not_sent
        assert later_stop.acknowledged is True
        assert accepted.status == linuxcnc_pb2.RCS_DONE
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 0


class TestServerInfo:
    def test_answers_while_the_turn_and_lock_are_held(
        self, stop_service, worker_threads
    ):
        give_back, holder = hold_the_turn(stop_service._command_lock)
        try:
            with stop_service._lock:
                info = worker_threads.submit(
                    stop_service.GetServerInfo, None, active_context()
                ).result(timeout=THREAD_WAIT_TIMEOUT)
        finally:
            give_back.set()
            holder.join(THREAD_WAIT_TIMEOUT)

        assert info.stops_not_taken == 0


class TestCommandLimit:
    def test_a_command_over_the_limit_is_refused_and_a_stop_is_not(
        self, make_service, bounds, task, helper_stand_in, worker_threads, service_module
    ):
        bounds()
        service = make_service(command_helper=True, max_concurrent_commands=1)
        block_next_call(helper_stand_in, "mode")
        blocked = worker_threads.submit(service.SendCommand, mode_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "mode"
        helper_stand_in.set_behaviour("mode", "")

        refused = service.SendCommand(feedrate_command(), active_context())
        stop = worker_threads.submit(service.SendCommand, estop_command(), active_context())
        wait_until(service, lambda s: s.stops_waiting == 1)
        helper_stand_in.release()

        assert refused.error_message == service_module.TOO_MANY_COMMANDS_MESSAGE
        assert refused.not_sent
        assert blocked.result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE
        assert stop.result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE
        # The count went down again on every way out.
        assert service._commands_in_progress == 0
        # Still sending (the feed override would block again in the stand-in).
        assert service.SendCommand(mode_command(), active_context()).status == (
            linuxcnc_pb2.RCS_DONE
        )

    def test_an_abort_leaves_the_count_right(self, make_service, service_module):
        service = make_service(max_concurrent_commands=1)
        service._connected = False
        context = active_context()
        context.abort.side_effect = Exception("aborted")

        with pytest.raises(Exception, match="aborted"):
            service.SendCommand(feedrate_command(), context)

        assert service._commands_in_progress == 0

    @pytest.fixture
    def server_module(self, service_module, mock_hal_module):
        with patch.dict(sys.modules, {"hal": mock_hal_module}):
            sys.modules.pop("linuxcnc_grpc.server", None)
            sys.modules.pop("linuxcnc_grpc.hal_service", None)
            yield importlib.import_module("linuxcnc_grpc.server")
        sys.modules.pop("linuxcnc_grpc.server", None)
        sys.modules.pop("linuxcnc_grpc.hal_service", None)

    @pytest.mark.parametrize(
        "max_workers, expected_limit",
        [(1, 2), (2, 2), (8, 2), (10, 3), (32, 14)],
    )
    def test_the_limit_leaves_workers_for_stops(
        self, server_module, max_workers, expected_limit
    ):
        assert server_module.command_limit(max_workers) == expected_limit

    def test_create_server_sets_it_with_32_workers_by_default(self, server_module, service_module):
        built_servicers = []
        real_servicer_class = server_module.LinuxCNCServiceServicer

        def build_and_remember(**servicer_arguments):
            servicer = real_servicer_class(**servicer_arguments)
            built_servicers.append(servicer)
            return servicer

        with patch.object(server_module, "LinuxCNCServiceServicer", build_and_remember), \
                patch.object(real_servicer_class, "_linuxcnc_is_reachable", return_value=True):
            server = server_module.create_server(
                host="127.0.0.1", port=0, error_channel_mode="off", command_helper=False
            )
        try:
            assert server_module.DEFAULT_MAX_WORKERS == 32
            assert built_servicers[0]._max_concurrent_commands == 14
        finally:
            server.stop(0)


    def test_both_pools_are_shut_down_after_the_transport_has_stopped(
        self, server_module, service_module
    ):
        """
        stop() leaves the pools usable while gRPC stops (it may still hand
        them a call), and shuts both down once the transport has terminated.
        """
        created_pools = []
        real_new_command_pool = server_module.new_command_pool
        real_new_general_pool = server_module.new_general_pool

        def remembered(make_pool):
            def make_and_remember(workers):
                pool = make_pool(workers)
                created_pools.append(pool)
                return pool
            return make_and_remember

        with patch.object(server_module, "new_command_pool", remembered(real_new_command_pool)), \
                patch.object(server_module, "new_general_pool", remembered(real_new_general_pool)), \
                patch.object(
                    service_module.LinuxCNCServiceServicer, "_linuxcnc_is_reachable",
                    return_value=True,
                ):
            server = server_module.create_server(
                host="127.0.0.1", port=0, error_channel_mode="off", command_helper=False
            )
        server.start()
        stopped = server.stop(0)

        assert stopped.wait(THREAD_WAIT_TIMEOUT)
        assert wait_for_condition(lambda: all(pool._shutdown for pool in created_pools))
        assert len(created_pools) == 2
        # A call handed to a pool after that is refused, not raised into gRPC.
        refused = created_pools[0].submit(lambda: None)
        assert refused.cancelled()


class TestWaitsEndOnEveryWayOut:
    def test_a_command_waiting_for_its_turn_is_refused_once_linuxcnc_is_gone(
        self, stop_service, helper_stand_in, worker_threads, service_module
    ):
        block_next_call(helper_stand_in, "mode")
        blocked = worker_threads.submit(stop_service.SendCommand, mode_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "mode"
        waiting = worker_threads.submit(stop_service.SendCommand, feedrate_command(), active_context())
        wait_until(stop_service, lambda s: s.commands_waiting == 1)

        stop_service._declare_linuxcnc_gone("test")
        response = waiting.result(timeout=THREAD_WAIT_TIMEOUT)
        helper_stand_in.release()
        blocked.result(timeout=THREAD_WAIT_TIMEOUT)

        assert response.error_message == service_module.LINUXCNC_GONE_MESSAGE
        assert response.not_sent

    def test_a_held_command_is_refused_once_linuxcnc_is_gone(
        self, make_service, bounds, task, helper_stand_in, worker_threads, service_module
    ):
        bounds()
        service = make_service(command_helper=True)
        task.frozen = True
        service.SendCommand(estop_command(), active_context())
        polls_before = task.stat.poll.call_count
        waiting = worker_threads.submit(service.SendCommand, feedrate_command(), active_context())
        wait_until_held(task, polls_before)

        service._declare_linuxcnc_gone("test")

        assert waiting.result(timeout=THREAD_WAIT_TIMEOUT).error_message == (
            service_module.LINUXCNC_GONE_MESSAGE
        )

    def test_a_held_command_whose_client_goes_away_gives_up(
        self, make_service, bounds, task, helper_stand_in, worker_threads, service_module
    ):
        bounds()
        service = make_service(command_helper=True)
        task.frozen = True
        service.SendCommand(estop_command(), active_context())
        context = active_context()
        polls_before = task.stat.poll.call_count
        waiting = worker_threads.submit(service.SendCommand, feedrate_command(), context)
        wait_until_held(task, polls_before)

        context.is_active.return_value = False

        assert waiting.result(timeout=THREAD_WAIT_TIMEOUT).error_message == (
            service_module.REQUEST_NO_LONGER_ACTIVE_MESSAGE
        )

    def test_a_held_command_is_refused_when_the_server_stops(
        self, make_service, bounds, task, helper_stand_in, worker_threads, service_module
    ):
        bounds()
        service = make_service(command_helper=True)
        task.frozen = True
        service.SendCommand(estop_command(), active_context())
        polls_before = task.stat.poll.call_count
        waiting = worker_threads.submit(service.SendCommand, feedrate_command(), active_context())
        wait_until_held(task, polls_before)

        service.close()

        assert waiting.result(timeout=THREAD_WAIT_TIMEOUT).error_message == (
            service_module.SERVER_SHUTTING_DOWN_MESSAGE
        )


class TestShutdown:
    def test_a_stop_waiting_for_its_turn_at_close_is_written(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        bounds()
        service = make_service(command_helper=True)
        block_next_call(helper_stand_in, "mode")
        blocked = worker_threads.submit(service.SendCommand, mode_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "mode"
        helper_stand_in.set_behaviour("mode", "")
        stop = worker_threads.submit(service.SendCommand, estop_command(), active_context())
        wait_until(service, lambda s: s.stops_waiting == 1)

        service.close()
        helper_stand_in.release()
        blocked.result(timeout=THREAD_WAIT_TIMEOUT)
        stop_response = stop.result(timeout=THREAD_WAIT_TIMEOUT)

        assert stop_response.status == linuxcnc_pb2.RCS_DONE, stop_response.error_message
        assert names_of_calls(helper_stand_in) == ["mode", "state"]


class BlockingInProcessCommand(InProcessCommand):
    """An in-process command object whose named calls wait for an event."""

    def __init__(self):
        super().__init__()
        self.block_method = None
        self.entered = threading.Event()
        self.go = threading.Event()
        # Names of calls whose release never came. The servicer may turn the
        # AssertionError raised for one into an RCS_ERROR answer, so tests
        # also assert this list is empty.
        self.release_timeouts = []

    def __getattr__(self, method_name):
        method = super().__getattr__(method_name)
        if method_name != self.block_method:
            return method

        # Bound now, before the call signals that it entered: once it has,
        # the test may call pass_the_block_to, which replaces self.entered
        # and self.go, and this call must still wait on the event it was
        # given, not on the next call's.
        entered = self.entered
        go = self.go

        def blocking_method(*arguments):
            entered.set()
            if not go.wait(THREAD_WAIT_TIMEOUT):
                self.release_timeouts.append(method_name)
                raise AssertionError(
                    f"{method_name} was not released within {THREAD_WAIT_TIMEOUT} s"
                )
            return method(*arguments)

        return blocking_method

    def pass_the_block_to(self, method_name):
        """Let the call waiting now go on; calls of method_name wait from now on."""
        waiting_call_go = self.go
        # New events first, then the method name: a call of method_name that
        # looks its method up in between already finds its own events.
        self.entered = threading.Event()
        self.go = threading.Event()
        self.block_method = method_name
        waiting_call_go.set()


class TestInProcess:
    def test_stops_go_first_and_overtaken_commands_are_refused(
        self, make_service, bounds, mock_linuxcnc_module, mock_linuxcnc_stat, worker_threads
    ):
        bounds()
        mock_linuxcnc_module.command.side_effect = BlockingInProcessCommand
        service = make_service()
        command_object = service._command_channel
        StandInTask(mock_linuxcnc_stat, lambda: command_object.serial)
        command_object.block_method = "mode"
        blocked = worker_threads.submit(service.SendCommand, mode_command(), active_context())
        assert command_object.entered.wait(THREAD_WAIT_TIMEOUT)
        waiting = worker_threads.submit(service.SendCommand, feedrate_command(), active_context())
        wait_until(service, lambda s: s.commands_waiting == 1)
        stop = worker_threads.submit(service.SendCommand, estop_command(), active_context())
        refused = waiting.result(timeout=THREAD_WAIT_TIMEOUT)
        # The stop's call waits until the mode change has answered, its last
        # status read included (see answer_the_command_ahead_before_the_stop).
        command_object.pass_the_block_to("state")

        assert blocked.result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE
        assert command_object.entered.wait(THREAD_WAIT_TIMEOUT)
        command_object.go.set()
        assert stop.result(timeout=THREAD_WAIT_TIMEOUT).acknowledged is True
        assert refused.error_message == STOP_OVERTOOK_COMMAND_MESSAGE
        assert [name for name, _ in command_object.calls] == ["mode", "state"]
        assert command_object.release_timeouts == []


class TestNotSentInProcess:
    def test_a_command_a_stop_overtakes_at_its_first_message_is_not_sent(
        self, make_service, bounds, mock_linuxcnc_module, mock_linuxcnc_stat, worker_threads
    ):
        bounds()
        service = make_service()
        real_validate = service._validate_joint_index
        pauses = []

        def validate_while_a_stop_arrives(*arguments, **keyword_arguments):
            # In the jog start's handler, with its turn held: a pause RPC
            # arrives and waits for the turn.
            pauses.append(worker_threads.submit(
                service.SendCommand, pause_request(), active_context()
            ))
            wait_until(service, lambda s: s.stops_waiting == 1)
            return real_validate(*arguments, **keyword_arguments)

        service._validate_joint_index = validate_while_a_stop_arrives

        response = service.SendCommand(jog_start(), active_context())

        assert response.error_message == STOP_OVERTOOK_COMMAND_MESSAGE
        assert response.not_sent
        # The pause goes out after it; the jog start never does.
        assert pauses[0].result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE
        assert [name for name, _ in service._command_channel.calls] == ["auto"]


# =============================================================================
# A status that cannot be read (LinuxCNC's task holds the status semaphore)
# =============================================================================


class TaskHoldingTheStatusSemaphore(StandInTask):
    """While semaphore_held, every poll fails the way a timed-out read does."""

    def __init__(self, stat, newest_serial, linuxcnc_error, timed_out_text):
        super().__init__(stat, newest_serial)
        self.semaphore_held = False
        self._linuxcnc_error = linuxcnc_error
        self._timed_out_text = timed_out_text

    def poll(self):
        if self.semaphore_held:
            raise self._linuxcnc_error(self._timed_out_text)
        super().poll()


@pytest.fixture
def holding_task(mock_linuxcnc_stat, helper_stand_in, mock_linuxcnc_module, service_module):
    return TaskHoldingTheStatusSemaphore(
        mock_linuxcnc_stat, newest_stand_in_serial(helper_stand_in),
        mock_linuxcnc_module.error, service_module.STATUS_READ_TIMED_OUT_ERROR,
    )


class TestStatusUnreadable:
    def test_the_hold_persists_while_unreadable_and_clears_on_the_first_good_read(
        self, make_service, bounds, holding_task, helper_stand_in, service_module
    ):
        bounds(hold_wait=SHORT_BOUND)
        service = make_service(command_helper=True)
        holding_task.frozen = True
        written = service.SendCommand(estop_command(), active_context())
        assert written.acknowledged is False
        holding_task.semaphore_held = True
        holding_task.frozen = False  # the task took it, but nobody can read that

        refused = service.SendCommand(feedrate_command(), active_context())

        assert refused.error_message == STOP_NOT_TAKEN_MESSAGE
        assert refused.not_sent
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 1
        holding_task.semaphore_held = False
        # The next command reads the status first, sees the stop taken, and goes.
        # Still sending (the feed override would block again in the stand-in).
        assert service.SendCommand(mode_command(), active_context()).status == (
            linuxcnc_pb2.RCS_DONE
        )
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 0

    def test_a_held_command_gets_the_hold_text_before_the_unreadable_refusal(
        self, make_service, bounds, holding_task, helper_stand_in
    ):
        """Decided order: the hold is checked first, while the command waits."""
        bounds(hold_wait=SHORT_BOUND)
        service = make_service(command_helper=True)
        holding_task.frozen = True
        service.SendCommand(estop_command(), active_context())
        holding_task.semaphore_held = True

        refused = service.SendCommand(jog_start(), active_context())  # index checked by status

        assert refused.error_message == STOP_NOT_TAKEN_MESSAGE
        assert refused.not_sent

    def test_a_stop_is_accepted_and_answered_without_a_readable_status(
        self, make_service, bounds, holding_task, helper_stand_in
    ):
        bounds()
        service = make_service(command_helper=True)
        holding_task.semaphore_held = True
        started = time.monotonic()

        answer = service.SendCommand(jog_stop(index=2), active_context())  # index: fixed bounds

        assert time.monotonic() - started < NEVER / 2
        assert answer.status == linuxcnc_pb2.RCS_DONE, answer.error_message
        # Taken is claimed only from a read that succeeded.
        assert not answer.HasField("acknowledged")
        assert names_of_calls(helper_stand_in) == ["jog"]
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 1
        holding_task.semaphore_held = False

        def read_and_look():
            # A new status channel is tried only at intervals after a hold.
            service.GetStatus(linuxcnc_pb2.GetStatusRequest(), active_context())
            return service.GetServerInfo(None, active_context()).stops_not_taken == 0

        assert wait_for_condition(read_and_look)


# =============================================================================
# A stop's path to the writer reads no status and waits for no state lock
# =============================================================================

SIX_STOPS = {
    "estop": lambda: estop_command(),
    "machine_off": lambda: machine_off(),
    "abort": lambda: program_abort(),
    "pause": lambda: linuxcnc_pb2.LinuxCNCCommand(program=linuxcnc_pb2.ProgramCommand(pause=True)),
    "jog_stop": lambda: jog_stop(index=1),
    "spindle_off": lambda: spindle_off(spindle=0),
}
STOP_METHOD = {
    "estop": "state", "machine_off": "state", "abort": "abort", "pause": "auto",
    "jog_stop": "jog", "spindle_off": "spindle",
}
# How long a stop may take to reach the helper while the state lock is held
# and every status read blocks; far below LinuxCNC's own waits, far above a
# loaded runner's scheduling.
HAND_OVER_WITHIN = 5.0
# How long BlockedStatus keeps the status blocked at most: longer than any
# wait for a hand-over, so a stop that needed the status could not pass.
BLOCKED_FOR_AT_MOST = 3 * THREAD_WAIT_TIMEOUT


class RecordingLock:
    """
    Stands in for the servicer's state lock and records, in order, which
    thread tried to take it; the events list is shared with BlockedStatus.
    """

    def __init__(self, wrapped_lock, events):
        self._wrapped_lock = wrapped_lock
        self._events = events

    def acquire(self, *arguments, **keyword_arguments):
        self._events.append((threading.current_thread().name, "state lock"))
        return self._wrapped_lock.acquire(*arguments, **keyword_arguments)

    def release(self):
        self._wrapped_lock.release()

    def _is_owned(self):
        return self._wrapped_lock._is_owned()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exception_details):
        self.release()


class BlockedStatus:
    """
    Another thread holds the state lock, and every status poll blocks on an
    Event: what a GetStatus stuck in a read of a held status buffer does.
    Records every attempt to take the state lock, every status poll and
    every hand-over of a stop, in order (events), so a test can list what
    happened on a stop's way to the writer.
    """

    def __init__(self, service, stat):
        self.service = service
        self.release_polls = threading.Event()
        self.events = []
        self._lock_taken = threading.Event()
        self._give_back = threading.Event()
        real_side_effect = stat.poll.side_effect

        def blocking_poll(*arguments):
            self.events.append((threading.current_thread().name, "status read"))
            self.release_polls.wait(BLOCKED_FOR_AT_MOST)
            if callable(real_side_effect):
                return real_side_effect(*arguments)
            return None

        stat.poll.side_effect = blocking_poll
        self._real_lock = service._lock
        self._holder = threading.Thread(target=self._hold, name="blocked-status-read")
        self._holder.start()
        assert self._lock_taken.wait(THREAD_WAIT_TIMEOUT)
        service._lock = RecordingLock(self._real_lock, self.events)
        command_channel = service._command_channel
        real_forward = command_channel._forward

        def forward_and_record(method_name, arguments):
            # The request goes to the helper's pipe from here.
            self.events.append((threading.current_thread().name, "hand-over"))
            return real_forward(method_name, arguments)

        command_channel._forward = forward_and_record

    def _hold(self):
        with self._real_lock:
            self._lock_taken.set()
            self._give_back.wait(BLOCKED_FOR_AT_MOST)

    def wait_for_hand_overs(self, count):
        """Whether count hand-overs are recorded within THREAD_WAIT_TIMEOUT."""
        give_up_at = time.monotonic() + THREAD_WAIT_TIMEOUT
        while sum(1 for _, event in self.events if event == "hand-over") < count:
            if time.monotonic() >= give_up_at:
                return False
            time.sleep(0.01)
        return True

    def before_the_first_hand_over(self):
        """The recorded events up to the first hand-over (all of them if none)."""
        for position, (_, event) in enumerate(self.events):
            if event == "hand-over":
                return self.events[:position]
        return list(self.events)

    def end(self):
        self.release_polls.set()
        self._give_back.set()
        self._holder.join(THREAD_WAIT_TIMEOUT)
        self.service._lock = self._real_lock


def service_module_class(name):
    return getattr(sys.modules["linuxcnc_grpc.linuxcnc_service"], name)


def wait_for_call(helper_stand_in, method_name, timeout):
    give_up_at = time.monotonic() + timeout
    while time.monotonic() < give_up_at:
        if method_name in names_of_calls(helper_stand_in):
            return True
        time.sleep(0.01)
    return False


class TestStopsNeedNoStatus:
    @pytest.mark.parametrize("stop_name", sorted(SIX_STOPS))
    @pytest.mark.parametrize("helper_state", ["alive", "dead", "after_close", "gone"])
    def test_a_stop_reaches_the_writer_while_the_status_is_blocked(
        self, make_service, bounds, task, helper_stand_in, worker_threads, mock_linuxcnc_stat,
        service_module, stop_name, helper_state,
    ):
        bounds()
        service = make_service(command_helper=True)
        if helper_state == "dead":
            os.kill(service._command_channel.process_id, signal.SIGKILL)
            os.waitpid(service._command_channel.process_id, 0)
        elif helper_state == "after_close":
            service.close()
        elif helper_state == "gone":
            with without_the_gone_reporter(service_module):
                service._declare_linuxcnc_gone("test")
        # The child's own status check would hang too, for a helper that
        # has to be started for the stop.
        helper_stand_in.set_behaviour("stat.poll", "hang")
        blocked = BlockedStatus(service, mock_linuxcnc_stat)
        try:
            answer = worker_threads.submit(
                service.SendCommand, SIX_STOPS[stop_name](), active_context()
            )
            # The status stays blocked for much longer than this wait, so a
            # stop that needed a read or the state lock would not get here.
            handed_over = blocked.wait_for_hand_overs(1)
            before_hand_over = blocked.before_the_first_hand_over()
            # A second, different stop under the same blocked status.
            second_name = "jog_stop" if stop_name != "jog_stop" else "estop"
            second_answer = worker_threads.submit(
                service.SendCommand, SIX_STOPS[second_name](), active_context()
            )
            second_handed_over = blocked.wait_for_hand_overs(2)
            hand_overs = [event for _, event in blocked.events if event == "hand-over"]
        finally:
            blocked.end()
        response = answer.result(timeout=THREAD_WAIT_TIMEOUT)
        second_answer.result(timeout=THREAD_WAIT_TIMEOUT)
        written = wait_for_call(helper_stand_in, STOP_METHOD[stop_name], THREAD_WAIT_TIMEOUT)
        print(
            f"INVENTORY {stop_name:12} helper {helper_state:11} before hand-over: "
            + (", ".join(f"{event} by {thread}" for thread, event in before_hand_over) or "none")
        )

        assert handed_over, (
            f"{stop_name} was not handed to a helper while the status was blocked "
            f"(recorded: {blocked.events})"
        )
        assert before_hand_over == []
        assert second_handed_over
        assert len(hand_overs) == 2
        assert written
        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message

    def test_a_stop_after_a_command_that_found_its_helper_dead(
        self, make_service, bounds, task, helper_stand_in, worker_threads, mock_linuxcnc_stat
    ):
        """
        The helper died while idle and the child's status check would hang.
        A feed override replaces the helper before it waits for its turn
        (that start, with the check, hangs without any lock held); an E-stop
        arriving meanwhile starts its own helper without the check and is
        handed over at once. The feed override it overtook is not sent.
        """
        bounds()
        service = make_service(command_helper=True)
        os.kill(service._command_channel.process_id, signal.SIGKILL)
        os.waitpid(service._command_channel.process_id, 0)
        helper_stand_in.set_behaviour("stat.poll", "hang")
        command = worker_threads.submit(service.SendCommand, feedrate_command(), active_context())
        time.sleep(0.2)  # the command's helper start is under way
        started = time.monotonic()
        stop = worker_threads.submit(service.SendCommand, estop_command(), active_context())

        handed_over = wait_for_call(helper_stand_in, "state", HAND_OVER_WITHIN)
        handed_over_after = time.monotonic() - started
        command_response = command.result(timeout=THREAD_WAIT_TIMEOUT)

        assert handed_over
        assert handed_over_after < 2.0, f"handed over after {handed_over_after:.2f} s"
        assert stop.result(timeout=THREAD_WAIT_TIMEOUT).status == linuxcnc_pb2.RCS_DONE
        assert command_response.not_sent
        assert names_of_calls(helper_stand_in) == ["state"]


class TestHelperStartForAStop:
    @pytest.mark.parametrize("helper_state", ["dead", "after_close", "gone"])
    def test_a_helper_started_for_a_stop_makes_no_status_check(
        self, make_service, bounds, task, helper_stand_in, service_module, helper_state
    ):
        """
        The child's own status check would hang (a status buffer whose
        semaphore is held, with a long read timeout): a stop's helper skips
        it and is ready as soon as its command channel is open.
        """
        bounds()
        service = make_service(command_helper=True)
        if helper_state == "dead":
            os.kill(service._command_channel.process_id, signal.SIGKILL)
            os.waitpid(service._command_channel.process_id, 0)
        elif helper_state == "after_close":
            service.close()
        else:
            with without_the_gone_reporter(service_module):
                service._declare_linuxcnc_gone("test")
        helper_stand_in.set_behaviour("stat.poll", "hang")

        response = service.SendCommand(estop_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message
        assert names_of_calls(helper_stand_in) == ["state"]
        stop_helper_process_id = helper_stand_in.process_ids()[0]
        assert stop_helper_process_id not in helper_stand_in.processes_that_polled()

    def test_a_command_that_is_not_a_stop_starts_its_helper_with_the_check(
        self, stop_service, helper_stand_in
    ):
        os.kill(stop_service._command_channel.process_id, signal.SIGKILL)
        os.waitpid(stop_service._command_channel.process_id, 0)

        response = stop_service.SendCommand(feedrate_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert helper_stand_in.process_ids()[0] in helper_stand_in.processes_that_polled()


class TestWorkerBudget:
    """
    On a real server, with the general pool full (every stream and watcher
    the budget allows, uncounted unary calls blocked, more queued behind
    them) and every command the limit allows in progress, an E-stop's
    handler runs at once, in the command pool, and its answer is prompt.
    """

    def test_an_e_stop_is_handled_with_the_general_pool_full(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        import grpc
        from grpc_health.v1 import health_pb2, health_pb2_grpc
        from linuxcnc_pb import linuxcnc_pb2_grpc
        from linuxcnc_grpc.call_budget import (
            COMMAND_POOL_THREAD_PREFIX,
            CommandPoolRouter,
            LongLivedCallBudget,
            new_command_pool,
            worker_budget,
        )
        from linuxcnc_grpc.health_service import HealthServicer

        max_workers = 10
        budget = worker_budget(max_workers)
        assert budget == (4, 4, 5, 3)
        bounds()
        service = make_service(command_helper=True, max_concurrent_commands=budget.commands)
        handler_starts = {}
        real_send_command = service.SendCommand

        def recording_send_command(request, context):
            if request.WhichOneof("command") == "state":
                handler_starts["e_stop"] = (time.monotonic(), threading.current_thread().name)
            return real_send_command(request, context)

        service.SendCommand = recording_send_command
        command_pool = new_command_pool(budget.command_workers)
        server = grpc.server(
            futures.ThreadPoolExecutor(max_workers=max_workers),
            interceptors=[
                CommandPoolRouter(command_pool), LongLivedCallBudget(budget.long_lived_calls)
            ],
        )
        linuxcnc_pb2_grpc.add_LinuxCNCServiceServicer_to_server(service, server)
        health_pb2_grpc.add_HealthServicer_to_server(
            HealthServicer(max_concurrent_watchers=budget.health_watchers), server
        )
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        stub = linuxcnc_pb2_grpc.LinuxCNCServiceStub(channel)
        health_stub = health_pb2_grpc.HealthStub(channel)
        open_calls = []
        status_reads = []
        state_lock_held = threading.Event()
        give_the_state_lock_back = threading.Event()

        def hold_the_state_lock():
            with service._lock:
                state_lock_held.set()
                give_the_state_lock_back.wait(THREAD_WAIT_TIMEOUT)

        state_lock_holder = threading.Thread(target=hold_the_state_lock)
        try:
            for _ in range(budget.long_lived_calls):
                stream = stub.StreamStatus(linuxcnc_pb2.StreamStatusRequest(interval_ms=1000))
                next(stream)
                open_calls.append(stream)
            for _ in range(budget.health_watchers):
                watch = health_stub.Watch(health_pb2.HealthCheckRequest(service=""))
                next(watch)
                open_calls.append(watch)
            # Uncounted calls: GetStatus blocked behind the state lock takes
            # the general pool's last two threads, and three more queue.
            state_lock_holder.start()
            assert state_lock_held.wait(THREAD_WAIT_TIMEOUT)
            for _ in range(5):
                status_reads.append(
                    stub.GetStatus.future(linuxcnc_pb2.GetStatusRequest(), timeout=NEVER)
                )
            # Every command the limit allows: one blocked in its send, two
            # waiting behind it.
            block_next_call(helper_stand_in, "mode")
            blocked = stub.SendCommand.future(mode_command(), timeout=NEVER)
            assert helper_stand_in.wait_until_entered() == "mode"
            helper_stand_in.set_behaviour("mode", "")
            waiting = [
                stub.SendCommand.future(feedrate_command(), timeout=NEVER),
                stub.SendCommand.future(coolant_command(), timeout=NEVER),
            ]
            wait_until(service, lambda s: s.commands_waiting == 2)
            # The general pool is full: a further unary call queues.
            assert not status_reads[-1].done()
            refused_command = stub.SendCommand(coolant_command(), timeout=5)

            sent_at = time.monotonic()
            e_stop_call = stub.SendCommand.future(estop_command(), timeout=NEVER)
            # Its handler takes its place ahead of the waiting commands; it
            # is written once the blocked command's call returns.
            wait_until(service, lambda s: s.stops_waiting == 1)
            give_the_state_lock_back.set()
            helper_stand_in.release()
            e_stop = e_stop_call.result(timeout=THREAD_WAIT_TIMEOUT)
            blocked_response = blocked.result(timeout=THREAD_WAIT_TIMEOUT)
            waiting_responses = [call.result(timeout=THREAD_WAIT_TIMEOUT) for call in waiting]
            for status_read in status_reads:
                status_read.result(timeout=THREAD_WAIT_TIMEOUT)
        finally:
            give_the_state_lock_back.set()
            if state_lock_holder.ident:
                state_lock_holder.join(THREAD_WAIT_TIMEOUT)
            for call in open_calls:
                call.cancel()
            channel.close()
            server.stop(0).wait(THREAD_WAIT_TIMEOUT)
            command_pool.shutdown(wait=False)

        handler_started_at, handler_thread = handler_starts["e_stop"]
        assert handler_thread.startswith(COMMAND_POOL_THREAD_PREFIX)
        assert handler_started_at - sent_at < 0.5
        assert refused_command.error_message == service_module_message("TOO_MANY_COMMANDS_MESSAGE")
        assert e_stop.status == linuxcnc_pb2.RCS_DONE
        assert blocked_response.status == linuxcnc_pb2.RCS_DONE
        for waiting_response in waiting_responses:
            assert waiting_response.error_message == STOP_OVERTOOK_COMMAND_MESSAGE
        assert names_of_calls(helper_stand_in) == ["mode", "state"]


def service_module_message(name):
    return getattr(sys.modules["linuxcnc_grpc.linuxcnc_service"], name)


class TestStopAgainstAnotherLinuxCNCsStatus:
    def test_a_stop_judged_against_a_status_already_past_its_serial(
        self, make_service, bounds, mock_linuxcnc_stat, helper_stand_in
    ):
        """
        The newest good read had already echoed past the serial the stop
        got: the status is another LinuxCNC's. The stop went out, nothing
        is claimed about it, it holds nothing, and its path declares nothing
        (finding LinuxCNC gone is left to the instance watch and to the
        commands that are not stops).
        """
        from test_command_helper import read_status_once

        bounds()
        service = make_service(command_helper=True)
        read_status_once(service, mock_linuxcnc_stat, FIRST_STAND_IN_SERIAL + 3)

        response = service.SendCommand(estop_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert response.linuxcnc_serial == FIRST_STAND_IN_SERIAL
        assert not response.HasField("acknowledged")
        assert FIRST_STAND_IN_SERIAL not in service._issued_linuxcnc_serials
        assert service._linuxcnc_gone_reason is None
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 0


class TestReconnectDuringAnUntakenStop:
    def test_a_reconnect_to_the_same_linuxcnc_keeps_the_hold(
        self, make_service, bounds, task, helper_stand_in, service_module, mock_linuxcnc_module
    ):
        """
        The status channel fails (not a timed-out read) under a GetStatus,
        which reconnects; the new channel shows the same LinuxCNC with the
        echo still behind the stop: the hold persists until the task takes it.
        """
        bounds(hold_wait=SHORT_BOUND)
        service = make_service(command_helper=True)
        task.frozen = True
        written = service.SendCommand(estop_command(), active_context())
        assert written.acknowledged is False
        generation_before = service._connection_generation
        real_poll = task.poll
        failures = [1]

        def poll_that_fails_once():
            if failures:
                failures.pop()
                raise mock_linuxcnc_module.error("emcStatusBuffer invalid err=3")
            real_poll()

        with patch.object(
            service_module.LinuxCNCServiceServicer, "_linuxcnc_is_reachable", return_value=True
        ), patch.object(service_module, "INITIAL_RECONNECT_INTERVAL", 0.01):
            task.stat.poll.side_effect = poll_that_fails_once
            service.GetStatus(linuxcnc_pb2.GetStatusRequest(), active_context())
            assert service._connection_generation > generation_before

        assert service.GetServerInfo(None, active_context()).stops_not_taken == 1
        refused = service.SendCommand(feedrate_command(), active_context())
        assert refused.error_message == STOP_NOT_TAKEN_MESSAGE
        # The new connection does not know the latest command, and a stop
        # is held: not "nothing sent, so done".
        wait = service.WaitComplete(
            linuxcnc_pb2.WaitCompleteRequest(timeout=SHORT_BOUND), active_context()
        )
        assert wait.status == linuxcnc_pb2.RCS_ERROR
        assert wait.error_message == service_module.WAIT_CONNECTION_CHANGED_MESSAGE
        task.frozen = False
        # A command reads the status first, sees the stop taken, and goes.
        # Still sending (the feed override would block again in the stand-in).
        assert service.SendCommand(mode_command(), active_context()).status == (
            linuxcnc_pb2.RCS_DONE
        )
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 0


def wait_for_condition(condition, timeout=THREAD_WAIT_TIMEOUT):
    give_up_at = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= give_up_at:
            return False
        time.sleep(0.01)
    return True


# =============================================================================
# A failure at any statement of a stop's turn
# =============================================================================

# What runs in a stop's RPC thread from taking the turn to giving it back,
# in the servicer and in the scheduler.
STOP_TURN_FUNCTIONS = {
    "src/linuxcnc_grpc/linuxcnc_service.py": (
        "_send_stop", "_send_holding_the_turn", "_status_can_judge", "_record_dispatch",
        "_begin_outstanding_dispatch", "_finish_outstanding_dispatch", "_nothing_was_written",
        "_linuxcnc_took_a_message", "_admit_helper_message", "_command",
    ),
    "src/linuxcnc_grpc/command_scheduler.py": (
        "take_stop_turn", "_hand_turn_to_next_stop_locked", "_choose_next_stop_locked",
        "stop_written", "stop_lost", "_stop_taken_locked", "_update_hold_locked",
        "release_if_owned", "_release_locked",
    ),
}


def statement_lines(functions_by_file):
    """(file, function, line) for every statement of the named functions, from the source."""
    import ast
    import pathlib

    lines = []
    for relative_path, function_names in functions_by_file.items():
        source_path = pathlib.Path(__file__).parent.parent / relative_path
        for node in ast.walk(ast.parse(source_path.read_text())):
            if isinstance(node, ast.FunctionDef) and node.name in function_names:
                body = node.body
                if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                    body = body[1:]  # the docstring
                for statement in body:
                    for inner in ast.walk(statement):
                        # A try or pass line runs no code, so nothing real
                        # can raise there (an exception injected at a try
                        # line, before the block it opens, is not even seen
                        # by an enclosing with statement in CPython 3.12).
                        if isinstance(inner, ast.stmt) and not isinstance(
                            inner, (ast.FunctionDef, ast.Try, ast.Pass)
                        ):
                            lines.append((pathlib.Path(relative_path).name, node.name, inner.lineno))
    return sorted(set(lines))


class InjectedEnd(BaseException):
    """What the tracer raises: not an Exception, so no `except Exception` absorbs it."""


class TestAFailureAtAnyStatementOfAStopsTurn:
    """
    The stop's RPC thread raises at one statement between taking its turn
    and giving it back (the first time that line runs in it). Whatever it
    was doing, the turn is free again, no stop is left waiting, the hold
    count matches what the hold holds, and a later stop is written and,
    once a read shows it taken, nothing holds any more. Lines the scenario
    never reaches (error branches) inject nothing and check the same.
    """

    @pytest.mark.parametrize("file_name, function_name, line_number", statement_lines(STOP_TURN_FUNCTIONS))
    @pytest.mark.parametrize("raised", [InjectedEnd, RuntimeError])
    def test_the_turn_and_the_hold_stay_consistent(
        self, make_service, bounds, task, helper_stand_in, file_name, function_name,
        line_number, raised,
    ):
        bounds()
        service = make_service(command_helper=True)
        injected = []

        def line_tracer(frame, event, _argument):
            if (
                not injected
                and event == "line"
                and frame.f_code.co_name == function_name
                and frame.f_lineno == line_number
                and frame.f_code.co_filename.endswith(file_name)
            ):
                injected.append(line_number)
                raise raised("injected")
            return line_tracer

        def thread_tracer(frame, event, _argument):
            if threading.current_thread().name != "stop-rpc" or injected:
                return None
            return line_tracer

        outcome = {}

        def stop_rpc():
            try:
                outcome["response"] = service.SendCommand(estop_command(), active_context())
            except BaseException as escaped:
                outcome["escaped"] = escaped

        previous_tracer = threading.gettrace()
        threading.settrace(thread_tracer)
        try:
            stop_thread = threading.Thread(target=stop_rpc, name="stop-rpc")
            stop_thread.start()
        finally:
            threading.settrace(previous_tracer)
        stop_thread.join(THREAD_WAIT_TIMEOUT)

        assert not stop_thread.is_alive()
        scheduler = service._command_lock
        assert not scheduler.turn_is_held
        assert scheduler.stops_waiting == 0
        assert scheduler.stops_not_taken == (
            len(scheduler._untaken_stops) + len(scheduler._lost_stops)
        )
        calls_before = len(names_of_calls(helper_stand_in))
        later = service.SendCommand(machine_off(), active_context())
        assert later.status == linuxcnc_pb2.RCS_DONE, later.error_message
        assert names_of_calls(helper_stand_in)[calls_before:] == ["state"]
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 0


class TestPerTurnFieldsAfterTheTurnPassed:
    def test_a_command_ending_after_its_turn_leaves_the_next_holders_stop_check(
        self, make_service, bounds, task, helper_stand_in, worker_threads, service_module
    ):
        """
        Command A has given its turn back and is still finishing (its helper
        check after the turn); coolant B holds the turn and is between its
        two messages. When A finishes, B's stop check must still be there: an
        E-stop accepted meanwhile cuts B before flood.
        """
        from linuxcnc_grpc.command_helper import HelperCommandChannel

        bounds()
        service = make_service(command_helper=True)
        real_restart_if_lost = HelperCommandChannel.restart_if_lost
        command_a = {}
        a_after_its_turn = threading.Event()
        let_a_finish = threading.Event()

        def restart_held_for_a(channel, **restart_options):
            if (
                threading.current_thread() is command_a.get("thread")
                and "feedrate" in names_of_calls(helper_stand_in)
                and not service._command_lock.held_by_this_thread()
            ):
                a_after_its_turn.set()
                let_a_finish.wait(THREAD_WAIT_TIMEOUT)
            return real_restart_if_lost(channel, **restart_options)

        with patch.object(HelperCommandChannel, "restart_if_lost", restart_held_for_a):
            command_a["thread"] = threading.Thread(
                target=lambda: command_a.update(
                    response=service.SendCommand(feedrate_command(), active_context())
                )
            )
            command_a["thread"].start()
            assert a_after_its_turn.wait(THREAD_WAIT_TIMEOUT)
            block_next_call(helper_stand_in, "mist")
            command_b = worker_threads.submit(
                service.SendCommand, coolant_command(), active_context()
            )
            assert helper_stand_in.wait_until_entered() == "mist"
            helper_stand_in.set_behaviour("mist", "")
            let_a_finish.set()
            command_a["thread"].join(THREAD_WAIT_TIMEOUT)
            e_stop = worker_threads.submit(service.SendCommand, estop_command(), active_context())
            wait_until(service, lambda s: s.stops_waiting == 1)
            helper_stand_in.release()
            b_response = command_b.result(timeout=THREAD_WAIT_TIMEOUT)
            e_stop.result(timeout=THREAD_WAIT_TIMEOUT)

        assert command_a["response"].status == linuxcnc_pb2.RCS_DONE
        assert b_response.error_message == STOP_CUT_COMMAND_MESSAGE
        assert names_of_calls(helper_stand_in) == ["feedrate", "mist", "state"]


class TestTurnRetry:
    """A command whose preparation went stale while it waited gives the turn back and prepares again."""

    @staticmethod
    def count_preparations(service, after_the_first=None):
        preparations = []
        real_prepare = service._prepare_before_the_turn

        def counted_prepare(*arguments):
            result = real_prepare(*arguments)
            preparations.append(result)
            if len(preparations) == 1 and after_the_first is not None:
                after_the_first()
            return result

        service._prepare_before_the_turn = counted_prepare
        return preparations

    def test_a_reconnect_after_the_preparation_makes_it_prepare_again(
        self, make_service, bounds, task, helper_stand_in
    ):
        bounds()
        service = make_service(command_helper=True)

        def a_reconnect():
            service._connection_generation += 1

        preparations = self.count_preparations(service, a_reconnect)
        response = service.SendCommand(feedrate_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message
        assert len(preparations) == 2
        assert names_of_calls(helper_stand_in) == ["feedrate"]
        assert not service._command_lock.turn_is_held

    def test_a_helper_that_died_after_the_preparation_is_replaced_off_the_turn(
        self, make_service, bounds, task, helper_stand_in
    ):
        bounds()
        service = make_service(command_helper=True)
        first_process_id = service._command_channel.process_id
        preparations = self.count_preparations(service, lambda: kill_the_helper(service))

        response = service.SendCommand(feedrate_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message
        assert len(preparations) == 2
        (feedrate_process_id,) = helper_stand_in.process_ids()
        assert feedrate_process_id != first_process_id

    def test_a_preparation_that_never_holds_is_refused_without_sending(
        self, make_service, bounds, task, helper_stand_in, service_module
    ):
        bounds()
        service = make_service(command_helper=True)
        preparations = self.count_preparations(service)
        service._preparation_still_holds = lambda preparation: False

        response = service.SendCommand(feedrate_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.not_sent
        assert response.error_message == service_module.PREPARATION_KEPT_FAILING_MESSAGE
        assert len(preparations) == service_module.MAX_TURN_ATTEMPTS
        assert helper_stand_in.calls() == []
        assert not service._command_lock.turn_is_held




# =============================================================================
# A stop never waits on a helper that has not started a command's call
# =============================================================================


def stop_the_helper(service):
    """SIGSTOP the servicer's helper: it reads nothing and answers nothing."""
    process_id = service._command_channel.process_id
    os.kill(process_id, signal.SIGSTOP)
    return process_id


def continue_if_alive(process_id):
    try:
        os.kill(process_id, signal.SIGCONT)
    except ProcessLookupError:
        pass


class TestAHelperThatDoesNotStartTheCall:
    def test_a_stop_waiting_behind_it_is_written_on_a_new_helper_within_the_start_timeout(
        self, make_service, bounds, task, helper_stand_in, worker_threads, service_module
    ):
        """
        The helper is stopped before it reads a feed override: no "started"
        line comes, the helper is killed with the request unread, and the
        command is not sent (certain: the helper writes "started" before it
        calls into LinuxCNC). The E-stop waiting behind it is written on a
        new helper, well within LinuxCNC's own wait.
        """
        from linuxcnc_grpc.command_helper import HELPER_CALL_START_TIMEOUT

        bounds()
        service = make_service(command_helper=True)
        stopped_helper = stop_the_helper(service)
        try:
            command = worker_threads.submit(service.SendCommand, feedrate_command(), active_context())
            wait_until(service, lambda s: s.turn_is_held)
            sent_at = time.monotonic()
            stop = worker_threads.submit(service.SendCommand, estop_command(), active_context())
            stop_response = stop.result(timeout=THREAD_WAIT_TIMEOUT)
            stop_seconds = time.monotonic() - sent_at
            command_response = command.result(timeout=THREAD_WAIT_TIMEOUT)
        finally:
            continue_if_alive(stopped_helper)

        assert command_response.status == linuxcnc_pb2.RCS_ERROR
        assert command_response.not_sent
        assert stop_response.status == linuxcnc_pb2.RCS_DONE, stop_response.error_message
        assert stop_seconds < HELPER_CALL_START_TIMEOUT + 2.0
        assert names_of_calls(helper_stand_in) == ["state"]
        assert stopped_helper not in helper_stand_in.process_ids()

    def test_a_stop_whose_helper_died_before_its_write_is_sent_once_more(
        self, make_service, bounds, task, helper_stand_in, service_module
    ):
        """
        The helper dies between the stop's readiness check and its write:
        the line never reached it, so non-delivery is certain, and the stop
        is written once more through a new helper.
        """
        from linuxcnc_grpc import command_helper

        bounds()
        service = make_service(command_helper=True)
        real_write_request = command_helper._HelperProcess.write_request
        killed = []

        def die_before_the_first_stop_write(process, request_line, *write_arguments):
            if b'"state"' in request_line and not killed:
                killed.append(process.process_id)
                os.kill(process.process_id, signal.SIGKILL)
                process._popen.wait(timeout=THREAD_WAIT_TIMEOUT)
            return real_write_request(process, request_line, *write_arguments)

        with patch.object(command_helper._HelperProcess, "write_request", die_before_the_first_stop_write):
            response = service.SendCommand(estop_command(), active_context())

        assert killed
        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message
        assert names_of_calls(helper_stand_in) == ["state"]
        assert helper_stand_in.process_ids()[0] != killed[0]


def failing_drain_of(stopped_helper_process_id, service):
    """
    os.set_blocking as command_helper calls it, failing for the reply pipe of
    the given helper: the read of what that helper wrote before it was
    killed cannot even begin.
    """
    real_set_blocking = os.set_blocking
    channel = service._command_channel
    reply_descriptor = channel._process._popen.stdout.fileno()
    assert channel._process.process_id == stopped_helper_process_id

    def set_blocking(descriptor, blocking):
        if descriptor == reply_descriptor:
            raise OSError("the reply pipe cannot be set up for the drain")
        return real_set_blocking(descriptor, blocking)

    return set_blocking


def wait_for_start_that_ends_once_the_call_has_begun(helper_stand_in, wait_ended):
    """
    _HelperProcess.read_reply, with the wait for the "started" line ending
    (as a timeout, through the real read with nothing left of its time) only
    once the call has begun in the stand-in: the line is in the pipe by then,
    as it is when it arrives just as the wait runs out.
    """
    from linuxcnc_grpc import command_helper

    real_read_reply = command_helper._HelperProcess.read_reply

    def read_reply(process, timeout):
        if timeout != command_helper.HELPER_CALL_START_TIMEOUT:
            return real_read_reply(process, timeout)
        helper_stand_in.wait_until_entered()
        wait_ended.set()
        return real_read_reply(process, 0.0)

    return read_reply


class TestAFailureWhileLookingAtAKilledHelper:
    def test_a_command_is_reported_as_maybe_sent_and_the_channel_is_cleared(
        self, make_service, bounds, task, helper_stand_in, service_module
    ):
        """
        The helper had a whole request and wrote no "started" line; it is
        killed, and reading what it wrote fails. That is not evidence that
        nothing was sent: "may have been sent", and the channel is not left
        with a call in flight.
        """
        from linuxcnc_grpc import command_helper

        bounds()
        service = make_service(command_helper=True)
        channel = service._command_channel
        stopped_helper = stop_the_helper(service)
        try:
            with patch.object(
                command_helper.os, "set_blocking", failing_drain_of(stopped_helper, service)
            ):
                response = service.SendCommand(feedrate_command(), active_context())
        finally:
            continue_if_alive(stopped_helper)

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert not response.not_sent
        assert response.error_message == command_helper.COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE
        assert channel.helper_was_lost
        assert not channel._call_in_flight
        assert channel._process is None or channel._process.process_id != stopped_helper

    def test_a_stop_holds_as_lost_and_is_not_sent_again(
        self, make_service, bounds, task, helper_stand_in, service_module
    ):
        from linuxcnc_grpc import command_helper

        bounds()
        service = make_service(command_helper=True)
        stopped_helper = stop_the_helper(service)
        try:
            with patch.object(
                command_helper.os, "set_blocking", failing_drain_of(stopped_helper, service)
            ):
                response = service.SendCommand(estop_command(), active_context())
        finally:
            continue_if_alive(stopped_helper)

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert not response.not_sent
        assert names_of_calls(helper_stand_in) == []
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 1


class TestAStartLineThatComesAsTheWaitEnds:
    def test_the_helper_is_not_killed_and_the_reply_is_awaited(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        """
        The "started" line is in the pipe when the wait for it ends: the call
        is under way, so the helper is not killed (it could be inside its
        call to LinuxCNC); the reply is awaited as for any call.
        """
        from linuxcnc_grpc import command_helper

        bounds()
        service = make_service(command_helper=True)
        helper_before = service._command_channel.process_id
        block_next_call(helper_stand_in, "feedrate")
        wait_ended = threading.Event()
        with patch.object(
            command_helper._HelperProcess,
            "read_reply",
            wait_for_start_that_ends_once_the_call_has_begun(helper_stand_in, wait_ended),
        ):
            command = worker_threads.submit(service.SendCommand, feedrate_command(), active_context())
            assert wait_ended.wait(THREAD_WAIT_TIMEOUT)
            helper_stand_in.release()
            response = command.result(timeout=THREAD_WAIT_TIMEOUT)

        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message
        assert helper_stand_in.process_ids() == [helper_before]
        assert service._command_channel.process_id == helper_before


BUFFER_HELD_LOG_TEXT = "channel may be blocked"


def kill_at_the_start(helper_stand_in, wait_ended):
    """
    The patches that make a helper whose "started" line came after the last
    look be killed: the wait ends once the call has begun, and the look
    before the kill sees nothing.
    """
    from linuxcnc_grpc import command_helper

    return (
        patch.object(
            command_helper._HelperProcess,
            "read_reply",
            wait_for_start_that_ends_once_the_call_has_begun(helper_stand_in, wait_ended),
        ),
        patch.object(command_helper._HelperProcess, "line_already_written", lambda process: None),
    )


class TestABufferHeldByAHelperThatDiedInItsCall:
    @pytest.mark.parametrize("held_key", [1001, 1002])
    def test_one_error_is_logged_and_nothing_else_changes(
        self, held_key, make_service, bounds, task, helper_stand_in, service_module, caplog
    ):
        """
        The killed helper's exit was collected, and the command (1001) or
        status (1002) semaphore reads taken with it as the last operator:
        one error line, and LinuxCNC is not declared gone (a pid can be
        reused, so this proves nothing).
        """
        bounds()
        service = make_service(command_helper=True)
        service._buffer_keys = {"emcCommand": 1001, "emcStatus": 1002}
        killed_helper = service._command_channel.process_id
        block_next_call(helper_stand_in, "feedrate")
        wait_ended = threading.Event()
        read_patch, look_patch = kill_at_the_start(helper_stand_in, wait_ended)
        with read_patch, look_patch, patch.object(
            service_module.linuxcnc_instance,
            "semaphore_value",
            lambda key: 0 if key == held_key else 1,
        ), patch.object(
            service_module.linuxcnc_instance, "semaphore_holder", lambda key: killed_helper
        ):
            response = service.SendCommand(feedrate_command(), active_context())
        held_lines = [r for r in caplog.records if BUFFER_HELD_LOG_TEXT in r.getMessage()]

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert not response.not_sent
        assert len(held_lines) == 1
        assert held_lines[0].levelname == "ERROR"
        assert f"pid {killed_helper}" in held_lines[0].getMessage()
        assert not service.linuxcnc_is_gone
        # Still sending (the feed override would block again in the stand-in).
        assert service.SendCommand(mode_command(), active_context()).status == (
            linuxcnc_pb2.RCS_DONE
        )

    def test_a_free_semaphore_logs_nothing(
        self, make_service, bounds, task, helper_stand_in, service_module, caplog
    ):
        bounds()
        service = make_service(command_helper=True)
        service._buffer_keys = {"emcCommand": 1001, "emcStatus": 1002}
        block_next_call(helper_stand_in, "feedrate")
        wait_ended = threading.Event()
        read_patch, look_patch = kill_at_the_start(helper_stand_in, wait_ended)
        with read_patch, look_patch, patch.object(
            service_module.linuxcnc_instance, "semaphore_value", lambda key: 1
        ):
            response = service.SendCommand(feedrate_command(), active_context())

        assert not response.not_sent
        assert not [r for r in caplog.records if BUFFER_HELD_LOG_TEXT in r.getMessage()]
        assert not service.linuxcnc_is_gone

    def test_no_look_when_the_helpers_exit_was_not_collected(
        self, make_service, bounds, task, helper_stand_in, service_module
    ):
        """
        The helper could not be ended (it may still be in its call): its
        semaphores are not looked at.
        """
        from linuxcnc_grpc import command_helper

        bounds()
        service = make_service(command_helper=True)
        service._buffer_keys = {"emcCommand": 1001, "emcStatus": 1002}
        stopped_helper = stop_the_helper(service)
        semaphore_reads = []

        def could_not_be_ended(process):
            raise command_helper.CommandHelperLost("the helper could not be ended")

        try:
            with patch.object(
                command_helper._HelperProcess, "kill_and_read_the_rest", could_not_be_ended
            ), patch.object(
                command_helper._HelperProcess, "end", lambda process, kill_now=False: None
            ), patch.object(
                service_module.linuxcnc_instance,
                "semaphore_value",
                lambda key: semaphore_reads.append(key) or 0,
            ):
                response = service.SendCommand(feedrate_command(), active_context())
        finally:
            os.kill(stopped_helper, signal.SIGKILL)
            continue_if_alive(stopped_helper)

        assert not response.not_sent
        assert semaphore_reads == []
        assert not service.linuxcnc_is_gone


class TestAStopsHelperWhenTheTurnReleaseFails:
    def test_the_helper_started_for_the_stop_is_still_ended(
        self, make_service, bounds, task, helper_stand_in
    ):
        """
        A stop that started its own helper detaches it before the turn
        passes; then the release fails after it has cleared the holder. The
        channel no longer refers to that helper, so the stop's RPC must end
        it all the same.
        """
        from test_command_helper import process_exists, wait_for

        bounds()
        service = make_service(command_helper=True)
        kill_the_helper(service)
        scheduler = service._command_lock
        real_hand_off = scheduler._hand_turn_to_next_stop_locked
        real_release_if_owned = scheduler.release_if_owned
        releasing = []

        def release_if_owned():
            releasing.append(True)
            try:
                real_release_if_owned()
            finally:
                releasing.pop()

        def hand_off_that_fails_in_the_release():
            # Reached after the release has cleared the holder.
            if releasing:
                raise RuntimeError("the hand-off failed")
            real_hand_off()

        scheduler.release_if_owned = release_if_owned
        scheduler._hand_turn_to_next_stop_locked = hand_off_that_fails_in_the_release
        try:
            try:
                service.SendCommand(estop_command(), active_context())
            except RuntimeError:
                pass
        finally:
            del scheduler._hand_turn_to_next_stop_locked
            del scheduler.release_if_owned
        (stop_helper,) = helper_stand_in.process_ids()

        assert service._command_channel._process is None
        assert wait_for(lambda: not process_exists(stop_helper))


class TestAStopsAcknowledgementDoesNotWaitForTheStateLock:
    def test_a_stop_answers_while_a_read_holds_the_state_lock(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        """
        After its write, a stop's RPC only tries the state lock: it answers
        with acknowledged unset rather than keep its command thread waiting,
        and the hold is recorded all the same.
        """
        bounds()
        service = make_service(command_helper=True)
        lock_taken = threading.Event()
        give_back = threading.Event()

        def hold_the_state_lock():
            with service._lock:
                lock_taken.set()
                give_back.wait(THREAD_WAIT_TIMEOUT)

        holder = threading.Thread(target=hold_the_state_lock)
        holder.start()
        assert lock_taken.wait(THREAD_WAIT_TIMEOUT)
        try:
            stop = worker_threads.submit(service.SendCommand, estop_command(), active_context())
            response = stop.result(timeout=THREAD_WAIT_TIMEOUT)
            answered_while_the_lock_was_held = holder.is_alive()
        finally:
            give_back.set()
            holder.join(THREAD_WAIT_TIMEOUT)

        assert answered_while_the_lock_was_held
        assert response.status == linuxcnc_pb2.RCS_DONE
        assert not response.HasField("acknowledged")
        assert service.GetServerInfo(None, active_context()).stops_not_taken == 1


class TestAWaitOnACommandTheStatusCannotJudge:
    def test_an_untargeted_wait_answers_that_the_outcome_is_not_known(
        self, make_service, bounds, mock_linuxcnc_stat, helper_stand_in, service_module
    ):
        """
        The newest good read had echoed past the serial the stop got (the
        status is another LinuxCNC's). Comparing that echo with the serial
        would say "done": the wait says the outcome is not known instead.
        """
        from test_command_helper import read_status_once

        bounds()
        service = make_service(command_helper=True)
        read_status_once(service, mock_linuxcnc_stat, FIRST_STAND_IN_SERIAL + 3)
        service.SendCommand(estop_command(), active_context())

        wait = service.WaitComplete(
            linuxcnc_pb2.WaitCompleteRequest(timeout=SHORT_BOUND), active_context()
        )

        assert wait.status == linuxcnc_pb2.RCS_ERROR
        assert wait.error_message == service_module.WAIT_OUTCOME_NOT_JUDGED_MESSAGE

    def test_linuxcnc_found_gone_during_the_waits_own_read_is_not_judged_done(
        self, make_service, bounds, task, helper_stand_in, service_module
    ):
        bounds()
        service = make_service(command_helper=True)
        task.frozen = True
        service.SendCommand(feedrate_command(), active_context())
        real_poll = task.poll

        def poll_while_linuxcnc_is_found_gone():
            service._set_gone_reason("found during the wait's read")
            real_poll()
            task.stat.echo_serial_number = FIRST_STAND_IN_SERIAL + 5  # would read as done

        task.stat.poll.side_effect = poll_while_linuxcnc_is_found_gone

        with without_the_gone_reporter(service_module):
            wait = service.WaitComplete(
                linuxcnc_pb2.WaitCompleteRequest(timeout=SHORT_BOUND), active_context()
            )

        assert wait.status == linuxcnc_pb2.RCS_ERROR
        assert service_module.LINUXCNC_GONE_MESSAGE in wait.error_message


class TestAStopsOwnHelper:
    def test_one_helper_is_started_for_a_stop_once_linuxcnc_is_gone(
        self, make_service, bounds, task, helper_stand_in, service_module
    ):
        """The old helper is dead and LinuxCNC found gone: the stop starts exactly one helper."""
        from linuxcnc_grpc import command_helper

        bounds()
        service = make_service(command_helper=True)
        kill_the_helper(service)
        started = []
        real_init = command_helper._HelperProcess.__init__

        def init_and_count(process, helper_argv):
            real_init(process, helper_argv)
            started.append(process.process_id)

        with without_the_gone_reporter(service_module), patch.object(
            command_helper._HelperProcess, "__init__", init_and_count
        ):
            service._set_gone_reason("test")
            response = service.SendCommand(estop_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message
        assert len(started) == 1
        assert helper_stand_in.process_ids() == started

    def test_the_stop_only_helper_is_off_the_channel_before_the_turn_passes(
        self, make_service, bounds, task, helper_stand_in, service_module
    ):
        bounds()
        service = make_service(command_helper=True)
        kill_the_helper(service)
        channel = service._command_channel
        real_release = service._command_lock.release_if_owned
        helper_at_release = []

        def release_and_look():
            if service._command_lock.held_by_this_thread():
                helper_at_release.append(channel._process)
            real_release()

        service._command_lock.release_if_owned = release_and_look
        first = service.SendCommand(estop_command(), active_context())
        second = service.SendCommand(machine_off(), active_context())

        assert first.status == second.status == linuxcnc_pb2.RCS_DONE
        assert helper_at_release[0] is None
        first_helper, second_helper = helper_stand_in.process_ids()
        assert first_helper != second_helper


class TestAStopsConnectionId:
    def test_a_stop_through_the_running_helper_names_the_connection(
        self, make_service, bounds, task, helper_stand_in
    ):
        bounds()
        service = make_service(command_helper=True)

        response = service.SendCommand(estop_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message
        assert response.connection_id == service._connection_identity != ""

    def test_a_stop_through_a_helper_started_for_it_names_no_connection(
        self, make_service, bounds, task, helper_stand_in
    ):
        """
        The helper started for a stop skips the status check: it opened
        whatever LinuxCNC runs now, which may be a restarted one nothing has
        noticed yet. Its serial is not claimed for the connection.
        """
        bounds()
        service = make_service(command_helper=True)
        kill_the_helper(service)

        response = service.SendCommand(estop_command(), active_context())

        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message
        assert response.HasField("linuxcnc_serial")
        assert response.connection_id == ""


    def test_a_stop_through_a_replacement_helper_no_check_has_confirmed_names_no_connection(
        self, make_service, bounds, task, helper_stand_in
    ):
        """
        A checked helper restart_if_lost started after the helper before it
        ended may have opened a LinuxCNC that started again, if nothing has
        noticed the restart yet. Until a shared memory check made after its
        start has passed, a stop it writes names no connection.
        """
        bounds()
        service = make_service(command_helper=True)
        kill_the_helper(service)
        service._command_channel.restart_if_lost(raise_on_failure=True)

        before_the_check = service.SendCommand(estop_command(), active_context())

        assert before_the_check.status == linuxcnc_pb2.RCS_DONE, before_the_check.error_message
        assert before_the_check.HasField("linuxcnc_serial")
        assert before_the_check.connection_id == ""

        assert service._check_linuxcnc_instance() is True
        after_the_check = service.SendCommand(estop_command(), active_context())

        assert after_the_check.status == linuxcnc_pb2.RCS_DONE, after_the_check.error_message
        assert after_the_check.connection_id == service._connection_identity != ""


class TestAQueuedCommandHeldByAStopPublishedWhileItWaited:
    def test_it_reads_the_status_before_it_is_refused(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        """
        A feed override arrives after the E-stop was accepted (so it is not
        overtaken) and queues for its turn; its hold wait runs out while the
        E-stop is written. The hold is published when the E-stop's call
        returns, and the stop's own read is kept back here, so nobody has
        read since: the command reads the status before it refuses, sees the
        stop taken, and is sent.
        """
        bounds(hold_wait=SHORT_BOUND)
        service = make_service(command_helper=True)
        real_task_has_echoed = service._task_has_echoed
        let_the_stop_read = threading.Event()
        stop_threads = []

        def stop_read_kept_back(*arguments, **keyword_arguments):
            if threading.current_thread() in stop_threads:
                let_the_stop_read.wait(THREAD_WAIT_TIMEOUT)
            return real_task_has_echoed(*arguments, **keyword_arguments)

        def send_the_stop():
            stop_threads.append(threading.current_thread())
            return service.SendCommand(estop_command(), active_context())

        service._task_has_echoed = stop_read_kept_back
        block_next_call(helper_stand_in, "mode")
        blocked = worker_threads.submit(service.SendCommand, mode_command(), active_context())
        assert helper_stand_in.wait_until_entered() == "mode"
        helper_stand_in.set_behaviour("mode", "")
        stop = worker_threads.submit(send_the_stop)
        wait_until(service, lambda s: s.stops_waiting == 1)
        command = worker_threads.submit(service.SendCommand, feedrate_command(), active_context())
        wait_until(service, lambda s: s.commands_waiting == 1)
        time.sleep(SHORT_BOUND)  # its hold wait runs out while it queues
        helper_stand_in.release()
        try:
            command_response = command.result(timeout=THREAD_WAIT_TIMEOUT)
        finally:
            let_the_stop_read.set()
        blocked.result(timeout=THREAD_WAIT_TIMEOUT)
        stop.result(timeout=THREAD_WAIT_TIMEOUT)

        assert command_response.status == linuxcnc_pb2.RCS_DONE, command_response.error_message
        assert names_of_calls(helper_stand_in) == ["mode", "state", "feedrate"]


class TestAHandOffBetweenTwoWaitingStopsCutShort:
    def test_both_stops_are_written_when_the_release_fails_before_the_hand_off(
        self, make_service, bounds, task, helper_stand_in, worker_threads
    ):
        """
        Two stops wait for the turn; the holder's release fails right before
        it would hand the turn over. The waiting stops look again at
        intervals, so both are still written, one after the other.
        """
        bounds()
        service = make_service(command_helper=True)
        scheduler = service._command_lock
        real_choose = scheduler._choose_next_stop_locked
        failures = []

        def choose_that_fails_once():
            if not failures:
                failures.append(threading.current_thread().name)
                raise RuntimeError("the hand-off was cut short")
            return real_choose()

        scheduler.acquire()
        first = worker_threads.submit(service.SendCommand, estop_command(), active_context())
        wait_until(service, lambda s: s.stops_waiting == 1)
        second = worker_threads.submit(service.SendCommand, jog_stop(1), active_context())
        wait_until(service, lambda s: s.stops_waiting == 2)
        scheduler._choose_next_stop_locked = choose_that_fails_once
        with pytest.raises(RuntimeError):
            scheduler.release()
        first_response = first.result(timeout=THREAD_WAIT_TIMEOUT)
        second_response = second.result(timeout=THREAD_WAIT_TIMEOUT)

        assert failures
        assert first_response.status == second_response.status == linuxcnc_pb2.RCS_DONE
        assert names_of_calls(helper_stand_in) == ["state", "jog"]
        assert not scheduler.turn_is_held
