"""
The job monitor's tracker (examples/guides/job_monitor.py), fed made-up statuses.

No server and no thread: JobTracker takes its clock as an argument, so the
end-of-run grace time is stepped by hand.
"""

import importlib.util
from pathlib import Path

import pytest

from linuxcnc_pb import linuxcnc_pb2

JOB_MONITOR_PATH = Path(__file__).parent.parent / "examples" / "guides" / "job_monitor.py"
PROGRAM = "/home/cnc/nc_files/part.ngc"
OTHER_PROGRAM = "/home/cnc/nc_files/other.ngc"


def load_job_monitor():
    specification = importlib.util.spec_from_file_location("guide_job_monitor", JOB_MONITOR_PATH)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


job_monitor = load_job_monitor()


class HandClock:
    """A monotonic clock that moves only when the test moves it."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_status(
    interp_state=linuxcnc_pb2.INTERP_IDLE,
    task_mode=linuxcnc_pb2.MODE_AUTO,
    task_state=linuxcnc_pb2.STATE_ON,
    program_file=PROGRAM,
    motion_line=0,
    connection_id="server-1",
):
    status = linuxcnc_pb2.LinuxCNCStatus(connection_id=connection_id)
    status.task.interp_state = interp_state
    status.task.task_mode = task_mode
    status.task.task_state = task_state
    status.task.file = program_file
    status.task.motion_line = motion_line
    return status


def idle_status(**fields):
    return make_status(interp_state=linuxcnc_pb2.INTERP_IDLE, **fields)


def running_status(**fields):
    return make_status(interp_state=linuxcnc_pb2.INTERP_WAITING, **fields)


def paused_status(**fields):
    return make_status(interp_state=linuxcnc_pb2.INTERP_PAUSED, **fields)


def event_names(events):
    return [event for event, _message in events]


@pytest.fixture
def clock():
    return HandClock()


@pytest.fixture
def tracker(clock):
    return job_monitor.JobTracker(clock=clock)


@pytest.fixture
def running_tracker(tracker):
    """A tracker that saw a program start."""
    assert tracker.update(idle_status()) == []
    assert tracker.update(running_status()) == [("program-started", f"Started {PROGRAM}")]
    return tracker


class TestTheRunningTest:
    def test_a_busy_interpreter_in_auto_mode_is_running(self):
        assert job_monitor.is_running(running_status()) is True
        assert job_monitor.is_running(paused_status()) is True

    def test_an_idle_interpreter_is_not_running(self):
        assert job_monitor.is_running(idle_status()) is False

    def test_mdi_is_not_a_job(self):
        assert job_monitor.is_running(running_status(task_mode=linuxcnc_pb2.MODE_MDI)) is False

    def test_an_unspecified_interpreter_state_is_unknown_not_running(self):
        status = make_status(interp_state=linuxcnc_pb2.INTERP_STATE_UNSPECIFIED)
        assert job_monitor.is_running(status) is None

    def test_a_status_without_a_task_is_unknown(self):
        assert job_monitor.is_running(linuxcnc_pb2.LinuxCNCStatus()) is None


class TestStartAndFinish:
    def test_the_first_status_is_only_a_baseline(self, tracker):
        assert tracker.update(running_status()) == []

    def test_a_start_is_reported_with_the_file(self, running_tracker):
        pass  # asserted by the fixture

    def test_a_finish_waits_for_the_grace_time(self, running_tracker, clock):
        clock.advance(125)
        assert running_tracker.update(idle_status()) == []
        clock.advance(job_monitor.END_GRACE / 2)
        assert running_tracker.update(idle_status()) == []
        clock.advance(job_monitor.END_GRACE)
        assert running_tracker.update(idle_status()) == [
            ("program-finished", f"{PROGRAM} finished after 2 min 5 s")
        ]
        assert running_tracker.update(idle_status()) == []

    def test_the_main_thread_can_collect_a_due_end_without_a_status(self, running_tracker, clock):
        running_tracker.update(idle_status())
        assert running_tracker.due_events() == []
        clock.advance(job_monitor.END_GRACE)
        assert event_names(running_tracker.due_events()) == ["program-finished"]
        assert running_tracker.due_events() == []

    def test_an_end_whose_start_was_not_seen_has_no_elapsed_time(self, tracker, clock):
        tracker.update(running_status())
        tracker.update(idle_status())
        clock.advance(job_monitor.END_GRACE)
        assert tracker.due_events() == [("program-finished", f"{PROGRAM} finished")]

    def test_a_new_start_within_the_grace_time_reports_the_end_first(self, running_tracker):
        running_tracker.update(idle_status())
        events = running_tracker.update(running_status(program_file=OTHER_PROGRAM))
        assert events == [
            ("program-finished", f"{PROGRAM} finished after 0 min 0 s"),
            ("program-started", f"Started {OTHER_PROGRAM}"),
        ]

    def test_a_status_with_an_unspecified_interpreter_state_neither_starts_nor_ends_a_run(
        self, running_tracker, clock
    ):
        unknown_status = make_status(interp_state=linuxcnc_pb2.INTERP_STATE_UNSPECIFIED)
        assert running_tracker.update(unknown_status) == []
        clock.advance(10)
        assert running_tracker.due_events(force=True) == []
        assert running_tracker.update(running_status()) == []

    def test_an_unknown_first_status_does_not_make_the_next_one_a_start(self, tracker):
        tracker.update(make_status(interp_state=linuxcnc_pb2.INTERP_STATE_UNSPECIFIED))
        assert tracker.update(running_status()) == []


class TestPauseAndResume:
    def test_pause_and_resume(self, running_tracker):
        assert running_tracker.update(paused_status(motion_line=42)) == [
            ("program-paused", "Paused at line 42")
        ]
        assert running_tracker.update(paused_status(motion_line=42)) == []
        assert running_tracker.update(running_status()) == [("program-resumed", "Resumed")]

    def test_a_run_that_ends_while_paused_is_an_end_not_a_resume(self, running_tracker, clock):
        running_tracker.update(paused_status())
        assert running_tracker.update(idle_status()) == []
        clock.advance(job_monitor.END_GRACE)
        assert event_names(running_tracker.due_events()) == ["program-finished"]


class TestErrors:
    def test_an_error_during_the_run_makes_it_stopped(self, running_tracker, clock):
        running_tracker.note_error()
        running_tracker.update(idle_status())
        clock.advance(job_monitor.END_GRACE)
        assert running_tracker.due_events() == [
            ("program-stopped", f"{PROGRAM} stopped after 0 min 0 s")
        ]

    def test_an_error_that_arrives_within_the_grace_time_makes_it_stopped(
        self, running_tracker, clock
    ):
        running_tracker.update(idle_status())
        clock.advance(job_monitor.END_GRACE / 2)
        running_tracker.note_error()
        assert running_tracker.due_events() == []
        clock.advance(job_monitor.END_GRACE)
        assert event_names(running_tracker.update(idle_status())) == ["program-stopped"]

    def test_an_error_after_the_grace_time_does_not_change_a_reported_finish(
        self, running_tracker, clock
    ):
        running_tracker.update(idle_status())
        clock.advance(job_monitor.END_GRACE)
        assert event_names(running_tracker.due_events()) == ["program-finished"]
        running_tracker.note_error()
        assert running_tracker.due_events(force=True) == []

    def test_an_error_before_a_run_does_not_mark_that_run(self, tracker, clock):
        tracker.update(idle_status())
        tracker.note_error()
        tracker.update(running_status())
        tracker.update(idle_status())
        clock.advance(job_monitor.END_GRACE)
        assert event_names(tracker.due_events()) == ["program-finished"]

    def test_only_a_replaced_connection_is_an_older_one(self, tracker):
        tracker.update(idle_status(connection_id="server-1"))
        tracker.update(idle_status(connection_id="server-2"))
        tracker.update(running_status(connection_id="server-2"))
        assert tracker.is_from_an_older_connection("server-1")
        assert not tracker.is_from_an_older_connection("server-2")
        assert not tracker.is_from_an_older_connection("server-3")

    def test_an_error_without_a_connection_id_counts(self, running_tracker, clock):
        assert not running_tracker.is_from_an_older_connection("")
        running_tracker.note_error()
        running_tracker.update(idle_status())
        clock.advance(job_monitor.END_GRACE)
        assert event_names(running_tracker.due_events()) == ["program-stopped"]


class TestMachineState:
    def test_an_estop_during_a_run_is_reported_and_stops_the_run(self, running_tracker, clock):
        events = running_tracker.update(idle_status(task_state=linuxcnc_pb2.STATE_ESTOP))
        assert events == [("estop", "E-stop is active")]
        clock.advance(job_monitor.END_GRACE)
        assert event_names(running_tracker.due_events()) == ["program-stopped"]

    def test_off_and_on(self, tracker):
        tracker.update(idle_status(task_state=linuxcnc_pb2.STATE_ESTOP))
        assert tracker.update(idle_status(task_state=linuxcnc_pb2.STATE_ESTOP_RESET)) == [
            ("machine-off", "The machine is off")
        ]
        assert tracker.update(idle_status(task_state=linuxcnc_pb2.STATE_ON)) == [
            ("machine-on", "The machine is on")
        ]
        assert tracker.update(idle_status(task_state=linuxcnc_pb2.STATE_OFF)) == [
            ("machine-off", "The machine is off")
        ]

    def test_an_unspecified_machine_state_is_not_a_change(self, tracker):
        tracker.update(idle_status())
        unknown_state = idle_status(task_state=linuxcnc_pb2.TASK_STATE_UNSPECIFIED)
        assert tracker.update(unknown_state) == []
        assert tracker.update(idle_status()) == []


class TestANewConnection:
    def test_a_run_in_progress_becomes_unknown_and_nothing_is_carried_over(
        self, running_tracker, clock
    ):
        running_tracker.note_error()
        clock.advance(60)
        events = running_tracker.update(running_status(connection_id="server-2"))
        assert events == [("program-unknown", f"{PROGRAM} was running; its outcome is unknown")]
        # The run found on the new connection has no timer and no error flag.
        running_tracker.update(idle_status(connection_id="server-2"))
        clock.advance(job_monitor.END_GRACE)
        assert running_tracker.due_events() == [("program-finished", f"{PROGRAM} finished")]

    def test_an_estop_is_not_swallowed_by_program_unknown(self, running_tracker):
        events = running_tracker.update(
            idle_status(connection_id="server-2", task_state=linuxcnc_pb2.STATE_ESTOP)
        )
        assert events == [
            ("estop", "E-stop is active"),
            ("program-unknown", f"{PROGRAM} was running; its outcome is unknown"),
        ]

    def test_an_idle_machine_on_a_new_connection_reports_nothing(self, tracker):
        tracker.update(idle_status(connection_id="server-1"))
        assert tracker.update(idle_status(connection_id="server-2")) == []

    def test_an_end_held_back_is_reported_before_the_break(self, running_tracker):
        running_tracker.update(idle_status())
        events = running_tracker.update(idle_status(connection_id="server-2"))
        assert event_names(events) == ["program-finished"]

    def test_an_empty_connection_id_is_not_a_new_connection(self, running_tracker):
        assert running_tracker.update(running_status(connection_id="")) == []
        assert running_tracker.update(running_status(connection_id="server-1")) == []


class TestAStatusOutage:
    def test_the_same_run_still_going_is_not_reported_but_loses_its_timer_and_error(
        self, running_tracker, clock
    ):
        running_tracker.note_error()
        assert running_tracker.connection_lost() == []
        clock.advance(300)
        assert running_tracker.update(running_status()) == []
        running_tracker.update(idle_status())
        clock.advance(job_monitor.END_GRACE)
        assert running_tracker.due_events() == [("program-finished", f"{PROGRAM} finished")]

    def test_a_run_that_is_over_after_the_outage_is_unknown(self, running_tracker):
        running_tracker.connection_lost()
        assert running_tracker.update(idle_status()) == [
            ("program-unknown", f"{PROGRAM} was running; its outcome is unknown")
        ]
        assert running_tracker.update(idle_status()) == []

    def test_another_file_running_after_the_outage_leaves_the_first_unknown(self, running_tracker):
        running_tracker.connection_lost()
        events = running_tracker.update(running_status(program_file=OTHER_PROGRAM))
        assert event_names(events) == ["program-unknown"]

    def test_an_estop_during_the_outage_is_reported(self, running_tracker):
        running_tracker.connection_lost()
        events = running_tracker.update(idle_status(task_state=linuxcnc_pb2.STATE_ESTOP))
        assert event_names(events) == ["estop", "program-unknown"]

    def test_an_end_held_back_is_reported_when_the_connection_is_lost(self, running_tracker):
        running_tracker.update(idle_status())
        assert event_names(running_tracker.connection_lost()) == ["program-finished"]
        assert running_tracker.update(idle_status()) == []

    def test_an_outage_reported_twice_changes_nothing(self, running_tracker):
        running_tracker.connection_lost()
        assert running_tracker.connection_lost() == []
        assert event_names(running_tracker.update(idle_status())) == ["program-unknown"]


class TestTheWebhookUrl:
    @pytest.mark.parametrize("webhook_url", [
        "https://hooks.example.com/cnc", "http://127.0.0.1:8080/", "http://[::1]:8080/hook",
    ])
    def test_a_usable_url(self, webhook_url):
        assert job_monitor.webhook_url_problem(webhook_url) is None

    @pytest.mark.parametrize("webhook_url", [
        "", "hooks.example.com/cnc", "ftp://example.com/", "https:///path", "http://host:port/",
        "file:///etc/passwd",
    ])
    def test_a_url_that_is_refused(self, webhook_url):
        assert job_monitor.webhook_url_problem(webhook_url)
