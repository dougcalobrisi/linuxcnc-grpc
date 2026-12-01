---
paths:
  - "src/linuxcnc_grpc/websocket_*.py"
  - "src/linuxcnc_grpc/stop_commands.py"
  - "src/linuxcnc_grpc/server.py"
  - "proto/websocket.proto"
  - "tests/test_websocket_*.py"
  - "tests/test_server_options.py"
  - "tests/mock_server.py"
  - "docs/content/websocket.md"
  - "docs/content/server.md"
  - "packages/node/src/browser/**"
  - "pyproject.toml"
---

**WebSocket bridge (`websocket_bridge.py`, `websocket_client.py`)**: an optional WebSocket
endpoint carrying the gRPC API for clients that cannot speak gRPC (web pages). Off unless
`--websocket-port` is given. User docs: `docs/content/websocket.md`. The wire contract is
the header of `proto/websocket.proto`; keep it, the docs and the code saying the same thing.
- **A proxy to the gRPC port, not a second front end to the servicers (by decision).** The
  bridge opens one gRPC channel to the server's own port and forwards raw bytes
  (`channel.unary_unary(method).future(...)` / `unary_stream(method)` with no serializers).
  It never calls a servicer. The servicers depend on real gRPC context behaviour: `abort`
  raises, the return value of `add_callback`, `send_initial_metadata` in StreamErrors,
  `set_code` in WatchValues. A proxy keeps all of it, needs no fake context, carries the
  health service, and works in front of `tests/mock_server.py` unchanged. The cost is one
  loopback hop per call. Do not add direct servicer dispatch. The channel sets
  `grpc.enable_http_proxy` 0: the target is this machine.
- `websocket_bridge.py` imports without `linuxcnc` or `hal`, so it does not import `server.py`
  or the services. `test_bridge_and_client_import_without_linuxcnc_or_the_server` checks it.
- **Envelope**: `proto/websocket.proto`, package `linuxcnc.websocket`. `ClientFrame{call_id,
  start | cancel}`, `ServerFrame{call_id, headers | message | end}`. `end` (`CallEnd`, a gRPC
  status code and message, and `reason`) is always the last frame of a call. `CallStart.timeout_ms` becomes
  the gRPC deadline, counted from the frame's arrival, for every call that is not a stop; 0
  ends such a call at once with `DEADLINE_EXCEEDED`. A stop has no deadline (below). `websocket.proto` is generated for Python and Node only: it is not in
  the Go or Rust generation and not in `packages/rust/proto`.
- **`CallEnd.reason` (by decision a narrow field, not a metadata map)**: the value of the
  server's `linuxcnc-grpc-reason` trailing metadata, so WebSocket clients can tell LinuxCNC's
  state from a transport failure as gRPC clients can. Four values, each with the status the
  server sets it on: `not-connected`, `linuxcnc-gone` and `status-unreadable` with
  `UNAVAILABLE` (see "Trailing metadata on not-connected"), and `ini-not-read-in-cycle` with
  `FAILED_PRECONDITION` (GetMachineConfig, see "GetMachineConfig"). Only the first two mean
  LinuxCNC is not there; the comment on `CallEnd.reason` in `websocket.proto` lists all four
  and says so. `_reason_of_finished_call(call, status_code)` reads
  `grpc_call.trailing_metadata()` of a finished call (unary in `_unary_call_done`, streams at
  the end of `_forward_stream_messages`), takes only `REASON_METADATA_KEY` with a `str`
  value, and gives `""` on any failure, so reading it never changes how a call ends.
  **It reads only for `STATUSES_THAT_CARRY_A_REASON` (`UNAVAILABLE`, `FAILED_PRECONDITION`),
  never for every status:** a call the bridge cancels just as the server's `UNAVAILABLE`
  completes can end `CANCELLED` with the server's trailers recorded (reproduced with grpcio's
  completion handler), and a call the bridge ended must not carry a reason. A new reason on
  another status needs that status added there (before `FAILED_PRECONDITION` was,
  `ini-not-read-in-cycle` arrived as `""`). Everything the bridge ends itself (refusals, a waiting call
  cancelled or past its deadline, a connection that ended, a bridge failure) has `""`.
  `REASON_METADATA_KEY` is repeated in `websocket_bridge.py` (it imports no service);
  `TestReasonMetadata::test_metadata_key_matches_the_services` keeps it equal. A general
  metadata map was not added: no other metadata the server sets is meant for clients, and
  forwarding all of it would pass on whatever gRPC or a proxy adds.
  `TestReasonMetadata` (mock with `_linuxcnc_connected = False`;
  `test_only_the_statuses_the_server_sets_it_with_carry_the_reason` goes through every gRPC
  status on the unary and the stream path; `test_failed_precondition_carries_the_reason`,
  `test_failed_precondition_without_the_metadata_has_no_reason`) and the Node suite's
  "mock server waiting for LinuxCNC" (`tests/mock_server.py --disconnected`) check it.
- Methods are looked up in `build_method_table()`, built from the pb2 service descriptors
  (LinuxCNCService, HalService, `grpc.health.v1.Health`), which says unary or
  server-streaming: 23 methods (12 + 9 + Check and Watch). Client-streaming methods are left
  out. A new RPC is carried without a change in the bridge; the browser client needs a typed
  method added by hand (`browser/client.ts`). An unknown method ends the call with
  `UNIMPLEMENTED`, "Unknown method: " and the name as the client sent it, cut to
  `MAX_UNKNOWN_METHOD_NAME_CHARACTERS` (200) with "..." after it when it is longer (the name
  can be as long as a frame; it is the only place the bridge repeats a name it does not
  know). `test_method_table_lists_every_rpc_with_its_kind`,
  `test_unknown_method_with_a_long_name_is_answered_with_the_start_of_it`.
- **Handshake**: subprotocol `WEBSOCKET_SUBPROTOCOL` (`linuxcnc-grpc.v1`), so the format can
  change under a new name. A missing or different subprotocol is refused by `websockets`
  with HTTP 400, a refused origin with HTTP 403 (both measured on websockets 15.0.1, 16.1.1
  and 17.4). `compression=None`. `open_timeout` is `OPEN_TIMEOUT_SECONDS` (5.0).
  `process_request` (`_refuse_handshake_when_full`) answers 503 over the connection limit.
- **Close codes** (`_read_frames`, `_start_call`, `_handle_connection`): text frame 1003
  (`binary frames only`), a frame that does not parse 1007 (`not a ClientFrame`), a
  `ClientFrame` with neither `start` nor `cancel` (an empty frame included) 1007, a `start`
  whose `call_id` is in use 1008, a message in more than `MAX_MESSAGE_FRAGMENTS` (64) plus one
  per `_MIN_AVERAGE_FRAGMENT_BYTES` (1024) fragments 1008 (`message in too many fragments`;
  `websockets` before 17.4 keeps every fragment of an unfinished message, empty ones
  included, so `_receive_message` reads with `recv_streaming` and counts), a message over
  `max_size` 1009 (from `websockets`), a connection not built on `QueuedWriteSocket` 1011
  (`unsupported websockets version`), an exception out of the reading loop that is not the
  connection closing 1011 (`WebSocket bridge failure`, see the end of a connection below),
  server shutdown 1001 (`server shutting down`). A
  stalled client gets no close frame: its socket is shut down.
- **`headers` is sent for streams only**, after `grpc_call.initial_metadata()` returns, unless
  the call has already failed (then only `end`), or fails while the frame waits to be queued
  (the frame is dropped; see "Sending"). StreamErrors sends its metadata explicitly
  once subscribed. The other streams send it with their first message, so `headers` arrives
  just before that message (for WatchValues, with the first change). Unary calls send
  `message` and `end` only.
- **A `start` whose `call_id` is in flight closes the connection (1008) (by decision).**
  Answering on that id, as an `end` with `INVALID_ARGUMENT`, would give the client two `end`
  frames for one id and no way to tell which call each belongs to. A call id belongs to its
  call from the `start` until the call's `end` is in the send queue; both happen under
  `_BridgeConnection._state`, so a later call with the same id has all its frames after that
  `end` (`test_call_id_stays_taken_until_the_end_of_its_call_is_queued`). Both clients keep
  an id until its `end` arrives once the `start` may have reached the server, also after a
  local cancel, abort, timeout or stream overflow; a `start` that certainly did not (the
  browser client's still in its outgoing queue, the Python client's not yet begun by its writer) is
  dropped and frees its id at once (see "Python client" below); `test_call_id_of_a_running_call_closes_the_connection` and the Node test "never
  start a call on the id of a call given up locally" pin the two sides.
- **One rule for the end of a connection, whoever ends it (by decision).** The client leaves
  (close frame or dropped TCP), the server shuts down, the client breaks the protocol, or the
  client takes no data, or the bridge fails while reading: `_BridgeConnection.end()` sets
  `_ended` and `_ended_at` and cancels the connection's long-running calls, **the streams
  and the WaitComplete calls** (`is_long_running`); `serve()` then runs
  `_let_unary_calls_finish`, which waits until
  `_ended_at + peer_end_unary_grace_seconds` (`PEER_END_UNARY_GRACE_SECONDS`, 5.0) for the
  connection's short unary calls (every unary call but WaitComplete; the wait looks at
  `not is_long_running`, so it does not depend on when gRPC reports a cancel): those handed to gRPC finish, and those waiting for a place are
  still handed on by the dispatcher if their turn comes in that time. `hand_on_waiting_call`
  checks the same bound under `_state` (`_unary_grace_is_over_locked`): a call it takes after
  that time is dropped (`CANCELLED` "WebSocket connection closed", unforwarded, place given
  back), even if the connection's thread has not dropped the others yet
  (`test_call_handed_on_after_the_time_after_the_end_is_not_forwarded`). Then it cancels the
  handed-on calls still running, **except stops** (below), and drops (`_end_waiting_call`,
  never forwarded) the ones still waiting. `_read_frames` checks `_ended` after every message, so nothing read after
  that point starts a call. Reason: a `SendCommand` is handed to gRPC as it is read (it
  never waits), so a stop the client sent is already on its way when the connection ends,
  and cancelling it because the bridge (not the client) ended the connection would turn
  "stop, then a bad frame" into no stop. The bound keeps a unary call that does not return
  (a ReadFile on storage that does not answer) from holding a worker for a client that is
  gone, and keeps a connection's backlog of waiting calls from running long after it left.
  A `cancel` read earlier still wins.
  - **WaitComplete ends with the connection, like a stream (by decision).** Cancelling a
    wait changes nothing on the machine: it stops watching a command that runs on, and
    nobody is left to read its answer. Until this was so, a WaitComplete with a long or
    infinite `timeout` held its long-running place and its server worker for the whole
    grace time after its page had gone, and held `close()` (and so, in `serve()`, the stop
    of the gRPC server) for those 5 s. Measured on macOS, backend built like the real
    server, 3 runs each: `close()` with a WaitComplete pending 0.001 to 0.002 s (5.00 s
    before), with a stream open 0.001 s, with a held GetStatus 5.01 s (the grace time,
    unchanged); the places of a connection that dropped with 4 waits were free again after
    0.31 to 0.33 s, the linger for cancelled calls (5.3 s before).
    `test_wait_complete_of_a_client_that_left_is_cancelled_at_once`,
    `test_close_does_not_wait_for_a_wait_complete`.
  - **A failure while reading is an end like any other.** `serve()` catches `Exception`
    (not `BaseException`) from `_read_frames` besides `ConnectionClosed`: it is logged
    ("Reading a WebSocket connection failed in the bridge; ending it") and the connection
    ended with `end_and_close(1011, "WebSocket bridge failure")`, so the short unary calls
    handed on get the grace time. Before, such an exception went straight to the `finally`,
    which cancelled every call that is not a stop at once. No input is known that raises
    one (a text frame with bad UTF-8 becomes `ConnectionClosed` 1007); it guards against a
    fault in the bridge or in `websockets`.
    `test_failure_while_reading_ends_the_connection_like_any_other_end`.
  - **A stop is never cancelled because its connection ended.** `_start_call` decodes every
    `SendCommand` request once (`stop_commands.encoded_request_only_stops_things`, shared with
    the Python client; the request no larger than
    `MAX_COMMAND_REQUEST_BYTES`) and sets `_BridgedCall.is_stop`; `serve()`'s `finally` skips
    those calls. Reason, from grpcio's server and reproduced by the test below: the server's
    servicer sends a stop whatever became of its client, but only once its handler runs, and
    a call cancelled while it still waits in the command pool's queue (every thread busy: 14
    commands and stops in LinuxCNC's waits fill it) is dropped by gRPC before the handler is
    called, so the cancel after the grace time turned "stop, then the page closed" into no
    stop. The connection does not wait for the stop beyond the grace time: its thread ends,
    the bridge forgets it, and only gRPC's done-callback keeps the connection object until
    the call ends (`_finish_call` then finds the sending thread gone and queues nothing).
    What still ends a stop early: only `channel.close()` in `close()` after the wait below.
  - **A stop's `timeout_ms` is not applied** (by decision). `_start_call`
    sets `call.deadline = None` for a stop, so `_hand_call_to_grpc_locked` hands it on with no
    gRPC deadline and never refuses it as past its deadline, and the `timeout_ms` 0 refusal
    and the grace cutoff (`_unary_grace_is_over_locked`, hardening only: no path reaches it
    for a stop) skip it. Its `end` is the server's answer whenever that comes. Why no
    deadline at all, not a long one: any deadline can pass while the stop waits for a thread
    of the server's command pool, and gRPC then drops it before its handler runs (measured with
    `stop_queued_behind_busy_command_threads(stop_timeout_ms=50)`); a "long
    enough" value is a guess about how many stops and LinuxCNC waits are ahead, and the
    server bounds a stop's RPC itself. Why no bridge timer that answers `DEADLINE_EXCEEDED`
    at the timeout while the call runs on: it needs a timer for calls handed to gRPC (the
    dispatcher's heap is only for waiting calls), a second caller of `_finish_call` racing
    gRPC's done-callback, and a decision on when the place among the 256 is given back, and
    it throws away the real answer (an E-stop answered `RCS_ERROR` `not_sent` after 5.2 s).
    The included clients end the call for their caller at the timeout (plus their 1 s
    margin) and keep the id until `end`, as they do for a `cancel`. One sentence covers
    cancel, deadline and the end of the connection: **the bridge never ends a stop.** 0 is
    forwarded too: under this rule the timeout decides nothing at the bridge, and its
    realistic source is a computed budget (`max(0, deadline - now)`) in a cleanup path that
    sends a jog stop. Costs: a third-party client with no timer of its own waits past
    `timeout_ms` for a stop's `end`; stops that used to end at their deadline stay in
    `_stops_in_flight` and among the 256 until answered, and `close()` waits for them up to
    the same 12 s. Tests: `test_a_stop_with_zero_is_forwarded_without_a_deadline`,
    `test_stop_whose_deadline_passes_in_admission_is_forwarded_without_one`,
    `test_stop_whose_timeout_passes_while_it_waits_for_a_command_thread_is_carried_out` (all
    three fail with the old rule).
  - **A `cancel` frame for a stop is ignored** (`_cancel_call` returns for `call.is_stop`),
    for the same reason: a stop cancelled while it waits for a command thread is dropped by
    gRPC before its handler runs. Reproduced before the change with
    `stop_queued_behind_busy_command_threads()` and a cancel for the stop: the answer was
    `end` CANCELLED ("Locally cancelled by application!"), the servicer never saw the stop's
    serial and the command queued with it ran. Now the call runs to its answer (it has no
    deadline) and its `end` is that answer. A stop never waits in the bridge
    (`take_call_slot` hands every SendCommand on), so `_end_waiting_call` is not involved.
    Cost: a client that cancels a stop keeps its id, and one of the 256 `SendCommand` places,
    until the server answers, which is what a stop costs anyway. Neither included client
    sends such a frame (see `websocket-clients.md`); the protocol already says a client must
    cope with a real answer after a cancel.
    `TestCancelFrameForAStop::test_cancel_frame_does_not_drop_a_stop_that_waits_for_a_command_thread`
    (the cancels for the stop and for the command, then a GetStatus whose `end` shows both
    cancels were read; the stop's `end` is OK with its `CommandResponse`, the command's is
    CANCELLED and it never runs; it fails with the early return removed).
    The bridge keeps the gRPC calls of the stops handed on in `_stops_in_flight`
    (`watch_stop_in_flight`, from `_hand_call_to_grpc_locked`: `_state` then `_lock`; removed
    by a done-callback, `_forget_stop_in_flight`).
    `test_stop_waiting_for_a_command_thread_survives_the_end_of_its_connection` (a backend
    built like the real server with 8 workers, its 4 command threads held, a stop and a
    command queued behind them, the WebSocket closed, the grace time over: the stop's
    handler runs once a thread is free, the other command's never does),
    `test_stop_of_a_client_that_left_is_not_cancelled_after_the_grace_time`,
    `test_unary_call_of_a_client_that_left_is_cancelled_after_the_grace_time` (a held
    GetStatus; the tests' stand-in for a unary call the end does not cancel is
    `start_held_status_call`, not a WaitComplete).
  - **Stops in flight are not bounded per connection (by decision), and they count towards
    the 256.** A stop at the command cap is still forwarded, so a connection can have any
    number of stops in flight; none is cancelled for the end of its connection, and each
    holds its request, a `_BridgedCall`, an entry in `_stops_in_flight` and a call on the
    server (a command pool thread or a place in that pool's queue) until the server answers,
    which with a task that does not answer is LinuxCNC's own wait per message written. A
    bound would have to refuse or drop a stop. A native gRPC client can do the same; what a
    flood of them costs is main's limit ("Stops first", "What it does not bound"). Because
    every SendCommand is counted, `MAX_COMMANDS_PER_CONNECTION` unanswered stops refuse
    that connection's commands that are not stops until one is answered; further stops
    still go.
    - **Measured cost** (RSS, macOS, Python 3.14.6, grpcio 1.76.0, websockets 17.4; the mock
      backend built like the real server with 8 workers and its 4 command threads held,
      E-stop frames, bridge and backend in separate processes; not measured on Linux or
      controller hardware): about 29 KiB per unanswered stop in the bridge (29,049 B at 2,000
      stops, 28,774 B at 10,000) and about 22 KiB in the server (22,217 / 22,194 B), which a
      native gRPC client's stop costs the server too. 10,000 stops were accepted within a
      few seconds. A stop's `ClientFrame` is 49 to 65 B (55 to 71 B on the wire, masked).
      What piles up: a frozen task answers one stop per message LinuxCNC waits on (about
      5 s each), so 10 stops a second make about 36,000 an hour, about 1 GiB/h in the bridge
      and 0.8 GiB/h in the server; a healthy machine with an E-stop loop at 10 Hz should
      grow by 4-5 a second (an E-stop is echoed in 150-200 ms, one write at a time; derived,
      not measured); a flood with no authentication, gigabytes within minutes, in whichever
      process has less memory.
    - **`STOPS_IN_FLIGHT_WARNING_STEP` (1000):** `watch_stop_in_flight` logs one WARNING
      (outside `_lock`) each time `len(_stops_in_flight)` reaches the next multiple above
      `_stops_in_flight_warned_at`; `_forget_stop_in_flight` lowers that (to the multiple
      at or below the number) only once the number is a whole step below it, so a number
      that goes up and down around a multiple does not warn at every answer. In practice:
      after the first warning, at 1,000, the next comes at 2,000, and 1,000 warns again
      only after every stop has been answered (0); a number that falls to 1 and climbs back
      to 1,000 does not warn again. The text names the count, "tens of KiB" each, and the
      causes (a stopped task, a client sending stops faster than LinuxCNC takes them). The
      done callback is added before the WARNING is logged, so a log handler that raises
      cannot leave an answered stop in `_stops_in_flight` (close() would wait for it).
      `test_a_warning_is_logged_every_thousand_stops_in_flight` (step 3),
      `test_the_warning_is_rearmed_only_a_whole_step_below`,
      `test_a_log_handler_that_raises_leaves_no_answered_stop_in_flight`.
    - **TCP backpressure was rejected** (stop reading a connection with N unanswered
      stops): measured with websockets 17.4 (`ping_interval = ping_timeout = 1`), a sync
      handler that stops calling `recv()` while 100 messages arrive has its connection
      closed with 1011 "keepalive ping timeout" (reading pauses once `max_queue`, 16, is
      queued, so the pong is missed), and then reads only 19 of the 100. A client counts
      the rest as written and fails them `UNAVAILABLE` without "This stop was not sent":
      lost without a report, in exactly the frozen-task case. Both sides default to
      20 s / 20 s, so it would come 20-40 s into a pause. It would also park a later E-stop
      behind that connection's jog stops and hold up its cancels. A global bound with the
      same backpressure loses stops the same way.
    - **If a bound is ever required: deferred forwarding.** Keep reading every frame;
      beyond N unanswered stops keep a newly read stop as (call id, request bytes, arrival
      time, rank) in a bridge-level parking queue, two FIFOs with E-stop/machine off first
      (as `stop_rank`), surviving the connection like stops in flight; each answered stop's
      done-callback forwards the next. It cuts the cost per stop to well under 1 KiB and
      bounds what reaches the server, but is still unbounded by count, adds a new owner of
      accepted-but-unforwarded stops (the shape of the server's removed stop sender thread,
      `stops-first.md`, "Tried and removed") and reorders across the server's passing limit.
  - Tests: `test_stop_followed_at_once_by_a_bad_frame_is_carried_out`,
  `test_start_before_a_bad_frame_runs_and_start_after_it_does_not`,
  `test_bad_frame_ends_the_streams_and_lets_unary_calls_finish`,
  `test_command_sent_just_before_leaving_is_forwarded` (40 departures, close frame and TCP
  drop), `test_frames_sent_after_the_bridge_began_closing_start_nothing`,
  `test_unary_call_of_a_client_that_left_is_cancelled_after_the_grace_time`,
  `test_cancel_frame_wins_over_the_grace_time`. A `cancel` can arrive after the call was
  carried out; `websocket.proto` and the docs say so.
- **Admission** (`_start_call`, under `_state`, in this order): `call_id` in flight (above),
  `timeout_ms` 0 for a call that is not a stop (`DEADLINE_EXCEEDED` "timeout_ms is 0: the
  deadline passed when the call arrived, and it was not carried out"; handed to gRPC, a
  timeout of 0 would mean no deadline), unknown method (`UNIMPLEMENTED` "Unknown method: ..." with at most 200
  characters of the name), request size (`max_request_bytes(method)`: `MAX_COMMAND_REQUEST_BYTES`
  64 KiB for `SEND_COMMAND_METHOD`, the whole `max_message_bytes` for `UPLOAD_FILE_METHOD`,
  `MAX_REQUEST_BYTES` 256 KiB for the rest; the bounds come from the 10000-character MDI line
  and a 1000-name WatchValues of 127-character HAL names,
  `test_request_limits_fit_what_the_methods_carry`), then `MAX_COMMANDS_PER_CONNECTION` (256)
  for `SEND_COMMAND_METHOD` (`/linuxcnc.LinuxCNCService/SendCommand` only; HAL's
  `SendCommand` is an ordinary short call). A command at the cap is still forwarded when
  `stop_commands.encoded_request_only_stops_things` (the request decoded with `linuxcnc_pb2`,
  then `only_stops_things`; a request that does not decode is not a stop) says it
  only stops something; it is counted like any command
  (`test_commands_have_a_limit_of_their_own_which_never_refuses_a_stop`). Then
  `MAX_LONG_RUNNING_CALLS_PER_CONNECTION` (4) for a long-running call, **a stream or a
  WaitComplete, counted together** ("Too many streams and WaitComplete calls on this
  connection (the limit is 4)"; until WaitComplete was counted, 13 of them on one connection
  took every long-running place of the bridge and every other page's streams and waits were
  refused: `test_one_connection_cannot_take_every_long_running_place_with_waits`,
  `test_stream_limit`). So a page that holds 4 streams cannot start a WaitComplete until one
  ends; the value stayed 4. Then the bridge-wide counts in `WebSocketBridge.take_call_slot` (True: a place was taken),
  and last, for a short call that found no place, the two waiting limits
  (`_reason_not_to_wait_locked`). Every refusal after the unknown method is
  `RESOURCE_EXHAUSTED` with the limit in the message, and no refused request is forwarded.
  A cancel for an unknown id is ignored. The gRPC call is created inside the `_state` hold
  (neither line waits for the server), so whoever ends the connection finds it in
  `_calls_by_id`; a waiting call is entered there too.
  - The per-connection counts (`_long_running_call_count`, `_command_count`) and the bridge-wide ones go
    down in `_finish_call`, when gRPC has finished the call, whether or not the client has
    read the answer: answers a client has not read never make the bridge refuse a stop
    (`test_stop_is_not_refused_because_earlier_answers_were_not_read`).
  - **`SendCommand` is outside both bridge-wide counts** (`take_call_slot` returns True at
    once for it), so no number of other calls, on this connection or others, can hold up or
    refuse a stop. Only its 256 per connection applies.
  - **Long-running calls** (every server stream, and WaitComplete): at most
    `max_long_running_calls` over all connections (`DEFAULT_MAX_LONG_RUNNING_CALLS` 13), and
    one more is refused with `long_running_limit_message()` ("Too many streams and
    WaitComplete calls through the WebSocket bridge (the limit is 13)"); it never waits,
    WaitComplete included. Each holds one of the gRPC server's general workers for as long as
    it runs, and the server's own budget (`LongLivedCallBudget`, 26 at 32 workers, all clients
    together) can refuse one the bridge forwarded: that `RESOURCE_EXHAUSTED` is passed on as
    any status is, at once.
    One that ends `CANCELLED` or `DEADLINE_EXCEEDED` keeps its place for
    `LONG_RUNNING_SLOT_LINGER_SECONDS` (0.3) in `_lingering_slot_free_times`: the handler on
    the server holds its worker until it notices (the real server looks every 0.25 s at most,
    `STREAM_ERRORS_WAIT_INTERVAL`), and the channel does not say when that has happened.
    `test_long_running_slot_is_free_again_soon_after_its_call_was_cancelled`,
    `test_cancelled_streams_started_over_and_over_do_not_take_every_worker`.
  - **Deadlines count from the frame's arrival, once.** `_read_frames` takes `received_at`
    as soon as the whole message has been received, before it is decoded, and `_start_call`
    sets `_BridgedCall.deadline` (`received_at + timeout_ms`) for every call that is not a
    stop (None for a stop, see above). Both hand-overs
    (the immediate one in `_start_call` and the dispatcher's) go through
    `_hand_call_to_grpc_locked`, which reads the clock, checks the grace cutoff
    (`_unary_grace_is_over_locked`) and the deadline, and creates the gRPC call with what is
    left, all in one `_state` hold. It never gives the place back; its caller does on a
    refusal. A call whose deadline passed before the immediate hand-over is refused `DEADLINE_EXCEEDED` ("The deadline passed before the
    WebSocket bridge could hand the call on; it was not carried out"), unforwarded, its
    place given back; a SendCommand that is not a stop too (it is the client's deadline, not a
    bridge count).
    No field means no deadline. `TestDeadlineCountsFromArrival` moves the bridge module's
    clock (`ClockAheadOfTime`) inside `take_call_slot` and in the frame decode, with the
    clock frozen, and checks the exact timeout handed to gRPC.
  - **Short calls** (everything else): at most `max_short_calls` in flight over all
    connections (`DEFAULT_MAX_SHORT_CALLS` 3, what `server.py` passes too from 7 workers on).
    Each can hold a general worker as long as a stream (a ReadFile or UploadFile on storage
    that does not answer), so they are few. Over the cap a short call waits (`add_waiting_call`) and is forwarded when a place
    frees. A new short call never takes a place while others wait (`take_call_slot` returns
    False whenever `_waiting_calls_by_connection` is not empty).
  - **Waiting calls** live in `WebSocketBridge._waiting_calls_by_connection`, an
    `OrderedDict` of one deque per connection: arrival order within a connection, and the
    connections take turns (`_next_waiting_call_locked` moves the served connection to the
    end). Thread `websocket-bridge-dispatcher` (`_dispatch_waiting_calls`) is the only place
    a waiting call is handed on (`hand_on_waiting_call`, with the time its deadline leaves);
    it also ends calls whose deadline passes while they wait, from a heap
    (`_waiting_call_deadlines`, pruned by `_drop_stale_deadlines_locked` on every pass, not
    only before it sleeps: under steady load it never sleeps
    (`test_deadlines_of_calls_handed_on_do_not_pile_up_while_a_place_is_always_free`)), with
    `DEADLINE_EXCEEDED` "The deadline passed while the call waited in the WebSocket bridge;
    it was not carried out". A `cancel` ends a waiting call `CANCELLED` ("Cancelled while
    the call waited in the WebSocket bridge") without forwarding. `_BridgedCall.is_waiting`,
    read and written under the connection's `_state`, decides who deals with a call: the
    one that finds it True and sets it False (dispatcher, cancel, deadline, end of
    connection). `test_connections_take_turns_and_each_keeps_its_order`,
    `test_call_that_arrives_while_others_wait_does_not_go_ahead_of_them`,
    `test_deadline_that_passes_while_waiting_ends_the_call_unforwarded`,
    `test_cancel_frame_ends_a_waiting_call_unforwarded`,
    `test_calls_waiting_when_the_connection_ends_are_still_handed_on`,
    `test_calls_still_waiting_when_the_time_after_the_end_is_over_are_dropped`.
  - **Waiting limits, per connection**: `MAX_WAITING_CALLS_PER_CONNECTION` (64; "Too many
    calls of this connection are waiting in the WebSocket bridge (the limit is 64)") and
    `max_waiting_request_bytes`, the bytes of the waiting requests together, equal to
    `max_message_bytes` (11,535,360 as `server.py` wires it; "The requests of this
    connection that are waiting in the WebSocket bridge would take more than N bytes"). One
    request may always wait whatever its size, so an upload can wait. **Not bounded
    bridge-wide (by decision)**: measured 639 MB server RSS under an 18-connection upload flood,
    and 64 connections could hold about 740 MB waiting. A bridge-wide limit
    would be one more refusal a page has to handle, and the server has no authentication
    anyway, so anyone who can reach the port can do worse.
    `test_one_more_than_the_waiting_calls_a_connection_may_have_is_refused`,
    `test_waiting_requests_of_a_connection_are_bounded_in_bytes`.
  - The refusals that remain for these limits are sent `REFUSAL_DELAY_SECONDS` (0.05) late
    (the frame's `not_before`): the long-running cap and the two waiting limits, nothing
    else. A client that answers every refusal with a new call then cannot keep the process
    busy with refusals. The per-connection long-running and command caps, the size checks,
    an unknown method and `timeout_ms` 0 are answered at once.
    **A delayed refusal holds back what is queued behind it.** `_frames_to_send` is one
    FIFO per connection and the sender waits for the `not_before` of the frame at its head,
    so every later frame of that connection, the answer to a stop included, waits up to
    `REFUSAL_DELAY_SECONDS` (0.05) behind a delayed refusal (measured on macOS against a
    stand-in backend: a stop's answer after 1.6 ms alone and 53.9 ms right behind one). Only
    the answer: the stop itself was handed to gRPC when its frame was read. A connection
    that never gets one of the three delayed refusals is not affected. Not changed (by
    decision): letting later frames pass a delayed one would need a second queue and would
    reorder a connection's answers.
- **The bridge's limits come from the server that was built** (`server.py`). `create_server`
  records `server.max_workers` and `server.worker_budget` (`call_budget.worker_budget`) next
  to `bound_port`, and `serve()` passes `websocket_call_limits(budget, max_workers)` to the
  bridge: long-running = `budget.long_lived_calls // 2` (at least 1 when the server allows
  any), short = `WEBSOCKET_SHORT_CALLS` (3) or as many as keep
  `long + short + budget.health_watchers <= max_workers - 1` (one general thread left when
  the bridge and the watchers are full). (13, 3) at 32 workers, (2, 3) at 10, (1, 3) at 8,
  (1, 2) at 6, (1, 1) at 4, (0, 1) at 2; `ValueError` at 1 (no short call fits; `serve()`
  always builds 32). The bridge's own defaults are the numbers for 32, and the mock's
  (`MOCK_GRPC_WORKERS` 32, `MOCK_WEBSOCKET_LONG_RUNNING_CALLS`, `MOCK_WEBSOCKET_SHORT_CALLS`).
  - **Why half (by decision):** the server refuses a stream or WaitComplete beyond
    `long_lived_calls` whoever asks, so a bridge that forwarded all of them would let web
    pages (64 connections, no authentication) shut native gRPC clients out of streams. Half
    leaves native clients a share; native clients can still take the bridge's half, since the
    server counts all clients together, and the bridge then passes on the server's refusal.
  - **Nothing here is for stops any more.** Before main's worker budget the server had one
    pool of 10 threads and the bridge's numbers (6 long, 3 short) were sized to leave a
    worker for a stop. Stops now run in the command pool, where the servicer keeps
    `STOP_WORKERS_RESERVED` threads from other commands ("Stops first", the worker budget),
    so the bridge's limits only share out the general pool. **No bridge-wide cap on
    SendCommand (by decision):** a stop must never be refused or held up by a bridge count,
    and the servicer already limits commands that are not stops over all clients
    (`max_concurrent_commands`, 14 at 32 workers).
  - `test_bridge_limits_come_from_the_server_that_was_built`,
    `test_bridge_limits_follow_the_budget_recorded_on_the_server`,
    `test_bridge_limits_for_each_worker_count`, `test_bridge_limits_fit_the_servers_pools`
    (2 to 64 workers), `test_create_server_records_its_worker_budget`,
    `test_mock_server_wires_its_bridge_as_the_real_server_does` (`tests/test_server_options.py`)
    pin the numbers. The effect is tested on a backend built like the real server
    (`real_server_bridge`, see "Tests" below):
    `test_more_waits_than_the_bridge_forwards_do_not_keep_a_stop_from_being_answered`,
    `test_send_command_is_answered_while_streams_and_waits_fill_the_bridge` and
    `test_stop_finds_a_worker_while_waits_and_slow_short_calls_fill_the_bridge`.
- **Tests: a backend built like the real server.** `running_grpc_backend(worker_count,
  built_like_the_real_server=True)` in `tests/test_websocket_bridge.py` gives the mock
  servicers what `create_server` gives the real ones: `CommandPoolRouter` with
  `new_command_pool`, `LongLivedCallBudget` and the project's `HealthServicer` with the
  budget's watcher limit. The mock servicer has no `max_concurrent_commands`, so commands
  that are not stops can take every command pool thread there (which the stop tests use to
  make a stop queue). `real_server_bridge` is that backend with 32 workers and a bridge with
  its defaults. The plain backend (`grpc_backend`, one pool) is for tests of the bridge
  alone.
- **No linger for short calls (by decision).** A cancelled or timed-out short call frees its
  place at once. `LONG_RUNNING_SLOT_LINGER_SECONDS` matches the 0.25 s a stream handler takes
  to notice a cancel; a unary handler never notices one, and either finishes in milliseconds
  or is stuck in I/O past any fixed time, so a linger would only delay the next call.
- **Calls on the gRPC port are not counted by the bridge.** The server counts streams and
  WaitComplete over all clients, so native streams can use up the half the bridge leaves and
  then the bridge's own. History, measured with the single pool of 10 workers the server had
  before the worker budget (bridge limits 6 and 3): 4 native StreamErrors plus 6 WebSocket
  streams made a stop time out after 5 s on both transports; six streams and four ReadFiles
  blocked on storage made a stop time out unhandled. Neither can happen that way now (a
  stop does not run in the general pool); not measured again.
- **Known limit, from the code, not measured:** a short call given up on (above) whose
  handler is stuck keeps its general worker uncounted, so short calls started and given up
  again and again can take more than 3 general workers, and in the end all of them (the
  server does not count unary calls other than WaitComplete either). It needs accounting on
  the server's execution side. It does not reach the command pool. Documented in
  `websocket.md`, `server.md` and the changelog's Known issues. What a flood of SendCommand
  calls can still do to a stop is main's limit, not the bridge's ("Stops first", "What it
  does not bound"); the bridge adds up to 256 unanswered commands per connection to it.
- **Health `Watch` through the bridge** is an ordinary stream for the bridge: it takes one of
  the bridge's long-running places, and on the server one of the health service's watcher
  places (see "Health service": at most 4, `UNIMPLEMENTED` beyond), not one of the server's
  `long_lived_calls`. **Counted with the other streams, not apart (by decision):** every
  forwarded stream needs a thread of `stream_threads`, which has `max_long_running_calls`
  threads, so a second counter would need a second pool; and counting watchers against the
  bridge's share only makes the bridge forward fewer streams than the server would take
  (`websocket_call_limits` adds the server's watchers on top in its sum, so the sum holds
  whether the watchers are the bridge's or native). The plain test backend
  (`running_grpc_backend` in `tests/test_websocket_bridge.py`) uses
  grpcio-health-checking's servicer in its blocking variant, because that library's default
  `Watch` can deadlock gRPC's event thread when watches are started and cancelled at once,
  which the random start/cancel test does; the backend built like the real server uses the
  project's `HealthServicer`.
- **Measured stop latency** (macOS, mock server with its one pool of 10 workers as it was
  then, bridge limits 6 long and 3 short; not measured again with 32 workers or against the
  command pool; 20 stops sent during the flood; median / max), with 3 short calls: 18 connections each keeping 32 GetStatus going: 1 / 2 ms through
  the bridge, and 1 / 1 ms on the native gRPC port at the same time; 60 connections: 2 / 2 ms
  and 1 / 1 ms; 18 connections x 32 uploads of 300,000 characters: 2 / 3 ms and 1 / 3 ms
  (the mock has no UploadFile and answers UNIMPLEMENTED after receiving each). Throughput
  3,000 to 3,500 GetStatus/s and 1,850 uploads/s, none refused. The same script with 6
  short calls gave 3,600 GetStatus/s and 1,860 uploads/s (stops 4 / 5 ms and 2 / 3 ms), so
  the lower cap costs little. 32 uploads of 1,000,000 characters per connection exceed the
  waiting-bytes limit and are mostly refused; an earlier run at 6 with an upload size not
  recorded measured 18 / 20 ms and 9 / 13 ms.
  The same GetStatus floods made by native gRPC clients instead: 64 / 68 ms (18
  connections) and 212 / 218 ms (60). Why: only `max_short_calls` short calls reach the
  server at once, so a stop does not queue behind them; a native flood fills the server's
  queue ahead of it. Linux was not measured with
  calls waiting in the bridge.
- **Connections**: at most `max_connections` (`DEFAULT_MAX_CONNECTIONS`, 64). Over it, up to
  `REFUSED_HANDSHAKES_AT_ONCE` (8) are answered with HTTP 503 at once and any more are closed
  without an answer. Measured before a connection's first call: four file descriptors with
  websockets 17 (one with 16), so 64 connections stay far below the usual 1024
  (`test_bridge_limits_are_well_below_a_file_descriptor_limit`).
- **Accept loop**: the bridge uses `websockets`' `serve()` only to bind and to build the
  per-connection handler, and runs its own loop in thread `websocket-bridge`
  (`_accept_connections`): `serve_forever()` returns for good when `accept()` fails, and in
  websockets 16 keeps no record of the threads it starts. The listening socket is
  non-blocking (a client that connected and left before `accept()` must not block it) and a
  socket pair wakes the loop for `close()`. A failed accept (typically no descriptor left) is
  logged at most every `ACCEPT_FAILURE_LOG_INTERVAL_SECONDS` (30) and retried after
  `ACCEPT_RETRY_PAUSE_SECONDS` (0.5); `test_accepting_resumes_after_accept_fails`. The
  loop's selector is used only once both the listening socket and the wake socket are
  registered; a failed registration closes it and the next try builds a new one, so the loop
  always sees `close()` (`test_accepting_watches_both_sockets_after_a_registration_failed`).
  Accepted sockets are set blocking: on BSD and macOS they inherit the listening socket's mode.
- **`bind()` and `start()`.** `bind()` takes the port (`websockets`' `serve()`, which also
  listens), makes the wake pair, sets `bound_port` and `_is_bound`, and starts no thread and
  no channel; `start()` binds first unless `_is_bound`, then opens the channel and starts
  the accepting thread and the dispatcher. So `start()` alone works as before (the mock
  server and the tests use it), and `serve()` calls `bind()` before `server.start()` (see
  "Order in `serve()`"). Between the two a client's TCP connection is completed by the
  kernel and waits in the listening socket's backlog; it is served once the bridge accepts
  (`test_client_that_connects_before_start_is_served_after_it`, a stop sent by such a
  client is carried out). `bind()` raises `RuntimeError` on a bridge already bound, started
  or closed, and `OSError` for a port it cannot have, leaving nothing open
  (`test_bind_to_a_port_in_use_fails_and_leaves_nothing_open`). `close()` gives a port that
  was only bound back (`test_close_gives_back_a_port_that_was_only_bound`). A `start()`
  that fails gives back everything, the port `bind()` took included, and clears `_is_bound`
  first (`_close_what_start_acquired`), so the bridge is as it was before `bind()`
  (`test_start_that_fails_after_bind_gives_the_port_back`). `TestBindBeforeStart`.
- **`start()`** (and `bind()`) puts what it opens (listening socket and `websockets` server, wake
  pair, then the channel) into the bridge's fields as soon as each exists, and on any failure closes it from
  there with `_close_what_start_acquired` (`test_start_that_fails_after_binding_closes_every_descriptor`).
  That closes each one before clearing its field (`_close_listening_descriptors`, then the
  channel, `_websocket_server` last), so a rollback that is interrupted leaves the rest owned
  by the bridge: start() then refuses ("call close()") and close() closes it
  (`test_close_after_an_interrupted_rollback_closes_what_start_opened`). A failure
  while starting the two threads is undone by `_undo_partial_start`, which joins only threads
  that are alive. It reads the accepting thread's `is_alive()` before joining (an
  interrupted join can leave it false), and if that thread was running waits for its
  `accepting_ended` (up to `HANDLER_JOIN_TIMEOUT_SECONDS`) before closing the descriptors it
  selects on, also when the join was interrupted; past that limit the bridge keeps the
  thread and the descriptors for close()
  (`test_rollback_whose_join_is_interrupted_keeps_the_sockets_until_accepting_ends`).
  `Thread.start()` can be interrupted after it launched the thread, which then
  runs later; it is not waited for (its `ident` says nothing then). Instead the accept loop
  and the dispatcher end as soon as they are no longer `_accept_thread` /
  `_dispatcher_thread`, which the rollback clears in the same lock hold as the stop flags
  (`test_thread_launched_by_an_interrupted_start_ends_by_itself`). **start() and close() never
  run at the same time** (both hold `_close_lock` throughout), so whichever runs is the only
  one that closes the descriptors, a failed start's rollback included
  (`test_close_during_a_failed_start_waits_for_its_rollback`). The accepting thread rechecks
  `_accepting_stopped` and that it is still `_accept_thread` under `_lock` before it admits a
  connection, and closes the socket otherwise: it may have waited for the lock while start()
  was being undone (`test_connection_accepted_while_start_was_undone_gets_no_handler`). The
  same applies to
  `QueuedWriteSocket`: a failed or interrupted start of its writer stops the socket before
  the exception leaves the constructor, and a writer that runs late finds it stopped and
  ends without touching the socket.
- **Threads**: per connection `websocket-bridge-connection` (handshake, then `_read_frames`,
  which deals with every `start` at once and in order: hands it to gRPC, puts it among the
  waiting calls, or refuses it; it never sends or waits for the client), `websocket-bridge-sender` (`_send_queued_frames`, the only thread that sends on or
  closes the WebSocket, since either can wait for the closing handshake) and
  `websocket-bridge-writer` (`QueuedWriteSocket`), plus the two threads `websockets` runs.
  Bridge-wide, `websocket-bridge` (the accept loop), `websocket-bridge-dispatcher`
  (`_dispatch_waiting_calls`: hands on waiting short calls and ends those whose deadline
  passed; started in `start()`, stopped in `close()` after the connections have ended, since
  until then their waiting calls may still be handed on) and `websocket-bridge-stream_N`
  (`stream_threads`, as many as
  `max_long_running_calls`, so at most 13 as the server wires it): a stream keeps its long-running place until its
  thread is done, so there are never more streams than threads. **No thread per unary
  call**: gRPC calls `_unary_call_done` from its done-callback, in a channel thread all calls
  share, so it must not wait. `test_a_connection_has_four_bridge_threads_however_many_calls_it_makes`.
- **Sending**: everything to send goes through `_frames_to_send`. Unary answers, refusals and
  the close (`_QueuedClose`) are queued without waiting. A stream's frame waits in
  `_queue_stream_frame` until the connection's queue is empty and no more than
  `send_buffer_bytes` (`SEND_BUFFER_BYTES`, 1 MiB) waits in the writer; gRPC flow control
  then holds the stream's server side back. The wait also ends when the gRPC call ends with
  a status other than OK (a `cancel`, the deadline, the end of the connection):
  `_stream_call_done`, the call's done-callback, sets `_BridgedCall.ended_with_an_error` and
  wakes both waits (`wait_for_room`'s `stop_waiting`, `wake_room_waiters`). The frame is
  dropped and the stream ends with the call's status, so a client that reads too slowly to
  keep up cannot keep a stream's id, thread and long-running place after its call is over.
  The streams of a connection take turns: one stream frame at a time is in transit
  (`_stream_frame_in_transit`), from the room check until the sender has handed it to the
  writer (or it is dropped), and the next stream frame waits for that under `_state`.
  Without it, several streams that found the queue empty passed the same room check, and
  their large frames together went over `max_unsent_bytes` and ended a client that was
  reading (`TestStreamFramesTakeTurns`).
  An OK end does not stop the wait: gRPC reports it only once every message has been read
  from the call, and those are all forwarded.
  `test_stream_waiting_for_a_client_that_is_behind_ends_at_a_cancel`,
  `..._ends_at_its_deadline`. `_finish_call` acts only for the call that is in
  `_calls_by_id` under its id, so a call is finished once: `ThreadPoolExecutor.submit()`
  queues the work before it starts a thread, and when that thread does not start, the
  work stays queued and a later thread runs it; `_forward_stream` then returns at once
  (`test_stream_whose_thread_did_not_start_is_not_forwarded_by_a_later_thread`).
  `max_unsent_bytes` = `send_buffer_bytes +
  max_message_bytes + UNWAITED_WRITE_BUFFER_BYTES` (1 MiB), about 13 MiB, is the writer's
  `max_pending_bytes`: more waiting ends the connection ("left more than N bytes waiting to
  be read"). `_end_if_too_much_is_queued` applies the same bound while the sender is held in
  a closing handshake.
- **Writes are queued (`QueuedWriteSocket`) so a client that does not read cannot stop the
  bridge reading it.** `websockets` (15, 16 and 17) holds the connection's protocol lock
  across `socket.sendall`, and the thread that processes received bytes needs the same lock.
  `connection_with_queued_writes` builds the `ServerConnection` on a `QueuedWriteSocket`,
  whose `sendall` only queues. One write path for every platform and for TLS: the real socket
  is non-blocking, the writer `send`s at most `_WRITE_CHUNK_BYTES` (16 KiB, one TLS record)
  and waits with poll (`_WRITER_POLL_SECONDS` 0.25) but tries a send every round, since a
  socket can take bytes before it is reported writable (Linux reports it at a third free).
  `SO_SNDLOWAT` is set to 1 where the system allows it (BSD, macOS; Linux refuses it).
  `recv` and `settimeout` are emulated on the non-blocking socket, so `websockets` sees a
  blocking socket with its timeout; a read waits at most `_READER_POLL_SECONDS` (1.0) at a
  time, because closing a descriptor does not wake a thread polling it. `_socket_use` is held
  for each single `recv` and `send`: a non-blocking TLS socket cannot be read and written at
  the same moment (measured: reads end with "EOF occurred in violation of protocol").
  `ENOBUFS`/`ENOMEM` (macOS on a busy loopback) are retried; after a peer-gone error later
  sends are dropped without an error, so `websockets` goes on reading what the peer sent
  before it left. A queued `SHUT_WR` keeps the half-close behind the close frame. `close()`
  joins the writer before closing the descriptor. This relies on `websockets` using the
  socket only through `recv`, `sendall`, `settimeout`, `shutdown`, `close` and its
  descriptor (true for 15.0.1, 16.1.1 and 17.4); `_handle_connection` refuses a connection
  not built on the wrapper. `TestQueuedWriteSocket`, `TestClientOverTls`.
- **Write tickets** (`WriteTicket`, `QueuedWriteSocket.ticketed_writes`, `withdraw`): for
  taking a frame back after it was handed to `websockets` but before any byte of it left.
  What a thread `sendall`s inside `ticketed_writes(ticket)` is queued under the ticket;
  `withdraw(ticket)` removes all of it or nothing, and returns False once the writer has
  taken the first entry (`transmission_begun`, set in the lock hold that takes it, because a
  TLS send that took nothing must be repeated with the same bytes) or if nothing was queued
  under it. A ticket's `expires_at`: the writer drops a frame it has not begun once the
  ticket has expired, as `withdraw` would. Relies on `websockets` calling `sendall` in the
  thread that called `send` (true of 15.0.1, 16.1.1 and 17.4). Used by the Python client
  for its `start` frames (expiry = the call's send deadline); the bridge does not use
  tickets. `wait_for_room(limit, timeout_seconds, stop_waiting=None)` waits until no more
  than `limit` bytes wait, for at most `timeout_seconds` (None: no limit), and returns
  False on a stopped writer, a timeout, or once `stop_waiting()` (asked under the writer's
  lock before each wait; whoever makes it true calls `wake_room_waiters()`) is true
  (`is_stopped` tells the first apart). **Reserved room** (`reserve_room(ticket, byte_count,
  limit, ...)`, `release_reserved_room(ticket)`, `WriteTicket.reserved_bytes`,
  `_reserved_bytes`): the same wait, and in the same lock hold `byte_count` is kept for what
  the thread then sends under `ticket`, capped so that waiting plus reserved never exceeds
  `max_pending_bytes`. Every other `sendall`, and every room wait, counts reserved bytes as
  waiting; a write under the ticket takes from its reservation and is not checked for that
  part. So a write that reserved its room can never be the one that crosses the cap (which
  fails the socket and drops the whole queue). The holder releases in a `finally`; a leaked
  reservation would shrink the room for good. `_stop_writing` clears it. The two counts move
  in an order that keeps the total at least the sum of the tickets whatever interrupts
  between them: `reserve_room` adds to `_reserved_bytes` before the ticket, and
  `release_reserved_room` and a write under the ticket take from the ticket before the
  total. So a release (it may run more than once) never gives back room another ticket
  keeps; at worst some room stays counted reserved. A reservation that could never fit
  (`byte_count` above `max_pending_bytes`, or a limit below 0) raises `ValueError` at once:
  waiting for it would never end, and reserving less would let the write cross the cap
  itself (`TestReservedRoom`). Used by the Python
  client for its stops; the bridge reserves nothing, so `_reserved_bytes` stays 0 there.
- **Slow and stalled clients**: a client that takes no byte for `write_stall_timeout_seconds`
  (`WRITE_STALL_TIMEOUT_SECONDS`, 30.0) while bytes wait is disconnected: `on_stall`
  (`_end_after_write_stall`) logs "took no data for 30.0 s" and ends the connection, and the
  socket is shut down. Slow is not stalled (`test_client_that_reads_slowly_is_not_disconnected`).
  The time is long because TCP shows a reader's progress only when the receiver announces
  room again, which it does only once a good part of its buffer is free. Measured on
  loopback over four minutes: steady readers at 8 kB/s and 30 kB/s kept their connection on
  Linux and macOS (a 30 kB/s reader showed no progress for up to 8 s at a time); 2 kB/s kept
  it on macOS and lost it after 30 s on Linux; 500 B/s lost it on both. Loopback segments
  are 16 to 64 kB, the hard case; real Ethernet and Wi-Fi were not measured. Keepalive pings
  (`websockets` defaults, 20 s interval, 20 s timeout) wait behind pending data, so a client
  more than about 20 s behind is probably closed with 1011 (reasoned, not measured). A stop
  is forwarded at once whatever the backlog
  (`test_stop_is_forwarded_while_the_client_does_not_read`), but its answer can queue behind
  it.
- **`close()`** is bounded and idempotent (`_close_lock`: a second caller returns when the
  first is done), and must not run on a connection's own thread. Order: set `_closing` (a
  connection finishing its handshake afterwards is closed with 1001), wake and join the accept
  thread, close the listening socket, the wake pair and the descriptors `websockets` opened
  for its unused `serve_forever`/`shutdown` (a pipe in 16, a socket pair in 17); shut down the
  sockets of threads still in the handshake; `end_and_close(1001)` every connection (streams
  and WaitComplete calls cancelled at once, frees the gRPC server's workers; the sender sends the close), wait up to
  `CONNECTION_CLOSE_TIMEOUT_SECONDS` (2.0, also the `websockets` `close_timeout`) + 1 s for
  each to stop reading and shut down the socket of any that has not; then wait for each
  connection to finish, which includes the grace time for its unary calls (up to
  `peer_end_unary_grace_seconds` + `HANDLER_JOIN_TIMEOUT_SECONDS`), join the handler threads
  (`HANDLER_JOIN_TIMEOUT_SECONDS`, 5.0; an error is logged for one that does not end), stop
  and join the dispatcher (after the connections, since until each has ended its waiting
  calls may still be handed on), **wait for the stops in flight**
  (`_wait_for_stops_in_flight`, until `STOP_ANSWER_WAIT_SECONDS`, 12.0, after `_close_once`
  began), close the channel (in a `finally` of that wait, so an interrupt still closes it)
  and shut the stream pool down. So close() waits up to 5 s for short unary calls already
  handed on, a command that is not a stop among them
  (`test_close_waits_for_a_command_that_was_handed_on`), not for a WaitComplete
  (`test_close_does_not_wait_for_a_wait_complete`), and up to 12 s for stops (which have no
  deadline, so every stop handed on is waited for, whatever its `timeout_ms`; the 12 s is a
  documented limit: the bridge cannot tell "handler started" from "still queued" for a unary
  call, and waiting longer only delays `serve()`'s stop of the gRPC server, whose own grace
  then cancels the same stop).
  `channel.close()` cancels whatever is in flight, and a stop cancelled in the command
  pool's queue is lost (above), so the stops are waited for first. **The 12 s (from the
  server's documented behaviour, not measured through the bridge):** the server answers a
  stop when its LinuxCNC call has returned, about 5 s for the message being written ahead
  of it and 5 s for its own with a task that does not answer ("Stops first": measured about
  8.5 s behind one blocked command), plus 2 s. Not covered: a stop behind a program open
  that is not answered (two messages, about 10 s) or behind several other stops; such a
  stop is cancelled with the channel, which loses it only if its handler had not started. A
  warning is logged when the wait runs out.
  `test_close_waits_for_a_stop_that_waits_for_a_command_thread`,
  `test_close_does_not_wait_for_a_stop_without_end`,
  `test_stop_answer_wait_covers_two_waits_of_linuxcnc`. `_close_finished` is set only once
  every step has run, and every step can run again, so a close() that was interrupted (a
  `KeyboardInterrupt` while it ends the connections) is taken up again by the next one. The
  dispatcher is told to stop in a `finally`, whatever was interrupted, and the descriptors
  are closed then only if the accept loop has ended (a later close() has to be able to wake
  it) (`test_close_interrupted_while_ending_connections_is_finished_by_the_next_close`).
  "Ended" is the loop's own `accepting_ended` event, set on its way out, never
  `is_alive()`: on CPython 3.12 a `join()` that is interrupted can leave `is_alive()` false
  while the thread still runs; close() waits for the event as well as joining
  (`test_close_interrupted_while_the_accepting_thread_still_runs_keeps_its_sockets`).
  `_close_listening_descriptors` clears each socket's field only after closing it, so an
  interrupted call is finished by the next; `_close_unused_library_descriptors` forgets a
  plain descriptor number before closing it (closing a number twice can close a file that
  got the number since), a socket object after
  (`test_close_interrupted_while_closing_the_descriptors_closes_every_one`).
- **Shutdown time**: milliseconds for the bridge when its connections have only streams and
  WaitComplete calls in flight (measured 0.001 to 0.002 s, above); up to about 5 s while a
  short unary call or a command that is not a stop is unanswered (the grace time counts from
  `end_and_close`, so the closing handshakes run inside it), or up to
  `STOP_ANSWER_WAIT_SECONDS` (12 s from the start of close()) while a stop sent through it
  is unanswered, plus the server's own `SHUTDOWN_GRACE_PERIOD` (5). What the code bounds: 3 s for the closing handshakes
  (`CONNECTION_CLOSE_TIMEOUT_SECONDS` + 1), then `peer_end_unary_grace_seconds` +
  `HANDLER_JOIN_TIMEOUT_SECONDS` (10 s) for the connections to finish, then
  `HANDLER_JOIN_TIMEOUT_SECONDS` (5 s) for the handler threads; after `server.stop`,
  `SHUTDOWN_WAIT_TIMEOUT` (15 s). The wait for stops ends 12 s after close() began at the
  latest, so it adds nothing once the steps before it have taken that long. The dispatcher join, `channel.close()` and
  `stream_threads.shutdown(wait=True)` have no timeout (they end once the connections are
  gone and the channel is closed), so there is no stated total bound.
- **Sizes**: `max_size` and the loopback channel's send and receive limits are
  `MAX_RECEIVE_MESSAGE_BYTES` + `WEBSOCKET_ENVELOPE_BYTES` (1024), passed in by `server.py`.
  `WEBSOCKET_ENVELOPE_BYTES` is defined in both `server.py` and `websocket_bridge.py`, because
  `server.py` must import without `websockets`. `DEFAULT_MAX_MESSAGE_BYTES` in the bridge is
  the same sum written out. `test_bridge_sizes_agree_with_the_server`
  (`tests/test_server_options.py`) pins both. Change them together.
- **Origins: no list means no check (by decision).** The UI page is hosted elsewhere, so
  there is no single origin to default to. The bridge logs a warning when it binds its port
  (`bind()`, or `start()` without one before it) and has no list. With `--websocket-origin` (`action="append"`, one origin per option),
  `websockets` compares each value with the `Origin` header as an exact string, and `None`
  is added to the list so a request with no `Origin` header (a non-browser client) is
  accepted. An empty list means no check. Because of the open default, `websocket.md`,
  `server.md` and the README state that any page in a browser that can reach the port can
  command the machine, and that binding to `127.0.0.1` does not stop a browser on the same
  machine. Keep those statements while the default stands.
- **Disconnecting does not stop motion.** A connection that ends has its streams and
  WaitComplete calls cancelled (a cancelled wait stops nothing),
  its received commands handed on (normally carried out; one that is not a stop and still
  waits for the server's command turn when the grace time ends is cancelled, and the server
  then refuses it unsent; a stop is never cancelled by the bridge for the end of its
  connection and runs on to the server's answer, see "One rule for the end of a
  connection") and its other received unary calls carried out if the
  bridge gets to them within the grace time (above); a jog or a running program carries on.
  No automatic stop on disconnect (by decision). The gRPC port behaves the same: a native
  client that goes away stops nothing, and the bridge is a proxy to that port, so it adds
  no behaviour of its own. A stop sent by the bridge would be the server deciding what the
  machine does: a page reload or a dropped Wi-Fi connection would abort a program that the
  operator, a GUI or another client is running, and the bridge cannot know whose motion it
  is. It is the principle of `commands.md`, "No mode or teleop switching" (the server
  passes on what clients send and does nothing to the machine on its own account, because
  that surprises other clients and the operator), and of the examples' "an example must
  not decide to abort what a machine is doing" (`examples.md`); neither section is about
  disconnects. The docs tell UIs to send their own stop.
- **Listening address** (`_listen_address`): `::` or `[::]` listens on IPv6 with dual stack
  where available (as gRPC does), a bracketed or colon-containing host is IPv6, anything
  else is passed through.
- **Server wiring** (`server.py`): `--websocket-port` (unset = no bridge, 0 = a free port,
  logged), `--websocket-host` (default: the value of `--host`), `--websocket-origin`
  (repeatable). `serve()` has the matching keyword arguments `websocket_port`,
  `websocket_host`, `websocket_origins`.
  - `validate_websocket_options(port, websocket_port, websocket_host, websocket_origins)` runs
    first in both `main()` (a `ValueError` becomes `parser.error`, exit status 2) and
    `serve()` (raises before anything starts, so no servicer thread exists yet). It refuses a
    port outside 0-65535 (or not an int, or a bool), `--websocket-host` or
    `--websocket-origin` without `--websocket-port` (they would do nothing), a WebSocket port
    equal to `--port` unless both are 0, and an origin `_websocket_origin_problem` says can
    match no browser: not lower-case `scheme://host[:port]`, white space, a path, trailing
    slash, query or fragment, user info, the scheme's default port, or no host (so `null`
    and `*` are refused), and any origin not written the way a browser serializes it
    (the URL standard's host parser, `_canonical_origin_host`): an empty port (trailing
    colon), a port with leading zeros, a non-ASCII host (special schemes: the punycode form
    is suggested, from Python's IDNA 2003 codec, except for the four characters where that
    differs from the UTS #46 processing browsers use, `_IDNA_DEVIATION_CHARACTERS`; the
    ASCII form then goes through every check below, as a browser's does, so a suggestion is
    always accepted itself: full-width `０x7f.1` is suggested as `127.0.0.1`), a
    percent-encoded host, an IPv6 address not in the URL standard's compressed form
    (`_url_standard_ipv6_text`; not Python's `compressed`, which keeps an embedded IPv4
    dotted), and, for special schemes only, a host that "ends in a number" but is not four
    decimal numbers (`127.1`, `0x7f.0.0.1`, leading-zero octal parts) or is no valid IPv4
    at all, and a host with a character the URL standard forbids in a host
    (`_FORBIDDEN_HOST_CHARACTERS`; for special schemes `_FORBIDDEN_DOMAIN_CHARACTERS`, and a
    backslash, which they read as `/`). Default ports are refused for http, https, ws, wss
    and ftp. Where there is one right form the message says `write <origin>`: one
    suggestion with the host canonical and the port as a browser writes it (no empty or
    default port, no leading zeros), given only if it passes the check itself. The cases
    were checked against Node's `new URL(...).origin`; matching at the handshake stays an
    exact string compare. Messages name the flag. A missing `websockets`
    (`_load_websocket_bridge_class`, `RuntimeError` naming the extra, also before anything
    starts) and a port that cannot be bound exit 1.
  - `create_server` sets `server.bound_port` (the result of `add_insecure_port`), and
    `serve()` forwards to it when `port` is 0, so `--port 0` works with a WebSocket port.
  - `websocket_grpc_target(host, port)` lives in `websocket_bridge.py` (imported lazily by
    `serve()`, and used by the mock): a `--host` in `ALL_INTERFACES_HOSTS` (`0.0.0.0`,
    `[::]`) means `127.0.0.1:<port>`, an unbracketed IPv6 address is bracketed,
    anything else is `<host>:<port>`. `""` and an unbracketed `::` are not in the list: the
    server binds `<host>:<port>` and gRPC refuses `:<port>` ("unparsable host:port") and
    `:::<port>` (taken for a host name; the lookup took 10 s before it failed), measured
    with grpcio 1.76 on macOS with port 0 and with a real port, so no server listens under
    either (`test_hosts_grpc_cannot_bind_are_not_treated_as_every_interface`). The
    bridge's own address is another matter: `--websocket-host ::` works (`_listen_address`,
    its own list). Known and not changed: `--host 0` binds (gRPC resolves it) but is not in
    the list, so the bridge would dial `0:<port>`.
  - **Order in `serve()`**: `create_server` (which binds the gRPC port, last), then the
    bridge is built (from `server.bound_port`, `server.worker_budget`, `server.max_workers`)
    and **bound** (`bind()`), then `server.start()`, then the bridge is **started**
    (`start()`, accepting). All inside the same `try` as the main loop, so whatever fails,
    the bridge is closed and the server stopped by the same `finally`
    (`test_bridge_that_fails_to_start_is_closed_and_the_server_stopped`,
    `test_server_that_fails_to_start_gives_the_bound_websocket_port_back`).
    **Why bound before `server.start()`:** the reason `create_server` binds last. Bound
    after it, a WebSocket port in use was found with the gRPC server already answering
    calls, on every restart a supervisor made. Now `serve()` raises the `OSError` with
    `server.start()` never called: the `finally` closes the bridge and calls `server.stop`,
    which on a server that was never started returns an event that is already set (measured,
    grpcio 1.76) and, through `create_server`'s wrapper, closes the servicer
    (`test_busy_websocket_port_never_starts_the_grpc_server`,
    `test_busy_websocket_port_ends_serve_with_the_real_bridge`). What is the same as for a
    gRPC port in use: the servicers exist by then, so an error reader that reads without
    subscribers (`always`, or `auto` that chose it) may have taken a message from LinuxCNC's
    queue, the HAL component was created, and the never-started gRPC server keeps its own
    port until the process ends (it exits 1). Not bound before `create_server`: the bridge's
    limits and its target come from the server that was built. In the `finally`
    the bridge is closed **first**: it cancels the streams and WaitComplete calls it forwarded and waits (up to 5 s)
    for the other unary calls it had handed on and (up to 12 s from its start) for the stops, so
    `server.stop` finds none of its calls left to wait out its grace period for, and no stop
    of the bridge's is cancelled by the server stopping while it waits for a command thread. A failure of `websocket_bridge.close()` (an interrupt
    included) is kept and not raised until the server has stopped: main's stop sequence runs
    unchanged, `server.stop(grace=SHUTDOWN_GRACE_PERIOD)` (which `create_server`'s wrapper
    turns into health `NOT_SERVING` and `servicer.close()`, see "Starting without LinuxCNC")
    and the wait bounded by `SHUTDOWN_WAIT_TIMEOUT`; then the kept bridge failure is raised.
    If `server.stop` (or the wait) raises as well, that failure is raised and the kept bridge
    failure is logged ("Closing the WebSocket bridge failed as well", `exc_info=` the kept
    exception), so neither is lost; not the stop wrapper's "raise the first failure" rule,
    because the later failure is the one already propagating and may be an interrupt, which
    an earlier `Exception` must not replace (`TestBridgeAndServerStopBothFail`: both fail, the
    stop's is raised and the bridge's logged; with a failure already propagating, that one is
    raised and the other two logged);
    the signal handlers are put back in the outer `finally` after all of that. **On the
    unrecoverable path** (the loop ended because `on_unrecoverable` reported) a bridge
    `Exception` is logged with `logger.exception` ("Closing the WebSocket bridge failed") and
    not kept, so `serve()` raises `UnrecoverableConnectionError`, which a supervisor needs
    to see; an interrupt (`KeyboardInterrupt`, a `BaseException` that is not an `Exception`)
    is still raised there
    (`test_unrecoverable_connection_wins_over_a_bridge_that_fails_to_close`). The signal handler still only records the signal
    (`test_signal_handler_still_only_records_the_signal`); the bridge is closed in the main
    thread, never in the handler. `test_bridge_starts_after_the_server_and_closes_before_it_stops`,
    `test_server_still_stops_when_closing_the_bridge_fails`. What native gRPC clients can
    still do while the bridge closes is in `connection-lifecycle.md` ("With the WebSocket
    bridge").
- **`WebSocketBridge` keyword arguments**: `allowed_origins` (None or empty: no check),
  `max_message_bytes` (default `DEFAULT_MAX_MESSAGE_BYTES`), and `max_long_running_calls`,
  `max_short_calls`, `max_connections`, `write_stall_timeout_seconds`,
  `peer_end_unary_grace_seconds`, `open_timeout_seconds`, `send_buffer_bytes`, for each of
  which `None` means the module constant, read when the bridge is built (which is what tests
  monkeypatch). `bound_port` is the port after `bind()` or `start()`.
- **Optional extra**: `websocket` (`websockets>=15.0,<18`, the upper bound because the bridge and
  the client rely on internals checked on 15, 16 and 17 only; see `release-and-ci.md`), also in
  `dev`. 15.0 is the first
  release whose threaded server has keepalive pings (`ping_interval=20`, the default, is
  used). `uv.lock` resolves 16.1.1 for Python 3.10 and 17.4 for 3.11 and later (17 needs
  3.11). `make install` runs `uv sync --no-dev`, so on a LinuxCNC machine the extra needs
  `uv sync --no-dev --extra websocket`. Tested platforms: the whole Python suite ran on macOS
  and in Linux containers with Python 3.12 and websockets 17.4 and with Python 3.10 and
  16.1.1, and on macOS also with 15.0.1.
- **`uv.lock`** is main's lock with only the `websockets` entries added, plus the
  `resolution-markers` the two versions need and the extra's metadata. No other package
  moved and the lock stays at main's `revision = 3`. Plain `uv lock` adds the same entries
  but can also rewrite `revision` (to 5 with uv 0.13.10, the version CI pins), so the
  file was edited to the result above. `uv lock --check` passes.
