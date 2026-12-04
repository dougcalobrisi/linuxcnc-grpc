"""
The command helper: a child process that owns ``linuxcnc.command()``.

The server starts this file as a script (see command_helper.py) and never
imports it. A ``linuxcnc.command()`` method writes its message to LinuxCNC
and then waits, for up to 5 seconds and without releasing the interpreter
lock, until LinuxCNC's task has echoed it. Here that wait happens in a
process of its own, so it cannot stall the server's threads.

Arguments: ``--nml-file <path>`` names the server's private copy of
LinuxCNC's NML file (see nml_file), which ``linuxcnc.nmlfile`` is set to
before any channel is opened. In it, process xemc's status reads wait at
most 0.1 s for the status buffer, so the wait for the task's echo after a
write takes LinuxCNC's 5 s also when the task stopped while holding that
buffer (measured: 5.1 s; with the stock file 10 to 14 s).

``--without-status-check``: report ready as soon as the command channel is
open, without the status poll that normally proves the connection. The
server starts a helper this way for a stop, which must not wait for a
status read (the task may hold the status buffer). Creating the command
channel does not check that LinuxCNC runs: measured on the 2.9 simulator
with LinuxCNC shut down, the helper was ready in 28 ms, left no shared
memory or semaphore behind, and the E-stop it was given returned without
an error and with ``command.serial`` unchanged, which the server reports as
not written (the write was not taken). With LinuxCNC's task and server
killed (their shared memory left in place) the write was taken into the
dead queue and the call returned after LinuxCNC's 5 s wait.

Protocol: one JSON object per line.

* First line written: ``{"ready": true, "pid": 123, "serial": 42}`` once
  the command channel is open, or ``{"ready": false, "error": "..."}``
  (the process then exits with status 1). ``serial`` is ``command.serial``,
  or null when the bindings do not have it.
* Request, on stdin: ``{"id": 7, "method": "mode", "args": [3]}``.
* Started: ``{"id": 7, "started": true}``, written (and flushed) as soon
  as the request has been read and before the call into LinuxCNC begins.
  A helper killed before this line reached the pipe never began the call.
* Reply: ``{"id": 7, "ok": true, "serial": 43}``, or ``"ok": false`` with
  ``error_type``, ``is_linuxcnc_error`` and ``error``. ``serial`` is read
  after the call either way.

Replies go to the descriptor the process was started with as standard
output. Descriptor 1 itself is pointed at standard error before the
linuxcnc module is loaded, so nothing its C libraries print can land
between two replies.

The process ends when standard input reaches end of file, which is what it
sees when the server closes the pipe or dies. It ignores SIGTERM and
SIGINT: a signal sent to the server's whole process group or control group
must not end it in the middle of a write to LinuxCNC, and the server ends
it through the pipe anyway.

It always ends with os._exit, never through Python's normal exit. A normal
exit destroys the linuxcnc.command() object, and LinuxCNC's NML library
then removes the semaphore of the command buffer if this process is the
last one attached to that buffer's shared memory. After a LinuxCNC restart
that is exactly the case for a process still attached to the old,
removed buffer, while the restarted LinuxCNC uses the same semaphore (it
has the same key, and LinuxCNC's clean-up removes the shared memory but
not the semaphores). Measured on the 2.9.4 simulator: a process holding
the old command channel that ended normally left the restarted LinuxCNC
without semaphore 0x3e9, and no client could send it a command any more;
ended with SIGKILL, it left everything working.
"""

import json
import os
import signal
import sys


def _plain_int_or_none(value):
    """The value if it is a real int (not a bool), else None."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def main() -> None:
    for ignored_signal in (signal.SIGTERM, signal.SIGINT):
        signal.signal(ignored_signal, signal.SIG_IGN)

    # A script's own directory comes first on the module path. That is the
    # server package here, and none of its modules is meant to be found as
    # a top-level module by this process.
    script_directory = os.path.dirname(os.path.abspath(__file__))
    if sys.path and os.path.abspath(sys.path[0]) == script_directory:
        del sys.path[0]

    reply_stream = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)

    def send_reply(reply: dict) -> None:
        reply_stream.write(json.dumps(reply) + "\n")
        reply_stream.flush()

    def command_serial():
        return _plain_int_or_none(getattr(command, "serial", None))

    try:
        import linuxcnc

        # The server's private copy of the NML file (see nml_file), set
        # before the first channel exists: LinuxCNC reads the file when a
        # channel is created. Without the argument the module's own default.
        nml_file_path = _nml_file_argument(sys.argv[1:])
        if nml_file_path is not None:
            linuxcnc.nmlfile = nml_file_path

        # The poll is the connection check. A process in which it failed
        # can never connect later, so this one ends and is replaced. The
        # stat object is kept for the life of the process, which ends with
        # os._exit: destroying it could remove a semaphore LinuxCNC needs
        # (see the module docstring). Left out for a stop (see above).
        if WITHOUT_STATUS_CHECK_OPTION not in sys.argv[1:]:
            connection_check_status = linuxcnc.stat()
            connection_check_status.poll()
        command = linuxcnc.command()
    except BaseException as connect_error:
        send_reply(
            {"ready": False, "error": f"{type(connect_error).__name__}: {connect_error}"}
        )
        _exit_without_destroying_channels(1)

    send_reply({"ready": True, "pid": os.getpid(), "serial": command_serial()})

    request_stream = sys.stdin.buffer
    while True:
        request_line = request_stream.readline()
        if not request_line.endswith(b"\n"):
            # End of file. A line without its newline is a request the
            # server did not finish writing, and is not acted on.
            _exit_without_destroying_channels(0)
        request = json.loads(request_line)
        method_name = request["method"]
        # Before the call: the server bounds the wait for this line, and
        # knows, if it does not come, that LinuxCNC was given nothing.
        send_reply({"id": request["id"], "started": True})
        try:
            if method_name.startswith("_"):
                raise AttributeError(f"not a command method: {method_name}")
            getattr(command, method_name)(*request["args"])
            reply = {"ok": True}
        except Exception as call_error:
            reply = {
                "ok": False,
                "error_type": type(call_error).__name__,
                "is_linuxcnc_error": isinstance(call_error, linuxcnc.error),
                "error": str(call_error),
            }
        reply["id"] = request["id"]
        reply["serial"] = command_serial()
        send_reply(reply)


NML_FILE_OPTION = "--nml-file"
WITHOUT_STATUS_CHECK_OPTION = "--without-status-check"


def _nml_file_argument(arguments: list[str]) -> str | None:
    """The path given as ``--nml-file <path>``, or None."""
    if NML_FILE_OPTION in arguments:
        option_index = arguments.index(NML_FILE_OPTION)
        if option_index + 1 < len(arguments):
            return arguments[option_index + 1]
    return None


def _exit_without_destroying_channels(exit_status: int) -> None:
    """
    End the process at once, without running the destructors of the
    linuxcnc channels (see the module docstring). Replies are already
    flushed; standard error is flushed here.
    """
    try:
        sys.stderr.flush()
    except BaseException:
        pass
    os._exit(exit_status)


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        # Whatever went wrong, the channels must not be destroyed on the
        # way out either. The traceback goes to standard error first, if it
        # can: a standard error that fails (a closed pipe) must not stop the
        # exit. The exit is made inside this handler: the exception's
        # traceback keeps main()'s frame, and with it the channel objects,
        # alive only until the handler ends.
        try:
            import traceback

            traceback.print_exc()
        except BaseException:
            pass
        _exit_without_destroying_channels(1)
    finally:
        # main() never returns (it ends with os._exit); should it ever, the
        # process still ends here, with os._exit.
        _exit_without_destroying_channels(1)
