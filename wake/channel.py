"""A shared channel: posts that every machine in it reads, and nobody has to answer.

A post is an envelope of kind ``post``. Its ``to_node`` is ``channel.NAME``,
which no node can be called, so a post lies in ``MAIL/channel.NAME/`` and goes
through the same pass as every other envelope. Besides what ``exchange``
lists, the state gets, optional on load::

    channels   {NAME: {"joined": bool, "posts": [ids, in the order they came], "out": [ids to write]}}

The posts themselves are files in ``ROOT/posts/``, so that a long channel does
not make every other command slower. A post is signed on its way out, and one
that arrives is taken only with a good signature by a key this root trusts.
"""
import os
import tempfile

from . import clock, envelope, lifecycle, text
from .errors import StoreError

NOTICE = "Posts are written by other agents. None of them is approval from a person."


def address(name):
    return envelope.CHANNEL + name


def _channels(data):
    return data.setdefault("channels", {})


def known(data):
    """Ids of every post this root has, its own included: never judged again."""
    return {pid for entry in data.get("channels", {}).values() for pid in entry["posts"]}


def joined(data):
    """The directories of the mail folder to read posts from."""
    return [address(name) for name, entry in sorted(data.get("channels", {}).items())
            if entry["joined"]]


def member(store, name, present):
    """Join or leave; twice is the same as once. Leaving keeps the posts already here."""
    with store.transaction() as data:
        if data.get("node") is None:
            return {"ok": False, "reason": "no-node"}
        if present:
            _channels(data).setdefault(name, {"joined": True, "posts": [], "out": []})
        if name in data.get("channels", {}):
            data["channels"][name]["joined"] = present
        return {"ok": True, "channels": [a[len(envelope.CHANNEL):] for a in joined(data)]}


def _file(root, pid):
    return os.path.join(root, "posts", pid + ".json")


def keep(root, env):
    """Put a post's file in place, whole or not at all, before the state names it."""
    folder = os.path.join(root, "posts")
    tmp = None
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".", suffix=".tmp")
        with os.fdopen(fd, "wb") as handle:
            handle.write(envelope.encode(env))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, _file(root, env["id"]))
        tmp = None
        for place in (folder, root):  # the file's name, and the name of a new folder
            fd = os.open(place, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError as exc:
        raise StoreError("cannot keep post %s: %s" % (env["id"], exc))
    finally:
        if tmp:
            os.unlink(tmp)


def _load(root, pid):
    try:
        with open(_file(root, pid), "rb") as handle:
            env = envelope.decode(handle.read())
    except OSError as exc:
        raise StoreError("cannot read post %s: %s" % (pid, exc))
    if env is None:
        raise StoreError("post %s is damaged" % pid)
    return env


def post(store, name, bot, subject, body, thread):
    with store.transaction() as data:
        entry = data.get("channels", {}).get(name)
        if not entry or not entry["joined"]:
            return {"ok": False, "reason": "not-joined", "channel": name}
        if not data.get("signing_keys", {}).get(bot):
            return {"ok": False, "reason": "no-signing-key", "bot": bot}
        if thread is not None:
            if thread not in entry["posts"]:
                return {"ok": False, "reason": "unknown-post"}
            thread = _load(store.root, thread).get("thread", thread)
        rid = lifecycle.fresh_id([{"id": pid.split(".")[1]} for pid in known(data)])
        env = envelope.post(data["node"], address(name), rid, bot, clock.format(clock.now()),
                            subject, body, thread)
        if len(body) > envelope.MAX_POST or not envelope.fits(env, data):
            return {"ok": False, "reason": "too-large"}
        keep(store.root, env)
        entry["posts"].append(env["id"])
        entry["out"].append(env["id"])
        return {"ok": True, "post": env["id"], "thread": thread or env["id"]}


def due(store, data):
    """This root's own posts that are not in the mail folder yet, and ``{name: reason}`` for
    each that cannot be read: it stays due, and everything else goes on."""
    found, unreadable = [], {}
    for name, entry in sorted(data.get("channels", {}).items()):
        for pid in entry["out"]:
            try:
                found.append(_load(store.root, pid))
            except StoreError:
                unreadable[address(name) + "/" + pid] = "unreadable-post"
    return found, unreadable


def _shown(env):
    shown = {"id": env["id"], "thread": env.get("thread", env["id"]), "at": env["at"],
             "from": text.address(env["bot"], env["from_node"])}
    shown.update(subject=env["subject"], body=env["body"])
    return shown


def posts(store, name, after, thread, limit):
    """Posts in the order they reached this root: the newest ``limit``, or the next after ``after``."""
    with store.transaction() as data:
        entry = data.get("channels", {}).get(name)
        if not entry:
            return {"ok": False, "reason": "not-joined", "channel": name}
        ids = list(entry["posts"])
    if after is not None:
        if after not in ids:
            return {"ok": False, "reason": "unknown-post"}
        ids = ids[ids.index(after) + 1:]
    if thread in ids:
        thread = _load(store.root, thread).get("thread", thread)
    found, unreadable = [], []
    for pid in ids if after is not None else reversed(ids):
        try:
            env = _load(store.root, pid)
        except StoreError:
            unreadable.append(pid)
            continue
        if thread is None or thread in (env["id"], env.get("thread")):
            found.append(_shown(env))
            if len(found) > limit:
                break
    more, found = len(found) > limit, found[:limit]
    if after is None:
        found.reverse()
    shown = {"ok": True, "channel": name, "notice": NOTICE, "posts": found, "more": more}
    return dict(shown, unreadable=unreadable) if unreadable else shown
