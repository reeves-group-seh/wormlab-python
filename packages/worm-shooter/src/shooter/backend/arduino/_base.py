# std
import enum
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, Flag
from functools import cached_property

# local
import axon
from shooter.types import MoveSpeed, XDirection, YDirection


class MotorState(Enum):
    """
    What the stage motor is doing. These values match the ASCII bytes the
    protocol uses.
    """

    IDLE = "I"
    """
    Not moving.
    """

    MOVING = "M"
    """
    Moving by a bounded amount.
    """

    JOGGING = "J"
    """
    Moving continuously, until stopped.
    """


class LaserState(Enum):
    """
    What the laser is doing. These values match the ASCII bytes the protocol
    uses.
    """

    IDLE = "I"
    """
    Switched off.
    """

    FIRING = "F"
    """
    Switched on.
    """


class StageLimit(Flag):
    """
    The ends of the stage's travel that it is currently at. These values match
    the bits the protocol uses.
    """

    NONE = 0
    """
    Not at any limit.
    """

    LEFT = 0x01
    """
    At the left end of the x axis.
    """

    RIGHT = 0x02
    """
    At the right end of the x axis.
    """

    UP = 0x04
    """
    At the upper end of the y axis.
    """

    DOWN = 0x08
    """
    At the lower end of the y axis.
    """


class MoveEndReason(Enum):
    """
    Why a move or jog ended. These values match the codes the protocol uses.
    """

    STOPPED = 0
    """
    Stopped on request, such as by `ArduinoBackend.stop_motor`.
    """

    COMPLETED = 1
    """
    A move took all of its requested steps, even if the last one reached a
    limit. Never reported for a jog.
    """

    LIMIT = 2
    """
    Stopped early at the end of the stage's travel.
    """

    TIMEOUT = 3
    """
    Stopped by the arduino because it had not heard from the host for too long.
    """


class ConnectionState(Enum):
    """
    State of the connection to the arduino.
    """

    UNKNOWN = enum.auto()
    """
    The backend cannot tell whether it is connected.
    """

    DISCONNECTED = enum.auto()
    """
    No connection is open.
    """

    CONNECTING = enum.auto()
    """
    The port is being opened or the arduino has not finished its handshake.
    Commands are not accepted yet.
    """

    CONNECTED = enum.auto()
    """
    The handshake is complete and commands are accepted.
    """

    FAILED = enum.auto()
    """
    The last attempt to connect failed, or an open connection was lost.
    """


class FailReason(Enum):
    """
    Why a command failed. Every reason except `LOST` means that no action was
    started.
    """

    BUSY = enum.auto()
    """
    The motor or laser the command targets was not ready, usually because it was
    still executing an earlier command.
    """

    RANGE = enum.auto()
    """
    A numeric argument, such as the speed or fire duration, was outside the
    arduino's limits.
    """

    ARG = enum.auto()
    """
    An argument was invalid, such as zero steps, a zero duration, or no
    direction.
    """

    STATE = enum.auto()
    """
    The arduino was not ready for commands, such as a move issued before the
    connection was established.
    """

    LIMIT = enum.auto()
    """
    The movement headed into a limit that the stage was already at.
    """

    CANCELLED = enum.auto()
    """
    The command was withdrawn before it was sent to the arduino, because it was
    stopped or replaced, or because the connection ended.
    """

    LOST = enum.auto()
    """
    The outcome is unknown: the connection dropped, the arduino reset, or its
    report never arrived. The action may have happened, in part or in full.
    """


@dataclass(frozen=True, kw_only=True)
class CommandFailed:
    """
    A command will not be reported as ended, because it was refused or because
    its outcome was lost.
    """

    cmd_id: int
    """
    Id of the failed command, as returned by the method that issued it.
    """

    reason: FailReason
    """
    Why the command failed.
    """


@dataclass(frozen=True, kw_only=True)
class MoveEnded:
    """
    A move or jog finished. This is the authoritative report of motion.
    """

    cmd_id: int
    """
    Id of the `move` or `jog` command that caused the movement. A movement ended
    by a stop still carries its own id, not that of the stop.
    """

    boot_id: int
    """
    Identifies the arduino boot the event came from. Device times and positions
    are only comparable between events with the same boot id.
    """

    end_reason: MoveEndReason
    """
    Why the movement ended.
    """

    t_start: int
    """
    Device time in milliseconds at which the movement started. The first step is
    taken one step interval later.
    """

    t_end: int
    """
    Device time in milliseconds at which the final step was taken, the movement
    was stopped, or a limit was detected.
    """

    host_t_start: float
    """
    `t_start` converted to the host's clock, in seconds of `time.monotonic()`.
    """

    host_t_end: float
    """
    `t_end` converted to the host's clock, in seconds of `time.monotonic()`.
    """

    steps: int
    """
    Steps actually taken per active axis.
    """

    interval_us: int
    """
    Commanded time between steps in microseconds. The movement should have taken
    about `steps * interval_us / 1000` milliseconds.
    """

    xdir: XDirection
    """
    Commanded horizontal direction, or `XDirection.NONE`.
    """

    ydir: YDirection
    """
    Commanded vertical direction, or `YDirection.NONE`.
    """

    limits: StageLimit
    """
    The limits the stage was at after the movement.
    """

    position: tuple[int, int]
    """
    Position `(x, y)` in steps after the movement, relative to the arduino's
    boot position.
    """


@dataclass(frozen=True, kw_only=True)
class FireEnded:
    """
    A laser fire finished. This is the authoritative report of the laser.
    """

    cmd_id: int
    """
    Id of the `fire` command that caused the fire.
    """

    boot_id: int
    """
    Identifies the arduino boot the event came from. Device times and positions
    are only comparable between events with the same boot id.
    """

    completed: bool
    """
    Whether the fire ran for its full duration. `False` if it was stopped early.
    """

    t_start: int
    """
    Device time in milliseconds at which the laser was switched on.
    """

    t_end: int
    """
    Device time in milliseconds at which the laser was switched off.
    """

    host_t_start: float
    """
    `t_start` converted to the host's clock, in seconds of `time.monotonic()`.
    """

    host_t_end: float
    """
    `t_end` converted to the host's clock, in seconds of `time.monotonic()`.
    """


type ArduinoEvent = MoveEnded | FireEnded | CommandFailed
"""
The final outcome of a command.
"""


def check_directions(xdir: XDirection, ydir: YDirection) -> None:
    """
    Raise `ValueError` for a direction pair that moves nowhere.
    """
    if xdir is XDirection.NONE and ydir is YDirection.NONE:
        raise ValueError("at least one of xdir and ydir must not be NONE")


class ArduinoBackend(ABC):
    """
    Bridge that handles communication to the arduino.

    Commands, stops and busy checks require an open connection, and raise
    `RuntimeError` if `open` has not been called or `close` has been called
    since. Everything else can be used at any time.

    Open does not mean connected: a command issued after `open` but before the
    connection is established does not raise. Backends that track commands
    report it as `FailReason.STATE`.
    """

    #
    # helper
    #

    @abstractmethod
    def ports(self) -> list[str]:
        """
        Get a listing of all available serial ports.
        """

    #
    # lifecycle
    #

    @abstractmethod
    def open(self, port: str) -> None:
        """
        Open the serial connection at the given port.

        To switch ports, call `close` first.

        :raises RuntimeError:
            If a connection is already open.
        """

    @abstractmethod
    def close(self) -> None:
        """
        Close the serial connection, if one exists, otherwise a no-op.
        """

    @abstractmethod
    def update(self) -> None:
        """
        Continue to communicate with the arduino. This should be called on every
        frame.
        """

    #
    # system state
    #

    @cached_property
    def _default_connection(self) -> axon.Atom[ConnectionState]:
        return axon.Atom(ConnectionState.UNKNOWN)

    def connection(self) -> axon.Atom[ConnectionState]:
        """
        The state of the connection to the arduino. The default is always
        `ConnectionState.UNKNOWN`.
        """
        return self._default_connection

    @cached_property
    def _default_position(self) -> axon.Atom[tuple[int, int] | None]:
        return axon.Atom[tuple[int, int] | None](None)

    def position(self) -> axon.Atom[tuple[int, int] | None]:
        """
        The stage position in steps, relative to where the arduino booted, or
        `None` if unknown. The default is always `None`.
        """
        return self._default_position

    @cached_property
    def _default_limits(self) -> axon.Atom[StageLimit | None]:
        return axon.Atom[StageLimit | None](None)

    def limits(self) -> axon.Atom[StageLimit | None]:
        """
        The limits the stage is currently at, or `None` if unknown. The default
        is always `None`.
        """
        return self._default_limits

    #
    # emit events
    #

    def subscribe_events(
        self, cb: Callable[[ArduinoEvent], None]
    ) -> Callable[[], None]:
        """
        Call `cb` with the final outcome of every tracked command.

        Every command id returned by `fire`, `move` or `jog` is reported exactly
        once, as a `MoveEnded`, `FireEnded` or `CommandFailed`. Commands that
        are still outstanding when the connection ends are reported as
        `FailReason.LOST`, or as `FailReason.CANCELLED` if they were never sent.
        For live progress, use `motor_state`, `laser_state`, `position` and
        `limits` instead.

        Events are delivered from `update` or `close`, on the thread that called
        it, and never before the issuing method has returned the id. They arrive
        some time after the action, so use the times they carry rather than the
        time of the call.

        The default never reports any, for backends that do not track commands.

        :return:
            A callable that unsubscribes `cb`.
        """
        return lambda: None

    #
    # subsystem states
    #

    @abstractmethod
    def motor_state(self) -> axon.Atom[MotorState]:
        """
        What the motor was last known to be doing. This lags behind commands
        that were issued but not started yet, so use `motor_busy` to decide
        whether another movement can be issued.
        """

    @abstractmethod
    def laser_state(self) -> axon.Atom[LaserState]:
        """
        What the laser was last known to be doing. This lags behind commands
        that were issued but not started yet, so use `laser_busy` to decide
        whether another fire can be issued.
        """

    @abstractmethod
    def motor_busy(self) -> bool:
        """
        Whether a new movement has to wait, because one is pending or executing.
        Backends that run one command at a time also count the laser.

        :raises RuntimeError:
            If no connection is open.
        """

    @abstractmethod
    def laser_busy(self) -> bool:
        """
        Whether a new fire has to wait, because one is pending or executing.
        Backends that run one command at a time also count the motor.

        :raises RuntimeError:
            If no connection is open.
        """

    def busy(self) -> bool:
        """
        Whether the motor or the laser is busy.

        :raises RuntimeError:
            If no connection is open.
        """
        return self.motor_busy() or self.laser_busy()

    #
    # stop
    #

    @abstractmethod
    def stop_motor(self) -> None:
        """
        Stop the stage's motion, leaving the laser alone, including a fire that
        is still pending. A no-op if the motor is idle.

        How quickly it stops is up to the backend: some finish the command in
        flight first, others stop immediately. Wait on `motor_busy` when the
        timing matters.

        :raises RuntimeError:
            If no connection is open.
        """

    @abstractmethod
    def stop_laser(self) -> None:
        """
        Stop the laser, leaving the motor alone, including a movement that is
        still pending. A no-op if the laser is idle.

        Whether a fire in progress is cut short is up to the backend: some can
        only cancel a fire that has not started. Wait on `laser_busy` when the
        timing matters.

        :raises RuntimeError:
            If no connection is open.
        """

    def stop(self) -> None:
        """
        Stop both the motor and the laser. See `stop_motor` and `stop_laser` for
        how quickly each one stops.

        :raises RuntimeError:
            If no connection is open.
        """
        self.stop_motor()
        self.stop_laser()

    #
    # commands
    #

    @abstractmethod
    def jog(self, xdir: XDirection, ydir: YDirection, speed: MoveSpeed) -> int | None:
        """
        Move continuously until `stop_motor`, `move` or another `jog` is called,
        or the stage reaches a limit.

        A jog in progress is replaced, so callers do not have to stop it first.
        A `move` is never interrupted: a jog requested while one is pending or
        executing is refused, and does not start once the move ends.

        The laser is left alone, including a fire that is still pending. Backends
        that cannot hold both commands refuse the jog.

        When both axes are given, backends that support it move diagonally.
        Backends that do not move in the x direction only and ignore `ydir`.

        Backends that detect limits end the jog with `MoveEndReason.LIMIT` when
        either axis reaches one, stopping both axes. A jog into a limit the
        stage is already at is reported as `FailReason.LIMIT`.

        :param xdir:
            Horizontal direction, or `XDirection.NONE`.

        :param ydir:
            Vertical direction, or `YDirection.NONE`.

        :param speed:
            The speed to move at.

        :return:
            The command id that the jog's outcome will carry, or `None` if this
            backend does not track commands.

        :raises ValueError:
            If both directions are `NONE`.

        :raises RuntimeError:
            If no connection is open.
        """

    @abstractmethod
    def move(
        self,
        xdir: XDirection,
        ydir: YDirection,
        steps: int,
        speed: MoveSpeed,
    ) -> int | None:
        """
        Move a fixed number of steps, then stop.

        Moves are not automatically interrupted: a move requested while one is
        pending or executing is refused.

        The laser is left alone, including a fire that is still pending.
        Backends that cannot hold both commands refuse the move.

        When both axes are given, backends that support it move diagonally, one
        step per axis per pulse. Backends that do not may move one axis after
        the other; the path differs but the final position is the same.

        Backends that detect limits end the move early with `MoveEndReason.LIMIT`
        when either axis reaches one, stopping both axes. A move into a limit the
        stage is already at is reported as `FailReason.LIMIT`.

        :param xdir:
            Horizontal direction, or `XDirection.NONE`.

        :param ydir:
            Vertical direction, or `YDirection.NONE`.

        :param steps:
            Steps to take per active axis, at least 1.

        :param speed:
            The speed to move at.

        :return:
            The command id that the move's outcome will carry, or `None` if this
            backend does not track commands.

        :raises ValueError:
            If both directions are `NONE` or `steps` is below 1.

        :raises RuntimeError:
            If no connection is open.
        """

    @abstractmethod
    def fire(self, duration: int) -> int | None:
        """
        Fire the laser for a fixed duration, then switch it off.

        Wait for `laser_busy` to be false before calling this. What happens
        otherwise, to this fire and to the command in progress, is up to the
        backend.

        :param duration:
            The time in milliseconds to fire the laser, at least 1.

        :return:
            The command id that the fire's outcome will carry (see
            `subscribe_events`), or `None` if this backend does not track
            commands, in which case the fire is assumed to have happened.

        :raises ValueError:
            If `duration` is below 1.

        :raises RuntimeError:
            If no connection is open.
        """
