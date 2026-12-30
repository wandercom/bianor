"""The life of a request, as functions over a request dict and a time.

An addressee is a local bot's name or ``BOT@NODE`` for a bot on another
machine. The rules below do not tell them apart: an answer that arrives from
another machine goes through the same ``ack``, ``decline`` and ``done`` as a
local one, with ``BOT@NODE`` as the bot.

No file or process code lives here. Every function mutates the request it is
given and returns the events to append to the log. Refusals are returned as
values (``{"ok": False, "reason": ...}``), never raised.

A request is addressed to ``to[idx]``. Each time it becomes addressed to a bot
a *turn* starts: a new entry in ``holders``, a fresh limit (``ack_by``) and a
zero count of failed wake attempts.
"""
import secrets
from datetime import timedelta

from . import clock
from .errors import UsageError

SENT, DELIVERED, ACKNOWLEDGED, DONE, UNCLAIMED = (
    "sent", "delivered", "acknowledged", "done", "unclaimed")
OPEN_STATES = (SENT, DELIVERED, ACKNOWLEDGED)
MAX_WAKE_ATTEMPTS = 3
# A claim is real elapsed time: the wake command gets 30 s, so a claim older
# than that plus a margin belongs to a tick that died. See docs/WAKE.md.
CLAIM_STALE_SECONDS = 45


def _stamp(now, seconds=0):
    """Whole-second offsets leave the fractional digits of the UTC clock intact."""
    _, tail = clock.order_key(now)
    moment = now + timedelta(seconds=seconds) if seconds else now
    stamp = clock.format(moment)
    if not tail:
        return stamp
    return "%s.%06d%sZ" % (stamp[:19], moment.microsecond, tail)


def _event(now, rid, kind, bot, detail=None):
    return {"at": _stamp(now), "request": rid, "kind": kind, "bot": bot, "detail": detail}


event = _event  # for the modules that log what happens to mail


def fresh_id(requests):
    """A request id that none of ``requests`` has."""
    taken = {r["id"] for r in requests}
    rid = "r-" + secrets.token_hex(5)
    while rid in taken:
        rid = "r-" + secrets.token_hex(5)
    return rid


def holder(req):
    """The bot of the latest turn (the finisher once the request is done)."""
    return req["holders"][-1]["bot"]


def new_request(rid, key, sender, to, subject, body, ack_within, escalate, now):
    """Create a request addressed to ``to[0]``; returns ``(request, events)``."""
    req = {
        "id": rid, "key": key, "from": sender, "to": list(to), "subject": subject,
        "body": body, "ack_within": ack_within, "escalate": escalate,
        "created": _stamp(now), "state": SENT, "idx": 0, "ack_by": None,
        "holders": [], "result": None, "attempts": 0, "claim": None,
    }
    _begin_turn(req, 0, now)
    return req, [_event(now, rid, "sent", to[0])]


def received(rid, sender, bot, subject, body, ack_by, origin, now):
    """A request that came from another machine; returns ``(request, events)``.

    It is for one local bot and has no escalation: the machine that sent it
    stays in charge of handing it on. Its limit is the sender's ``ack_by``, not
    a fresh one, so a copy that arrives after that limit is ``unclaimed`` at
    once and is never delivered. ``origin`` says where it came from; it also
    keeps the copy out of ``needs_person``. It has no duplicate key: only a
    ``send`` typed here can be a duplicate of another.
    """
    left = max(0, int((clock.parse(ack_by) - now).total_seconds()))
    req, events = new_request(rid, None, sender, [bot], subject, body, left, None, now)
    req["ack_by"], req["origin"] = ack_by, origin
    return req, events + apply_due(req, now)


def _begin_turn(req, idx, now):
    try:
        deadline = _stamp(now, req["ack_within"])
    except OverflowError:
        raise UsageError("acknowledgement deadline exceeds the supported date range") from None
    req.update(idx=idx, state=SENT, attempts=0, claim=None,
               ack_by=deadline)
    req["holders"].append({"bot": req["to"][idx], "from": _stamp(now),
                           "until": None, "outcome": None})


def _pass_on(req, now, outcome, detail):
    """End the current turn with ``outcome`` and address the next bot, if any."""
    rid, who = req["id"], holder(req)
    turn = req["holders"][-1]
    events = [_event(now, rid, outcome, who, detail)]
    nxt = req["idx"] + 1
    if nxt < len(req["to"]):
        _begin_turn(req, nxt, now)
        events.append(_event(now, rid, "handed-on", req["to"][nxt], "after %s by %s" % (outcome, who)))
    else:
        req.update(state=UNCLAIMED, ack_by=None, claim=None)
        events.append(_event(now, rid, "unclaimed", None, "escalate: %s" % req["escalate"]))
    turn["until"], turn["outcome"] = _stamp(now), outcome
    return events


def apply_due(req, now):
    """Hand the request on if its limit has passed unacknowledged.

    Acknowledged, done and unclaimed requests are never handed on by time.
    """
    if (req["state"] in (SENT, DELIVERED)
            and clock.order_key(now) > clock.order_key(clock.parse(req["ack_by"]))):
        return _pass_on(req, now, "timed-out", "no ack by %s" % req["ack_by"])
    return []


def _refuse(req, bot):
    """The refusal for a bot that may not act on ``req`` now, else ``None``."""
    if req["state"] == UNCLAIMED:
        return {"ok": False, "reason": "not-addressee", "to": None}
    current = holder(req)
    if bot != current:
        return {"ok": False, "reason": "not-addressee", "to": current}
    if req["state"] == DONE:
        return {"ok": False, "reason": "closed"}
    return None


def ack(req, bot, now):
    """``bot`` takes the request. Idempotent for the holder."""
    events = apply_due(req, now)
    refusal = _refuse(req, bot)
    if refusal:
        return refusal, events
    if req["state"] != ACKNOWLEDGED:
        req.update(state=ACKNOWLEDGED, ack_by=None, claim=None)
        req["holders"][-1]["outcome"] = "acknowledged"
        events.append(_event(now, req["id"], "acknowledged", bot))
    return {"ok": True, "request": req["id"], "state": ACKNOWLEDGED, "to": bot}, events


def decline(req, bot, reason, now):
    """``bot`` refuses the request (even after ack); it goes to the next bot."""
    events = apply_due(req, now)
    refusal = _refuse(req, bot)
    if refusal:
        return refusal, events
    events += _pass_on(req, now, "declined", reason)
    to = None if req["state"] == UNCLAIMED else holder(req)
    return {"ok": True, "request": req["id"], "state": req["state"], "to": to}, events


def done(req, bot, result, now):
    """``bot`` finishes an acknowledged request."""
    events = apply_due(req, now)
    refusal = _refuse(req, bot)
    if refusal:
        return refusal, events
    if req["state"] != ACKNOWLEDGED:
        return {"ok": False, "reason": "not-acknowledged"}, events
    turn = req["holders"][-1]
    turn["until"], turn["outcome"] = _stamp(now), "done"
    req.update(state=DONE, result=result, ack_by=None, claim=None)
    events.append(_event(now, req["id"], "done", bot, result))
    return {"ok": True, "request": req["id"], "state": DONE, "to": bot}, events


def mark_delivered(req, now):
    """A ``wait`` is about to print this request."""
    req["state"] = DELIVERED
    return [_event(now, req["id"], "delivered", holder(req), "printed by wait")]


def wake_due(req, registry):
    """The wake command to run for ``req`` now, or ``None``."""
    if req["state"] != SENT:
        return None
    entry = registry.get(holder(req))
    return entry["argv"] if entry and entry["wake"] == "command" else None


def expire_stale_claim(req, now, real_now):
    """Count a claim whose tick died as one failed attempt, so it cannot wedge."""
    claim = req["claim"]
    if not claim or real_now - claim["real"] < CLAIM_STALE_SECONDS:
        return []
    req["claim"] = None
    return _fail(req, now, "wake attempt abandoned (its tick died)")


def claim_attempt(req, token, real_now):
    """Reserve the one wake attempt so a concurrent tick skips this request."""
    req["claim"] = {"token": token, "turn": len(req["holders"]), "real": real_now}


def settle_attempt(req, token, ok, detail, now):
    """Apply a finished wake attempt if it still makes sense.

    It does when the claim is still ours and the request is still ``sent`` in
    the same turn; otherwise whatever happened meanwhile stands.
    """
    claim = req["claim"]
    if not claim or claim["token"] != token:
        return []
    req["claim"] = None
    if req["state"] != SENT or claim["turn"] != len(req["holders"]):
        return []
    if ok:
        req["state"] = DELIVERED
        return [_event(now, req["id"], "delivered", holder(req), "wake command exited 0")]
    return _fail(req, now, detail)


def _fail(req, now, detail):
    req["attempts"] += 1
    events = [_event(now, req["id"], "wake-attempt-failed", holder(req), detail)]
    if req["attempts"] >= MAX_WAKE_ATTEMPTS:
        events += _pass_on(req, now, "wake-failed", detail)
    return events


def view(req):
    """The ``request`` object that ``status`` prints."""
    lost = req["state"] == UNCLAIMED
    shown = {
        "id": req["id"], "from": req["from"], "subject": req["subject"],
        "state": req["state"], "to": None if lost else holder(req),
        "then": [] if lost else req["to"][req["idx"] + 1:],
        "ack_by": req["ack_by"], "holders": [dict(h) for h in req["holders"]],
        "result": req["result"], "escalate": req["escalate"],
        "body": req["body"], "ack_within": req["ack_within"], "created": req["created"],
    }
    if "origin" in req:
        shown["origin"] = {"node": req["origin"]["node"], "request": req["origin"]["request"]}
    return shown
