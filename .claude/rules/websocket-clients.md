---
paths:
  - "src/linuxcnc_grpc/websocket_*.py"
  - "proto/websocket.proto"
  - "tests/test_websocket_*.py"
  - "tests/test_e2e.py"
  - ".github/workflows/e2e.yml"
  - "tests/mock_server.py"
  - "docs/content/websocket.md"
  - "docs/content/e2e-testing.md"
  - "packages/node/src/browser/**"
  - "packages/node/src/__tests__/**"
  - "examples/**/websocket_status*"
---

- **Python client** (`websocket_client.py`): `WebSocketClient(url, origin=None,
  open_timeout=10, max_message_bytes=DEFAULT_MAX_MESSAGE_BYTES,
  max_buffered_stream_messages=None, proxy=True)` over `websockets.sync.client` (passes
  `legacy=True` where the library knows it), a context manager. `wss://` works: the
  `QueuedWriteSocket` then wraps a TLS socket, and the certificate is checked against the
  default trust store (`TestClientOverTls` trusts a self-signed one through `SSL_CERT_FILE`).
  It writes through the same `QueuedWriteSocket` (thread `websocket-client-writer`, same
  stall timeout and limits), so a server that is slow to read never keeps it from reading;
  a stall gives `UNAVAILABLE` "the server took no data for 30.0 s". Threads:
  `websocket-client-reader` routes frames by `call_id` and never waits for a consumer;
  `websocket-client-sender` sends the `start` frames in order, each once
  `wait_for_room(SEND_BUFFER_BYTES, time left)` allows (no more than 1 MiB waiting in the
  writer), waiting at most the time left on that call's timeout (without a timeout, until
  there is room or the writer stops), so one call cannot hold up the next beyond its own
  deadline; `websocket-client-canceller` sends the cancels
  of dropped and overflowed streams, of interrupted calls and of calls given up at their
  local deadline, because a finalizer may run on any thread, the reader must not wait, and
  a caller must not wait either (a send can wait for a closing handshake the server holds
  open); `websocket-client-closer` runs the closing handshake. **Every client thread runs the
  module function `_run_client_worker` and holds the client only through a weak reference,
  and only while it deals with one item.** Their loops are module functions that hold the
  connection or the queue they wait on, never the client (`_read_frames`,
  `_send_queued_starts`, `_send_queued_cancels`), and each item is dealt with in a function
  of its own that does the wait (`recv()`, the queue's `get()`) and then takes the client
  from the weak reference (`_read_and_route_one_frame`, `_send_one_queued_start`,
  `_send_one_queued_cancel`). So an idle thread holds no reference to the last call, its
  encoded frame or its unread messages while it waits for the next
  (`test_dropped_stream_is_freed_once_its_end_arrives`), and a client dropped without
  `close()` can be collected. The writer's stall callback is a weak method too
  (`_calls_while_alive`).
  - **A client dropped without `close()` closes itself** (as a gRPC channel does; code
    ported from gRPC relies on it): `_close_when_dropped`, a `weakref.finalize` running
    `_close_dropped_client` (`atexit = False`, detached by `close()`), only puts on the two
    queues, because it may run on any thread, a client thread included, possibly in the
    middle of something: no lock, no send. It puts `_FLUSH_STOPS_AND_END` for the sender,
    which, finding no client behind the weak reference, sends each queued stop that still
    has its frame straight to the connection (`_send_stop_of_a_dropped_client`), skips
    anything else and ends at the marker; the canceller, given `_CLOSE_DROPPED_CLIENT`, waits
    for the sender (`starts_flushed`, set in the sender's `finally`) and for the writer
    (`wait_for_room(0, ...)`), both within `STOP_FLUSH_TIMEOUT_SECONDS`, then runs the closing
    handshake, which ends the reader and the writer. The two threads get the connection and
    the event as loop arguments (neither refers to the client). It matters when the sender
    holds the client while it deals with one item and stops are queued behind it
    (`test_stop_queued_behind_the_item_of_a_dropped_client_is_sent`). At the marker the
    sender scans the registry (`_pending_calls_by_id`, the same dict, handed to it as a loop
    argument at construction; it holds the calls, never the client), so a stop registered
    but never queued (two interrupts, see below) is sent too
    (`TestAStopRegisteredInNoQueue::test_a_dropped_client_sends_it`, which also checks the
    client is collected). No lock: with the client gone nothing else changes the dict.
    `_stop_still_to_send` is the one predicate for both. The sends are paced like a flush
    (below), without a deadline: the canceller's close at the end of the flush time stops
    the writer and ends the wait. A stub or a stream made from the client keeps it alive. A fallback; the docs
    still tell users to call `close()` or use `with`. `TestClientDroppedWithoutClose`.
  - **A reader thread that fails closes the connection.** `_read_frames` catches
    `ConnectionClosed` (the normal end) and any other `Exception`: that one is logged, every
    call fails `UNAVAILABLE` "... the client's reader thread failed (...)" first (so no
    caller waits behind the handshake), the sender and canceller are told to end, and then
    the connection is closed with 1011 (`_reader_ended`, `connection_is_over` false).
    Before, the reader ended and left the WebSocket open, with the server streaming into a
    connection nobody read. `TestReaderThreadFailure`.
  - **Count options are checked where they are given** (`_checked_positive_count`):
    `max_message_bytes`, `max_buffered_stream_messages` (constructor, before anything is
    built) and `max_buffered_messages` (per call, before anything is sent) must be an `int`
    (not a bool) of at least 1, `TypeError`/`ValueError` otherwise. Unchecked, a string
    failed in the reader thread at the first message and took the connection down.
    `TestCountOptionsChecked`.
  - **A failed send is a `WebSocketRpcError`.** An exception from the writer or from
    `websockets`' `send` other than `ConnectionClosed` (an `OSError`, a `ConcurrencyError`)
    becomes `UNAVAILABLE` "The request could not be sent (...). Nothing was sent"
    (`_request_not_sent`, cause chained), so code that catches `WebSocketRpcError` catches
    it. `TestSendFailuresAreRpcErrors`.
  - **Importing without `websockets`** raises `ModuleNotFoundError` (name `websockets`)
    with `pip install 'linuxcnc-grpc[websocket]'`; only a missing `websockets` (or part of
    it) is rewritten, any other missing module is raised as it is. The `websocket_status`
    example falls back to the checkout only for a missing `linuxcnc_pb`/`linuxcnc_grpc`, and
    otherwise prints what to install and exits 1. `TestWithoutTheWebsocketsPackage`.
  - Opening raises `websockets` exceptions or `OSError`, not `WebSocketRpcError`, and
    `ValueError` for a URL that cannot be parsed (`ws://[::1` from `urlsplit` in
    `_is_loopback_url`, `ws://host:abc/` from `websockets`' port parsing; the same with
    `websockets` 15.0 and 17.4), raised before anything is built. Not wrapped by the client: a
    bad URL is an input error, like a bad `open_timeout`, not a connection failure. The
    `websocket_status` example catches it separately ("Not a WebSocket URL: ...", exit 1).
    `TestMalformedUrl` (no thread left; the example run with both URLs, no traceback).
  - **A failed constructor leaves nothing behind.** Everything after the connection is built
    runs in one `try`; on any `BaseException` `_roll_back_construction` sets
    `_construction_failed`, puts `None` on both queues (made before the connection), closes
    every connection built (`_close_connection_being_built`), then joins each client thread
    that may have been launched, and stops the cancel queue. A connection is known from the
    start of its construction: the factory builds `_client_connection_recorded_in(list)`, a
    `ClientConnection` subclass that adds itself to the list before `super().__init__()`
    starts its receiving thread and sets `recv_events_has_begun` when that thread runs, so an
    interrupt right after the factory returned (or inside it) still finds it
    (`test_interrupt_right_after_the_connection_was_built_closes_it`). Each client thread is
    recorded in a `_WorkerStart` before its `start()`: an `Exception` from `start()` means not
    launched; an interrupt inside it means "may have been launched", so the rollback waits up
    to `WORKER_LAUNCH_WAIT_SECONDS` (1.0) for the thread's own `has_begun_to_run` event (set
    first thing in `_run_client_worker`) and joins it only then (the receiving thread likewise).
    **Known bound, not resolved:** nothing tells "interrupted before launch" from "launched
    but not yet running", so a thread that runs only after that wait is left behind when the
    constructor raises; it returns at once when it runs (`_construction_failed`), having
    touched nothing (`test_thread_that_runs_only_after_the_wait_does_no_work`; the window
    within the wait: `test_interrupt_after_launch_waits_for_a_thread_that_has_not_run_yet`,
    both with a gated worker). Not `thread.ident` or `is_alive()`, which do not tell an
    interrupted start apart. It cannot use `close()`, which starts a thread of its own.
    `TestFailedConstruction`, `TestInterruptedOpen`. The window inside the bridge's factory,
    between `QueuedWriteSocket` construction and its `try`, is the bridge module's.
  - **The cancel queue (`_CancelQueue`) keeps nothing once the canceller has ended.** The
    canceller calls `stop()` when it ends (so does the rollback): it sets a flag, then empties
    the queue; `put()` puts, then checks the flag and empties the queue if it is set, so a
    call given up after the shutdown sentinel was taken is not kept alive by the queue. No
    lock, since the stream finalizer puts too (`TestCancelAfterTheCancellerEnded`).
  - `close()` returns within about `CLOSE_TIMEOUT_SECONDS` (5.0) plus, only while a stop is
    unwritten, `STOP_FLUSH_TIMEOUT_SECONDS` (5.0): the flush of the stops (below), then the
    closing handshake in `websocket-client-closer` with `CLOSE_HANDSHAKE_TIMEOUT_SECONDS`
    (2.0), and the socket is shut down if it has not returned by then (`TestCloseFallback`).
    **Its whole body is one `try`; any `BaseException` there runs `_abort_close()`** (shut
    the socket down, `None` on both queues; no client lock, may run twice) and is raised: the
    caller's way out, wherever the interrupt lands (setup, waits, handshake, joins). The
    reader then fails every call, each unwritten stop "not sent", and the threads end. The
    finalizer (`_close_when_dropped`) is detached only after the teardown, so a `close()`
    that raised leaves it armed. A later `close()` finds the writer stopped and returns at
    once. `TestInterruptedClose` injects `KeyboardInterrupt` at every statement of `close()`
    and of the flush, and a second one at every statement of the handler and of
    `_abort_close` (sys.monitoring), and checks: close raised iff it fired, finalizer alive
    iff close raised, the threads end (without a second close where the abort ran), a second
    close returns promptly, and the stop is received or reported "not sent".
    **Do not call `close()` from a signal handler, a `__del__` or a weakref finalizer** (by
    decision; documented in the docstring and the docs): a handler runs on top of the code
    it interrupted, and `close()` waits for threads that need `_lock` (the sender in
    `_start_is_wanted`/`_hand_over_registered_stops`, the reader in `_fail_pending_calls`),
    the writer's `_state`, a call's `_state` or `deadline_stage_lock`, any of which the
    interrupted code may hold. Measured: a handler's `close()` inside `_start_call`'s lock
    hold hung for good with 0 stops sent; with an RLock the hang moves to the join of the
    client threads and a stop registered by the interrupted call is queued behind the
    marker. The pattern: raise from the handler (the default SIGINT handler does) and let
    `with`/`finally` close, or set a flag. **Best-effort guard:** `_lock` is an `RLock` only
    so that `close()` can ask `_lock._is_owned()` (private; `threading.Condition` uses it)
    as its first statement, outside the `try`: on a thread that holds the lock it raises
    `RuntimeError` and changes nothing; raised from a handler it unwinds the interrupted
    `with self._lock:` and the `with` exit then flushes (`TestCloseFromASignalHandler`: the
    stop is sent once by the `with` exit; inside `_encoded_start_frame`, before the stop is
    registered, nothing is sent). Only `_lock` is checked; the other locks still hang. No
    code takes `_lock` twice. `close()` on the sender thread (a `__del__` the GC runs there)
    keeps its early return in the flush.
    **The same guard on every call** (`_start_call`'s first statement, outside its `try`,
    before the request is serialized): a call (`call_unary`, `call_stream`, every stub
    method, a stop included) made on a thread that holds `_lock` raises `RuntimeError`
    ("... called from code that interrupted the client ... Set a flag there ...") and makes
    nothing. Without it the reentrant lock let a handler's stop past the lock: it then waited
    in `_wait_until_start_sent` for a sender that needs `_lock` to hand it over, so it hung
    (no timeout) or got `DEADLINE_EXCEEDED` with nothing sent, the stop going out only after
    the handler returned. The class docstring and the docs say: do not use the client from a
    signal handler, `__del__` or a finalizer; set a flag and act on it in the main loop
    (`TestACallFromASignalHandler`: a stop and a stream from a handler that interrupted a
    stop's `_start_call` at its `put`; the handler's call raises, registers nothing, and the
    interrupted stop is sent once by the `with` exit).
  - **Known limits, documented (class docstring, websocket.md, CHANGELOG Known issues), not
    fixed:**
    - Two `KeyboardInterrupt`s at exact points between a stop's registration and its
      queueing (the `put`, then the recovery's) leave it registered with its frame and in no
      queue. The sender looks at the registry only at the flush marker, so while the client
      stays in use the stop is not sent; `close()` (or the collection of a dropped client)
      sends it. Advice: after a `KeyboardInterrupt`, close the client.
    - A client dropped without `close()` whose socket stays stalled can lose stops already
      handed to its writer when the canceller's handshake ends the connection: there is no
      caller and no reader left to tell. Advice: close clients explicitly (`with`).
    - Two interrupts inside `close()` itself (one in its setup, a second inside
      `_abort_close` before the socket is shut down) can leave the client half-closed: calls
      refused, socket open, threads running, until `close()` is called again (which then
      finishes the teardown).
  - `WebSocketRpcError(code, details, reason="")` with a `grpc.StatusCode`; `reason` is
    `CallEnd.reason`, and errors the client makes itself have `""`. The final status of a
    call is a 3-tuple `(code, details, reason)` (`_PendingCall.finish`). Not a
    `grpc.RpcError` (no `code()`/`details()` methods; the docs say so), picklable through
    `__reduce__` (all three). A closed
    connection gives `UNAVAILABLE` with details from `_describe_close` (who closed it, the
    code and reason, or the cause of a lost connection), or the write stall.
  - `timeout_to_milliseconds`: `None` and infinity mean no deadline, NaN and negative raise
    `ValueError`, a non-number (a bool included) `TypeError`, otherwise rounded up to whole
    ms and clamped at `MAX_TIMEOUT_MILLISECONDS` (2^32 - 1, 49.7 days); the local deadlines
    are computed from the number sent, so a huge timeout never makes a wait no thread can
    do (`TestLargeTimeout`). `wait_for_headers(timeout)` and the constructor's `open_timeout`
    (checked before anything is built) go through the same rules, `_checked_timeout_seconds`
    (seconds, `None` for no limit, clamped at the same maximum), and `_wait_on` refuses a
    NaN `until`: `min()` with NaN hides the call deadline, and `Condition.wait(nan)` returns
    at once, so such a wait would spin for ever (`TestOpenTimeoutChecked`,
    `TestWaitForHeadersDeadline`). With a timeout the call is given up locally
    `LOCAL_DEADLINE_MARGIN_SECONDS` (1.0) after it (`DEADLINE_EXCEEDED`, and the call is
    handed to the canceller, as `_abandon_call` does; `_give_up_locally` sends nothing in the
    caller's thread, `TestLocalDeadlineDuringAClosingHandshake`), so the server's own
    `DEADLINE_EXCEEDED` normally arrives first (not for a stop, which the bridge forwards with
    no deadline: the local margin is what ends a stop for its caller). The id stays taken
    until the server's `end`. `wait_for_headers` ends at the same local deadline and gives
    up the call the same way (`TestWaitForHeadersDeadline`).
  - **The timeout bounds the send** (not for a stop: see "A stop is sent whatever its caller
    does" below). `_start_call` queues the start for the sender and waits
    (`_wait_until_start_sent`) only until the send deadline (the call's start time plus the
    timeout sent). A start not handed over by then is withdrawn (`_withdraw_start`: its id is
    freed, the encoded frame dropped, the sender skips it) and the call raises
    `DEADLINE_EXCEEDED` "... Nothing was sent" from `call_unary` or `call_stream`.
    `timeout=0` always ends there for a call that is not a stop
    (`test_zero_timeout_fails_with_nothing_sent`,
    `test_command_that_is_not_a_stop_with_a_timeout_of_0_is_not_sent`). A start
    handed over but still in the writer's queue when the timeout passes is taken back too:
    its `WriteTicket` expires at the send deadline, so the writer drops it, and
    `_deadline_reached` withdraws it (`_take_back_unsent_start`); the call ends
    `DEADLINE_EXCEEDED` "... Nothing was sent" and its id is freed. One whose transmission
    began is sent whole, and the server's own deadline answers it.
    `TestTimeoutBoundsTheSend`.
  - **Interrupts** (`_give_up_on_start`, `_hand_over_start`; not for a stop, below): a start not yet handed over is
    withdrawn and nothing is sent. One handed over is cancelled through `_send_cancel`,
    which first tries `_take_back_unsent_start`: if the writer has not begun on it, it is
    removed from the queue, nothing was sent and the id is freed. Otherwise it may have
    reached the server, so the call ends `CANCELLED` locally, keeps its id until its `end`
    or the end of the connection, and gets a cancel frame (by the sender right after the
    hand-over, `cancel_after_start`, or by the canceller). An interrupt inside
    `websockets`' `send` may leave the frame with `websockets`, which sends it with the next
    frame; `withdraw` cannot tell that from "never sent" (nothing was queued under the
    ticket), so that call keeps its id until the connection ends unless its `end` arrives.
    A cancel never goes out before its start.
    While a cancel frame is being handed over its id is not given to a new call
    (`_call_ids_with_cancel_on_its_way`), so a cancel cannot reach a newer call with the same
    id. `TestInterruptedSend`, `TestCancelReachesOnlyItsOwnCall`.
  - **A stop is sent whatever its caller does.** The rule: nothing the caller does after making
    the call decides whether a stop is sent; a timeout, an interrupt, `cancel()`, leaving a
    stream's `with` block, dropping the stream, an overflow or an undecodable message only
    decide whether the caller hears the answer. `_start_call` judges the request once, with
    the bridge's function (`stop_commands.encoded_request_only_stops_things`, which imports
    only `linuxcnc_pb2` and protobuf): `_PendingCall.is_stop` for a `SEND_COMMAND_METHOD`
    whose request only stops something, whatever its timeout (0 included). Where it is
    enforced:
    - `_send_cancel` returns at once for a stop (every cancel goes through it: the canceller,
      `cancel_after_start`, the interrupted hand-over), and `_take_back_unsent_start` returns
      False for one. `WebSocketStream.cancel()`, `_give_up_locally` and `_abandon_call` do
      not even queue it; they end the call for the caller with `... ; a stop is not taken
      back: it is still sent (or was sent) while the connection stays open, and its answer
      will not be reported` (`_STOP_STILL_SENT`).
    - Never withdrawn: the start is queued with no deadline, so the sender waits for room
      without one (and waits again if `reserve_room` returns False with the writer running),
      skips the hand-over deadline check, and makes `WriteTicket(expires_at=None)`. The
      caller still waits only until its send deadline: `_wait_until_start_sent` then ends the
      call locally (`end_locally`, DEADLINE_EXCEEDED "The timeout passed while the stop
      waited to be sent; ...") and raises, without `_withdraw_start`.
    - `_give_up_on_start` hands a stop to `_keep_stop_whose_caller_left`: CANCELLED for the
      caller, messages let go, nothing withdrawn.
    - **A registered stop has its frame** (the invariant against `KeyboardInterrupt`, which
      can land at any bytecode boundary, a `with lock:` body included). For a stop,
      `_start_call` does the closed check, takes the id, encodes the frame and checks its size
      (`_encoded_start_frame`; `RESOURCE_EXHAUSTED` raised before anything is registered),
      registers the call and puts it on the sender's queue, all in one hold of `_lock` (a
      stop's frame is tens of bytes; any other call is still encoded outside the lock).
      Recovery only ever completes the work: `_keep_stop_whose_caller_left` returns for a stop
      that is not registered (it never existed: interrupted before the dict store, or too
      large), and queues one registered but neither handed over nor `start_queued` (put and
      flag first, in its lock hold, before `finish`). Queued twice, it is sent once
      (`_start_is_wanted` is False once the frame was handed over). An interrupt before the
      registration means the call was never made, like one a line before `call_unary`. A
      second interrupt inside the recovery leaves the stop registered with its frame but in no
      queue: the flush at `close()` sends it (below), and so does the finalizer of a dropped
      client. `TestAStopRegisteredInNoQueue` builds that state exactly with `PutRaisesTwice`
      (a stand-in queue whose `put` raises twice). `TestARegisteredStopHasItsFrame` raises
      `KeyboardInterrupt` (`keyboard_interrupts_at`) at every statement of `_start_call` for a
      stop (a caller thread of its own, so pytest never sees it), requires it to fire except
      in the branches a stop does not run (named by their conditions), and accepts only
      "sent once, id taken until its `end`" or "not registered, nothing sent, the caller not
      told 'still sent'";
      `test_an_interrupt_right_after_the_stop_was_registered_still_sends_it`
      failed before the change.
    - The id stays taken until the stop's `end` or the end of the connection, also when the
      caller left before the start was handed over.
    - **A timeout of 0 is sent for a stop** (by decision): the bridge
      applies no deadline to a stop, so 0 decides nothing there, and its realistic source is a
      computed budget (`max(0, deadline - now)`) in a cleanup path that sends a jog stop. The
      frame carries `timeout_ms: 0`; the caller is treated like any caller whose deadline has
      passed: `DEADLINE_EXCEEDED` "still sent" at once if the start is not yet handed over,
      else the real answer within the 1 s margin, else `DEADLINE_EXCEEDED` at the margin
      (`test_stop_with_a_timeout_of_0_is_still_sent`).
    - **`close()` flushes the stops** (`_flush_queued_stops`). Before, it
      dropped a stop still waiting for room, and also one already handed over but not yet
      written: `websockets`' `close()` queues the close frame behind it, waits the 2 s
      handshake and then `close_socket()` clears the writer's queue. So the flush has two
      halves, under one deadline from the start of `close()`, `STOP_FLUSH_TIMEOUT_SECONDS`
      (5.0, a module constant; spent only while a stop is unwritten; not the 30 s stall
      timeout, since `close()` is what `with` exit runs after a Ctrl+C, and a byte every
      29 s never stalls). **The flush is shared state, not a call:** `_flush_deadline`,
      `_flush_marker_queued`, `_flush_reported`, under `_lock`. The first closer fixes the
      deadline and queues the marker; every closer (a second `close()` in another thread,
      the reader after an unreadable frame, a retry after an interrupt) waits for the same
      outcome (`_starts_flushed`, the tickets written) up to that deadline before it begins
      the closing handshake. Before, a later closer skipped the flush and its handshake cut
      the first closer's stops off ("not sent"; also the reader's `_fail_pending_calls`
      under a user's flush). `_closing` is a property, `_flush_deadline is not None`, so
      the two cannot disagree after an interrupt between assignments. The WARNING is logged
      once (`_report_unwritten_stops_once`). `TestOverlappingClose` (two closers, an
      unreadable frame during a user's flush and the reverse order, with the server reading
      again 3 s later, past the 2 s handshake; the WARNING once).
      1. Hand over. Under `_lock`: the deadline (if not set) and `_FLUSH_STOPS_AND_END` on
         the sender's queue (once; skipped once the connection is over or the writer has
         stopped). Every stop is registered and queued in one hold of that lock, so
         every stop is ahead of the marker; a start that is not a stop is put outside it and
         may land behind, where nobody takes it, and it fails with the rest when the
         connection ends. Then `wake_room_waiters()`: the sender's room wait
         (`reserve_room` for a stop, `wait_for_room` otherwise) has
         `stop_waiting=self._is_closing`. Every hand-over of a stop goes through
         `_wait_for_room_for_stop` (`WriteTicket(expires_at=None)`), and in closing mode
         the sender ends any other start unsent with `UNAVAILABLE`
         "The client closed the WebSocket connection before the request was sent. Nothing
         was sent" (`_closed_before_sending`), at once, not after the flush. At the marker,
         `_hand_over_registered_stops` hands over every registered stop that still has its
         frame: the registry, not the queue, is the authority, so a stop whose `put` was lost
         to a second interrupt is found too. `_starts_flushed` is set in the sender's
         `finally`, so a sender that has ended (the server closed, the rollback) costs no
         wait.
      2. Wait for the writer: `QueuedWriteSocket.wait_until_written(tickets, ...)` for the
         tickets of the stops not written yet. `WriteTicket.written` (shared with the bridge,
         which does not use it): the writer counts `written_entry_count` when `_write_all`
         returned True for an entry (also if the queue was dropped meanwhile) and notifies;
         `written` is True once every entry queued under the ticket so far was written, never
         for a ticket with nothing queued or one withdrawn. Returns at once when the writer
         stops.
      **The deadline ends the hand-overs:** after it nothing more is handed to the writer.
      `_wait_for_room_for_stop` returns False once it has passed (a wait of 0 s would still
      succeed while there is room), and `_hand_over_if_wanted` looks again under `_lock`
      right before it marks a stop handed over (a stop whose room was reserved just before
      the deadline is left too, and its reservation released). Such a stop stays registered
      with its frame and is reported "not sent" when the connection ends.
      At the deadline with stops unwritten: one WARNING that tells three kinds apart, so it
      never calls a stop dropped that may still go out ("N stop(s) were not written to the
      connection within 5.0 s of close(): A not handed to the connection's writer, which are
      not sent, B being handed to it and C waiting in the writer, both of which may still be
      written while the connection closes"). B and C are told apart by the write ticket
      (`_start_is_in_the_writer`: `queued_entry_count > 0`), not by `start_handed_over`: the
      sender marks a stop handed over before `websockets` has passed its frame to the writer,
      and it can wait there for the library's send lock past the deadline; the frame can
      still reach the writer and be written then. A stop the writer holds can still be
      written during the closing handshake, and only one not written before the connection
      ends gets "This stop was not sent".
      `test_a_stop_still_being_handed_over_is_not_counted_in_the_writer` (the send lock held
      across the deadline).
      `test_nothing_is_handed_over_once_the_flush_deadline_has_passed` (the deadline passing
      before the room wait and between the reservation and the hand-over). Then the
      handshake as before.
      An interrupt anywhere in `close()` aborts it (above). Called from the sender thread (a
      finalizer of something else),
      it does not wait. A call made once `_closing` is set is refused `UNAVAILABLE` "The
      client is closing the WebSocket connection" (+ ". This stop was not sent" for a stop).
      A stop cannot overtake a large upload being written: frames go out whole and the
      writer is FIFO, which is why the second half has a time bound.
      **Pacing (`_wait_for_room_for_stop`, `_room_limit_for_a_flushed_stop`):** before
      `close()` a stop waits for room under `SEND_BUFFER_BYTES` with no deadline; once
      closing (also when closing begins mid-wait) under the writer's cap
      (`QueuedWriteSocket.max_pending_bytes`, read on every wait) less
      `UNWAITED_WRITE_BUFFER_BYTES` and its own length, until the flush deadline. Used by
      `_send_next_queued_start`, `_hand_over_registered_stops` and, without a deadline,
      `_send_stop_of_a_dropped_client`. `sendall` fails the whole writer past the cap and
      `_stop_writing` drops every stop handed over before, so a flush must never pass it;
      the 1 MiB reserve is kept for cancels, pongs and the close frame. **The look and the
      room are one step** (`QueuedWriteSocket.reserve_room`, see websocket-bridge.md "Write
      tickets"): every stop, before and after close() and in the dropped-client path,
      reserves the exact size of its frame on the wire (`_client_frame_bytes`: payload, 2
      bytes of header, 2 or 8 of extended length from 126 and 65536 bytes of payload on, 4 of
      mask; one frame, no compression; `TestClientFrameBytes` measures it against what
      `websockets` writes at 125/126 and 65535/65536) under its own `WriteTicket` in the lock
      hold of the look, sends
      inside `ticketed_writes` of that ticket, and releases what is left in a `finally`
      (`_hand_over_stop_when_there_is_room`, `_send_stop_of_a_dropped_client`). Cancels and
      pongs written meanwhile count the reservation, so they can use up the reserve but the
      stop is never the write that crosses the cap. Before, the look and the enqueue were
      separate and concurrent cancels could push the stop over the cap, which dropped the
      whole queue, earlier stops included
      (`test_writes_made_while_a_stop_is_handed_over_cannot_make_it_cross_the_cap`: a cap cut
      to ten stops, another thread writing cancels between the reservation and the hand-over
      until the writer itself refuses one (its `_fail` recorded, not run), the peer reading
      nothing until the ticket shows the stop queued, and the queue never above the cap).
      The reservation is exact because room reserved and not used would count against the
      cancels, pongs and close frame written meanwhile and could make one of them cross the
      cap, which drops the stops queued before
      (`test_a_reservation_leaves_exactly_the_room_the_stop_does_not_use`: the cap cut to the
      stop's frame plus one cancel; the cancel and the stop both fit). Invariant:
      a frame is at most `max_message_bytes`, so the limit is at least `SEND_BUFFER_BYTES`
      and every stop fits once the queue drains. A stop with no room by the deadline is left
      registered and reported "not sent" when the connection ends (and counted in the
      WARNING); earlier ones are untouched. `TestFlushNeverFailsTheWriter` (40 stops against
      a cap cut to about ten, sent once the server reads; left at the deadline and reported;
      the invariant; a dropped client).
    - **The same flush on an unreadable frame from the server** (`_read_next_frame` through
      `_flush_stops_then_close`, and `_reader_ended(connection_is_over=False)` before it
      fails the calls): the connection is still open, so the stops go out first and are then
      not failed as "not sent". The reader thread waits there up to the flush time.
    - **When a stop is not sent**: only when the connection is over or was closed before the
      stop was written. The details then end with "This stop was not sent"
      (`_with_stop_not_sent`: a closed or closing client at the call, `_fail_pending_calls`
      for a stop whose `start` was not written whole (`_start_was_written`: handed over, with
      a ticket, `written`; decided under `_lock`; a frame finished in the instant after the
      look is said to be unsent, the safe direction, and the bridge discards a partial
      message), `_end_start_unsent` and the not-gone-out outcomes of `_hand_over_start`,
      `_stop_not_sent_failure`). If the caller had already left (it was told "still sent"), a
      warning is logged, since nobody else hears. A process that exits without `close()` (the
      client threads are daemons) loses what is queued; the docs say to end the program
      through `close()` or the `with` block.
    - **The answer of a stop whose caller left is logged when it is bad**.
      In `_route_frame`: `_PendingCall.finish` returns whether it set the final status (as
      `end_locally` does), and an `end` it did not set (the call had ended locally: a
      timeout, an interrupt, `cancel()`) or one for a stop whose reader is gone (a dropped
      stream) goes to `_report_unheard_stop_answer`, in the reader thread. Its first
      `message`, which `deliver_message` would drop, is kept on the call
      (`unheard_answer`, under `_state`; kept for every stop, also when it arrived while the
      caller still waited, so a stream left between its `message` and its `end` is not
      reported as unanswered: `test_an_answer_that_arrived_before_the_caller_left_is_not_reported_missing`). WARNING on the module's logger, one line: a
      status other than OK ("... ended with UNAVAILABLE: ... (reason 'not-connected'); it
      may not have been carried out"), an `RCS_ERROR` ("... was answered RCS_ERROR (not_sent
      True): <error_message>"), OK with no message or one that does not decode; `RCS_DONE`
      at DEBUG. Not for `acknowledged` false or unset: for a stop the server reads it only
      opportunistically ("Stops first"), so it would be noise on a healthy machine. No
      callback or "late answer" API. A call that is not a stop logs nothing.
      `TestAnswerOfAStopWhoseCallerLeft` (timeout, interrupt and `cancel()` x UNAVAILABLE,
      RCS_ERROR, RCS_DONE; a dropped stream; a call that is not a stop).
    - **Known bound, not resolved: no priority lane.** The one sender thread sends the starts
      in order, each after `wait_for_room`, so a stop waits behind every earlier start, each
      for up to its own timeout and without limit behind one that has none. Delay, not loss.
      The browser client's stops go ahead of the other frames; a Python equivalent (stops on
      the canceller's path, which sends small frames without waiting for room, and the
      `SendCommand` starts it overtakes ended `ABORTED`) is a follow-up. Meanwhile the docs
      advise a second client for stops.
    Tests: `TestStopIsJudgedLikeTheBridge` (the shared function, the vectors, which calls
    count), `TestStopIsSentWhateverItsCallerDoes` (timeout while waiting for room, timeout
    while in the writer's queue, the local deadline, an interrupt while waiting for room,
    between `put` and the flag, while waiting for the answer and at `_start_call`'s return,
    a stop stream cancelled, left by `with` and dropped, timeout 0 sent; each shows no
    cancel frame by a marker stream cancelled afterwards, `frames_up_to_a_cancelled_marker`,
    and the id taken until `end`, `assert_id_taken_until_its_end`), `TestStopThatCannotBeSent`
    (a closed client, the warnings with a server that takes nothing),
    `TestCloseFlushesTheStops` (a stop waiting for room at `close()`, a stop that timed out
    while queued and then the `with` block ends, a stop behind a backlog the server
    reads only after 3 s, a queued call that is not a stop, a stop made during `close()`,
    `close()` after the server closed, no flush time spent without an unwritten stop, a
    dropped client, an unreadable frame, a second interrupt at every statement of the
    recovery), `TestAStopRegisteredInNoQueue`, `TestOverlappingClose`,
    `TestInterruptedClose`, `TestFlushNeverFailsTheWriter`, `TestCloseFromASignalHandler`,
    `TestStopWhoseTimeoutPassesDuringItsHandOver` (a `send` that does not return by the
    timeout: "being sent ... it is still sent", then the start arrives). All but the
    vectors test fail against the client before the change.
  - A request whose `ClientFrame` exceeds `max_message_bytes` fails locally with
    `RESOURCE_EXHAUSTED` and nothing is sent (the bridge would close the connection, 1009).
  - Streams buffer at most `DEFAULT_MAX_BUFFERED_STREAM_MESSAGES` (1024; client
    `max_buffered_stream_messages`, per call `max_buffered_messages`); one more ends the call
    locally with `RESOURCE_EXHAUSTED` after the kept messages and cancels it. A
    `WebSocketStream` that is garbage-collected before it ended cancels itself
    (`weakref.finalize`, `atexit = False`). Its finalizer, `_abandon_call` and a start given
    up after it was handed over (`_give_up_on_start`, `_hand_over_start`: no stream object
    exists then, `test_stream_interrupted_as_its_start_returns_lets_go_of_its_messages`) also let go
    of the kept messages at once (`let_go_of_unread_messages`: sets `reader_gone`, takes no
    lock; `deliver_message` checks `reader_gone` after appending, so a message added at the
    same moment is dropped too), also for a stream that had already ended (an overflowed
    one). An overflowed stream that is still being read keeps its backlog: overflow sets
    `abandoned`, not `reader_gone`. `TestDroppedStreamMemory`.
  - **A stream message that does not decode** (`WebSocketStream._fail_undecodable_message`)
    ends the stream as the browser client does: `_abandon_call` with `INTERNAL` "Could not
    decode a response message: ..." (unread messages let go, the cancel queued for the
    canceller), that error is raised and the next `__next__` raises `StopIteration`. The id
    stays taken until the server's `end`. A call whose `end` already arrived (OK or not)
    still raises `INTERNAL`, since the browser decodes on arrival; `_send_cancel` sends
    nothing for it. `TestUndecodableStreamMessage`. A unary response that does not decode raises
    the same `INTERNAL` error once the call ended OK (nothing to cancel then;
    `test_undecodable_unary_response_fails_with_internal`).
  - **A unary call must end OK with exactly one message**, as in the browser client.
    `_PendingCall(is_unary=True)` counts every message in `response_message_count` as it
    arrives, keeps the first and drops the rest, and never overflows; `call_unary` raises
    `INTERNAL` "A unary call ended with N response messages instead of one" for any count
    but one. A non-OK status wins over the count. `TestUnaryResponseCount` (messages
    buffered before the caller reads, and read one at a time).
  - `wait_for_headers(timeout)` returns `True` on
    headers, `False` on timeout or a normal end without headers, and raises the call's error
    if it failed before any headers.
  - **`WebSocketStream.cancel()` ends the call for the caller at once, as in gRPC, and never
    waits for the connection.** It takes back a start not sent yet (nothing sent, id
    freed); otherwise it ends the call locally `CANCELLED` (`end_locally`: unread messages
    dropped, a reader waiting in another thread woken, the error raised once and the
    iteration ended after it) and hands the call to the canceller, which sends the cancel
    frame. Sent from the caller's thread, the cancel waited up to the closing-handshake
    timeout (2 s) when the server held the handshake open, and the iteration went on
    yielding buffered messages until the server's `end` (a stream without a timeout whose
    server never answered waited for ever). The id stays taken until the server's `end`.
    `__exit__` logs a cancel that fails while the `with` block is left because of an
    exception, so the block's exception is the one raised. A stream of a stop ends for the
    caller the same way, but no cancel is queued and the stop is still sent (see above).
    `TestCancelEndsTheStreamAtOnce`,
    `TestCancelDuringAClosingHandshake`.
  - `proxy=True` lets `websockets` follow the environment's proxy settings, except that a
    loopback URL (`localhost`, 127/8, `::1`; `_is_loopback_url`) connects directly, as a
    browser does; `None` never uses a proxy.
  - `call_unary`, `call_stream`; `LinuxCNCWebSocketStub`, `HalWebSocketStub` and
    `HealthWebSocketStub` are built from the service descriptors. Call ids count from 1 and
    wrap at `MAX_CALL_ID` (2^32 - 1), skipping ids in flight.
- **Browser client** (`packages/node/src/browser/client.ts`, exported through
  `browser/index.ts` with the browser `linuxcnc.ts` and `hal.ts`, but not the frame types of
  `websocket.ts`): `LinuxCNCWebSocketClient(url, { WebSocket?, maxBufferedStreamMessages?,
  maxMessageBytes? })`,
  global `WebSocket` by default, `binaryType = 'arraybuffer'` (a Blob is read asynchronously
  and could reorder frames). RPCs grouped as `client.linuxcnc.*` (12, `getServerInfo`
  included) and `client.hal.*` (9), lower camel case, written out by hand in the constructor
  and the two `*WebSocketMethods` interfaces: a new RPC needs a line in each and a test in
  `websocket.test.ts`. Requests as `DeepPartial` objects, options `{ timeoutMs, signal,
  maxBufferedMessages }` (`timeoutMs` a whole number 0..2^32-1, otherwise `RangeError`; see
  the deadline rules below). Unary calls return a `Promise`. Streams
  are `ServerStream` (async iterable, `cancel()`, `accepted`, and leaving the loop cancels).
  `callUnary`/`callStream` take a method name and bytes (for the health service).
  `opened()`, `close()` (code 1000), `isClosed`, `GrpcStatusCode`, `WebSocketRpcError`
  (`code` number, `details`, `reason`: `CallEnd.reason`, `''` by default and for errors the
  client makes itself). A call stays in `activeCalls`, and so keeps its id, until the
  server's `end` or the connection closes, whatever the caller did (abort, cancel, leaving
  the loop, buffer overflow, a message it could not decode); only a start still in the
  outgoing queue is dropped and frees its id at once, except a stop's. After a cancel the
  call's listener is replaced by `IGNORING_LISTENER` (the caller reports the outcome itself).
  - **A stop is sent whatever its caller does.** Nothing after the call decides whether a
    stop (`callOnlyStopsThings`) is sent: deadline, abort, `ServerStream.cancel()`, leaving
    a `for await` loop, overflow, a decode error. They only decide whether the caller
    hears the answer. The rule sits in the handle `startCall` returns (`CallHandle.isStop`),
    which every one of those paths calls: for a stop its `cancel` clears the deadline timer,
    sets `IGNORING_LISTENER` and returns, with no `withdrawQueuedStart` and no
    `queueCancelFrame`, so the id stays taken until the server's `end`, also for a start
    still queued. It is enforced where frames leave the queue too: `OutgoingFrame.isStop`,
    and `withdrawQueuedStart` returns false for a stop's start, so only `sendQueuedFrames`,
    `closeOpenSocket` (for `close()` and `failProtocol`) and `shutDown` take one out. The caller gets `CANCELLED`
    (`stopCancelledError`: "... a stop is not taken back: it is still sent (or was sent),
    and its answer will not be reported"). A stop made with an already aborted signal is
    still sent (`runUnary` and `ServerStream` start it, then cancel it; `ServerStream`
    learns `callIsAStop` from `callStream`/`streamMethod`); any other call is not started.
  - **The signal is looked at again after `startCall`, and a call never started is never
    aborted.** `runUnary` and the `ServerStream` constructor call `startCall` first and
    only then test `signal.aborted` (then cancel at once) or add the abort listener. A
    signal that fires inside a synchronous `send()` of the start (an adapter, or a listener
    it runs) is heard that way: a call that is not a stop gets `CANCELLED` and a cancel frame
    (its start went out; the id is kept until `end`), a stop gets `stopCancelledError` and no
    cancel frame. Adding the listener before `startCall` does not work in `runUnary` (the
    abort handler needs the handle being assigned). A `NOT_STARTED_HANDLE` (connection over,
    `timeoutMs` 0 for a call that is not a stop, too large, an encode failure in
    `streamMethod`) gets no listener and no abort: its `onEnd` is a microtask away with the
    real reason, "This stop was not sent" included, and `ServerStream.cancel()` returns
    without finishing for it, for the same reason. A start whose `send()` threw also returns
    `NOT_STARTED_HANDLE`, but its `onEnd` already ran inside `startCall` (`shutDown`); the
    `settled`/`finished` check before the handle test is what returns there. Do not take a stream's cancel text from `callIsAStop` (true also for a
    stop that could not be started); it comes from `callHandle.isStop`. Tests:
    `describe('an abort inside send(), and a call that was never started')`.
  - **Not sent only when it cannot be**: the connection is over or ends first (`shutDown`
    notes the stop starts still queued and fails them with `stopNotSentError`, details
    ending "This stop was not sent"; a stop made after the end gets the same). A `timeoutMs`
    of 0 does not keep a stop back (the bridge forwards a stop whatever its `timeout_ms`).
  - **`closeOpenSocket(closeCode, closeReason, error)` is the one way the client closes a
    socket that is still open**: if the connection is not over and the socket is open it
    hands every queued stop start to `send()` whatever `bufferedAmount` says
    (`sendQueuedStopStarts`; the WebSocket sends its buffer before the close frame, and the
    bridge does not cancel a stop because its connection ended), then `shutDown`. `close()`
    and `failProtocol` (a frame that is not binary or does not decode: the socket is open and
    the bridge reads independently of what it sent) use it. `failSend` (a `send()` has just
    thrown) and `handleClose` (the socket is closed) cannot flush and call `shutDown`
    directly; before the open the stops fail as not sent. A stop handed over by the flush is
    no longer queued, so it fails with the connection's error and without "not sent" (it went
    out; its answer is unknown). A `send()` that throws during the flush ends the connection
    through `failSend`; the stops after it say "not sent". Rule for the future: any teardown
    that closes an open socket for a reason other than a failed send goes through
    `closeOpenSocket`. A caller that already got `CANCELLED` or `DEADLINE_EXCEEDED` is not
    told (its listener is `IGNORING_LISTENER`). Tests: `describe('a stop is sent whatever its
    caller does')` and `describe('a frame from the server that cannot be read, with stops
    queued')` in `websocket-client.test.ts`.
  - **Outgoing queue** (#41: a stop must not wait behind a large upload in the browser's
    buffer). Every frame goes through `priorityOutgoingFrames` (cancels, starts of stops) or
    `otherOutgoingFrames`, each FIFO, and `sendQueuedFrames` hands them to `socket.send` while
    the socket is open and `bufferedAmount` is below `OUTGOING_BUFFER_THRESHOLD_BYTES`
    (256 KiB, exported), checked before each frame (so a frame larger than that still goes).
    Otherwise it polls with a `setTimeout` chain every `OUTGOING_QUEUE_POLL_INTERVAL_MS`
    (10 ms; browsers have no drain event), only while frames wait: the timer is cleared when
    the queue empties and in `shutDown`, which also empties the queue (its calls fail with
    the rest). No `bufferedAmount` (`typeof` not number): every frame goes at once, as
    before. Before the open everything waits (this replaced `startFramesWaitingForOpen`);
    `handleOpen` calls `sendQueuedFrames`. Each frame is `shift()`ed from the live queue
    just before its `send()`, and a reentrant call into the client while it runs only
    queues (`sendingQueuedFrames`), so a call that a `send()` (or a listener it fires)
    cancels is still found queued and never sent (#9: `a held call cancelled from inside
    send() on open is never sent`, `a call cancelled from inside send() while the queue
    drains is never sent`).
  - **Stops** (`stop-commands.ts`, not exported from `index.ts`): `callOnlyStopsThings`
    is the same list as `only_stops_things` in `stop_commands.py` (keep them the same),
    judged from the encoded request with `StrictWireReader` (`wire-reader.ts`) as protobuf
    reads it: the last `command` member on the wire, repeated occurrences merged, a
    mismatched wire type skipped, the same for `ProgramCommand`'s oneof; bytes that do not
    parse are not a stop. Each occurrence of the judged member is read on its own before
    the occurrences are joined (two malformed halves must not join into a stop, as Python
    refuses them), and a tag written in more than five bytes is refused (upb reads a tag
    from at most five). It parses only the top level and the member it judges, and checks
    no UTF-8, so a malformed other member or invalid UTF-8 anywhere (also in
    `ProgramCommand.open` before an abort) is a decode error, so no stop, in Python and can
    still read as a stop here; only hand-built `callUnary` bytes can do that. That is the
    one allowed direction of a divergence: the server says no, the browser says stop (the
    request jumps the queue and the server refuses it); the other direction would leave a
    stop in the ordinary lane. Both suites assert it over the shared vectors
    (`browser_client_answers`/`divergence` in `tests/fixtures/stop_command_vectors.json`,
    see tests.md). Tests: `websocket-send-and-decode.test.ts` over those vectors.
  - **A stop takes out the commands it overtakes** (decided beyond the issue): queuing a
    stop's start removes every waiting non-stop `LinuxCNCService/SendCommand` start
    (`withdrawCommandsOvertakenByAStop`) and fails it with `ABORTED` "... so this command
    was not sent", id freed. Sent after the stop, the server would carry it out after the
    stop (its "what a stop overtakes is refused" counts from arrival), so a jog start could
    outlive its jog stop. HAL commands and other calls are not taken out, only overtaken.
  - **The bound**: a frame already handed to the socket cannot be overtaken; a stop can
    wait behind one `UploadFile` frame (up to 11,535,360 bytes) on a slow link. The docs
    advise a second client for stops. Tests: `describe('the outgoing queue')` in
    `websocket-client.test.ts` (`BufferingFakeWebSocket`, fake timers, `vi.getTimerCount()`).
  - **Deadlines: `timeoutMs` counts from the call, queue time included** (before this, a
    start queued behind an upload or before the open was sent later with its whole timeout,
    and a jog start the caller took for expired could still run). A start in the queue
    carries `timedStart` (deadline on the client's monotonic clock, `now()`, and what the
    frame is made of): `sendQueuedFrames` checks the deadline as the frame leaves the queue
    (also if its timer has not run) and re-encodes it with the time left; one still queued
    at its deadline is dropped and fails `DEADLINE_EXCEEDED` "... Nothing was sent" (id
    freed). `timeoutMs` 0 fails at once, unsent, for a call that is not a stop. A call that was sent and has no answer
    `LOCAL_DEADLINE_MARGIN_MS` (1000) after its deadline is given up locally
    (`DEADLINE_EXCEEDED`) and cancelled; timers longer than `setTimeout` can wait are waited
    out in steps. **Stops are the exception** (`callOnlyStopsThings`): never withdrawn and
    never cancelled over a deadline, their start always carries the whole `timeoutMs`, never
    re-encoded: the bridge does not apply `timeout_ms` to a stop (forwarded whatever the
    value, no gRPC deadline, its `end` is the server's answer), so the value is only carried
    along, and the client's own timer is what ends the call for the caller. A stop still
    queued at its deadline fails `DEADLINE_EXCEEDED` for the caller and is still sent; one
    sent is given up after the margin with no cancel. A stop with `timeoutMs` 0 is sent with
    `timeout_ms` 0 and its caller is treated like one whose deadline has passed: sent at once
    on an open socket with room, it gets the real answer if it comes within
    `LOCAL_DEADLINE_MARGIN_MS`, else `DEADLINE_EXCEEDED`; queued (before the open or behind
    `bufferedAmount`), `DEADLINE_EXCEEDED` "... still sent" at the 0 ms timer. Tests assert on
    what was sent, not only on the status. `describe('deadlines')`.
  - **Size: `maxMessageBytes`** (default `DEFAULT_MAX_MESSAGE_BYTES`, 11,535,360, the
    bridge's default; a whole number of at least 1, `RangeError` otherwise). A start frame
    larger than it is not queued: the call fails `RESOURCE_EXHAUSTED` "... Nothing was sent",
    instead of the bridge closing the whole connection with 1009 (measured: 4 Mi `€`
    characters pass the server's character limit at 12 MiB of UTF-8).
    `describe('the message size limit')`.
  Unread stream messages are bounded:
  `DEFAULT_MAX_BUFFERED_STREAM_MESSAGES` (1024), the client option `maxBufferedStreamMessages`
  or the call option `maxBufferedMessages`. One more cancels the call and fails the stream
  with `RESOURCE_EXHAUSTED` after the kept messages. No reconnect: after a close every call
  fails with `UNAVAILABLE`. A frame it cannot read closes the socket with 4000, after the
  queued stops have been handed over (`closeOpenSocket`).
  A `send()` that throws (the flush at open, a start, a cancel) ends the connection
  (`sendFrame` returns the error, `failSend` calls `shutDown`): nothing more is sent, the
  socket is closed with 4001, `opened()` and every call fail `UNAVAILABLE` (the detail uses
  `describeThrownValue`, which never throws, even for a thrown `Object.create(null)`). The
  call whose start failed fails with the others inside `startCall`, before the method
  returns, so a cancel or abort right after cannot turn it into `CANCELLED`; `runUnary`
  registers no abort listener for a call already settled there, and no method throws. The
  call whose cancel failed is not told: its listener is already `IGNORING_LISTENER` (its
  caller reports `CANCELLED` or `RESOURCE_EXHAUSTED`).
  `ServerFrame`s are read by `decodeServerFrame` in `client.ts`, not the generated
  `ServerFrame.decode`: the last `kind` member on the wire wins and repeated `end` members
  merge field by field, as in Python; the generated decoder keeps every member and replaces
  an embedded message. It uses its own `StrictWireReader`, not bufbuild's `BinaryReader`
  (which truncates a length above 32 bits, skips a group without checking its closing field
  number, and lets generated code stop silently at a stray end-group tag). It refuses
  what protobuf parsers refuse: truncated or overlong varints, a tag above 32 bits or
  written in more than five bytes, field 0,
  wire types 6 and 7, an end-group tag outside its group or for another field, a length
  beyond the data, invalid UTF-8 in `status_message` or `reason`. Each embedded `end`/`headers`
  occurrence is parsed on its own before it is merged. A refused frame takes the
  unreadable-frame path (close 4000). `oneof=unions` was not used: it would change the
  frame types and still not merge. Tests:
  `src/__tests__/websocket-send-and-decode.test.ts` (hand-built bytes, checked against
  Python's `WhichOneof`).
  `package.json` `exports` has `./browser`, and the `.` entry is unchanged. `typesVersions`
  maps `browser` to `dist/browser/index.d.ts` for `moduleResolution: node10` (the default
  for `module: commonjs`), which ignores `exports`; without it `import ... from
  'linuxcnc-grpc/browser'` failed with TS2307 there. No released version has `./browser` yet.
- **Browser codegen** (`packages/node/src/browser/`): see "Generating Protos".
- **Mock server** (`tests/mock_server.py --websocket-port PORT`): starts the same bridge in
  front of the mock and prints `WEBSOCKET_READY:<port>` after `READY:<port>`, so the Python
  and Node tests share one fixture. Both lines carry the port actually bound, so `--port 0
  --websocket-port 0` works; the bridge's target is `websocket_grpc_target(--host, bound
  port)`, and its limits are `MOCK_WEBSOCKET_LONG_RUNNING_CALLS` and
  `MOCK_WEBSOCKET_SHORT_CALLS` (13 and 3, what the real server's `websocket_call_limits`
  gives with its default 32 workers; the mock itself has one pool of 32 threads, no command
  pool and no stream budget).
  `packages/node/src/__tests__/websocket.test.ts` starts it with `--host 127.0.0.1 --port 0
  --websocket-port 0`. Its signal handler only appends to a list and the main thread polls
  it every `SHUTDOWN_POLL_INTERVAL` (0.05 s), then closes the bridge and calls
  `server.stop(grace=5).wait()` in a `finally`, as `serve()` does. Stopping the server inside
  the handler can deadlock (see "`serve()`'s signal handler only appends to a list").
- **e2e**: `TestE2EWebSocketBridge` in `tests/test_e2e.py` (six tests, listed in
  `docs/content/e2e-testing.md`) runs against the real server started by `e2e.yml` with
  `--websocket-port "$E2E_WEBSOCKET_PORT"` (8080); the tests read `E2E_WEBSOCKET_URL`, kept in
  step with the port in the workflow's `env`. Its `websocket_client` fixture depends on the
  gRPC stub, so without a server the tests skip like the rest, and with the server up but no
  bridge they fail rather than skip.
  - **Same LinuxCNC, checked before anything changes**: the session-scoped autouse
    fixture `e2e_addresses_are_paired` fails the whole run (every test, before any
    machine change) when a selected test uses `websocket_client` and only one of
    `E2E_GRPC_TARGET` / `E2E_WEBSOCKET_URL` is set. Then for each WebSocket test the
    `websocket_client` fixture runs `prove_the_connection_reaches_this_linuxcnc` on the
    connection the test will use (`machine_on` requests `websocket_client` first):
    StreamErrors over that WebSocket connection, an operator message with random text
    over gRPC, and the text must arrive within 10 s. One error channel per LinuxCNC, so
    this ties the connection to the LinuxCNC itself; a file round trip (tried first) only
    proved a shared NC files directory. Needs the error channel on (`auto`, the default and
    what `e2e.yml` uses, which on its headless sim reads like `always`; `on-demand` or
    `always`); it relies on LinuxCNC taking an operator message in E-stop (not measured).
    LinuxCNC gives each message to one reader, so on a sim with a GUI that reads the error
    queue (AXIS) the GUI can take it first and the check fails; the docstring and
    `e2e-testing.md` say so. After cancelling the stream it sleeps
    `LONG_RUNNING_SLOT_LINGER_SECONDS` + 0.2 s, because the cancelled stream holds a
    bridge long-running place that long (bridge-wide; the per-connection count is freed at
    once); when the bridge-wide cap was 6, the fast mock run of the class otherwise hit it in
    the E-stop test. `e2e.yml` sets both variables.
  - **The E-stop test's overlap**: the long WaitComplete is started with
    `websocket_client.call_stream` (it returns once the start frame is with the
    connection; the bridge's method table still treats the call as unary, so the answer
    is its one message), then a 0.5 s targeted probe wait on the same dwell, on the same
    connection, must answer `RCS_EXEC` after its whole timeout, and after the E-stop the
    long wait must answer `RCS_DONE`/`RCS_ERROR` after the E-stop was sent. The server's
    handler for the long wait starting is inferred from ordering, not observed; the
    docstring says so.
- **Freezing LinuxCNC's task (`TestE2EUnresponsiveTask`)** signals only the process in
  `E2E_LINUXCNC_TASK_PID` with the start time in `E2E_LINUXCNC_TASK_START_TIME` (field 22
  of `/proc/<pid>/stat`), which `e2e.yml` sets from `pgrep -x milltask` after LinuxCNC is
  ready, and only when `E2E_GRPC_TARGET` is exactly one literal loopback endpoint
  (`grpc_target_is_loopback`: `localhost`, `127.x.x.x`, `[::1]` with a port, optionally
  `dns:///`, `ipv4:`, `ipv6:`; no lookup, no address lists). `SignalTarget` only signals
  through a pidfd: without one (`PidfdUnavailable`) the test skips rather than use
  `os.kill`, which could reach a process that reused the pid. After the pidfd is open the
  start time, the name, being the only `milltask` and the server's INI are checked.
  Otherwise it skips, and that skip is not in `TOLERATED_SKIP_REASONS`, so CI fails if the
  variables are lost. Do not go back to finding the process by name and INI path alone:
  those are the same on another machine, and a loopback target can be a tunnel.
