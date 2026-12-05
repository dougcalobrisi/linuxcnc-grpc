---
paths:
  - "src/linuxcnc_grpc/error_broker.py"
  - "src/linuxcnc_grpc/linuxcnc_service.py"
  - "tests/test_error_broker.py"
---

**Errors (`error_broker.py`)**: LinuxCNC's NML error channel is one queue and
`error_channel.poll()` removes what it returns; there is no peek. Verified on the 2.9 sim: a
second reader (same or other process) gets nothing after the first read, and re-posting is
impossible because `operator_message` enqueues a new message the server would read again. So
the server cannot hide its reading from the GUI; never claim it can.
- `ErrorBroker` is the **only** caller of `error_channel.poll()` (through
  `_poll_error_channel`, which takes the servicer lock). One daemon thread
  (`linuxcnc-error-reader`) reads, stamps each message with a sequence (from 1) and a
  read-time timestamp, keeps the newest `DEFAULT_ERROR_BUFFER_SIZE` (256) in a deque, and wakes
  subscribers through one `threading.Condition`.
- Modes (`--error-channel`, `error_channel_mode`): `on-demand` (reads only while
  `subscriber_count > 0`, which is 1.0's effect on the GUI), `always` (reads from the
  connect on), `off` (never reads; `StreamErrors` aborts `FAILED_PRECONDITION`), and `auto`
  (the default of `create_server`, `serve` and the CLI), which reads like `on-demand` or
  `always` as decided below. The explicit three behave exactly as before and never ask
  for `[DISPLAY]DISPLAY` (the connect still reads the INI values GetMachineConfig uses, see
  "INI settings").
- **Why the default reads on a machine without a GUI** (all measured on the 2.9.4 sim):
  LinuxCNC's error queue holds exactly 25 messages. With it full, the task waits 5.0 s for
  each further message (once per message: a soft-limit refusal is three messages, 15 s) and
  then drops it. During the wait the task reads no command from anyone: a jog stop sent
  0.7 s into a jog stopped the axis 4.61 in later instead of 0.11; an abort 1.5 s into an
  MDI move 4.65 in later instead of 0.13. Motion already queued continues, a program of
  short segments stood still for 5 s, and the status (position, echo) is frozen. A stalled
  send showed `acknowledged` false only sometimes (2 of 13). One reader taking one message
  ends a stall at once. Every GUI shipped with LinuxCNC reads the queue every 50-200 ms
  (axis, gmoccapy, gscreen, touchy, qtvcp, tklinuxcnc, read in their sources); `halui`
  never reads it, `linuxcncrsh` only when its client asks. Server modes on a headless
  machine: `on-demand` without a subscriber and `off` stall from the 26th error;
  `on-demand` with a subscriber and `always` had 0 stalls in 100 errors and under a flood
  of about 300 messages/s (sends waited up to 75 ms). With `always` on a machine *with* a
  GUI, the GUI received 19 of 100 messages. So neither old choice fits both machines:
  `on-demand` by default stalled every headless machine, `always` by default takes most
  popups from every GUI. Hence `auto`. Do not change the default back to `on-demand`
  without re-measuring a headless machine.
- **How `auto` decides** (`_auto_error_mode_for`, called by `_connect` before it holds
  anything, on the first connect and on every reconnect; the decision is applied in the lock
  hold that publishes the channels, and the reader polls under that lock, so it never reads a
  new channel under the old decision): take `[DISPLAY]DISPLAY` from the connection's INI
  settings (read in the one pass, see "INI settings"; `_read_display_setting`), take the first whitespace-
  separated word (LinuxCNC's launcher runs `$1` of the value and passes the rest as
  arguments, so `qtvcp qtdragon`, `gmoccapy -c x`), its basename, lower-cased
  (`display_program_name`). If it is in `DISPLAYS_THAT_READ_ERRORS` (`error_broker.py`:
  axis, profile_axis, gmoccapy, gscreen, touchy, qtvcp, tklinuxcnc, tkemc; profile_axis is
  a sample config's AXIS-under-profiler, tkemc is the launcher's alias of tklinuxcnc; and
  the third-party qtpyvcp, probe_basic, probe_basic_lathe, tnc, monokrom_mill,
  monokrom_plasma, flexgui, read in their public sources: QtPyVCP's default config loads
  its notifications plugin, which polls `error_channel()` every 200 ms, and Flex GUI polls
  it in its status update; `mdro` does not read it and is left out) the
  broker reads like `on-demand`, otherwise like `always` (`auto_mode_for_display`):
  `dummy`, `linuxcncrsh`, `halui`-only setups, custom programs, `headless`, an empty value,
  a missing section, an unreadable INI, a `find` that returns no string, no `ini_filename`. Nothing in it raises: a connect must not fail over the INI. The decision
  is logged at INFO in one line naming the value and the mode, plus "pass --error-channel
  on-demand if this display reads LinuxCNC's error messages itself" when it chose
  `always`. Measured with `auto` (2.9.4 sim, no `StreamErrors` client): `DISPLAY = headless`,
  60 refused MDI lines at 1/s then 60 back to back: `always` chosen, no stall, every line
  answered within 0.16 s; `DISPLAY = axis` with nothing reading, 30 back to back: `on-demand`
  chosen, lines 26-30 each stalled 5 s (as `on-demand`); `DISPLAY = axis` with a stand-in that
  polls like AXIS, 60 at 1/s then 60 back to back: no stall, the stand-in received all 120.
- **Provisional `always` after a connect in cycle.** With no INI settings (the machine was in
  cycle at the connect) `auto` is decided as `always` and one WARNING line says it is for now,
  why, and that `--error-channel on-demand` avoids it. When the deferred read is made
  (`_refresh_ini_settings_if_due`) the mode is decided as usual, applied under the state lock
  only if the connection generation is unchanged, and logged with the usual INFO line. Why
  `always` and not `on-demand`: a machine with no reader of the error queue stalls on the 26th
  message and stops then land seconds late; a GUI losing some popups until the cycle ends is
  the smaller failure. `GetServerInfo.error_channel_mode` reports `always` meanwhile (what the
  reader does; no new string value, clients match on the documented set). A mid-cycle
  reconnect on a machine with a GUI therefore reads errors the GUI would have taken, by
  decision. Before the first connect the broker's `effective_mode` is `None` and it reads
  nothing, even with a subscriber (there is no channel). `ErrorBroker.decide_auto_mode`
  sets the effective mode under the broker's condition and notifies (the reader waits
  without a timeout); lock order servicer lock, then condition, as elsewhere.
- **The mode is checked again under the servicer lock right before every poll**
  (`_poll_error_channel` asks `ErrorBroker.may_read_now()`). The reader's own check is
  made without that lock, so a reader that passed it and then waited for the lock while a
  connect switched `auto` from always to on-demand would otherwise take one message with
  no subscriber (reproduced; `test_reader_waiting_for_the_lock_during_a_switch_to_on_demand_takes_nothing`).
- The servicer constructor and `ErrorBroker` keep `on-demand` as their default, so a
  directly constructed servicer (every unit test) never starts reading on its own; a test
  of `auto` passes it explicitly and sets `linuxcnc.ini(...).find` on the mocked module (a
  bare `MagicMock` answer is not a string and counts as "not recognised", i.e. `always`)
  before the servicer is built, since the constructor's connect makes the one read.
- `GetServerInfo.error_channel_mode` is `broker.effective_mode or broker.mode`: the mode
  the reader follows, `auto` while undecided. One attribute read, no lock. The mock reports
  `always` connected and `auto` disconnected.
- The e2e test `TestE2EErrorChannelWithoutAGui` (CI's sim runs `DISPLAY = headless` and the
  server in its default mode) sends 30 `M999` lines with no subscriber and requires each
  SendCommand + targeted WaitComplete under 2 s and `status.errors` filled; it skips (which
  CI counts as a failure, it is not in `TOLERATED_SKIP_REASONS`) if the server reports
  anything but `always`. It ends with a mode change so the task's `RCS_ERROR` from the last
  bad line does not reach later tests.
- `StreamErrors` only subscribes (`ErrorSubscription`, a context manager, so a closed generator
  unsubscribes). It sends the response headers right after subscribing, so clients can tell the
  subscription is live. `StreamErrorsRequest.replay_buffered` starts at the oldest buffered
  message. Every subscriber gets every message that is still in the buffer when it asks; a
  subscriber more than a buffer behind loses the overflow with no error, visible only as a jump
  in `sequence`.
- `LinuxCNCStatus.errors` is filled by `_poll_and_map_status` from `ErrorBroker.recent(
  STATUS_ERRORS_LIMIT)` (newest 20), in `GetStatus` and `StreamStatus`. It is empty when nothing
  has been read (`off`, `on-demand` with no stream so far, `auto` before its decision or
  when it chose `on-demand` and no stream was open).
- `read_available()` drains synchronously and is what unit tests drive; the thread loop only
  adds the mode gate, the 50 ms idle sleep and a 1 s backoff after a failed poll.
- **A read that timed out is not a message.** When LinuxCNC's task holds the error buffer's
  semaphore, `error_channel.poll()` waits the read timeout and returns
  `(-1, 'unrecognized error -1')` (`Error_poll` in `emcmodule.cc` hands on `NML::read()`'s
  -1 as the type), and the channel raises `Error buffer invalid` for good afterwards (the
  same `valid()` gate as the status). `_poll_error_channel` drops the -1 result
  (`_is_timed_out_error_read`; kind -1 is never a LinuxCNC message type) and replaces the
  channel like the status one (`_replace_error_channel`, same schedule and gate). The first
  poll of a new channel is destructive like any poll, so a message it reads is published, not
  discarded, and it is made only after the `may_read_now()` re-check under the lock: a
  replacement is read under the same mode decision (`auto` included) as any read, and in
  `on-demand` without a subscriber none is tried. With `always` (the `auto` result on a
  machine without a GUI) the reader thread comes every 50 ms while the channel is pending;
  each such pass is the schedule and semaphore check only, so the bound of rule 4 holds
  (measured: one new error channel per hold). Before this, the fake message reached StreamErrors and `status.errors`, and the
  10 s wait stalled the server (measured with a synthetic hold of the error semaphore;
  natural hits of it were 0 in every run: the task writes errors rarely).
- Each message carries the `connection_id` of the connection whose channel it was read from
  (stamped in `_poll_error_channel`; see "GetServerInfo", Identity, in
  `status-and-config.md`). `sequence` is the process's and does not restart on a reconnect.
- `LinuxCNCServiceServicer.close()` stops the reader thread.
