/**
 * Jog Axis Example
 *
 * Jogs the X axis by a fixed increment, then jogs the Y axis continuously for
 * half a second and stops it.
 *
 * Usage:
 *   npx tsx jog_axis.ts [--host HOST] [--port PORT] [--skip-demo]
 *
 * Before it moves anything the example checks that the machine is on, that
 * every joint is homed and that the interpreter is idle. It does not take the
 * machine out of E-stop, power it on or home it: do that at the machine first.
 * It then switches to manual mode and turns teleop on, which is what an axis
 * jog needs. The checks are repeated on a fresh status right before each jog
 * is started.
 *
 * Safety Warning:
 *   This script moves the machine! Ensure you have clear access to E-stop
 *   and understand the jog parameters before running.
 */

import { program } from "commander";
import {
  LinuxCNCServiceClient,
  GetStatusRequest,
  LinuxCNCCommand,
  LinuxCNCStatus,
  CommandResponse,
  WaitCompleteRequest,
  Metadata,
  TaskMode,
  TaskState,
  TrajMode,
  InterpState,
  JogType,
  RcsStatus,
  taskStateToJSON,
  interpStateToJSON,
  credentials,
} from "linuxcnc-grpc";

program
  .option("--host <host>", "gRPC server host", "localhost")
  .option("--port <port>", "gRPC server port", "50051")
  .option("--skip-demo", "Skip demo movements (just show status)")
  .parse();

const opts = program.opts();
const address = `${opts.host}:${opts.port}`;

// Deadlines, in milliseconds. Every RPC gets one.
const RPC_TIMEOUT_MS = 5000; // GetStatus and SendCommand
const JOG_STOP_TIMEOUT_MS = 2000; // The jog stop has its own short deadline
const STATE_CHANGE_TIMEOUT_MS = 5000; // A mode or teleop change must finish within this
const WAIT_DEADLINE_MARGIN_MS = 5000; // WaitComplete's client deadline = its timeout + this
const MOTION_START_TIMEOUT_MS = 2000; // A jog that has not moved by now was refused
const MOTION_TIMEOUT_MS = 10000; // A jog must be finished and stopped within this
const POLL_INTERVAL_MS = 50;
// After a jog stop on a failure or an interrupt: how long fresh status reads
// may take to show the axis standing still. Worst case is this plus one
// GetStatus deadline (RPC_TIMEOUT_MS).
const STOP_CONFIRM_TIMEOUT_MS = 2000;
const STOP_CONFIRM_READINGS = 3; // Consecutive still readings that count as stopped

// The demo moves. Jog velocity is in machine units per second.
const AXIS_LETTERS = "XYZABCUVW";
const INCREMENT_AXIS = 0; // X
const CONTINUOUS_AXIS = 1; // Y
const JOG_VELOCITY = 1.0; // Machine units per second
const INCREMENT_DISTANCE = 1.0; // Machine units
const CONTINUOUS_JOG_SECONDS = 0.5;
const MOVED_THRESHOLD = 0.01; // Machine units; more than feedback jitter, far less than either jog
const STOPPED_VELOCITY = 1e-6;
// The task states in which the stop confirmation takes "not on" as stopped
// (the velocity sticks after an E-stop). An unspecified state is not one.
const MACHINE_NOT_ON_STATES: readonly TaskState[] = [
  TaskState.STATE_ESTOP,
  TaskState.STATE_ESTOP_RESET,
  TaskState.STATE_OFF,
];

class InterruptedError extends Error {}

/**
 * A jog stop was dispatched but fresh status did not show the axis stopped,
 * so the outcome is unknown. Not an InterruptedError: it exits 1 even when
 * Ctrl+C led to the stop.
 */
class StopNotConfirmedError extends Error {}

// Set by Ctrl+C or SIGTERM. The handlers only set this flag; the waits below
// check it, so the program always leaves through the code that stops the jog.
let interrupted = false;

function installInterruptHandlers(): void {
  const rememberInterrupt = (): void => {
    interrupted = true;
  };
  process.on("SIGINT", rememberInterrupt);
  process.on("SIGTERM", rememberInterrupt);
}

let outputLossIsIgnored = false;

/**
 * Keep running when the output has gone away.
 *
 * When the reader of a pipe closes it, a write to process.stdout or
 * process.stderr emits an 'error' event, and an 'error' event nobody listens
 * for ends the process: possibly between starting a jog and stopping it.
 * With these listeners the write is simply lost and the program carries on
 * to the stop. Called just before each jog starts.
 */
function keepRunningWhenOutputIsLost(): void {
  if (outputLossIsIgnored) {
    return;
  }
  outputLossIsIgnored = true;
  const ignoreLostOutput = (): void => {};
  process.stdout.on("error", ignoreLostOutput);
  process.stderr.on("error", ignoreLostOutput);
}

/** Sleep, but throw InterruptedError as soon as an interrupt arrives. */
async function pause(milliseconds: number): Promise<void> {
  // performance.now() is monotonic: a wall-clock step cannot stretch the
  // hold before a jog stop. Date is only used for gRPC deadlines.
  const wakeTime = performance.now() + milliseconds;
  while (!interrupted && performance.now() < wakeTime) {
    await new Promise((resolve) => setTimeout(resolve, Math.min(20, wakeTime - performance.now())));
  }
  if (interrupted) {
    throw new InterruptedError("Interrupted");
  }
}

console.error(`Connecting to ${address}...`);
const client = new LinuxCNCServiceClient(
  address,
  credentials.createInsecure(),
  {
    'grpc.initial_reconnect_backoff_ms': 1000,
    'grpc.max_reconnect_backoff_ms': 5000,
  }
);

let serial = 0;

function nextSerial(): number {
  return ++serial;
}

function deadlineIn(milliseconds: number): { deadline: Date } {
  return { deadline: new Date(Date.now() + milliseconds) };
}

function getStatus(): Promise<LinuxCNCStatus> {
  return new Promise((resolve, reject) => {
    client.getStatus(GetStatusRequest.create(), new Metadata(), deadlineIn(RPC_TIMEOUT_MS), (err, status) => {
      if (err) reject(err);
      else resolve(status);
    });
  });
}

/** Send a command. RCS_DONE in the response means dispatched, not finished. */
function sendCommand(cmd: LinuxCNCCommand, timeoutMs: number = RPC_TIMEOUT_MS): Promise<CommandResponse> {
  cmd.serial = nextSerial();
  cmd.timestamp = Date.now() * 1000000;
  return new Promise((resolve, reject) => {
    client.sendCommand(cmd, new Metadata(), deadlineIn(timeoutMs), (err, response) => {
      if (err) reject(err);
      else resolve(response);
    });
  });
}

/** Wait until the command that `sent` answers has finished. */
function waitComplete(sent: CommandResponse, timeoutMs: number): Promise<CommandResponse> {
  const request = WaitCompleteRequest.create();
  request.timeout = timeoutMs / 1000;
  if (sent.linuxcncSerial !== undefined) {
    // Wait on this command's serial.
    request.linuxcncSerial = sent.linuxcncSerial;
  } else {
    console.log("  Note: the server returned no linuxcnc_serial; waiting on the latest command sent by any client instead.");
  }
  // The client deadline must be longer than the wait asked of the server.
  return new Promise((resolve, reject) => {
    client.waitComplete(request, new Metadata(), deadlineIn(timeoutMs + WAIT_DEADLINE_MARGIN_MS), (err, response) => {
      if (err) reject(err);
      else resolve(response);
    });
  });
}

function setMode(mode: TaskMode): Promise<CommandResponse> {
  const cmd = LinuxCNCCommand.create();
  cmd.mode = { mode };
  return sendCommand(cmd);
}

/** Turn teleop on (axis jogs) or off (joint jogs, homing). */
function setTeleop(enable: boolean): Promise<CommandResponse> {
  const cmd = LinuxCNCCommand.create();
  cmd.teleop = { enable };
  return sendCommand(cmd);
}

/** Start a continuous axis jog. velocity > 0 for positive, < 0 for negative. */
function jogContinuous(axis: number, velocity: number): Promise<CommandResponse> {
  const cmd = LinuxCNCCommand.create();
  cmd.jog = {
    type: JogType.JOG_CONTINUOUS,
    isJoint: false, // Axis jog: needs teleop on
    index: axis, // 0=X, 1=Y, 2=Z, etc.
    velocity,
    increment: 0,
  };
  return sendCommand(cmd);
}

/** Jog an axis by a fixed distance. */
function jogIncrement(axis: number, velocity: number, distance: number): Promise<CommandResponse> {
  const cmd = LinuxCNCCommand.create();
  cmd.jog = {
    type: JogType.JOG_INCREMENT,
    isJoint: false,
    index: axis,
    velocity,
    increment: distance,
  };
  return sendCommand(cmd);
}

/** Stop jogging an axis. Uses its own short deadline. */
function jogStop(axis: number): Promise<CommandResponse> {
  const cmd = LinuxCNCCommand.create();
  cmd.jog = {
    type: JogType.JOG_STOP,
    isJoint: false,
    index: axis,
    velocity: 0,
    increment: 0,
  };
  return sendCommand(cmd, JOG_STOP_TIMEOUT_MS);
}

function axisPosition(status: LinuxCNCStatus, axis: number): number {
  const position = status.position?.actualPosition;
  if (!position) {
    throw new Error("The status has no position");
  }
  return [
    position.x, position.y, position.z,
    position.a, position.b, position.c,
    position.u, position.v, position.w,
  ][axis];
}

/** The newest messages the server has read from LinuxCNC, if it reads them. */
function recentOperatorMessages(status: LinuxCNCStatus): string {
  if (status.errors.length === 0) {
    return "Look at the operator messages in the LinuxCNC GUI for the reason.";
  }
  return "Recent LinuxCNC messages: " + status.errors.slice(-3).map((error) => error.message).join("; ");
}

/** Wait for a mode or teleop command to finish, then check the status shows it. */
async function changeAndConfirm(
  sent: CommandResponse,
  description: string,
  isConfirmed: (status: LinuxCNCStatus) => boolean
): Promise<void> {
  if (sent.status !== RcsStatus.RCS_DONE) {
    throw new Error(`${description} was refused: ${sent.errorMessage}`);
  }

  const finished = await waitComplete(sent, STATE_CHANGE_TIMEOUT_MS);
  if (finished.status === RcsStatus.RCS_EXEC) {
    throw new Error(`${description} had not finished after ${STATE_CHANGE_TIMEOUT_MS / 1000} s`);
  }
  if (finished.status !== RcsStatus.RCS_DONE) {
    throw new Error(`${description} failed: ${finished.errorMessage}`);
  }

  // Finished is not the same as in effect: check the status, with a deadline.
  const deadline = performance.now() + STATE_CHANGE_TIMEOUT_MS;
  while (!isConfirmed(await getStatus())) {
    if (performance.now() >= deadline) {
      throw new Error(`${description} did not show in the status within ${STATE_CHANGE_TIMEOUT_MS / 1000} s`);
    }
    await pause(POLL_INTERVAL_MS);
  }
}

/** Throw unless the machine is on. It is never turned on from here. */
function requireMachineOn(status: LinuxCNCStatus): void {
  const taskState = status.task?.taskState;
  if (taskState !== TaskState.STATE_ON) {
    throw new Error(
      `The machine is not on (state ${taskState === undefined ? "unknown" : taskStateToJSON(taskState)}). ` +
        "Take it out of E-stop and turn it on at the machine, then run this again."
    );
  }
}

/**
 * True while a program, an MDI command or a jog is under way.
 *
 * The interpreter state alone does not tell. On the LinuxCNC 2.9 simulator
 * it read INTERP_IDLE for the whole of some MDI moves, while
 * trajectory.inpos was false in every reading taken during a move. A jog
 * leaves inpos true, so velocity is looked at as well.
 */
function machineIsBusy(status: LinuxCNCStatus): boolean {
  return (
    status.task?.interpState !== InterpState.INTERP_IDLE ||
    status.trajectory?.inpos !== true ||
    Math.abs(status.trajectory.currentVel) >= STOPPED_VELOCITY
  );
}

/**
 * Fetch a fresh status and check that the machine is on, homed and idle.
 *
 * Called before the mode is changed and again right before every jog is
 * started: the machine can be put in E-stop, turned off or given a program
 * at any moment, so an earlier answer is not good enough. Only the start of
 * a jog depends on this check; a jog stop is always sent.
 */
async function readyStatusForJog(): Promise<LinuxCNCStatus> {
  const status = await getStatus();
  const task = status.task;
  const trajectory = status.trajectory;
  if (!task || !trajectory) {
    throw new Error("The status has no task or trajectory section");
  }

  // Never take the machine out of E-stop or power it on from here.
  requireMachineOn(status);

  // A 1.0 server lists 16 joint entries, of which only the first
  // trajectory.joints are real. Newer servers list only those.
  // An axis jog needs teleop, and teleop needs every joint homed.
  const unhomedJoints = status.joints
    .slice(0, trajectory.joints)
    .filter((joint) => !joint.homed)
    .map((joint) => joint.jointNumber);
  if (unhomedJoints.length > 0) {
    throw new Error(
      `Joints ${unhomedJoints.join(", ")} are not homed. Home the machine first; this example does not home it.`
    );
  }

  for (const axis of [INCREMENT_AXIS, CONTINUOUS_AXIS]) {
    if ((trajectory.axisMask & (1 << axis)) === 0) {
      throw new Error(`This machine has no ${AXIS_LETTERS[axis]} axis.`);
    }
  }

  // Checked whatever the mode is: never jog, or change mode, under a
  // running program, MDI command or jog.
  if (machineIsBusy(status)) {
    throw new Error(
      "The machine is busy with a program, an MDI command or a jog " +
        `(interpreter ${interpStateToJSON(task.interpState)}, in position: ${trajectory.inpos}, ` +
        `velocity ${trajectory.currentVel}). The jog was not started; wait for it to finish and run this again.`
    );
  }

  return status;
}

/** Check the machine is on, homed and idle, then set manual mode and teleop. */
async function prepareForAxisJog(): Promise<void> {
  let status = await readyStatusForJog();

  if (status.task?.taskMode !== TaskMode.MODE_MANUAL) {
    console.log("Setting manual mode...");
    await changeAndConfirm(
      await setMode(TaskMode.MODE_MANUAL),
      "Manual mode",
      (newStatus) => newStatus.task?.taskMode === TaskMode.MODE_MANUAL
    );
    status = await getStatus();
  }

  if (status.trajectory?.motionMode !== TrajMode.TRAJ_MODE_TELEOP) {
    console.log("Turning teleop on...");
    await changeAndConfirm(
      await setTeleop(true),
      "Teleop",
      (newStatus) => newStatus.trajectory?.motionMode === TrajMode.TRAJ_MODE_TELEOP
    );
  }
}

/**
 * Send the jog stop, insist that it was dispatched, and return its answer.
 *
 * The answer's linuxcncSerial and connectionId are what the stop confirmation
 * needs to tell a reading made after LinuxCNC took the stop.
 */
async function stopJog(axis: number): Promise<CommandResponse> {
  const axisLetter = AXIS_LETTERS[axis];
  let sent: CommandResponse;
  try {
    sent = await jogStop(axis);
  } catch (err) {
    throw new Error(
      `The jog stop for ${axisLetter} did not get through (${err}). The axis may still be moving: use the E-stop.`
    );
  }
  if (sent.status !== RcsStatus.RCS_DONE) {
    throw new Error(
      `The jog stop for ${axisLetter} was refused: ${sent.errorMessage}. The axis may still be moving: use the E-stop.`
    );
  }
  return sent;
}

/**
 * Wait until the axis has moved and stopped again; return its position.
 *
 * A jog that LinuxCNC refuses still answers RCS_DONE, so the only proof of a
 * jog is the status. trajectory.inpos stays true during a jog; velocity is
 * what shows motion.
 *
 * The machine state is checked on every poll. After an E-stop the axis stops
 * at once, but the velocity in the status keeps its last value until the
 * machine is turned on again, so velocity alone would never show the stop.
 */
async function waitForMotionToEnd(axis: number, startPosition: number): Promise<number> {
  const axisLetter = AXIS_LETTERS[axis];
  const startedWaiting = performance.now();
  for (;;) {
    const status = await getStatus();
    requireMachineOn(status);
    const position = axisPosition(status, axis);
    const hasMoved = Math.abs(position - startPosition) > MOVED_THRESHOLD;
    const isStopped = Math.abs(status.trajectory?.currentVel ?? 0) < STOPPED_VELOCITY;
    if (hasMoved && isStopped) {
      return position;
    }

    const waitedMs = performance.now() - startedWaiting;
    if (!hasMoved && waitedMs >= MOTION_START_TIMEOUT_MS) {
      throw new Error(
        `${axisLetter} did not move, so LinuxCNC refused the jog. ${recentOperatorMessages(status)}`
      );
    }
    if (waitedMs >= MOTION_TIMEOUT_MS) {
      throw new Error(`${axisLetter} was still moving after ${MOTION_TIMEOUT_MS / 1000} s`);
    }
    await pause(POLL_INTERVAL_MS);
  }
}

function describeError(err: unknown): string {
  if (err instanceof InterruptedError) {
    return "interrupted";
  }
  return err instanceof Error ? err.message : String(err);
}

/**
 * True if this status was read after LinuxCNC took the jog stop.
 *
 * That needs the stop's linuxcncSerial and connectionId, a status with the
 * same connectionId, and the task's echo serial at or past the stop's serial.
 * Serials are int32 and wrap, so the difference is taken as int32. A task
 * that has not taken the stop (frozen, say) keeps showing its old idle
 * reading, which must not count as the axis stopped.
 */
function statusIsAfterStop(status: LinuxCNCStatus, stopResponse: CommandResponse): boolean {
  if (stopResponse.linuxcncSerial === undefined || stopResponse.connectionId === "") {
    return false;
  }
  if (status.connectionId !== stopResponse.connectionId || status.task === undefined) {
    return false;
  }
  // (int32)(echo - serial) >= 0
  return ((status.task.echoSerialNumber - stopResponse.linuxcncSerial) | 0) >= 0;
}

/**
 * After a dispatched jog stop, check on fresh status that motion has ended.
 *
 * RCS_DONE on the stop means dispatched, not finished, so this reads the
 * status for at most STOP_CONFIRM_TIMEOUT_MS (plus one GetStatus deadline).
 * The axis counts as stopped once STOP_CONFIRM_READINGS readings in a row,
 * each made after LinuxCNC took the stop (statusIsAfterStop), show the
 * machine on and velocity below STOPPED_VELOCITY. If the stop's answer has no
 * linuxcncSerial or connectionId (an older server, for one), no reading can
 * show that, and only the next rule can confirm. The axis also counts as
 * stopped as soon as the machine is explicitly in E-stop, E-stop reset or
 * off: an E-stop stops the axis, but the velocity in the status keeps its
 * last value. An unspecified task state, a status without the task or
 * trajectory, a reading from another connectionId or one whose echo serial
 * has not reached the stop's counts as not confirmed, like a failed status
 * read, and is retried until the time is up.
 *
 * It sleeps with a plain timer, not pause(): after Ctrl+C pause() would throw
 * at once and the check would never run. The wait is bounded instead.
 */
async function axisIsConfirmedStopped(stopResponse: CommandResponse): Promise<boolean> {
  const deadline = performance.now() + STOP_CONFIRM_TIMEOUT_MS;
  let stillReadings = 0;
  for (;;) {
    let status: LinuxCNCStatus | undefined;
    try {
      status = await getStatus();
    } catch {
      status = undefined;
      stillReadings = 0;
    }
    if (status !== undefined) {
      const taskState = status.task?.taskState ?? TaskState.TASK_STATE_UNSPECIFIED;
      if (MACHINE_NOT_ON_STATES.includes(taskState)) {
        return true;
      }
      if (
        taskState === TaskState.STATE_ON &&
        status.trajectory !== undefined &&
        Math.abs(status.trajectory.currentVel) < STOPPED_VELOCITY &&
        statusIsAfterStop(status, stopResponse)
      ) {
        stillReadings += 1;
        if (stillReadings >= STOP_CONFIRM_READINGS) {
          return true;
        }
      } else {
        // Moving, or a reading that shows nothing: an unspecified or unknown
        // task state, no trajectory, or a reading not known to be from after
        // LinuxCNC took the stop. Not confirmed.
        stillReadings = 0;
      }
    }
    if (performance.now() >= deadline) {
      return false;
    }
    await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL_MS));
  }
}

/**
 * Called after a jog stop was dispatched on a failure or an interrupt.
 *
 * Returns if fresh status shows the axis stopped: the caller then rethrows
 * the earlier error, with its usual exit code. Otherwise the outcome is
 * unknown, and a StopNotConfirmedError is thrown instead (exit 1), with the
 * earlier error kept as context.
 */
async function throwUnlessStopConfirmed(
  axis: number,
  stopResponse: CommandResponse,
  earlierError: unknown
): Promise<void> {
  if (await axisIsConfirmedStopped(stopResponse)) {
    return;
  }
  const axisLetter = AXIS_LETTERS[axis];
  throw new StopNotConfirmedError(
    `The jog stop for ${axisLetter} was sent, but no fresh status showed ${axisLetter} stopped ` +
      `within ${STOP_CONFIRM_TIMEOUT_MS / 1000} s, so the outcome is unknown. The axis may still be ` +
      `moving: use the E-stop. Earlier error: ${describeError(earlierError)}`
  );
}

/** Jog one axis by a fixed distance and wait until it has arrived. */
async function demoIncrementalJog(): Promise<void> {
  const axisLetter = AXIS_LETTERS[INCREMENT_AXIS];
  console.log("\n--- Incremental Jog Demo ---");
  console.log(`Jogging ${axisLetter} by +${INCREMENT_DISTANCE} at ${JOG_VELOCITY} units/s...`);

  // The check is repeated here, on a fresh status, right before the start.
  const startPosition = axisPosition(await readyStatusForJog(), INCREMENT_AXIS);
  await pause(0); // Do not start a jog after an interrupt
  keepRunningWhenOutputIsLost();
  let endPosition: number;
  try {
    // Nothing is printed between here and the stop.
    const sent = await jogIncrement(INCREMENT_AXIS, JOG_VELOCITY, INCREMENT_DISTANCE);
    if (sent.status !== RcsStatus.RCS_DONE) {
      throw new Error(`Incremental jog was refused: ${sent.errorMessage}`);
    }
    endPosition = await waitForMotionToEnd(INCREMENT_AXIS, startPosition);
  } catch (err) {
    // Interrupted or failed part way (including a start whose answer never
    // came): do not leave the axis moving. When the wait succeeds no stop is
    // needed: the status showed the axis moved and is standing still.
    const stopResponse = await stopJog(INCREMENT_AXIS);
    // Dispatched is not stopped: confirm it on fresh status.
    await throwUnlessStopConfirmed(INCREMENT_AXIS, stopResponse, err);
    throw err;
  }

  console.log(`${axisLetter} moved from ${startPosition.toFixed(4)} to ${endPosition.toFixed(4)}`);
}

/** Jog one axis continuously for a moment, then stop it. */
async function demoContinuousJog(): Promise<void> {
  const axisLetter = AXIS_LETTERS[CONTINUOUS_AXIS];
  console.log("\n--- Continuous Jog Demo ---");
  console.log(`Jogging ${axisLetter} at +${JOG_VELOCITY} units/s for ${CONTINUOUS_JOG_SECONDS} seconds...`);

  // The check is repeated here, on a fresh status, right before the start.
  const startPosition = axisPosition(await readyStatusForJog(), CONTINUOUS_AXIS);
  await pause(0); // Do not start a jog after an interrupt
  keepRunningWhenOutputIsLost();
  try {
    // From here on a stop is always sent: after the sleep, on Ctrl+C and on
    // any error, including a start whose answer never came. Nothing is
    // printed until the stop has been sent.
    const sent = await jogContinuous(CONTINUOUS_AXIS, JOG_VELOCITY);
    if (sent.status !== RcsStatus.RCS_DONE) {
      throw new Error(`Continuous jog was refused: ${sent.errorMessage}`);
    }
    await pause(CONTINUOUS_JOG_SECONDS * 1000);
  } catch (err) {
    const stopResponse = await stopJog(CONTINUOUS_AXIS);
    // Dispatched is not stopped: confirm it on fresh status.
    await throwUnlessStopConfirmed(CONTINUOUS_AXIS, stopResponse, err);
    throw err;
  }
  const stopResponse = await stopJog(CONTINUOUS_AXIS);
  console.log("Jog stop sent.");

  let endPosition: number;
  try {
    endPosition = await waitForMotionToEnd(CONTINUOUS_AXIS, startPosition);
  } catch (err) {
    // The stop was dispatched but the wait did not see the axis stop (a
    // failed status read, Ctrl+C, still moving): check once more.
    await throwUnlessStopConfirmed(CONTINUOUS_AXIS, stopResponse, err);
    throw err;
  }
  console.log(`${axisLetter} moved from ${startPosition.toFixed(4)} to ${endPosition.toFixed(4)}`);
}

async function main(): Promise<void> {
  // Installed before anything moves.
  installInterruptHandlers();

  // No process.exit() in here: it would skip the cleanup in the finally blocks.
  try {
    // Show initial status
    const status = await getStatus();
    const position = status.position?.actualPosition;
    if (!position) {
      throw new Error("No position data available");
    }
    console.log(`Current position: X=${position.x.toFixed(4)} Y=${position.y.toFixed(4)} Z=${position.z.toFixed(4)}`);

    if (opts.skipDemo) {
      console.log("Skipping demo movements (--skip-demo)");
      return;
    }

    await prepareForAxisJog();
    await demoIncrementalJog();
    await demoContinuousJog();

    console.log("\nJog demo complete!");
  } catch (err) {
    console.error(err instanceof Error ? `Error: ${err.message}` : `Error: ${err}`);
    process.exitCode = err instanceof InterruptedError ? 130 : 1;
  } finally {
    client.close();
  }
}

main();
