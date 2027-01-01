"""The clock, and RFC 3339 times in UTC.

``BIANOR_WAKE_NOW`` is the one clock seam: it freezes the clock of a process.
Real elapsed time (``wait --timeout``, the wake command's limit) never
consults it.
"""
import os
import re
import sys
from datetime import datetime, timedelta, timezone

from .errors import UsageError

_RFC3339 = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]+))?(?:([Zz])|([+-])([0-9]{2}):([0-9]{2}))"
)


class _PreciseTime(datetime):
    """Keep digits beyond datetime precision for ordering parsed timestamps."""
    __slots__ = ("tail",)

    def __add__(self, delta):
        result = super().__add__(delta)
        if result is not NotImplemented and delta == timedelta(0):
            result.tail = getattr(self, "tail", "")
        return result

    __radd__ = __add__

    def __sub__(self, other):
        result = super().__sub__(other)
        if isinstance(other, timedelta) and other == timedelta(0):
            result.tail = getattr(self, "tail", "")
        return result

    def astimezone(self, tz=None):
        result = super().astimezone(tz)
        result.tail = getattr(self, "tail", "")
        return result

    def replace(self, *args, **kwargs):
        result = super().replace(*args, **kwargs)
        # Datetime equality alone can ignore changes to the timezone or fold.
        same_zone = result.tzinfo is self.tzinfo or (
            isinstance(self.tzinfo, timezone)
            and isinstance(result.tzinfo, timezone)
            and result.tzinfo == self.tzinfo
        )
        if same_zone and result.fold == self.fold and result == self:
            result.tail = getattr(self, "tail", "")
        return result

    def __copy__(self):
        return self.replace()

    def __deepcopy__(self, memo):
        # Parsed timestamps use immutable UTC and a string tail.
        return self.__copy__()


def order_key(moment):
    """Compare UTC datetimes, breaking ties by their remaining decimal digits."""
    return moment, getattr(moment, "tail", "")


def whole_seconds(start, end):
    """Round the interval down to whole seconds, including sub-microsecond digits."""
    delta = end - start
    # Datetime subtraction ignores offset changes when tzinfo is shared.
    if start.tzinfo is end.tzinfo and start.tzinfo is not None:
        start_offset, end_offset = start.utcoffset(), end.utcoffset()
        if start_offset != end_offset:
            delta += start_offset - end_offset
    seconds = delta // timedelta(seconds=1)
    # Only an exact second at datetime precision can lose a second to the tail.
    if delta.microseconds == 0 and order_key(end)[1] < order_key(start)[1]:
        seconds -= 1
    return seconds


def parse(text):
    """Return the UTC instant of an RFC 3339 string; ``ValueError`` if invalid."""
    m = _RFC3339.fullmatch(text)
    if not m:
        raise ValueError("not an RFC 3339 time: %r" % text)
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    fraction = m.group(7) or ""
    micro = int(fraction[:6].ljust(6, "0"))
    # With trailing zeroes removed, lexical order matches decimal order.
    tail = fraction[6:].rstrip("0")
    offset = timedelta(0)
    if m.group(9):
        oh, om = int(m.group(10)), int(m.group(11))
        if oh > 23 or om > 59:
            raise ValueError("bad UTC offset in %r" % text)
        offset = timedelta(hours=oh, minutes=om)
        if m.group(9) == "-":
            offset = -offset
    try:
        cls = _PreciseTime if tail else datetime
        local = cls(year, month, day, hour, minute, second, micro, tzinfo=timezone(offset))
        utc = local.astimezone(timezone.utc)
        if tail:
            utc.tail = tail
        return utc
    except (ValueError, OverflowError):
        raise ValueError("not an RFC 3339 time: %r" % text)


def format(moment):
    """Render an instant as RFC 3339 UTC, with fractions only when present."""
    moment = moment.astimezone(timezone.utc)
    stamp = "%04d-%s" % (moment.year, moment.strftime("%m-%dT%H:%M:%S"))
    tail = getattr(moment, "tail", "")
    # Exchange budgets only six fractional digits per envelope timestamp
    # (envelope.LONGEST_TIME). It uses the same formatter as local events
    # without passing a precision, so limit only direct exchange calls.
    if tail and sys._getframe(1).f_globals.get("__name__") == __package__ + ".exchange":
        tail = ""
    if moment.microsecond or tail:
        stamp += (".%06d%s" % (moment.microsecond, tail)).rstrip("0")
    return stamp + "Z"


def now():
    """The current instant: frozen by ``BIANOR_WAKE_NOW``, else the system clock.

    The system clock is cut to whole seconds so that a fresh request shows its
    full limit rather than one second less.
    """
    frozen = os.environ.get("BIANOR_WAKE_NOW")
    if frozen is not None:
        try:
            return parse(frozen)
        except ValueError:
            raise UsageError("BIANOR_WAKE_NOW is not an RFC 3339 time: %r" % frozen)
    return datetime.now(timezone.utc).replace(microsecond=0)
