"""``serve``: run ``tick`` every few seconds until stopped; the loop ``carry`` shares."""
import codecs
import json
import os
import signal
import sys
import time

from . import delivery, errors

DEFAULT_EVERY = 10.0
MAX_EVERY = 86400.0
SLICE = 0.2  # longest sleep between looks at the stop flag


def _line(stream, encoder, obj):
    line = json.dumps(obj) + "\n"
    if encoder is not None:
        line = encoder.encode(line)
    try:
        if stream.write(line) != len(line):
            raise BrokenPipeError("incomplete report")
        stream.flush()  # a reader must see the line while serve keeps running
    except BlockingIOError as exc:
        raise BrokenPipeError("blocked report") from exc


def serve(store, every, out, program):
    """Tick now and then ``every`` seconds after each tick ends; return the exit code.

    A line is printed for a tick only when it added events, so a hand-over by
    time (no attempt) is reported too.
    """
    def step(stop):
        result, events = delivery.tick_with_events(store, program, stop)
        if events:
            return {"ok": True, "attempts": result["attempts"], "events": events}
        return None

    return loop(every, out, step)


def loop(every, out, step):
    """Call ``step(stop)`` now and then ``every`` seconds after each call ends.

    ``step`` returns the object to print as one line, or ``None`` for nothing;
    ``stop()`` tells it that a signal has asked the loop to end. A step that
    raises is shown on stderr like any other failure and the loop goes on: one
    unreadable state file must not silently stop time limits from being
    applied. SIGTERM ends with 0 and SIGINT with 130. The handler only stores
    the code in a plain variable (no lock, so it cannot deadlock against the
    thread it interrupts, and it does not raise, so a step is never cut inside
    a transaction); the loop sleeps in short slices and looks at it.
    """
    # With -u, TextIOWrapper can hide a raw short write. Check the bytes
    # directly, keeping one encoder for the stream so a BOM appears only once.
    stream = getattr(out, "buffer", out)
    encoder = None
    if stream is not out:
        encoder = codecs.getincrementalencoder(out.encoding)(out.errors)
    code = []

    def on_signal(signum, _frame):
        if not code:
            code.append(0 if signum == signal.SIGTERM else 130)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    while not code:
        try:
            line = step(lambda: bool(code))
            if line is not None:
                _line(stream, encoder, line)
        except BrokenPipeError:
            if out is sys.stdout:
                # Python retries buffered output at shutdown, overriding exit 1 on failure.
                with open(os.devnull, "wb") as sink:
                    os.dup2(sink.fileno(), out.fileno())
            return 1  # the report could not be written
        except Exception as exc:  # never a traceback, never stop the loop
            sys.stderr.write(json.dumps(errors.shown(exc)) + "\n")
            sys.stderr.flush()
        until = time.monotonic() + every
        while not code and time.monotonic() < until:
            time.sleep(min(SLICE, max(0.0, until - time.monotonic())))
    return code[0]
