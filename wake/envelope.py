"""The envelope: one request, or one answer, on its way to another machine.

An envelope is a JSON object in a file that is written once and never changed.
This module knows its fields and nothing about files: it builds an envelope,
encodes it, and says what is wrong with one that arrived. Field by field::

    v          the integer 1
    id         <from_node>.<request>.<turn>.<kind>, also the file name without .json
    kind       request | ack | decline | done
    from_node  the node that wrote it
    to_node    the node it is for
    request    the request's id on the machine that sent the request
    turn       which turn of that request the envelope belongs to, 1 or more
    bot        the addressed bot's name on its own machine
    at         when it was written
    sender, subject, body, ack_by    request only
    text       decline and done only: the reason or the result

Because the id is built from the writer's node name and from a turn that has
one addressee, two machines never write the same name, and writing an envelope
again gives the same name.
"""
import json
import re
import unicodedata

from . import clock, text

MAX_BYTES = 262144
MAX_TURN = 10 ** 9  # far beyond any --to list; keeps a hostile number out of the state file
REQUEST, ACK, DECLINE, DONE = "request", "ack", "decline", "done"
KINDS = (REQUEST, ACK, DECLINE, DONE)
LONGEST_TIME = "9999-12-31T23:59:59.999999Z"  # for asking whether a request will fit

_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def name(from_node, request, turn, kind):
    """The id of the one envelope of ``kind`` for that turn of that request."""
    return "%s.%s.%d.%s" % (from_node, request, turn, kind)


def _common(kind, from_node, to_node, rid, turn, bot, at):
    return {"v": 1, "id": name(from_node, rid, turn, kind), "kind": kind,
            "from_node": from_node, "to_node": to_node, "request": rid,
            "turn": turn, "bot": bot, "at": at}


def request(from_node, to_node, rid, turn, bot, at, sender, subject, body, ack_by):
    """A request for ``bot`` at ``to_node``; times are RFC 3339 strings."""
    env = _common(REQUEST, from_node, to_node, rid, turn, bot, at)
    env.update(sender=sender, subject=subject, body=body, ack_by=ack_by)
    return env


def answer(kind, from_node, to_node, rid, turn, bot, at, words=None):
    """``bot``'s ``ack``, ``decline`` or ``done`` for the sender's request ``rid``."""
    env = _common(kind, from_node, to_node, rid, turn, bot, at)
    if kind != ACK:
        env["text"] = words
    return env


def encode(env):
    """The bytes of the file. A lone surrogate, which UTF-8 cannot hold, stays an escape."""
    return (json.dumps(env, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace")


def fits(env):
    return len(encode(env)) <= MAX_BYTES


def decode(raw):
    """The JSON object in ``raw``, or ``None`` if it is not UTF-8, not JSON or not an object."""
    try:
        env = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return env if isinstance(env, dict) else None


def _integer(value):
    return type(value) is int  # not True, not 1.0


def _time(value):
    if not isinstance(value, str):
        return False
    try:
        clock.parse(value)
    except ValueError:
        return False
    return True


def _words(value, keep_newline=False):
    """Text as the sending command leaves it: not empty, nothing it would have removed.

    A surrogate is refused as well. It cannot be written as UTF-8, so a block
    holding one could not be printed to the bot.
    """
    return (isinstance(value, str) and value != ""
            and text.clean(value, keep_newline) == value
            and not any(unicodedata.category(ch) == "Cs" for ch in value))


def _well_formed(env):
    get = env.get
    if not (_integer(get("v")) and env["v"] == 1 and isinstance(get("id"), str)
            and isinstance(get("kind"), str) and env["kind"] in KINDS
            and text.is_node(get("from_node")) and text.is_node(get("to_node"))
            and isinstance(get("request"), str) and _REQUEST_ID.fullmatch(env["request"])
            and _integer(get("turn")) and 1 <= env["turn"] <= MAX_TURN
            and text.is_bot(get("bot")) and _time(get("at"))):
        return False
    if env["kind"] == REQUEST:
        return (_words(get("sender")) and _words(get("subject"))
                and _words(get("body"), keep_newline=True) and _time(get("ack_by")))
    return env["kind"] == ACK or _words(get("text"))


def check(env, file_name, node):
    """What is wrong with a decoded envelope found as ``file_name`` at ``node``, or ``None``.

    Only what the envelope itself shows is judged here, in the fixed order
    ``bad-field``, ``id-mismatch``, ``not-for-this-node``. Whether its sender
    is a peer and whether its bot or request exists is a question for the
    state, asked under the lock by ``exchange``.
    """
    if not _well_formed(env):
        return "bad-field"
    expected = name(env["from_node"], env["request"], env["turn"], env["kind"])
    if env["id"] != expected or file_name != expected + ".json":
        return "id-mismatch"
    if env["to_node"] != node:
        return "not-for-this-node"
    return None
