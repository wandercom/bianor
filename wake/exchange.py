"""What the state says about mail: what must go out, and what to do with what came in.

Functions over the state dict and a time, called under the state lock.
``carry`` reads and writes the folder between two
transactions and tells this module what it found and what it wrote.

Besides ``node`` and ``peers`` the state gets, all optional on load::

    request["carried"]   the latest turn whose request envelope counts as written
    request["origin"]    {"node", "request", "turn"} on a request that came from another machine
    mail["outbox"]       answers owed to other nodes: [{"request": local id or null, "envelope": {...}}]
    mail["settled"]      ids of envelopes dealt with for good (taken in, or answered as unknown-bot)
    mail["refused"]      {file name: reason} as last reported, so a refusal is reported once
    mail["unwritten"]    {node: reason} as last reported, for a directory that cannot be written into

Nothing is ever dropped because a node is not a peer at the moment: a request
envelope or an answer is held back and written once the node is a peer again.
"""
from . import channel, clock, envelope, lifecycle, text
from .errors import StoreError

_ANSWER_EVENT = {envelope.ACK: "acknowledged", envelope.DECLINE: "declined",
                 envelope.DONE: "done"}
_ORDER = {envelope.REQUEST: 0, envelope.ACK: 1, envelope.DECLINE: 2, envelope.DONE: 2,
          envelope.POST: 3}
_TAKEN, _LEFT = "taken", "left"  # not refusal reasons


def peers(data):
    """The nodes this root carries to and from: its peer list, never itself."""
    return set(data.get("peers", ())) - {data.get("node")}


def settled(data):
    return set(data.get("mail", {}).get("settled", ())) | channel.known(data)


def _mail(data):
    return data.setdefault("mail", {"outbox": [], "settled": [], "refused": {}, "unwritten": {}})


def _find(data, rid):
    for req in data["requests"]:
        if req["id"] == rid:
            return req
    return None


# -- the sending side of a request -------------------------------------------------

def request_fits(data, to, sender, subject, body, *, first_turn=1):
    """Whether a request to ``to`` fits in one envelope for each entry on another node."""
    rid = lifecycle.fresh_id(())  # every id has the same length
    for turn, entry in enumerate(to, first_turn):
        bot, node = text.split_address(entry)
        if node is not None and not envelope.fits(envelope.request(
                data["node"], node, rid, turn, bot, envelope.LONGEST_TIME,
                sender, subject, body, envelope.LONGEST_TIME), data):
            return False
    return True


def pending_fits_signed(data, agent):
    """Check even paused peers and future handoffs before enabling signing."""
    enrolled = dict(data, signing_keys={agent: True})
    for req in data["requests"]:
        if req["from"] != agent or req["state"] not in lifecycle.OPEN_STATES:
            continue
        first = max(len(req["holders"]), req.get("carried", 0) + 1)
        if not request_fits(enrolled, req["to"][first - 1:], agent, req["subject"],
                            req["body"], first_turn=first):
            return False
    for item in data.get("mail", {}).get("outbox", ()):
        env = item["envelope"]
        if envelope.author(env) == agent and not envelope.fits(env, enrolled):
            return False
    return True


# -- the answering side ------------------------------------------------------------

def _answer(data, req, kind, bot, words, now):
    origin = req["origin"]
    return envelope.answer(kind, data["node"], origin["node"], origin["request"],
                           origin["turn"], bot, clock.format(now), words)


def answer_fits(data, req, kind, bot, words, now):
    """False only for an answer to another machine that no envelope could hold."""
    return "origin" not in req or envelope.fits(_answer(data, req, kind, bot, words, now), data)


def note_answer(data, req, kind, bot, words, events, now):
    """After a local ``ack``, ``decline`` or ``done``: owe the sender's node an answer.

    Only when the request came from another machine and the command did
    something (a repeated ``ack`` adds no event and owes nothing new).
    """
    if "origin" in req and any(e["kind"] == _ANSWER_EVENT[kind] for e in events):
        _mail(data)["outbox"].append(
            {"request": req["id"], "envelope": _answer(data, req, kind, bot, words, now)})


# -- one pass ----------------------------------------------------------------------

def due(data, now, posts=()):
    """The envelopes that must be in the mail folder now and do not count as written yet.

    A request envelope for each request whose current addressee is on a peer
    node, each owed answer whose node is a peer, and ``posts``. Nothing is marked here:
    the pass marks them (``mark_written``) only after the files, and in Git
    mode the push, are safe.
    """
    accepted, stamp = peers(data), clock.format(now)
    out = []
    for req in data["requests"]:
        bot, node = text.split_address(lifecycle.holder(req))
        turn = len(req["holders"])
        if (req["state"] == lifecycle.SENT and node in accepted
                and req.get("carried", 0) < turn):
            out.append(envelope.request(data["node"], node, req["id"], turn, bot, stamp,
                                        req["from"], req["subject"], req["body"],
                                        # The six digits ``request_fits`` budgeted for; the
                                        # ledger keeps the exact deadline.
                                        clock.format(clock.parse(req["ack_by"]))))
    out += [item["envelope"] for item in data.get("mail", {}).get("outbox", ())
            if item["envelope"]["to_node"] in accepted]
    out += posts
    # A revoked author keeps pending mail until rotation. An absent key
    # still permits unsigned delivery for authors who have never enrolled.
    keys = data.get("signing_keys", {})
    ready = []
    failed = set()
    for env in out:
        agent = envelope.author(env)
        if keys.get(agent, True) is None or agent in failed:
            continue
        try:
            ready.append(envelope.sign(data, env))
        except StoreError:
            # Retry on the next pass without logging key paths or tool output.
            failed.add(agent)
            data["events"].append(lifecycle.event(now, None, "signing-failed", agent))
    return ready


def mark_written(data, envelopes, now):
    """Record that ``envelopes`` (those of ``due`` that got written) are in the folder; return their ids.

    One ``carried`` event each, with the envelope id as detail: on the request
    with ``BOT@NODE`` for a request envelope, on the local copy with the
    answering bot for an answer.
    """
    for env in envelopes:
        if env["kind"] == envelope.REQUEST:
            req = _find(data, env["request"])
            req["carried"] = max(req.get("carried", 0), env["turn"])
            rid, bot = req["id"], text.address(env["bot"], env["to_node"])
        elif env["kind"] == envelope.POST:
            _channel(data, env)["out"].remove(env["id"])
            rid, bot = None, env["bot"]
        else:
            box = data["mail"]["outbox"]
            # Two peers can have given their requests the same id.
            item = next(i for i in box if i["envelope"]["id"] == env["id"]
                        and i["envelope"]["to_node"] == env["to_node"])
            box.remove(item)
            rid, bot = item["request"], env["bot"]
        data["events"].append(lifecycle.event(now, rid, "carried", bot, env["id"]))
    return [env["id"] for env in envelopes]


def _channel(data, env):
    return data["channels"][env["to_node"][len(envelope.CHANNEL):]]


def note_unwritten(data, written, unwritten, now):
    """Report each destination that could not be written into, once per node and reason.

    ``unwritten`` is ``{node: reason}`` from ``mailfolder.write``. Its
    envelopes were not marked and stay due; a later pass writes them once the
    directory is sound, and that write clears what was reported here. A name
    with a ``/`` is one envelope or post, cleared as soon as nothing is wrong with it.
    """
    seen = data.get("mail", {}).get("unwritten", {})
    whole = {name for name in seen if "/" in name and name not in unwritten}
    for node in ({env["to_node"] for env in written} | whole) & set(seen):
        del seen[node]
    report = []
    for node, reason in sorted(unwritten.items()):
        if seen.get(node) != reason:
            _mail(data).setdefault("unwritten", {})[node] = reason
            report.append({"node": node, "reason": reason})
            data["events"].append(lifecycle.event(
                now, None, "envelope-unwritten", None, "%s: %s" % (reason, node)))
    return report


def take_in(data, entries, now, keep=None):
    """Deal with what ``mailfolder.read`` found; return ``(taken ids, refusals to report)``.

    Requests first, then answers with every ``ack`` before any ``decline`` or
    ``done``, whatever order the files were listed in. Posts come last, in the
    order of their times; ``keep`` stores each one taken. A refusal is reported
    and logged once per reason and is not final (except ``unknown-bot``): the
    entry is judged again on every pass and taken in when the reason is gone.
    """
    def order(entry):
        name, _reason, env = entry
        return (_ORDER[env["kind"]] if env else 0,
                clock.order_key(clock.parse(env["at"]))
                if env and env["kind"] == envelope.POST else (now, ""), name)

    taken, report = [], []
    for name, reason, env in sorted(entries, key=order):
        verdict = reason or _accept(data, name, env, now, keep)
        if verdict in (_TAKEN, _LEFT):
            if verdict == _TAKEN:
                taken.append(env["id"])
            if name in data.get("mail", {}).get("refused", ()):
                del data["mail"]["refused"][name]
        elif data.get("mail", {}).get("refused", {}).get(name) != verdict:
            _mail(data)["refused"][name] = verdict
            report.append({"file": name, "reason": verdict})
            data["events"].append(lifecycle.event(
                now, None, "envelope-refused", None, "%s: %s" % (verdict, name)))
    return taken, report


def _accept(data, name, env, now, keep):
    """Take in one well-formed envelope for this node; ``_TAKEN``, ``_LEFT`` or a reason."""
    if env["from_node"] not in peers(data):
        return "not-a-peer"
    if env["kind"] == envelope.POST and not _wanted(data, env):
        return _LEFT
    reason = envelope.refusal(data, env, now)
    if reason:
        return reason
    if env["kind"] == envelope.REQUEST:
        return _accept_request(data, name, env, now)
    if env["kind"] == envelope.POST:
        keep(env)
        _channel(data, env)["posts"].append(env["id"])
        data["events"].append(lifecycle.event(now, None, "envelope-taken", None, name))
        return _TAKEN
    return _accept_answer(data, name, env, now)


def _wanted(data, env):
    """Whether to judge a post: the channel may have been left, or the post taken, since the read."""
    return _channel(data, env)["joined"] and env["id"] not in channel.known(data)


def _accept_request(data, name, env, now):
    own, sender = data["node"], env["from_node"]
    if env["bot"] not in data["bots"]:
        # Answered, therefore final: registering the bot later does not bring it back.
        decline = envelope.answer(
            envelope.DECLINE, own, sender, env["request"], env["turn"], env["bot"],
            clock.format(now), "unknown-bot: no bot %s at node %s" % (env["bot"], own))
        _mail(data)["outbox"].append({"request": None, "envelope": decline})
        _mail(data)["settled"].append(env["id"])
        return "unknown-bot"
    rid = lifecycle.fresh_id(data["requests"])
    req, events = lifecycle.received(
        rid, "%s@%s" % (env["sender"], sender), env["bot"], env["subject"], env["body"],
        env["ack_by"], {"node": sender, "request": env["request"], "turn": env["turn"]}, now)
    _record_auth(req, env)
    data["requests"].append(req)
    data["events"].append(lifecycle.event(
        now, None, "envelope-taken", None, "%s as %s" % (name, rid)))
    data["events"].extend(events)
    _mail(data)["settled"].append(env["id"])
    return _TAKEN


def _accept_answer(data, name, env, now):
    """Apply an answer to the request this root sent, by this root's clock.

    It goes through the lifecycle function the local command uses, with
    ``BOT@NODE`` as the bot, and applies only in the turn it was written for.
    For a turn that is over it is recorded as late and changes nothing.
    """
    kind, turn = env["kind"], env["turn"]
    who = text.address(env["bot"], env["from_node"])
    req = _find(data, env["request"])
    if req is None or len(req["holders"]) < turn or req["holders"][turn - 1]["bot"] != who:
        return "unknown-request"
    applied, events = False, []
    if len(req["holders"]) == turn:
        if kind == envelope.ACK:
            reply, events = lifecycle.ack(req, who, now)
        elif kind == envelope.DECLINE:
            reply, events = lifecycle.decline(req, who, env["text"], now)
        else:
            reply, events = lifecycle.done(req, who, env["text"], now)
        if reply.get("reason") == "not-acknowledged":
            data["events"].extend(events)
            return _LEFT  # its ack has not arrived yet: a later pass will see both
        applied = reply["ok"]
    if applied:
        _record_auth(req, env)
        data["events"].append(lifecycle.event(now, None, "envelope-taken", None, name))
        data["events"].extend(events)
    else:
        data["events"].extend(events)
        data["events"].append(lifecycle.event(
            now, req["id"], "late-answer", who, "%s: %s" % (kind, name)))
    _mail(data)["settled"].append(env["id"])
    return _TAKEN


def _record_auth(req, env):
    req.setdefault("authentication", {})[env["id"]] = (
        "signed" if "signature" in env else "unsigned")
