# std
import contextlib
import logging
import time
from dataclasses import dataclass
from queue import Empty, SimpleQueue
from threading import Event, Thread

# pip
import serial

# relative
from ._protocol import (
    BAUD_RATE,
    DeviceMessage,
    FrameError,
    FrameSplitter,
    decode_message,
)

_log = logging.getLogger(__name__)

_READ_SECONDS: float = 0.05
"""
Longest time a read blocks, and so how quickly the thread notices a request.
"""

_WRITE_SECONDS: float = 0.1
"""
Longest time a write may block. Frames are tiny, so this is only reached when
the port is stuck.
"""

_RESET_SECONDS: float = 0.1
"""
How long DTR is held inactive to reset the board.
"""

_JOIN_SECONDS: float = 0.5
"""
How long closing waits for the thread. It is only exceeded by a port that is
blocked while opening, which then closes by itself whenever that ends.
"""


@dataclass(frozen=True, kw_only=True)
class PortOpened:
    """
    The port was opened, or the board was reset. Either way the board boots now.
    """


@dataclass(frozen=True, kw_only=True)
class PortFailed:
    """
    The port could not be opened or was lost. Nothing follows this.
    """

    why: str


@dataclass(frozen=True, kw_only=True)
class Received:
    """
    A message arrived.
    """

    message: DeviceMessage

    at: float
    """
    When it arrived, in seconds of `time.monotonic()`.
    """


type PortEvent = PortOpened | PortFailed | Received


class Port:
    """
    A serial port that is opened and read on a background thread.

    The thread exists so that arrival times do not depend on the frame rate, and
    so that a slow port does not freeze the app. It makes no decisions: it never
    sends anything on its own, as that would keep the stage moving even if the
    app had stopped responding.
    """

    _name: str
    _serial: serial.Serial | None
    """
    Set by the thread before it reports `PortOpened`.
    """

    _events: SimpleQueue[PortEvent]
    _closing: Event
    _resetting: Event
    _thread: Thread

    def __init__(self, name: str) -> None:
        """
        Start opening the port with the given name.
        """
        self._name = name
        self._serial = None
        self._events = SimpleQueue()
        self._closing = Event()
        self._resetting = Event()

        self._thread = Thread(target=self._run, name=f"arduino {name}", daemon=True)
        self._thread.start()

    def take_events(self) -> list[PortEvent]:
        """
        Everything that happened since the last call, in order.
        """
        events: list[PortEvent] = []
        with contextlib.suppress(Empty):
            while True:
                events.append(self._events.get_nowait())
        return events

    def write(self, data: bytes) -> None:
        """
        Write to the port, which must have been reported as opened.

        :raises OSError:
            If the port was lost. Includes `serial.SerialException`.
        """
        if self._serial is None:
            raise OSError("the port is not open")
        self._serial.write(data)

    def reset_board(self) -> None:
        """
        Reset the board. `PortOpened` is reported again once that is done.
        """
        self._resetting.set()

    def close(self) -> None:
        """
        Close the port, after everything written to it is sent.
        """
        self._closing.set()
        self._thread.join(_JOIN_SECONDS)

    def _run(self) -> None:
        """
        Body of the thread.
        """
        try:
            with serial.Serial(
                port=self._name,
                baudrate=BAUD_RATE,
                timeout=_READ_SECONDS,
                write_timeout=_WRITE_SECONDS,
                exclusive=True,
            ) as port:
                self._serial = port
                self._events.put(PortOpened())
                self._read(port)
        except (OSError, ValueError) as e:
            self._events.put(PortFailed(why=str(e)))

    def _read(self, port: serial.Serial) -> None:
        """
        Read from the open port until it is to be closed.
        """
        splitter = FrameSplitter()
        while not self._closing.is_set():
            if self._resetting.is_set():
                self._resetting.clear()
                port.dtr = False
                time.sleep(_RESET_SECONDS)
                port.reset_input_buffer()
                port.dtr = True
                splitter = FrameSplitter()
                self._events.put(PortOpened())

            data = port.read(max(1, port.in_waiting))
            at = time.monotonic()
            for frame in splitter.feed(data):
                try:
                    message = decode_message(frame)
                except FrameError as e:
                    # normal while booting. later on, the session notices the
                    # gap in the sequence numbers
                    _log.debug("ignoring a bad frame: %s", e)
                    continue
                self._events.put(Received(message=message, at=at))
        port.flush()
