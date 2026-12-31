"""``serve``: run ``tick`` every few seconds until stopped; the loop ``carry`` shares."""
import codecs
import io
import json
import os
import signal
import sys
import time
from contextlib import ExitStack

from . import delivery, errors

DEFAULT_EVERY = 10.0
MAX_EVERY = 86400.0
SLICE = 0.2  # longest sleep between looks at the stop flag


def _line(out, obj):
    line = json.dumps(obj) + "\n"
    stream = out
    try:
        # With -u the text wrapper can report success even when a nonblocking
        # FileIO writes only a prefix or returns None. Check its byte count.
        raw = getattr(out, "buffer", None)
        if isinstance(raw, io.FileIO) and not os.get_blocking(raw.fileno()):
            # Let the existing wrapper emit any initial BOM just once, even
            # when other CLI commands share stdout before or after serve.
            out.write("")
            out.flush()
            encoder = codecs.getincrementalencoder(out.encoding)(out.errors)
            encoder.encode("")
            line = encoder.encode(line)
            stream = raw
        if stream.write(line) != len(line):
            raise BrokenPipeError("incomplete report")
        stream.flush()  # a reader must see the line while serve keeps running
    except BlockingIOError as exc:
        raise BrokenPipeError("blocked report") from exc


def discard_stdout(out):
    if out is sys.stdout:
        # Python retries buffered output at shutdown, overriding exit 1 on failure.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), out.fileno())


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
    The caller's signal handlers are restored when the loop exits.
    """
    code = []

    def on_signal(signum, _frame):
        if not code:
            code.append(0 if signum == signal.SIGTERM else 130)

    with ExitStack() as restore:
        # Install SIGINT first and restore it last so Ctrl-C cannot
        # interrupt either change to the SIGTERM handler.
        for signum in (signal.SIGINT, signal.SIGTERM):
            restore.callback(signal.signal, signum, signal.getsignal(signum))
            signal.signal(signum, on_signal)

        while not code:
            try:
                line = step(lambda: bool(code))
                if line is not None:
                    _line(out, line)
            except BrokenPipeError:
                discard_stdout(out)
                return 1  # the report could not be written
            except Exception as exc:  # never a traceback, never stop the loop
                sys.stderr.write(json.dumps(errors.shown(exc)) + "\n")
                sys.stderr.flush()
            until = time.monotonic() + every
            while not code and time.monotonic() < until:
                time.sleep(min(SLICE, max(0.0, until - time.monotonic())))
    return code[0]
