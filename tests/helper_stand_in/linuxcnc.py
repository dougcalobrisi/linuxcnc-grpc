"""
Stand-in for the ``linuxcnc`` module, for the command helper process only.

The tests start the real helper script (command_helper_process.py) with
this directory first on PYTHONPATH, so the helper imports this file instead
of LinuxCNC's module and the tests need no LinuxCNC. The test process never
imports it.

The directory named by STAND_IN_LINUXCNC_DIRECTORY holds what a test uses
to steer and observe the helper:

* ``behaviour.json``: ``{"<method name>": "<behaviour>"}``, read again on
  every call. ``"*"`` names every method without an entry of its own, and
  ``"stat.poll"`` the connection check made at startup. Behaviours:
  ``write_fails`` (return normally, serial unchanged, as LinuxCNC does when
  its write fails), ``raise_linuxcnc_error``, ``raise_value_error``,
  ``print_to_stdout`` (write noise to descriptor 1, then succeed),
  ``block`` (see below) and ``no_serial`` (only under ``"command"``: the
  command object has no ``serial`` attribute, like old bindings). Under
  ``"command"`` also ``raise_linuxcnc_error``: creating the command object
  raises (LinuxCNC's module does not do that when LinuxCNC is down, measured;
  the stand-in offers it for a broken channel). Under ``"stat.poll"`` also
  ``fails_after_the_first_poll``: the first poll in the process succeeds
  and every later one raises SystemError, which is what LinuxCNC's module
  does when its first poll came before the tool table memory existed; and
  ``hang``: the poll never returns, as a read of a status buffer whose
  semaphore is held would not with a long read timeout.
* ``polls.log``: one line with the process id for every stat poll, so a
  test can see whether a helper checked the status before it was ready.
* ``calls.log``: one JSON line ``[process id, method, arguments]`` per call.
* ``destroyed.log``: one line with the process id and "stat" or "command"
  whenever such an object is destroyed. The real ones' destructors can
  remove a semaphore LinuxCNC needs, so no process of this software may let
  them run (see command_helper_process).
* ``nml_files.log``: one line ``<process id> <kind> <nmlfile>`` for every
  stat and command object created, with the module's ``nmlfile`` at that
  moment, so a test can see which NML file a child process used.
* ``serial``: the last serial handed out. Like LinuxCNC's, the counter is
  shared by every command object, so it goes on across helper restarts.
* ``entered`` and ``release``: two FIFOs for ``block``. The call writes its
  method name to ``entered`` and then waits for a line on ``release``:
  ``go`` lets it succeed, ``exit`` ends the process without a reply.
"""

import json
import os
import time

CONTROL_DIRECTORY = os.environ["STAND_IN_LINUXCNC_DIRECTORY"]
FIRST_SERIAL = 101
# As in LinuxCNC's module: the file every channel is opened with, which a
# program may change before it creates one.
nmlfile = "/usr/share/linuxcnc/linuxcnc.nml"


class error(Exception):
    pass


def _behaviour_of(name: str) -> str:
    try:
        with open(os.path.join(CONTROL_DIRECTORY, "behaviour.json")) as behaviour_file:
            behaviours = json.load(behaviour_file)
    except FileNotFoundError:
        return ""
    return behaviours.get(name, behaviours.get("*", "") if "." not in name else "")


def _next_serial() -> int:
    serial_path = os.path.join(CONTROL_DIRECTORY, "serial")
    try:
        with open(serial_path) as serial_file:
            serial = int(serial_file.read()) + 1
    except FileNotFoundError:
        serial = FIRST_SERIAL
    with open(serial_path, "w") as serial_file:
        serial_file.write(str(serial))
    return serial


_polls_in_this_process = 0


def _log_destroyed(kind: str) -> None:
    with open(os.path.join(CONTROL_DIRECTORY, "destroyed.log"), "a") as destroyed_log:
        destroyed_log.write(f"{os.getpid()} {kind}\n")


def _log_nml_file(kind: str) -> None:
    with open(os.path.join(CONTROL_DIRECTORY, "nml_files.log"), "a") as nml_file_log:
        nml_file_log.write(f"{os.getpid()} {kind} {nmlfile}\n")


class stat:
    def __init__(self):
        _log_nml_file("stat")

    def __del__(self):
        _log_destroyed("stat")

    def poll(self):
        global _polls_in_this_process
        _polls_in_this_process += 1
        with open(os.path.join(CONTROL_DIRECTORY, "polls.log"), "a") as poll_log:
            poll_log.write(f"{os.getpid()}\n")
        behaviour = _behaviour_of("stat.poll")
        if behaviour == "hang":
            while True:
                time.sleep(3600)
        if behaviour == "raise_linuxcnc_error":
            raise error("emcStatusBuffer invalid err=3")
        if behaviour == "fails_after_the_first_poll" and _polls_in_this_process > 1:
            raise SystemError("error return without exception set")


class command:
    def __init__(self):
        _log_nml_file("command")
        if _behaviour_of("command") == "raise_linuxcnc_error":
            raise error("new RCS_CMD_CHANNEL failed")
        if _behaviour_of("command") != "no_serial":
            self.serial = 0

    def __del__(self):
        _log_destroyed("command")

    def __getattr__(self, method_name):
        if method_name.startswith("_") or method_name == "serial":
            raise AttributeError(method_name)

        def method(*arguments):
            with open(os.path.join(CONTROL_DIRECTORY, "calls.log"), "a") as call_log:
                call_log.write(json.dumps([os.getpid(), method_name, list(arguments)]) + "\n")
            behaviour = _behaviour_of(method_name)
            if behaviour == "block":
                with open(os.path.join(CONTROL_DIRECTORY, "entered"), "w") as entered:
                    entered.write(method_name + "\n")
                with open(os.path.join(CONTROL_DIRECTORY, "release")) as release:
                    if release.readline().strip() == "exit":
                        os._exit(3)
            elif behaviour == "print_to_stdout":
                os.write(1, b"noise from a C library\n")
            elif behaviour == "raise_linuxcnc_error":
                raise error(f"{method_name} failed in LinuxCNC")
            elif behaviour == "raise_value_error":
                raise ValueError(f"{method_name}: bad argument")
            elif behaviour == "write_fails":
                return
            if hasattr(self, "serial"):
                self.serial = _next_serial()

        return method
