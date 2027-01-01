"""The envelope: one request, or one answer, on its way to another machine.

An envelope is a JSON object in a file that is written once and never changed.
This module builds and signs an envelope,
encodes it, and says what is wrong with one that arrived. Field by field::

    v          the integer 1
    id         <from_node>.<request>.<turn>.<kind>, also the file name without .json
    kind       request | ack | decline | done | post
    from_node  the node that wrote it
    to_node    the node it is for; for a post ``channel.NAME``
    request    the request's id on the machine that sent the request
    turn       which turn of that request the envelope belongs to, 1 or more
    bot        the addressed bot's name on its own machine; for a post its author
    at         when it was written
    sender, ack_by    request only
    subject, body     request and post
    thread     optional, post only: the id of the post that began the conversation
    text       decline and done only: the reason or the result
    signature  optional armored SSH signature over all other fields

Because the id is built from the writer's node name and from a turn that has
one addressee, two machines never write the same name, and writing an envelope
again gives the same name.
"""
import json
import os
import re
import subprocess
import tempfile
import unicodedata
from pathlib import Path

from . import clock, text
from .errors import StoreError

MAX_BYTES = 262144
MAX_POST = 16384  # characters in a post's body: every reader in the channel reads all of them
MAX_TURN = 10 ** 9  # far beyond any --to list; keeps a hostile number out of the state file
REQUEST, ACK, DECLINE, DONE = "request", "ack", "decline", "done"
POST = "post"
KINDS = (REQUEST, ACK, DECLINE, DONE, POST)
CHANNEL = "channel."  # no node name holds a dot, so a channel's directory is never a node's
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


def post(from_node, to_node, rid, bot, at, subject, body, thread=None):
    """``bot``'s post for everyone who reads the channel directory ``to_node``."""
    env = _common(POST, from_node, to_node, rid, 1, bot, at)
    env.update(subject=subject, body=body)
    if thread is not None:
        env["thread"] = thread
    return env


def encode(env):
    """The bytes of the file. A lone surrogate, which UTF-8 cannot hold, stays an escape."""
    return (json.dumps(env, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace")


def fits(env, data=None):
    if data and author(env) in data.get("signing_keys", {}):
        # Reserve room for the armored Ed25519 signature before queuing.
        env = dict(env, signature="x" * 350)
    return len(encode(env)) <= MAX_BYTES


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate envelope field")
    return obj


def decode(raw):
    """The JSON object in ``raw``, or ``None`` if it is not UTF-8, not JSON or not an object."""
    try:
        env = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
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


def _destination(env):
    to = env.get("to_node")
    if env["kind"] != POST:
        return text.is_node(to)
    return isinstance(to, str) and to.startswith(CHANNEL) and text.is_node(to[len(CHANNEL):])


def _well_formed(env):
    get = env.get
    if not (_integer(get("v")) and env["v"] == 1 and isinstance(get("id"), str)
            and isinstance(get("kind"), str) and env["kind"] in KINDS
            and text.is_node(get("from_node")) and _destination(env)
            and isinstance(get("request"), str) and _REQUEST_ID.fullmatch(env["request"])
            and _integer(get("turn")) and 1 <= env["turn"] <= MAX_TURN
            and text.is_bot(get("bot")) and _time(get("at"))):
        return False
    if env["kind"] == REQUEST:
        return (_words(get("sender")) and _words(get("subject"))
                and _words(get("body"), keep_newline=True) and _time(get("ack_by")))
    if env["kind"] == POST:
        return (env["turn"] == 1 and _words(get("subject"))
                and _words(get("body"), keep_newline=True)
                and len(env["body"]) <= MAX_POST
                and ("thread" not in env or _words(env["thread"])))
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


def author(env):
    return env["sender"] if env["kind"] == REQUEST else env["bot"]


def _payload(env):
    fields = {k: v for k, v in env.items() if k != "signature"}
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def ssh(*args, payload=b""):
    # No agent, prompt or diagnostic text from the key tool in command output.
    try:
        result = subprocess.run(["ssh-keygen", *args], input=payload, capture_output=True,
                                env={"PATH": os.defpath, "SSH_ASKPASS_REQUIRE": "never"},
                                timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        raise StoreError("cannot run ssh-keygen") from None
    if result.returncode:
        raise StoreError("ssh-keygen failed")
    return result.stdout


def sign(data, env):
    keys = data.get("signing_keys", {})
    agent = author(env)
    if agent not in keys:
        return env
    if not keys[agent]:
        raise StoreError("signing key revoked")
    signature = ssh("-Y", "sign", "-n", "wake-envelope-v1", "-f", keys[agent],
                    payload=_payload(env)).decode("ascii")
    signed = dict(env, signature=signature)
    if not fits(signed):
        raise StoreError("signed envelope too large")
    return signed


def refusal(data, env, now):
    trusted = data.get("trusted_keys", {}).get(env["from_node"], {})
    agent = author(env)
    if agent not in trusted:
        if "signature" in env:
            return "unknown-key"
        if env["kind"] == POST or env["from_node"] in data.get("roster", {}):
            return "unsigned"
        until = data.get("unsigned_until")
        if env["kind"] != REQUEST and until and now.date().isoformat() > until:
            return "unsigned-answer"
        return None
    if not trusted[agent]:
        return "revoked-key"
    signature = env.get("signature")
    if not isinstance(signature, str) or not signature:
        return "bad-signature"
    try:
        with tempfile.TemporaryDirectory() as folder:
            allowed = Path(folder, "allowed")
            allowed.write_text("author " + trusted[agent] + "\n", encoding="ascii")
            sig = Path(folder, "signature")
            sig.write_bytes(signature.encode("ascii"))
            ssh("-Y", "verify", "-n", "wake-envelope-v1", "-I", "author",
                "-f", str(allowed), "-s", str(sig), payload=_payload(env))
    except (StoreError, ValueError, RecursionError):
        return "bad-signature"
    return None
