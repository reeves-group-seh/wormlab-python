# std
import enum
import logging
import random
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import Enum

# local
from shooter.types import MoveSpeed, XDirection, YDirection

# relative
from .._base import (
    ArduinoEvent,
    CommandFailed,
    ConnectionState,
    FailReason,
    FireEnded,
    LaserState,
    MotorState,
    MoveEnded,
    StageLimit,
)
from ._clock import DeviceClock
from ._protocol import (
    U32_RANGE,
    VERSION,
    Ack,
    DeviceError,
    DeviceMessage,
    Fire,
    FireEnd,
    Hello,
    HostMessage,
    Info,
    Jog,
    Move,
    MoveEnd,
    Nak,
    NakReason,
    Ping,
    Pong,
    Ready,
    Snapshot,
    StatusQuery,
    Stop,
    StopTarget,
    Telemetry,
)

_log = logging.getLogger(__name__)

_OPEN_SECONDS: float = 5.0
"""
How long opening the port may take. Some ports that are not an arduino, such as
Bluetooth ones, block for a long time.
"""

_BOOT_SECONDS: float = 2.0
"""
How long to wait for a board that was reset by opening the port to announce
itself. Nothing is sent meanwhile, since its bootloader may be listening.
"""

_HANDSHAKE_RETRY_SECONDS: float = 0.5
"""
How long to wait for a reply during the handshake before asking again.
"""

_HANDSHAKE_ATTEMPTS: int = 5
"""
How often to ask during each step of the handshake before giving up.
"""

_MAX_BOARD_RESETS: int = 2
"""
How often to reset a board that is still in an earlier session before giving up.
"""

_REPLY_SECONDS: float = 0.25
"""
How long to wait for the reply to a command before sending it again.
"""

_PING_SECONDS: float = 0.1
"""
Time between pings. The device stops the motor when it hears nothing for 500 ms.
"""

_LINK_SECONDS: float = 2.0
"""
How long the device may be silent before the connection counts as lost. It
reports its state at least once per second on its own.
"""

_FAIL_REASONS: dict[NakReason, FailReason] = {
    NakReason.BUSY: FailReason.BUSY,
    NakReason.RANGE: FailReason.RANGE,
    NakReason.ARG: FailReason.ARG,
    NakReason.SEQ: FailReason.STATE,
    NakReason.LIMIT: FailReason.LIMIT,
}
"""
Refusals that are final. `STATE` and `DUP` are missing as they need handling of
their own.
"""


class _Phase(Enum):
    """
    Progress of the connection.
    """

    OPENING = enum.auto()
    """
    Waiting for the port to open, or for a board reset to finish.
    """

    BOOTING = enum.auto()
    """
    Waiting for the board to announce itself.
    """

    PROBING = enum.auto()
    """
    Asking for a sign of life, in case opening the port did not reset the board.
    """

    GREETING = enum.auto()
    """
    Waiting for the reply to a `Hello`.
    """

    SYNCING = enum.auto()
    """
    The session is established, but device times cannot be converted yet.
    """

    READY = enum.auto()
    """
    Commands are accepted.
    """

    FAILED = enum.auto()
    """
    The connection is dead. A session does not leave this phase.
    """


@dataclass(eq=False, kw_only=True)
class _Command:
    """
    An action that has not been reported as ended yet.
    """

    cmd_id: int
    """
    Id handed to the caller. The id on the wire is only chosen when the command
    is sent, since a stop may overtake it and wire ids have to increase.
    """

    target: StopTarget
    """
    The subsystem it uses, either `MOTOR` or `LASER`.
    """

    running_state: MotorState | LaserState
    """
    State of that subsystem while the command executes.
    """

    message: Callable[[int], HostMessage]
    """
    Creates the message to send, given the wire id.
    """

    accepted: bool = False
    """
    Whether the device has processed the command. Its subsystem being idle then
    means that the command is over.
    """

    stopping: bool = False
    """
    Whether a stop has been issued for it.
    """


@dataclass(kw_only=True)
class _InFlight:
    """
    The one frame that is waiting for its `Ack` or `Nak`.
    """

    wire_id: int
    item: _Command | StopTarget
    frame: bytes
    deadline: float
    retried: bool = False


class Session:
    """
    The host's side of the protocol, for one opening of the port.

    This is a pure state machine: received messages and the current time go in,
    frames to write and events to deliver come out. All times are seconds of
    `time.monotonic()`.

    Only one command is ever unacknowledged. The device rejects an id lower than
    the last one it saw, so a lost command could not be sent again once a later
    one had arrived. The exception is a stop, which does not wait for the
    command ahead of it. That command is then not sent again.
    """

    connection: ConnectionState
    """
    State of the connection, never `UNKNOWN` or `DISCONNECTED`.
    """

    motor_state: MotorState
    laser_state: LaserState
    position: tuple[int, int] | None
    limits: StageLimit | None

    recoverable: bool
    """
    Whether connecting again could help after a failure.
    """

    _cmd_ids: Iterator[int]
    _phase: _Phase
    _deadline: float
    _attempts: int
    _board_resets: int

    _output: list[bytes]
    _reset_requested: bool
    _events: list[ArduinoEvent]

    _session_id: int
    _boot_id: int
    _last_seq: int
    _last_received: float

    _clock: DeviceClock
    _token: int
    _last_ping: float
    _pings: dict[int, float]
    """
    Times at which the unanswered pings were sent, by token.
    """

    _queue: deque[_Command | StopTarget]
    """
    Commands and stops that were not sent yet.
    """

    _in_flight: _InFlight | None

    _sent: dict[int, _Command]
    """
    Sent commands whose outcome is not known yet, by wire id and in that order.
    """

    _last_wire_id: int

    def __init__(self, now: float, cmd_ids: Iterator[int]) -> None:
        """
        :param now:
            The current time.

        :param cmd_ids:
            Source of the ids handed to callers.
        """
        self._cmd_ids = cmd_ids
        self.recoverable = True
        self._board_resets = 0
        self._output = []
        self._reset_requested = False
        self._events = []
        self._token = 0
        self._attempts = 0
        self._clear()
        self._enter(_Phase.OPENING, now + _OPEN_SECONDS)

    #
    # output
    #

    def take_output(self) -> list[bytes]:
        """
        The frames to write to the port, in order.
        """
        output, self._output = self._output, []
        return output

    def take_reset_request(self) -> bool:
        """
        Whether the board has to be reset. Call `port_opened` once that is done.
        """
        requested, self._reset_requested = self._reset_requested, False
        return requested

    def take_events(self) -> list[ArduinoEvent]:
        """
        The outcomes that became known since the last call.
        """
        events, self._events = self._events, []
        return events

    #
    # connection
    #

    def port_opened(self, now: float) -> None:
        """
        The port was opened, or the board was reset as requested.
        """
        if self._phase is _Phase.OPENING:
            # terminates whatever partial frame the device might be holding
            self._output.append(b"\x00")
            self._enter(_Phase.BOOTING, now + _BOOT_SECONDS)

    def fail(self, why: str, *, recoverable: bool = True) -> None:
        """
        Give up on the connection.
        """
        if self._phase is _Phase.FAILED:
            return
        _log.error("arduino connection failed: %s", why)
        self.recoverable = recoverable
        self._output.clear()
        self._reset_requested = False
        self._abandon_commands()
        self._clear()
        self._enter(_Phase.FAILED, 0.0)

    def shutdown(self) -> None:
        """
        End the session on purpose, leaving the motor and laser switched off.
        """
        if self._phase is _Phase.READY:
            self._last_wire_id += 1
            stop = Stop(cmd_id=self._last_wire_id, target=StopTarget.ALL)
            self._output.append(stop.frame())
        self._abandon_commands()
        self._clear()
        self._enter(_Phase.FAILED, 0.0)

    def tick(self, now: float) -> None:
        """
        Advance everything that depends on time. Call this regularly, after
        passing every received message to `receive`.

        This is what keeps a movement alive, so it must be driven by the same
        loop that handles the operator's input.
        """
        match self._phase:
            case _Phase.OPENING:
                if now >= self._deadline:
                    self.fail("the port took too long to open")
            case _Phase.BOOTING:
                if now >= self._deadline:
                    self._attempts = 0
                    self._probe(now)
            case _Phase.PROBING:
                if now >= self._deadline:
                    self._probe(now)
            case _Phase.GREETING:
                if now >= self._deadline:
                    self._greet(now)
            case _Phase.SYNCING | _Phase.READY:
                if now - self._last_received > _LINK_SECONDS:
                    self.fail("the arduino stopped responding")
                    return
                self._ping(now)
                self._check_reply_deadline(now)
                self._send_next(now)
            case _Phase.FAILED:
                pass

    def receive(self, message: DeviceMessage, now: float) -> None:
        """
        Handle a message.

        :param message:
            The message.

        :param now:
            The time at which it arrived.
        """
        match self._phase:
            case _Phase.OPENING | _Phase.FAILED:
                pass
            case _Phase.BOOTING | _Phase.PROBING:
                # an `Info` means that the board was not reset. anything else
                # may be left over from before a reset
                if isinstance(message, Info) or (
                    isinstance(message, Ready) and message.session_id == 0
                ):
                    self._attempts = 0
                    self._greet(now)
            case _Phase.GREETING:
                self._receive_greeting(message, now)
            case _Phase.SYNCING | _Phase.READY:
                self._receive_in_session(message, now)

    #
    # commands
    #

    def motor_busy(self) -> bool:
        """
        Whether a movement is waiting, executing, or of unknown outcome.
        """
        return self.motor_state is not MotorState.IDLE or any(
            c.target is StopTarget.MOTOR for c in self._outstanding()
        )

    def laser_busy(self) -> bool:
        """
        Whether a fire is waiting, executing, or of unknown outcome.
        """
        return self.laser_state is not LaserState.IDLE or any(
            c.target is StopTarget.LASER for c in self._outstanding()
        )

    def move(
        self,
        xdir: XDirection,
        ydir: YDirection,
        steps: int,
        speed: MoveSpeed,
        now: float,
    ) -> int:
        """
        Issue a bounded move. See `ArduinoBackend.move`.
        """
        return self._issue_movement(
            MotorState.MOVING,
            lambda wire_id: Move(
                cmd_id=wire_id,
                steps=steps,
                interval_us=speed.interval_us,
                xdir=xdir,
                ydir=ydir,
            ),
            now,
        )

    def jog(
        self, xdir: XDirection, ydir: YDirection, speed: MoveSpeed, now: float
    ) -> int:
        """
        Issue a jog. See `ArduinoBackend.jog`.
        """
        return self._issue_movement(
            MotorState.JOGGING,
            lambda wire_id: Jog(
                cmd_id=wire_id,
                interval_us=speed.interval_us,
                xdir=xdir,
                ydir=ydir,
            ),
            now,
        )

    def fire(self, duration: int, now: float) -> int:
        """
        Issue a fire, which is refused if the laser is busy. See
        `ArduinoBackend.fire`.
        """
        cmd_id = next(self._cmd_ids)
        if self._phase is not _Phase.READY:
            self._fail_command(cmd_id, FailReason.STATE)
        elif self.laser_busy():
            self._fail_command(cmd_id, FailReason.BUSY)
        else:
            self._queue.append(
                _Command(
                    cmd_id=cmd_id,
                    target=StopTarget.LASER,
                    running_state=LaserState.FIRING,
                    message=lambda wire_id: Fire(cmd_id=wire_id, duration_ms=duration),
                )
            )
            self._send_next(now)
        return cmd_id

    def stop(self, target: StopTarget, now: float) -> None:
        """
        Stop the target right away, and withdraw its unsent commands. A no-op
        for a subsystem that is idle or already being stopped.
        """
        if self._phase is not _Phase.READY:
            return
        targets = (
            (StopTarget.MOTOR, StopTarget.LASER)
            if target is StopTarget.ALL
            else (target,)
        )

        # withdraw what was not sent
        for item in list(self._queue):
            if isinstance(item, _Command) and item.target in targets:
                self._queue.remove(item)
                self._fail_command(item.cmd_id, FailReason.CANCELLED)

        # find out what is left to stop
        to_stop = [t for t in targets if self._needs_stop(t)]
        if not to_stop:
            return
        for command in self._sent.values():
            if command.target in to_stop:
                command.stopping = True

        # go ahead of everything, including a command that still waits for its
        # reply. that one can no longer be sent again, see `_settle_before`
        self._queue.appendleft(StopTarget.ALL if len(to_stop) > 1 else to_stop[0])
        if self._in_flight and isinstance(self._in_flight.item, _Command):
            self._in_flight = None
        self._send_next(now)

    def _issue_movement(
        self,
        running_state: MotorState,
        message: Callable[[int], HostMessage],
        now: float,
    ) -> int:
        cmd_id = next(self._cmd_ids)
        if self._phase is not _Phase.READY:
            self._fail_command(cmd_id, FailReason.STATE)
        elif any(c.running_state is MotorState.MOVING for c in self._outstanding()):
            self._fail_command(cmd_id, FailReason.BUSY)
        else:
            # a jog gives way to any new movement
            self.stop(StopTarget.MOTOR, now)
            self._queue.append(
                _Command(
                    cmd_id=cmd_id,
                    target=StopTarget.MOTOR,
                    running_state=running_state,
                    message=message,
                )
            )
            self._send_next(now)
        return cmd_id

    def _outstanding(self) -> list[_Command]:
        """
        Every command that has not been reported as ended.
        """
        queued = [item for item in self._queue if isinstance(item, _Command)]
        return [*self._sent.values(), *queued]

    def _needs_stop(self, target: StopTarget) -> bool:
        """
        Whether the device may be executing something on `target` that no stop
        was issued for.
        """
        commands = [c for c in self._sent.values() if c.target is target]
        if commands:
            return not all(c.stopping for c in commands)

        # still running although its command was given up on
        if target is StopTarget.MOTOR:
            return self.motor_state is not MotorState.IDLE
        return self.laser_state is not LaserState.IDLE

    def _fail_command(self, cmd_id: int, reason: FailReason) -> None:
        self._events.append(CommandFailed(cmd_id=cmd_id, reason=reason))

    #
    # handshake
    #

    def _enter(self, phase: _Phase, deadline: float) -> None:
        self._phase = phase
        self._deadline = deadline
        match phase:
            case _Phase.READY:
                self.connection = ConnectionState.CONNECTED
            case _Phase.FAILED:
                self.connection = ConnectionState.FAILED
            case _:
                self.connection = ConnectionState.CONNECTING

    def _clear(self) -> None:
        """
        Forget everything that is tied to a session on the device.
        """
        self.motor_state = MotorState.IDLE
        self.laser_state = LaserState.IDLE
        self.position = None
        self.limits = None
        self._session_id = 0
        self._boot_id = 0
        self._last_seq = 0
        self._last_received = 0.0
        self._clock = DeviceClock()
        self._last_ping = float("-inf")
        self._pings = {}
        self._queue = deque()
        self._in_flight = None
        self._sent = {}
        self._last_wire_id = 0

    def _abandon_commands(self) -> None:
        """
        Report every outstanding command as failed.
        """
        for command in self._sent.values():
            self._fail_command(command.cmd_id, FailReason.LOST)
        for item in self._queue:
            if isinstance(item, _Command):
                self._fail_command(item.cmd_id, FailReason.CANCELLED)

    def _probe(self, now: float) -> None:
        """
        Ask for a sign of life.
        """
        if self._attempts >= _HANDSHAKE_ATTEMPTS:
            self.fail("no arduino with the v2 firmware answered")
            return
        self._attempts += 1
        self._output.append(StatusQuery(token=self._next_token()).frame())
        self._enter(_Phase.PROBING, now + _HANDSHAKE_RETRY_SECONDS)

    def _greet(self, now: float) -> None:
        """
        Ask for a new session.
        """
        if self._attempts >= _HANDSHAKE_ATTEMPTS:
            self.fail("the arduino did not answer the handshake")
            return
        self._attempts += 1

        # an attempt that was received but whose reply was lost must match too
        if self._session_id == 0:
            self._session_id = random.randrange(1, U32_RANGE)
        self._output.append(Hello(session_id=self._session_id).frame())
        self._enter(_Phase.GREETING, now + _HANDSHAKE_RETRY_SECONDS)

    def _receive_greeting(self, message: DeviceMessage, now: float) -> None:
        match message:
            case Ready(version=version) if version != VERSION:
                self._fail_version(version)
            case Ready(session_id=session_id) if session_id == self._session_id:
                self._boot_id = message.boot_id
                self._last_seq = message.seq
                self._last_received = now
                self._apply_snapshot(message.snapshot)
                self._enter(_Phase.SYNCING, 0.0)
                self._ping(now)
            case Nak(cmd_id=0, reason=NakReason.STATE):
                # the board is still in a session that is not ours to continue
                if self._board_resets >= _MAX_BOARD_RESETS:
                    self.fail("the arduino could not be reset")
                    return
                self._board_resets += 1
                self._session_id = 0
                self._output.clear()
                self._reset_requested = True
                self._enter(_Phase.OPENING, now + _OPEN_SECONDS)
            case Nak(cmd_id=0, reason=NakReason.ARG):
                self._fail_version(None)

    def _fail_version(self, version: int | None) -> None:
        self.fail(
            f"the arduino's protocol version is {version or 'different'}, "
            f"but {VERSION} is needed",
            recoverable=False,
        )

    def _restart(self, why: str, now: float) -> None:
        """
        Start over with a board that lost its session.
        """
        _log.warning("restarting the arduino session: %s", why)
        self._output.clear()
        self._abandon_commands()
        self._clear()
        self._attempts = 0
        self._greet(now)

    #
    # in session
    #

    def _receive_in_session(self, message: DeviceMessage, now: float) -> None:
        # a board that was reset announces itself, counts up from 1 again, and
        # refuses commands. any one of these may be the first to get through
        advance = (message.seq - self._last_seq) % U32_RANGE
        if (
            isinstance(message, Ready)
            or advance == 0
            or advance > U32_RANGE // 2
            or (
                isinstance(message, Nak)
                and message.cmd_id != 0
                and message.reason is NakReason.STATE
            )
        ):
            self._restart("the arduino was reset", now)
            return
        if advance > 1:
            _log.warning("lost %d frame(s) from the arduino", advance - 1)
        self._last_seq = message.seq
        self._last_received = now

        match message:
            case Pong():
                sent = self._pings.pop(message.token, None)
                if sent is not None:
                    self._clock.add_sample(sent=sent, received=now, ts=message.ts)
                    if self._phase is _Phase.SYNCING:
                        self._board_resets = 0
                        self._enter(_Phase.READY, 0.0)
            case Info() | Telemetry():
                self._apply_snapshot(message.snapshot)
            case Ack():
                self._receive_ack(message)
            case Nak():
                self._receive_nak(message)
            case MoveEnd():
                self._receive_move_end(message)
            case FireEnd():
                self._receive_fire_end(message)
            case DeviceError():
                _log.warning(
                    "the arduino reported a frame error: %s (%d)",
                    message.reason.name,
                    message.detail,
                )

        # whatever was waiting for this message
        self._send_next(now)

    def _apply_snapshot(self, snapshot: Snapshot) -> None:
        self.motor_state = snapshot.motor
        self.laser_state = snapshot.laser
        self.position = snapshot.position
        self.limits = snapshot.limits

        # the report of an ended action always precedes a snapshot that shows
        # its subsystem as idle, so it must have been lost
        idle: set[StopTarget] = set()
        if snapshot.motor is MotorState.IDLE:
            idle.add(StopTarget.MOTOR)
        if snapshot.laser is LaserState.IDLE:
            idle.add(StopTarget.LASER)
        for wire_id, command in list(self._sent.items()):
            if command.accepted and command.target in idle:
                self._lose(wire_id)

    def _receive_ack(self, message: Ack) -> None:
        self._settle_before(message.cmd_id)
        self._clear_in_flight(message.cmd_id)
        command = self._sent.get(message.cmd_id)
        if command is None:
            return

        # a subsystem only starts something once the report of what it did
        # before is out, so any that is still missing was lost
        for wire_id, other in list(self._sent.items()):
            if wire_id < message.cmd_id and other.target is command.target:
                self._lose(wire_id)

        command.accepted = True
        if isinstance(command.running_state, MotorState):
            self.motor_state = command.running_state
        else:
            self.laser_state = command.running_state

    def _receive_nak(self, message: Nak) -> None:
        # the late reply to a repeated `Hello`
        if message.cmd_id == 0:
            return

        self._settle_before(message.cmd_id)
        self._clear_in_flight(message.cmd_id)
        command = self._sent.get(message.cmd_id)

        # the first copy arrived but its reply did not, so there is no telling
        # whether it was accepted
        if message.reason is NakReason.DUP:
            if command is not None:
                self._mark_uncertain(command)
            return

        if command is None:
            _log.warning("the arduino refused a stop: %s", message.reason.name)
            return
        del self._sent[message.cmd_id]
        self._fail_command(command.cmd_id, _FAIL_REASONS[message.reason])

    def _receive_move_end(self, message: MoveEnd) -> None:
        self.motor_state = MotorState.IDLE
        self.position = message.position
        self.limits = message.limits
        self._clear_in_flight(message.cmd_id)
        command = self._sent.pop(message.cmd_id, None)
        if command is None:
            return
        self._events.append(
            MoveEnded(
                cmd_id=command.cmd_id,
                boot_id=self._boot_id,
                end_reason=message.end_reason,
                t_start=message.t_start,
                t_end=message.t_end,
                host_t_start=self._clock.to_host(message.t_start),
                host_t_end=self._clock.to_host(message.t_end),
                steps=message.steps,
                interval_us=message.interval_us,
                xdir=message.xdir,
                ydir=message.ydir,
                limits=message.limits,
                position=message.position,
            )
        )

    def _receive_fire_end(self, message: FireEnd) -> None:
        self.laser_state = LaserState.IDLE
        self._clear_in_flight(message.cmd_id)
        command = self._sent.pop(message.cmd_id, None)
        if command is None:
            return
        self._events.append(
            FireEnded(
                cmd_id=command.cmd_id,
                boot_id=self._boot_id,
                completed=message.completed,
                t_start=message.t_start,
                t_end=message.t_end,
                host_t_start=self._clock.to_host(message.t_start),
                host_t_end=self._clock.to_host(message.t_end),
            )
        )

    def _settle_before(self, wire_id: int) -> None:
        """
        Deal with commands that got no reply although a later one did. Replies
        come in order, so theirs will not come anymore.
        """
        for other_id, command in self._sent.items():
            if other_id < wire_id and not command.accepted:
                self._mark_uncertain(command)

    def _mark_uncertain(self, command: _Command) -> None:
        """
        Let the state of the device decide what became of a command: either it
        is executing and will be reported as usual, or its subsystem is idle and
        the command is reported as lost. See `_apply_snapshot`.
        """
        command.accepted = True
        self._output.append(StatusQuery(token=self._next_token()).frame())

    def _lose(self, wire_id: int) -> None:
        command = self._sent.pop(wire_id)
        self._clear_in_flight(wire_id)
        self._fail_command(command.cmd_id, FailReason.LOST)

    def _clear_in_flight(self, wire_id: int) -> None:
        if self._in_flight is not None and self._in_flight.wire_id == wire_id:
            self._in_flight = None

    #
    # sending
    #

    def _next_token(self) -> int:
        self._token = (self._token + 1) % U32_RANGE
        return self._token

    def _ping(self, now: float) -> None:
        if now - self._last_ping < _PING_SECONDS:
            return
        self._last_ping = now
        self._pings = {
            token: sent
            for token, sent in self._pings.items()
            if now - sent <= _LINK_SECONDS
        }
        token = self._next_token()
        self._pings[token] = now
        self._output.append(Ping(token=token).frame())

    def _send_next(self, now: float) -> None:
        """
        Send the next command or stop, unless one is still waiting for a reply.
        """
        if self._phase is not _Phase.READY or self._in_flight or not self._queue:
            return

        item = self._queue.popleft()
        self._last_wire_id += 1
        wire_id = self._last_wire_id
        if isinstance(item, _Command):
            self._sent[wire_id] = item
            frame = item.message(wire_id).frame()
        else:
            frame = Stop(cmd_id=wire_id, target=item).frame()
        self._output.append(frame)
        self._in_flight = _InFlight(
            wire_id=wire_id,
            item=item,
            frame=frame,
            deadline=now + _REPLY_SECONDS,
        )

    def _check_reply_deadline(self, now: float) -> None:
        """
        Send the command in flight again if its reply is overdue.
        """
        waiting = self._in_flight
        if waiting is None or now < waiting.deadline:
            return

        # a stop is never given up on while the connection lasts
        if isinstance(waiting.item, _Command) and waiting.retried:
            self._in_flight = None
            self._mark_uncertain(waiting.item)
            return

        waiting.retried = True
        waiting.deadline = now + _REPLY_SECONDS
        self._output.append(waiting.frame)
