"""
linuxcnc_instance: reading /proc to tell whether the LinuxCNC a process is
attached to still exists. Every test writes its own /proc content; the
samples have the shape measured on the LinuxCNC 2.9.4 simulator.
"""

from linuxcnc_grpc import linuxcnc_instance

# A server process's maps on the simulator, cut down: two NML buffers and
# HAL's two segments, plus lines that are not System V segments. The kernel
# marks every System V mapping "(deleted)", removed or not.
SERVER_MAPS = """\
55d0c0000000-55d0c0001000 r--p 00000000 00:2c 1234567 /usr/bin/python3.11
7f0a10000000-7f0a10005000 rw-s 00000000 00:01 27 /SYSV000003ea (deleted)
7f0a10005000-7f0a10007000 rw-s 00000000 00:01 28 /SYSV000003eb (deleted)
7f0a10007000-7f0a10107000 rw-s 00000000 00:01 24 /SYSV48414c32 (deleted)
7f0a10107000-7f0a10108000 rw-s 00000000 00:01 23 /SYSV48484c34 (deleted)
7f0a10108000-7f0a10109000 rw-p 00000000 00:00 0
7ffd00000000-7ffd00021000 rw-p 00000000 00:00 0 [stack]
"""

SEGMENTS_HEADER = (
    "       key      shmid perms                  size  cpid  lpid nattch   uid   gid"
    "  cuid  cgid      atime      dtime      ctime                   rss                  swap\n"
)


def segment_line(key: int, shmid: int, perms: str, nattch: int = 3) -> str:
    return (
        f"{key:10d} {shmid:10d}  {perms:>4} {8192:21d} {300:5d} {830:5d} {nattch:6d}"
        f"  1000  1000  1000  1000 1795855115 1795855115 1795855053 4096 0\n"
    )


ALL_SEGMENTS_PRESENT = SEGMENTS_HEADER + "".join([
    segment_line(0x3E9, 26, "700"),
    segment_line(0x3EA, 27, "700"),
    segment_line(0x3EB, 28, "700"),
    segment_line(0x48484C34, 23, "600"),
    segment_line(0x48414C32, 24, "600"),
])

# The same after LinuxCNC removed HAL's segments (LinuxCNC's shutdown): key 0
# and the SHM_DEST bit (1000) in perms, still listed because this process
# has them attached.
HAL_SEGMENTS_REMOVED = SEGMENTS_HEADER + "".join([
    segment_line(0x3E9, 26, "700"),
    segment_line(0x3EA, 27, "700"),
    segment_line(0x3EB, 28, "700"),
    segment_line(0, 23, "1600", nattch=1),
    segment_line(0, 24, "1600", nattch=1),
])

STOCK_NML_FILE = """\
# buffers
# name              type    host           size neut RPC# buffer# MP  key
B emcCommand        SHMEM   localhost      8192    0       0       1       16 1001 TCP=5005 xdr
B emcStatus             SHMEM   localhost      20480    0       0       2       16 1002 TCP=5005 xdr
B emcError          SHMEM   localhost      8192    0       0       3       16 1003 TCP=5005 xdr queue
P emc           emcStatus       LOCAL   localhost       W       0       1.0     0       0
"""


def write(tmp_path, name: str, content: str) -> str:
    path = tmp_path / name
    path.write_text(content)
    return str(path)


class TestAttachedSegments:
    def test_reads_key_and_shmid_of_every_system_v_mapping(self, tmp_path):
        maps_path = write(tmp_path, "maps", SERVER_MAPS)

        assert linuxcnc_instance.attached_sysv_segments(maps_path) == {
            27: 0x3EA, 28: 0x3EB, 24: 0x48414C32, 23: 0x48484C34,
        }

    def test_ignores_a_line_that_cannot_be_parsed(self, tmp_path):
        maps_path = write(
            tmp_path, "maps",
            "7f00-7f01 rw-s 00000000 00:01 notanumber /SYSV000003ea (deleted)\n"
            "7f01-7f02 rw-s 00000000 00:01 31 /SYSVnothex (deleted)\n"
            "7f02-7f03 rw-s 00000000 00:01 32 /SYSV000003eb (deleted)\n",
        )

        assert linuxcnc_instance.attached_sysv_segments(maps_path) == {32: 0x3EB}


class TestSegmentTable:
    def test_reads_key_and_mode_by_shmid(self, tmp_path):
        segments_path = write(tmp_path, "shm", HAL_SEGMENTS_REMOVED)

        table = linuxcnc_instance.read_segment_table(segments_path)

        assert table[27] == linuxcnc_instance.SegmentEntry(key=0x3EA, mode=0o700)
        assert table[24] == linuxcnc_instance.SegmentEntry(key=0, mode=0o1600)

    def test_negative_key_is_read_as_the_unsigned_key(self, tmp_path):
        """The kernel prints the key as a signed int."""
        segments_path = write(
            tmp_path, "shm", SEGMENTS_HEADER + segment_line(-1, 40, "600")
        )

        assert linuxcnc_instance.read_segment_table(segments_path)[40].key == 0xFFFFFFFF


# LinuxCNC's keys when no NML file can be read: the stock buffers' keys,
# guessed, and HAL's and RTAPI's, certain.
STOCK_KEYS = linuxcnc_instance.linuxcnc_segment_keys([])


def keys_read_from(tmp_path, nml_content=STOCK_NML_FILE):
    return linuxcnc_instance.linuxcnc_segment_keys([write(tmp_path, "linuxcnc.nml", nml_content)])


def found(removed_segments):
    """The check's answer as (description, key is certain) pairs."""
    return [(segment.description, segment.key_is_certain) for segment in removed_segments]


class TestLinuxCNCSegmentKeys:
    def test_every_shmem_buffer_of_the_nml_file_plus_hal_and_rtapi(self, tmp_path):
        keys = linuxcnc_instance.linuxcnc_segment_keys(
            [write(tmp_path, "linuxcnc.nml", STOCK_NML_FILE)]
        )

        assert keys.status_key == 1002
        assert keys.keys == {1001, 1002, 1003, 0x48414C32, 0x48484C34}
        assert keys.certain_keys == keys.keys
        assert keys.nml_file == str(tmp_path / "linuxcnc.nml")

    def test_stock_keys_when_no_nml_file_can_be_read(self, tmp_path):
        keys = linuxcnc_instance.linuxcnc_segment_keys([None, str(tmp_path / "missing.nml")])

        assert keys.status_key == 1002
        assert keys.keys == {1001, 1002, 1003, 1004, 1005, 0x48414C32, 0x48484C34}
        assert keys.certain_keys == {0x48414C32, 0x48484C34}
        assert keys.nml_file is None

    def test_parsed_as_linuxcncs_own_reader_does(self, tmp_path):
        """Lines starting with white space or "#" are skipped; the type ignores case."""
        keys = keys_read_from(
            tmp_path,
            "# B emcCommand SHMEM localhost 8192 0 0 1 16 9001 TCP=5005 xdr\n"
            " B emcError SHMEM localhost 8192 0 0 3 16 9003 TCP=5005 xdr\n"
            "B emcStatus shmem localhost 20480 0 0 2 16 1002 TCP=5005 xdr\n"
            "B emcTool PHANTOM localhost 20480 0 0 2 16 9005\n",
        )

        assert keys.certain_keys == {1002, 0x48414C32, 0x48484C34}

    def test_first_file_that_names_buffers_wins(self, tmp_path):
        custom_nml = write(
            tmp_path, "custom.nml",
            "B emcStatus SHMEM localhost 20480 0 0 2 16 2002 TCP=5005 xdr\n"
            "B emcCommand SHMEM localhost 8192 0 0 1 16 2001 TCP=5005 xdr\n",
        )

        keys = linuxcnc_instance.linuxcnc_segment_keys(
            [str(tmp_path / "missing.nml"), custom_nml,
             write(tmp_path, "linuxcnc.nml", STOCK_NML_FILE)]
        )

        assert keys.status_key == 2002
        assert keys.keys == {2001, 2002, 0x48414C32, 0x48484C34}


class TestRemovedSegments:
    def test_nothing_when_every_segment_exists(self, tmp_path):
        gone = linuxcnc_instance.gone_linuxcnc_segments(
            STOCK_KEYS, write(tmp_path, "maps", SERVER_MAPS),
            write(tmp_path, "shm", ALL_SEGMENTS_PRESENT),
        )

        assert gone == []

    def test_removed_hal_segments_are_reported(self, tmp_path):
        """A server that attached the HAL of a LinuxCNC that was shutting down."""
        gone = linuxcnc_instance.gone_linuxcnc_segments(
            STOCK_KEYS, write(tmp_path, "maps", SERVER_MAPS),
            write(tmp_path, "shm", HAL_SEGMENTS_REMOVED),
        )

        # HAL's and RTAPI's keys are fixed, so certain also without an NML file.
        assert found(gone) == [
            ("key 0x48484c34, shmid 23: removed", True),
            ("key 0x48414c32, shmid 24: removed", True),
        ]

    def test_shm_dest_alone_counts_as_removed(self, tmp_path):
        gone = linuxcnc_instance.removed_segment_descriptions(
            {27: 0x3EA}, {27: linuxcnc_instance.SegmentEntry(key=0x3EA, mode=0o1700)},
            keys_read_from(tmp_path),
        )

        assert found(gone) == [("status buffer, key 0x000003ea, shmid 27: removed", True)]

    def test_a_guessed_key_is_reported_as_a_guess(self):
        """No NML file could be read: the stock key 0x3ea is only a guess."""
        gone = linuxcnc_instance.removed_segment_descriptions(
            {27: 0x3EA}, {27: linuxcnc_instance.SegmentEntry(key=0x3EA, mode=0o1700)}, STOCK_KEYS
        )

        assert found(gone) == [("status buffer, key 0x000003ea, shmid 27: removed", False)]

    def test_status_buffer_replaced_by_a_new_linuxcnc(self, tmp_path):
        """The old status segment removed, a new one with the same key."""
        gone = linuxcnc_instance.removed_segment_descriptions(
            {27: 0x3EA},
            {
                27: linuxcnc_instance.SegmentEntry(key=0, mode=0o1700),
                55: linuxcnc_instance.SegmentEntry(key=0x3EA, mode=0o700),
            },
            keys_read_from(tmp_path),
        )

        assert found(gone) == [
            ("status buffer, key 0x000003ea, shmid 27: removed", True),
            ("status buffer, key 0x000003ea: this process has shmid 27, the current one "
             "is shmid 55", True),
        ]

    def test_segment_the_table_does_not_list_is_not_counted(self):
        """An attached segment cannot disappear; such a table is someone else's view."""
        gone = linuxcnc_instance.removed_segment_descriptions({27: 0x3EA}, {}, STOCK_KEYS)

        assert gone == []

    def test_an_unrelated_keyed_segment_being_removed_is_ignored(self, tmp_path):
        """Another library in the process attaches a keyed segment and removes it."""
        maps = SERVER_MAPS + (
            "7f0a10200000-7f0a10201000 rw-s 00000000 00:01 77 /SYSV00c0ffee (deleted)\n"
        )
        segments = ALL_SEGMENTS_PRESENT + segment_line(0, 77, "1600", nattch=1)

        gone = linuxcnc_instance.gone_linuxcnc_segments(
            STOCK_KEYS, write(tmp_path, "maps", maps), write(tmp_path, "shm", segments)
        )

        assert gone == []

    def test_a_linuxcnc_segment_being_removed_is_reported_next_to_an_unrelated_one(
        self, tmp_path
    ):
        maps = SERVER_MAPS + (
            "7f0a10200000-7f0a10201000 rw-s 00000000 00:01 77 /SYSV00c0ffee (deleted)\n"
        )
        segments = SEGMENTS_HEADER + "".join([
            segment_line(0x3E9, 26, "700"),
            segment_line(0, 27, "1700", nattch=1),
            segment_line(0x3EB, 28, "700"),
            segment_line(0x48484C34, 23, "600"),
            segment_line(0x48414C32, 24, "600"),
            segment_line(0, 77, "1600", nattch=1),
        ])

        gone = linuxcnc_instance.gone_linuxcnc_segments(
            keys_read_from(tmp_path), write(tmp_path, "maps", maps),
            write(tmp_path, "shm", segments),
        )

        assert found(gone) == [("status buffer, key 0x000003ea, shmid 27: removed", True)]

    def test_private_segment_removed_after_attaching_is_not_linuxcncs(self):
        """X11's shared memory extension removes its segments right after attaching."""
        gone = linuxcnc_instance.removed_segment_descriptions(
            {27: 0x3EA, 90: 0},
            {
                27: linuxcnc_instance.SegmentEntry(key=0x3EA, mode=0o700),
                90: linuxcnc_instance.SegmentEntry(key=0, mode=0o1600),
            },
            STOCK_KEYS,
        )

        assert gone == []

    def test_unreadable_proc_means_no_check(self, tmp_path):
        assert linuxcnc_instance.gone_linuxcnc_segments(
            STOCK_KEYS, str(tmp_path / "no-maps"), str(tmp_path / "no-shm")
        ) is None

    def test_unexpected_segment_table_format_means_no_check(self, tmp_path):
        assert linuxcnc_instance.gone_linuxcnc_segments(
            STOCK_KEYS, write(tmp_path, "maps", SERVER_MAPS),
            write(tmp_path, "shm", "something else entirely\n"),
        ) is None

    def test_a_process_with_no_segments_has_nothing_gone(self, tmp_path):
        assert linuxcnc_instance.gone_linuxcnc_segments(
            STOCK_KEYS, write(tmp_path, "maps", "7f00-7f01 rw-p 00000000 00:00 0\n"),
            write(tmp_path, "shm", HAL_SEGMENTS_REMOVED),
        ) == []


class TestStatusBufferKey:
    def test_read_from_the_emcstatus_buffer_line(self, tmp_path):
        assert linuxcnc_instance.status_buffer_key(
            write(tmp_path, "linuxcnc.nml", STOCK_NML_FILE)
        ) == 1002

    def test_none_without_such_a_line_or_file(self, tmp_path):
        assert linuxcnc_instance.status_buffer_key(
            write(tmp_path, "other.nml", "B emcCommand SHMEM localhost 8192 0 0 1 16 1001\n")
        ) is None
        assert linuxcnc_instance.status_buffer_key(str(tmp_path / "missing.nml")) is None

    def test_nml_files_named_in_the_ini_file(self, tmp_path):
        ini_path = write(
            tmp_path, "machine.ini",
            "[EMC]\nMACHINE = test\nNML_FILE = emc.nml\n"
            "[LINUXCNC]\nNML_FILE = /etc/linuxcnc/custom.nml\n"
            "[DISPLAY]\nNML_FILE = ignored.nml\n",
        )

        assert linuxcnc_instance.nml_files_named_in_ini(ini_path) == [
            "/etc/linuxcnc/custom.nml",
            str(tmp_path / "emc.nml"),
        ]

    def test_unreadable_ini_names_nothing(self, tmp_path):
        assert linuxcnc_instance.nml_files_named_in_ini(str(tmp_path / "missing.ini")) == []


class TestSegmentTableOfAnotherNamespace:
    def test_a_status_shmid_the_table_does_not_list_is_no_replacement(self, tmp_path):
        """
        The table lists the other segments, and under the status key a
        different shmid, but not the status segment this process has: not
        evidence that it was replaced.
        """
        segments = SEGMENTS_HEADER + "".join([
            segment_line(0x3EA, 55, "700"),
            segment_line(0x3EB, 28, "700"),
            segment_line(0x48484C34, 23, "600"),
            segment_line(0x48414C32, 24, "600"),
        ])

        gone = linuxcnc_instance.gone_linuxcnc_segments(
            keys_read_from(tmp_path), write(tmp_path, "maps", SERVER_MAPS),
            write(tmp_path, "shm", segments),
        )

        assert gone == []

    def test_a_table_listing_none_of_the_attached_segments_skips_the_check(
        self, tmp_path, caplog, monkeypatch
    ):
        """Another IPC namespace: its own LinuxCNC's status segment under the same key."""
        monkeypatch.setattr(linuxcnc_instance, "_foreign_segment_table_reported", False)
        foreign_segments = SEGMENTS_HEADER + "".join([
            segment_line(0x3EA, 9001, "700"),
            segment_line(0, 9002, "1600", nattch=1),
        ])
        maps_path = write(tmp_path, "maps", SERVER_MAPS)
        segments_path = write(tmp_path, "shm", foreign_segments)

        with caplog.at_level("WARNING"):
            first = linuxcnc_instance.gone_linuxcnc_segments(
                keys_read_from(tmp_path), maps_path, segments_path
            )
            second = linuxcnc_instance.gone_linuxcnc_segments(
                keys_read_from(tmp_path), maps_path, segments_path
            )

        assert first is None and second is None
        assert caplog.text.count("describes another IPC namespace") == 1
