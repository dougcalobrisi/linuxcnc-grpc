"""
A LinuxCNC task stopped while it holds the status or error buffer.

Measured on the LinuxCNC 2.9.4 simulator (see nml_file and
_poll_status): a read that cannot get the buffer's semaphore
waits the reader timeout of the NML file and returns normally with the
data of the read before; that object fails every later poll ("emcStatusBuffer
invalid err=5", for the error channel "Error buffer invalid"), also once the
task runs again; a new object reads normally, but if its first read times
out too it is all zero, without an error. A timed-out error channel read
returns (-1, "unrecognized error -1"). The fakes here model exactly that.

tests/fixtures/linuxcnc_stock.nml is LinuxCNC 2.9.4's stock NML file
(/usr/share/linuxcnc/linuxcnc.nml of Debian's linuxcnc-uspace package).
"""

import importlib
import logging
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent import futures
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import grpc
import pytest

from linuxcnc_pb import linuxcnc_pb2, linuxcnc_pb2_grpc

STOCK_NML_FILE = Path(__file__).parent / "fixtures" / "linuxcnc_stock.nml"
# How long a fake read waits for a held semaphore.
FAKE_READ_TIMEOUT = 0.02  # seconds
# Shortened replacement intervals, so a test sees several attempts quickly.
FAKE_FIRST_INTERVAL = 0.05  # seconds
FAKE_MAX_INTERVAL = 0.2  # seconds
# The second look that confirms a holder has exited.
HOLDER_CONFIRM_INTERVAL = 0.05  # seconds
FIRST_COMMAND_SERIAL = 500


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    pytest.fail("condition not reached in time")


# ---------------------------------------------------------------------------
# A model of LinuxCNC's buffers as the linuxcnc module sees them
# ---------------------------------------------------------------------------


class LinuxCNCModel:
    """
    LinuxCNC's status and error buffers, their semaphores and its task.

    ``status_semaphore_held`` / ``error_semaphore_held``: the task is stopped
    holding that buffer. ``echo_serial_number`` and ``state`` are what the
    status buffer holds; ``complete_commands`` makes the task finish every
    command it echoes (state RCS_DONE) or leaves it executing (RCS_EXEC).
    """

    def __init__(self, linuxcnc_module, template_stat):
        self.module = linuxcnc_module
        self.template_stat = template_stat
        self.status_semaphore_held = False
        self.error_semaphore_held = False
        self.echo_serial_number = FIRST_COMMAND_SERIAL - 1
        self.state = linuxcnc_module.RCS_DONE
        self.task_state = linuxcnc_module.STATE_ON
        self.complete_commands = True
        self.queued_error_messages = []
        self.stats_created = []
        self.error_channels_created = []
        # Set to an exception to make every poll of a new stat raise it.
        self.new_stat_first_poll_error = None
        self.new_stat_poll_error = None
        linuxcnc_module.stat.side_effect = self._new_stat
        linuxcnc_module.error_channel.side_effect = self._new_error_channel
        linuxcnc_module.command.side_effect = lambda: ModelCommand(self)
        linuxcnc_module.nmlfile = None

    def _new_stat(self):
        model_stat = ModelStat(self)
        self.stats_created.append(model_stat)
        return model_stat

    def _new_error_channel(self):
        error_channel = ModelErrorChannel(self)
        self.error_channels_created.append(error_channel)
        return error_channel

    def take_command(self, serial):
        """The task takes a command; it is echoed only while the task runs."""
        if self.status_semaphore_held:
            return
        self.echo_serial_number = serial
        self.state = self.module.RCS_DONE if self.complete_commands else self.module.RCS_EXEC


class ModelStat:
    """linuxcnc.stat() as measured: see the module docstring."""

    def __init__(self, model):
        self._model = model
        self._valid = True
        self.polls = 0
        # A new object holds zeros until a read succeeds.
        self.echo_serial_number = 0
        self.state = 0
        self.task_state = 0

    def __getattr__(self, attribute_name):
        # Everything else the mapper reads comes from the shared template.
        return getattr(self._model.template_stat, attribute_name)

    def poll(self):
        self.polls += 1
        model = self._model
        if self.polls == 1 and model.new_stat_first_poll_error is not None and self is not model.stats_created[0]:
            raise model.new_stat_first_poll_error
        if model.new_stat_poll_error is not None and self is not model.stats_created[0]:
            raise model.new_stat_poll_error
        if not self._valid:
            raise model.module.error("emcStatusBuffer invalid err=5")
        if model.status_semaphore_held:
            time.sleep(FAKE_READ_TIMEOUT)
            self._valid = False
            return None
        self.echo_serial_number = model.echo_serial_number
        self.state = model.state
        self.task_state = model.task_state
        return None


class ModelErrorChannel:
    def __init__(self, model):
        self._model = model
        self._valid = True

    def poll(self):
        model = self._model
        if not self._valid:
            raise model.module.error("Error buffer invalid")
        if model.error_semaphore_held:
            time.sleep(FAKE_READ_TIMEOUT)
            self._valid = False
            return (-1, "unrecognized error -1")
        if model.queued_error_messages:
            return model.queued_error_messages.pop(0)
        return None


class ModelCommand:
    """linuxcnc.command() with a real serial; the task takes what it is sent."""

    def __init__(self, model):
        self._model = model
        self.serial = 0
        self.sent = []

    def _send(self, name, *arguments):
        self.serial = FIRST_COMMAND_SERIAL + len(self.sent)
        self.sent.append((name, arguments))
        self._model.take_command(self.serial)

    def __getattr__(self, method_name):
        if method_name.startswith("_"):
            raise AttributeError(method_name)
        return lambda *arguments: self._send(method_name, *arguments)


@pytest.fixture
def model(mock_linuxcnc_module, mock_linuxcnc_stat):
    return LinuxCNCModel(mock_linuxcnc_module, mock_linuxcnc_stat)


@pytest.fixture
def service_module(mock_linuxcnc_module, model):
    """The service module bound to the model, with short timings."""
    with patch.dict(sys.modules, {"linuxcnc": mock_linuxcnc_module}):
        sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)
        linuxcnc_service = importlib.import_module("linuxcnc_grpc.linuxcnc_service")
        with patch.object(linuxcnc_service, "CHANNEL_REPLACEMENT_FIRST_INTERVAL", FAKE_FIRST_INTERVAL), \
                patch.object(linuxcnc_service, "CHANNEL_REPLACEMENT_MAX_INTERVAL", FAKE_MAX_INTERVAL), \
                patch.object(linuxcnc_service, "INITIAL_RECONNECT_INTERVAL", 0.01), \
                patch.object(
                    linuxcnc_service.LinuxCNCServiceServicer, "_linuxcnc_is_reachable",
                    return_value=True,
                ), \
                patch.object(linuxcnc_service.linuxcnc_instance, "semaphore_value", return_value=None), \
                patch.object(linuxcnc_service.linuxcnc_instance, "semaphore_holder", return_value=None):
            # The model's semaphores, not those of a LinuxCNC that may run on
            # this machine: unreadable unless a test says otherwise
            # (readable_semaphores, TestAStallThatCannotEnd).
            yield linuxcnc_service
    sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)


@pytest.fixture
def make_service(service_module):
    services = []

    def _make_service(**servicer_arguments):
        servicer_arguments.setdefault("error_channel_mode", "off")
        service = service_module.LinuxCNCServiceServicer(**servicer_arguments)
        services.append(service)
        return service

    yield _make_service
    for service in services:
        service.close()


class AbortCalled(Exception):
    pass


def aborting_context():
    """A context whose abort raises, as real gRPC's does."""
    context = MagicMock(spec=grpc.ServicerContext)
    context.is_active.return_value = True
    context.abort.side_effect = AbortCalled
    return context


def trailing_reason(context):
    trailing = context.set_trailing_metadata.call_args
    return dict(trailing[0][0]).get("linuxcnc-grpc-reason") if trailing else None


def get_status_or_abort(service):
    context = aborting_context()
    try:
        return service.GetStatus(linuxcnc_pb2.GetStatusRequest(), context), context
    except AbortCalled:
        return None, context


def mdi_command(text="G1 X1 F10"):
    return linuxcnc_pb2.LinuxCNCCommand(mdi=linuxcnc_pb2.MdiCommand(command=text))


def wait_for_unreadable_status(service):
    """Make the stall noticed: one GetStatus that reads while the semaphore is held."""
    status, context = get_status_or_abort(service)
    assert status is None
    assert trailing_reason(context) == "status-unreadable"


# ---------------------------------------------------------------------------
# The NML file and its private copy
# ---------------------------------------------------------------------------


@pytest.fixture
def nml_file_module(monkeypatch):
    """nml_file with a clean per-process state, and no exit hook left behind."""
    from linuxcnc_grpc import nml_file

    monkeypatch.setattr(nml_file, "_private_file", None)
    monkeypatch.setattr(nml_file, "_private_files_by_path", {})
    monkeypatch.setattr(nml_file, "_replacement_paths", {})
    monkeypatch.setattr(nml_file, "_linuxcnc_module", None)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(nml_file, "_fallback_warning_logged", False)
    exit_hooks = []
    monkeypatch.setattr(nml_file.atexit, "register", exit_hooks.append)
    yield nml_file
    for exit_hook in exit_hooks:
        exit_hook()


def changed_lines(original_text, new_text):
    original_lines = original_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    assert len(original_lines) == len(new_lines)
    return [
        (original_line, new_line)
        for original_line, new_line in zip(original_lines, new_lines)
        if original_line != new_line
    ]


class TestShortReaderTimeouts:
    def test_stock_file_gets_short_status_and_error_timeouts_only(self, nml_file_module):
        stock_text = STOCK_NML_FILE.read_text()

        new_text = nml_file_module.with_short_reader_timeouts(stock_text).text

        changes = changed_lines(stock_text, new_text)
        assert [new_line.split() for _, new_line in changes] == [
            ["P", "xemc", "emcStatus", "LOCAL", "localhost", "R", "0", "0.1", "0", "10"],
            ["P", "xemc", "emcError", "LOCAL", "localhost", "R", "0", "0.1", "0", "10"],
        ]
        # Only the timeout word changed; the columns are kept.
        for original_line, new_line in changes:
            assert original_line.replace("10.0", "0.1", 1) == new_line

    def test_command_buffer_and_other_processes_keep_their_timeouts(self, nml_file_module):
        new_text = nml_file_module.with_short_reader_timeouts(STOCK_NML_FILE.read_text()).text

        command_line = nml_file_module.process_line(new_text, "xemc", "emcCommand")
        assert command_line.words[7] == "10.0"
        task_status_line = nml_file_module.process_line(new_text, "emc", "emcStatus")
        assert task_status_line.words[7] == "1.0"

    def test_buffer_keys_of_the_copy_are_the_stock_keys(self, nml_file_module):
        new_text = nml_file_module.with_short_reader_timeouts(STOCK_NML_FILE.read_text()).text

        assert nml_file_module.buffer_keys(new_text) == {
            "emcCommand": 1001, "emcError": 1003, "emcStatus": 1002,
            "toolCmd": 1004, "toolSts": 1005,
        }

    def test_only_the_first_matching_line_is_changed(self, nml_file_module):
        """LinuxCNC uses the first P line for a process and buffer."""
        text = (
            "P xemc emcStatus LOCAL localhost R 0 10.0 0 10\n"
            "P xemc emcStatus LOCAL localhost R 0 7.0 0 11\n"
        )

        new_text = nml_file_module.with_short_reader_timeouts(text).text

        assert new_text == (
            "P xemc emcStatus LOCAL localhost R 0 0.1 0 10\n"
            "P xemc emcStatus LOCAL localhost R 0 7.0 0 11\n"
        )

    @pytest.mark.parametrize("skipped_line", [
        "# P xemc emcStatus LOCAL localhost R 0 10.0 0 10\n",
        " P xemc emcStatus LOCAL localhost R 0 10.0 0 10\n",
        "\tP xemc emcStatus LOCAL localhost R 0 10.0 0 10\n",
    ])
    def test_lines_linuxcnc_skips_are_left_alone(self, nml_file_module, skipped_line):
        text = skipped_line + "P xemc emcStatus LOCAL localhost R 0 10.0 0 10\n"

        new_text = nml_file_module.with_short_reader_timeouts(text).text

        assert new_text.splitlines(keepends=True) == [
            skipped_line, "P xemc emcStatus LOCAL localhost R 0 0.1 0 10\n"
        ]

    def test_names_are_compared_with_case(self, nml_file_module):
        text = (
            "P XEMC emcStatus LOCAL localhost R 0 10.0 0 10\n"
            "P xemc emcstatus LOCAL localhost R 0 10.0 0 10\n"
            "p xemc emcStatus LOCAL localhost R 0 10.0 0 10\n"
        )

        with pytest.raises(ValueError, match="status buffer"):
            nml_file_module.with_short_reader_timeouts(text).text

    def test_spacing_and_line_endings_are_kept(self, nml_file_module):
        text = "P\txemc\temcStatus  LOCAL localhost R 0\t\t10.0   0 10\r\nB x y\r\n"

        new_text = nml_file_module.with_short_reader_timeouts(text).text

        assert new_text == "P\txemc\temcStatus  LOCAL localhost R 0\t\t0.1   0 10\r\nB x y\r\n"

    def test_a_file_without_an_error_line_keeps_without_one(self, nml_file_module):
        text = "P xemc emcStatus LOCAL localhost R 0 10.0 0 10\n"

        assert nml_file_module.with_short_reader_timeouts(text).text == (
            "P xemc emcStatus LOCAL localhost R 0 0.1 0 10\n"
        )

    @pytest.mark.parametrize("text", [
        "",
        "P xemc emcError LOCAL localhost R 0 10.0 0 10\n",
        "P xemc emcStatus LOCAL localhost R 0\n",
    ])
    def test_no_usable_status_line_is_an_error(self, nml_file_module, text):
        with pytest.raises(ValueError):
            nml_file_module.with_short_reader_timeouts(text).text

    def test_buffer_keys_follow_linuxcncs_reader(self, nml_file_module):
        text = (
            "B emcStatus shmem localhost 20480 0 0 2 16 1002 TCP=5005 xdr\n"
            "B emcStatus SHMEM localhost 20480 0 0 2 16 9999 TCP=5005 xdr\n"
            "B emcError SHMEM localhost 8192 0 0 3 16 notakey\n"
            "B toolCmd LOCMEM localhost 1024 0 0 4 16 1004\n"
            "# B emcCommand SHMEM localhost 8192 0 0 1 16 1001\n"
        )

        assert nml_file_module.buffer_keys(text) == {"emcStatus": 1002}


BUFFER_LINES = (
    "B emcStatus SHMEM localhost 20480 0 0 2 16 1002 TCP=5005 xdr\n"
    "B emcError SHMEM localhost 8192 0 0 3 16 1003 TCP=5005 xdr queue\n"
)


def resolved_timeout(nml_file_module, text, buffer_name):
    """The timeout LinuxCNC would use for xemc and this buffer, and whether its line is xemc's own."""
    found_line, is_own_line = nml_file_module.resolved_process_line(text, "xemc", buffer_name)
    return found_line.words[7], is_own_line, found_line.words[3]


class TestFallbackProcessLines:
    """LinuxCNC falls back to "P xemc default", then "P default default" (cms_cfg.cc:365-405)."""

    @pytest.mark.parametrize("fallback_line", [
        "P xemc default LOCAL localhost RW 0 10.0 0 10\n",
        "P default default LOCAL localhost RW 0 10.0 0 10\n",
    ])
    def test_a_status_line_only_through_a_fallback_gets_an_explicit_line(
        self, nml_file_module, fallback_line
    ):
        text = BUFFER_LINES + fallback_line

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert shortened.unprotected == {}
        # The fallback line is unchanged; LinuxCNC now finds xemc's own lines.
        assert fallback_line in shortened.text
        for buffer_name in ("emcStatus", "emcError"):
            assert resolved_timeout(nml_file_module, shortened.text, buffer_name) == ("0.1", True, "LOCAL")
        added_status_line = nml_file_module.process_line(shortened.text, "xemc", "emcStatus")
        assert added_status_line.words == [
            "P", "xemc", "emcStatus", "LOCAL", "localhost", "RW", "0", "0.1", "0", "10"
        ]

    def test_an_explicit_status_line_and_the_error_channel_through_a_fallback(self, nml_file_module):
        text = BUFFER_LINES + (
            "P xemc emcStatus LOCAL localhost R 0 10.0 0 10\n"
            "P xemc default LOCAL localhost RW 0 10.0 0 10\n"
        )

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert resolved_timeout(nml_file_module, shortened.text, "emcStatus") == ("0.1", True, "LOCAL")
        assert resolved_timeout(nml_file_module, shortened.text, "emcError") == ("0.1", True, "LOCAL")

    def test_an_explicit_line_after_a_fallback_line_is_the_one_changed(self, nml_file_module):
        text = BUFFER_LINES + (
            "P xemc default LOCAL localhost RW 0 10.0 0 10\n"
            "P xemc emcStatus LOCAL localhost R 0 10.0 0 11\n"
        )

        shortened = nml_file_module.with_short_reader_timeouts(text)

        status_line = nml_file_module.process_line(shortened.text, "xemc", "emcStatus")
        assert status_line.words[7] == "0.1" and status_line.words[9] == "11"
        assert shortened.text.count("P xemc emcStatus") == 1

    @pytest.mark.parametrize("process_type", ["REMOTE", "AUTO"])
    def test_a_status_buffer_read_remotely_is_not_changed(self, nml_file_module, process_type):
        text = BUFFER_LINES + (
            f"P xemc emcStatus {process_type} localhost R 0 10.0 0 10\n"
            "P xemc emcError LOCAL localhost R 0 10.0 0 10\n"
        )

        with pytest.raises(ValueError, match="network timeout"):
            nml_file_module.with_short_reader_timeouts(text)

    def test_an_error_buffer_read_remotely_is_reported_unprotected(self, nml_file_module):
        text = BUFFER_LINES + (
            "P xemc emcStatus LOCAL localhost R 0 10.0 0 10\n"
            "P xemc emcError REMOTE localhost R 0 10.0 0 10\n"
        )

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert resolved_timeout(nml_file_module, shortened.text, "emcStatus") == ("0.1", True, "LOCAL")
        assert resolved_timeout(nml_file_module, shortened.text, "emcError") == ("10.0", True, "REMOTE")
        assert "network timeout" in shortened.unprotected["emcError"]

    def test_the_unprotected_buffer_is_logged(self, nml_file_module, tmp_path, caplog):
        nml_path = tmp_path / "remote-errors.nml"
        nml_path.write_text(BUFFER_LINES + (
            "P xemc emcStatus LOCAL localhost R 0 10.0 0 10\n"
            "P xemc emcError REMOTE localhost R 0 10.0 0 10\n"
        ))

        with caplog.at_level(logging.WARNING, logger="linuxcnc_grpc.nml_file"):
            private_path = nml_file_module.use_private_nml_file(SimpleNamespace(nmlfile=str(nml_path)))

        assert private_path is not None
        assert any("emcError buffer keeps LinuxCNC's own read timeout" in record.getMessage()
                   for record in caplog.records)


def padded_line(line_start: str, line_length: int) -> str:
    """``line_start``, a padding word and a line feed, ``line_length`` characters in all."""
    padding_length = line_length - len(line_start) - len(" \n")
    assert padding_length > 0
    return f"{line_start} {'p' * padding_length}\n"


class TestLinesLinuxCNCWouldReadInPieces:
    """
    LinuxCNC reads its NML file with fgets(line, 255, fp) (cms_cfg.cc,
    LINELEN 255), so one read returns at most 254 bytes, line ending
    included. A longer line is read in pieces of 254 bytes, each a line of
    its own, so a changed or added line must fit in 254 bytes. The timeout
    "1" becomes "0.1", two characters longer. These lines are ASCII, one
    byte a character; TestLineLengthsAreCountedInBytes has multibyte ones.
    """

    ERROR_LINE = "P xemc emcError LOCAL localhost R 0 10.0 0 10\n"
    STATUS_LINE = "P xemc emcStatus LOCAL localhost R 0 10.0 0 10\n"

    def test_read_pieces_splits_a_long_line_into_pieces_of_254_bytes(self, nml_file_module):
        long_line = padded_line("P xemc emcStatus LOCAL localhost R 0 1 0 10", 600)

        pieces = nml_file_module.read_pieces(long_line)

        assert [len(piece) for piece in pieces] == [254, 254, 92]
        assert "".join(pieces) == long_line
        assert nml_file_module.read_pieces(self.STATUS_LINE) == [self.STATUS_LINE]

    def test_a_piece_boundary_inside_a_multibyte_character_round_trips(self, nml_file_module):
        """Byte 254 is the first of the two bytes of an "é": the pieces split it."""
        long_line = "# " + "c" * 251 + "é" * 10 + "\n"

        pieces = nml_file_module.read_pieces(long_line)

        piece_bytes = [piece.encode("utf-8", "surrogateescape") for piece in pieces]
        assert [len(one_piece) for one_piece in piece_bytes] == [254, 20]
        assert piece_bytes[0].endswith(b"\xc3")
        assert b"".join(piece_bytes) == long_line.encode("utf-8")

    @pytest.mark.parametrize("line_length, read_whole", [(254, True), (255, False)])
    def test_config_lines_marks_the_pieces_of_a_long_line(
        self, nml_file_module, line_length, read_whole
    ):
        status_line = padded_line("P xemc emcStatus LOCAL localhost R 0 1 0 10", line_length)

        found_line = nml_file_module.process_line(status_line, "xemc", "emcStatus")

        assert found_line.whole_line is read_whole
        assert found_line.position == 0
        assert len(found_line.text) == min(line_length, 254)

    def test_a_p_line_in_the_second_piece_of_a_long_comment_is_a_line(self, nml_file_module):
        """
        The comment's first 254 bytes are one read; the rest, starting with
        "P", is the next, and LinuxCNC uses it as a P line.
        """
        comment_start = "# " + "c" * 252
        assert len(comment_start) == 254
        text = BUFFER_LINES + comment_start + self.STATUS_LINE

        found_line = nml_file_module.process_line(text, "xemc", "emcStatus")

        assert found_line.text == self.STATUS_LINE
        assert found_line.whole_line is False
        with pytest.raises(ValueError, match="in pieces"):
            nml_file_module.with_short_reader_timeouts(text)

    def test_a_long_own_status_line_is_read_in_pieces_not_skipped(self, nml_file_module):
        """
        Its first piece is still xemc's first emcStatus line, so LinuxCNC
        uses it and not the shorter line after it; it is never rewritten.
        """
        long_status_line = "P xemc emcStatus LOCAL localhost R 0 10.0 0 10" + " " * 260 + "\n"
        text = BUFFER_LINES + long_status_line + self.STATUS_LINE + self.ERROR_LINE

        with pytest.raises(ValueError, match="reads it in pieces"):
            nml_file_module.with_short_reader_timeouts(text)

    def test_a_long_own_status_line_is_not_protected_through_the_fallback(self, nml_file_module):
        """
        Skipping the long line would make LinuxCNC fall back to ``P xemc
        default`` and the copy add an own line for it. LinuxCNC does not
        skip it: it reads its first piece as xemc's emcStatus line, ahead of
        any added line, so the status buffer cannot be protected.
        """
        long_status_line = padded_line("P xemc emcStatus LOCAL localhost R 0 7 0 10", 300)
        text = (
            BUFFER_LINES + long_status_line
            + "P xemc default LOCAL localhost RW 0 10.0 0 10\n"
        )
        found_line, is_own_line = nml_file_module.resolved_process_line(text, "xemc", "emcStatus")
        assert is_own_line and found_line.whole_line is False

        with pytest.raises(ValueError, match="reads it in pieces"):
            nml_file_module.with_short_reader_timeouts(text)

    def test_a_long_own_error_line_is_reported_unprotected(self, nml_file_module):
        long_error_line = padded_line("P xemc emcError LOCAL localhost R 0 1 0 10", 300)
        text = BUFFER_LINES + self.STATUS_LINE + long_error_line

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert "reads it in pieces" in shortened.unprotected["emcError"]
        assert long_error_line in shortened.text
        assert resolved_timeout(nml_file_module, shortened.text, "emcStatus") == ("0.1", True, "LOCAL")

    def test_a_piece_ending_in_a_backslash_means_no_copy(self, nml_file_module):
        """
        LinuxCNC joins a read that ends in a backslash with the next one;
        what it makes of a long line's pieces then is not modelled.
        """
        comment_start = "# " + "c" * 251 + "\\"
        assert len(comment_start) == 254
        text = BUFFER_LINES + comment_start + " more\n" + self.STATUS_LINE

        assert nml_file_module.has_a_piece_linuxcnc_joins(text)
        with pytest.raises(ValueError, match="backslash"):
            nml_file_module.with_short_reader_timeouts(text)

    def test_a_backslash_in_the_last_piece_is_not_joined(self, nml_file_module):
        """fgets keeps the line feed, so the last piece does not end in the backslash."""
        long_comment = "# " + "c" * 300 + "\\\n"
        text = BUFFER_LINES + long_comment + self.STATUS_LINE + self.ERROR_LINE

        assert not nml_file_module.has_a_piece_linuxcnc_joins(text)
        assert nml_file_module.with_short_reader_timeouts(text).unprotected == {}

    def test_an_own_line_of_254_bytes_after_the_change_is_changed_in_place(
        self, nml_file_module
    ):
        status_line = padded_line("P xemc emcStatus LOCAL localhost R 0 1 0 10", 252)
        text = BUFFER_LINES + status_line + self.ERROR_LINE

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert shortened.unprotected == {}
        changed_line = nml_file_module.process_line(shortened.text, "xemc", "emcStatus")
        assert len(changed_line.text) == 254
        assert changed_line.whole_line
        assert changed_line.text == status_line.replace(" 1 0 10 ", " 0.1 0 10 ")

    def test_an_own_line_that_would_be_too_long_loses_its_extra_white_space(
        self, nml_file_module
    ):
        status_line = padded_line("P  xemc  emcStatus LOCAL localhost R 0 1 0 10", 254)
        text = BUFFER_LINES + status_line + self.ERROR_LINE

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert shortened.unprotected == {}
        changed_line = nml_file_module.process_line(shortened.text, "xemc", "emcStatus")
        assert len(changed_line.text) == 254
        original_words = nml_file_module._WORD_PATTERN.findall(status_line)
        assert changed_line.words == original_words[:7] + ["0.1"] + original_words[8:]

    def test_an_own_line_of_255_bytes_after_the_change_means_no_copy(self, nml_file_module):
        status_line = padded_line("P xemc emcStatus LOCAL localhost R 0 1 0 10", 253)
        text = BUFFER_LINES + status_line + self.ERROR_LINE

        with pytest.raises(ValueError, match="longer than the 254 bytes LinuxCNC reads at once"):
            nml_file_module.with_short_reader_timeouts(text)

    def test_an_error_line_that_cannot_be_made_to_fit_is_reported_unprotected(
        self, nml_file_module
    ):
        error_line = padded_line("P xemc emcError LOCAL localhost R 0 1 0 10", 253)
        text = BUFFER_LINES + self.STATUS_LINE + error_line

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert "longer than the 254 bytes" in shortened.unprotected["emcError"]
        # Unchanged, so LinuxCNC still reads it and uses it, with its own timeout.
        assert error_line in shortened.text
        assert resolved_timeout(nml_file_module, shortened.text, "emcError") == ("1", True, "LOCAL")
        assert resolved_timeout(nml_file_module, shortened.text, "emcStatus") == ("0.1", True, "LOCAL")

    @pytest.mark.parametrize("added_line_length, fits", [(254, True), (255, False)])
    def test_a_line_added_for_a_fallback_must_fit(
        self, nml_file_module, added_line_length, fits
    ):
        # "P xemc default ... 1 ..." gives "P xemc emcError ... 0.1 ...",
        # three characters longer.
        fallback_line = padded_line(
            "P xemc default LOCAL localhost RW 0 1 0 10", added_line_length - 3
        )
        text = BUFFER_LINES + self.STATUS_LINE + fallback_line

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert fallback_line in shortened.text
        if fits:
            assert shortened.unprotected == {}
            added_line = nml_file_module.process_line(shortened.text, "xemc", "emcError")
            assert len(added_line.text) == 254
            assert resolved_timeout(nml_file_module, shortened.text, "emcError") == ("0.1", True, "LOCAL")
        else:
            assert "longer than the 254 bytes" in shortened.unprotected["emcError"]
            assert "emcError" not in shortened.text.replace("B emcError", "")
            assert resolved_timeout(nml_file_module, shortened.text, "emcError") == ("1", False, "LOCAL")

    def test_a_last_line_without_a_line_ending_is_not_made_longer(self, nml_file_module):
        """Lines are added before it, not after a line feed that would make it 255."""
        last_status_line = padded_line(
            "P xemc emcStatus LOCAL localhost R 0 1 0 10", 253
        ).rstrip("\n")
        text = (
            BUFFER_LINES + "P xemc default LOCAL localhost RW 0 10.0 0 10\n" + last_status_line
        )
        assert len(last_status_line.replace(" 1 0 10 ", " 0.1 0 10 ")) == 254

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert shortened.unprotected == {}
        assert not shortened.text.endswith("\n")
        assert all(
            len(line_text) <= 254 for line_text in shortened.text.splitlines(keepends=True)
        )
        for buffer_name in ("emcStatus", "emcError"):
            assert resolved_timeout(nml_file_module, shortened.text, buffer_name) == ("0.1", True, "LOCAL")

    def test_a_status_line_added_for_a_fallback_that_would_not_fit_means_no_copy(
        self, nml_file_module
    ):
        # "P default default ... 1 ..." gives "P xemc emcStatus ... 0.1 ...",
        # one character longer (the error line made from it fits).
        fallback_line = padded_line("P default default LOCAL localhost RW 0 1 0 10", 254)
        text = BUFFER_LINES + fallback_line

        with pytest.raises(ValueError, match="longer than the 254 bytes"):
            nml_file_module.with_short_reader_timeouts(text)

    def test_a_too_long_error_line_is_logged(self, nml_file_module, tmp_path, caplog):
        nml_path = tmp_path / "long-error-line.nml"
        nml_path.write_text(
            BUFFER_LINES + self.STATUS_LINE
            + padded_line("P xemc emcError LOCAL localhost R 0 1 0 10", 253)
        )

        with caplog.at_level(logging.WARNING, logger="linuxcnc_grpc.nml_file"):
            private_path = nml_file_module.use_private_nml_file(SimpleNamespace(nmlfile=str(nml_path)))

        assert private_path is not None
        assert any(
            "emcError buffer keeps LinuxCNC's own read timeout" in record.getMessage()
            and "longer than" in record.getMessage()
            for record in caplog.records
        )


def padded_multibyte_line(line_start: str, line_length_in_bytes: int) -> str:
    """
    ``line_start``, a padding word of "é" (two bytes each in UTF-8, one
    character; led by one "p" for an odd count) and a line feed,
    ``line_length_in_bytes`` bytes in all.
    """
    padding_bytes = line_length_in_bytes - len(line_start.encode()) - len(" \n")
    assert padding_bytes > 1
    padding_word = "p" * (padding_bytes % 2) + "é" * (padding_bytes // 2)
    return f"{line_start} {padding_word}\n"


class TestLineLengthsAreCountedInBytes:
    """
    LinuxCNC's limits are byte counts (fgets reads at most 254 bytes at
    once, and cms_cfg.cc measures a line with strlen), so a line is
    measured in the bytes of the file, not in characters: "é" counts two. The copy is written UTF-8
    (surrogateescape), as the source is read.
    """

    ERROR_LINE = TestLinesLinuxCNCWouldReadInPieces.ERROR_LINE
    STATUS_LINE = TestLinesLinuxCNCWouldReadInPieces.STATUS_LINE

    def test_the_padding_counts_twice_in_bytes(self):
        line = padded_multibyte_line("P xemc emcStatus LOCAL localhost R 0 1 0 10", 254)
        assert len(line.encode("utf-8")) == 254
        assert len(line) < 160

    @pytest.mark.parametrize("line_length_in_bytes, fits", [(253, False), (252, True)])
    def test_a_multibyte_status_line_at_the_boundary(
        self, nml_file_module, line_length_in_bytes, fits
    ):
        """
        253 bytes (far fewer characters) plus the two the new timeout adds is
        255: LinuxCNC would read the changed line in pieces, so no copy is
        made. 252 bytes becomes 254 and is changed in place.
        """
        status_line = padded_multibyte_line(
            "P xemc emcStatus LOCAL localhost R 0 1 0 10", line_length_in_bytes
        )
        text = BUFFER_LINES + status_line + self.ERROR_LINE

        if not fits:
            with pytest.raises(ValueError, match="longer than the 254 bytes"):
                nml_file_module.with_short_reader_timeouts(text)
            return
        shortened = nml_file_module.with_short_reader_timeouts(text)
        assert shortened.unprotected == {}
        changed_line = nml_file_module.process_line(shortened.text, "xemc", "emcStatus")
        assert nml_file_module.encoded_length(changed_line.text) == line_length_in_bytes + 2
        assert changed_line.text == status_line.replace(" 1 0 10 ", " 0.1 0 10 ")

    def test_a_multibyte_error_line_that_would_not_fit_is_left_unprotected(
        self, nml_file_module
    ):
        error_line = padded_multibyte_line("P xemc emcError LOCAL localhost R 0 1 0 10", 253)
        text = BUFFER_LINES + self.STATUS_LINE + error_line

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert "longer than the 254 bytes" in shortened.unprotected["emcError"]
        assert error_line in shortened.text
        assert resolved_timeout(nml_file_module, shortened.text, "emcError") == ("1", True, "LOCAL")

    @pytest.mark.parametrize("added_line_length_in_bytes, fits", [(254, True), (255, False)])
    def test_a_line_added_for_a_multibyte_fallback_must_fit(
        self, nml_file_module, added_line_length_in_bytes, fits
    ):
        # The added line is three bytes longer than the fallback line.
        fallback_line = padded_multibyte_line(
            "P xemc default LOCAL localhost RW 0 1 0 10", added_line_length_in_bytes - 3
        )
        text = BUFFER_LINES + self.STATUS_LINE + fallback_line

        shortened = nml_file_module.with_short_reader_timeouts(text)

        if fits:
            assert shortened.unprotected == {}
            added_line = nml_file_module.process_line(shortened.text, "xemc", "emcError")
            assert nml_file_module.encoded_length(added_line.text) == added_line_length_in_bytes
        else:
            assert "longer than the 254 bytes" in shortened.unprotected["emcError"]
            assert resolved_timeout(nml_file_module, shortened.text, "emcError") == (
                "1", False, "LOCAL"
            )

    def test_a_source_line_over_254_bytes_is_read_in_pieces_not_skipped(
        self, nml_file_module
    ):
        """
        The read-back sees what LinuxCNC sees: an own line of 255 bytes (but
        far fewer characters) is read in pieces, and its first piece is
        still xemc's emcStatus line, so ``P xemc default`` is not used and an
        added line would change nothing. No copy is made.
        """
        long_status_line = padded_multibyte_line(
            "P xemc emcStatus LOCAL localhost R 0 7 0 10", 255
        )
        assert len(long_status_line) <= 254
        text = (
            BUFFER_LINES + long_status_line
            + "P xemc default LOCAL localhost RW 0 10.0 0 10\n"
        )
        found_line = nml_file_module.process_line(text, "xemc", "emcStatus")
        assert found_line.whole_line is False
        assert found_line.words[7] == "7"

        with pytest.raises(ValueError, match="reads it in pieces"):
            nml_file_module.with_short_reader_timeouts(text)

    def test_the_copy_on_disk_keeps_every_line_within_254_bytes(
        self, nml_file_module, tmp_path
    ):
        nml_path = tmp_path / "multibyte.nml"
        nml_path.write_text(
            BUFFER_LINES
            + padded_multibyte_line("P xemc emcStatus LOCAL localhost R 0 1 0 10", 252)
            + padded_multibyte_line("P xemc default LOCAL localhost RW 0 1 0 10", 250),
            encoding="utf-8",
        )

        private_path = nml_file_module.use_private_nml_file(SimpleNamespace(nmlfile=str(nml_path)))

        copy_bytes = Path(private_path).read_bytes()
        assert copy_bytes.decode("utf-8").count("é") > 0
        assert all(len(line) <= 254 for line in copy_bytes.splitlines(keepends=True))


# Characters str.splitlines breaks a line at and LinuxCNC's fgets does not:
# a carriage return, vertical tab, form feed, the file, group and record
# separators, U+0085 (NEL), U+2028 and U+2029 (two and three bytes in UTF-8).
NOT_LINE_BREAKS_FOR_LINUXCNC = [
    "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029",
]


class TestLinesEndAtLineFeedsOnly:
    """
    LinuxCNC reads its NML file with fgets (cms_cfg.cc), which ends a line
    at a line feed only and keeps a carriage return in the line. The
    module must count, rewrite and length-check the same lines, or it can
    change a line LinuxCNC never uses and report the buffer protected.
    """

    STATUS_LINE = TestLinesLinuxCNCWouldReadInPieces.STATUS_LINE
    ERROR_LINE = TestLinesLinuxCNCWouldReadInPieces.ERROR_LINE
    DEFAULT_LINE = "P xemc default LOCAL localhost RW 0 10.0 0 10\n"

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "a\n",
            "a",
            "a\r\nb\r\n",
            "a\rb\x0cc\x85d\u2028e\n\nf",
            "a\udc85b\r",
        ],
    )
    def test_file_lines_split_at_line_feeds_only_and_give_the_text_back(
        self, nml_file_module, text
    ):
        lines = nml_file_module.file_lines(text)

        assert "".join(lines) == text
        assert len(lines) == text.count("\n") + (0 if text.endswith("\n") or not text else 1)
        assert all("\n" not in line[:-1] for line in lines)

    @pytest.mark.parametrize("separator", NOT_LINE_BREAKS_FOR_LINUXCNC)
    def test_a_p_line_after_such_a_character_in_a_comment_is_part_of_the_comment(
        self, nml_file_module, separator
    ):
        """LinuxCNC sees one comment line; there is no xemc emcStatus line."""
        text = BUFFER_LINES + f"# note{separator}" + self.STATUS_LINE

        assert list(nml_file_module.config_lines(text))[2:] == []
        assert nml_file_module.process_line(text, "xemc", "emcStatus") is None

    @pytest.mark.parametrize("separator", NOT_LINE_BREAKS_FOR_LINUXCNC)
    def test_the_copy_protects_the_line_linuxcnc_uses_not_one_hidden_in_a_comment(
        self, nml_file_module, separator
    ):
        """
        Split at the character, the hidden line would be changed in place and
        the read-back would agree, while LinuxCNC kept reading ``P xemc
        default`` with 10 s. Read as LinuxCNC reads it, the comment is left
        alone and xemc gets its own lines for both buffers.
        """
        hidden_comment_line = f"# note{separator}" + self.STATUS_LINE
        text = BUFFER_LINES + hidden_comment_line + self.DEFAULT_LINE

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert shortened.unprotected == {}
        assert hidden_comment_line in shortened.text
        for buffer_name in ("emcStatus", "emcError"):
            assert resolved_timeout(nml_file_module, shortened.text, buffer_name) == (
                "0.1", True, "LOCAL"
            )
        # The source's four lines, the comment for the added ones, two added.
        assert len(nml_file_module.file_lines(shortened.text)) == 4 + 3

    @pytest.mark.parametrize("separator", NOT_LINE_BREAKS_FOR_LINUXCNC)
    @pytest.mark.parametrize("line_length_in_bytes, fits", [(253, False), (252, True)])
    def test_the_length_check_measures_the_whole_line(
        self, nml_file_module, separator, line_length_in_bytes, fits
    ):
        """
        The character sits in the middle of the line, so each half alone
        would fit easily; LinuxCNC measures the whole line (bytes up to the
        line feed), and 253 bytes plus the two the new timeout adds is more
        than the 254 it reads at once. The line keeps the character either way.
        """
        line_start = "P xemc emcStatus LOCAL localhost R 0 1 0 10 "
        padding_length = line_length_in_bytes - nml_file_module.encoded_length(
            line_start + separator + "\n"
        )
        status_line = line_start + "p" * (padding_length // 2) + separator + (
            "q" * (padding_length - padding_length // 2)
        ) + "\n"
        assert nml_file_module.encoded_length(status_line) == line_length_in_bytes
        text = BUFFER_LINES + status_line + self.ERROR_LINE

        if not fits:
            with pytest.raises(ValueError, match="longer than the 254 bytes"):
                nml_file_module.with_short_reader_timeouts(text)
            return
        shortened = nml_file_module.with_short_reader_timeouts(text)
        assert shortened.unprotected == {}
        changed_line = nml_file_module.process_line(shortened.text, "xemc", "emcStatus")
        assert changed_line.text == status_line.replace(" 1 0 10 ", " 0.1 0 10 ")
        assert nml_file_module.encoded_length(changed_line.text) == 254

    def test_added_lines_go_before_a_last_line_that_ends_in_a_lone_carriage_return(
        self, nml_file_module
    ):
        """fgets reads "B x y z\\r" as the last line; anything after it would join it."""
        text = BUFFER_LINES + self.DEFAULT_LINE + "B x y z\r"

        shortened = nml_file_module.with_short_reader_timeouts(text)

        assert shortened.text.endswith("\nB x y z\r")
        assert resolved_timeout(nml_file_module, shortened.text, "emcStatus") == (
            "0.1", True, "LOCAL"
        )

    def test_a_crlf_file_with_such_characters_round_trips_byte_for_byte(
        self, nml_file_module, tmp_path
    ):
        """
        On disk, in UTF-8 with surrogateescape as the module reads and writes:
        only the two timeout words change. No line ending is translated, a
        byte that is not UTF-8 (0x85 alone) survives, and the file keeps
        having no line ending at its end.
        """
        source_bytes = (
            b"B emcStatus SHMEM localhost 20480 0 0 2 16 1002 TCP=5005 xdr\r\n"
            b"B emcError SHMEM localhost 8192 0 0 3 16 1003 TCP=5005 xdr queue\r\n"
            b"# lone\rcarriage return, \x0bvt \x0cff \xc2\x85nel \xe2\x80\xa8ls "
            b"\x85raw\r\n"
            b"P xemc emcStatus LOCAL localhost R 0 10.0 0 10\r\n"
            b"P xemc emcError LOCAL localhost R 0 10.0 0 10\r\n"
            b"P emcsvr emcStatus LOCAL localhost W 0 10.0 0 10\r\n"
            b"P emcsvr emcError LOCAL localhost W 0 10.0 0 10"
        )
        nml_path = tmp_path / "crlf.nml"
        nml_path.write_bytes(source_bytes)

        private_path = nml_file_module.use_private_nml_file(SimpleNamespace(nmlfile=str(nml_path)))

        copy_bytes = Path(private_path).read_bytes()
        assert copy_bytes == source_bytes.replace(
            b"P xemc emcStatus LOCAL localhost R 0 10.0 0 10\r\n",
            b"P xemc emcStatus LOCAL localhost R 0 0.1 0 10\r\n",
        ).replace(
            b"P xemc emcError LOCAL localhost R 0 10.0 0 10\r\n",
            b"P xemc emcError LOCAL localhost R 0 0.1 0 10\r\n",
        )


class TestIniFileFromLinuxCNCsEnvironment:
    """LinuxCNC's launcher exports INI_FILE_NAME to the programs it starts."""

    def test_the_nml_file_the_ini_names_is_copied(self, nml_file_module, tmp_path, monkeypatch, caplog):
        custom_nml = tmp_path / "custom.nml"
        custom_nml.write_text(STOCK_NML_FILE.read_text().replace("1002", "2002"))
        ini_file = tmp_path / "machine.ini"
        ini_file.write_text("[EMC]\nNML_FILE = custom.nml\n")
        monkeypatch.setenv("INI_FILE_NAME", str(ini_file))
        linuxcnc_module = SimpleNamespace(nmlfile=str(STOCK_NML_FILE))

        with caplog.at_level(logging.INFO, logger="linuxcnc_grpc.nml_file"):
            private_path = nml_file_module.use_private_nml_file(linuxcnc_module)

        assert nml_file_module.buffer_keys(Path(private_path).read_text())["emcStatus"] == 2002
        assert nml_file_module.source_nml_file_path(linuxcnc_module) == str(custom_nml)
        assert any("INI_FILE_NAME" in record.getMessage() for record in caplog.records)

    def test_without_the_variable_the_modules_file_is_copied(self, nml_file_module, monkeypatch):
        monkeypatch.delenv("INI_FILE_NAME", raising=False)
        linuxcnc_module = SimpleNamespace(nmlfile=str(STOCK_NML_FILE))

        nml_file_module.use_private_nml_file(linuxcnc_module)

        assert nml_file_module.source_nml_file_path(linuxcnc_module) == str(STOCK_NML_FILE)

    @pytest.mark.parametrize("ini_content", [None, "[EMC]\nNML_FILE = missing.nml\n", "[EMC]\n"])
    def test_an_ini_that_does_not_name_an_existing_file_falls_back(
        self, nml_file_module, tmp_path, monkeypatch, ini_content
    ):
        ini_file = tmp_path / "machine.ini"
        if ini_content is not None:
            ini_file.write_text(ini_content)
        monkeypatch.setenv("INI_FILE_NAME", str(ini_file))
        linuxcnc_module = SimpleNamespace(nmlfile=str(STOCK_NML_FILE))

        nml_file_module.use_private_nml_file(linuxcnc_module)

        assert nml_file_module.source_nml_file_path(linuxcnc_module) == str(STOCK_NML_FILE)


class TestPrivateCopy:
    def test_copy_is_made_and_the_module_points_at_it(self, nml_file_module):
        linuxcnc_module = SimpleNamespace(nmlfile=str(STOCK_NML_FILE))

        private_path = nml_file_module.use_private_nml_file(linuxcnc_module)

        assert private_path is not None and private_path != str(STOCK_NML_FILE)
        assert linuxcnc_module.nmlfile == private_path
        assert Path(private_path).read_text() == nml_file_module.with_short_reader_timeouts(
            STOCK_NML_FILE.read_text()
        ).text
        # A directory of its own, readable only by this user.
        assert os.stat(os.path.dirname(private_path)).st_mode & 0o077 == 0
        assert nml_file_module.private_nml_file_path() == private_path
        assert nml_file_module.source_nml_file_path(linuxcnc_module) == str(STOCK_NML_FILE)

    def test_a_second_call_reuses_the_copy(self, nml_file_module):
        linuxcnc_module = SimpleNamespace(nmlfile=str(STOCK_NML_FILE))
        first_path = nml_file_module.use_private_nml_file(linuxcnc_module)

        second_path = nml_file_module.use_private_nml_file(linuxcnc_module)

        assert second_path == first_path
        assert nml_file_module.source_nml_file_path(linuxcnc_module) == str(STOCK_NML_FILE)

    @staticmethod
    def assert_fresh_private_copy(nml_file_module, old_path, new_path, expected_text):
        assert new_path != old_path
        assert os.path.dirname(new_path) != os.path.dirname(old_path)
        assert Path(new_path).read_text() == expected_text
        assert os.stat(os.path.dirname(new_path)).st_mode & 0o777 == 0o700
        assert os.stat(new_path).st_mode & 0o777 == 0o600

    @pytest.mark.parametrize("what_happened", [
        "file removed", "directory removed", "recreated open to everyone",
        "foreign file in a recreated directory", "file mode widened", "file replaced by a link",
        "directory replaced by a link",
    ])
    def test_a_copy_that_is_not_safe_any_more_is_never_reused(
        self, nml_file_module, tmp_path, what_happened
    ):
        """A fresh private directory and copy, never the old name (it may be someone else's)."""
        linuxcnc_module = SimpleNamespace(nmlfile=str(STOCK_NML_FILE))
        private_path = nml_file_module.use_private_nml_file(linuxcnc_module)
        private_directory = os.path.dirname(private_path)
        expected_text = Path(private_path).read_text()
        foreign_text = "B emcStatus SHMEM localhost 20480 0 0 2 16 4242 TCP=5005 xdr\n"
        if what_happened == "file removed":
            os.unlink(private_path)
        elif what_happened == "directory removed":
            shutil.rmtree(private_directory)
        elif what_happened == "recreated open to everyone":
            shutil.rmtree(private_directory)
            os.makedirs(private_directory)
            os.chmod(private_directory, 0o777)
            Path(private_path).write_text(expected_text)
        elif what_happened == "foreign file in a recreated directory":
            shutil.rmtree(private_directory)
            os.makedirs(private_directory, mode=0o700)
            Path(private_path).write_text(foreign_text)
            os.chmod(private_path, 0o644)
        elif what_happened == "file mode widened":
            os.chmod(private_path, 0o666)
        elif what_happened == "file replaced by a link":
            foreign_file = tmp_path / "foreign.nml"
            foreign_file.write_text(foreign_text)
            os.unlink(private_path)
            os.symlink(foreign_file, private_path)
        else:
            elsewhere = tmp_path / "elsewhere"
            elsewhere.mkdir(mode=0o700)
            (elsewhere / "linuxcnc.nml").write_text(foreign_text)
            os.chmod(elsewhere / "linuxcnc.nml", 0o600)
            shutil.rmtree(private_directory)
            os.symlink(elsewhere, private_directory)

        new_path = nml_file_module.ensure_present(private_path)

        self.assert_fresh_private_copy(nml_file_module, private_path, new_path, expected_text)
        # The module and later children are pointed at the fresh copy.
        assert linuxcnc_module.nmlfile == new_path
        assert nml_file_module.ensure_present(private_path) == new_path
        assert nml_file_module.private_nml_file_path() == new_path
        if os.path.islink(private_directory):
            os.unlink(private_directory)

    def test_an_intact_copy_is_kept(self, nml_file_module):
        linuxcnc_module = SimpleNamespace(nmlfile=str(STOCK_NML_FILE))
        private_path = nml_file_module.use_private_nml_file(linuxcnc_module)

        assert nml_file_module.ensure_present(private_path) == private_path
        assert os.stat(private_path).st_mode & 0o777 == 0o600

    def test_the_copy_goes_to_the_users_runtime_directory(self, nml_file_module, tmp_path, monkeypatch):
        runtime_directory = tmp_path / "runtime"
        runtime_directory.mkdir(mode=0o700)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_directory))

        private_path = nml_file_module.use_private_nml_file(SimpleNamespace(nmlfile=str(STOCK_NML_FILE)))

        assert os.path.dirname(os.path.dirname(private_path)) == str(runtime_directory)

    def test_a_runtime_directory_open_to_others_is_not_used(
        self, nml_file_module, tmp_path, monkeypatch
    ):
        runtime_directory = tmp_path / "runtime"
        runtime_directory.mkdir()
        os.chmod(runtime_directory, 0o755)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_directory))

        private_path = nml_file_module.use_private_nml_file(SimpleNamespace(nmlfile=str(STOCK_NML_FILE)))

        assert not private_path.startswith(str(runtime_directory))

    def test_ensure_present_leaves_other_files_alone(self, nml_file_module, tmp_path):
        other_path = tmp_path / "not-ours.nml"

        nml_file_module.ensure_present(str(other_path))
        nml_file_module.ensure_present(None)

        assert not other_path.exists()

    def test_copies_are_removed_at_exit(self, nml_file_module):
        linuxcnc_module = SimpleNamespace(nmlfile=str(STOCK_NML_FILE))
        private_path = nml_file_module.use_private_nml_file(linuxcnc_module)

        nml_file_module._remove_private_files()

        assert not os.path.exists(os.path.dirname(private_path))

    @pytest.mark.parametrize("configured_file", ["missing", "no-status-line", "not-a-string"])
    def test_falls_back_to_linuxcncs_file_with_one_warning(
        self, nml_file_module, tmp_path, caplog, configured_file
    ):
        if configured_file == "missing":
            nml_file_setting = str(tmp_path / "missing.nml")
        elif configured_file == "no-status-line":
            (tmp_path / "odd.nml").write_text("B emcStatus SHMEM localhost 1 0 0 2 16 1002\n")
            nml_file_setting = str(tmp_path / "odd.nml")
        else:
            nml_file_setting = MagicMock()
        linuxcnc_module = SimpleNamespace(nmlfile=nml_file_setting)

        with caplog.at_level(logging.WARNING, logger="linuxcnc_grpc.nml_file"):
            first_result = nml_file_module.use_private_nml_file(linuxcnc_module)
            second_result = nml_file_module.use_private_nml_file(linuxcnc_module)

        assert first_result is None and second_result is None
        assert linuxcnc_module.nmlfile is nml_file_setting
        warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "10 s in LinuxCNC's stock file" in warnings[0].getMessage()

    def test_falls_back_when_the_copy_cannot_be_written(self, nml_file_module, monkeypatch):
        def no_temporary_directory(*arguments, **keyword_arguments):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(nml_file_module.tempfile, "mkdtemp", no_temporary_directory)
        linuxcnc_module = SimpleNamespace(nmlfile=str(STOCK_NML_FILE))

        assert nml_file_module.use_private_nml_file(linuxcnc_module) is None
        assert linuxcnc_module.nmlfile == str(STOCK_NML_FILE)

    def test_the_servicer_makes_the_copy_before_its_first_channel(
        self, nml_file_module, make_service, mock_linuxcnc_module, model
    ):
        mock_linuxcnc_module.nmlfile = str(STOCK_NML_FILE)
        nml_files_at_creation = []
        original_side_effect = mock_linuxcnc_module.stat.side_effect

        def stat_recording_the_nml_file():
            nml_files_at_creation.append(mock_linuxcnc_module.nmlfile)
            return original_side_effect()

        mock_linuxcnc_module.stat.side_effect = stat_recording_the_nml_file

        make_service()

        assert nml_files_at_creation
        assert all(
            nml_file_path == nml_file_module.private_nml_file_path()
            for nml_file_path in nml_files_at_creation
        )
        assert nml_file_module.private_nml_file_path() != str(STOCK_NML_FILE)


class TestStatusReadTimeoutSetting:
    def test_a_configured_timeout_is_written_into_the_copy(
        self, nml_file_module, make_service, mock_linuxcnc_module, model
    ):
        mock_linuxcnc_module.nmlfile = str(STOCK_NML_FILE)

        make_service(status_read_timeout=0.25)

        copy_text = Path(nml_file_module.private_nml_file_path()).read_text()
        assert nml_file_module.process_line(copy_text, "xemc", "emcStatus").words[7] == "0.25"
        assert nml_file_module.process_line(copy_text, "xemc", "emcError").words[7] == "0.25"

    def test_off_leaves_linuxcncs_own_file_alone(
        self, nml_file_module, make_service, mock_linuxcnc_module, model, caplog
    ):
        mock_linuxcnc_module.nmlfile = str(STOCK_NML_FILE)

        with caplog.at_level(logging.WARNING):
            service = make_service(status_read_timeout=None)

        assert mock_linuxcnc_module.nmlfile == str(STOCK_NML_FILE)
        assert service._nml_file_path is None
        assert nml_file_module.private_nml_file_path() is None
        assert any("stalls the whole server" in record.getMessage() for record in caplog.records)

    @pytest.mark.parametrize("timeout", [0.001, 3601.0, 0.0])
    def test_a_timeout_outside_the_range_is_refused_before_anything_starts(
        self, nml_file_module, service_module, mock_linuxcnc_module, model, timeout
    ):
        mock_linuxcnc_module.nmlfile = str(STOCK_NML_FILE)

        with pytest.raises(ValueError, match="from 0.01 to 3600 seconds"):
            service_module.LinuxCNCServiceServicer(status_read_timeout=timeout)

        assert model.stats_created == []
        assert nml_file_module.private_nml_file_path() is None

    def test_two_timeouts_in_one_process_get_their_own_copies(self, nml_file_module):
        linuxcnc_module = SimpleNamespace(nmlfile=str(STOCK_NML_FILE))
        first_path = nml_file_module.use_private_nml_file(linuxcnc_module, 0.1)

        second_path = nml_file_module.use_private_nml_file(linuxcnc_module, 0.3)

        assert second_path != first_path
        assert nml_file_module.process_line(Path(second_path).read_text(), "xemc", "emcStatus").words[7] == "0.3"
        # Made from LinuxCNC's file, not from the first copy.
        assert nml_file_module.source_nml_file_path(linuxcnc_module) == str(STOCK_NML_FILE)

    def test_the_probe_uses_this_servicers_copy(
        self, nml_file_module, helper_stand_in, mock_linuxcnc_module
    ):
        """Not the process's newest copy, which another servicer may have made."""
        own_copy = nml_file_module.use_private_nml_file(
            SimpleNamespace(nmlfile=str(STOCK_NML_FILE)), 0.2
        )
        newest_copy = nml_file_module.use_private_nml_file(
            SimpleNamespace(nmlfile=str(STOCK_NML_FILE)), 0.3
        )
        assert nml_file_module.private_nml_file_path() == newest_copy != own_copy
        servicer = SimpleNamespace(_nml_file_path=own_copy)
        with patch.dict(sys.modules, {"linuxcnc": mock_linuxcnc_module}):
            sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)
            linuxcnc_service = importlib.import_module("linuxcnc_grpc.linuxcnc_service")
            try:
                # The real child process, which imports the stand-in module.
                reachable = linuxcnc_service.LinuxCNCServiceServicer._linuxcnc_is_reachable(servicer)
            finally:
                sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)

        assert reachable is True
        logged = (helper_stand_in.control_directory / "nml_files.log").read_text().split()
        assert logged[1:3] == ["stat", own_copy]


class TestChildProcessesUseTheCopy:
    """The helper and the probe are told the copy's path; they make none of their own."""

    def test_the_helper_opens_its_channels_with_the_copy(
        self, nml_file_module, helper_stand_in, tmp_path
    ):
        from linuxcnc_grpc.command_helper import HelperCommandChannel

        private_path = nml_file_module.use_private_nml_file(
            SimpleNamespace(nmlfile=str(STOCK_NML_FILE))
        )
        channel = HelperCommandChannel(nml_file_path=private_path)
        try:
            channel.start()
            channel.mode(1)
        finally:
            channel.close()

        logged = (helper_stand_in.control_directory / "nml_files.log").read_text().split("\n")
        opened_with = {line.split(" ", 2)[2] for line in logged if line}
        assert opened_with == {private_path}

    def test_a_helper_started_after_the_copy_disappeared_gets_a_fresh_one(
        self, nml_file_module, helper_stand_in
    ):
        from linuxcnc_grpc.command_helper import HelperCommandChannel

        private_path = nml_file_module.use_private_nml_file(
            SimpleNamespace(nmlfile=str(STOCK_NML_FILE))
        )
        shutil.rmtree(os.path.dirname(private_path))
        channel = HelperCommandChannel(nml_file_path=private_path)
        try:
            channel.start()
        finally:
            channel.close()

        logged = (helper_stand_in.control_directory / "nml_files.log").read_text().split("\n")
        opened_with = {line.split(" ", 2)[2] for line in logged if line}
        assert len(opened_with) == 1
        fresh_path = opened_with.pop()
        assert fresh_path != private_path and os.path.isfile(fresh_path)
        assert not os.path.exists(private_path)

    def test_the_probe_opens_its_channel_with_the_copy(
        self, nml_file_module, helper_stand_in, mock_linuxcnc_module, mock_linuxcnc_stat
    ):
        private_path = nml_file_module.use_private_nml_file(
            SimpleNamespace(nmlfile=str(STOCK_NML_FILE))
        )
        with patch.dict(sys.modules, {"linuxcnc": mock_linuxcnc_module}):
            sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)
            linuxcnc_service = importlib.import_module("linuxcnc_grpc.linuxcnc_service")
            try:
                # The real child process, which imports the stand-in module.
                reachable = linuxcnc_service.LinuxCNCServiceServicer._linuxcnc_is_reachable()
            finally:
                sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)

        assert reachable is True
        logged = (helper_stand_in.control_directory / "nml_files.log").read_text().split("\n")
        assert [line.split(" ", 2)[1:] for line in logged if line] == [["stat", private_path]]

    def test_without_a_copy_the_probe_uses_the_modules_default(
        self, nml_file_module, helper_stand_in, mock_linuxcnc_module
    ):
        with patch.dict(sys.modules, {"linuxcnc": mock_linuxcnc_module}):
            sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)
            linuxcnc_service = importlib.import_module("linuxcnc_grpc.linuxcnc_service")
            try:
                assert linuxcnc_service.LinuxCNCServiceServicer._linuxcnc_is_reachable()
            finally:
                sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)

        logged = (helper_stand_in.control_directory / "nml_files.log").read_text()
        assert logged.split()[2] == "/usr/share/linuxcnc/linuxcnc.nml"


# ---------------------------------------------------------------------------
# The status channel
# ---------------------------------------------------------------------------


class TestStatusStall:
    def test_the_read_that_timed_out_is_not_served(self, make_service, model):
        """It returns normally with the previous data; that must not be sent as fresh."""
        service = make_service()
        status_before, _ = get_status_or_abort(service)
        assert status_before is not None
        model.status_semaphore_held = True

        status, context = get_status_or_abort(service)

        assert status is None
        context.abort.assert_called_once_with(
            grpc.StatusCode.UNAVAILABLE, service_module_message(service)
        )
        assert trailing_reason(context) == "status-unreadable"

    def test_every_status_rpc_answers_unavailable_with_the_reason(
        self, make_service, model, tmp_path
    ):
        service = make_service(nc_files_dir=str(tmp_path))
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)

        for rpc_name, request in [
            ("GetStatus", linuxcnc_pb2.GetStatusRequest()),
            ("GetMachineConfig", linuxcnc_pb2.GetMachineConfigRequest()),
            ("ResolveFile", linuxcnc_pb2.ResolveFileRequest(filename="part.ngc")),
        ]:
            context = aborting_context()
            with pytest.raises(AbortCalled):
                getattr(service, rpc_name)(request, context)
            context.abort.assert_called_once()
            assert context.abort.call_args[0][0] == grpc.StatusCode.UNAVAILABLE, rpc_name
            assert trailing_reason(context) == "status-unreadable", rpc_name

    def test_a_new_channel_is_trusted_only_after_two_polls(self, make_service, model):
        """Its first read timed out and left zeros; the second poll shows that."""
        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        time.sleep(FAKE_FIRST_INTERVAL * 1.5)

        status, context = get_status_or_abort(service)

        assert status is None
        assert trailing_reason(context) == "status-unreadable"
        replacement = model.stats_created[-1]
        assert replacement is not model.stats_created[0]
        assert replacement.polls == 2
        # Not published: the servicer still holds the one that failed first.
        assert service._stat is model.stats_created[0]

    def test_zeroed_data_is_never_served(self, make_service, model):
        service = make_service()
        model.status_semaphore_held = True
        served_statuses = []
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            status, _ = get_status_or_abort(service)
            if status is not None:
                served_statuses.append(status)
            time.sleep(0.005)

        assert len(model.stats_created) >= 3
        assert served_statuses == []

    def test_the_status_is_served_again_once_the_task_lets_go(self, make_service, model):
        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        model.echo_serial_number = 777
        model.status_semaphore_held = False

        status = None
        deadline = time.monotonic() + 2
        while status is None and time.monotonic() < deadline:
            status, _ = get_status_or_abort(service)
            time.sleep(0.005)

        assert status is not None
        assert status.task.echo_serial_number == 777
        assert status.task.task_state != 0
        assert service._stat is model.stats_created[-1]
        assert not service._status_replacement.pending

    def test_every_read_is_two_polls(self, make_service, model):
        service = make_service()
        polls_before = model.stats_created[0].polls

        status, _ = get_status_or_abort(service)

        assert status is not None
        assert model.stats_created[0].polls == polls_before + 2

    def test_a_first_poll_that_gave_up_early_is_caught_too(self, make_service, model):
        """
        However long the failed wait took (one cut short by a signal ends at
        once), the second poll of the read shows it: the old data are not
        served.
        """
        service = make_service()
        trusted_stat = model.stats_created[0]

        def poll_that_gives_up_at_once():
            trusted_stat.polls += 1
            if not trusted_stat._valid:
                raise model.module.error("emcStatusBuffer invalid err=5")
            trusted_stat._valid = False  # no wait, no new data

        with patch.object(trusted_stat, "poll", side_effect=poll_that_gives_up_at_once):
            status, context = get_status_or_abort(service)

        assert status is None
        assert trailing_reason(context) == "status-unreadable"

    def test_replacing_changes_no_connection_state(self, make_service, model, mock_linuxcnc_module):
        connection_changes = []
        service = make_service(on_connection_change=connection_changes.append)
        response = service.SendCommand(mdi_command(), aborting_context())
        assert response.status == linuxcnc_pb2.RCS_DONE
        record_before = service._latest_dispatch_record
        issued_before = list(service._issued_linuxcnc_serials)
        generation_before = service._connection_generation
        connection_id_before = response.connection_id
        assert connection_id_before
        command_channel_before = service._command_channel
        error_channel_before = service._error_channel

        with patch.object(service, "_reconnect", wraps=service._reconnect) as reconnect, \
                patch.object(service, "_connect", wraps=service._connect) as connect:
            model.status_semaphore_held = True
            wait_for_unreadable_status(service)
            time.sleep(FAKE_FIRST_INTERVAL * 1.5)
            get_status_or_abort(service)
            model.status_semaphore_held = False
            wait_until(lambda: get_status_or_abort(service)[0] is not None)
            status_after, _ = get_status_or_abort(service)

        # The same LinuxCNC through a new status channel: the same connection.
        assert status_after.connection_id == connection_id_before
        reconnect.assert_not_called()
        connect.assert_not_called()
        assert service._latest_dispatch_record == record_before
        assert list(service._issued_linuxcnc_serials) == issued_before
        assert service._connection_generation == generation_before
        assert service._command_channel is command_channel_before
        assert service._error_channel is error_channel_before
        assert service._connected is True
        assert connection_changes == [True]
        assert service.linuxcnc_is_gone is False

    def test_a_replacement_after_linuxcnc_restarted_is_not_published(
        self, make_service, model, service_module
    ):
        """
        A new status channel keeps the connection_id, so it must read the same
        LinuxCNC. One that started again removed the segments the old
        channels are attached to: the replacement declares it gone and the
        new channel is not used.
        """
        from linuxcnc_grpc.linuxcnc_instance import RemovedSegment

        service = make_service()
        stat_before = service._stat
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        model.status_semaphore_held = False

        answers = []
        with patch.object(
            service_module.linuxcnc_instance, "gone_linuxcnc_segments",
            return_value=[RemovedSegment("status (key 0x3ea)", key_is_certain=True)],
        ):
            def ask():
                status, context = get_status_or_abort(service)
                answers.append((status, trailing_reason(context)))
                return service.linuxcnc_is_gone
            wait_until(ask)

        # The call that found it gone already says so.
        assert answers[-1] == (None, "linuxcnc-gone")
        status, context = get_status_or_abort(service)
        assert status is None
        assert trailing_reason(context) == "linuxcnc-gone"
        assert service._stat is stat_before
        assert len(model.stats_created) >= 1

    def test_every_status_channel_made_is_pinned(self, make_service, model, service_module):
        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        time.sleep(FAKE_FIRST_INTERVAL * 1.5)
        get_status_or_abort(service)
        model.status_semaphore_held = False
        wait_until(lambda: get_status_or_abort(service)[0] is not None)

        assert len(model.stats_created) >= 3
        for model_stat in model.stats_created:
            assert any(
                pinned is model_stat for pinned in service_module._CHANNELS_NEVER_DESTROYED
            )

    def test_attempts_are_rate_limited(self, make_service, model, service_module):
        """One new channel per due attempt, however often the status is asked for."""
        service = make_service()
        model.status_semaphore_held = True
        polling_started = time.monotonic()
        while time.monotonic() - polling_started < 1.0:
            get_status_or_abort(service)
        polled_for = time.monotonic() - polling_started

        replacements_made = len(model.stats_created) - 1
        # Attempts come FIRST, 2 FIRST, 4 FIRST ... apart, at most MAX apart;
        # each also takes one fake read timeout.
        due_times, interval, due_time = [], FAKE_FIRST_INTERVAL, FAKE_FIRST_INTERVAL
        while due_time < polled_for:
            due_times.append(due_time)
            interval = min(interval * 2, FAKE_MAX_INTERVAL)
            due_time += interval + FAKE_READ_TIMEOUT
        assert 3 <= replacements_made <= len(due_times) + 1

    def test_the_gone_detection_does_not_count_a_stopped_task(
        self, make_service, model, service_module
    ):
        """Many unreadable polls over more than the failure span: not "gone"."""
        service = make_service()
        model.status_semaphore_held = True
        with patch.object(service_module, "MIN_STATUS_POLL_FAILURE_SPAN", 0.1):
            started = time.monotonic()
            while time.monotonic() - started < 0.5:
                get_status_or_abort(service)
                with service._lock:
                    try:
                        service._poll_status()
                    except service_module.StatusUnreadable:
                        pass

        assert service.linuxcnc_is_gone is False
        assert service._consecutive_status_poll_failures == 0

    def test_failures_of_new_channels_still_count_towards_gone(
        self, make_service, model, service_module
    ):
        """A replacement that fails with something else is a failed status poll."""
        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        model.new_stat_poll_error = SystemError("error return without exception set")
        with patch.object(service_module, "MIN_STATUS_POLL_FAILURE_SPAN", 0.0), \
                patch.object(service_module, "CHANNEL_REPLACEMENT_FIRST_INTERVAL", 0.0), \
                patch.object(service_module, "CHANNEL_REPLACEMENT_MAX_INTERVAL", 0.0):
            service._status_replacement.next_attempt_time = 0.0
            service._status_replacement.interval = 0.0
            for _ in range(service_module.MAX_CONSECUTIVE_STATUS_POLL_FAILURES):
                get_status_or_abort(service)

        assert service.linuxcnc_is_gone is True

    def test_a_new_channel_that_cannot_be_opened_takes_the_reconnect_path(
        self, make_service, model, mock_linuxcnc_module
    ):
        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        model.new_stat_first_poll_error = mock_linuxcnc_module.error("emcStatusBuffer invalid err=3")
        time.sleep(FAKE_FIRST_INTERVAL * 1.5)

        with patch.object(service, "_reconnect", return_value=False) as reconnect:
            status, context = get_status_or_abort(service)

        reconnect.assert_called_once()
        assert status is None
        assert context.abort.call_args[0][0] == grpc.StatusCode.UNAVAILABLE

    def test_a_new_channel_that_cannot_be_opened_after_a_restart_is_found_gone(
        self, make_service, model, service_module, mock_linuxcnc_module
    ):
        """
        A new status channel whose first poll fails can mean LinuxCNC is
        starting again. Its old segments are removed by then: the shared
        memory check says so before the reconnect path would attach this
        server to the new LinuxCNC.
        """
        from linuxcnc_grpc.linuxcnc_instance import RemovedSegment

        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        model.new_stat_first_poll_error = mock_linuxcnc_module.error("emcStatusBuffer invalid err=3")
        time.sleep(FAKE_FIRST_INTERVAL * 1.5)

        with patch.object(service, "_reconnect", return_value=False) as reconnect, \
                patch.object(
                    service_module.linuxcnc_instance, "gone_linuxcnc_segments",
                    return_value=[RemovedSegment("status (key 0x3ea)", key_is_certain=True)],
                ):
            status, context = get_status_or_abort(service)

        reconnect.assert_not_called()
        assert status is None
        assert trailing_reason(context) == "linuxcnc-gone"
        assert service.linuxcnc_is_gone is True

    def test_other_status_errors_keep_the_reconnect_path(
        self, make_service, model, mock_linuxcnc_module
    ):
        service = make_service()
        model.stats_created[0].poll = MagicMock(
            side_effect=mock_linuxcnc_module.error("emcStatusBuffer invalid err=3")
        )

        with patch.object(service, "_reconnect", return_value=False) as reconnect:
            status, context = get_status_or_abort(service)

        reconnect.assert_called_once()
        assert not service._status_replacement.pending
        assert len(model.stats_created) == 1

    def test_a_reconnect_ends_the_replacement(self, make_service, model):
        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        model.status_semaphore_held = False

        assert service._connect() is True

        assert not service._status_replacement.pending
        status, _ = get_status_or_abort(service)
        assert status is not None

    def test_health_and_server_info_are_unchanged(self, make_service, model):
        connection_changes = []
        service = make_service(on_connection_change=connection_changes.append)
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)

        info = service.GetServerInfo(linuxcnc_pb2.GetServerInfoRequest(), aborting_context())

        assert info.linuxcnc_connected is True
        assert connection_changes == [True]

    def test_the_instance_watch_replaces_the_channel_of_an_idle_server(
        self, make_service, model, service_module
    ):
        with patch.object(service_module, "LINUXCNC_INSTANCE_CHECK_INTERVAL", 0.02):
            service = make_service()
            model.status_semaphore_held = True
            service.start_watching_linuxcnc_instance()
            wait_until(lambda: service._status_replacement.pending)
            model.status_semaphore_held = False
            wait_until(lambda: not service._status_replacement.pending)

        assert service._stat is model.stats_created[-1]
        assert service.linuxcnc_is_gone is False


def service_module_message(service):
    return sys.modules[type(service).__module__].STATUS_UNREADABLE_MESSAGE


class TestStatusUnreadableReasonOverGrpc:
    """The reason reaches a real client as trailing metadata."""

    def test_get_status(self, make_service, model):
        service = make_service()
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
        linuxcnc_pb2_grpc.add_LinuxCNCServiceServicer_to_server(service, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        try:
            stub = linuxcnc_pb2_grpc.LinuxCNCServiceStub(channel)
            model.status_semaphore_held = True
            with pytest.raises(grpc.RpcError) as rpc_error:
                stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=10)
        finally:
            channel.close()
            server.stop(grace=None).wait(10)

        assert rpc_error.value.code() == grpc.StatusCode.UNAVAILABLE
        assert ("linuxcnc-grpc-reason", "status-unreadable") in rpc_error.value.trailing_metadata()
        assert "cannot be read right now" in rpc_error.value.details()


class TestCommandsDuringAStall:
    def test_a_command_still_goes_out_and_acknowledged_stays_unset(self, make_service, model):
        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)

        response = service.SendCommand(mdi_command(), aborting_context())

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert response.HasField("linuxcnc_serial")
        assert not response.HasField("acknowledged")
        # No echo-before-send check was made from a status it could not read.
        assert service.linuxcnc_is_gone is False
        assert response.linuxcnc_serial in service._issued_linuxcnc_serials

    def test_a_stop_is_sent_with_the_fixed_index_bound(self, make_service, model):
        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)

        response = service.SendCommand(
            linuxcnc_pb2.LinuxCNCCommand(
                jog=linuxcnc_pb2.JogCommand(type=linuxcnc_pb2.JOG_STOP, index=0)
            ),
            aborting_context(),
        )

        assert response.status == linuxcnc_pb2.RCS_DONE


    @pytest.mark.parametrize("command", [
        linuxcnc_pb2.LinuxCNCCommand(jog=linuxcnc_pb2.JogCommand(
            type=linuxcnc_pb2.JOG_CONTINUOUS, index=0, velocity=1.0)),
        linuxcnc_pb2.LinuxCNCCommand(spindle=linuxcnc_pb2.SpindleControlCommand(
            command=linuxcnc_pb2.SPINDLE_CMD_FORWARD, speed=100.0, spindle=0)),
        linuxcnc_pb2.LinuxCNCCommand(home=linuxcnc_pb2.HomeCommand(joint=0)),
    ], ids=["jog", "spindle-forward", "home"])
    def test_a_command_whose_index_needs_the_status_is_refused_unsent(
        self, make_service, model, command
    ):
        """Its index is checked against the machine's counts, which cannot be read."""
        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        sent_before = len(service._command_channel.sent)

        response = service.SendCommand(command, aborting_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.not_sent is True
        assert "cannot be read right now" in response.error_message
        assert len(service._command_channel.sent) == sent_before


class TestIniNmlFileComparison:
    def test_warns_once_when_the_ini_names_another_file(
        self, nml_file_module, make_service, mock_linuxcnc_module, mock_linuxcnc_stat,
        tmp_path, caplog,
    ):
        ini_file = tmp_path / "machine.ini"
        ini_file.write_text("[EMC]\nNML_FILE = custom.nml\n")
        mock_linuxcnc_stat.ini_filename = str(ini_file)
        mock_linuxcnc_module.nmlfile = str(STOCK_NML_FILE)

        with caplog.at_level(logging.WARNING):
            service = make_service()
            service._connect()

        warnings = [
            record.getMessage() for record in caplog.records
            if "names the NML file" in record.getMessage()
        ]
        assert len(warnings) == 1
        assert str(tmp_path / "custom.nml") in warnings[0]
        assert str(STOCK_NML_FILE) in warnings[0]

    def test_says_nothing_when_the_ini_names_the_same_file(
        self, nml_file_module, make_service, mock_linuxcnc_module, mock_linuxcnc_stat,
        tmp_path, caplog,
    ):
        ini_file = tmp_path / "machine.ini"
        ini_file.write_text(f"[EMC]\nNML_FILE = {STOCK_NML_FILE}\n")
        mock_linuxcnc_stat.ini_filename = str(ini_file)
        mock_linuxcnc_module.nmlfile = str(STOCK_NML_FILE)

        with caplog.at_level(logging.WARNING):
            make_service()

        assert not [
            record for record in caplog.records if "names the NML file" in record.getMessage()
        ]


class TestWaitCompleteDuringAStall:
    def send_a_long_move(self, service, model):
        model.complete_commands = False
        response = service.SendCommand(mdi_command(), aborting_context())
        assert response.status == linuxcnc_pb2.RCS_DONE
        return response.linuxcnc_serial

    def test_a_wait_in_progress_keeps_its_command_and_answers_after(self, make_service, model):
        service = make_service()
        serial = self.send_a_long_move(service, model)
        answers = {}

        def wait(name, request):
            answers[name] = service.WaitComplete(request, aborting_context())

        waits = [
            threading.Thread(target=wait, args=("untargeted", linuxcnc_pb2.WaitCompleteRequest(timeout=5))),
            threading.Thread(target=wait, args=("targeted", linuxcnc_pb2.WaitCompleteRequest(
                linuxcnc_serial=serial, timeout=5))),
        ]
        for waiting_thread in waits:
            waiting_thread.start()
        time.sleep(0.1)
        model.status_semaphore_held = True
        time.sleep(0.5)
        assert answers == {}
        # The task runs again and the move finishes.
        model.status_semaphore_held = False
        model.state = model.module.RCS_DONE
        for waiting_thread in waits:
            waiting_thread.join(10)

        assert answers["untargeted"].status == linuxcnc_pb2.RCS_DONE
        assert answers["targeted"].status == linuxcnc_pb2.RCS_DONE

    def test_a_wait_that_times_out_during_the_stall_says_still_executing(
        self, make_service, model
    ):
        service = make_service()
        self.send_a_long_move(service, model)
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)

        answer = service.WaitComplete(linuxcnc_pb2.WaitCompleteRequest(timeout=0.3), aborting_context())

        assert answer.status == linuxcnc_pb2.RCS_EXEC
        assert answer.error_message == ""

    def test_a_wait_whose_last_poll_finds_linuxcnc_gone_says_so(
        self, make_service, model, service_module
    ):
        """
        A replacement that finds LinuxCNC gone raises StatusUnreadable. The
        wait answers that the outcome is unknown, also when that poll ran
        past its deadline, never RCS_EXEC.
        """
        from linuxcnc_grpc.linuxcnc_instance import RemovedSegment

        service = make_service()
        self.send_a_long_move(service, model)
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        model.status_semaphore_held = False
        time.sleep(FAKE_FIRST_INTERVAL * 1.5)

        def removed_after_the_deadline(_segment_keys):
            time.sleep(0.2)
            return [RemovedSegment("status (key 0x3ea)", key_is_certain=True)]

        with patch.object(
            service_module.linuxcnc_instance, "gone_linuxcnc_segments",
            side_effect=removed_after_the_deadline,
        ):
            answer = service.WaitComplete(
                linuxcnc_pb2.WaitCompleteRequest(timeout=0.05), aborting_context()
            )

        assert service.linuxcnc_is_gone is True
        assert answer.status == linuxcnc_pb2.RCS_ERROR
        assert "unknown" in answer.error_message

    def test_waits_started_after_the_stall_are_not_answered_done_mid_move(
        self, make_service, model
    ):
        service = make_service()
        serial = self.send_a_long_move(service, model)
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        model.status_semaphore_held = False
        wait_until(lambda: get_status_or_abort(service)[0] is not None)

        untargeted = service.WaitComplete(linuxcnc_pb2.WaitCompleteRequest(timeout=0.3), aborting_context())
        targeted = service.WaitComplete(
            linuxcnc_pb2.WaitCompleteRequest(linuxcnc_serial=serial, timeout=0.3), aborting_context()
        )

        # Still moving: neither may say done, and the serial is still known.
        assert untargeted.status == linuxcnc_pb2.RCS_EXEC
        assert targeted.status == linuxcnc_pb2.RCS_EXEC
        model.state = model.module.RCS_DONE
        targeted = service.WaitComplete(
            linuxcnc_pb2.WaitCompleteRequest(linuxcnc_serial=serial, timeout=2), aborting_context()
        )
        assert targeted.status == linuxcnc_pb2.RCS_DONE


class TestStreamStatusDuringAStall:
    def test_the_stream_skips_updates_and_resumes(self, make_service, model):
        service = make_service()
        context = aborting_context()
        context.add_callback.return_value = True
        stream = service.StreamStatus(linuxcnc_pb2.StreamStatusRequest(interval_ms=10), context)
        received = []

        def read_stream():
            for status in stream:
                received.append((time.monotonic(), status.task.echo_serial_number, status.task.task_state))

        reader = threading.Thread(target=read_stream, daemon=True)
        reader.start()
        wait_until(lambda: len(received) >= 2)
        model.status_semaphore_held = True
        time.sleep(0.1)
        received_before_stall = len(received)
        time.sleep(0.4)
        received_during_stall = len(received) - received_before_stall
        model.echo_serial_number = 888
        model.status_semaphore_held = False
        wait_until(lambda: received and received[-1][1] == 888)
        context.is_active.return_value = False
        reader.join(5)

        assert received_during_stall == 0
        assert all(task_state != 0 for _, _, task_state in received)
        context.abort.assert_not_called()


# ---------------------------------------------------------------------------
# The schedule
# ---------------------------------------------------------------------------


class TestReplacementSchedule:
    @staticmethod
    def attempt_times(service_module, semaphore_value, seconds):
        replacement = service_module._ChannelReplacement("status", "0.1 s")
        replacement.begin(0.0, "test")
        times = []
        now = 0.0
        while now <= seconds:
            if replacement.attempt_is_due(now, semaphore_value):
                times.append(now)
                replacement.record_attempt(now)
            now = round(now + 0.1, 1)
        return times

    def test_bound_when_the_semaphore_cannot_be_read(self, service_module):
        with patch.object(service_module, "CHANNEL_REPLACEMENT_FIRST_INTERVAL", 0.1), \
                patch.object(service_module, "CHANNEL_REPLACEMENT_MAX_INTERVAL", 600.0):
            times = self.attempt_times(service_module, None, 24 * 3600)

        assert times[0] == pytest.approx(0.1)
        assert len([t for t in times if t <= 14 * 60]) == 13
        assert len([t for t in times if t <= 3600]) == 17
        assert max(later - earlier for earlier, later in zip(times, times[1:])) == pytest.approx(600.0)
        # The 100th channel, at which a stall is taken as LinuxCNC gone, after about 15 hours.
        assert 14 * 3600 < times[99] < 16 * 3600

    def test_bound_while_the_semaphore_reads_held(self, service_module):
        with patch.object(service_module, "CHANNEL_REPLACEMENT_FIRST_INTERVAL", 0.1), \
                patch.object(service_module, "CHANNEL_REPLACEMENT_MAX_INTERVAL", 600.0), \
                patch.object(service_module, "MIN_ATTEMPT_SPACING_WHILE_SEMAPHORE_HELD", 60.0):
            times = self.attempt_times(service_module, 0, 24 * 3600)

        assert times[0] >= 59.9
        assert min(later - earlier for earlier, later in zip(times, times[1:])) >= 59.9
        assert len([t for t in times if t <= 3600]) == 16
        assert 14 * 3600 < times[99] < 16 * 3600

    def test_an_attempt_at_once_when_the_semaphore_reads_free(self, service_module):
        replacement = service_module._ChannelReplacement("status", "0.1 s")
        replacement.begin(10.0, "test")

        assert replacement.attempt_is_due(10.0, semaphore_value=1)
        assert not replacement.attempt_is_due(10.0, semaphore_value=None)
        assert not replacement.attempt_is_due(10.0, semaphore_value=0)

    def test_the_documented_values(self, mock_linuxcnc_module):
        """The numbers the documentation states (the fixture above patches them)."""
        from linuxcnc_grpc import nml_file

        with patch.dict(sys.modules, {"linuxcnc": mock_linuxcnc_module}):
            sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)
            linuxcnc_service = importlib.import_module("linuxcnc_grpc.linuxcnc_service")
            try:
                assert nml_file.DEFAULT_STATUS_READ_TIMEOUT == 0.1
                assert linuxcnc_service.CHANNEL_REPLACEMENT_FIRST_INTERVAL == 0.1
                assert linuxcnc_service.CHANNEL_REPLACEMENT_MAX_INTERVAL == 600.0
                assert linuxcnc_service.MIN_ATTEMPT_SPACING_WHILE_SEMAPHORE_HELD == 60.0
                assert linuxcnc_service.MAX_CHANNELS_PER_STALL == 100
                assert linuxcnc_service.SEMAPHORE_HOLDER_CHECK_INTERVAL == 1.0
                assert linuxcnc_service.REASON_STATUS_UNREADABLE == "status-unreadable"
                assert linuxcnc_service.STATUS_READ_TIMED_OUT_ERROR == (
                    "emcStatusBuffer invalid err=5"
                )
            finally:
                sys.modules.pop("linuxcnc_grpc.linuxcnc_service", None)


# ---------------------------------------------------------------------------
# The error channel
# ---------------------------------------------------------------------------


class TestErrorChannelStall:
    @pytest.fixture
    def service(self, make_service):
        # "always": reading is allowed without a subscriber (the default on a
        # machine without a GUI), and the broker's own reader thread reads
        # through the same path as these tests.
        return make_service(error_channel_mode="always")

    def read_into_broker(self, service):
        return service._error_broker.read_available()

    def test_the_timed_out_read_is_not_delivered(self, service, model):
        model.error_semaphore_held = True

        self.read_into_broker(service)
        self.read_into_broker(service)

        assert service._error_broker.recent(10) == []

    def test_the_channel_is_replaced_and_a_later_message_delivered(self, service, model):
        error_channel_before = service._error_channel
        model.error_semaphore_held = True
        self.read_into_broker(service)
        model.error_semaphore_held = False
        model.queued_error_messages.append((11, "posted after the stall"))

        wait_until(lambda: self.read_into_broker(service) or service._error_broker.recent(10))

        assert [buffered.message for buffered in service._error_broker.recent(10)] == [
            "posted after the stall"
        ]
        # A replaced error channel is the same connection.
        assert service._error_broker.recent(10)[0].connection_id == (
            service._connection_identity
        ) != ""
        assert service._error_channel is not error_channel_before
        assert service._error_channel is model.error_channels_created[-1]
        assert not service._error_channel_replacement.pending

    def test_a_replacement_after_linuxcnc_restarted_reads_nothing(
        self, service, model, service_module
    ):
        """
        A new error channel keeps the connection_id, so it must read the same
        LinuxCNC. One that started again removed the segments the old
        channels are attached to: the replacement declares it gone before its
        first poll, which would take a message from the new LinuxCNC's queue,
        and the old channel stays.
        """
        from linuxcnc_grpc.linuxcnc_instance import RemovedSegment

        error_channel_before = service._error_channel
        model.error_semaphore_held = True
        self.read_into_broker(service)
        with patch.object(
            service_module.linuxcnc_instance, "gone_linuxcnc_segments",
            return_value=[RemovedSegment("error (key 0x3eb)", key_is_certain=True)],
        ):
            # Queued before the task lets go, so any poll of a new channel
            # would find it.
            model.queued_error_messages.append((11, "from the new LinuxCNC"))
            model.error_semaphore_held = False
            wait_until(lambda: self.read_into_broker(service) or service.linuxcnc_is_gone)

        assert service.linuxcnc_is_gone is True
        assert service._error_channel is error_channel_before
        assert model.queued_error_messages == [(11, "from the new LinuxCNC")]
        assert service._error_broker.recent(10) == []

    def test_a_message_read_by_the_first_poll_of_a_new_channel_is_kept(self, service, model):
        model.error_semaphore_held = True
        self.read_into_broker(service)
        model.error_semaphore_held = False
        model.queued_error_messages.extend([(11, "first"), (13, "second")])
        time.sleep(FAKE_FIRST_INTERVAL * 1.5)

        self.read_into_broker(service)

        assert [buffered.message for buffered in service._error_broker.recent(10)] == [
            "first", "second"
        ]

    def test_a_channel_found_invalid_is_replaced(self, service, model, mock_linuxcnc_module):
        service._error_channel.poll = MagicMock(
            side_effect=mock_linuxcnc_module.error("Error buffer invalid")
        )
        model.queued_error_messages.append((11, "after"))

        self.read_into_broker(service)
        wait_until(lambda: self.read_into_broker(service) or service._error_broker.recent(10))

        assert [buffered.message for buffered in service._error_broker.recent(10)] == ["after"]

    def test_replacements_are_rate_limited_and_pinned(self, service, model, service_module):
        model.error_semaphore_held = True
        started = time.monotonic()
        while time.monotonic() - started < 0.6:
            self.read_into_broker(service)

        new_channels = len(model.error_channels_created) - 1
        assert 2 <= new_channels <= 6
        for error_channel in model.error_channels_created:
            assert any(pinned is error_channel for pinned in service_module._CHANNELS_NEVER_DESTROYED)
        assert service._error_broker.recent(10) == []

    def test_no_new_channel_is_tried_while_reading_is_not_allowed(self, make_service, model):
        """A new channel's first poll takes a message, so it waits for the same decision."""
        service = make_service(error_channel_mode="on-demand")
        with service._lock:
            service._error_channel_replacement.begin(time.monotonic() - 1.0, "test")
            service._error_channel_replacement.next_attempt_time = 0.0
        model.queued_error_messages.append((11, "for the GUI"))

        assert service._poll_error_channel() is None

        assert len(model.error_channels_created) == 1
        assert model.queued_error_messages == [(11, "for the GUI")]

    def test_status_errors_never_carry_the_fake_message(self, service, model):
        model.error_semaphore_held = True
        self.read_into_broker(service)

        status, _ = get_status_or_abort(service)

        assert status is not None
        assert list(status.errors) == []


# ---------------------------------------------------------------------------
# The semaphore gate
# ---------------------------------------------------------------------------


@pytest.fixture
def readable_semaphores(service_module, model):
    """Make the servicer see the buffers' semaphores as the model holds them."""
    keys = {"emcStatus": 1002, "emcError": 1003}

    def value_of(semaphore_key):
        if semaphore_key == keys["emcStatus"]:
            return 0 if model.status_semaphore_held else 1
        if semaphore_key == keys["emcError"]:
            return 0 if model.error_semaphore_held else 1
        return None

    with patch.object(service_module.linuxcnc_instance, "semaphore_value", side_effect=value_of):
        yield keys


class TestSemaphoreGate:
    def test_no_channel_is_made_while_the_semaphore_reads_held(
        self, make_service, model, readable_semaphores
    ):
        service = make_service()
        service._buffer_keys = dict(readable_semaphores)
        model.status_semaphore_held = True
        started = time.monotonic()
        while time.monotonic() - started < 0.6:
            get_status_or_abort(service)

        assert len(model.stats_created) == 1
        assert service._status_replacement.pending

    def test_the_status_is_read_at_the_first_look_after_the_task_lets_go(
        self, make_service, model, readable_semaphores
    ):
        service = make_service()
        service._buffer_keys = dict(readable_semaphores)
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        time.sleep(FAKE_MAX_INTERVAL * 3)
        model.status_semaphore_held = False

        status, _ = get_status_or_abort(service)

        assert status is not None
        assert len(model.stats_created) == 2

    def test_attempts_while_held_are_spaced_by_the_minimum(
        self, make_service, model, readable_semaphores, service_module
    ):
        """
        A semaphore value misread as held cannot keep the status unreadable:
        new channels are still tried, no closer together than the minimum.

        The attempt times are the servicer's own (the `now` it records), not
        the test's, so a slow runner can only make the test take longer, not
        fail it; each attempt costs a read timeout.
        """
        minimum_spacing = 0.2
        attempts_wanted = 3
        service = make_service()
        service._buffer_keys = dict(readable_semaphores)
        replacement = service._status_replacement
        attempt_times = []
        original_record_attempt = replacement.record_attempt

        def record_attempt(now, semaphore_read_free=False):
            attempt_times.append((now, semaphore_read_free))
            original_record_attempt(now, semaphore_read_free)

        with patch.object(
            service_module, "MIN_ATTEMPT_SPACING_WHILE_SEMAPHORE_HELD", minimum_spacing
        ), patch.object(replacement, "record_attempt", record_attempt):
            model.status_semaphore_held = True
            deadline = time.monotonic() + 10
            while len(attempt_times) < attempts_wanted and time.monotonic() < deadline:
                get_status_or_abort(service)

        assert len(attempt_times) >= attempts_wanted
        assert not any(read_free for _, read_free in attempt_times)
        assert len(model.stats_created) - 1 == len(attempt_times)
        times = [now for now, _ in attempt_times]
        gaps = [later - earlier for earlier, later in zip(times, times[1:])]
        assert min(gaps) >= minimum_spacing

    def test_a_short_hold_costs_no_new_attempt_delay(
        self, make_service, model, readable_semaphores
    ):
        """
        A hold that is over by the time it is noticed: the new channel is
        tried at once, so the caller gets the status, not UNAVAILABLE.
        """
        service = make_service()
        service._buffer_keys = dict(readable_semaphores)
        trusted_stat = model.stats_created[0]
        original_poll = ModelStat.poll

        def poll_that_times_out_once(model_stat):
            if model_stat is trusted_stat and model_stat._valid:
                time.sleep(FAKE_READ_TIMEOUT)
                model_stat._valid = False  # the hold ends during this read
                return None
            return original_poll(model_stat)

        with patch.object(ModelStat, "poll", poll_that_times_out_once):
            status, context = get_status_or_abort(service)

        assert status is not None
        context.abort.assert_not_called()
        assert service._stat is model.stats_created[1]
        assert not service._status_replacement.pending

    def test_the_error_channel_waits_for_its_semaphore_too(
        self, make_service, model, readable_semaphores
    ):
        service = make_service(error_channel_mode="always")
        service._buffer_keys = dict(readable_semaphores)
        model.error_semaphore_held = True
        started = time.monotonic()
        while time.monotonic() - started < 0.5:
            service._error_broker.read_available()
        assert len(model.error_channels_created) == 1
        model.error_semaphore_held = False
        model.queued_error_messages.append((11, "after"))

        service._error_broker.read_available()

        assert [buffered.message for buffered in service._error_broker.recent(5)] == ["after"]

    def test_the_schedule_alone_when_the_semaphore_cannot_be_read(self, service_module):
        replacement = service_module._ChannelReplacement("status", "0.1 s")
        replacement.begin(0.0, "test")

        assert replacement.attempt_is_due(FAKE_FIRST_INTERVAL, semaphore_value=None)
        assert replacement.attempt_is_due(FAKE_FIRST_INTERVAL, semaphore_value=1)
        assert not replacement.attempt_is_due(FAKE_FIRST_INTERVAL, semaphore_value=0)
        assert replacement.attempt_is_due(
            service_module.MIN_ATTEMPT_SPACING_WHILE_SEMAPHORE_HELD, semaphore_value=0
        )


class TestAStallThatCannotEnd:
    """
    LinuxCNC takes its semaphores without SEM_UNDO: a task killed while it
    holds one leaves it taken until LinuxCNC is restarted.
    """

    @pytest.fixture
    def holder(self, service_module):
        """The semaphore's last operator, as GETPID reports it, and whether it has ended."""
        state = SimpleNamespace(process_id=4321, start_time="1000", ended=False)

        def identity(process_id, proc_directory="/proc"):
            return service_module.linuxcnc_instance.ProcessIdentity(process_id, state.start_time)

        with patch.object(service_module.linuxcnc_instance, "semaphore_holder",
                          side_effect=lambda key: state.process_id), \
                patch.object(service_module.linuxcnc_instance, "process_identity", side_effect=identity), \
                patch.object(service_module.linuxcnc_instance, "process_has_ended",
                             side_effect=lambda recorded: state.ended), \
                patch.object(service_module, "SEMAPHORE_HOLDER_CHECK_INTERVAL", 0.0), \
                patch.object(service_module, "SEMAPHORE_HOLDER_CONFIRM_INTERVAL", HOLDER_CONFIRM_INTERVAL):
            yield state

    def test_a_holder_that_has_exited_makes_linuxcnc_gone(
        self, make_service, model, readable_semaphores, holder
    ):
        unrecoverable = []
        service = make_service(on_unrecoverable=unrecoverable.append)
        service._buffer_keys = dict(readable_semaphores)
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        assert service.linuxcnc_is_gone is False

        holder.ended = True
        get_status_or_abort(service)
        # One finding is not enough.
        assert service.linuxcnc_is_gone is False
        time.sleep(HOLDER_CONFIRM_INTERVAL * 1.5)
        get_status_or_abort(service)
        status, context = get_status_or_abort(service)

        assert service.linuxcnc_is_gone is True
        assert trailing_reason(context) == "linuxcnc-gone"
        assert "pid 4321" in service._linuxcnc_gone_reason
        wait_until(lambda: unrecoverable)

    def test_a_holder_that_is_only_stopped_keeps_the_server_waiting(
        self, make_service, model, readable_semaphores, holder
    ):
        service = make_service()
        service._buffer_keys = dict(readable_semaphores)
        model.status_semaphore_held = True
        for _ in range(20):
            get_status_or_abort(service)

        assert service.linuxcnc_is_gone is False
        model.status_semaphore_held = False
        status, _ = get_status_or_abort(service)
        assert status is not None

    def test_an_error_buffer_holder_that_has_exited_makes_linuxcnc_gone(
        self, make_service, model, readable_semaphores, holder
    ):
        service = make_service(error_channel_mode="off")
        service._buffer_keys = dict(readable_semaphores)
        with service._lock:
            service._error_channel_replacement.begin(time.monotonic(), "test")
        model.error_semaphore_held = True
        holder.ended = True

        with service._lock:
            assert service._replace_error_channel() is None
        assert service.linuxcnc_is_gone is False
        time.sleep(HOLDER_CONFIRM_INTERVAL * 1.5)
        with service._lock:
            assert service._replace_error_channel() is None

        assert service.linuxcnc_is_gone is True

    def test_a_holder_that_let_go_before_the_second_look_is_not_gone(
        self, make_service, model, readable_semaphores, holder
    ):
        """A short-lived reader held it at one look, then let go and exited."""
        service = make_service()
        service._buffer_keys = dict(readable_semaphores)
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        holder.ended = True
        get_status_or_abort(service)
        time.sleep(HOLDER_CONFIRM_INTERVAL * 1.5)
        # At the second look the semaphore reads free.
        model.status_semaphore_held = False
        status, _ = get_status_or_abort(service)

        assert status is not None
        assert service.linuxcnc_is_gone is False

    def test_another_holder_at_the_second_look_is_not_gone(
        self, make_service, model, readable_semaphores, holder
    ):
        service = make_service()
        service._buffer_keys = dict(readable_semaphores)
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        holder.ended = True
        get_status_or_abort(service)
        time.sleep(HOLDER_CONFIRM_INTERVAL * 1.5)
        holder.process_id = 9876  # someone else took it meanwhile
        get_status_or_abort(service)

        assert service.linuxcnc_is_gone is False

    def test_an_alive_holder_never_makes_linuxcnc_gone_through_the_cap(
        self, make_service, model, readable_semaphores, holder, service_module
    ):
        """A task stopped in a debugger: the server keeps answering status-unreadable."""
        service = make_service()
        service._buffer_keys = dict(readable_semaphores)
        model.status_semaphore_held = True
        with patch.object(service_module, "MAX_CHANNELS_PER_STALL", 3), \
                patch.object(service_module, "CHANNEL_REPLACEMENT_MAX_INTERVAL", 0.0), \
                patch.object(service_module, "CHANNEL_REPLACEMENT_FIRST_INTERVAL", 0.0), \
                patch.object(service_module, "MIN_ATTEMPT_SPACING_WHILE_SEMAPHORE_HELD", 0.0):
            started = time.monotonic()
            while time.monotonic() - started < 0.5:
                status, context = get_status_or_abort(service)

            assert service.linuxcnc_is_gone is False
            assert trailing_reason(context) == "status-unreadable"
            # After the cap no more channels while it reads held ...
            assert len(model.stats_created) - 1 == 3
            # ... and the status is read as soon as the semaphore reads free.
            model.status_semaphore_held = False
            status, _ = get_status_or_abort(service)
        assert status is not None

    def test_a_holder_that_takes_it_again_after_every_look_does_not_reach_the_cap(
        self, make_service, model, service_module
    ):
        """The semaphore reads free, yet every new channel's read times out."""
        unrecoverable = []
        service = make_service(on_unrecoverable=unrecoverable.append)
        service._buffer_keys = {"emcStatus": 1002, "emcError": 1003}
        model.status_semaphore_held = True
        with patch.object(service_module, "MAX_CHANNELS_PER_STALL", 3), \
                patch.object(service_module, "CHANNEL_REPLACEMENT_MAX_INTERVAL", 0.4), \
                patch.object(service_module.linuxcnc_instance, "semaphore_value", return_value=1):
            started = time.monotonic()
            while time.monotonic() - started < 2.0:
                get_status_or_abort(service)
                time.sleep(0.01)

        assert service.linuxcnc_is_gone is False
        assert service._status_replacement.scheduled_attempts == 0
        # Those attempts back off (0.05, 0.1, 0.2, 0.4, 0.4 ... s apart here):
        # about 8 in 2 s, where every 0.05 s would make about 28.
        assert len(model.stats_created) - 1 <= 10

    def test_the_cap_on_channels_per_stall_makes_linuxcnc_gone(
        self, make_service, model, service_module
    ):
        """Where the holder cannot be checked, a stall that never ends is still bounded."""
        service = make_service()
        model.status_semaphore_held = True
        with patch.object(service_module, "MAX_CHANNELS_PER_STALL", 3), \
                patch.object(service_module, "CHANNEL_REPLACEMENT_MAX_INTERVAL", 0.0), \
                patch.object(service_module, "CHANNEL_REPLACEMENT_FIRST_INTERVAL", 0.0):
            deadline = time.monotonic() + 5
            while not service.linuxcnc_is_gone and time.monotonic() < deadline:
                get_status_or_abort(service)

        assert service.linuxcnc_is_gone is True
        assert len(model.stats_created) - 1 == 3
        assert "3 new channels" in service._linuxcnc_gone_reason


class TestProcessIdentity:
    def test_a_process_that_no_longer_exists_has_ended(self):
        from linuxcnc_grpc import linuxcnc_instance

        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        identity = linuxcnc_instance.ProcessIdentity(child.pid, None)

        assert linuxcnc_instance.process_has_ended(identity) is True

    def test_this_process_has_not_ended(self):
        from linuxcnc_grpc import linuxcnc_instance

        assert linuxcnc_instance.process_has_ended(
            linuxcnc_instance.process_identity(os.getpid())
        ) is False

    def test_a_reused_process_id_counts_as_ended(self, tmp_path):
        from linuxcnc_grpc import linuxcnc_instance

        fake_proc = tmp_path / "proc" / str(os.getpid())
        fake_proc.mkdir(parents=True)
        fields = " ".join(["S"] + ["0"] * 18 + ["5555"] + ["0"] * 10)
        (fake_proc / "stat").write_text(f"{os.getpid()} (some name) {fields}\n")
        recorded = linuxcnc_instance.ProcessIdentity(os.getpid(), "4444")

        assert linuxcnc_instance.process_start_time(os.getpid(), str(tmp_path / "proc")) == "5555"
        assert linuxcnc_instance.process_has_ended(recorded, str(tmp_path / "proc")) is True

    @staticmethod
    def fake_proc_stat(tmp_path, process_id, state, start_time="5555"):
        fake_proc = tmp_path / "proc" / str(process_id)
        fake_proc.mkdir(parents=True, exist_ok=True)
        fields = " ".join([state] + ["0"] * 18 + [start_time] + ["0"] * 10)
        (fake_proc / "stat").write_text(f"{process_id} (milltask) {fields}\n")
        return str(tmp_path / "proc")

    def test_a_zombie_holder_counts_as_ended(self, tmp_path):
        """It has exited and will never let go of the semaphore."""
        from linuxcnc_grpc import linuxcnc_instance

        proc_directory = self.fake_proc_stat(tmp_path, os.getpid(), "Z", "5555")
        recorded = linuxcnc_instance.ProcessIdentity(os.getpid(), "5555")

        assert linuxcnc_instance.process_is_zombie(os.getpid(), proc_directory) is True
        assert linuxcnc_instance.process_has_ended(recorded, proc_directory) is True

    def test_a_stopped_holder_does_not_count_as_ended(self, tmp_path):
        from linuxcnc_grpc import linuxcnc_instance

        proc_directory = self.fake_proc_stat(tmp_path, os.getpid(), "T", "5555")
        recorded = linuxcnc_instance.ProcessIdentity(os.getpid(), "5555")

        assert linuxcnc_instance.process_is_zombie(os.getpid(), proc_directory) is False
        assert linuxcnc_instance.process_has_ended(recorded, proc_directory) is False

    def test_a_holder_outside_this_pid_namespace_cannot_be_checked(self, service_module):
        """GETPID gives 0 for a process this namespace cannot see: "cannot tell", not gone."""
        with patch.object(service_module.linuxcnc_instance, "_semctl", return_value=0):
            assert service_module.linuxcnc_instance.semaphore_holder(1002) is None

    def test_without_a_start_time_an_existing_process_counts_as_alive(self, tmp_path):
        from linuxcnc_grpc import linuxcnc_instance

        recorded = linuxcnc_instance.ProcessIdentity(os.getpid(), None)

        assert linuxcnc_instance.process_has_ended(recorded, str(tmp_path / "no-proc")) is False


class TestStallChannelsOverTheProcessLife:
    def test_a_warning_every_step_with_the_total(self, make_service, service_module, caplog):
        service = make_service()
        with patch.object(service_module, "STALL_CHANNELS_WARNING_STEP", 3), \
                caplog.at_level(logging.WARNING):
            with service._lock:
                for _ in range(7):
                    service._count_channel_made_for_a_stall("status")
                service._count_channel_made_for_a_stall("error")

        warnings = [
            record.getMessage() for record in caplog.records
            if "channels have been made since the server started" in record.getMessage()
        ]
        assert len(warnings) == 2
        assert warnings[0].startswith("3 status channels")
        assert warnings[1].startswith("6 status channels")
        assert "raise --status-read-timeout" in warnings[1]
        assert service._stall_channels_made == {"status": 7, "error": 1}

    def test_every_channel_made_for_a_stall_is_counted(self, make_service, model):
        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        time.sleep(FAKE_FIRST_INTERVAL * 1.5)
        get_status_or_abort(service)
        model.status_semaphore_held = False
        wait_until(lambda: get_status_or_abort(service)[0] is not None)

        assert service._stall_channels_made["status"] == len(model.stats_created) - 1 >= 2


class TestHomeAllDuringAStall:
    @pytest.mark.parametrize("command", [
        linuxcnc_pb2.LinuxCNCCommand(home=linuxcnc_pb2.HomeCommand(joint=-1)),
        linuxcnc_pb2.LinuxCNCCommand(unhome=linuxcnc_pb2.UnhomeCommand(joint=-1)),
    ], ids=["home-all", "unhome-all"])
    def test_refused_unsent_while_the_status_cannot_be_read(self, make_service, model, command):
        """Not a stop, and the client cannot see the machine meanwhile."""
        service = make_service()
        model.status_semaphore_held = True
        wait_for_unreadable_status(service)
        sent_before = len(service._command_channel.sent)

        response = service.SendCommand(command, aborting_context())

        assert response.status == linuxcnc_pb2.RCS_ERROR
        assert response.not_sent is True
        assert "cannot be read right now" in response.error_message
        assert len(service._command_channel.sent) == sent_before

    def test_sent_when_the_status_can_be_read(self, make_service, model):
        service = make_service()

        response = service.SendCommand(
            linuxcnc_pb2.LinuxCNCCommand(home=linuxcnc_pb2.HomeCommand(joint=-1)), aborting_context()
        )

        assert response.status == linuxcnc_pb2.RCS_DONE
        assert service._command_channel.sent[-1][0] == "home"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="System V semaphores read through Linux's semctl")
class TestSemaphoreValue:
    def test_reads_a_real_semaphore(self):
        import ctypes
        import random
        from linuxcnc_grpc import linuxcnc_instance

        c_library = ctypes.CDLL(None, use_errno=True)
        ipc_create, ipc_remove, set_value = 0o1000, 0, 16
        semaphore_key = random.randint(0x10000000, 0x7FFFFFFF)
        semaphore_id = c_library.semget(semaphore_key, 1, ipc_create | 0o600)
        assert semaphore_id >= 0
        try:
            assert c_library.semctl(semaphore_id, 0, set_value, 1) == 0
            assert linuxcnc_instance.semaphore_value(semaphore_key) == 1
            assert c_library.semctl(semaphore_id, 0, set_value, 0) == 0
            assert linuxcnc_instance.semaphore_value(semaphore_key) == 0
        finally:
            c_library.semctl(semaphore_id, 0, ipc_remove)

    def test_no_such_semaphore(self):
        from linuxcnc_grpc import linuxcnc_instance

        assert linuxcnc_instance.semaphore_value(0x7EADBEEF) is None


def test_semaphore_value_is_unknown_outside_linux(monkeypatch):
    from linuxcnc_grpc import linuxcnc_instance

    monkeypatch.setattr(linuxcnc_instance.sys, "platform", "darwin")

    assert linuxcnc_instance.semaphore_value(1002) is None
