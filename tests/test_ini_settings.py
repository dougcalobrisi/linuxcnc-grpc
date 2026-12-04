"""
The INI file is read in one place, once per connection, and no read is
started while the last status shows the machine in cycle (best effort).

LinuxCNC's INI reader (linuxcnc.ini and its find) does its file I/O holding
Python's interpreter lock, so while it runs no thread of the server runs,
stops included. These tests count the opens of a stand-in reader.
"""

import ctypes
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import grpc
import pytest

from test_error_broker import (  # noqa: F401  (make_service is a fixture)
    FakeErrorChannel,
    make_service,
    wait_until,
)

ERROR_CHANNEL_AUTO = "auto"
ERROR_CHANNEL_ALWAYS = "always"
ERROR_CHANNEL_ON_DEMAND = "on-demand"
ERROR_CHANNEL_OFF = "off"
GUI_DISPLAY = "axis"
HEADLESS_DISPLAY = "headless"
THREAD_WAIT_TIMEOUT = 5.0

# A three-axis mill, as in LinuxCNC's sim/axis sample configuration.
MILL_INI_VALUES = {
    ("KINS", "KINEMATICS"): "trivkins",
    ("TRAJ", "COORDINATES"): "X Y Z",
    ("TRAJ", "MAX_LINEAR_VELOCITY"): "4",
    ("JOINT_0", "MAX_VELOCITY"): "5",
    ("AXIS_X", "MAX_VELOCITY"): "4",
}


class CountingIniReader:
    """
    Stands in for linuxcnc.ini: counts opens and lookups, answers from a
    dict. With hold_interpreter_lock_for, every open holds the interpreter
    lock for that long, as LinuxCNC's reader does while its file I/O waits.
    """

    def __init__(self, values, hold_interpreter_lock_for=0.0):
        self.values = dict(values)
        self.hold_interpreter_lock_for = hold_interpreter_lock_for
        self.opened_files = []
        self.lookups = []
        self.unreadable_error = None

    @property
    def open_count(self):
        return len(self.opened_files)

    def __call__(self, ini_filename):
        self.opened_files.append(ini_filename)
        if self.hold_interpreter_lock_for:
            # libc sleep called with the interpreter lock held.
            ctypes.PyDLL(None).sleep(int(self.hold_interpreter_lock_for))
        if self.unreadable_error is not None:
            raise self.unreadable_error
        ini_file = MagicMock()
        ini_file.find.side_effect = self._find
        return ini_file

    def _find(self, section, key):
        self.lookups.append((section, key))
        return self.values.get((section, key))


def put_in_cycle(stat, linuxcnc_module):
    """A program running: machine on, interpreter reading, motion under way."""
    stat.task_state = linuxcnc_module.STATE_ON
    stat.interp_state = linuxcnc_module.INTERP_READING
    stat.inpos = False
    stat.current_vel = 0.5


def make_idle(stat, linuxcnc_module):
    stat.task_state = linuxcnc_module.STATE_ON
    stat.interp_state = linuxcnc_module.INTERP_IDLE
    stat.inpos = True
    stat.current_vel = 0.0


def service_globals(service):
    """The service module's namespace the servicer was built from (the
    fixture imports it with a mocked linuxcnc module and then drops it from
    sys.modules)."""
    return type(service).__init__.__globals__


def get_machine_config(service, context):
    from linuxcnc_pb import linuxcnc_pb2

    return service.GetMachineConfig(linuxcnc_pb2.GetMachineConfigRequest(), context)


def server_info(service, context):
    from linuxcnc_pb import linuxcnc_pb2

    return service.GetServerInfo(linuxcnc_pb2.GetServerInfoRequest(), context)


def estop_request():
    from linuxcnc_pb import linuxcnc_pb2

    return linuxcnc_pb2.LinuxCNCCommand(
        state=linuxcnc_pb2.StateCommand(state=linuxcnc_pb2.STATE_ESTOP)
    )


def new_context():
    context = MagicMock(spec=grpc.ServicerContext)
    context.is_active.return_value = True
    return context


@pytest.fixture
def ini_reader(mock_linuxcnc_module):
    reader = CountingIniReader({**MILL_INI_VALUES, ("DISPLAY", "DISPLAY"): GUI_DISPLAY})
    mock_linuxcnc_module.ini = reader
    return reader


class TestMachineIsInCycle:
    """The predicate that decides whether the INI file may be read."""

    @pytest.fixture
    def in_cycle(self, mock_linuxcnc_module):
        with patch.dict(sys.modules, {"linuxcnc": mock_linuxcnc_module}):
            sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)
            from linuxcnc_grpc.linuxcnc_service import machine_is_in_cycle

            yield machine_is_in_cycle

    @pytest.mark.parametrize(
        "task_state, interp_state, inpos, current_vel, expected",
        [
            # On and idle: not in cycle.
            ("STATE_ON", "INTERP_IDLE", True, 0.0, False),
            ("STATE_ON", "INTERP_IDLE", True, 1e-7, False),
            ("STATE_ON", "INTERP_IDLE", True, -1e-7, False),
            # On and busy, by any one of the three terms.
            ("STATE_ON", "INTERP_READING", True, 0.0, True),
            ("STATE_ON", "INTERP_PAUSED", True, 0.0, True),
            ("STATE_ON", "INTERP_WAITING", True, 0.0, True),
            ("STATE_ON", "INTERP_IDLE", False, 0.0, True),
            ("STATE_ON", "INTERP_IDLE", True, 0.5, True),
            ("STATE_ON", "INTERP_IDLE", True, -0.5, True),
            ("STATE_ON", "INTERP_IDLE", True, 1e-6, True),
            # E-stop, E-stop reset and off are never in cycle (after an E-stop
            # the velocity keeps its last value).
            ("STATE_ESTOP", "INTERP_READING", False, 0.5, False),
            ("STATE_ESTOP_RESET", "INTERP_READING", False, 0.5, False),
            ("STATE_OFF", "INTERP_READING", False, 0.5, False),
        ],
    )
    def test_table(
        self, in_cycle, mock_linuxcnc_module, mock_linuxcnc_stat,
        task_state, interp_state, inpos, current_vel, expected,
    ):
        mock_linuxcnc_stat.task_state = getattr(mock_linuxcnc_module, task_state)
        mock_linuxcnc_stat.interp_state = getattr(mock_linuxcnc_module, interp_state)
        mock_linuxcnc_stat.inpos = inpos
        mock_linuxcnc_stat.current_vel = current_vel

        assert in_cycle(mock_linuxcnc_stat) is expected

    def test_a_busy_value_that_cannot_be_read_counts_as_busy(
        self, in_cycle, mock_linuxcnc_stat
    ):
        mock_linuxcnc_stat.current_vel = "not a number"
        assert in_cycle(mock_linuxcnc_stat) is True

    def test_no_task_state_counts_as_in_cycle(self, in_cycle, mock_linuxcnc_stat):
        del mock_linuxcnc_stat.task_state
        assert in_cycle(mock_linuxcnc_stat) is True

    @pytest.mark.parametrize("unknown_task_state", [0, 99, None, "3", True, 3.0])
    def test_an_unknown_task_state_counts_as_in_cycle(
        self, in_cycle, mock_linuxcnc_stat, unknown_task_state
    ):
        mock_linuxcnc_stat.task_state = unknown_task_state
        assert in_cycle(mock_linuxcnc_stat) is True

    def test_a_real_joint_homing_counts_as_in_cycle(self, in_cycle, mock_linuxcnc_stat):
        """During homing's switch-settle delay the rest of the status reads idle."""
        mock_linuxcnc_stat.joint[1]["homing"] = True
        assert in_cycle(mock_linuxcnc_stat) is True

    def test_homing_flag_of_an_entry_past_the_real_joints_is_ignored(
        self, in_cycle, mock_linuxcnc_stat
    ):
        mock_linuxcnc_stat.joints = 2
        mock_linuxcnc_stat.joint[2]["homing"] = True
        assert in_cycle(mock_linuxcnc_stat) is False

    def test_homing_in_e_stop_is_not_in_cycle(
        self, in_cycle, mock_linuxcnc_module, mock_linuxcnc_stat
    ):
        mock_linuxcnc_stat.task_state = mock_linuxcnc_module.STATE_ESTOP
        mock_linuxcnc_stat.joint[0]["homing"] = True
        assert in_cycle(mock_linuxcnc_stat) is False

    def test_unreadable_joint_entries_count_as_in_cycle(self, in_cycle, mock_linuxcnc_stat):
        mock_linuxcnc_stat.joint = None
        assert in_cycle(mock_linuxcnc_stat) is True


class TestConnectWhenIdle:
    """The usual case: the machine is not in cycle when the server connects."""

    def test_reads_once_and_get_machine_config_opens_nothing(
        self, make_service, ini_reader, mock_linuxcnc_stat, mock_grpc_context
    ):
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        assert ini_reader.opened_files == [mock_linuxcnc_stat.ini_filename]
        lookups_at_connect = len(ini_reader.lookups)

        configs = [get_machine_config(service, mock_grpc_context) for _ in range(5)]

        assert ini_reader.open_count == 1
        assert len(ini_reader.lookups) == lookups_at_connect
        mock_grpc_context.abort.assert_not_called()
        for config in configs:
            assert config.ini_readable is True
            assert config.kinematics_module == "trivkins"
            assert config.max_linear_velocity == 4.0
            assert config.joints[0].max_velocity == 5.0
        assert service._error_broker.effective_mode == ERROR_CHANNEL_ON_DEMAND

    def test_one_pass_asks_for_each_value_once(
        self, make_service, ini_reader, mock_linuxcnc_stat
    ):
        make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)

        assert len(ini_reader.lookups) == len(set(ini_reader.lookups))
        assert ("DISPLAY", "DISPLAY") in ini_reader.lookups
        # Only the three real joints of the sixteen entries are asked for.
        assert ("JOINT_2", "MAX_VELOCITY") in ini_reader.lookups
        assert not any(section == "JOINT_3" for section, _ in ini_reader.lookups)

    @pytest.mark.parametrize(
        "explicit_mode", [ERROR_CHANNEL_ON_DEMAND, ERROR_CHANNEL_ALWAYS, ERROR_CHANNEL_OFF]
    )
    def test_explicit_mode_never_asks_for_the_display_but_config_has_its_values(
        self, make_service, ini_reader, mock_grpc_context, explicit_mode
    ):
        service = make_service(FakeErrorChannel(), error_channel_mode=explicit_mode)

        config = get_machine_config(service, mock_grpc_context)

        assert ("DISPLAY", "DISPLAY") not in ini_reader.lookups
        assert ini_reader.open_count == 1
        assert config.ini_readable is True
        assert config.kinematics_module == "trivkins"
        assert service._error_broker.effective_mode == explicit_mode

    def test_unreadable_ini_is_read_once_per_connection(
        self, make_service, ini_reader, mock_linuxcnc_module, mock_grpc_context
    ):
        ini_reader.unreadable_error = mock_linuxcnc_module.error("inifile.open(/x.ini) failed")
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)

        first = get_machine_config(service, mock_grpc_context)
        second = get_machine_config(service, mock_grpc_context)

        assert service._error_broker.effective_mode == ERROR_CHANNEL_ALWAYS
        assert first.ini_readable is False and second.ini_readable is False
        assert first.joint_count == 3
        assert ini_reader.open_count == 1
        mock_grpc_context.abort.assert_not_called()

    def test_status_without_ini_filename_opens_nothing(
        self, make_service, ini_reader, mock_linuxcnc_stat, mock_grpc_context
    ):
        del mock_linuxcnc_stat.ini_filename
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)

        config = get_machine_config(service, mock_grpc_context)

        assert ini_reader.open_count == 0
        assert config.ini_readable is False
        assert config.ini_filename == ""
        assert service._error_broker.effective_mode == ERROR_CHANNEL_ALWAYS
        mock_grpc_context.abort.assert_not_called()

    def test_a_new_connection_reads_again(
        self, make_service, ini_reader, mock_grpc_context
    ):
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        assert ini_reader.open_count == 1

        assert service._connect()
        get_machine_config(service, mock_grpc_context)

        assert ini_reader.open_count == 2

    def test_a_different_ini_filename_is_read_once_the_machine_is_idle(
        self, make_service, ini_reader, mock_linuxcnc_stat, mock_grpc_context
    ):
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        mock_linuxcnc_stat.ini_filename = "/configs/other.ini"
        ini_reader.values[("DISPLAY", "DISPLAY")] = HEADLESS_DISPLAY

        config = get_machine_config(service, mock_grpc_context)

        assert ini_reader.opened_files[-1] == "/configs/other.ini"
        assert ini_reader.open_count == 2
        assert config.ini_filename == "/configs/other.ini"
        assert service._error_broker.effective_mode == ERROR_CHANNEL_ALWAYS


class TestEmptyStatusAtTheConnect:
    """A status not yet written by LinuxCNC's task names no INI file."""

    def test_auto_is_decided_once_the_status_names_the_ini_file(
        self, make_service, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat
    ):
        real_ini_filename = mock_linuxcnc_stat.ini_filename
        mock_linuxcnc_stat.ini_filename = ""
        mock_linuxcnc_stat.task_state = 0
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        assert ini_reader.open_count == 0
        assert service._error_broker.effective_mode == ERROR_CHANNEL_ALWAYS

        # The task writes its first status: machine in E-stop, INI file named.
        mock_linuxcnc_stat.ini_filename = real_ini_filename
        mock_linuxcnc_stat.task_state = mock_linuxcnc_module.STATE_ESTOP
        with service._lock:
            service._poll_status()
        service._refresh_ini_settings_if_due()

        assert ini_reader.opened_files == [real_ini_filename]
        assert service._error_broker.effective_mode == ERROR_CHANNEL_ON_DEMAND


class TestConnectInCycle:
    """The server connects (or restarts) while a program is running."""

    @pytest.fixture
    def service_in_cycle(self, make_service, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat):
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)
        return make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)

    def test_nothing_is_opened_and_auto_reads_as_always(
        self, service_in_cycle, ini_reader, mock_grpc_context, caplog
    ):
        assert ini_reader.open_count == 0
        assert service_in_cycle._error_broker.effective_mode == ERROR_CHANNEL_ALWAYS
        assert server_info(service_in_cycle, mock_grpc_context).error_channel_mode == (
            ERROR_CHANNEL_ALWAYS
        )

    def test_the_provisional_mode_is_logged(
        self, make_service, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat, caplog
    ):
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)
        with caplog.at_level("INFO", logger="linuxcnc_grpc.linuxcnc_service"):
            make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)

        auto_lines = [
            record for record in caplog.records
            if record.getMessage().startswith("Error channel auto")
        ]
        assert len(auto_lines) == 1
        assert auto_lines[0].levelname == "WARNING"
        assert "for now" in auto_lines[0].getMessage()
        assert "in cycle" in auto_lines[0].getMessage()
        assert "--error-channel on-demand" in auto_lines[0].getMessage()

    def test_get_machine_config_is_refused_with_the_reason(
        self, service_in_cycle, ini_reader, mock_grpc_context
    ):
        mock_grpc_context.abort.side_effect = Exception("aborted")

        with pytest.raises(Exception, match="aborted"):
            get_machine_config(service_in_cycle, mock_grpc_context)

        module = service_globals(service_in_cycle)
        mock_grpc_context.abort.assert_called_once_with(
            grpc.StatusCode.FAILED_PRECONDITION, module["INI_NOT_READ_IN_CYCLE_MESSAGE"]
        )
        mock_grpc_context.set_trailing_metadata.assert_called_once_with(
            ((module["REASON_METADATA_KEY"], "ini-not-read-in-cycle"),)
        )
        assert ini_reader.open_count == 0

    def test_a_cycle_that_ends_between_the_two_polls_is_read_and_answered(
        self, service_in_cycle, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat,
        mock_grpc_context,
    ):
        """
        The first pass's poll shows the machine in cycle, the second pass's
        shows it idle: that idle poll admits the read, and a third pass
        answers from it instead of refusing.
        """
        polls_before_the_call = mock_linuxcnc_stat.poll.call_count
        statuses_read = []

        def poll_that_ends_the_cycle_after_the_first_read():
            statuses_read.append(True)
            # _poll_status polls twice per read: the cycle ends during the
            # second pass's read (after the read between the passes was
            # declined).
            if len(statuses_read) == 3:
                make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)

        mock_linuxcnc_stat.poll.side_effect = poll_that_ends_the_cycle_after_the_first_read

        config = get_machine_config(service_in_cycle, mock_grpc_context)

        mock_grpc_context.abort.assert_not_called()
        assert config.ini_readable is True
        assert ini_reader.open_count == 1
        assert mock_linuxcnc_stat.poll.call_count - polls_before_the_call == 6

    def test_still_in_cycle_at_the_second_poll_is_refused_after_two_passes(
        self, service_in_cycle, ini_reader, mock_linuxcnc_stat, mock_grpc_context
    ):
        """A refusal in cycle keeps its two passes (two status reads)."""
        mock_grpc_context.abort.side_effect = Exception("aborted")
        polls_before_the_call = mock_linuxcnc_stat.poll.call_count

        with pytest.raises(Exception, match="aborted"):
            get_machine_config(service_in_cycle, mock_grpc_context)

        assert ini_reader.open_count == 0
        assert mock_linuxcnc_stat.poll.call_count - polls_before_the_call == 4

    def test_first_status_read_out_of_cycle_reads_once_and_decides(
        self, service_in_cycle, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat,
        mock_grpc_context, caplog,
    ):
        service_in_cycle._refresh_ini_settings_if_due()
        assert ini_reader.open_count == 0

        make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)
        with caplog.at_level("INFO", logger="linuxcnc_grpc.linuxcnc_service"):
            with service_in_cycle._lock:
                service_in_cycle._poll_status()
            service_in_cycle._refresh_ini_settings_if_due()
            service_in_cycle._refresh_ini_settings_if_due()
            config = get_machine_config(service_in_cycle, mock_grpc_context)

        assert ini_reader.open_count == 1
        assert service_in_cycle._error_broker.effective_mode == ERROR_CHANNEL_ON_DEMAND
        assert config.ini_readable is True
        mock_grpc_context.abort.assert_not_called()
        decided = [
            record.getMessage() for record in caplog.records
            if record.getMessage().startswith("Error channel auto")
        ]
        assert len(decided) == 1 and "'axis'" in decided[0]

    def test_get_machine_config_reads_when_the_cycle_has_ended(
        self, service_in_cycle, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat,
        mock_grpc_context,
    ):
        """A directly built servicer has no instance watch: the call reads itself."""
        make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)

        config = get_machine_config(service_in_cycle, mock_grpc_context)

        assert ini_reader.open_count == 1
        assert config.ini_readable is True
        assert config.kinematics_module == "trivkins"
        mock_grpc_context.abort.assert_not_called()

    def test_the_instance_watch_makes_the_deferred_read(
        self, service_in_cycle, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat
    ):
        module = service_globals(service_in_cycle)
        with patch.dict(module, {"LINUXCNC_INSTANCE_CHECK_INTERVAL": 0.01}), \
                patch.object(
                    module["linuxcnc_instance"], "gone_linuxcnc_segments", return_value=[]
                ):
            service_in_cycle.start_watching_linuxcnc_instance()
            time.sleep(0.1)
            assert ini_reader.open_count == 0
            make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)
            wait_until(lambda: ini_reader.open_count == 1)
            wait_until(
                lambda: service_in_cycle._error_broker.effective_mode == ERROR_CHANNEL_ON_DEMAND
            )
            time.sleep(0.1)
            service_in_cycle.close()

        assert ini_reader.open_count == 1

    def test_once_read_get_machine_config_answers_in_a_later_cycle(
        self, service_in_cycle, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat,
        mock_grpc_context,
    ):
        make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)
        get_machine_config(service_in_cycle, mock_grpc_context)
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)

        config = get_machine_config(service_in_cycle, mock_grpc_context)

        assert config.ini_readable is True
        assert ini_reader.open_count == 1
        mock_grpc_context.abort.assert_not_called()

    def test_a_connect_in_cycle_drops_what_an_earlier_connection_read(
        self, make_service, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat,
        mock_grpc_context,
    ):
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        assert service._error_broker.effective_mode == ERROR_CHANNEL_ON_DEMAND
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)

        assert service._connect()

        assert ini_reader.open_count == 1
        assert service._error_broker.effective_mode == ERROR_CHANNEL_ALWAYS
        mock_grpc_context.abort.side_effect = Exception("aborted")
        with pytest.raises(Exception, match="aborted"):
            get_machine_config(service, mock_grpc_context)
        assert mock_grpc_context.abort.call_args[0][0] == grpc.StatusCode.FAILED_PRECONDITION


class TestExplicitModeConnectInCycle:
    """An explicit error-channel mode is never touched by the deferred read."""

    @pytest.mark.parametrize(
        "explicit_mode", [ERROR_CHANNEL_ON_DEMAND, ERROR_CHANNEL_ALWAYS, ERROR_CHANNEL_OFF]
    )
    def test_deferred_read_keeps_the_mode_and_serves_the_config(
        self, make_service, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat,
        mock_grpc_context, explicit_mode,
    ):
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)
        service = make_service(FakeErrorChannel(), error_channel_mode=explicit_mode)
        assert ini_reader.open_count == 0
        assert service._error_broker.effective_mode == explicit_mode
        mock_grpc_context.abort.side_effect = Exception("aborted")
        with pytest.raises(Exception, match="aborted"):
            get_machine_config(service, mock_grpc_context)
        assert mock_grpc_context.abort.call_args[0][0] == grpc.StatusCode.FAILED_PRECONDITION

        make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)
        answering_context = new_context()
        config = get_machine_config(service, answering_context)

        answering_context.abort.assert_not_called()
        assert config.ini_readable is True
        assert config.kinematics_module == "trivkins"
        assert ini_reader.open_count == 1
        assert ("DISPLAY", "DISPLAY") not in ini_reader.lookups
        assert service._error_broker.effective_mode == explicit_mode
        assert server_info(service, new_context()).error_channel_mode == explicit_mode


class BlockingIniReader(CountingIniReader):
    """
    A CountingIniReader whose opens wait for release (one Event per open
    while block_opens is set), and that records the most opens in progress
    at once.
    """

    def __init__(self, values):
        super().__init__(values)
        self.block_opens = True
        self.open_entered = threading.Semaphore(0)
        self.release_open = threading.Event()
        self._in_progress = 0
        self.most_at_once = 0
        self._count_lock = threading.Lock()

    def __call__(self, ini_filename):
        with self._count_lock:
            self._in_progress += 1
            self.most_at_once = max(self.most_at_once, self._in_progress)
        try:
            # Counted when the open begins, before it waits.
            self.opened_files.append(ini_filename)
            if self.block_opens:
                self.open_entered.release()
                assert self.release_open.wait(THREAD_WAIT_TIMEOUT)
            ini_file = MagicMock()
            ini_file.find.side_effect = self._find
            return ini_file
        finally:
            with self._count_lock:
                self._in_progress -= 1


class WaiterRecordingLock:
    """
    Stands in for the servicer's _ini_read_serializer and records the
    threads that have started a blocking acquire, so a test can release a
    read only once a given caller waits for it.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._condition = threading.Condition()
        self._waiting_threads = set()

    def acquire(self, blocking=True):
        if blocking:
            with self._condition:
                self._waiting_threads.add(threading.current_thread())
                self._condition.notify_all()
        return self._lock.acquire(blocking)

    def release(self):
        self._lock.release()

    def wait_until_waiting(self, thread, timeout):
        with self._condition:
            return self._condition.wait_for(
                lambda: thread in self._waiting_threads, timeout
            )


class TestOneAdmissionPath:
    """Connect, reconnect, the watch and GetMachineConfig read through one path."""

    @pytest.fixture
    def deferred_service(self, make_service, mock_linuxcnc_module, mock_linuxcnc_stat):
        """A servicer that connected in cycle; the machine is idle now; opens block."""
        reader = BlockingIniReader({**MILL_INI_VALUES, ("DISPLAY", "DISPLAY"): GUI_DISPLAY})
        mock_linuxcnc_module.ini = reader
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        assert reader.open_count == 0
        make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)
        threads = []

        def start(target, *args):
            thread = threading.Thread(target=target, args=args, daemon=True)
            thread.start()
            threads.append(thread)
            return thread

        yield service, reader, start
        reader.release_open.set()
        for thread in threads:
            thread.join(THREAD_WAIT_TIMEOUT)

    def test_at_most_one_read_at_a_time(self, deferred_service, mock_grpc_context):
        service, reader, start = deferred_service
        serializer = WaiterRecordingLock()
        service._ini_read_serializer = serializer
        start(service._refresh_ini_settings_if_due)
        assert reader.open_entered.acquire(timeout=THREAD_WAIT_TIMEOUT)

        # The watch does not wait for a read in progress.
        service._refresh_ini_settings_if_due()
        config_results = []
        config_thread = start(
            lambda: config_results.append(get_machine_config(service, mock_grpc_context))
        )
        connect_results = []
        connect_thread = start(lambda: connect_results.append(service._connect()))
        # The reconnect counts the reads made before it waits; release the
        # read only once it waits, or it may not see the read at all.
        assert serializer.wait_until_waiting(connect_thread, THREAD_WAIT_TIMEOUT)
        assert reader.open_count == 1

        reader.block_opens = False
        reader.release_open.set()
        config_thread.join(THREAD_WAIT_TIMEOUT)
        connect_thread.join(THREAD_WAIT_TIMEOUT)

        assert reader.most_at_once == 1
        # GetMachineConfig answered from the read it waited for, and so did
        # the reconnect: that read was of the same file, made after the
        # reconnect polled its new status, and covers every key it needs,
        # so the file is not read a second time.
        assert config_results[0].ini_readable is True
        assert connect_results == [True]
        assert reader.open_count == 1
        assert service._ini_settings is not None
        assert service._ini_settings.readable

    @pytest.mark.parametrize("what_changes", ["closed", "gone", "snapshot"])
    def test_a_queued_reconnect_checks_again_before_reading(
        self, deferred_service, what_changes
    ):
        service, reader, start = deferred_service
        start(service._refresh_ini_settings_if_due)
        assert reader.open_entered.acquire(timeout=THREAD_WAIT_TIMEOUT)
        snapshot = service._connection_snapshot()
        connect_results = []
        connect_thread = start(
            lambda: connect_results.append(service._connect(expected_snapshot=snapshot))
        )
        if what_changes == "closed":
            service._stop_requested.set()
        elif what_changes == "gone":
            service._set_gone_reason("test: gone")
        else:
            with service._lock:
                service._connection_generation += 1

        reader.block_opens = False
        reader.release_open.set()
        connect_thread.join(THREAD_WAIT_TIMEOUT)

        assert connect_results == [False]
        assert reader.open_count == 1

    @pytest.mark.parametrize("what_changes", ["file name", "gone", "closed", "generation"])
    def test_a_result_is_dropped_when_something_changed_during_the_read(
        self, deferred_service, mock_linuxcnc_stat, what_changes
    ):
        service, reader, start = deferred_service
        reading_thread = start(service._refresh_ini_settings_if_due)
        assert reader.open_entered.acquire(timeout=THREAD_WAIT_TIMEOUT)
        if what_changes == "file name":
            # Same generation, another file: the old file's auto decision
            # (axis, on-demand) must not be installed.
            mock_linuxcnc_stat.ini_filename = "/configs/other.ini"
            with service._lock:
                service._poll_status()
        elif what_changes == "gone":
            service._set_gone_reason("test: gone")
        elif what_changes == "closed":
            service._stop_requested.set()
        else:
            with service._lock:
                service._connection_generation += 1

        reader.release_open.set()
        reading_thread.join(THREAD_WAIT_TIMEOUT)

        assert reader.open_count == 1
        assert service._ini_settings is None
        assert service._error_broker.effective_mode == ERROR_CHANNEL_ALWAYS


class TestConnectAfterWaitingForARead:
    """
    A connect that waited behind another INI read decides again from what
    that read left: the newest status the server has, and its settings.
    """

    class _SerializerThatSignals:
        """
        The INI read serializer, signalling when a caller starts to wait.

        The test's own acquisition (hold_for_the_test) does not signal, so
        someone_waits means the connect has reached the serializer, which it
        does after it sampled the read count: the test changes the count
        only after that, and each test exercises its branch every time.
        """

        def __init__(self):
            self._real_lock = threading.Lock()
            self.someone_waits = threading.Event()

        def hold_for_the_test(self):
            assert self._real_lock.acquire(blocking=False)

        def acquire(self, blocking=True):
            self.someone_waits.set()
            return self._real_lock.acquire(blocking)

        def release(self):
            self._real_lock.release()

    @pytest.mark.parametrize(
        "published_status, opens_expected",
        [("in cycle", 0), ("idle", 1)],
    )
    def test_the_newest_status_in_cycle_defers_the_read(
        self, make_service, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat,
        published_status, opens_expected,
    ):
        from types import SimpleNamespace

        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        assert ini_reader.open_count == 0
        # The connect's own status shows the machine idle.
        make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)
        serializer = self._SerializerThatSignals()
        service._ini_read_serializer = serializer
        serializer.hold_for_the_test()
        connect_results = []
        connect_thread = threading.Thread(
            target=lambda: connect_results.append(service._connect()), daemon=True
        )
        connect_thread.start()
        try:
            assert serializer.someone_waits.wait(THREAD_WAIT_TIMEOUT)
            # Meanwhile a deferred read ran (its result is not reusable:
            # nothing was installed), and an RPC published a newer status.
            service._ini_reads_made += 1
            if published_status == "in cycle":
                newer_status_in_cycle = SimpleNamespace()
                put_in_cycle(newer_status_in_cycle, mock_linuxcnc_module)
                with service._lock:
                    service._stat = newer_status_in_cycle
        finally:
            serializer.release()
        connect_thread.join(THREAD_WAIT_TIMEOUT)

        assert connect_results == [True]
        assert ini_reader.open_count == opens_expected
        assert (service._ini_settings is not None) == (opens_expected == 1)

    def test_no_read_meanwhile_means_the_published_status_is_not_consulted(
        self, make_service, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat
    ):
        """Without a read during the wait, the connect's own status is the newest."""
        from types import SimpleNamespace

        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)
        older_status_in_cycle = SimpleNamespace()
        put_in_cycle(older_status_in_cycle, mock_linuxcnc_module)
        with service._lock:
            service._stat = older_status_in_cycle

        assert service._connect() is True

        assert ini_reader.open_count == 1

    def test_settings_for_another_file_are_not_reused(
        self, make_service, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat
    ):
        """A read of another INI file during the wait does not stand in for this one."""
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)
        ini_settings_type = service_globals(service)["IniSettings"]
        serializer = self._SerializerThatSignals()
        service._ini_read_serializer = serializer
        serializer.hold_for_the_test()
        connect_thread = threading.Thread(target=service._connect, daemon=True)
        connect_thread.start()
        try:
            assert serializer.someone_waits.wait(THREAD_WAIT_TIMEOUT)
            service._ini_reads_made += 1
            with service._lock:
                service._ini_settings = ini_settings_type(
                    "/configs/another.ini", {}, None, frozenset()
                )
        finally:
            serializer.release()
        connect_thread.join(THREAD_WAIT_TIMEOUT)

        assert ini_reader.open_count == 1
        assert service._ini_settings.ini_filename == mock_linuxcnc_stat.ini_filename

    @pytest.mark.parametrize("linuxcnc_restarted", [False, True])
    def test_settings_read_meanwhile_are_not_reused_after_a_restart(
        self, make_service, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat,
        linuxcnc_restarted,
    ):
        """
        Settings of the same file, read during the wait and covering every
        key, are reused, unless the connect's status comes from a LinuxCNC
        that started again (its echo serial is behind the newest one read
        before): that read may have opened the file before the restart.
        """
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)
        assert ini_reader.open_count == 0
        ini_settings_type = service_globals(service)["IniSettings"]
        ini_filename, keys_to_read = service._ini_values_to_read(mock_linuxcnc_stat)
        settings_read_meanwhile = ini_settings_type(
            ini_filename, {**MILL_INI_VALUES, ("DISPLAY", "DISPLAY"): GUI_DISPLAY},
            None, keys_to_read,
        )
        if linuxcnc_restarted:
            # The newest good read was further on than the new status: the
            # echo serial went backwards, a LinuxCNC that started again.
            service._newest_good_read = mock_linuxcnc_stat.echo_serial_number + 100
        serializer = self._SerializerThatSignals()
        service._ini_read_serializer = serializer
        serializer.hold_for_the_test()
        connect_results = []
        connect_thread = threading.Thread(
            target=lambda: connect_results.append(service._connect()), daemon=True
        )
        connect_thread.start()
        try:
            assert serializer.someone_waits.wait(THREAD_WAIT_TIMEOUT)
            # A deferred read installs its result and counts itself in one
            # hold of the state lock.
            with service._lock:
                service._ini_settings = settings_read_meanwhile
                service._ini_reads_made += 1
        finally:
            serializer.release()
        connect_thread.join(THREAD_WAIT_TIMEOUT)

        assert connect_results == [True]
        if linuxcnc_restarted:
            assert ini_reader.open_count == 1
            assert service._ini_settings is not settings_read_meanwhile
            assert service._ini_settings.readable
        else:
            assert ini_reader.open_count == 0
            assert service._ini_settings is settings_read_meanwhile

    def test_a_read_is_counted_in_the_lock_hold_that_installs_it(
        self, make_service, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat
    ):
        """
        A connect samples the read count and the settings in one hold of the
        state lock. A deferred read must count itself in the hold that
        installs its result: a count seen without the result would make a
        connect that waited behind that read take it for an earlier one, and
        skip both the reuse and the newer-status check. Another thread tries
        the state lock while the result is being applied and must never see
        the count changed without the settings.
        """
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)
        reads_before = service._ini_reads_made
        assert service._ini_settings is None
        decide_mode = service_globals(service)["auto_mode_for_display"]
        observed = []

        def sample_without_waiting():
            if service._lock.acquire(blocking=False):
                try:
                    observed.append((service._ini_reads_made, service._ini_settings))
                finally:
                    service._lock.release()

        def decide_mode_while_another_thread_samples(display_value):
            # Called by the reading thread on its way to installing the result.
            sampler = threading.Thread(target=sample_without_waiting)
            sampler.start()
            sampler.join(THREAD_WAIT_TIMEOUT)
            return decide_mode(display_value)

        with patch.dict(
            service_globals(service),
            {"auto_mode_for_display": decide_mode_while_another_thread_samples},
        ):
            service._refresh_ini_settings_if_due()

        assert ini_reader.open_count == 1
        assert service._ini_reads_made == reads_before + 1
        assert service._ini_settings is not None
        # The sampler got the lock between the read and the install: it must
        # have seen neither the count nor the settings yet.
        assert observed == [(reads_before, None)]


class TestIncompleteCache:
    """A status that needs a key the pass did not read gets ini_readable false."""

    def test_joints_added_under_the_same_file_name(
        self, make_service, ini_reader, mock_linuxcnc_stat, mock_grpc_context, caplog
    ):
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        assert get_machine_config(service, mock_grpc_context).ini_readable is True
        mock_linuxcnc_stat.joint = [dict(mock_linuxcnc_stat.joint[0]) for _ in range(16)]
        mock_linuxcnc_stat.joints = 4

        with caplog.at_level("WARNING", logger="linuxcnc_grpc.linuxcnc_service"):
            first = get_machine_config(service, mock_grpc_context)
            second = get_machine_config(service, mock_grpc_context)

        assert first.ini_readable is False and second.ini_readable is False
        assert first.joint_count == 4
        assert first.joints[0].max_velocity == 0.0
        assert ini_reader.open_count == 1
        warnings = [r for r in caplog.records if "do not cover" in r.getMessage()]
        assert len(warnings) == 1
        mock_grpc_context.abort.assert_not_called()


class TestDeferredReadIsNotPublishedLate:
    """A deferred read that ends after close() or a newer connect changes nothing."""

    @pytest.fixture
    def blocking_read(self, make_service, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat):
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)
        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        make_idle(mock_linuxcnc_stat, mock_linuxcnc_module)
        read_started = threading.Event()
        release_read = threading.Event()
        answer_from = ini_reader.__call__

        def first_open_blocks(ini_filename):
            if not read_started.is_set():
                read_started.set()
                release_read.wait(THREAD_WAIT_TIMEOUT)
            return answer_from(ini_filename)

        mock_linuxcnc_module.ini = first_open_blocks
        reading_thread = threading.Thread(target=service._refresh_ini_settings_if_due)
        reading_thread.start()
        assert read_started.wait(THREAD_WAIT_TIMEOUT)
        yield service, release_read, reading_thread
        release_read.set()
        reading_thread.join(THREAD_WAIT_TIMEOUT)

    def test_after_close(self, blocking_read):
        service, release_read, reading_thread = blocking_read

        service.close()
        release_read.set()
        reading_thread.join(THREAD_WAIT_TIMEOUT)

        assert service._ini_settings is None
        assert service._error_broker.effective_mode == ERROR_CHANNEL_ALWAYS

    def test_after_a_newer_connect(
        self, blocking_read, ini_reader, mock_linuxcnc_module, mock_linuxcnc_stat
    ):
        """The newer connect waits for the read in progress; its own result is the one kept."""
        service, release_read, reading_thread = blocking_read
        # The newer connect is made in cycle, so it reads nothing itself.
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)
        generation_before = service._connection_generation
        connect_results = []
        connect_thread = threading.Thread(target=lambda: connect_results.append(service._connect()))
        connect_thread.start()

        release_read.set()
        reading_thread.join(THREAD_WAIT_TIMEOUT)
        connect_thread.join(THREAD_WAIT_TIMEOUT)

        assert connect_results == [True]
        assert service._connection_generation == generation_before + 1
        assert service._ini_settings is None
        assert service._error_broker.effective_mode == ERROR_CHANNEL_ALWAYS


class TestStopsAreNeverBehindAnIniRead:
    """With the machine in cycle no INI open is attempted, so a stop is never held up."""

    def test_no_open_in_cycle_and_the_stop_answers_at_once(
        self, make_service, mock_linuxcnc_module, mock_linuxcnc_stat
    ):
        from linuxcnc_pb import linuxcnc_pb2

        # Each open would stop the whole process for 2 s.
        ini_reader = CountingIniReader(MILL_INI_VALUES, hold_interpreter_lock_for=2)
        mock_linuxcnc_module.ini = ini_reader
        put_in_cycle(mock_linuxcnc_stat, mock_linuxcnc_module)

        service = make_service(FakeErrorChannel(), error_channel_mode=ERROR_CHANNEL_AUTO)
        module = service_globals(service)
        context = new_context()
        context.abort.side_effect = Exception("aborted")
        with pytest.raises(Exception, match="aborted"):
            get_machine_config(service, context)
        server_info(service, new_context())

        stream_context = new_context()
        stream_updates = []
        stream_context.is_active.side_effect = lambda: len(stream_updates) < 5

        def stream():
            for status in service.StreamStatus(
                linuxcnc_pb2.StreamStatusRequest(interval_ms=10), stream_context
            ):
                stream_updates.append(status)

        stream_thread = threading.Thread(target=stream)
        with patch.dict(module, {"LINUXCNC_INSTANCE_CHECK_INTERVAL": 0.01}), \
                patch.object(
                    module["linuxcnc_instance"], "gone_linuxcnc_segments", return_value=[]
                ):
            service.start_watching_linuxcnc_instance()
            stream_thread.start()
            sent_at = time.monotonic()
            response = service.SendCommand(estop_request(), new_context())
            stop_answered_after = time.monotonic() - sent_at
            stream_thread.join(THREAD_WAIT_TIMEOUT)
            # Several passes of the watch with the machine in cycle.
            time.sleep(0.2)
            service.close()

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert stop_answered_after < 1.0
        assert len(stream_updates) == 5
        assert ini_reader.open_count == 0
