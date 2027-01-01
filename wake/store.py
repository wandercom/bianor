"""The state directory: one lock file and one atomically replaced state file.

Layout of the root::

    lock        flock'ed around every read-modify-write
    state.json  {"bots": {...}, "requests": [...], "events": [...]}

Keys added later are optional, so a state file written before them still
loads: ``node`` (this root's node name) and ``peers`` (the node names it
accepts).

A reader that takes the lock always sees a whole file, because the file is
written to a temporary name in the same directory and renamed over the old one.
"""
import fcntl
import json
import math
import os
import tempfile
from contextlib import contextmanager

from .errors import StoreError
from .text import is_node


def _empty():
    return {"bots": {}, "requests": [], "events": []}


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate state field %r" % key)
        fields[key] = value
    return fields


def _finite_float(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("non-finite state number")
    return value


def _state_decoder():
    return json.JSONDecoder(object_pairs_hook=_unique_fields,
                            parse_float=_finite_float, parse_constant=_finite_float)


def _has_state_shape(data):
    return (isinstance(data, dict)
            and isinstance(data.get("bots"), dict)
            and isinstance(data.get("requests"), list)
            and isinstance(data.get("events"), list))


def _holder_from_pairs(pairs):
    # Require the same unique text keys as a holder stored as a JSON object.
    if not all(isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
               for pair in pairs):
        raise ValueError("invalid holder field pair")
    holder = _unique_fields(pairs)
    if not isinstance(holder.get("bot"), str):
        raise ValueError("missing or non-text holder label")
    return holder


def _restore_holders(req):
    """Restore field-pair turns in place and yield holder and route labels to check."""
    # A hand-over moves the current holder into the "Handed on from:" line
    # and copies the next holder from the request's route.
    holders = req.get("holders")
    if isinstance(holders, list):
        for index, holder in enumerate(holders):
            if isinstance(holder, list):
                holder = _holder_from_pairs(holder)
                holders[index] = holder
            if isinstance(holder, dict):
                yield holder.get("bot")
    route = req.get("to")
    if isinstance(route, list):
        yield from route


def _request_error(requests):
    """Validate and normalize before the transaction snapshot to avoid a write on load."""
    seen = set()
    for req in requests:
        rid = req.get("id") if isinstance(req, dict) else None
        if not isinstance(rid, str):
            return "non-text request id"
        # Even a trailing line break changes the ID copied from the Request header.
        if rid and rid.splitlines() != [rid]:
            return "multiline request id"
        if rid in seen:
            return "duplicate request id"
        seen.add(rid)

        try:
            for bot in _restore_holders(req):
                if isinstance(bot, str) and bot and bot.splitlines() != [bot]:
                    return "multiline holder label"
        except (TypeError, ValueError):
            return "malformed holder record"
    return None


def peek_node(root):
    """The node name of ``root``, or ``None``; creates nothing and takes no lock.

    The state file is replaced atomically, so a read without the lock still
    sees a whole file. A root that is missing or cannot be read has no name.
    """
    try:
        with open(os.path.join(root, "state.json"), encoding="utf-8") as handle:
            # Decode directly to leave stack space for the duplicate check.
            decoder = _state_decoder()
            data = decoder.decode(handle.read())
    except (OSError, ValueError, RecursionError):
        return None
    if not _has_state_shape(data) or _request_error(data["requests"]):
        return None
    name = data.get("node")
    return name if is_node(name) else None


class Store:
    """Access to one root directory."""

    def __init__(self, root):
        self.root = root
        try:
            os.makedirs(root, exist_ok=True)
        except OSError as exc:
            raise StoreError("cannot create root %s: %s" % (root, exc))
        self._state = os.path.join(root, "state.json")
        self._lock = os.path.join(root, "lock")

    @contextmanager
    def transaction(self):
        """Hold the lock, yield the state, and save it if the block changed it.

        Nothing is saved when the block raises. Never run a wake command inside
        a transaction: it may call back into this root.
        """
        try:
            fd = os.open(self._lock, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as exc:
            raise StoreError("cannot open lock: %s" % exc)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            data = self._load()
            before = json.dumps(data, sort_keys=True)
            yield data
            if json.dumps(data, sort_keys=True) != before:
                self._save(data)
        finally:
            os.close(fd)  # closing releases the flock

    def _load(self):
        try:
            with open(self._state, encoding="utf-8") as handle:
                # Decode directly to leave stack space for the duplicate check.
                decoder = _state_decoder()
                data = decoder.decode(handle.read())
        except FileNotFoundError:
            return _empty()
        except (OSError, ValueError, RecursionError) as exc:
            raise StoreError("cannot read %s: %s" % (self._state, exc))
        if not _has_state_shape(data):
            raise StoreError("%s is not a bianor-wake state file" % self._state)
        name = data.get("node")
        if name is not None and not is_node(name):
            raise StoreError("%s has an invalid node name" % self._state)
        error = _request_error(data["requests"])
        if error:
            raise StoreError("%s has a %s" % (self._state, error))
        return data

    def _save(self, data):
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".state-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._state)
            tmp = None
            dir_fd = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except (OSError, ValueError) as exc:
            raise StoreError("cannot write %s: %s" % (self._state, exc))
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
