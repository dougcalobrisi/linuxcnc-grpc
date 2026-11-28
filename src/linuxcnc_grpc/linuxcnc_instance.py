"""
Telling whether the LinuxCNC this process is attached to still exists.

LinuxCNC keeps its status, command and error buffers, and HAL, in System V
shared memory segments. When LinuxCNC shuts down, or is restarted after a
crash, it removes those segments. A process that is still attached keeps
its mapping, so it goes on reading a status that nothing updates any more
(or a broken one), while a new LinuxCNC creates new segments under the same
keys. The linuxcnc module never reports this.

The kernel does report it. In /proc/self/maps every attached segment is a
mapping named ``/SYSV<key in hex>`` whose inode is the segment's id
(shmid). /proc/sysvipc/shm lists every segment that still exists; one that
was removed while processes were attached stays listed until the last one
detaches, with key 0 and the SHM_DEST bit (octal 1000) in its mode.

Everything here is a pure function of the files it is given, so it can be
tested with made-up file contents. Nothing here imports ``linuxcnc``.
"""

import logging
import os
from typing import Iterable, NamedTuple

logger = logging.getLogger(__name__)

PROCESS_MAPS_PATH = "/proc/self/maps"
SYSV_SEGMENTS_PATH = "/proc/sysvipc/shm"
# Set in a segment's mode once it has been removed (IPC_RMID) while still
# attached somewhere (include/linux/shm.h).
SHM_DEST = 0o1000
# What a mapping of a System V segment is called in /proc/<pid>/maps.
SYSV_MAPPING_PREFIX = "/SYSV"
# The NML buffer LinuxCNC's status channel reads.
STATUS_BUFFER_NAME = "emcStatus"
# HAL's and RTAPI's shared memory keys, fixed in LinuxCNC's sources
# (HAL_KEY in hal_priv.h, "HAL2"; RTAPI_KEY in the user-space RTAPI, "HHL4").
# The server process attaches both through its HAL component.
HAL_KEY = 0x48414C32
RTAPI_KEY = 0x48484C34
# The buffer keys of LinuxCNC's stock NML file (linuxcnc.nml: emcCommand,
# emcStatus, emcError, toolCmd, toolSts), used when no NML file can be read.
DEFAULT_NML_BUFFER_KEYS = {
    "emcCommand": 1001, "emcStatus": 1002, "emcError": 1003, "toolCmd": 1004, "toolSts": 1005,
}


# Whether a segment table of another IPC namespace has been logged already.
_foreign_segment_table_reported = False


class LinuxCNCSegmentKeys(NamedTuple):
    """
    The System V keys of LinuxCNC's shared memory, as far as they are known.

    certain_keys were read from the NML file, or are HAL's and RTAPI's
    fixed keys; guessed_keys are the stock NML keys, used when no NML file
    could be read. nml_file is the file the buffer keys came from, or None.
    """

    status_key: int | None
    certain_keys: frozenset
    guessed_keys: frozenset
    nml_file: str | None

    @property
    def keys(self) -> frozenset:
        return self.certain_keys | self.guessed_keys


class RemovedSegment(NamedTuple):
    """An attached LinuxCNC segment that was removed."""

    description: str
    # False when the segment's key is only a guess (DEFAULT_NML_BUFFER_KEYS).
    key_is_certain: bool


class SegmentEntry(NamedTuple):
    """One line of /proc/sysvipc/shm."""

    key: int
    mode: int


def attached_sysv_segments(maps_path: str = PROCESS_MAPS_PATH) -> dict[int, int]:
    """
    The System V segments a process has attached: shmid -> key at attach time.

    Reads a /proc/<pid>/maps file. Raises OSError if it cannot be read.
    Lines that are not a System V mapping are ignored, and so is one that
    cannot be parsed.
    """
    attached_segments: dict[int, int] = {}
    with open(maps_path) as maps_file:
        for mapping_line in maps_file:
            fields = mapping_line.split()
            # address perms offset device inode pathname [(deleted)]
            if len(fields) < 6 or not fields[5].startswith(SYSV_MAPPING_PREFIX):
                continue
            try:
                segment_key = int(fields[5][len(SYSV_MAPPING_PREFIX):], 16)
                segment_id = int(fields[4])
            except ValueError:
                continue
            attached_segments[segment_id] = segment_key
    return attached_segments


def read_segment_table(segments_path: str = SYSV_SEGMENTS_PATH) -> dict[int, SegmentEntry]:
    """
    Every System V segment that exists: shmid -> (key, mode).

    Reads /proc/sysvipc/shm, whose first line names the columns. The kernel
    prints the key as a signed decimal number and the mode in octal. Raises
    OSError if the file cannot be read, ValueError if it has no key, shmid
    or perms column.
    """
    with open(segments_path) as segments_file:
        lines = segments_file.read().splitlines()
    if not lines:
        raise ValueError(f"{segments_path} is empty")
    column_names = lines[0].split()
    key_column = column_names.index("key")
    id_column = column_names.index("shmid")
    mode_column = column_names.index("perms")
    segment_table: dict[int, SegmentEntry] = {}
    for segment_line in lines[1:]:
        fields = segment_line.split()
        try:
            segment_table[int(fields[id_column])] = SegmentEntry(
                # A key above 0x7fffffff is printed as a negative number.
                key=int(fields[key_column]) & 0xFFFFFFFF,
                mode=int(fields[mode_column], 8),
            )
        except (IndexError, ValueError):
            continue
    return segment_table


def nml_buffer_keys(nml_file_path: str) -> dict[str, int]:
    """
    The shared memory key of every SHMEM buffer an NML file names.

    A buffer line reads ``B <name> <type> <host> <size> <neutral> <rpc>
    <buffer number> <max processes> <key> ...``, for example ``B emcStatus
    SHMEM localhost 20480 0 0 2 16 1002 TCP=5005 xdr``. Returns an empty
    dict if the file cannot be read or names no such buffer; a line that
    cannot be parsed is left out.

    As LinuxCNC's own reader (cms_cfg.cc, 2.8 and 2.9): a line that starts
    with white space or "#" is skipped, and the type is compared without
    regard to case. That reader joins a line with the next only when the
    last character it read is a backslash; fgets keeps the newline, so a
    backslash before a line break does not continue a line there, and this
    reader does not join lines either.
    """
    buffer_keys: dict[str, int] = {}
    try:
        with open(nml_file_path) as nml_file:
            for buffer_line in nml_file:
                if not buffer_line or buffer_line[0] in " \t\r\n#":
                    continue
                fields = buffer_line.split()
                if len(fields) >= 10 and fields[0] == "B" and fields[2].upper() == "SHMEM":
                    try:
                        buffer_keys[fields[1]] = int(fields[9])
                    except ValueError:
                        continue
    except (OSError, UnicodeDecodeError):
        return {}
    return buffer_keys


def status_buffer_key(nml_file_path: str) -> int | None:
    """The status buffer's key in an NML file, or None (see nml_buffer_keys)."""
    return nml_buffer_keys(nml_file_path).get(STATUS_BUFFER_NAME)


def linuxcnc_segment_keys(nml_file_paths: Iterable) -> LinuxCNCSegmentKeys:
    """
    The keys of LinuxCNC's shared memory: every SHMEM buffer of the first
    of these NML files that names any (else DEFAULT_NML_BUFFER_KEYS), plus
    HAL_KEY and RTAPI_KEY. Only segments with these keys are LinuxCNC's;
    any other segment the process has attached belongs to something else.
    """
    for nml_file_path in nml_file_paths:
        if not isinstance(nml_file_path, str) or not nml_file_path:
            continue
        buffer_keys = nml_buffer_keys(nml_file_path)
        if buffer_keys:
            return LinuxCNCSegmentKeys(
                status_key=buffer_keys.get(STATUS_BUFFER_NAME),
                certain_keys=frozenset(buffer_keys.values()) | {HAL_KEY, RTAPI_KEY},
                guessed_keys=frozenset(),
                nml_file=nml_file_path,
            )
    return LinuxCNCSegmentKeys(
        status_key=DEFAULT_NML_BUFFER_KEYS[STATUS_BUFFER_NAME],
        certain_keys=frozenset({HAL_KEY, RTAPI_KEY}),
        guessed_keys=frozenset(DEFAULT_NML_BUFFER_KEYS.values()),
        nml_file=None,
    )


def nml_files_named_in_ini(ini_path: str) -> list[str]:
    """
    The NML files an INI file names, as LinuxCNC's start script looks them up.

    The script reads ``[LINUXCNC] NML_FILE``, then ``[EMC] NML_FILE``. A
    relative name is relative to the INI file's directory (the script runs
    from there). Returns an empty list if the file cannot be read.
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


def removed_segment_descriptions(
    attached_segments: dict[int, int],
    segment_table: dict[int, SegmentEntry],
    linuxcnc_keys: LinuxCNCSegmentKeys,
) -> list[RemovedSegment]:
    """
    Describe each attached LinuxCNC segment that belongs to a LinuxCNC that
    is gone, and whether its key is certain or only a guess.

    Only segments whose key at attach time is one of linuxcnc_keys.keys
    count: another library in the process may attach a keyed segment of
    its own and remove it, which says nothing about LinuxCNC. A segment
    counts as gone if it has been removed (key 0 or SHM_DEST in its mode),
    and the status buffer's segment also if another segment now has its
    key, which is what a new LinuxCNC creates. A segment the table does not
    list is not counted: an attached segment cannot disappear, so such a
    table does not describe this process's segments. Any one removed
    LinuxCNC segment is enough: a LinuxCNC that removed its segments has
    shut down. Returns an empty list when all is well.
    """
    status_key = linuxcnc_keys.status_key
    descriptions = []
    for segment_id, key_at_attach in sorted(attached_segments.items()):
        if key_at_attach not in linuxcnc_keys.keys:
            continue
        segment_name = f"key 0x{key_at_attach:08x}, shmid {segment_id}"
        if key_at_attach == status_key:
            segment_name = f"status buffer, {segment_name}"
        entry = segment_table.get(segment_id)
        if entry is None:
            # A segment cannot disappear while it is attached, so the table
            # is not this process's view (another IPC namespace, say). That
            # says nothing about LinuxCNC.
            continue
        if entry.key == 0 or entry.mode & SHM_DEST:
            descriptions.append(RemovedSegment(
                f"{segment_name}: removed", key_at_attach in linuxcnc_keys.certain_keys
            ))
    if status_key is not None:
        # Only attached segments the table lists: one it does not list says
        # nothing (see above), also not that the status segment was replaced.
        attached_status_ids = [
            segment_id for segment_id, key_at_attach in attached_segments.items()
            if key_at_attach == status_key and segment_id in segment_table
        ]
        current_status_ids = [
            segment_id for segment_id, entry in segment_table.items()
            if entry.key == status_key and not entry.mode & SHM_DEST
        ]
        for segment_id in attached_status_ids:
            if current_status_ids and segment_id not in current_status_ids:
                descriptions.append(RemovedSegment(
                    f"status buffer, key 0x{status_key:08x}: this process has shmid "
                    f"{segment_id}, the current one is shmid {current_status_ids[0]}",
                    status_key in linuxcnc_keys.certain_keys,
                ))
    return descriptions


def gone_linuxcnc_segments(
    linuxcnc_keys: LinuxCNCSegmentKeys,
    maps_path: str = PROCESS_MAPS_PATH,
    segments_path: str = SYSV_SEGMENTS_PATH,
) -> list[RemovedSegment] | None:
    """
    Read both files and describe the attached segments that are gone.

    Returns None if the check cannot be made (not Linux, /proc not mounted
    or not readable, an unexpected format), an empty list if every attached
    segment still exists.
    """
    try:
        attached_segments = attached_sysv_segments(maps_path)
        segment_table = read_segment_table(segments_path)
    except (OSError, ValueError) as read_error:
        logger.debug(f"Shared memory segments cannot be checked: {read_error}")
        return None
    if attached_segments and not any(
        segment_id in segment_table for segment_id in attached_segments
    ):
        # An attached segment cannot vanish, so a table that lists none of
        # them describes another IPC namespace (a container that shares
        # /proc but not IPC, say). Nothing in it can be compared.
        global _foreign_segment_table_reported
        if not _foreign_segment_table_reported:
            _foreign_segment_table_reported = True
            logger.warning(
                f"{segments_path} lists none of the {len(attached_segments)} shared memory "
                "segments this process has attached; it describes another IPC namespace, so "
                "the shared memory check is skipped"
            )
        return None
    return removed_segment_descriptions(attached_segments, segment_table, linuxcnc_keys)
