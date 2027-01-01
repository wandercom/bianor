"""Commands that only touch state. Each returns the JSON object to print."""
import hashlib
import tempfile
from pathlib import Path
import json

from . import clock, envelope, exchange, lifecycle, text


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


def node(store, name):
    """Name this root once; the same name again is fine, another is refused."""
    with store.transaction() as data:
        current = data.get("node")
        if current is not None and current != name:
            return {"ok": False, "reason": "node-already-named", "node": current}
        data["node"] = name
    return {"ok": True, "node": name}


def peer(store, name, present):
    """Put ``name`` on the peer list or take it off; twice is the same as once."""
    with store.transaction() as data:
        if present and name == data.get("node"):
            return {"ok": False, "reason": "own-node"}
        names = set(data.get("peers", ()))
        if present:
            names.add(name)
        else:
            names.discard(name)
        if names or "peers" in data:
            data["peers"] = sorted(names)
        return {"ok": True, "peers": sorted(names)}


def peers(store):
    with store.transaction() as data:
        return {"ok": True, "node": data.get("node"), "peers": sorted(data.get("peers", ()))}


def _resolve(data, to):
    """Check a ``--to`` list entry by entry; ``(addressees, None)`` or ``(None, refusal)``.

    ``BOT@NODE`` with this root's own node name is the local ``BOT``. A bot on
    another node cannot be checked here; its own machine answers for it.
    """
    own, accepted, resolved = data.get("node"), exchange.peers(data), []
    for entry in to:
        bot, where = text.split_address(entry)
        if where is None or where == own:
            if bot not in data["bots"]:
                return None, {"ok": False, "reason": "unknown-bot", "bot": bot}
            resolved.append(bot)
        elif own is None:
            return None, {"ok": False, "reason": "no-node"}
        elif where not in accepted:
            return None, {"ok": False, "reason": "unknown-peer", "node": where}
        else:
            resolved.append(entry)
    return resolved, None


def send(store, sender, to, subject, body, ack_within, escalate):
    with store.transaction() as data:
        now = clock.now()  # judged while the lock is held
        _due_all(data, now)
        to, refusal = _resolve(data, to)
        if refusal:
            return refusal
        key = hashlib.sha256(json.dumps([sender, to, subject, body]).encode("utf-8")).hexdigest()
        for req in data["requests"]:
            if req["key"] == key and req["state"] in lifecycle.OPEN_STATES:
                return {"ok": True, "request": req["id"], "to": lifecycle.holder(req),
                        "ack_by": req["ack_by"], "duplicate": True}
        if not exchange.request_fits(data, to, sender, subject, body):
            return {"ok": False, "reason": "too-large"}
        rid = lifecycle.fresh_id(data["requests"])
        req, events = lifecycle.new_request(
            rid, key, sender, to, subject, body, ack_within, escalate, now)
        data["requests"].append(req)
        data["events"].extend(events)
        return {"ok": True, "request": rid, "to": to[0], "ack_by": req["ack_by"],
                "duplicate": False}


_ANSWER = {envelope.ACK: lifecycle.ack, envelope.DECLINE: lifecycle.decline,
           envelope.DONE: lifecycle.done}


def _act(store, rid, kind, bot, words=None):
    """A bot's ``ack``, ``decline`` or ``done``.

    When the request came from another machine, the answer is also owed to
    that machine: the next ``carry`` writes it. An answer that no envelope
    could hold is refused here, where the bot can still shorten it.
    """
    with store.transaction() as data:
        now = clock.now()
        _due_all(data, now)  # also hands on requests other than this one
        req = find(data, rid)
        if req is None:
            return {"ok": False, "reason": "unknown-request"}
        if not exchange.answer_fits(data, req, kind, bot, words, now):
            return {"ok": False, "reason": "too-large"}
        args = (req, bot, now) if kind == envelope.ACK else (req, bot, words, now)
        reply, events = _ANSWER[kind](*args)
        data["events"].extend(events)
        exchange.note_answer(data, req, kind, bot, words, events, now)
        return reply


def ack(store, rid, bot):
    return _act(store, rid, envelope.ACK, bot)


def decline(store, rid, bot, reason):
    return _act(store, rid, envelope.DECLINE, bot, reason)


def done(store, rid, bot, result):
    return _act(store, rid, envelope.DONE, bot, result)


def _view(req):
    shown = lifecycle.view(req)
    if "authentication" in req:
        shown["authentication"] = req["authentication"]
    if "origin" in req:
        shown["trust"] = text.trust(req)
    return shown


def status(store, rid):
    with store.transaction() as data:
        now = clock.now()
        _due_all(data, now)
        if rid is not None:
            req = find(data, rid)
            if req is None:
                return {"ok": False, "reason": "unknown-request"}
            return {"ok": True, "request": _view(req)}
        return {
            "ok": True,
            "open": [_view(r) for r in data["requests"]
                     if r["state"] in lifecycle.OPEN_STATES],
            # only requests sent from this root: a copy's sender stays in charge of it
            "needs_person": [_view(r) for r in data["requests"]
                             if r["state"] == lifecycle.UNCLAIMED and "origin" not in r],
        }


def log(store, rid):
    with store.transaction() as data:
        now = clock.now()
        _due_all(data, now)
        if rid is not None and find(data, rid) is None:
            return {"ok": False, "reason": "unknown-request"}
        return {"ok": True, "events": [e for e in data["events"]
                                       if rid is None or e["request"] == rid]}


def key(store, action, agent, node=None, public=None):
    with store.transaction() as data:
        if not data.get("node"):
            return {"ok": False, "reason": "unnamed-node"}
        if node is None:
            keys = data.setdefault("signing_keys", {})
        else:
            keys = data.setdefault("trusted_keys", {}).setdefault(node, {})
        if action == "revoke":
            keys[agent] = None  # Keep the identity out of unsigned compatibility mode.
        elif action == "trust":
            keys[agent] = public
        else:
            if keys.get(agent):
                return {"ok": False, "reason": "key-exists"}
            if not exchange.pending_fits_signed(data, agent):
                return {"ok": False, "reason": "pending-too-large"}
            folder = tempfile.mkdtemp(dir=store.root, prefix=".signing-")
            path = Path(folder, "key").absolute()
            envelope.ssh("-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path))
            keys[agent] = str(path)
            return {"ok": True, "public": Path(str(path) + ".pub").read_text().strip()}
        return {"ok": True}


def unsigned_until(store, day):
    with store.transaction() as data:
        data["unsigned_until"] = day
    return {"ok": True, "unsigned_until": day}
