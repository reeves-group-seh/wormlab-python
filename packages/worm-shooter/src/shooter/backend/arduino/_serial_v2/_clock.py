# std
from collections import deque
from dataclasses import dataclass

# relative
from ._protocol import U32_RANGE

#
# private constants
#

_HISTORY_SECONDS: float = 60.0
"""
How long samples are kept. This should be long enough that the start of an
ordinary jog or fire can still be converted with a sample taken near it.
"""

_MAX_DRIFT: float = 0.005
"""
Assumed worst-case rate error of the Arduino's clock relative to the host's.
"""


#
# helper classes
#


@dataclass(frozen=True, kw_only=True)
class _Sample:
    """
    One matching pair of device and host times.
    """

    ts: int
    """
    Device time in milliseconds.
    """

    host: float
    """
    Host time in seconds.
    """

    uncertainty: float
    """
    How far `host` can be off, in seconds.
    """


#
# public classes
#


class DeviceClock:
    """
    Converts device times to host times, using ping round trips as samples.
    """

    _samples: deque[_Sample]

    def __init__(self) -> None:
        self._samples = deque()

    def add_sample(self, *, sent: float, received: float, ts: int) -> None:
        """
        Record a round trip.

        :param sent:
            Host time in seconds at which the ping was sent.

        :param received:
            Host time in seconds at which the reply arrived.

        :param ts:
            Device time in milliseconds at which the device replied.
        """
        # add new sample
        self._samples.append(
            _Sample(
                ts=ts,
                host=(sent + received) / 2.0,
                uncertainty=(received - sent) / 2.0,
            )
        )

        # remove old samples
        while received - self._samples[0].host > _HISTORY_SECONDS:
            self._samples.popleft()

    def to_host(self, ts: int) -> float:
        """
        Convert a device time in milliseconds to host time in seconds.

        :raises RuntimeError:
            If there are no samples yet.
        """
        # must have samples to calculate
        if not self._samples:
            raise RuntimeError("the clock has no samples")

        # grab best timestamp
        best = min(
            self._samples,
            # score timstamp based on uncertanty and how long ago it was taken
            key=lambda s: s.uncertainty + _MAX_DRIFT * abs(_seconds_between(s.ts, ts)),
        )
        return best.host + _seconds_between(best.ts, ts)


#
# helper functions
#


def _seconds_between(start: int, end: int) -> float:
    """
    Signed time from one Arduino time to another, taking the shorter way around
    when the device's counter has wrapped.
    """
    half = U32_RANGE // 2
    return ((end - start + half) % U32_RANGE - half) / 1000.0
