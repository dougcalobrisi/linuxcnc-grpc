---
paths:
  - "src/linuxcnc_grpc/linuxcnc_mapper.py"
  - "src/linuxcnc_grpc/machine_config.py"
  - "src/linuxcnc_grpc/linuxcnc_service.py"
  - "tests/test_linuxcnc_mapper.py"
  - "tests/test_machine_config.py"
  - "tests/test_ini_settings.py"
  - "tests/test_connection.py"
  - "proto/linuxcnc.proto"
  - "tests/mock_server.py"
  - "client_test.go"
  - "packages/rust/tests/**"
  - "packages/node/src/__tests__/**"
---

**INI settings (`IniSettings`, `_read_ini_values`, `_admitted_ini_read`, `machine_is_in_cycle`,
`_refresh_ini_settings_if_due`)**: the rule is **the INI file is read in one place, once per connection, and no read is started while the last status the server has shows the machine in cycle** (why: Thread Safety, the INI reader
holds the interpreter lock). Best effort, see Thread Safety for the accepted gap. The one
exception to "one place": the `NML_FILE` lookup (`nml_file.nml_files_named_in_ini`, at start
and at every connect, in cycle or not) reads the INI with plain Python I/O, which does not hold
the interpreter lock, so a hung file holds up only its thread.
- `_read_ini_values` is the only caller of `linuxcnc.ini` in the server. One pass reads every
  key the server uses: `machine_config.ini_keys_for(stat)` (the machine-wide keys, the three
  `JOINT_n` keys for each real joint and the two `AXIS_L` keys for each axis in `axis_mask`;
  only those, because each `find` rescans the file) and, in `auto` mode only,
  `[DISPLAY]DISPLAY`. The raw `find` answers go into a dict; the file object is dropped. Never
  raises: an unreadable file, a `find` that raises or a status without `ini_filename` (no open
  is attempted then) gives `IniSettings` with `reason_unreadable`. That is cached like a
  success and not retried until the next connection. `TestIniKeysFor` fails if
  `build_machine_config` asks for a key the list does not name. `IniSettings.keys_read` records
  what the pass asked for; when a later status needs a key it did not (joints or axes changed
  under the same file name), GetMachineConfig answers that call with `ini_readable = false`
  (`_ini_lookup_for_this_status`, one warning per servicer) rather than 0 with
  `ini_readable = true`. No re-read for that, by choice.
- The settings belong to one connection (`_ini_settings`, assigned in `_swap_in_connection`,
  None when not read) and to one `ini_filename`: `_current_ini_settings()` returns None when
  the status now names another file, and the next refresh reads that one.
- **In cycle** (`machine_is_in_cycle(stat)`, on a status already polled, never an extra read):
  `task_state == STATE_ON` and (`interp_state != INTERP_IDLE` or not `inpos` or
  `abs(current_vel) >= STOPPED_VELOCITY` (1e-6) or a real joint's `homing`), the examples' busy
  rule plus machine on plus homing (during homing's switch-settle delay the rest reads idle).
  `STATE_ESTOP`, `STATE_ESTOP_RESET` and `STATE_OFF` are not in cycle; any other task state, a
  missing one or one that is not a plain int counts as in cycle (so a status the task has not
  written yet, task state 0, defers the read); a busy value that cannot be read counts as busy.
  A paused program is in cycle (interpreter paused), so the deferred state can last as long as
  the pause.
- **One admission path** (`_admitted_ini_read(read_plan, wait, apply_result)`): the connect and
  reconnect (`_read_ini_for_a_connect`, waiting), the watch (not waiting) and GetMachineConfig
  (waiting, both via `_refresh_ini_settings_if_due`) all read through it. `_ini_read_serializer`
  allows one read at a time per servicer; once admitted, `read_plan()` runs under the state lock
  and decides again whether to read (a queued reconnect drops out here if closed, gone, or its
  snapshot is out of date, before any I/O), the read runs with no lock, and `apply_result`
  runs still inside the serializer. At the connect the result is applied by
  `_publish_connection`/`_swap_in_connection` (stop flag, gone, snapshot checked there); a
  deferred result is applied under the state lock and `_gone_lock` (a holder of the turn sets
  the gone reason under that lock alone) only if `_connection_generation` and the status's
  `ini_filename` are those it was read for and neither `close()` nor gone has happened, else
  dropped together with its `auto` decision (so a same-generation file name change cannot
  install the old file's decision). A connect waits for a deferred read in progress (at worst
  for the length of that read). If a read ran while it waited (`_ini_reads_made` changed), its
  plan decides again from what that read left: when the
  settings installed meanwhile (a new object, readable, same `ini_filename`, `covers` the keys
  of the connect's status) can serve and the connect's status is not from a restarted
  LinuxCNC, the connect uses them and does not read the file again
  (that read ended after its status was polled, while that LinuxCNC ran); else,
  when the published status (`self._stat`, the newest the server has; only while connected)
  shows the machine in cycle, the read is deferred as for a connect in cycle. Without a read
  meanwhile only the connect's own status counts. No extra poll, no I/O under the state lock.
  - **The count and the result are seen together**: a read is counted (`_count_ini_read`)
    under the state lock in the hold that installs or drops its result (the deferred read's
    `apply_result`, which counts first; the connect's own read right after it, with no
    `apply_result`), and the connect samples `_ini_reads_made` and `_ini_settings` in one
    hold of the state lock before it waits. Counting before the install (as first written)
    let a connect sample the new count with the old settings, take that read for an earlier
    one and skip both the reuse and the newer-status check
    (`test_a_read_is_counted_in_the_lock_hold_that_installs_it`). Residual, accepted: a
    deferred read that installs between the connect's poll and its sample counts as
    earlier, so the connect reads the file again on its own (fresh) status, without the
    newer-status check, as any connect without a read meanwhile does.
  - **No reuse across a restart**: the reused read may have opened the file before a restart
    (an INI edited at the same path). So no reuse when the connect's status comes from a
    LinuxCNC that started again, by the connect's own test,
    `_status_is_from_a_restarted_linuxcnc(new_stat, read_before_the_new_channel)` (echo
    serial behind the newest good read before the new channel's first poll, the test
    `_swap_in_connection` uses for `new_linuxcnc`); the file is read again (unless the
    published status shows the machine in cycle). A restart that test does not catch is not
    caught here either (`test_settings_read_meanwhile_are_not_reused_after_a_restart`).
- The deferred read: `_refresh_ini_settings_if_due` is called with no lock held by the instance
  watch after each successful poll (every `LINUXCNC_INSTANCE_CHECK_INTERVAL`, 2 s) and by
  GetMachineConfig. Not by GetStatus/StreamStatus, by choice: the read freezes every thread
  whichever thread makes it, so triggering it from more places buys nothing but an earlier
  moment, and the watch (always running under `create_server`) looks every 2 s after the
  cycle's end. Consequence: a servicer built directly (no watch) stays on provisional
  `always` and refuses GetMachineConfig only until a GetMachineConfig call finds the machine
  out of cycle (that call reads). It takes `_ini_read_serializer` (the
  watch without waiting, GetMachineConfig waiting); its plan requires the servicer connected,
  not closed, not gone, the status channel not pending replacement, nothing cached for the
  current file and the newest status showing the machine not in cycle. The 2 s is when the
  server looks, not a deadline; a GetMachineConfig call can be what makes the first read.
- Residuals, accepted and documented (server.md, CHANGELOG Known issues): a cycle can start
  between the in-cycle check and the read, and that read then runs during the cycle and freezes
  the server for its length; there is no debounce and no controller-backed idle window.
- Tests: `tests/test_ini_settings.py` (predicate table with homing and unknown task states,
  open counts with a counting stand-in, the deferred read through the watch and
  GetMachineConfig, `TestOneAdmissionPath` with a reader whose opens block on an event: one
  read at a time across watch, GetMachineConfig and a reconnect, a queued reconnect dropping
  out, results dropped on a file name, generation, close or gone change; `TestIncompleteCache`;
  a deferred read finishing after `close()` or a newer connect, and an E-stop with the machine in cycle and a stand-in that would
  hold the interpreter lock for 2 s per open: zero opens across connect, GetMachineConfig,
  GetServerInfo, StreamStatus and the watch).

**GetMachineConfig**: `machine_config.py` builds `MachineConfig` from a polled `stat` plus the
connection's INI settings (`IniSettings.lookup`; no file is opened by the RPC). `ini_filename`
is read with `getattr(stat, "ini_filename", "")` in both the RPC and `build_machine_config` (a
status without it is tolerated), and an empty name ends as `ini_readable = false` like any file
that cannot be opened.
- With no settings for the current file, the RPC polls, calls `_refresh_ini_settings_if_due`
  outside the lock (which reads only if that poll shows the machine not in cycle), and polls and
  builds again. If the first poll showed the machine in cycle and the second shows it idle, the
  second poll gets the same refresh and a third pass polls and builds: one refresh admitted by
  an idle poll per call, at most three status reads; a second poll still in cycle refuses after
  two, as before. The NC files directory (`_resolved_nc_files_dir`: `Path.resolve()` and
  `os.stat()`, which a hung mount can block) is resolved once before the passes with no lock
  held, never under the state lock; an `OSError` from it is raised only where the answer is
  built (`INTERNAL`), so a call refused in cycle is still refused as below. Still nothing: `FAILED_PRECONDITION`, `INI_NOT_READ_IN_CYCLE_MESSAGE`, trailing
  metadata `linuxcnc-grpc-reason: ini-not-read-in-cycle` (`REASON_INI_NOT_READ_IN_CYCLE`),
  aborted after the `try`. Refused rather than answered with `ini_readable = false`, by
  decision: a configuration silently missing its INI half misleads a client that plans motion
  from it, and `ini_readable = false` keeps meaning "the file could not be read". Once read,
  the RPC answers in cycle too.
- Status supplies limits, units, `axis_mask`, counts and `kinematics_type`; the INI supplies
  kinematics, coordinates, velocities, accelerations, home sequences and display hints.
- `stat.joint` always has 16 entries; only the first `stat.joints` are real, and only those
  are reported. The count is `real_entry_count` imported from the status mapper (see "Status
  mapper"), so GetMachineConfig lists exactly the joints GetStatus lists also when the count
  is zero, missing or not an int (then: the full list). `spindle_count` is the same rule
  applied to `stat.spindles` and `stat.spindle`, i.e. the number of spindles the status
  lists, not the raw `stat.spindles`. `machine_config.py` imports the mapper, never the
  service.
- Joint-to-axis mapping (`joint_axis_letters`) is only derived for `trivkins`: joint N drives
  letter N of `coordinates=` (default `XYZABCUVW`), letters may repeat (gantry). Any other
  module gives `joint_axis_mapping_known = false`. Do not guess a mapping for other kinematics.
- Extra joints get no letter. motmod's `num_extrajoints=` makes the **last** N joints extra
  joints: homed like any joint, not used by the kinematics, driven after homing by
  `joint.N.posthome-cmd` (motion(9); LinuxCNC's `sim/axis/extrajoints` samples). So only the
  first `joint_count - extra_joint_count(stat, joint_count)` joints are dealt letters; the
  extra joints keep their `JointConfig` with `axis_letter` empty and are in no
  `AxisConfig.joints`, while `joint_axis_mapping_known` stays true. Without this, default
  coordinates with four joints and one extra joint reported joint 3 as A. `extra_joint_count`
  reads `stat.num_extrajoints` with `getattr` and uses 0 unless it is a
  plain int from 0 to the joint count. No proto field was added: known mapping plus empty
  letter already says "drives no axis", and `TrajectoryStatus.num_extrajoints` has the count.
- A missing INI value is 0/empty (`home_sequence` is `optional`, since 0 is a real sequence).
  An INI file that can't be opened is not an error: `ini_readable = false`.
- INI values the proto cannot carry are treated like unparsable ones, with a warning in the
  log: `_ini_int` returns `None` (field left unset) for an integer outside int32, which would
  otherwise raise when assigned; `_ini_float` returns 0.0 for anything not finite (`nan`,
  `inf`, `1e999`, all of which `float()` accepts).
- Unit names are derived from `stat.linear_units`/`angular_units`, not from the INI strings
  (which may be `inch`, `mm`, `metric` or a number).
- `[DISPLAY]LATHE` and `BACK_TOOL_LATHE` (`_ini_flag`) count only `1`, `true` or `yes` (any
  case, whitespace stripped) as on, deliberately unlike AXIS, which treats any non-empty value
  as on.

**GetServerInfo**: returns `ServerInfo` (`server_version`, `linuxcnc_connected`,
`linuxcnc_version`, `error_channel_mode`, see "Errors") and always answers, also while the
server is waiting for LinuxCNC.
- It takes **no lock** and makes **no LinuxCNC call** (no `_abort_if_disconnected`, no
  `stat.poll()`). With `--in-process-commands` a send that waits for a task that does not
  answer stalls the whole process anyway, but no lock of the servicer may ever make a client
  asking which server it has queue behind a command. Keep it that way; `TestGetServerInfo` in `tests/test_connection.py` holds the lock in another thread
  and counts polls.
- `_connected` is read without the lock: one attribute read, and an answer that is out of date
  for a moment is harmless. It is the servicer's state, the same one health reports, so it
  does not show a crashed LinuxCNC either. Once LinuxCNC has been declared gone
  (`_linuxcnc_gone_reason`, a second lock-free read) it reports false.
- `server_version` is `linuxcnc_grpc.__version__`, read on every call. `__init__.py` is the
  one place `sync-versions.sh` writes it; do not copy the string anywhere else.
  `linuxcnc_service.py` does `import linuxcnc_grpc`, which cannot cycle: `__init__.py` sets
  `__version__` before its imports and loads the server modules lazily.
- `linuxcnc_version` is the cached `linuxcnc.version` module attribute (`self._version`), so
  it is set before LinuxCNC is connected and says nothing about whether LinuxCNC is running.
  The servicer's placeholder `UNKNOWN_LINUXCNC_VERSION` (`"unknown"`), or anything that is not
  a string, is sent as an empty string. `LinuxCNCStatus.version` still sends the placeholder
  as it is (1.0 behaviour).
- A 1.0 server has no such RPC and answers `UNIMPLEMENTED` (measured with grpcio: details
  "Method not found!"). That is the documented way for a client to tell a 1.0 server from a
  later one.
- The mock reports `MOCK_SERVER_VERSION` (`0.0.0-mock`, deliberately not a release number, and
  repeated in the Go, Node and Rust tests) and `MOCK_LINUXCNC_VERSION`, which its status uses
  too.
- `stops_not_taken` (field 5) is `CommandScheduler.stops_not_taken`, a property computed from
  the hold's two lists on every read; GetServerInfo reads it once, without the scheduler's
  mutex or any other lock. The mock reports 0 (its LinuxCNC takes everything at once) and
  answers every stop like any command, `acknowledged` true.
- **Identity** (fields 6 and 7): `server_instance` is `_process_instance`
  (`secrets.token_hex(8)`, made once in the servicer constructor; per servicer on purpose:
  each servicer counts its own generations, so two in one process need different
  instances). `connection_id` is
  `_connection_identity`, rebuilt by `_swap_in_connection` with the generation
  (`_connection_id_for(generation)`: `<instance>-<generation>`, "" for generation 0), sent
  only while `linuxcnc_connected` (so "" before the first connect and once gone). One
  attribute read, no lock, like the rest of this RPC. The same id is stamped where each
  answer is produced, never from "the current one" later:
  - `LinuxCNCStatus.connection_id` (field 21) in `_poll_and_map_status`, whose caller holds
    the state lock; a connect swaps `_stat` and the generation in one hold of that lock, so
    the id is that of the channel just read (the GetStatus retry after `_reconnect` too).
  - `ErrorMessage.connection_id` (field 5) in `_poll_error_channel`, read under the state
    lock before the poll and returned as a `StampedErrorRead` (`_with_connection_id`, only
    for a plain 2-tuple); `ErrorBroker` takes the id only from that type (a plain tuple of
    any other shape is logged and dropped, as before) and keeps it in
    `BufferedError.connection_id`.
  - `CommandResponse.connection_id` (field 7) on the `RCS_DONE` path of
    `_send_holding_the_turn`, from `dispatch_generation` (read with the turn held, which a
    connect needs), and only when `_status_can_judge` was true and the message went through
    a helper whose attachment a check confirmed (`_sent_through_an_unverified_helper`,
    reading `HelperCommandChannel.last_message_taken_through_unverified_helper`, which
    `_forward` records from the process that answered when a message is taken and
    `begin_command` resets; not "the helper held now", which another command's
    `restart_if_lost` may have replaced after the reply; no lock). A helper is confirmed
    (`_HelperProcess.attachment_verified`) when a `_check_linuxcnc_instance()` that took it
    before reading /proc (`helper_for_an_attachment_check`, the running checked helper)
    passes (`confirm_attachment`): the connect's check, the one every command that is not a
    stop makes with the turn held, the instance watch's. A check that cannot be made (no
    `/proc`, a foreign IPC namespace) or finds only guessed keys removed confirms too, by
    decision: otherwise no answer would ever carry an id there, and the id is documented as
    only as good as the gone checks. A helper started for a stop without the status check is
    never confirmed. Not covered (the PR's known limit, like `acknowledged` and the stop hold
    for an unconfirmed helper): a command that is not a stop whose checked helper dies after
    its check and is replaced by another RPC's `restart_if_lost` before its hand-over is
    written through the replacement; its response then has no id. So empty for a stop after gone, for a stop whose
    helper was started in its call (it opened whatever LinuxCNC runs now), for a stop
    through a checked helper `restart_if_lost` started after the last check (after a
    LinuxCNC restart nothing has noticed it can be attached to the new LinuxCNC), and for a
    serial from another LinuxCNC's status. Empty whenever `linuxcnc_serial` is unset and
    from WaitComplete.
  - A status or error channel replaced after a stall keeps the id (same generation), so
    `_replace_status_channel` runs `_check_linuxcnc_instance()` after the two polls and
    before publishing (a restarted LinuxCNC removed the segments the pinned old channels
    are attached to: gone, `StatusUnreadable`, not published; `_abort_status_unreadable`
    answers `linuxcnc-gone` when the gone reason is set, so the detecting call says so, and
    WaitComplete's `StatusUnreadable` handler answers its gone response). It also runs the
    check when the new object's first poll raises `linuxcnc.error`, before that error takes
    the reconnect path: a LinuxCNC that is starting again is then found gone
    (`StatusUnreadable`) instead of reconnected to,
    and `_replace_error_channel`
    runs it before its first (destructive) poll. Linux only, like the check itself.
    Every reconnect changes the id, also to the same LinuxCNC (the safe direction). The mock
    reports `MOCK_SERVER_INSTANCE`/`MOCK_CONNECTION_ID` on all of them.
  - Limit: the id names the server's connection. It is only as good as the gone checks
    (`connection-lifecycle.md`); a restarted LinuxCNC that none of them catches keeps the id.


**Status mapper (`linuxcnc_mapper.py`)**:
- **Only real joints and spindles are reported.** `stat.joint` always has 16 entries and
  `stat.spindle` always has 8 (measured on the 2.9 sim: 3 joints and 1 spindle configured, 16
  and 8 listed). `LinuxCNCStatus.joints` gets the first `stat.joints` of them and `spindles`
  the first `stat.spindles`; 1.0 sent all 16 and 8. `limits.limit_flags` and `limits.homed`
  (`stat.homed` is as long as `stat.joint`) are cut to the same joint count. `axes` is not
  touched (`axis_mask` says which are real), nor is `limits.misc_error`.
- The count rule is `real_entry_count(reported_count, listed_entry_count)`: the reported count
  is used when it is a plain `int` (not `bool`) with `0 < count < len(list)`; anything else
  (missing attribute, wrong type, 0, negative, larger than the list) means the whole list. It
  is the rule of `_validate_joint_index`/`_validate_spindle_index`, written out again in the
  mapper because the service imports the mapper. Change both together. `machine_config.py`
  imports `real_entry_count` itself.
- `limits.misc_error` is `list(stat.misc_error)`: LinuxCNC's own array, whose length is not
  the joint count. Do not pad or cut it to the joints (1.0 sent one zero per joint).
- A status shaped like LinuxCNC 2.8's (no `ini_filename`, `num_extrajoints`,
  `tool_from_pocket` or `misc_error`, and `id` for `motion_id`) still maps: each is read with
  `getattr` and a default (and `motion_id` falls back to `id`). That is tolerance kept in the
  mapper; the server does not support 2.8 (see "LinuxCNC version"). `tests/test_linuxcnc_mapper.py`
  builds a strict 2.8-shaped status (`status_shaped_like_linuxcnc_2_8`) that raises on any
  other missing attribute; a new attribute read must be checked against it.
- `tool.tool_table` leaves out entries with id 0 (as 1.0 did; keeping empty slots would
  change what existing clients receive), while `tool.pocket_prepped` is an index into
  LinuxCNC's own table. So each returned entry carries `ToolEntry.table_index`
  (`optional int32`, field 16): its index in `stat.tool_table` before filtering. A client
  finds the prepped tool by matching `pocket_prepped` against it. Measured on the 2.9 sim
  (`sim/axis`): the table came back as ids `[-1, 1, 2, 3, 99999, 4]` with indices 0..5 (slot 0
  is the spindle slot and holds id -1 when no tool is loaded, so nothing was filtered), and
  after `T4` `pocket_prepped` was 5, matching the entry with id 4. It is `optional` because 0
  is a real index and a 1.0 server sets nothing, and because an optional field is not a
  required property in ts-proto object literals. LinuxCNC's binding builds `stat.tool_table`
  with one entry per table index and skips none (read in `emcmodule.cc`), so
  the position in that tuple is the index. So an entry's id can be -1 (an empty slot; only
  id 0 is left out), and the proto comment and `api-reference.md` tell clients to ignore
  entries whose id is not positive. The e2e test
  `test_get_status_tool_table_entries_carry_their_table_index` requires a non-empty table,
  prepares a tool with MDI `T<n>` (one that is not prepared or loaded already, preferring an
  id that differs from its index) and requires exactly one entry with
  `table_index == pocket_prepped`, with id n.
