"""The clock, and RFC 3339 times in UTC.

``BIANOR_WAKE_NOW`` is the one clock seam: it freezes the clock of a process.
Real elapsed time (``wait --timeout``, the wake command's limit) never
consults it.
"""
import os
import re
from datetime import datetime, timedelta, timezone

from .errors import UsageError

_RFC3339 = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]+))?(?:([Zz])|([+-])([0-9]{2}):([0-9]{2}))"
)


def parse(text):
    """Return the UTC instant of an RFC 3339 string; ``ValueError`` if invalid."""
    m = _RFC3339.fullmatch(text)
    if not m:
        raise ValueError("not an RFC 3339 time: %r" % text)
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    micro = int((m.group(7) or "0")[:6].ljust(6, "0"))
    offset = timedelta(0)
    if m.group(9):
        oh, om = int(m.group(10)), int(m.group(11))
        if oh > 23 or om > 59:
            raise ValueError("bad UTC offset in %r" % text)
        offset = timedelta(hours=oh, minutes=om)
        if m.group(9) == "-":
            offset = -offset
    try:
        local = datetime(year, month, day, hour, minute, second, micro, tzinfo=timezone(offset))
        return local.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("not an RFC 3339 time: %r" % text)


def format(moment):
    """Render an instant as RFC 3339 UTC, with fractions only when present."""
    moment = moment.astimezone(timezone.utc)
    stamp = "%04d-%s" % (moment.year, moment.strftime("%m-%dT%H:%M:%S"))
    if moment.microsecond:
        stamp += (".%06d" % moment.microsecond).rstrip("0")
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
