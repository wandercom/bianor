"""Commands that only touch state. Each returns the JSON object to print."""
import hashlib
import json
import secrets

from . import clock, lifecycle


def _due_all(data, now):
    """Apply every hand-over that is due; every reader does this first."""
    for req in data["requests"]:
        data["events"].extend(lifecycle.apply_due(req, now))


def find(data, rid):
    """The request with id ``rid``, or ``None``."""
    for req in data["requests"]:
        if req["id"] == rid:
            return req
    return None


def register(store, bot, wake, argv):
    with store.transaction() as data:
        data["bots"][bot] = {"wake": wake, "argv": argv}
    return {"ok": True, "bot": bot, "wake": wake}


def bots(store):
    with store.transaction() as data:
        listing = [{"bot": name, "wake": e["wake"], "argv": e["argv"]}
                   for name, e in sorted(data["bots"].items())]
    return {"ok": True, "bots": listing}


def send(store, sender, to, subject, body, ack_within, escalate):
    key = hashlib.sha256(json.dumps([sender, to, subject, body]).encode("utf-8")).hexdigest()
    with store.transaction() as data:
        now = clock.now()  # judged while the lock is held
        _due_all(data, now)
        for name in to:
            if name not in data["bots"]:
                return {"ok": False, "reason": "unknown-bot", "bot": name}
        for req in data["requests"]:
            if req["key"] == key and req["state"] in lifecycle.OPEN_STATES:
                return {"ok": True, "request": req["id"], "to": lifecycle.holder(req),
                        "ack_by": req["ack_by"], "duplicate": True}
        taken = {r["id"] for r in data["requests"]}
        rid = "r-" + secrets.token_hex(5)
        while rid in taken:
            rid = "r-" + secrets.token_hex(5)
        req, events = lifecycle.new_request(
            rid, key, sender, to, subject, body, ack_within, escalate, now)
        data["requests"].append(req)
        data["events"].extend(events)
        return {"ok": True, "request": rid, "to": to[0], "ack_by": req["ack_by"],
                "duplicate": False}


def _act(store, rid, operation, *args):
    with store.transaction() as data:
        now = clock.now()
        _due_all(data, now)  # also hands on requests other than this one
        req = find(data, rid)
        if req is None:
            return {"ok": False, "reason": "unknown-request"}
        reply, events = operation(req, *args, now)
        data["events"].extend(events)
        return reply


def ack(store, rid, bot):
    return _act(store, rid, lifecycle.ack, bot)


def decline(store, rid, bot, reason):
    return _act(store, rid, lifecycle.decline, bot, reason)


def done(store, rid, bot, result):
    return _act(store, rid, lifecycle.done, bot, result)


def status(store, rid):
    with store.transaction() as data:
        now = clock.now()
        _due_all(data, now)
        if rid is not None:
            req = find(data, rid)
            if req is None:
                return {"ok": False, "reason": "unknown-request"}
            return {"ok": True, "request": lifecycle.view(req)}
        return {
            "ok": True,
            "open": [lifecycle.view(r) for r in data["requests"]
                     if r["state"] in lifecycle.OPEN_STATES],
            "needs_person": [lifecycle.view(r) for r in data["requests"]
                             if r["state"] == lifecycle.UNCLAIMED],
        }


def log(store, rid):
    with store.transaction() as data:
        now = clock.now()
        _due_all(data, now)
        if rid is not None and find(data, rid) is None:
            return {"ok": False, "reason": "unknown-request"}
        return {"ok": True, "events": [e for e in data["events"]
                                       if rid is None or e["request"] == rid]}
