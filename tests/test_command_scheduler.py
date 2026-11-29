"""
The command scheduler on its own: the order of turns (stops first, E-stop
and machine off passing each earlier stop at most once, commands in ticket
order, connects), what a stop overtakes, and the hold after a written stop.
Plain threads and events, no servicer; the servicer's side is in
test_stop_priority.
"""

import threading
import time

from linuxcnc_grpc.command_scheduler import (
    STOP_LOST_MESSAGE,
    STOP_NOT_TAKEN_MESSAGE,
    STOP_OVERTOOK_COMMAND_MESSAGE,
    STOP_RANK_MACHINE_STATE,
    STOP_RANK_OTHER,
    CommandScheduler,
)

THREAD_WAIT_TIMEOUT = 20.0  # seconds
# A bound long enough never to be reached by a passing test.
NEVER = 30.0
# A bound short enough to be waited out by the tests that check it.
SHORT_BOUND = 0.3


def never_give_up():
    return None


def write_stop(scheduler, serial=None, taken=False, lost=False, rank=STOP_RANK_MACHINE_STATE):
    """
    Play a stop's RPC thread in this thread: take its turn (free here),
    record what became of it, give the turn back.
    """
    scheduler.take_stop_turn(rank)
    assert scheduler.held_by_this_thread()
    if lost:
        scheduler.stop_lost()
    else:
        scheduler.stop_written(serial, taken=taken)
    scheduler.release()


class SchedulerThreads:
    """Runs scheduler calls in threads and remembers the order of turns."""

    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.turns = []
        self.results = {}
        self.threads = []
        self._lock = threading.Lock()

    def command(self, name, stops_accepted_at_arrival=None, arrival_time=None,
                reason=never_give_up, hold_turn_until=None):
        if stops_accepted_at_arrival is None:
            stops_accepted_at_arrival = self.scheduler.stops_accepted
        if arrival_time is None:
            arrival_time = time.monotonic()

        def run():
            refusal = self.scheduler.wait_for_command_turn(
                stops_accepted_at_arrival, arrival_time, reason, 0.05
            )
            with self._lock:
                self.results[name] = refusal
                if refusal is None:
                    self.turns.append(name)
            if refusal is None:
                if hold_turn_until is not None:
                    hold_turn_until.wait(THREAD_WAIT_TIMEOUT)
                self.scheduler.release()

        return self._start(run, name)

    def stop(self, name, rank=STOP_RANK_OTHER):
        """A stop's RPC thread: takes its turn, records itself written and taken."""

        def run():
            self.scheduler.take_stop_turn(rank)
            with self._lock:
                self.turns.append(name)
            self.scheduler.stop_written(None, taken=True)
            self.scheduler.release()

        return self._start(run, name)

    def _start(self, run, name):
        thread = threading.Thread(target=run, name=name)
        self.threads.append(thread)
        thread.start()
        return thread

    def join(self):
        for thread in self.threads:
            thread.join(THREAD_WAIT_TIMEOUT)
            assert not thread.is_alive()


def hold_the_turn(scheduler):
    """Take the turn in another thread and keep it until the event is set."""
    taken = threading.Event()
    give_back = threading.Event()

    def holder():
        scheduler.acquire()
        taken.set()
        give_back.wait(THREAD_WAIT_TIMEOUT)
        scheduler.release()

    thread = threading.Thread(target=holder)
    thread.start()
    assert taken.wait(THREAD_WAIT_TIMEOUT)
    return give_back, thread


def wait_for(scheduler, condition):
    assert scheduler.wait_until(condition, THREAD_WAIT_TIMEOUT)


class TestOrder:
    def test_commands_take_turns_in_ticket_order(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        runner = SchedulerThreads(scheduler)
        give_back, holder = hold_the_turn(scheduler)
        for number, name in enumerate(["first", "second", "third"], start=1):
            runner.command(name)
            wait_for(scheduler, lambda s, number=number: s.commands_waiting == number)
        give_back.set()
        holder.join(THREAD_WAIT_TIMEOUT)
        runner.join()

        assert runner.turns == ["first", "second", "third"]

    def test_a_command_that_gives_up_keeps_nobody_waiting(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        runner = SchedulerThreads(scheduler)
        give_back, holder = hold_the_turn(scheduler)
        giving_up = threading.Event()
        runner.command("gives up", reason=lambda: "gone" if giving_up.is_set() else None)
        wait_for(scheduler, lambda s: s.commands_waiting == 1)
        runner.command("after it")
        wait_for(scheduler, lambda s: s.commands_waiting == 2)
        giving_up.set()
        wait_for(scheduler, lambda s: s.commands_waiting == 1)
        give_back.set()
        holder.join(THREAD_WAIT_TIMEOUT)
        runner.join()

        assert runner.results == {"gives up": "gone", "after it": None}

    def test_stops_go_ahead_of_waiting_commands_and_refuse_them(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        runner = SchedulerThreads(scheduler)
        give_back, holder = hold_the_turn(scheduler)
        runner.command("waiting command")
        wait_for(scheduler, lambda s: s.commands_waiting == 1)
        runner.stop("jog stop")
        wait_for(scheduler, lambda s: s.commands_waiting == 0)
        give_back.set()
        holder.join(THREAD_WAIT_TIMEOUT)
        runner.join()

        assert runner.results["waiting command"] == STOP_OVERTOOK_COMMAND_MESSAGE
        assert runner.turns == ["jog stop"]

    def test_e_stop_and_machine_off_go_ahead_but_pass_each_earlier_stop_once(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        runner = SchedulerThreads(scheduler)
        give_back, holder = hold_the_turn(scheduler)
        arrivals = [
            ("jog stop", STOP_RANK_OTHER),
            ("e-stop 1", STOP_RANK_MACHINE_STATE),
            ("e-stop 2", STOP_RANK_MACHINE_STATE),
        ]
        for number, (name, rank) in enumerate(arrivals, start=1):
            runner.stop(name, rank)
            wait_for(scheduler, lambda s, number=number: s.stops_waiting == number)
        give_back.set()
        holder.join(THREAD_WAIT_TIMEOUT)
        runner.join()

        # E-stop 1 passes the jog stop (once); then the jog stop has been
        # passed once and goes before e-stop 2.
        assert runner.turns == ["e-stop 1", "jog stop", "e-stop 2"]

    def test_a_stream_of_e_stops_cannot_keep_a_jog_stop_waiting(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        runner = SchedulerThreads(scheduler)
        give_back, holder = hold_the_turn(scheduler)
        runner.stop("jog stop", STOP_RANK_OTHER)
        wait_for(scheduler, lambda s: s.stops_waiting == 1)
        for number in range(1, 5):
            runner.stop(f"e-stop {number}", STOP_RANK_MACHINE_STATE)
            wait_for(scheduler, lambda s, number=number: s.stops_waiting == number + 1)
        give_back.set()
        holder.join(THREAD_WAIT_TIMEOUT)
        runner.join()

        assert runner.turns.index("jog stop") == 1

    def test_the_turn_goes_to_the_chosen_stop_and_to_no_other_thread(self):
        """Handed over under the mutex: a command or connect cannot slip in between."""
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        runner = SchedulerThreads(scheduler)
        give_back, holder = hold_the_turn(scheduler)
        runner.stop("stop")
        wait_for(scheduler, lambda s: s.stops_waiting == 1)
        give_back.set()
        holder.join(THREAD_WAIT_TIMEOUT)
        runner.join()

        assert runner.turns == ["stop"]
        assert not scheduler.turn_is_held

    def test_connects_wait_behind_stops_and_ahead_of_commands(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        runner = SchedulerThreads(scheduler)
        turns = runner.turns
        give_back, holder = hold_the_turn(scheduler)
        runner.command("command")
        wait_for(scheduler, lambda s: s.commands_waiting == 1)

        def connect():
            scheduler.acquire()
            turns.append("connect")
            scheduler.release()

        connect_thread = threading.Thread(target=connect)
        connect_thread.start()
        wait_for(scheduler, lambda s: s.connects_waiting == 1)
        give_back.set()
        holder.join(THREAD_WAIT_TIMEOUT)
        connect_thread.join(THREAD_WAIT_TIMEOUT)
        runner.join()

        assert turns == ["connect", "command"]

    def test_a_connect_trying_for_the_turn_does_not_wait(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        give_back, holder = hold_the_turn(scheduler)

        assert scheduler.acquire(blocking=False) is False

        give_back.set()
        holder.join(THREAD_WAIT_TIMEOUT)
        assert scheduler.acquire(blocking=False) is True
        scheduler.release()


class TestOvertaking:
    def test_the_counter_read_at_arrival_decides(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        stops_at_arrival = scheduler.stops_accepted
        write_stop(scheduler, taken=True)

        refusal = scheduler.wait_for_command_turn(
            stops_at_arrival, time.monotonic(), never_give_up, 0.05
        )

        assert refusal == STOP_OVERTOOK_COMMAND_MESSAGE

    def test_a_command_arriving_after_a_taken_stop_goes_ahead(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        write_stop(scheduler, taken=True)

        refusal = scheduler.wait_for_command_turn(
            scheduler.stops_accepted, time.monotonic(), never_give_up, 0.05
        )

        assert refusal is None
        scheduler.release()


class TestHold:
    def test_a_written_stop_not_taken_holds_until_the_echo_reaches_it(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        write_stop(scheduler, serial=10)
        assert scheduler.stops_not_taken == 1
        assert scheduler.hold_refusal(scheduler.stops_accepted, time.monotonic()) is None

        scheduler.observe_echo(9)
        assert scheduler.stops_not_taken == 1
        scheduler.observe_echo(10)

        assert scheduler.stops_not_taken == 0
        assert not scheduler.hold_is_active

    def test_a_command_is_refused_when_its_wait_ends_first(self):
        scheduler = CommandScheduler(hold_wait_seconds=SHORT_BOUND)
        write_stop(scheduler, serial=10)
        arrival = time.monotonic()
        assert scheduler.hold_refusal(scheduler.stops_accepted, arrival) is None

        time.sleep(SHORT_BOUND)

        assert scheduler.hold_refusal(scheduler.stops_accepted, arrival) == STOP_NOT_TAKEN_MESSAGE

    def test_once_the_hold_has_lasted_the_wait_commands_are_refused_at_once(self):
        now = [100.0]
        scheduler = CommandScheduler(hold_wait_seconds=1.0, clock=lambda: now[0])
        write_stop(scheduler, serial=10)
        now[0] += 1.0

        assert scheduler.hold_refusal(scheduler.stops_accepted, now[0]) == STOP_NOT_TAKEN_MESSAGE

    def test_the_command_turn_is_not_given_while_a_stop_holds(self):
        scheduler = CommandScheduler(hold_wait_seconds=SHORT_BOUND)
        write_stop(scheduler, serial=10)

        refusal = scheduler.wait_for_command_turn(
            scheduler.stops_accepted, time.monotonic(), never_give_up, 0.05
        )

        assert refusal == STOP_NOT_TAKEN_MESSAGE
        assert not scheduler.turn_is_held

    def test_the_echo_must_reach_the_newest_stop_written(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        write_stop(scheduler, serial=10)
        write_stop(scheduler, serial=11)

        scheduler.observe_echo(10)
        assert scheduler.stops_not_taken == 1
        scheduler.observe_echo(11)
        assert scheduler.stops_not_taken == 0

    def test_the_comparison_is_a_signed_32_bit_difference(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        write_stop(scheduler, serial=-(2**31))  # just past the wrap

        scheduler.observe_echo(2**31 - 1)  # before the wrap: behind
        assert scheduler.stops_not_taken == 1
        scheduler.observe_echo(-(2**31))
        assert scheduler.stops_not_taken == 0

    def test_a_stop_taken_when_its_call_returned_ends_the_hold_of_every_stop_before_it(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        write_stop(scheduler, serial=10)
        write_stop(scheduler, serial=11, taken=True)

        assert scheduler.stops_not_taken == 0

    def test_a_stop_the_status_cannot_judge_holds_nothing(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        write_stop(scheduler, serial=None)

        assert scheduler.stops_not_taken == 0

    def test_a_reconnect_to_a_new_linuxcnc_ends_the_hold_of_written_and_lost_stops(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        write_stop(scheduler, serial=10)
        write_stop(scheduler, lost=True)

        scheduler.connection_replaced(new_linuxcnc=True)

        assert scheduler.stops_not_taken == 0

    def test_a_reconnect_to_the_same_linuxcnc_keeps_the_hold(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        write_stop(scheduler, serial=10)
        write_stop(scheduler, lost=True)

        scheduler.connection_replaced(new_linuxcnc=False)

        assert scheduler.stops_not_taken == 2

    def test_connects_are_not_held(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        write_stop(scheduler, serial=10)

        assert scheduler.acquire(blocking=False)
        scheduler.release()

    def test_a_stream_of_stops_each_taken_quickly_only_delays_commands(self):
        """Stops overlap for 1.5 s, none untaken longer than 80 ms: not refused at once."""
        now = [0.0]
        scheduler = CommandScheduler(hold_wait_seconds=1.0, clock=lambda: now[0])
        in_flight = []
        for step in range(30):
            serial = 100 + step
            write_stop(scheduler, serial=serial, rank=STOP_RANK_OTHER)
            in_flight.append((now[0] + 0.08, serial))
            now[0] += 0.05
            while in_flight and in_flight[0][0] <= now[0]:
                scheduler.observe_echo(in_flight.pop(0)[1])
        assert scheduler.hold_is_active

        assert scheduler.hold_refusal(scheduler.stops_accepted, now[0]) is None


class TestLostStops:
    def test_a_lost_stop_holds_until_a_later_stop_is_taken(self):
        scheduler = CommandScheduler(hold_wait_seconds=SHORT_BOUND)
        write_stop(scheduler, lost=True)
        assert scheduler.lost_stop_outstanding
        time.sleep(SHORT_BOUND)
        assert scheduler.hold_refusal(scheduler.stops_accepted, time.monotonic()) == (
            STOP_LOST_MESSAGE
        )

        write_stop(scheduler, serial=20)
        assert scheduler.stops_not_taken == 2
        scheduler.observe_echo(20)

        assert scheduler.stops_not_taken == 0
        assert not scheduler.lost_stop_outstanding

    def test_a_stop_written_before_the_loss_does_not_clear_it(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        write_stop(scheduler, serial=10)
        write_stop(scheduler, lost=True)

        scheduler.observe_echo(10)

        assert scheduler.stops_not_taken == 1
        assert scheduler.lost_stop_outstanding

    def test_each_lost_stop_counts(self):
        scheduler = CommandScheduler(hold_wait_seconds=NEVER)
        write_stop(scheduler, lost=True)
        write_stop(scheduler, lost=True)

        assert scheduler.stops_not_taken == 2
