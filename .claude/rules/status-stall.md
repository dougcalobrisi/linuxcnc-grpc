---
paths:
  - "src/linuxcnc_grpc/nml_file.py"
  - "src/linuxcnc_grpc/linuxcnc_service.py"
  - "src/linuxcnc_grpc/server.py"
  - "src/linuxcnc_grpc/error_broker.py"
  - "tests/test_status_stall.py"
  - "tests/fixtures/**"
  - "tests/test_e2e.py"
  - "src/linuxcnc_grpc/linuxcnc_instance.py"
  - "tests/test_linuxcnc_instance.py"
---

**A task stopped while it holds a buffer** (`nml_file.py`, `_poll_status`,
`_replace_status_channel`, `_poll_error_channel`, `_replace_error_channel`). Measured on the
LinuxCNC 2.9.4 simulator (Debian's package; the files below are the same in 2.9.3). Do not
change anything here without measuring again.
- **The mechanism.** Every NML buffer is shared memory guarded by a System V semaphore with
  the buffer's key (`shmem.cc:281`), and readers take it too (`SHMEM::main_access`,
  `shmem.cc:501-510`, `OS_SEM_MUTEX`). The wait is `semtimedop` with the timeout of the
  process's `P` line, field 8 (`cms.cc:484-489`; `INF` is -1, and 0 or a negative value
  means 1 s, `_sem.c:193`); the linuxcnc module opens its channels as process `xemc`
  (`emcmodule.cc:263`, `822`, `828`, `1552`), which the stock file gives 10.0. A wait that
  fails (`rcs_sem_wait` returns -1 on a timeout, never the -2 `main_access` checks for)
  records `CMS_MISC_ERROR`; `NML::valid()` maps that to `NML_INTERNAL_CMS_ERROR`, err=5
  (`nml.cc:997-1000`). `stat.poll()` asks `valid()` before every read (`check_stat`,
  `emcmodule.cc:278-284`, `305`) and `error_channel.poll()` likewise (`emcmodule.cc:1563`),
  so such an object fails every later poll, for good, while `CMS::peek()`/`write()` reset
  the status first (`cms.cc:1029-1044`), so a command object's write and its echo peeks
  recover by themselves (measured: sends of 38 to 48 ms right after). The module holds the
  interpreter lock during the wait.
- **What was measured.** A stop of `milltask` lands while it holds the status semaphore in
  1.5 to 2.0 % of `SIGSTOP`s (idle, jogging, MDI, a program); the command semaphore about as
  often; the error semaphore never (0 in every run). Nothing else was ever seen to hold one:
  10 minutes of polling at about 500 reads a second, also under a CPU hog, took at most 36
  ms. With the stock file: the read that timed out returns normally after 10.0 s with the
  data of the read before; the next poll raises `emcStatusBuffer invalid err=5`, also after
  `SIGCONT`; a new `linuxcnc.stat()` reads normally, but if its first read times out it is
  all zero (echo 0, `task_state` 0) without an error. The error channel returns `(-1,
  'unrecognized error -1')` after the timeout and raises `Error buffer invalid` afterwards. A
  command sent while the status semaphore is held goes out and its echo wait (peeks of the
  status) took 10 to 14 s in the helper, `acknowledged` unset; with the command semaphore
  held the write times out after 10 s, `RCS_ERROR` with `not_sent` true. Without the rules
  below (1.0, and the development versions before them), the whole server stood still 10 s per read; then `err=5` was taken for a
  lost connection and `_reconnect` reset the dispatch records and issued serials and
  restarted the helper: a WaitComplete in progress answered `RCS_ERROR` with that text while
  the move went on, a targeted wait started afterwards was refused, an untargeted one
  answered a false `RCS_DONE` mid-move; the fake error message reached StreamErrors and
  `status.errors`. Reader settings (a private file through `linuxcnc.nmlfile`): timeout 0.05
  gives a first poll of 0.051 s, then err=5; 0 or `INF` gives 1.0 s; `mutex=none` waits not
  at all but allows torn reads, so it is not used.
- **Rule 1: the private NML file** (`nml_file.use_private_nml_file`, called first thing in
  the servicer's constructor, before the probe or any channel; `status_read_timeout`,
  `--status-read-timeout`, default `DEFAULT_STATUS_READ_TIMEOUT` 0.1 s, accepted from
  `MIN_STATUS_READ_TIMEOUT` 0.01 to `MAX_STATUS_READ_TIMEOUT` 3600 s by
  `checked_status_read_timeout` in the CLI, `create_server`, `serve` and the servicer,
  before anything is built: LinuxCNC splits it into a C `long` of seconds and a fraction
  for `semtimedop`, so a huge value overflows and a tiny one is no wait; `off`/None makes no
  copy, the 1.0 behaviour with its 10 s stalls). Which file: the NML file named by the INI in
  `INI_FILE_NAME` (LinuxCNC's launcher exports it to everything it starts, `export
  INI_FILE_NAME="$INIFILE"` in `scripts/linuxcnc`, line 818 of the 2.9.4 package; resolved as
  the launcher and axis.py do: `[LINUXCNC]` then `[EMC]` `NML_FILE`, relative to the INI's
  directory) when it exists, else `linuxcnc.nmlfile` (the binding's default or what an
  embedding program set). After the first connect `_compare_nml_file_with_ini` warns once,
  saying what to do, if the INI the status names names another file; it never switches files
  on its own. The copy: field 8 of the line LinuxCNC uses for `xemc` and each of `emcStatus`
  and `emcError` (`resolved_process_line`, `cms_cfg.cc:365-405`: the process's own line,
  else `P xemc default`, else `P default default`) set to the timeout, every other byte
  unchanged; for a buffer reached only through a fallback an explicit `P xemc <buffer>` line
  made from it is appended (LinuxCNC searches the whole file for the process's own line
  before it falls back, so position does not matter); only a `LOCAL` line is changed (for
  REMOTE and AUTO the field is a network timeout; such a buffer is logged as unprotected,
  and an unprotected status buffer means no copy). A changed or added line must fit the
  254 bytes LinuxCNC reads at once (`fgets(line, LINELEN, fp)` with `LINELEN` 255 in
  `cms_cfg.cc`): it does not skip a longer line but reads it in pieces of 254 bytes, each a
  line of its own (`read_pieces`; its `> LINELEN` check only prints an error, and
  `separate_words`' 255 in `rcs_print.cc` is never reached). An own line LinuxCNC already
  reads in pieces is not changed (the buffer is unprotected), and a piece other than the
  last ending in a backslash, which LinuxCNC joins with the next read in a way not modelled,
  means no copy (`has_a_piece_linuxcnc_joins`). Bytes, not characters:
  LinuxCNC's limits are `strlen`, so every
  length in `nml_file.py` (source lines in `config_lines`, so the read-back too, and the
  changed and added lines) is `encoded_length`, the text encoded as the module reads and
  writes the file (`NML_FILE_ENCODING` UTF-8 with `surrogateescape`); a 254-byte line with an
  "é" is 254, not 253 (`TestLineLengthsAreCountedInBytes`). Lines end at a line feed only, as
  LinuxCNC's `fgets` reads them (`cms_cfg.cc`, which strips nothing, so a `\r` stays in its
  line and counts in its length): `file_lines`, never `str.splitlines` (which also breaks at
  `\r`, `\x0b`, `\x0c`, `\x1c`-`\x1e`, U+0085, U+2028, U+2029), and the file is opened
  with `newline=""` both ways so a CRLF file is copied byte for byte
  (`TestLinesEndAtLineFeedsOnly`). A changed line that
  would not fit has its white space between words reduced to single spaces; one that still
  does not fit, or an added line that does not, leaves that buffer unprotected the same way
  (`TestLinesLinuxCNCWouldSkipAsTooLong`). 0.1 s: about three times the 36 ms
  healthy maximum measured on the simulator (not on controller hardware: the docs tell
  operators to raise it if `status-unreadable` appears with the task running), and the
  longest single stall a stopped task can now cause (measured 0.10 s). `emcCommand` keeps
  10 s by decision: only the helper waits there, and a stop sent while the task holds the
  command buffer for a moment still goes out once it lets go (measured: 10.0 s, `not_sent`
  true). Where: `tempfile.mkdtemp(dir=$XDG_RUNTIME_DIR)` when that is a directory owned by
  this user with no access for others, else the temporary directory; the file is created
  with `O_EXCL|O_NOFOLLOW`, 0600. **A name is never reused**: `ensure_present(path)`, called
  before every channel and child start, returns the path to use; if the copy or its
  directory is missing or `lstat` shows another owner, any access for group or others, or a
  link, it writes a fresh copy in a new `mkdtemp` directory, points `linuxcnc.nmlfile` at it
  if that named the old one, and maps the old path to the new one (a recreated directory
  with a foreign file was accepted before; an NML file decides which buffers, keys and even
  remote hosts are used). The helper gets the path as `--nml-file` (its argv is built at each
  start), the probe as `argv[1]`, both from the servicer's own `_nml_file_path`
  (`_linuxcnc_is_reachable(self=None)`: called on the class it uses the process's newest
  copy); neither derives its own. Copies are kept per path and timeout for the process's
  life and removed by `atexit` (only if still safe); a `SIGKILL` leaves the directory. If
  the file cannot be read or protected, or no copy can be written: one warning,
  `linuxcnc.nmlfile` untouched. Setting `linuxcnc.nmlfile` affects an embedding program's
  own channels made afterwards.
- **Rule 2: replace, never reconnect.** Every read in `_poll_status` is two polls: the
  read that could not get the semaphore returns normally with old data, and only the next
  poll raises. Not "poll again only if the first took long": a semaphore wait cut short by
  a signal (`EINTR`; `semtimedop` is never restarted) ends at once without data, and the
  second poll is exact however long the first took. Do not reduce it to one poll or to a
  timed second one. A healthy second poll costs about a microsecond and normally finds nothing new; if
  the second is the one that times out, the data are the first's, a real read. Tests that
  sequence `stat.poll` side effects count two polls per read
  (`echo_serials_on_successive_polls` advances every second poll). Only the exact text
  `STATUS_READ_TIMED_OUT_ERROR` (`emcStatusBuffer invalid err=5`) leads to a
  replacement; any other `linuxcnc.error` keeps its reconnect path. Then: `StatusUnreadable`
  (not a `linuxcnc.error`) until `_replace_status_channel` has made a new `stat()`, pinned it
  (`_never_destroy`, as the old one stays pinned) and polled it twice without an error; only
  then is it published as `_stat`. A `linuxcnc.error` from a new object's *first* poll means
  the buffer cannot be opened at all: raised as it is, so GetStatus/StreamStatus take the
  reconnect path (the only way a replacement leads to a reconnect). Nothing else changes:
  dispatch records, issued serials, connection generation, the helper, health, the gone
  state; `_connect` resets the replacement state.
  Before a new status channel is published, and before a new error channel's first poll,
  the shared memory check runs (`_check_linuxcnc_instance`): the new channel keeps the
  connection_id, so it must be the same LinuxCNC (see "GetServerInfo", Identity, in
  `status-and-config.md`). It finds nothing on a stalled but running LinuxCNC.
- **Rule 3: nothing read from a status that could not be read is served.** RPCs answer
  `UNAVAILABLE` with `status-unreadable` (GetStatus, GetMachineConfig, ResolveFile);
  StreamStatus stays open and sends nothing; WaitComplete keeps its command and polls on,
  `RCS_EXEC` at its timeout; the pre-send sample, the echo-before-send check (trigger 1) and
  `acknowledged` treat it as a failed read (no sample, no check, unset); a stop's index check
  uses the fixed bounds, and every other command with an index check (jog, home, unhome,
  spindle, spindle override, brake, set_limit, override_config) is refused, `RCS_ERROR`
  with `not_sent` true and the unreadable message (`_index_bound` re-raises; tested in
  `test_a_command_whose_index_needs_the_status_is_refused_unsent`). Home and unhome of all
  joints (-1 skips the validator) are refused the same way by decision
  (`_refuse_while_status_unreadable`; not stops, and nobody can see the machine meanwhile;
  any other read failure still lets them go out, as before). Health stays `SERVING` and GetServerInfo `linuxcnc_connected` true,
  by decision: LinuxCNC is not gone and commands go out (measured: a feed override during a
  hit answered after about 5 s, `RCS_DONE`, `acknowledged` unset, carried out on `SIGCONT`).
- **Rule 4: bounded replacements, and a stall that cannot end ends.** `_ChannelReplacement`
  (one for the status, one for the error channel) with `_replacement_attempt_allowed`:
  - Semaphore reads free (`linuxcnc_instance.semaphore_value`, `semget` + `semctl(GETVAL)`
    through ctypes, Linux only, keys from the NML file at connect, `_buffer_keys`): attempt
    now, also right when the stall is found (`_poll_status` calls `_replace_status_channel`
    after `begin`, the error channel likewise), so a hold already over costs only the read
    that timed out (tested: `test_a_short_hold_costs_no_new_attempt_delay`). These attempts
    have their own spacing, `free_attempt_interval`: from 0.1 s, doubling after each one
    that still times out, to 600 s. A holder that takes the semaphore again in the instant
    after each look made a new object every 0.1 s before that spacing grew, and reached the
    cap within seconds when they counted towards it: they do not count
    (`test_a_holder_that_takes_it_again_after_every_look_does_not_reach_the_cap`).
  - Semaphore cannot be read: a backoff from 0.1 s doubling to `CHANNEL_REPLACEMENT_MAX_INTERVAL`
    (600 s): 13 attempts in the first 14 minutes, 17 in the first hour, then 6 an hour.
  - Semaphore reads held: the same backoff, and no closer together than
    `MIN_ATTEMPT_SPACING_WHILE_SEMAPHORE_HELD` (60 s): 16 in the first hour, then 6 an hour;
    only in case the value was misread. The value is only a hint; trust still comes from
    the two polls.
  - The holder: while the value reads 0, every `SEMAPHORE_HOLDER_CHECK_INTERVAL` (1 s)
    `semctl(GETPID)` gives the process of the last operation, which is the one that took
    it; `process_has_ended` (`kill(pid, 0)` says ESRCH, the `/proc/<pid>/stat` start time,
    field 22, recorded when it was first seen, differs (a reused pid), or field 3 is `Z`, a
    zombie, which never lets go; anything that cannot be told is "alive"). LinuxCNC never
    uses SEM_UNDO (`_sem.c`, `sem_flg = 0`), so a task killed or crashed while holding the
    status or error semaphore leaves it at 0 until LinuxCNC is restarted. **Gone needs two
    findings**: the same recorded holder found ended on two checks at least
    `SEMAPHORE_HOLDER_CONFIRM_INTERVAL` (1 s) apart, with the value reading 0 at both (a
    free value or another pid in between starts over). One finding is not enough: a
    short-lived reader can hold the semaphore at GETVAL and be exited and reaped by the
    GETPID/kill (`test_a_holder_that_let_go_before_the_second_look_is_not_gone`). Then
    `_declare_linuxcnc_gone` (health NOT_SERVING, `linuxcnc-gone`, `on_unrecoverable`,
    `serve()` raises `UnrecoverableConnectionError`, the CLI exits 1; stops still go out through a fresh helper). GETPID gives 0 for a
    process outside this PID namespace (a server in a container sharing IPC but not PIDs):
    `semaphore_holder` returns None, i.e. "cannot check".
    For the error channel the holder can be any reader of the error buffer, not only the
    task: a GUI that dies holding the error semaphore leaves it at 0 just
    the same, and the server declares LinuxCNC gone although LinuxCNC still runs. A
    supervised server restarted in `always` mode reads the error channel and declares it gone
    again, after every restart, until LinuxCNC is restarted. Kept by decision (the semaphore
    stays at 0, so the error buffer stays unreadable for every reader until then).
  - The cap: `MAX_CHANNELS_PER_STALL` (100) counts only attempts made under the backoff
    (`scheduled_attempts`). It declares LinuxCNC gone only where the holder cannot be
    checked (`holder_checkable` false: no semaphore value, or no holder pid), about 15
    hours: the safer of "stop trying" and "exit" there. With a holder checked and alive (a
    task stopped in a debugger) it only ends the backoff attempts; the server never stops on
    its own and keeps answering `status-unreadable`, trying again when the value reads free
    (`test_an_alive_holder_never_makes_linuxcnc_gone_through_the_cap`).
  - Over the process's life nothing bounds the objects pinned for stalls (one per stall at
    least; one short hold a second would be about 197 MiB an hour), by decision no "gone"
    trigger for that: `_count_channel_made_for_a_stall` logs a warning every
    `STALL_CHANNELS_WARNING_STEP` (100) of a kind with the total and the advice to raise
    `--status-read-timeout`; nothing on the wire.
  - Each object is about 56 KiB (status) or 16 KiB (error), pinned; each attempt made while
    held costs one read timeout under the state lock, and LinuxCNC prints `SHMEM: Can't take
    semaphore` to standard error for it (documented for operators).
- **Rule 5: the fake error is dropped** (see "Errors").
- **Gone detection is untouched**: `StatusUnreadable` does not count towards trigger 2 (a
  stopped task gives only `linuxcnc.error`); failures of a replacement's polls other than
  `linuxcnc.error` count; trigger 3 is /proc only. Replacing also does not poison the
  process: the tool-memory flag is set by the first poll in a process (see "Starting without
  LinuxCNC"), which happened at connect.
- **Measured with the fix** (the server with its command helper, clients calling GetStatus
  every 50 ms, StreamStatus at 50 ms, GetServerInfo and health every 100 ms, StreamErrors):
  20 natural hits (10 idle held 8 s with a feed override sent and waited on during the
  hold, 10 during a 16 s MDI move held 6 s with untargeted and targeted waits in progress,
  started during and started after) and one idle hit held 60 s. GetStatus answered within
  0.107 s, always `UNAVAILABLE`/`status-unreadable`, never zeroed or stale data; the first
  good status 10 to 55 ms after `SIGCONT`; StreamStatus open, no update during the hold;
  GetServerInfo and health at most 0.105 s, `SERVING`, connected; the send during the hold
  5.05 to 5.11 s, `RCS_DONE`, `acknowledged` unset; 104 waits, none answered before its
  command had finished (move waits answered at the move's end, 8.0 to 9.5 s after
  `SIGCONT`); no fake error, an operator error posted afterwards delivered in 3 to 46 ms; one
  new status channel per hit (also the 60 s one); no reconnect; RSS 47 to 49 MiB
  throughout. The error buffer held 6 s (synthetic, as no natural hit exists): no fake
  message, one new error channel, a later error delivered in 15 ms, GetServerInfo at most
  24 ms. A 60 s freeze that held no semaphore: nothing unusual (GetStatus at most 17 ms, no
  channel replaced; a send 5.02 s with `acknowledged` false, as before). 10 minutes healthy
  with 16 CPU hogs, 687,567 GetStatus calls from 4 threads without pause, StreamStatus at
  10 ms and a command a second: no `UNAVAILABLE`, no replacement. A hit held 150 s made 3
  status channels (the attempts at 60 and 120 s that the spacing while held allows, and
  the one that worked). With the attempt made at once when the semaphore reads free (6 hits
  of 6 and 8 s, 3 during moves): GetStatus `UNAVAILABLE` within 0.112 s, the first good
  status 4 to 31 ms after `SIGCONT`, so the outage is the hold itself; one channel per hit.
  `--status-read-timeout off`, one 15 s hold: GetStatus 10.0 s and health 9.99 s late, the
  object still replaced (no reconnect). The task killed while stopped holding the status
  semaphore (it stays at 0 with the dead pid): `linuxcnc-gone` 1.24 s and `NOT_SERVING`
  1.22 s after the kill (the second, confirming look a second after the first), exit
  status 1 at 1.39 s; 3 more stopped-then-continued hits recovered 31 to 37 ms after
  `SIGCONT`, no gone. Healthy 10 minutes with 16 CPU hogs again: 443,784 GetStatus
  calls, no `UNAVAILABLE`, no replacement. The command
  buffer held 12 s (synthetic): the send during it took 10.006 s, `RCS_ERROR` with `not_sent`
  true, the other RPCs at most 16 ms, and the next send 30 ms with `acknowledged` true.
  Holds of 15 s, longer
  than the stock 10 s timeout (3 idle hits, 3 during a 32 s move, the error buffer), side by
  side: a server without these rules answered GetStatus up to 16.5 s and GetServerInfo and
  health up to 9.96 s late, a send took 15.5 s, it tried to reconnect 27 times, every wait in
  progress answered `RCS_ERROR`, a targeted wait started after the hold was refused, an
  untargeted one answered `RCS_DONE` mid-move in 3 of 3 moves, and the fake error was
  delivered while a real one posted after it was not; the fixed server showed none of it
  (GetStatus at most 0.104 s, 30 waits all correct, one new channel per hold, the
  status readable again 1 to 45 ms after `SIGCONT`). With holds
  shorter than 10 s the old server only stalls (the read completes when the task runs
  again), which is why those runs show no reconnect. Over the fixed server's runs together
  (the 20 hits of 6 and 8 s, the six 15 s holds, the 60 s one): StreamStatus gaps as long as
  the hold (6.0-6.1 s, 8.0-8.1 s, 15.1 s, 60.1 s); a StreamErrors message posted after the
  stop arrived within 0.06 s.
- **The e2e tests.** `TestE2EStatusBufferHeldByStoppedTask` finds a
  natural hit by stop/check cycles (at most `HUNT_SECONDS`, 60 s; at 1.5 % a hit comes within
  a few seconds) and checks the RPCs during and after it; `TestE2EUnresponsiveTask` now
  freezes the task only at a moment it holds no buffer (`stop_task_holding_nothing`), since a
  stop on the status buffer made its `GetStatus` probe fail in 1.5 to 2 % of runs.
