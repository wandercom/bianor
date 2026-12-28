"""``serve``: run ``tick`` every few seconds until stopped."""
import json
import signal
import sys
import time

from . import delivery

DEFAULT_EVERY = 10.0
MAX_EVERY = 86400.0
SLICE = 0.2  # longest sleep between looks at the stop flag


def _line(out, obj):
    out.write(json.dumps(obj) + "\n")
    out.flush()  # a reader on a pipe must see the line while serve keeps running


def serve(store, every, out, program):
    """Tick now and then ``every`` seconds after each tick ends; return the exit code.

    A line is printed for a tick only when it added events, so a hand-over by
    time (no attempt) is reported too. A tick that raises is shown on stderr
    like any other failure and the loop goes on: one unreadable state file must
    not silently stop time limits from being applied. SIGTERM ends with 0 and
    SIGINT with 130. The handler only stores the code in a plain variable (no
    lock, so it cannot deadlock against the thread it interrupts, and it does
    not raise, so a tick is never cut inside a transaction); the loop sleeps in
    short slices and looks at it.
    """
    code = []

    def on_signal(signum, _frame):
        if not code:
            code.append(0 if signum == signal.SIGTERM else 130)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    while not code:
        try:
            result, events = delivery.tick_with_events(
                store, program, lambda: bool(code))
            if events:
                _line(out, {"ok": True, "attempts": result["attempts"], "events": events})
        except BrokenPipeError:
            return 1  # nobody reads our output any more
        except Exception as exc:  # never a traceback, never stop the loop
            sys.stderr.write(json.dumps({"error": "internal", "message": "%s: %s" % (
                type(exc).__name__, exc)}) + "\n")
            sys.stderr.flush()
        until = time.monotonic() + every
        while not code and time.monotonic() < until:
            time.sleep(min(SLICE, max(0.0, until - time.monotonic())))
    return code[0]
