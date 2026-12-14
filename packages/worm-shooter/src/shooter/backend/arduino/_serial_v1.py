# std
import struct
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from queue import Queue
from threading import Thread
from typing import override

# pip
import serial
import serial.tools.list_ports

# local
import axon
from shooter.types import MoveSpeed, XDirection, YDirection

# relative
from ._base import (
    ArduinoBackend,
    LaserState,
    MotorState,
    check_directions,
)


class SerialV1ArduinoBackend(ArduinoBackend):
    """
    Backend for the original float-packet firmware.

    That firmware moves one axis at a time and runs every command for a fixed
    duration, so compared to the `ArduinoBackend` contract:

    - `move` with both directions moves the X leg first, then the Y leg (an
      L-shaped path ending at the same position as a diagonal). Step counts are
      converted to durations, so they are approximate.
    - `jog` with both directions moves in the x direction only.
    - `jog` is sent as repeated timed moves of `_JOG_CHUNK_MILLIS` each. One can
      be executing while the next is already queued, so stopping or changing
      direction takes effect after up to about two of them.
    - A `jog` also ends when any other command is issued, including `fire`.
    - Only one command can be pending, so a `jog` or `move` issued while a fire
      is pending is refused. One issued while a fire is executing waits for it.
    - `stop_motor` and `stop_laser` only cancel a command that has not been sent
      to the worker yet. Anything already queued or executing runs to its end,
      so a fire in progress cannot be cut short.
    - `motor_busy` and `laser_busy` are both true while any command is pending or
      executing, since commands run one at a time.
    - The firmware sends nothing back, so `motor_state` and `laser_state` are
      inferred from the command that should be executing.
    - No command ids, events, position or connection state are reported.
    """

    _worker: _SerialWorker | None
    """
    Helper that handles the worker thread and writes binary packets to the
    arduino.
    """

    _action: _SerialAction
    """
    The current action to be given to the arduino.
    """

    _last_sent: _SerialAction
    """
    The action most recently handed to the worker. Anything in the worker's
    queue belongs to it.
    """

    _motor_state: axon.Atom[MotorState]
    """
    State of the motor, mirrored from the worker on every update.
    """

    _laser_state: axon.Atom[LaserState]
    """
    State of the laser, mirrored from the worker on every update.
    """

    _baudrate: int
    """
    The rate in which to communicate with the arduino.
    """

    _timeout: float
    """
    The time in seconds to timeout the connection to the arduino.
    """

    _sleep_factor: float
    """
    A factor determining how long to wait between writes to the arduino. A
    value of 1.0 indicates the program will wait for exactly the
    theroretical execution time of a command before sending another. A value
    of 2.0 indicates the program will wait for double this theroretical
    execution time, 0.5 will wait half, etc. To be safe, this value should
    be set to a value > 1.0.
    """

    def __init__(
        self,
        baudrate: int,
        timeout: float,
        sleep_factor: float,
    ) -> None:
        self._worker = None
        self._action = _SerialActionIdle()
        self._last_sent = _SerialActionIdle()
        self._motor_state = axon.Atom(MotorState.IDLE)
        self._laser_state = axon.Atom(LaserState.IDLE)
        self._baudrate = baudrate
        self._timeout = timeout
        self._sleep_factor = sleep_factor

    #
    # helper
    #

    @override
    def ports(self) -> list[str]:
        return [port.device for port in serial.tools.list_ports.comports()]

    #
    # lifecycle
    #

    @override
    def open(self, port: str) -> None:
        if self._worker is not None:
            raise RuntimeError("a connection is already open")

        self._worker = _SerialWorker(
            port,
            self._baudrate,
            self._timeout,
            self._sleep_factor,
        )

    @override
    def close(self) -> None:
        # no-op if closed
        if self._worker is None:
            return

        # kill worker
        self._worker.kill()
        self._worker = None
        self._action = _SerialActionIdle()
        self._last_sent = _SerialActionIdle()
        self._motor_state.value = MotorState.IDLE
        self._laser_state.value = LaserState.IDLE

    @override
    def update(self) -> None:
        """
        Continue to communicate with the arduino. This should be called on every
        frame.
        """
        # no worker, nothing to do
        if self._worker is None:
            return

        # mirror the states implied by the worker's current command
        self._motor_state.value, self._laser_state.value = self._worker.states()

        # only send new commands once the worker has drained its queue
        if not self._worker.queue_empty():
            return

        # send command(s) based on action
        match self._action:
            case _SerialActionIdle():
                pass
            case _SerialActionJog():
                self._action.run(self._worker)
                self._last_sent = self._action
            case _SerialActionMove() | _SerialActionFire() | _SerialActionGrid():
                self._action.run(self._worker)
                self._last_sent = self._action
                self._action = _SerialActionIdle()

    #
    # subsystem states
    #

    @override
    def motor_state(self) -> axon.Atom[MotorState]:
        return self._motor_state

    @override
    def laser_state(self) -> axon.Atom[LaserState]:
        return self._laser_state

    @override
    def motor_busy(self) -> bool:
        return self._command_outstanding()

    @override
    def laser_busy(self) -> bool:
        return self._command_outstanding()

    #
    # stop
    #

    @override
    def stop_motor(self) -> None:
        self._require_worker()

        # a pending fire is not motion, so it must survive
        if not isinstance(self._action, _SerialActionFire):
            self._action = _SerialActionIdle()

    @override
    def stop_laser(self) -> None:
        self._require_worker()

        if isinstance(self._action, (_SerialActionFire, _SerialActionGrid)):
            self._action = _SerialActionIdle()

    #
    # commands
    #

    @override
    def jog(self, xdir: XDirection, ydir: YDirection, speed: MoveSpeed) -> None:
        check_directions(xdir, ydir)
        if self._refuses_motion():
            return

        # the firmware moves one axis at a time, so x wins if both are given
        direction: _Direction
        match (xdir, ydir):
            case (XDirection.LEFT, _):
                direction = _Direction.LEFT
            case (XDirection.RIGHT, _):
                direction = _Direction.RIGHT
            case (_, YDirection.UP):
                direction = _Direction.UP
            case (_, YDirection.DOWN):
                direction = _Direction.DOWN
            case _:
                return
        self._action = _SerialActionJog(speed=speed.value, direction=direction)

    @override
    def move(
        self,
        xdir: XDirection,
        ydir: YDirection,
        steps: int,
        speed: MoveSpeed,
    ) -> None:
        check_directions(xdir, ydir)
        if steps < 1:
            raise ValueError(f"steps must be at least 1, got {steps}")
        if self._refuses_motion():
            return

        # the firmware moves one axis at a time, so each axis is its own leg
        directions: list[_Direction] = []
        match xdir:
            case XDirection.LEFT:
                directions.append(_Direction.LEFT)
            case XDirection.RIGHT:
                directions.append(_Direction.RIGHT)
            case XDirection.NONE:
                pass
        match ydir:
            case YDirection.UP:
                directions.append(_Direction.UP)
            case YDirection.DOWN:
                directions.append(_Direction.DOWN)
            case YDirection.NONE:
                pass

        # it also only knows durations, not step counts
        self._action = _SerialActionMove(
            speed=speed.value,
            directions=tuple(directions),
            duration=steps / speed.value * 1000.0,
        )

    @override
    def fire(self, duration: int) -> None:
        self._require_worker()
        if duration < 1:
            raise ValueError(f"duration must be at least 1, got {duration}")

        self._action = _SerialActionFire(duration=duration)

    #
    # internal
    #

    def _require_worker(self) -> _SerialWorker:
        """
        The worker of the open connection. Raises `RuntimeError` if no
        connection is open.
        """
        if self._worker is None:
            raise RuntimeError("no connection is open")
        return self._worker

    def _command_outstanding(self) -> bool:
        """
        Whether any command, move or fire, is pending, queued, or executing. A
        command issued while another is still pending would replace it.
        """
        worker = self._require_worker()
        return (
            not isinstance(self._action, _SerialActionIdle)
            or not worker.queue_empty()
            or worker.states() != _IDLE_STATES
        )

    def _refuses_motion(self) -> bool:
        """
        Whether a new movement must be refused, because it would discard a
        pending fire or because a bounded move is pending or executing. A jog
        does not count, since it gives way to a new movement.
        """
        worker = self._require_worker()

        # only jogs may be replaced while pending
        if not isinstance(self._action, (_SerialActionIdle, _SerialActionJog)):
            return True

        # handed to the worker, either executing or still in its queue
        motor_state, _ = worker.states()
        return motor_state is MotorState.MOVING or (
            isinstance(self._last_sent, (_SerialActionMove, _SerialActionGrid))
            and not worker.queue_empty()
        )


_IDLE_STATES: tuple[MotorState, LaserState] = (MotorState.IDLE, LaserState.IDLE)
"""
Worker states while no command is executing.
"""

_JOG_CHUNK_MILLIS: float = 100.0
"""
Duration of each of the timed moves that make up a jog, in milliseconds.
"""


class _Direction(Enum):
    """
    Direction of stage movement. The value of each variant is the value sent to
    the arduino.
    """

    # directions
    LEFT = 0.0
    RIGHT = 1.0
    DOWN = 2.0
    UP = 3.0

    # default
    DEFAULT = LEFT


class _SerialAction(ABC):
    """
    Abstract class describing all high-level actions that the serial bridge can
    execute.
    """

    @abstractmethod
    def run(self, worker: _SerialWorker) -> None:
        """
        Execute the action by enqueuing commands to the given worker.
        """
        raise NotImplementedError


@dataclass(kw_only=True, frozen=True)
class _SerialActionIdle(_SerialAction):
    """
    An action representing doing nothing and sending no commands to the worker.
    """

    @override
    def run(self, worker: _SerialWorker) -> None:
        pass


@dataclass(kw_only=True, frozen=True)
class _SerialActionJog(_SerialAction):
    """
    An action representing a continuous movement, sent as repeated timed moves.
    """

    speed: float
    """
    Speed to move in steps per second.
    """

    direction: _Direction
    """
    Direction to move.
    """

    @override
    def run(self, worker: _SerialWorker) -> None:
        worker.enqueue_move(
            self.speed,
            self.direction,
            _JOG_CHUNK_MILLIS,
            MotorState.JOGGING,
        )


@dataclass(kw_only=True, frozen=True)
class _SerialActionMove(_SerialAction):
    """
    An action representing a bounded movement, one axis after the other.
    """

    speed: float
    """
    Speed to move in steps per second.
    """

    directions: tuple[_Direction, ...]
    """
    Directions to move, in order.
    """

    duration: float
    """
    Duration to move for in each direction, in milliseconds.
    """

    @override
    def run(self, worker: _SerialWorker) -> None:
        for direction in self.directions:
            worker.enqueue_move(
                self.speed,
                direction,
                self.duration,
                MotorState.MOVING,
            )


@dataclass(kw_only=True, frozen=True)
class _SerialActionFire(_SerialAction):
    """
    An action representing a fire of the laser.
    """

    duration: int
    """
    Duration to fire for in milliseconds.
    """

    @override
    def run(self, worker: _SerialWorker) -> None:
        worker.enqueue_fire(self.duration)


@dataclass(kw_only=True, frozen=True)
class _SerialActionGrid(_SerialAction):
    """
    An action representing the step-and-shoot functionality.
    """

    n: int
    """
    Size of the NxN grid.
    """

    move_speed: float
    """
    The speed to move in steps per second.
    """

    move_duration: float
    """
    The duration to to move for in milliseconds between fires.
    """

    fire_duration: int
    """
    The duration to fire the laser for.
    """

    @override
    def run(self, worker: _SerialWorker) -> None:
        # loop over number of rows in grid
        for row in range(self.n):
            # loop over number of columns in grid
            for col in range(self.n):
                # enqueue move right if not first col in row
                if col > 0:
                    worker.enqueue_move(
                        self.move_speed,
                        _Direction.RIGHT,
                        self.move_duration,
                        MotorState.MOVING,
                    )
                # fire laser at current point
                worker.enqueue_fire(self.fire_duration)

            # if row is not the last, move left back to first col, then
            # down one to next row
            if row < self.n - 1:
                # move left until back to col 1
                for _ in range(self.n - 1):
                    worker.enqueue_move(
                        self.move_speed,
                        _Direction.LEFT,
                        self.move_duration,
                        MotorState.MOVING,
                    )
                # move down (?) 1. everything was labeled down but int
                # was 3, so i changed const to indicate up?
                worker.enqueue_move(
                    self.move_speed,
                    _Direction.UP,
                    self.move_duration,
                    MotorState.MOVING,
                )

        # move up to top row. should this also move to left? also this
        # was again 2 but labeled everywhere as up?
        for _ in range(self.n - 1):
            worker.enqueue_move(
                self.move_speed,
                _Direction.DOWN,
                self.move_duration,
                MotorState.MOVING,
            )


class _SerialWorker:
    """
    Worker that deals with creating a thread for serial communication and
    sending binary packets to it.
    """

    _port: str
    """
    Port to communicate to the arduino on.
    """

    _baudrate: int
    """
    The rate in which to communicate with the arduino.
    """

    _timeout: float
    """
    The time in seconds to timeout the connection to the arduino.
    """

    _sleep_factor: float
    """
    A factor determining how long to wait between writes to the arduino. A value
    of 1.0 indicates the program will wait for exactly the theroretical
    execution time of a command before sending another. A value of 2.0 indicates
    the program will wait for double this theroretical execution time, 0.5 will
    wait half, etc. To be safe, this value should be set to a value > 1.0.
    """

    _queue: Queue[_SerialCommand | None]
    """
    Queue of commands for the arduino to execute.
    """

    _states: tuple[MotorState, LaserState]
    """
    The motor and laser states implied by the command currently executing. Both
    are replaced at once, so the main thread never reads a mismatched pair.
    """

    _thread: Thread
    """
    The worker thread dealing with writing to the serial port.
    """

    def __init__(
        self,
        port: str,
        bauderate: int,
        timeout: float,
        sleep_factor: float,
    ) -> None:
        self._port = port
        self._baudrate = bauderate
        self._timeout = timeout
        self._sleep_factor = sleep_factor
        self._queue = Queue()
        self._states = _IDLE_STATES
        self._thread = Thread(target=self._thread_loop, daemon=True)
        self._thread.start()

    def queue_empty(self) -> bool:
        """
        Check whether the command queue is empty.
        """
        return self._queue.empty()

    def states(self) -> tuple[MotorState, LaserState]:
        """
        The motor and laser states implied by the command currently executing.
        """
        return self._states

    def enqueue_fire(self, duration: int) -> None:
        """
        Add a fire command to the queue.
        """
        self._queue.put(_SerialCommand.new_fire_command(duration))

    def enqueue_move(
        self,
        speed: float,
        direction: _Direction,
        duration: float,
        motor_state: MotorState,
    ) -> None:
        """
        Add a move command to the queue.
        """
        self._queue.put(
            _SerialCommand.new_move_command(
                speed,
                direction,
                duration,
                motor_state,
            )
        )

    def kill(self) -> None:
        """
        Send a signal to close serial connection and kill the created thread.
        """
        self._queue.put(None)
        self._thread.join()

    def _thread_loop(self) -> None:
        """
        Loop for the thread to run continuously.
        """
        with serial.Serial(
            port=self._port,
            baudrate=self._baudrate,
            timeout=self._timeout,
        ) as ser:
            while True:
                command = self._queue.get()
                if command is None:
                    break
                self._states = (command.motor_state, command.laser_state)
                ser.write(command.to_packet())
                time.sleep((command.max_duration() / 1000.0) * self._sleep_factor)
                if self._queue.empty():
                    self._states = _IDLE_STATES


@dataclass(kw_only=True)
class _SerialCommand:
    """
    A command sent to the arduino as a binary packet.
    """

    move_speed: float
    """
    Speed to move in steps per second.
    """

    move_direction: _Direction
    """
    Direction to move.
    """

    move_duration: float
    """
    Duration to move for in milliseconds.
    """

    fire_duration: int
    """
    Duration to fire for in milliseconds.
    """

    motor_state: MotorState
    """
    State of the motor while this command executes.
    """

    laser_state: LaserState
    """
    State of the laser while this command executes.
    """

    @staticmethod
    def new_move_command(
        speed: float,
        direction: _Direction,
        duration: float,
        motor_state: MotorState,
    ) -> _SerialCommand:
        """
        Create a new command that moves the stage.
        """
        return _SerialCommand(
            move_speed=speed,
            move_direction=direction,
            move_duration=duration,
            fire_duration=0,
            motor_state=motor_state,
            laser_state=LaserState.IDLE,
        )

    @staticmethod
    def new_fire_command(duration: int) -> _SerialCommand:
        """
        Create a new command that fires the laser.
        """
        return _SerialCommand(
            move_speed=0.0,
            move_direction=_Direction.DEFAULT,
            move_duration=0.0,
            fire_duration=duration,
            motor_state=MotorState.IDLE,
            laser_state=LaserState.FIRING,
        )

    def max_duration(self) -> float:
        """
        The theorietical runtime of the command in milliseconds (the max of the
        move and fire durations).
        """
        return max(self.move_duration, self.fire_duration)

    def to_packet(self) -> bytes:
        """
        Create a binary packet from this command.
        """
        # create a packet of 5 float values
        packet: bytes = struct.pack(
            "fffff",
            -1.0,  # header ?
            self.move_speed,
            self.move_direction.value,
            self.move_duration,
            self.fire_duration,
        )
        return packet
