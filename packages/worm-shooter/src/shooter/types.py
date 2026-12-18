# std
import dataclasses
import datetime as dt
import enum
from dataclasses import dataclass
from enum import Enum, StrEnum


class RadiusColor(StrEnum):
    """
    Possible color-coded radii corresponding to the marker circles.
    """

    RED = "red"
    GREEN = "green"
    BLUE = "blue"
    YELLOW = "yellow"


class FilterNumber(StrEnum):
    """
    Possible filter numbers.
    """

    ONE = "1"
    TWO = "2"
    THREE = "3"
    FOUR = "4"
    FIVE = "5"
    SIX = "6"


class MoveSpeed(Enum):
    """
    Possible stage movement speeds. The value of each variant is the speed in
    steps per second.

    The arduino is told the interval between steps rather than a speed, so
    every variant must divide evenly into a whole number of microseconds. The
    interval should also be a multiple of 4, the resolution of the arduino's
    microsecond clock.
    """

    SPS_10 = 10
    SPS_20 = 20
    SPS_50 = 50
    SPS_100 = 100
    SPS_250 = 250
    SPS_500 = 500
    SPS_1000 = 1000

    @property
    def interval_us(self) -> int:
        """
        Time between steps in microseconds.
        """
        return 1_000_000 // self.value


class WormResponse(StrEnum):
    """
    Enum representing the possible worm responses.
    """

    FULL = "full"
    PARTIAL = "partial"
    ACKNOWLEDGE = "acknowledge"
    PAUSE = "pause"
    NO_RESPONSE = "no_response"


class WormBehavior(StrEnum):
    """
    Enum representing possible worm behaviors exhibited between fires.
    """

    OMEGA = "omega_turn"  # OME
    PIROUETTE = "pirouette"  # PIR
    PAUSE = "pause"  # PAU
    FORWARD = "forward"  # FOR
    REVERSAL = "reversal"


class KeyMapAction(Enum):
    """
    Actions mapped to keys.
    """

    MOVE_LEFT = enum.auto()
    MOVE_RIGHT = enum.auto()
    MOVE_UP = enum.auto()
    MOVE_DOWN = enum.auto()

    JOG_LEFT = enum.auto()
    JOG_RIGHT = enum.auto()
    JOG_UP = enum.auto()
    JOG_DOWN = enum.auto()

    CONTRAST_INC = enum.auto()
    CONTRAST_DEC = enum.auto()

    FIRE = enum.auto()
    DESTROY = enum.auto()
    GRID = enum.auto()
    SKIP_DATA = enum.auto()

    BEHAVIOR_OMEGA = enum.auto()
    BEHAVIOR_PIROUETTE = enum.auto()
    BEHAVIOR_PAUSE = enum.auto()
    BEHAVIOR_FORWARD = enum.auto()
    BEHAVIOR_REVERSAL = enum.auto()


class XDirection(Enum):
    """
    Horizontal component of a movement. These values match the ASCII bytes the
    protocol uses.
    """

    LEFT = "L"
    """
    Move left, the negative x direction.
    """

    RIGHT = "R"
    """
    Move right, the positive x direction.
    """

    NONE = "0"
    """
    No horizontal movement.
    """


class YDirection(Enum):
    """
    Vertical component of a movement. These values match the ASCII bytes the
    protocol uses.
    """

    UP = "U"
    """
    Move up, the positive y direction.
    """

    DOWN = "D"
    """
    Move down, the negative y direction.
    """

    NONE = "0"
    """
    No vertical movement.
    """


@dataclass(frozen=True, kw_only=True)
class CenterPlan:
    """
    The movements still to be sent to bring a clicked point to a target.

    Each entry in `moves` is one stage command of `steps` steps per active axis.
    Because every command takes the same number of steps, they all cover the
    same distance along an axis, so the journey is a whole number of them:
    diagonal while both axes have ground to cover, then straight along whichever
    one is left.

    A plan is immutable and is consumed with `pop`, which hands back the next
    move and whatever is left. Dropping the remainder cancels the rest of the
    journey, which is how a keypress interrupts one.
    """

    moves: tuple[tuple[XDirection, YDirection], ...]
    """
    Directions of each remaining command, in the order they are to be sent.
    """

    steps: int
    """
    Steps every command takes per active axis. Fixed when the plan is made, as
    the number of commands was worked out from it.
    """

    def pop(self) -> tuple[tuple[XDirection, YDirection], CenterPlan | None]:
        """
        Split off the next move.

        :return:
            The directions to move in now, and the rest of the plan, or `None`
            when this was the last one.
        """
        head, *tail = self.moves
        return head, dataclasses.replace(self, moves=tuple(tail)) if tail else None


def center_plan(
    point: tuple[int, int],
    *,
    target: tuple[int, int],
    steps: int,
    px_per_step: float,
    invert_x: bool,
    invert_y: bool,
    max_commands: int,
) -> CenterPlan | None:
    """
    Build the plan that brings `point` onto `target`, both in plane coordinates.

    The gap is divided into whole commands, so on each axis the stage lands
    within half a command of the target rather than exactly on it. A gap smaller
    than half a command rounds to no movement at all.

    :param point:
        The clicked position, in plane coordinates.

    :param target:
        Where that position should end up, in plane coordinates.

    :param steps:
        Steps each command takes per active axis.

    :param px_per_step:
        How far, in plane units, one step moves the image. This is the
        `PX_PER_STEP` calibration constant.

    :param invert_x: Flip the x direction, for a stage whose left/right wiring
        runs opposite to the default assumption that the image moves the way
        the stage does.

    :param invert_y:
        Flip the y direction. See `invert_x`.

    :param max_commands: Refuse to plan a journey longer than this many
        commands, guarding against a mis-set calibration constant. A diagonal
        command counts once.

    :return:
        The plan, or `None` when the point is already close enough, the journey
        would be too long, or a command covers no ground.
    """

    # a command that covers no ground would never arrive
    px_per_command = steps * px_per_step
    if px_per_command <= 0.0:
        return None

    # how far the point has to travel, in plane units. y grows downwards
    dx = target[0] - point[0]
    dy = target[1] - point[1]

    # the image moves the way the stage does, so a direction is just the sign
    # of its gap, with the invert flags flipping an axis that is wired the
    # other way round
    x_dir = XDirection.RIGHT if (dx > 0) != invert_x else XDirection.LEFT
    y_dir = YDirection.DOWN if (dy > 0) != invert_y else YDirection.UP

    # every command covers the same ground, so each axis is a count of them.
    # the axes move together, so the longer one sets the length of the journey
    nx = round(abs(dx) / px_per_command)
    ny = round(abs(dy) / px_per_command)
    num_commands = max(nx, ny)

    # already there, near enough
    if num_commands == 0:
        return None

    # far enough that the calibration constant is more likely wrong than the
    # click, so do nothing rather than send the stage on a long trip
    if num_commands > max_commands:
        return None

    # an axis that has arrived sits out the rest of the journey
    moves = tuple(
        (
            x_dir if i < nx else XDirection.NONE,
            y_dir if i < ny else YDirection.NONE,
        )
        for i in range(num_commands)
    )
    return CenterPlan(moves=moves, steps=steps)


@dataclass(frozen=True, kw_only=True)
class LaserFire:
    """
    Information about a laser fire itself. This is just the observable data that
    is known at fire time and cannot be changed.
    """

    time: dt.datetime = dataclasses.field(
        default_factory=lambda: dt.datetime.now().astimezone()
    )
    duration: int


class LaserLockPhase(Enum):
    """
    Where a laser fire is in the flash/lock/unlocked cycle.
    """

    UNLOCKED = enum.auto()
    FIRING = enum.auto()
    LOCKED = enum.auto()


@dataclass(frozen=True, kw_only=True)
class LaserLock:
    """
    The current lock phase derived from a `LaserFire`, plus the time left in
    that phase (0 when `UNLOCKED`) and if data needs to be recorded.
    """

    phase: LaserLockPhase
    remaining: float
    data_needed: bool


def laser_lock(
    fire: LaserFire | None,
    *,
    flash_duration: float,
    lock_duration: float,
    data_needed: bool,
) -> LaserLock:
    """
    Compute the current `LaserLock` for a fire, given how long the flash and
    lock (cooldown) phases last.

    :param fire: The most recent fire, or `None` if the laser has never been
        fired.

    :param flash_duration: How long, in seconds, the flash phase lasts after
        `fire.time`.

    :param lock_duration: How long, in seconds, the lock (cooldown) phase lasts
        after the flash phase ends.

    :param data_needed: `HomeState.data_needed` value for deriving whether to
        stay locked.
    """

    # no fires, unlocked by default
    if fire is None:
        return LaserLock(
            phase=LaserLockPhase.UNLOCKED,
            remaining=0.0,
            data_needed=data_needed,
        )

    # calculate total elapsed time since fire
    elapsed = (dt.datetime.now().astimezone() - fire.time).total_seconds()

    # when elapsed is less than flash duration, in fire flash phase
    if elapsed < flash_duration:
        return LaserLock(
            phase=LaserLockPhase.FIRING,
            remaining=flash_duration - elapsed,
            data_needed=data_needed,
        )

    # calculate total duration of flash + countdown
    total_duration = flash_duration + lock_duration

    # when elapsed is less than total duration, locked bc countdown
    if elapsed < total_duration:
        return LaserLock(
            phase=LaserLockPhase.LOCKED,
            remaining=total_duration - elapsed,
            data_needed=data_needed,
        )

    # when time elapsed but no data, stay locked
    if data_needed:
        return LaserLock(
            phase=LaserLockPhase.LOCKED,
            remaining=0.0,
            data_needed=data_needed,
        )

    # otherwise, unlocked
    return LaserLock(
        phase=LaserLockPhase.UNLOCKED,
        remaining=0.0,
        data_needed=data_needed,
    )
