"""Getting a request into a session: ``wait`` (listener) and ``tick`` (command)."""
import io
import secrets
import time
from contextlib import contextmanager

from . import clock, commands, lifecycle, runner, text
from .errors import UsageError

POLL_SECONDS = 0.2


def wait(store, bot, timeout, out, program):
    """Block until a request is addressed to ``bot``; print it; return 0 (3 on timeout).

    Delivery is at-least-once in the sense that a request is *marked* delivered
    first, under the lock, and printed after the lock is released, so a slow or
    stalled reader can never block other commands, and two waits never print
    the same request. If the process dies between the two, the log shows
    ``delivered`` and the running limit still hands the request on.
    """
    with store.transaction() as data:
        if bot not in data["bots"]:
            raise UsageError("bot %r is not registered" % bot)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        batch = []
        encoding_error = None
        with store.transaction() as data:
            now = clock.now()
            for req in data["requests"]:
                data["events"].extend(lifecycle.apply_due(req, now))
            for req in data["requests"]:
                if req["state"] == lifecycle.SENT and req["claim"]:
                    # a wake command is running for it (or its tick died)
                    data["events"].extend(lifecycle.expire_stale_claim(req, now, time.time()))
                if (req["state"] == lifecycle.SENT and not req["claim"]
                        and lifecycle.holder(req) == bot):
                    batch.append(req)
            if batch:
                blocks = [text.render(req, bot, now, program, store.root) for req in batch]
                try:
                    payload = "\n".join(blocks).encode("utf-8")
                except UnicodeEncodeError as exc:
                    # Commit overdue handoffs and stale claim updates before raising.
                    encoding_error = exc
                else:
                    for req in batch:
                        data["events"].extend(lifecycle.mark_delivered(req, now))
        if encoding_error is not None:
            raise encoding_error
        if batch:
            _write_all(out, payload)
            return 0
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                return 3
            time.sleep(min(POLL_SECONDS, left))
        else:
            time.sleep(POLL_SECONDS)


def _write_all(out, payload):
    if isinstance(out, io.BufferedWriter):
        # Keep the payload out of Python's shutdown flush. Retrying a blocked
        # flush there would replace the CLI's failure status with exit 120.
        out.flush()
        out = out.raw
    remaining = memoryview(payload)
    while remaining:
        written = out.write(remaining)
        # Unbuffered nonblocking stdout returns None when it would block.
        if written is None or written <= 0:
            raise OSError("listener output made no progress")
        remaining = remaining[written:]
    out.flush()


@contextmanager
def _recorded(store, sink):
    """A transaction that also appends to ``sink`` the events its block added."""
    with store.transaction() as data:
        start = len(data["events"])
        yield data
        sink.extend(data["events"][start:])


def tick(store, program):
    """Hand on what is due, then make at most one wake attempt per request."""
    return tick_with_events(store, program)[0]


def tick_with_events(store, program, stop=None):
    """Like ``tick``; also returns the events this tick added, oldest first.

    ``serve`` decides "changed" from the events: a hand-over by time has no
    attempt, and it is exactly what serve exists to apply. ``stop``, if given,
    is checked between attempts and again after saving each claim. Shutdown
    does not interrupt a running command. The runner's 30-second timeout
    still applies.
    """
    added = []
    with _recorded(store, added) as data:
        now = clock.now()
        commands._due_all(data, now)
        candidates = [r["id"] for r in data["requests"]
                      if lifecycle.wake_due(r, data["bots"])]
    attempts = []
    for rid in candidates:
        if stop is not None and stop():
            break
        outcome = _attempt(store, rid, added, program, stop)
        if outcome:
            attempts.append(outcome)
    with _recorded(store, added) as data:
        commands._due_all(data, clock.now())
    return {"ok": True, "attempts": attempts}, added


def _attempt(store, rid, added, program, stop):
    """Claim, run and settle one wake attempt; the lock is not held while it runs."""
    token = secrets.token_hex(8)
    with _recorded(store, added) as data:
        now = clock.now()
        commands._due_all(data, now)
        req = commands.find(data, rid)
        if req is None:
            return None
        if req["claim"]:
            turn = len(req["holders"])
            data["events"].extend(lifecycle.expire_stale_claim(req, now, time.time()))
            if len(req["holders"]) != turn:
                return None  # handed on by the third failure: next bot waits for a later tick
        argv = lifecycle.wake_due(req, data["bots"])
        if argv is None or req["claim"]:
            return None  # moved on meanwhile, or another tick is running it
        bot = lifecycle.holder(req)
        block = text.render(req, bot, now, program, store.root)
        lifecycle.claim_attempt(req, token, time.time())
    if stop is not None and stop():
        # Shutdown may have arrived while saving. Release only our own claim.
        with store.transaction() as data:
            req = commands.find(data, rid)
            if req is not None and req["claim"] and req["claim"]["token"] == token:
                req["claim"] = None
        return None
    ok, detail = runner.run(argv, block, rid, program, store.root)
    with _recorded(store, added) as data:
        now = clock.now()
        commands._due_all(data, now)
        req = commands.find(data, rid)
        data["events"].extend(lifecycle.settle_attempt(req, token, ok, detail, now))
    return {"request": rid, "bot": bot, "ok": ok, "detail": detail}
