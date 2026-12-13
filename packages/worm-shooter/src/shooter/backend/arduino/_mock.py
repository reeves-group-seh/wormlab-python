# std
from typing import ClassVar, override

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


class MockArduinoBackend(ArduinoBackend):
    # constants
    _LOG_PREFIX: ClassVar[str] = "MockArduinoBackend"

    # instance variables
    _port: str | None
    _motor_state: axon.Atom[MotorState]
    _laser_state: axon.Atom[LaserState]

    def __init__(self) -> None:
        self._port = None
        self._motor_state = axon.Atom(MotorState.IDLE)
        self._laser_state = axon.Atom(LaserState.IDLE)

    #
    # helper
    #

    @override
    def ports(self) -> list[str]:
        return ["COM3", "COM4"]

    #
    # lifecycle
    #

    @override
    def open(self, port: str) -> None:
        # check not already opened
        if self._port is not None:
            raise RuntimeError(f"already open at port '{self._port}'")

        self._port = port
        print(f"{self._LOG_PREFIX}: opened at port '{port}'")

    @override
    def close(self) -> None:
        # already closed
        if self._port is None:
            print(f"{self._LOG_PREFIX}: attempted to close non-open port")
            return

        # close
        print(f"{self._LOG_PREFIX}: closed at port '{self._port}'")
        self._port = None
        self._motor_state.value = MotorState.IDLE
        self._laser_state.value = LaserState.IDLE

    @override
    def update(self) -> None:
        pass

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
        if self._port is None:
            raise RuntimeError("no connection is open")
        return self._motor_state.value is not MotorState.IDLE

    @override
    def laser_busy(self) -> bool:
        if self._port is None:
            raise RuntimeError("no connection is open")
        return self._laser_state.value is not LaserState.IDLE

    #
    # stop
    #

    @override
    def stop_motor(self) -> None:
        if self._port is None:
            raise RuntimeError("no connection is open")

        self._motor_state.value = MotorState.IDLE
        print(f"{self._LOG_PREFIX}: received 'stop_motor' command")

    @override
    def stop_laser(self) -> None:
        if self._port is None:
            raise RuntimeError("no connection is open")

        self._laser_state.value = LaserState.IDLE
        print(f"{self._LOG_PREFIX}: received 'stop_laser' command")

    #
    # commands
    #

    @override
    def jog(self, xdir: XDirection, ydir: YDirection, speed: MoveSpeed) -> None:
        if self._port is None:
            raise RuntimeError("no connection is open")
        check_directions(xdir, ydir)

        self._motor_state.value = MotorState.JOGGING
        print(
            f"{self._LOG_PREFIX}: received 'jog' command, xdir={xdir.name}, ydir={ydir.name}, speed={speed.value}"
        )

    @override
    def move(
        self,
        xdir: XDirection,
        ydir: YDirection,
        steps: int,
        speed: MoveSpeed,
    ) -> None:
        if self._port is None:
            raise RuntimeError("no connection is open")
        check_directions(xdir, ydir)
        if steps < 1:
            raise ValueError(f"steps must be at least 1, got {steps}")

        self._motor_state.value = MotorState.IDLE
        print(
            f"{self._LOG_PREFIX}: received 'move' command, xdir={xdir.name}, ydir={ydir.name}, steps={steps}, speed={speed.value}"
        )

    @override
    def fire(self, duration: int) -> None:
        if self._port is None:
            raise RuntimeError("no connection is open")
        if duration < 1:
            raise ValueError(f"duration must be at least 1, got {duration}")

        print(f"{self._LOG_PREFIX}: received 'fire' command, duration={duration}")
