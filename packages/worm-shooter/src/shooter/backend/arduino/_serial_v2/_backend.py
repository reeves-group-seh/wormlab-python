# std
import itertools
import time
from collections.abc import Callable, Iterator
from typing import override

# pip
import serial.tools.list_ports

# local
import axon
from shooter.types import MoveSpeed, XDirection, YDirection

# relative
from .._base import (
    ArduinoBackend,
    ArduinoEvent,
    ConnectionState,
    LaserState,
    MotorState,
    StageLimit,
    check_directions,
)
from ._port import Port, PortFailed, PortOpened, Received
from ._protocol import StopTarget
from ._session import Session

_RECONNECT_SECONDS: float = 2.0
"""
Time between losing a connection and trying to open the port again.
"""


class SerialV2ArduinoBackend(ArduinoBackend):
    """
    Backend for firmware that speaks v2 of the serial protocol.

    This supports the whole `ArduinoBackend` contract. Where the contract leaves
    the behavior up to the backend:

    - The motor and laser are independent, so a fire can overlap a movement.
    - `stop_motor` and `stop_laser` stop whatever is in progress immediately.
    - A `fire` issued while the laser is busy is refused with `FailReason.BUSY`,
      and does not affect the fire in progress.
    - A failed connection is retried for as long as it is open, unless the
      arduino speaks another version of the protocol.

    A movement only continues while `update` is called. If the app freezes, the
    arduino stops the motor after half a second.
    """

    _port_name: str | None
    """
    Name of the open port, or `None` if no connection is open.
    """

    _port: Port | None
    """
    The port itself, or `None` while waiting to reconnect.
    """

    _session: Session | None
    """
    State of the protocol. Set exactly while a connection is open.
    """

    _reconnect_at: float
    """
    When to open the port again. Only meaningful while `_port` is `None`.
    """

    _cmd_ids: Iterator[int]
    """
    Source of command ids. These keep increasing across connections.
    """

    _subscribers: list[Callable[[ArduinoEvent], None]]

    _connection: axon.Atom[ConnectionState]
    _motor_state: axon.Atom[MotorState]
    _laser_state: axon.Atom[LaserState]
    _position: axon.Atom[tuple[int, int] | None]
    _limits: axon.Atom[StageLimit | None]

    def __init__(self) -> None:
        self._port_name = None
        self._port = None
        self._session = None
        self._reconnect_at = 0.0
        self._cmd_ids = itertools.count(1)
        self._subscribers = []
        self._connection = axon.Atom(ConnectionState.DISCONNECTED)
        self._motor_state = axon.Atom(MotorState.IDLE)
        self._laser_state = axon.Atom(LaserState.IDLE)
        self._position = axon.Atom[tuple[int, int] | None](None)
        self._limits = axon.Atom[StageLimit | None](None)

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
        if self._session is not None:
            raise RuntimeError("a connection is already open")

        self._port_name = port
        self._connect(port)

    @override
    def close(self) -> None:
        # no-op if closed
        session = self._session
        if session is None:
            return

        # leave the stage and laser idle
        session.shutdown()
        self._write_output(session)
        if self._port is not None:
            self._port.close()

        # forget the connection first, so that subscribers see it closed
        self._port_name = None
        self._port = None
        self._session = None
        self._mirror(session, ConnectionState.DISCONNECTED)
        self._deliver(session.take_events())

    @override
    def update(self) -> None:
        session = self._session
        if session is None or self._port_name is None:
            return

        # try again after a failure
        if self._port is None:
            if session.recoverable and time.monotonic() >= self._reconnect_at:
                # refusals since the last update belong to the old session
                self._connect(self._port_name)
            self._deliver(session.take_events())
            return

        # take in everything that arrived before looking at the clock, so that
        # a slow frame is not mistaken for a silent arduino
        for event in self._port.take_events():
            match event:
                case PortOpened():
                    session.port_opened(time.monotonic())
                case PortFailed(why=why):
                    session.fail(why)
                case Received(message=message, at=at):
                    session.receive(message, at)
        session.tick(time.monotonic())
        self._write_output(session)

        # let go of a dead port
        if session.connection is ConnectionState.FAILED:
            self._port.close()
            self._port = None
            self._reconnect_at = time.monotonic() + _RECONNECT_SECONDS

        self._mirror(session, session.connection)
        self._deliver(session.take_events())

    #
    # system state
    #

    @override
    def connection(self) -> axon.Atom[ConnectionState]:
        return self._connection

    @override
    def position(self) -> axon.Atom[tuple[int, int] | None]:
        return self._position

    @override
    def limits(self) -> axon.Atom[StageLimit | None]:
        return self._limits

    #
    # emit events
    #

    @override
    def subscribe_events(
        self, cb: Callable[[ArduinoEvent], None]
    ) -> Callable[[], None]:
        self._subscribers.append(cb)

        def unsubscribe() -> None:
            if cb in self._subscribers:
                self._subscribers.remove(cb)

        return unsubscribe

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
        return self._require_session().motor_busy()

    @override
    def laser_busy(self) -> bool:
        return self._require_session().laser_busy()

    #
    # stop
    #

    @override
    def stop_motor(self) -> None:
        self._stop(StopTarget.MOTOR)

    @override
    def stop_laser(self) -> None:
        self._stop(StopTarget.LASER)

    @override
    def stop(self) -> None:
        self._stop(StopTarget.ALL)

    #
    # commands
    #

    @override
    def jog(self, xdir: XDirection, ydir: YDirection, speed: MoveSpeed) -> int:
        session = self._require_session()
        check_directions(xdir, ydir)

        cmd_id = session.jog(xdir, ydir, speed, time.monotonic())
        self._write_output(session)
        return cmd_id

    @override
    def move(
        self,
        xdir: XDirection,
        ydir: YDirection,
        steps: int,
        speed: MoveSpeed,
    ) -> int:
        session = self._require_session()
        check_directions(xdir, ydir)
        if steps < 1:
            raise ValueError(f"steps must be at least 1, got {steps}")

        cmd_id = session.move(xdir, ydir, steps, speed, time.monotonic())
        self._write_output(session)
        return cmd_id

    @override
    def fire(self, duration: int) -> int:
        session = self._require_session()
        if duration < 1:
            raise ValueError(f"duration must be at least 1, got {duration}")

        cmd_id = session.fire(duration, time.monotonic())
        self._write_output(session)
        return cmd_id

    #
    # internal
    #

    def _require_session(self) -> Session:
        """
        The session of the open connection. Raises `RuntimeError` if no
        connection is open.
        """
        if self._session is None:
            raise RuntimeError("no connection is open")
        return self._session

    def _connect(self, port: str) -> None:
        """
        Start opening the port.
        """
        self._port = Port(port)
        self._session = Session(time.monotonic(), self._cmd_ids)
        self._mirror(self._session, self._session.connection)

    def _stop(self, target: StopTarget) -> None:
        session = self._require_session()
        session.stop(target, time.monotonic())
        self._write_output(session)

    def _write_output(self, session: Session) -> None:
        """
        Write what the session has to send. If the port was lost, the session
        fails, which the next update picks up.
        """
        if self._port is None:
            return
        try:
            for data in session.take_output():
                self._port.write(data)
        except OSError as e:
            session.fail(str(e))
        if session.take_reset_request():
            self._port.reset_board()

    def _mirror(self, session: Session, connection: ConnectionState) -> None:
        """
        Publish the session's state.
        """
        self._motor_state.value = session.motor_state
        self._laser_state.value = session.laser_state
        self._position.value = session.position
        self._limits.value = session.limits
        self._connection.value = connection

    def _deliver(self, events: list[ArduinoEvent]) -> None:
        """
        Pass events to every subscriber.
        """
        for event in events:
            for cb in list(self._subscribers):
                cb(event)
