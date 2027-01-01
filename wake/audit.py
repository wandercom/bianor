"""Who sent what to whom, by bot and by thread, for the people allowed to look.

Reads the state files of one or more roots and never changes them. Three kinds
of reader get three different things (docs/AUDIT.md says why):

* an admin sees who, whom, when, the subject and how it ended;
* an admin who asks for one message's words, and says why, sees those too;
* a program that studies the stream gets who, when, which thread and what
  happened, with no subject and no words.

Every look by an admin is written down before anything is shown. If it cannot
be written down, nothing is shown.

A *thread* is one request and everything that happened to it: every bot it was
handed to, and its copies on other machines. Its id is ``PLACE/REQUEST``, where
PLACE is the root it was first sent from.
"""
import argparse
import fcntl
import hashlib
import json
import os
import pwd
import sys
from datetime import datetime, timezone

from . import clock, errors, lifecycle, store, text
from .errors import StoreError, UsageError

SETTINGS_SCHEMA = "bianor-audit/1"
_KEYS = {"schema", "roots", "admins", "readers", "looks", "runs_as"}
# Bianor writes the detail of these itself. Any other detail can hold someone's words.
_PLAIN = ("handed-on", "delivered", "timed-out", "carried", "late-answer")
KINDS = ("sent", "handed-on", "delivered", "acknowledged", "declined", "done", "timed-out",
         "unclaimed", "wake-attempt-failed", "wake-failed", "carried", "late-answer",
         "envelope-taken", "envelope-refused", "envelope-unwritten", "signing-failed")
# On a copy these repeat, or guess at, what the root that sent the request decides.
_SENDER_DECIDES = ("sent", "handed-on", "timed-out", "unclaimed")
# These happen where the bot is and reach the sender's root later.
_ANSWERS = ("acknowledged", "declined", "done")
_STATES = lifecycle.OPEN_STATES + (lifecycle.DONE, lifecycle.UNCLAIMED)
_TALLY = {"sent": "asked", "handed-on": "asked", "acknowledged": "took", "done": "done",
          "declined": "said_no", "timed-out": "ran_out", "wake-failed": "ran_out"}


# -- settings and state -------------------------------------------------------------

def settings(path):
    """The settings file, checked whole; anything unknown or missing is refused by name.

    Only root or the account this runs as may be able to write it. Otherwise whoever
    may run this as another account could bring settings that name themselves an admin.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            about = os.fstat(handle.fileno())
            if about.st_uid not in (0, os.geteuid()) or about.st_mode & 0o022:
                raise UsageError("%s must belong to root or to %s, and nobody else may be able "
                                 "to write it" % (path, account()))
            found = json.load(handle)
    except (OSError, ValueError, RecursionError) as exc:
        raise UsageError("cannot read the settings %s: %s" % (path, exc))
    if not isinstance(found, dict) or found.get("schema") != SETTINGS_SCHEMA:
        raise UsageError("%s: schema must be %s" % (path, SETTINGS_SCHEMA))
    if set(found) != _KEYS:
        raise UsageError("%s: these settings are missing or unknown: %s"
                         % (path, ", ".join(sorted(_KEYS ^ set(found)))))
    roots = found["roots"]
    if not isinstance(roots, dict) or not roots:
        raise UsageError("%s: roots must name at least one root" % path)
    for name, root in roots.items():
        text.check_node(name, "root")
        if not isinstance(root, str) or not os.path.isabs(root):
            raise UsageError("%s: the path of root %s must be absolute" % (path, name))
    for key in ("admins", "readers"):
        if not isinstance(found[key], list) or not all(isinstance(n, str) and n for n in found[key]):
            raise UsageError("%s: %s must be a list of account names" % (path, key))
    if not isinstance(found["looks"], str) or not os.path.isabs(found["looks"]):
        raise UsageError("%s: looks must be an absolute path" % path)
    for root in roots.values():
        if _touches(found["looks"], root):
            raise UsageError("%s: looks must be outside every root" % path)
    if found["runs_as"] is not None and not (isinstance(found["runs_as"], str) and found["runs_as"]):
        raise UsageError("%s: runs_as must be an account name or null" % path)
    return found


def _touches(path, root):
    """Is ``path`` inside ``root``, or its state file under another name?"""
    inside = os.path.realpath(root)
    if os.path.commonpath([inside, os.path.realpath(path)]) == inside:
        return True
    try:
        return os.path.samefile(path, os.path.join(root, "state.json"))
    except OSError:
        return False


def _state(name, root):
    """One root's state, read without its lock: the file is only ever replaced whole.

    A root that is missing or broken is an error, never an empty record.
    """
    path = os.path.join(root, "state.json")
    try:
        with open(path, encoding="utf-8") as handle:
            # Check even fields audit never displays, including overflowing exponents.
            data = json.load(handle, parse_float=store._finite_float,
                             parse_constant=store._finite_float)
    except (OSError, ValueError, RecursionError) as exc:
        raise StoreError("cannot read root %s: %s" % (name, exc))
    if not isinstance(data, dict) or not {"bots", "requests", "events"} <= set(data):
        raise StoreError("root %s: %s is not a bianor-wake state file" % (name, path))
    if data.get("node") not in (None, name):
        raise StoreError("root %s has another node name; use that name in the settings" % name)
    try:
        _check(data)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        # Other errors can quote the file, and so someone's words, to a reader who gets none.
        about = str(exc) if isinstance(exc, _Damaged) else "a field is missing or has the wrong form"
        raise StoreError("root %s: its state file is damaged: %s" % (name, about)) from None
    return data


class _Damaged(ValueError):
    """What is wrong, in fixed words that never quote the file."""


def _check(data):
    """Raise unless every field that is read below has the shape bianor-wake gives it."""
    def texts(*values):
        for value in values:
            if not isinstance(value, str):
                raise _Damaged("something that should be text is not")

    def lists(*values):
        for value in values:
            if not isinstance(value, list) or not value:
                raise _Damaged("a list is missing or empty")

    if not (isinstance(data["bots"], dict) and isinstance(data["requests"], list)
            and isinstance(data["events"], list)):
        raise _Damaged("bots, requests or events has the wrong shape")
    texts(*data["bots"].keys())
    known = set()
    for req in data["requests"]:
        lists(req["to"], req["holders"])
        if req["state"] not in _STATES:
            raise _Damaged("a request has an unknown state")
        if req["id"] in known:
            raise _Damaged("two requests have one id")
        known.add(req["id"])
        texts(req["id"], req["from"], req["subject"], req["body"], req["state"], *req["to"])
        texts(lifecycle.holder(req), *(turn["bot"] for turn in req["holders"]))
        clock.parse(req["created"])
        if req["state"] in (lifecycle.SENT, lifecycle.DELIVERED):
            clock.parse(req["ack_by"])
        if "origin" in req:
            texts(req["origin"]["node"], req["origin"]["request"])
            if type(req["origin"]["turn"]) is not int:
                raise _Damaged("a turn is not a number")
    for event in data["events"]:
        texts(event["kind"], *(event[k] for k in ("request", "bot", "detail") if event[k] is not None))
        clock.parse(event["at"])
        if event["kind"] not in KINDS:
            raise _Damaged("an event has an unknown kind")
        if event["request"] is not None and event["request"] not in known:
            raise _Damaged("an event names a request that is not there")


def account():
    """The account this process runs as, from the system and not from anything typed."""
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return "uid-%d" % os.geteuid()


def asker(found):
    """Who is looking, or ``None`` when this runs as an account the settings don't allow.

    With ``runs_as``, people reach that account through sudo, which says who they are.
    A program that is already that account needs no name to read the state, so the name
    is believed there and nowhere else.
    """
    if found["runs_as"] is None:
        return account()
    return os.environ.get("SUDO_USER") or account() if account() == found["runs_as"] else None


# -- the record -----------------------------------------------------------------------

class Record:
    """The messages and events of all roots, with full names and threads joined."""

    def __init__(self, roots):
        self.messages, self.events, self.begins = {}, [], {}
        self.members, self.happened = {}, {}  # by thread: ids of messages, and events
        states = {name: _state(name, root) for name, root in sorted(roots.items())}
        self.registered = [full_name(b, place) for place, data in states.items() for b in data["bots"]]
        for place, data in states.items():
            for req in data["requests"]:
                mid, origin = "%s/%s" % (place, req["id"]), req.get("origin")
                thread = "%s/%s" % (origin["node"], origin["request"]) if origin else mid
                self.messages[mid] = {"place": place, "req": req, "thread": thread,
                                      "turn": origin["turn"] if origin else 0}
                self.members.setdefault(thread, []).append(mid)
        for thread, mids in self.members.items():
            # The request itself speaks for its thread. Without its root, the latest copy does.
            lead = thread if thread in mids else max(mids, key=lambda m: self.messages[m]["turn"])
            for mid in mids:
                self.messages[mid]["copy"] = mid != lead
        for place, data in states.items():
            times = [e["at"] for e in data["events"]]
            self.begins[place] = min(map(clock.parse, times), key=clock.order_key) if times else None
            self.events += [self._event(place, n, e) for n, e in enumerate(data["events"], 1)]
        self._number_turns()
        answered = {(e["thread"], e["turn"], e["kind"], e["bot"], e["place"]) for e in self.events}
        for e in self.events:
            home = e["bot"].rpartition("@")[2] if e["bot"] else None
            if e["kind"] in _SENDER_DECIDES:
                e["repeat"] = (e["message"] != e["thread"]
                               and (e["kind"] in ("timed-out", "unclaimed")
                                    or e["thread"] in self.messages))
            else:
                e["repeat"] = (e["kind"] in _ANSWERS and home != e["place"]
                               and (e["thread"], e["turn"], e["kind"], e["bot"], home) in answered)
        self.events.sort(key=lambda e: (clock.order_key(clock.parse(e["at"])), e["place"], e["n"]))
        for e in self.events:
            self.happened.setdefault(e["thread"], []).append(e)

    def _number_turns(self):
        """Which turn of its thread each event belongs to, so that two turns stay two."""
        now = {}
        for e in self.events:  # still in the order each root wrote them
            mid = e["message"]
            if mid and e["kind"] == "handed-on" and not self.messages[mid]["turn"]:
                now[mid] = now.get(mid, 1) + 1
            e["turn"] = mid and (self.messages[mid]["turn"] or now.get(mid, 1))

    def _event(self, place, n, event):
        rid, kind = event["request"] and "%s/%s" % (place, event["request"]), event["kind"]
        # The digest makes the id new when a state file is started again from nothing. It
        # leaves the detail out, because a short answer could be guessed from it.
        seen = json.dumps([event[key] for key in ("at", "kind", "request", "bot")])
        digest = hashlib.sha256(seen.encode("utf-8")).hexdigest()[:12]
        if kind == "sent" and rid in self.messages and self.messages[rid]["turn"] > 1:
            kind = "handed-on"  # a copy of a later turn: its thread was sent before
        return {"id": "%s/%d-%s" % (place, n, digest), "at": event["at"], "place": place, "n": n,
                "thread": self.messages[rid]["thread"] if rid in self.messages else None,
                "message": rid if rid in self.messages else None, "kind": kind,
                "bot": event["bot"] and full_name(event["bot"], place), "detail": event["detail"]}

    def sender(self, message):
        """Who the message says it is from, always with the machine it was typed on."""
        req = message["req"]
        return req["from"] if "origin" in req else "%s@%s" % (req["from"], message["place"])

    def row(self, mid, now):
        """What an admin sees of one message: everything but the words."""
        message = self.messages[mid]
        req, place = message["req"], message["place"]
        waiting = req["state"] in (lifecycle.SENT, lifecycle.DELIVERED)
        return {"message": mid, "thread": message["thread"], "repeat": message["copy"],
                "from": self.sender(message), "to": [full_name(b, place) for b in req["to"]],
                "subject": req["subject"], "state": req["state"],
                "holder": None if req["state"] == lifecycle.UNCLAIMED
                else full_name(lifecycle.holder(req), place),
                "sent_at": req["created"],
                "late": waiting and clock.order_key(now) > clock.order_key(clock.parse(req["ack_by"]))}

    def rows(self, now, since=None, bot=None):
        """One row for each thread, newest first; with ``bot``, those it sent or was given."""
        found = []
        for mid, message in self.messages.items():
            if message["copy"]:
                continue
            row = self.row(mid, now)
            given = {full_name(h["bot"], self.messages[m]["place"])
                     for m in self.members[message["thread"]] for h in self.messages[m]["req"]["holders"]}
            if ((bot is None or bot == row["from"] or bot in given)
                    and _since(row["sent_at"], since)):
                found.append(row)
        return sorted(found, key=lambda r: (clock.order_key(clock.parse(r["sent_at"])), r["message"]),
                      reverse=True)

    def steps(self, thread):
        """What happened in one thread, in order. A bot's own words are left out and marked."""
        return [{"at": e["at"], "message": e["message"], "kind": e["kind"], "bot": e["bot"],
                 "repeat": e["repeat"], "has_words": _has_words(e),
                 "detail": None if _has_words(e) else e["detail"]}
                for e in self.happened.get(thread, [])]

    def bots(self, now, since=None):
        """Each bot with how often it sent, was asked, took, finished, said no and ran out of time."""
        tally = {}

        def of(name):
            return tally.setdefault(name, dict.fromkeys(
                ("sent", "asked", "took", "done", "said_no", "ran_out", "open"), 0))

        for name in self.registered:
            of(name)
        for row in self.rows(now, since):
            of(row["from"])["sent"] += 1
            if row["state"] in lifecycle.OPEN_STATES:
                of(row["holder"])["open"] += 1
        for e in self.events:
            if (e["bot"] and e["kind"] in _TALLY and not e["repeat"]
                    and _since(e["at"], since)):
                of(e["bot"])[_TALLY[e["kind"]]] += 1
        return [dict(bot=name, **counts) for name, counts in sorted(tally.items())]

    def between(self, start, end):
        low, high = clock.order_key(start), clock.order_key(end)
        return [e for e in self.events if low <= clock.order_key(clock.parse(e["at"])) < high]


def _since(timestamp, since):
    return since is None or clock.order_key(clock.parse(timestamp)) >= clock.order_key(since)


def full_name(bot, place):
    return bot if "@" in bot else "%s@%s" % (bot, place)


def _has_words(event):
    return event["detail"] is not None and event["kind"] not in _PLAIN


def feed_row(event):
    """One line of the stream for a program: no subject, no detail and no words."""
    return {"schema": "bianor-stream/1", **{key: event[key] for key in (
        "id", "at", "place", "thread", "message", "kind", "bot", "repeat")}}


def count(record, kind, start, end):
    """How often ``kind`` happened, or ``None`` when some root's record starts too late to say."""
    if any(begins is None or clock.order_key(begins) > clock.order_key(start) for begins in record.begins.values()):
        return None
    return sum(1 for e in record.between(start, end) if e["kind"] == kind and not e["repeat"])


# -- who looked -------------------------------------------------------------------------

def note_look(path, who, command, about, why=None):
    """Add one whole line to the list of looks and make sure it is on the disk."""
    line = json.dumps({"at": clock.format(datetime.now(timezone.utc).replace(microsecond=0)),
                       "who": who, "looked_at": command, "about": about, "why": why}) + "\n"
    left = line.encode("utf-8")
    try:
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab", 0) as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            before = os.fstat(handle.fileno()).st_size
            try:
                while left:
                    left = left[handle.write(left):]
                os.fsync(handle.fileno())
            except OSError:
                handle.truncate(before)  # no half a line for the next look to land on
                raise
        if not before:  # the file may be new, so its name must be on the disk too
            folder = os.open(os.path.dirname(path), os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
    except OSError as exc:
        raise StoreError("cannot write down this look, so nothing is shown: %s" % exc)


def looks(path):
    try:
        with open(path, encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            return [json.loads(line) for line in handle]
    except (OSError, ValueError) as exc:
        raise StoreError("cannot read the list of looks: %s" % exc)


# -- the command ------------------------------------------------------------------------

def _moment(value):
    try:
        return clock.parse(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))


def _parser():
    parser = argparse.ArgumentParser(prog="bianor-audit", description=__doc__.splitlines()[0],
                                     allow_abbrev=False)
    parser.add_argument("--settings", default=os.environ.get("BIANOR_AUDIT_SETTINGS"),
                        help="the settings file (or set BIANOR_AUDIT_SETTINGS)")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, about, since=False):
        found = commands.add_parser(name, help=about, description=about, allow_abbrev=False)
        if since:
            found.add_argument("--since", type=_moment, metavar="TIME")
        return found

    command("bots", "Every bot, with how much it sent, was asked, finished and refused.", True)
    command("bot", "The threads one bot sent or was given.", True).add_argument("bot")
    command("threads", "Every thread, newest first.", True)
    command("thread", "Everything that happened in one thread.").add_argument("thread")
    words = command("words", "What one message said, and the answer.")
    words.add_argument("message")
    words.add_argument("--why", required=True, help="kept with your name in the list of looks")
    command("looks", "Who looked at what, and when.")
    command("export", "Every bot and thread in one object, for a page to show.", True)
    for name, about in (("feed", "What happened, one JSON object a line, for a program."),
                        ("count", "How often one thing happened, or null when it is not known.")):
        found = command(name, about)
        if name == "count":
            found.add_argument("kind", choices=KINDS)
        found.add_argument("start", type=_moment)
        found.add_argument("end", type=_moment)
    return parser


def _program(given, record, out):
    if given.command == "count":
        out.write(json.dumps(count(record, given.kind, given.start, given.end)) + "\n")
    else:
        for event in record.between(given.start, given.end):
            out.write(json.dumps(feed_row(event)) + "\n")


def _thread(record, thread, now):
    return {"thread": thread, "steps": record.steps(thread), "messages": [
        record.row(mid, now) for mid in record.members.get(thread, [])]}


def _admin(given, found, who):
    """The answer to an admin's command. The look is written down once the answer is ready."""
    about, why, now = None, None, clock.now()
    since = getattr(given, "since", None)
    record = Record(found["roots"]) if given.command != "looks" else None
    if given.command == "bots":
        answer = {"bots": record.bots(now, since)}
    elif given.command == "threads":
        answer = {"threads": record.rows(now, since)}
    elif given.command == "bot":
        about, answer = given.bot, {"bot": given.bot, "threads": record.rows(now, since, given.bot)}
    elif given.command == "thread":
        about, answer = given.thread, _thread(record, given.thread, now)
        if not answer["messages"]:
            answer = {"ok": False, "reason": "unknown-thread"}
    elif given.command == "export":
        answer = {"schema": "bianor-audit-export/1", "at": clock.format(now),
                  "bots": record.bots(now, since),
                  "threads": [_thread(record, r["thread"], now) for r in record.rows(now, since)]}
    elif given.command == "words":
        about, why = given.message, text.clean(given.why).strip()
        if not why:
            raise UsageError("--why must say something")
        message = record.messages.get(about)
        answer = {"ok": False, "reason": "unknown-message"} if message is None else dict(
            record.row(about, now), body=message["req"]["body"], answers=[
                {"at": e["at"], "kind": e["kind"], "bot": e["bot"], "words": e["detail"]}
                for e in record.happened.get(message["thread"], [])
                if e["message"] == about and _has_words(e)])
    note_look(found["looks"], who, given.command, about, why)
    if given.command == "looks":
        answer = {"looks": looks(found["looks"])}
    return {"ok": True, **answer}


def main(argv=None, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    given = _parser().parse_args(argv)
    try:
        if not given.settings:
            raise UsageError("no settings: give --settings FILE or set BIANOR_AUDIT_SETTINGS")
        found = settings(given.settings)
        who = asker(found)
        program = given.command in ("feed", "count")
        if who not in found["admins"] and not (program and who in found["readers"]):
            out.write(json.dumps({"ok": False, "reason": "not-allowed",
                                  "who": who or account()}) + "\n")
            return 3
        if program:
            if clock.order_key(given.start) >= clock.order_key(given.end):
                raise UsageError("the first time must be before the second")
            try:
                record = Record(found["roots"])
            except StoreError as exc:
                if given.command == "feed":
                    raise
                err.write(json.dumps(errors.shown(exc)) + "\n")
                out.write("null\n")
                return 0
            _program(given, record, out)
            return 0
        out.write(json.dumps(_admin(given, found, who)) + "\n")
        return 0
    except UsageError as exc:
        err.write(json.dumps({"error": "usage", "message": str(exc)}) + "\n")
        return 2
    except StoreError as exc:
        err.write(json.dumps(errors.shown(exc)) + "\n")
        return 1
