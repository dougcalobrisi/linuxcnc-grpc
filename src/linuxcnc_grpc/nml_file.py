"""
LinuxCNC's NML file: reading it, and the private copy this server reads
LinuxCNC through.

LinuxCNC's status, command and error buffers are shared memory guarded by
a System V semaphore that readers take too. The NML file gives each
process a timeout for that semaphore, field 8 of its ``P`` line; the
linuxcnc Python module opens its channels as process ``xemc``, which the
stock file gives 10.0 s. If LinuxCNC's task is stopped while it holds the
status buffer's semaphore, every status read waits out that timeout, and
the module holds the interpreter lock while it waits, so the whole server
stood still for 10 s at a time (measured on the 2.9.4 simulator: 1.5 to
2.0 % of the task's SIGSTOPs land there).

So before any channel is created, the server writes a copy of the NML file
in which process ``xemc`` reads ``emcStatus`` and ``emcError`` with a short
timeout (DEFAULT_STATUS_READ_TIMEOUT unless configured), and points
``linuxcnc.nmlfile`` at it. The command helper and the reachability probe
are given the copy's path. Nothing else in the file changes, so the server
attaches to exactly the buffers and keys it would without the copy.

Nothing here imports ``linuxcnc``; the module is passed in.
"""

import atexit
import logging
import math
import os
import re
import secrets
import shutil
import stat as stat_module
import tempfile
import threading
from typing import Iterator, NamedTuple

logger = logging.getLogger(__name__)

# How long a status or error read waits for the buffer's semaphore, unless
# the server is told otherwise (--status-read-timeout). A healthy simulator
# never held it longer than 36 ms (10 minutes of polling at about 500 reads
# a second, also with a CPU hog running; not measured on controller
# hardware); a task stopped while it holds it holds it for as long as it is
# stopped. With this value a read that cannot get the semaphore returns
# after 0.10 s (measured).
DEFAULT_STATUS_READ_TIMEOUT = 0.1  # seconds
STATUS_READ_TIMEOUT = DEFAULT_STATUS_READ_TIMEOUT
# The values accepted. LinuxCNC splits the timeout into whole seconds (a C
# long) and a fraction for semtimedop (_sem.c), so a very large value
# overflows and a tiny one becomes no wait at all; outside this range the
# setting is refused.
MIN_STATUS_READ_TIMEOUT = 0.01  # seconds
MAX_STATUS_READ_TIMEOUT = 3600.0  # seconds
# The process name the linuxcnc module opens its channels as (emcmodule.cc).
LINUXCNC_MODULE_PROCESS_NAME = "xemc"
# The name LinuxCNC's reader falls back to when a process has no line for a
# buffer (cms_cfg.cc:365-405): first "P <process> default", then
# "P default default".
DEFAULT_NAME = "default"
# The buffers whose reader timeout the copy shortens. emcCommand keeps its
# timeout: a command write waits for the command buffer's semaphore that
# long, so a stop sent during a short hold still goes out once the task
# lets go, and only the command helper process waits there, not the server.
SHORTENED_TIMEOUT_BUFFERS = ("emcStatus", "emcError")
STATUS_BUFFER_NAME = "emcStatus"
# The only process type whose timeout is a semaphore wait. For REMOTE (and
# AUTO, which can turn out remote) the field is a network timeout.
LOCAL_PROCESS_TYPE = "LOCAL"
# The 0-based word of a P line that holds the timeout (cms.cc reads word[7]).
PROCESS_LINE_TIMEOUT_WORD = 7
# LinuxCNC's reader (cms_cfg.cc) skips a line shorter than this. It reads
# with fgets(line, LINELEN, fp), LINELEN being 255 (emc/linuxcnc.h), so one
# read returns at most 254 bytes: a longer line is read in pieces of that
# many bytes, and each piece is a line of its own. Nothing is skipped for
# being long (the length check after the read only prints an error, and
# separate_words' limit in rcs_print.cc is never reached). Both are C string
# lengths (strlen), so bytes, not characters: see encoded_length.
MIN_CONFIG_LINE_LENGTH = 3
MAX_CONFIG_LINE_LENGTH = 254
# How this module reads and writes NML files: the bytes LinuxCNC sees are
# the text encoded this way (a byte that is not UTF-8 round-trips as a
# surrogate).
NML_FILE_ENCODING = "utf-8"
NML_FILE_ERRORS = "surrogateescape"
# Lines end at a line feed only, as fgets reads them (cms_cfg.cc): every
# other character, a carriage return included, is part of its line. The
# file is opened with this newline argument so that Python does not turn
# "\r\n" or a lone "\r" into "\n" on the way in or out.
NML_FILE_NEWLINE = ""
# The characters LinuxCNC splits words at (strtok in separate_words).
_WORD_PATTERN = re.compile(r"[^ \t\r\n]+")
# The copy's name inside its private directory.
PRIVATE_NML_FILE_NAME = "linuxcnc.nml"
PRIVATE_DIRECTORY_PREFIX = "linuxcnc-grpc-nml-"
# The variable LinuxCNC's launcher exports to every program it starts with
# the INI file it runs (scripts/linuxcnc: export INI_FILE_NAME="$INIFILE").
INI_FILE_ENVIRONMENT_VARIABLE = "INI_FILE_NAME"


def checked_status_read_timeout(timeout):
    """
    The timeout if it is None ("off": LinuxCNC's own NML file) or a number of
    seconds from MIN_STATUS_READ_TIMEOUT to MAX_STATUS_READ_TIMEOUT; raises
    ValueError otherwise.
    """
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError(f"the status read timeout must be a number of seconds, got {timeout!r}")
    if not math.isfinite(timeout) or not (
        MIN_STATUS_READ_TIMEOUT <= timeout <= MAX_STATUS_READ_TIMEOUT
    ):
        raise ValueError(
            f"the status read timeout must be from {MIN_STATUS_READ_TIMEOUT:g} to "
            f"{MAX_STATUS_READ_TIMEOUT:g} seconds, got {timeout!r}"
        )
    return float(timeout)


def encoded_length(text: str) -> int:
    """
    The length of text in bytes as written to (and read from) an NML file,
    which is what LinuxCNC's limits count: a character like "é" is two.
    """
    return len(text.encode(NML_FILE_ENCODING, NML_FILE_ERRORS))


def file_lines(nml_text: str) -> list[str]:
    """
    The lines of an NML text as LinuxCNC's fgets reads them, each with its
    line ending: split at line feeds only. A carriage return, form feed,
    vertical tab, U+0085, U+2028 and the like stay inside their line
    (str.splitlines would break there, LinuxCNC does not). The lines joined
    give the text back unchanged; a last line without a line feed stays so.
    """
    pieces = nml_text.split("\n")
    lines = [piece + "\n" for piece in pieces[:-1]]
    if pieces[-1]:
        lines.append(pieces[-1])
    return lines


def read_pieces(line_text: str) -> list[str]:
    """
    One line of file_lines as LinuxCNC's fgets reads it: whole if it is at
    most MAX_CONFIG_LINE_LENGTH bytes, line ending included, else in pieces
    of that many bytes (the last one shorter), each read as a line of its
    own. A piece may end inside a multibyte character; its bytes are kept
    (as surrogates), so the pieces joined give the line back.
    """
    line_bytes = line_text.encode(NML_FILE_ENCODING, NML_FILE_ERRORS)
    if len(line_bytes) <= MAX_CONFIG_LINE_LENGTH:
        return [line_text]
    return [
        line_bytes[start:start + MAX_CONFIG_LINE_LENGTH].decode(NML_FILE_ENCODING, NML_FILE_ERRORS)
        for start in range(0, len(line_bytes), MAX_CONFIG_LINE_LENGTH)
    ]


def has_a_piece_linuxcnc_joins(nml_text: str) -> bool:
    """
    True if a line is read in pieces (read_pieces) and a piece other than
    the last ends in a backslash: LinuxCNC then reads on into the same
    buffer, over the byte before the backslash, and what it makes of that
    is not modelled here.
    """
    return any(
        piece.endswith("\\")
        for line_text in file_lines(nml_text)
        for piece in read_pieces(line_text)[:-1]
    )


class ConfigLine(NamedTuple):
    """One line LinuxCNC's NML reader looks at."""

    position: int  # index among all the file's lines (file_lines)
    text: str  # with its line ending, if it has one (a piece other than the last has none)
    words: list[str]
    # False for a piece of a line LinuxCNC reads in pieces (read_pieces):
    # such a line cannot be changed without changing how it is split.
    whole_line: bool = True


def config_lines(nml_text: str) -> Iterator[ConfigLine]:
    """
    The lines of an NML file that LinuxCNC's reader considers, in order.

    As cms_cfg.cc (2.8 and 2.9): lines end at line feeds only
    (file_lines), and a line longer than 254 bytes is read in pieces, each
    a line of its own (read_pieces); a line shorter than 3 bytes, one that
    starts with "#" or white space and one with fewer than 4 words are
    skipped (lengths are counted in bytes, as LinuxCNC's strlen does, see
    encoded_length); words are separated by spaces, tabs, carriage returns
    and line feeds. That reader joins a line with the next only when the
    last character it read is a backslash; fgets keeps the line feed, so a
    backslash before a line break does not continue a line. A piece of a
    long line that ends in a backslash does: that is not modelled here
    (has_a_piece_linuxcnc_joins), and lines are not joined.
    """
    for position, line_text in enumerate(file_lines(nml_text)):
        pieces = read_pieces(line_text)
        for piece in pieces:
            if encoded_length(piece) < MIN_CONFIG_LINE_LENGTH:
                continue
            if piece[0] in "# \t\r\n":
                continue
            words = _WORD_PATTERN.findall(piece)
            if len(words) < 4:
                continue
            yield ConfigLine(position, piece, words, whole_line=len(pieces) == 1)


def buffer_keys(nml_text: str) -> dict[str, int]:
    """
    The shared memory key of every SHMEM buffer an NML text names.

    A buffer line reads ``B <name> <type> <host> <size> <neutral> <rpc>
    <buffer number> <max processes> <key> ...``, for example ``B emcStatus
    SHMEM localhost 20480 0 0 2 16 1002 TCP=5005 xdr``. As in LinuxCNC the
    first line for a name is the one used, and the type is compared without
    regard to case. A buffer whose line has no number for a key is left out.
    """
    keys: dict[str, int] = {}
    seen_names: set[str] = set()
    for config_line in config_lines(nml_text):
        words = config_line.words
        if config_line.text[0] != "B" or words[1] in seen_names:
            continue
        seen_names.add(words[1])
        if len(words) >= 10 and words[2].upper() == "SHMEM":
            try:
                keys[words[1]] = int(words[9])
            except ValueError:
                continue
    return keys


def process_line(nml_text: str, process_name: str, buffer_name: str) -> ConfigLine | None:
    """The first P line for exactly this process and buffer, or None."""
    for config_line in config_lines(nml_text):
        words = config_line.words
        if config_line.text[0] == "P" and words[1] == process_name and words[2] == buffer_name:
            return config_line
    return None


def resolved_process_line(
    nml_text: str, process_name: str, buffer_name: str
) -> tuple[ConfigLine, bool] | None:
    """
    The P line LinuxCNC uses for a process and a buffer, and whether it is
    the process's own line for that buffer (True) or a fallback (False).

    As cms_cfg.cc:365-405: the first ``P <process> <buffer>`` line, else the
    first ``P <process> default``, else the first ``P default default``.
    """
    own_line = process_line(nml_text, process_name, buffer_name)
    if own_line is not None:
        return own_line, True
    for fallback_process, fallback_buffer in (
        (process_name, DEFAULT_NAME), (DEFAULT_NAME, DEFAULT_NAME)
    ):
        fallback_line = process_line(nml_text, fallback_process, fallback_buffer)
        if fallback_line is not None:
            return fallback_line, False
    return None


class ShortenedNml(NamedTuple):
    """The copy's text, and the buffers it could not protect, with why."""

    text: str
    unprotected: dict[str, str]


def _with_timeout_word(found_line: ConfigLine, timeout: float) -> str | None:
    """
    The line with its timeout word set to ``timeout``, or None if LinuxCNC
    would read the result in pieces (longer than MAX_CONFIG_LINE_LENGTH).

    Only the timeout word changes, unless the new word makes the line too
    long: then the words are joined by single spaces (LinuxCNC splits a
    line into the same words either way) and the line ending is kept.
    """
    new_timeout_word = f"{timeout:g}"
    word_spans = [match.span() for match in _WORD_PATTERN.finditer(found_line.text)]
    start, end = word_spans[PROCESS_LINE_TIMEOUT_WORD]
    new_line = found_line.text[:start] + new_timeout_word + found_line.text[end:]
    if encoded_length(new_line) <= MAX_CONFIG_LINE_LENGTH:
        return new_line
    new_words = list(found_line.words)
    new_words[PROCESS_LINE_TIMEOUT_WORD] = new_timeout_word
    line_ending = found_line.text[len(found_line.text.rstrip("\r\n")):]
    collapsed_line = " ".join(new_words) + line_ending
    if encoded_length(collapsed_line) <= MAX_CONFIG_LINE_LENGTH:
        return collapsed_line
    return None


def with_short_reader_timeouts(nml_text: str, timeout: float = DEFAULT_STATUS_READ_TIMEOUT) -> ShortenedNml:
    """
    The NML text with process xemc's read timeout for the status and error
    buffers set to ``timeout``, every other character unchanged.

    For each buffer the line LinuxCNC would use is found as LinuxCNC finds
    it (resolved_process_line). The process's own line has its timeout word
    changed in place. A fallback line (``P xemc default`` or ``P default
    default``) is left alone, and an explicit ``P xemc <buffer>`` line made
    from it, with the short timeout, is added at the end: LinuxCNC looks for
    the process's own line in the whole file before it falls back, so the
    added line is the one it uses, for this buffer only. A line whose
    process type is not LOCAL is left alone: its timeout is a network
    timeout, and the buffer is reported in ``unprotected``.

    LinuxCNC reads a line longer than MAX_CONFIG_LINE_LENGTH bytes (encoded
    as the file is written, see encoded_length) in pieces, each a line of
    its own, so a changed line must fit. A changed own line that would be
    too long has its white space between words reduced to single spaces; if
    it is still too long, or an added line would be, the buffer keeps its
    line and is reported in ``unprotected``. So is a buffer whose own line
    LinuxCNC already reads in pieces: changing it would change the pieces.
    A file with a piece LinuxCNC joins with the next read
    (has_a_piece_linuxcnc_joins) is not copied at all (ValueError).

    Raises ValueError if the status buffer has no usable line at all (the
    linuxcnc module could not open its status channel with this file) or
    could not be protected, since a copy would then change nothing that
    matters.
    """
    if has_a_piece_linuxcnc_joins(nml_text):
        raise ValueError(
            f"a line longer than the {MAX_CONFIG_LINE_LENGTH} bytes LinuxCNC reads at once "
            "has a piece ending in a backslash, which LinuxCNC joins with the next read"
        )
    output_lines = file_lines(nml_text)
    added_lines: list[str] = []
    unprotected: dict[str, str] = {}
    for buffer_name in SHORTENED_TIMEOUT_BUFFERS:
        resolved = resolved_process_line(nml_text, LINUXCNC_MODULE_PROCESS_NAME, buffer_name)
        if resolved is None:
            unprotected[buffer_name] = f"no P line for process {LINUXCNC_MODULE_PROCESS_NAME}"
            continue
        found_line, is_own_line = resolved
        words = found_line.words
        if len(words) <= PROCESS_LINE_TIMEOUT_WORD:
            unprotected[buffer_name] = f"its P line has no timeout ({found_line.text.strip()!r})"
            continue
        if words[3].upper() != LOCAL_PROCESS_TYPE:
            unprotected[buffer_name] = (
                f"it is read as process type {words[3]} ({found_line.text.strip()!r}), "
                "where the timeout is a network timeout"
            )
            continue
        too_long_reason = (
            f"its P line would be longer than the {MAX_CONFIG_LINE_LENGTH} bytes "
            f"LinuxCNC reads at once with the timeout {timeout:g} ({found_line.text.strip()!r})"
        )
        if is_own_line:
            if not found_line.whole_line:
                unprotected[buffer_name] = (
                    f"its P line is longer than the {MAX_CONFIG_LINE_LENGTH} bytes LinuxCNC "
                    f"reads at once, so LinuxCNC reads it in pieces ({found_line.text.strip()!r})"
                )
                continue
            new_line = _with_timeout_word(found_line, timeout)
            if new_line is None:
                # Left as it is: LinuxCNC would read a longer line in
                # pieces, and the timeout word could end up in another one.
                unprotected[buffer_name] = too_long_reason
                continue
            output_lines[found_line.position] = new_line
        else:
            new_words = [words[0], LINUXCNC_MODULE_PROCESS_NAME, buffer_name] + words[3:]
            new_words[PROCESS_LINE_TIMEOUT_WORD] = f"{timeout:g}"
            added_line = " ".join(new_words) + "\n"
            if encoded_length(added_line) > MAX_CONFIG_LINE_LENGTH:
                unprotected[buffer_name] = too_long_reason
                continue
            added_lines.append(added_line)
    if STATUS_BUFFER_NAME in unprotected:
        raise ValueError(
            f"the status buffer cannot be given a short timeout: {unprotected[STATUS_BUFFER_NAME]}"
        )
    if added_lines:
        added_block = [
            f"# Added by linuxcnc-grpc: process {LINUXCNC_MODULE_PROCESS_NAME}'s own lines, "
            "made from the line LinuxCNC would otherwise use\n"
        ] + added_lines
        if output_lines and not output_lines[-1].endswith("\n"):
            # Before a last line without a line ending, which stays as it
            # is: a line feed added to it could make it too long for
            # LinuxCNC. Where the added lines are does not matter.
            output_lines[-1:-1] = added_block
        else:
            output_lines.extend(added_block)
    shortened_text = "".join(output_lines)
    # Read back as LinuxCNC reads it: every buffer not reported unprotected
    # must now be read through xemc's own line with the short timeout.
    for buffer_name in SHORTENED_TIMEOUT_BUFFERS:
        if buffer_name in unprotected:
            continue
        resolved = resolved_process_line(shortened_text, LINUXCNC_MODULE_PROCESS_NAME, buffer_name)
        if (
            resolved is None
            or not resolved[1]
            or resolved[0].words[PROCESS_LINE_TIMEOUT_WORD] != f"{timeout:g}"
        ):
            if buffer_name == STATUS_BUFFER_NAME:
                raise ValueError(
                    "the status buffer cannot be given a short timeout: the copy's line for "
                    "it is not read as intended"
                )
            unprotected[buffer_name] = "the copy's line for it is not read as intended"
    return ShortenedNml(shortened_text, unprotected)


def nml_files_named_in_ini(ini_path: str) -> list[str]:
    """
    The NML files an INI file names, as LinuxCNC's start script looks them up.

    The script reads ``[LINUXCNC] NML_FILE``, then ``[EMC] NML_FILE``. A
    relative name is relative to the INI file's directory (the script runs
    from there; axis.py joins it with that directory). Returns an empty list
    if the file cannot be read.
    """
    named_files: dict[str, str] = {}
    current_section = ""
    try:
        with open(ini_path) as ini_file:
            for ini_line in ini_file:
                stripped_line = ini_line.strip()
                if stripped_line.startswith("[") and "]" in stripped_line:
                    current_section = stripped_line[1:stripped_line.index("]")].strip()
                    continue
                if current_section not in ("LINUXCNC", "EMC") or "=" not in stripped_line:
                    continue
                variable_name, _, value = stripped_line.partition("=")
                if variable_name.strip() == "NML_FILE" and value.strip():
                    # The first assignment in a section is the one used.
                    named_files.setdefault(current_section, value.strip())
    except (OSError, UnicodeDecodeError):
        return []
    ini_directory = os.path.dirname(ini_path)
    return [
        os.path.join(ini_directory, named_files[section])
        for section in ("LINUXCNC", "EMC")
        if section in named_files
    ]


class PrivateNmlFile(NamedTuple):
    """A copy this process reads LinuxCNC through, and what it came from."""

    source_path: str  # LinuxCNC's file the copy was made from
    path: str  # the copy
    text: str  # the copy's content, kept to write a fresh copy if needed
    timeout: float


# Every copy made in this process, by path, and the newest. Guarded by
# _private_file_lock. Each stays registered until the process exits: a
# helper or probe started later may still be given its path, and
# ensure_present then hands out a fresh one if it is no longer safe.
_private_file: PrivateNmlFile | None = None
_private_files_by_path: dict[str, PrivateNmlFile] = {}
# A copy that replaced another one (old path -> new path).
_replacement_paths: dict[str, str] = {}
# The linuxcnc module whose nmlfile points at a copy, to point it at a
# replacement too.
_linuxcnc_module = None
_private_file_lock = threading.Lock()
_fallback_warning_logged = False


def _source_nml_file(linuxcnc_module) -> tuple[str | None, str]:
    """
    The NML file to copy, and where that choice came from.

    The INI file LinuxCNC's launcher exports (INI_FILE_NAME) wins when it is
    set, readable and names an NML file that exists: that is the file
    LinuxCNC's own processes use. Otherwise the linuxcnc module's nmlfile.
    """
    ini_path = os.environ.get(INI_FILE_ENVIRONMENT_VARIABLE)
    if ini_path:
        named_files = nml_files_named_in_ini(ini_path)
        if named_files and os.path.isfile(named_files[0]):
            return named_files[0], f"the INI file {ini_path} ({INI_FILE_ENVIRONMENT_VARIABLE})"
        if named_files:
            logger.warning(
                f"The INI file {ini_path} ({INI_FILE_ENVIRONMENT_VARIABLE}) names the NML file "
                f"{named_files[0]}, which does not exist; using the linuxcnc module's nmlfile"
            )
    module_path = getattr(linuxcnc_module, "nmlfile", None)
    return (module_path if isinstance(module_path, str) and module_path else None,
            "the linuxcnc module's nmlfile")


def use_private_nml_file(
    linuxcnc_module, timeout: float = DEFAULT_STATUS_READ_TIMEOUT
) -> str | None:
    """
    Point ``linuxcnc_module.nmlfile`` at a private copy of LinuxCNC's NML
    file with the given status and error read timeout (see the module
    docstring), and return the copy's path. Call before the process creates
    any channel.

    The file copied is the one the INI file in INI_FILE_NAME names, else the
    module's nmlfile (_source_nml_file). Called again while ``nmlfile``
    names a copy with the same timeout, this returns that copy (checked by
    ensure_present); a copy of a copy is never made.

    Returns None, after one warning per process, if the file cannot be
    read, its status buffer cannot be protected, or the copy cannot be
    written; ``nmlfile`` is then left as it was, so LinuxCNC's own file and
    its timeouts are used.
    """
    global _private_file, _fallback_warning_logged, _linuxcnc_module
    timeout = checked_status_read_timeout(timeout)
    if timeout is None:
        raise ValueError("no copy is made without a status read timeout")
    with _private_file_lock:
        configured_path = getattr(linuxcnc_module, "nmlfile", None)
        existing_private_file = (
            _private_files_by_path.get(configured_path) if isinstance(configured_path, str) else None
        )
        if existing_private_file is not None and existing_private_file.timeout == timeout:
            _linuxcnc_module = linuxcnc_module
            return _ensure_present_locked(existing_private_file.path)
        if existing_private_file is not None:
            source_path, source_description = existing_private_file.source_path, "the copy's source"
        else:
            source_path, source_description = _source_nml_file(linuxcnc_module)
        try:
            if source_path is None:
                raise ValueError(f"no NML file is named ({configured_path!r})")
            with open(
                source_path,
                encoding=NML_FILE_ENCODING,
                errors=NML_FILE_ERRORS,
                newline=NML_FILE_NEWLINE,
            ) as source_file:
                source_text = source_file.read()
            shortened = with_short_reader_timeouts(source_text, timeout)
            new_private_file = _write_fresh_copy(source_path, shortened.text, timeout)
        except (OSError, ValueError) as copy_error:
            if not _fallback_warning_logged:
                _fallback_warning_logged = True
                logger.warning(
                    f"Could not make a copy of LinuxCNC's NML file ({copy_error}); using "
                    f"LinuxCNC's own file ({source_path!r}) and its reader timeouts. If "
                    "LinuxCNC's task is stopped while it holds the status buffer, each "
                    "status read then stalls the whole server for that file's timeout "
                    "(10 s in LinuxCNC's stock file)"
                )
            return None
        for buffer_name, reason in shortened.unprotected.items():
            logger.warning(
                f"LinuxCNC's {buffer_name} buffer keeps LinuxCNC's own read timeout: {reason}"
            )
        _private_file = new_private_file
        _linuxcnc_module = linuxcnc_module
        linuxcnc_module.nmlfile = new_private_file.path
        logger.info(
            f"Reading LinuxCNC through {new_private_file.path}, a copy of {source_path} "
            f"(from {source_description}) in which the status and error reads wait at "
            f"most {timeout:g} s"
        )
        return new_private_file.path


def private_nml_file_path() -> str | None:
    """The path of this process's newest copy, or None if there is none."""
    private_file = _private_file
    return private_file.path if private_file is not None else None


def source_nml_file_path(linuxcnc_module) -> str | None:
    """
    The NML file LinuxCNC's buffers are described by, as this process sees
    them: the file the copy was made from, else the module's ``nmlfile``.
    """
    configured_path = getattr(linuxcnc_module, "nmlfile", None)
    if not isinstance(configured_path, str):
        return None
    private_file = _private_files_by_path.get(configured_path)
    return private_file.source_path if private_file is not None else configured_path


def ensure_present(nml_file_path: str | None) -> str | None:
    """
    The path to give the next channel or child process in place of
    ``nml_file_path``: the same path if it is one of this process's copies
    and still safe to use, else a fresh copy's path. Any other path (or
    None) is returned unchanged.

    Safe means: the directory is a real directory (not a link) owned by
    this user with no access for anyone else, and the file a regular file
    owned by this user, readable only by it. A copy or directory that has
    gone (a clean-up of the temporary directory) or looks different is
    never repaired or reused under its name: someone else may have put it
    there, and an NML file decides which buffers, keys and even remote
    hosts the server attaches to. A fresh private directory and copy are
    made instead, and ``linuxcnc.nmlfile`` is pointed at it if it named the
    old copy. Called before every channel is created and every child
    process is started: LinuxCNC reads the file each time it opens a
    channel. Never raises: if no fresh copy can be written, the old path is
    returned and the channel fails as LinuxCNC's own reader reports it.
    """
    if not nml_file_path or (
        nml_file_path not in _private_files_by_path and nml_file_path not in _replacement_paths
    ):
        return nml_file_path
    with _private_file_lock:
        return _ensure_present_locked(nml_file_path)


def _ensure_present_locked(nml_file_path: str) -> str:
    global _private_file
    while nml_file_path in _replacement_paths:
        nml_file_path = _replacement_paths[nml_file_path]
    private_file = _private_files_by_path[nml_file_path]
    if _copy_is_safe(private_file.path):
        return private_file.path
    logger.warning(
        f"{private_file.path} has disappeared or is not the private copy any more; "
        "making a fresh copy in a new directory"
    )
    try:
        fresh_private_file = _write_fresh_copy(
            private_file.source_path, private_file.text, private_file.timeout
        )
    except OSError as write_error:
        logger.error(f"Could not make a fresh copy of the NML file: {write_error}")
        return private_file.path
    _replacement_paths[private_file.path] = fresh_private_file.path
    if _private_file is private_file:
        _private_file = fresh_private_file
    if _linuxcnc_module is not None and getattr(_linuxcnc_module, "nmlfile", None) == private_file.path:
        _linuxcnc_module.nmlfile = fresh_private_file.path
    return fresh_private_file.path


def _copy_is_safe(copy_path: str) -> bool:
    """Whether the copy and its directory are still exactly what this process made."""
    own_user = os.geteuid()
    try:
        directory_status = os.lstat(os.path.dirname(copy_path))
        file_status = os.lstat(copy_path)
    except OSError:
        return False
    return (
        stat_module.S_ISDIR(directory_status.st_mode)
        and directory_status.st_uid == own_user
        and directory_status.st_mode & 0o077 == 0
        and stat_module.S_ISREG(file_status.st_mode)
        and file_status.st_uid == own_user
        and file_status.st_mode & 0o077 == 0
    )


def _private_parent_directory() -> str | None:
    """
    Where to make the private directory: $XDG_RUNTIME_DIR when it is set and
    is this user's own directory, closed to others (as systemd makes it),
    else None (the system's temporary directory).
    """
    runtime_directory = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_directory:
        return None
    try:
        runtime_status = os.lstat(runtime_directory)
    except OSError:
        return None
    if (
        stat_module.S_ISDIR(runtime_status.st_mode)
        and runtime_status.st_uid == os.geteuid()
        and runtime_status.st_mode & 0o077 == 0
    ):
        return runtime_directory
    return None


def _write_fresh_copy(source_path: str, text: str, timeout: float) -> PrivateNmlFile:
    """
    Make a new private directory (mkdtemp: 0700, a name nobody else has) and
    write the copy there (0600, created exclusively), then register it.
    Caller holds _private_file_lock.
    """
    private_directory = tempfile.mkdtemp(
        prefix=PRIVATE_DIRECTORY_PREFIX, dir=_private_parent_directory()
    )
    copy_path = os.path.join(private_directory, PRIVATE_NML_FILE_NAME)
    try:
        file_descriptor = os.open(copy_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(
            file_descriptor,
            "w",
            encoding=NML_FILE_ENCODING,
            errors=NML_FILE_ERRORS,
            newline=NML_FILE_NEWLINE,
        ) as copy_file:
            copy_file.write(text)
    except BaseException:
        shutil.rmtree(private_directory, ignore_errors=True)
        raise
    if not _private_files_by_path:
        atexit.register(_remove_private_files)
    private_file = PrivateNmlFile(source_path=source_path, path=copy_path, text=text, timeout=timeout)
    _private_files_by_path[copy_path] = private_file
    return private_file


def _remove_private_files() -> None:
    """At exit: remove every copy's directory (LinuxCNC reads it only when a channel opens)."""
    for private_file in list(_private_files_by_path.values()):
        if _copy_is_safe(private_file.path):
            shutil.rmtree(os.path.dirname(private_file.path), ignore_errors=True)
