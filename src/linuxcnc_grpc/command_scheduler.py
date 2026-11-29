"""
Whose message goes to LinuxCNC next: stops first, the other commands in
the order they took their tickets, one at a time.

LinuxCNC has one command queue for all its clients. A message written to
it waits behind every message written before it, and nothing overtakes
it there. A command call writes its message and then waits up to 5
seconds for the task to echo it, so while the task does not answer, every
message ahead of a stop costs that stop up to 5 seconds. The server cannot
change the queue; it can only choose which of the messages it has not yet
written goes next. That choice is made here:

- Stops (see linuxcnc_service._only_stops_things) take the next turn,
  ahead of every other command still waiting. Among waiting stops, E-stop
  and machine off go first, then arrival order, with one limit: an E-stop
  or machine off passes each earlier stop at most once. Each stop is
  written by the RPC thread that received it, which waits here for its
  turn like any other command.
- Other commands take turns in the order they took their tickets, which
  is the order in which their handlers reached the scheduler, not exactly
  the order in which their RPCs arrived. Each keeps its place while it
  waits.
- A command that was waiting when a stop arrived is refused: if it were
  written after the stop it would undo it (a jog start overtaken by a jog
  stop left the axis moving, measured). Whether a stop arrived is one
  counter, read once when SendCommand begins and compared here (and at
  the helper hand-over, see linuxcnc_service._admit_helper_message).
- After a stop has been written and its echo not yet seen, the other
  commands are held: one arriving then waits at most hold_wait_seconds
  from its arrival and is refused if the stop is still not taken; once
  the oldest stop still not taken is that old, every further command is
  refused at once. A stop lost with its helper (its outcome is not known:
  it may be in LinuxCNC's queue) holds until a stop written after it has
  been taken. The hold ends only on evidence (a good status read whose
  echo serial has reached the newest stop written, or a stop's own call
  returning taken) or a reconnect that finds a new LinuxCNC (the echo
  serial went backwards), never on a timer.
- Connects take an exclusive turn too, behind stops and ahead of waiting
  commands, and are never refused or held. They hold it only to publish
  their channels.

Exactly one thread holds the turn, and only the holder writes to LinuxCNC.
What became of a stop (the hold) is recorded by its writer before it gives
the turn back, so the records follow the order of the writes.

One mutex (a condition) guards everything here and is the innermost lock
of the server: it is taken with the servicer's state lock held (status
reads report the echo serial here) and with its dispatch lock held, and
nothing here takes a servicer lock or calls anything that could, except
the give-up callback, which only reads flags and asks gRPC whether its
call is still active.

stops_accepted is a plain attribute changed under the mutex, and
stops_not_taken is computed from the hold on every read, so GetServerInfo
reads both without any lock.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable, NamedTuple

# Rank of a waiting stop; the lower goes first.
STOP_RANK_MACHINE_STATE = 0  # E-stop and machine off
STOP_RANK_OTHER = 1  # abort, pause, jog stop, spindle off
# How often an E-stop or machine off may go ahead of a stop accepted
# before it (see _choose_next_stop_locked).
MAX_TIMES_A_STOP_IS_PASSED = 1
# How often a waiting stop looks for its turn even without a change.
STOP_TURN_RECHECK_INTERVAL = 0.05  # seconds

# SendCommand's error_message for a command a stop overtook (it was waiting
# for its turn when the stop was accepted) and for the rest of a command of
# several messages when a stop arrived between two of them.
STOP_OVERTOOK_COMMAND_MESSAGE = "A stop was issued; the command was not sent"
STOP_CUT_COMMAND_MESSAGE = "A stop was issued; the rest of the command was not sent"
# ... for a command refused because a stop has not been taken by
# LinuxCNC's task within the hold wait.
STOP_NOT_TAKEN_MESSAGE = (
    "A stop has not been taken by LinuxCNC yet; the command was not sent"
)
# ... because a stop was lost with its helper process (outcome unknown).
STOP_LOST_MESSAGE = (
    "A stop was lost with its helper process and may still be in LinuxCNC's "
    "queue; the command was not sent. Sending a stop again clears this"
)

_SERIAL_HALF_RANGE = 2**31
_SERIAL_FULL_RANGE = 2**32


def signed_serial_difference(serial: int, reference_serial: int) -> int:
    """
    How far serial is ahead of reference_serial, as a signed 32-bit number.

    LinuxCNC subtracts serials into a C int, so the counter can wrap and
    the newer serial still compares as ahead. A plain Python comparison
    would get the order wrong on either side of the wrap.
    """
    return (
        (serial - reference_serial + _SERIAL_HALF_RANGE) % _SERIAL_FULL_RANGE
    ) - _SERIAL_HALF_RANGE


class _WaitingStop:
    """A stop's RPC thread waiting for its turn."""

    def __init__(self, rank: int, arrival_number: int):
        self.rank = rank
        self.arrival_number = arrival_number
        self.times_passed = 0
        self.thread_ident = threading.get_ident()


class _UntakenStop(NamedTuple):
    """A stop written whose echo has not been seen."""

    serial: int
    write_number: int
    written_at: float


class _LostStop(NamedTuple):
    """A stop lost with its helper: held until a stop written after it is taken."""

    write_number: int
    lost_at: float


class CommandScheduler:
    """
    The turn to write to LinuxCNC (see the module docstring).

    A stop's RPC takes its turn with take_stop_turn, other commands with
    wait_for_command_turn, connects through acquire(); the holder gives it
    back with release(). Only connects re-enter. A stop's writer records
    what became of the stop (stop_written, stop_lost, stop_not_written)
    before it releases the turn.
    """

    def __init__(
        self,
        hold_wait_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._hold_wait_seconds = hold_wait_seconds
        self._clock = clock
        self._mutex = threading.Condition(threading.Lock())
        self._turn_holder: int | None = None
        self._turn_depth = 0
        # Waiting stops, kept sorted: rank, then arrival.
        self._waiting_stops: list[_WaitingStop] = []
        self._waiting_connects: deque = deque()
        self._waiting_commands: deque = deque()
        self._stop_arrivals = 0
        self._stops_written = 0
        # The hold: stops written and not taken, in write order, and stops
        # lost with their helper.
        self._untaken_stops: deque[_UntakenStop] = deque()
        self._lost_stops: list[_LostStop] = []
        # Published for readers that take no lock.
        self.stops_accepted = 0

    # ------------------------------------------------------------------
    # The turn
    # ------------------------------------------------------------------

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        """
        Take an exclusive turn for a connect. Re-entrant for the thread
        that holds the turn. Waits behind stops, goes ahead of waiting
        commands, and is never held by the stop hold.
        """
        current_thread = threading.get_ident()
        with self._mutex:
            if self._turn_holder == current_thread:
                self._turn_depth += 1
                return True
            ticket = object()
            self._waiting_connects.append(ticket)
            try:
                give_up_at = None
                if blocking and timeout is not None and timeout >= 0:
                    give_up_at = self._clock() + timeout
                while not (
                    self._turn_holder is None
                    and not self._waiting_stops
                    and self._waiting_connects[0] is ticket
                ):
                    if not blocking:
                        return False
                    if give_up_at is None:
                        self._mutex.wait()
                        continue
                    seconds_left = give_up_at - self._clock()
                    if seconds_left <= 0:
                        return False
                    self._mutex.wait(seconds_left)
                self._turn_holder = current_thread
                self._turn_depth = 1
                return True
            finally:
                self._remove_ticket_locked(self._waiting_connects, ticket)

    def release(self) -> None:
        """Give the turn back. Only its holder may."""
        with self._mutex:
            self._release_locked()

    def release_if_owned(self) -> None:
        """Give the turn back if the calling thread holds it, whatever its depth."""
        with self._mutex:
            if self._is_owned():
                self._turn_depth = 1
                self._release_locked()

    def _release_locked(self) -> None:
        if self._turn_holder != threading.get_ident():
            raise RuntimeError("cannot release a turn this thread does not hold")
        self._turn_depth -= 1
        if self._turn_depth == 0:
            self._turn_holder = None
            self._hand_turn_to_next_stop_locked()
            self._mutex.notify_all()

    def wait_until_turn_may_be_free(self, timeout: float) -> None:
        """Wait (at most timeout) until nobody holds the turn and no stop waits."""
        with self._mutex:
            if self._turn_holder is None and not self._waiting_stops:
                return
            self._mutex.wait(timeout)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exception_details) -> None:
        self.release()

    def _is_owned(self) -> bool:
        return self._turn_holder == threading.get_ident()

    def held_by_this_thread(self) -> bool:
        """Whether the calling thread holds the turn."""
        return self._is_owned()

    def _remove_ticket_locked(self, queue: deque, ticket) -> None:
        try:
            queue.remove(ticket)
        except ValueError:
            return
        # The head of a queue may have changed.
        self._mutex.notify_all()

    # ------------------------------------------------------------------
    # Stops
    # ------------------------------------------------------------------

    def take_stop_turn(self, rank: int) -> None:
        """
        Accept a stop and wait for its turn, which is then the calling
        thread's (release() gives it back). From this call on, every
        command waiting for its turn is refused as overtaken. Never gives
        up: a stop accepted is written, whatever its client does meanwhile.
        """
        with self._mutex:
            self.stops_accepted += 1
            self._stop_arrivals += 1
            waiting_stop = _WaitingStop(rank, self._stop_arrivals)
            try:
                self._waiting_stops.append(waiting_stop)
                self._waiting_stops.sort(key=lambda queued: (queued.rank, queued.arrival_number))
                # Waiting commands look at the counter now.
                self._mutex.notify_all()
                while self._turn_holder != waiting_stop.thread_ident:
                    # Asked again at intervals as well as on every change, so
                    # a hand-off that an exception cut short (in whichever
                    # thread) is made by the next look.
                    self._hand_turn_to_next_stop_locked()
                    if self._turn_holder == waiting_stop.thread_ident:
                        break
                    self._mutex.wait(STOP_TURN_RECHECK_INTERVAL)
            finally:
                # On every way out, also an exception: a stop that is not
                # waiting any more is never handed the turn.
                if waiting_stop in self._waiting_stops:
                    self._waiting_stops.remove(waiting_stop)
                    self._mutex.notify_all()

    def _hand_turn_to_next_stop_locked(self) -> None:
        """
        If the turn is free and a stop waits, give the turn to the stop
        chosen next (see _choose_next_stop_locked). The turn is assigned to
        that stop's thread here, under the mutex, so no other thread can
        take it between the choice and the wake-up.
        """
        if self._turn_holder is not None or not self._waiting_stops:
            return
        chosen = self._choose_next_stop_locked()
        self._turn_holder = chosen.thread_ident
        self._turn_depth = 1
        # Out of the queue only once it holds the turn (take_stop_turn also
        # removes it, should this step not be reached).
        self._waiting_stops.remove(chosen)
        self._mutex.notify_all()

    def _choose_next_stop_locked(self) -> _WaitingStop:
        """
        The stop to go next (left in the queue): highest rank, then earliest, but
        a stop that an E-stop or machine off has already gone ahead of
        MAX_TIMES_A_STOP_IS_PASSED times is not passed again, so a stream of
        E-stops cannot keep a jog stop or spindle off waiting.
        """
        candidate = self._waiting_stops[0]
        passed = [
            stop for stop in self._waiting_stops
            if stop.arrival_number < candidate.arrival_number
        ]
        passed_enough = [stop for stop in passed if stop.times_passed >= MAX_TIMES_A_STOP_IS_PASSED]
        if passed_enough:
            return min(passed_enough, key=lambda stop: stop.arrival_number)
        for stop in passed:
            stop.times_passed += 1
        return candidate

    def stop_written(self, linuxcnc_serial: int | None, taken: bool) -> None:
        """
        The turn holder's stop was written with this serial. Taken (its call
        returned with the echo at the serial): it and every stop before it
        are taken. Otherwise it holds until a status read shows the echo at
        or past the serial. None: written, but the status cannot judge it
        (another LinuxCNC's status), so it holds nothing.
        """
        with self._mutex:
            self._stops_written += 1
            if taken:
                self._stop_taken_locked(self._stops_written)
            elif linuxcnc_serial is not None:
                self._untaken_stops.append(
                    _UntakenStop(linuxcnc_serial, self._stops_written, self._clock())
                )
            self._update_hold_locked()

    def stop_lost(self) -> None:
        """The turn holder's stop may have been written (outcome unknown): it holds."""
        with self._mutex:
            self._stops_written += 1
            self._lost_stops.append(_LostStop(self._stops_written, self._clock()))
            self._update_hold_locked()

    def _stop_taken_locked(self, write_number: int) -> None:
        """A stop written as number write_number is taken: so is everything before it."""
        while self._untaken_stops and self._untaken_stops[0].write_number <= write_number:
            self._untaken_stops.popleft()
        self._lost_stops = [lost for lost in self._lost_stops if lost.write_number > write_number]

    def observe_echo(self, echo_serial_number: int | None) -> None:
        """
        A good status read saw this echo serial: stops written up to it are
        taken. Called with the servicer's state lock held, right after the
        read.
        """
        if echo_serial_number is None:
            return
        with self._mutex:
            taken_up_to = None
            for untaken in self._untaken_stops:
                if signed_serial_difference(echo_serial_number, untaken.serial) >= 0:
                    taken_up_to = untaken.write_number
            if taken_up_to is not None:
                self._stop_taken_locked(taken_up_to)
                self._update_hold_locked()

    def connection_replaced(self, new_linuxcnc: bool) -> None:
        """
        A reconnect. To a new LinuxCNC (its echo serial went backwards) the
        stops written before mean nothing: the hold they kept ends. To the
        same one they may still be in its queue and keep holding. Echo order
        alone cannot prove identity: a LinuxCNC that started again and has
        already echoed past the newest serial seen is taken for the same
        one, and its echo can then end the old stops' hold.
        """
        with self._mutex:
            if new_linuxcnc:
                self._untaken_stops.clear()
                self._lost_stops = []
            self._update_hold_locked()

    def _update_hold_locked(self) -> None:
        # Everything waiting on the hold looks again.
        self._mutex.notify_all()

    @property
    def stops_not_taken(self) -> int:
        """
        The stops written and not seen taken, and the stops lost: computed
        from the hold itself on every read, so it cannot fall out of step
        with it. Read without the mutex (two len() calls).
        """
        return len(self._untaken_stops) + len(self._lost_stops)

    # ------------------------------------------------------------------
    # Commands that are not stops
    # ------------------------------------------------------------------

    def wait_for_command_turn(
        self,
        stops_accepted_at_arrival: int,
        arrival_time: float,
        reason_to_give_up: Callable[[], str | None],
        recheck_interval: float,
    ) -> str | None:
        """
        Wait for a turn for a command that does not only stop things.

        Returns None once the turn is this thread's (release() gives it
        back), or the reason the command must not be sent. The ticket is
        taken once, so the command keeps its place while it waits; it is
        withdrawn on every way out. reason_to_give_up is asked on every look
        (at least every recheck_interval); it must not take a servicer lock.
        """
        ticket = object()
        with self._mutex:
            self._waiting_commands.append(ticket)
            self._mutex.notify_all()
            try:
                while True:
                    refusal = self._refusal_locked(stops_accepted_at_arrival, arrival_time)
                    if refusal is not None:
                        return refusal
                    reason = reason_to_give_up()
                    if reason is not None:
                        return reason
                    if (
                        not self.stops_not_taken
                        and self._turn_holder is None
                        and not self._waiting_stops
                        and not self._waiting_connects
                        and self._waiting_commands[0] is ticket
                    ):
                        self._turn_holder = threading.get_ident()
                        self._turn_depth = 1
                        return None
                    self._mutex.wait(recheck_interval)
            finally:
                self._remove_ticket_locked(self._waiting_commands, ticket)

    def hold_refusal(self, stops_accepted_at_arrival: int, arrival_time: float) -> str | None:
        """
        Why a command that has not taken its turn must give up now because
        of stops, or None (it may go on waiting, or the hold is over).
        """
        with self._mutex:
            return self._refusal_locked(stops_accepted_at_arrival, arrival_time)

    def _refusal_locked(self, stops_accepted_at_arrival: int, arrival_time: float) -> str | None:
        if self.stops_accepted != stops_accepted_at_arrival:
            # A stop arrived while this command waited: it went first, and
            # this command must not be written after it.
            return STOP_OVERTOOK_COMMAND_MESSAGE
        oldest_untaken = self._oldest_untaken_since_locked()
        if oldest_untaken is None:
            return None
        # Every stop it waits for was written before it arrived (a stop
        # accepted later would have refused it above), so one deadline from
        # its arrival bounds its whole wait. If the oldest stop still not
        # taken had been untaken for the whole wait when the command
        # arrived, the task is not taking stops: refused at once. A stream
        # of stops each taken quickly only delays commands.
        oldest_was_untaken_for_the_wait = (
            oldest_untaken + self._hold_wait_seconds <= arrival_time
        )
        if oldest_was_untaken_for_the_wait or self._clock() >= arrival_time + self._hold_wait_seconds:
            return STOP_LOST_MESSAGE if self._lost_stops else STOP_NOT_TAKEN_MESSAGE
        return None

    def _oldest_untaken_since_locked(self) -> float | None:
        """When the oldest stop not known to be taken was written; None if none."""
        times = [untaken.written_at for untaken in self._untaken_stops]
        times += [lost.lost_at for lost in self._lost_stops]
        return min(times) if times else None

    def stop_accepted_since(self, stops_accepted_at_arrival: int) -> bool:
        """Whether a stop has been accepted since the counter was read."""
        return self.stops_accepted != stops_accepted_at_arrival

    # ------------------------------------------------------------------
    # Waking, and what tests look at
    # ------------------------------------------------------------------

    def wake_waiters(self) -> None:
        """Make every waiting command look again now (shutdown, LinuxCNC gone, a read)."""
        with self._mutex:
            self._mutex.notify_all()

    def wait_for_change(self, timeout: float) -> None:
        """Wait at most timeout for any change here (a stop, a read, a release)."""
        with self._mutex:
            self._mutex.wait(timeout)

    def wait_until(self, condition: Callable[["CommandScheduler"], bool], timeout: float) -> bool:
        """
        Wait until condition(self) is true, looking at every change. The
        condition runs under the mutex: it may read only the lock-free
        properties.
        """
        give_up_at = self._clock() + timeout
        with self._mutex:
            while not condition(self):
                seconds_left = give_up_at - self._clock()
                if seconds_left <= 0:
                    return False
                self._mutex.wait(seconds_left)
            return True

    @property
    def commands_waiting(self) -> int:
        return len(self._waiting_commands)

    @property
    def stops_waiting(self) -> int:
        return len(self._waiting_stops)

    @property
    def connects_waiting(self) -> int:
        return len(self._waiting_connects)

    @property
    def turn_is_held(self) -> bool:
        return self._turn_holder is not None

    @property
    def hold_is_active(self) -> bool:
        """Read without the mutex, like stops_not_taken (usable in wait_until)."""
        return self.stops_not_taken > 0

    @property
    def lost_stop_outstanding(self) -> bool:
        return bool(self._lost_stops)
