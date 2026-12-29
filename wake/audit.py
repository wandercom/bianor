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
import hashlib
import json
import os
import pwd
import sys
from datetime import datetime, timezone

from . import clock, errors, lifecycle, text
from .errors import StoreError, UsageError

SETTINGS_SCHEMA = "bianor-audit/1"
_KEYS = {"schema", "roots", "admins", "readers", "looks"}
# The detail of these events is what a bot, or the program that wakes it, wrote.
_WORDS = ("declined", "done", "wake-attempt-failed", "wake-failed")
KINDS = ("sent", "handed-on", "delivered", "acknowledged", "declined", "done", "timed-out",
         "unclaimed", "wake-attempt-failed", "wake-failed", "carried", "late-answer",
         "envelope-taken", "envelope-refused", "envelope-unwritten")
# On a copy these repeat, or guess at, what the root that sent the request decides.
_SENDER_DECIDES = ("sent", "timed-out", "unclaimed")
# These happen where the bot is and reach the sender's root later.
_ANSWERS = ("acknowledged", "declined", "done")
_TALLY = {"sent": "asked", "handed-on": "asked", "acknowledged": "took", "done": "done",
          "declined": "said_no", "timed-out": "ran_out", "wake-failed": "ran_out"}


# -- settings and state -------------------------------------------------------------

def settings(path):
    """The settings file, checked whole; anything unknown or missing is refused by name."""
    try:
        with open(path, encoding="utf-8") as handle:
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
    return found


def _state(name, root):
    """One root's state, read without its lock: the file is only ever replaced whole.

    A root that is missing or broken is an error, never an empty record.
    """
    path = os.path.join(root, "state.json")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, RecursionError) as exc:
        raise StoreError("cannot read root %s: %s" % (name, exc))
    if not isinstance(data, dict) or not {"bots", "requests", "events"} <= set(data):
        raise StoreError("root %s: %s is not a bianor-wake state file" % (name, path))
    if data.get("node") not in (None, name):
        raise StoreError("root %s calls itself %s; use that name in the settings"
                         % (name, data["node"]))
    return data


def account():
    """The account this process runs as, from the system and not from anything typed."""
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return "uid-%d" % os.geteuid()


# -- the record -----------------------------------------------------------------------

class Record:
    """The messages and events of all roots, with full names and threads joined."""

    def __init__(self, roots):
        self.messages, self.events, self.begins = {}, [], {}
        states = {name: _state(name, root) for name, root in sorted(roots.items())}
        for place, data in states.items():
            for req in data["requests"]:
                origin = req.get("origin")
                self.messages["%s/%s" % (place, req["id"])] = {
                    "place": place, "req": req,
                    "thread": "%s/%s" % ((origin["node"], origin["request"]) if origin
                                         else (place, req["id"]))}
        for mid, message in self.messages.items():
            message["copy"] = message["thread"] != mid and message["thread"] in self.messages
        for place, data in states.items():
            times = [e["at"] for e in data["events"]]
            self.begins[place] = min(map(clock.parse, times)) if times else None
            self.events += [self._event(place, n, e) for n, e in enumerate(data["events"], 1)]
        answered = {(e["thread"], e["kind"], e["bot"], e["place"]) for e in self.events}
        for e in self.events:
            home = e["bot"].rpartition("@")[2] if e["bot"] else None
            if e["kind"] in _SENDER_DECIDES:
                e["repeat"] = e["message"] is not None and self.messages[e["message"]]["copy"]
            else:
                e["repeat"] = (e["kind"] in _ANSWERS and home != e["place"]
                               and (e["thread"], e["kind"], e["bot"], home) in answered)
        self.events.sort(key=lambda e: (clock.parse(e["at"]), e["place"], e["n"]))

    def _event(self, place, n, event):
        rid = event["request"] and "%s/%s" % (place, event["request"])
        # The digest makes the id new when a state file is started again from nothing.
        digest = hashlib.sha256(json.dumps(event, sort_keys=True).encode("utf-8")).hexdigest()[:12]
        return {"id": "%s/%d-%s" % (place, n, digest), "at": event["at"], "place": place, "n": n,
                "thread": self.messages[rid]["thread"] if rid in self.messages else None,
                "message": rid if rid in self.messages else None, "kind": event["kind"],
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
                "late": waiting and now > clock.parse(req["ack_by"])}

    def rows(self, now, since=None, bot=None):
        """One row for each thread, newest first; with ``bot``, those it sent or was given."""
        found = []
        for mid, message in self.messages.items():
            row = self.row(mid, now)
            given = {full_name(h["bot"], message["place"]) for h in message["req"]["holders"]}
            if (not message["copy"] and (bot is None or bot == row["from"] or bot in given)
                    and (since is None or clock.parse(row["sent_at"]) >= since)):
                found.append(row)
        return sorted(found, key=lambda r: (clock.parse(r["sent_at"]), r["message"]), reverse=True)

    def steps(self, thread):
        """What happened in one thread, in order. A bot's own words are left out and marked."""
        return [{"at": e["at"], "message": e["message"], "kind": e["kind"], "bot": e["bot"],
                 "repeat": e["repeat"], "has_words": e["kind"] in _WORDS,
                 "detail": None if e["kind"] in _WORDS else e["detail"]}
                for e in self.events if e["thread"] == thread]

    def bots(self, now, since=None):
        """Each bot with how often it sent, was asked, took, finished, said no and ran out of time."""
        tally = {}

        def of(name):
            return tally.setdefault(name, dict.fromkeys(
                ("sent", "asked", "took", "done", "said_no", "ran_out", "open"), 0))

        for row in self.rows(now, since):
            of(row["from"])["sent"] += 1
            if row["state"] in lifecycle.OPEN_STATES:
                of(row["holder"])["open"] += 1
        for e in self.events:
            if (e["bot"] and e["kind"] in _TALLY and not e["repeat"]
                    and (since is None or clock.parse(e["at"]) >= since)):
                of(e["bot"])[_TALLY[e["kind"]]] += 1
        return [dict(bot=name, **counts) for name, counts in sorted(tally.items())]

    def between(self, start, end):
        return [e for e in self.events if start <= clock.parse(e["at"]) < end]


def full_name(bot, place):
    return bot if "@" in bot else "%s@%s" % (bot, place)


def feed_row(event):
    """One line of the stream for a program: no subject, no detail and no words."""
    return {"schema": "bianor-stream/1", **{key: event[key] for key in (
        "id", "at", "place", "thread", "message", "kind", "bot", "repeat")}}


def count(record, kind, start, end):
    """How often ``kind`` happened, or ``None`` when some root's record starts too late to say."""
    if any(begins is None or begins > start for begins in record.begins.values()):
        return None
    return sum(1 for e in record.between(start, end) if e["kind"] == kind and not e["repeat"])


# -- who looked -------------------------------------------------------------------------

def note_look(path, who, command, about, why=None):
    """Add one line to the list of looks and make sure it is on the disk."""
    line = json.dumps({"at": clock.format(datetime.now(timezone.utc).replace(microsecond=0)),
                       "who": who, "looked_at": command, "about": about, "why": why}) + "\n"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        raise StoreError("cannot write down this look, so nothing is shown: %s" % exc)


def looks(path):
    try:
        with open(path, encoding="utf-8") as handle:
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
        record.row(mid, now) for mid, m in record.messages.items() if m["thread"] == thread]}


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
            return {"ok": False, "reason": "unknown-thread"}
    elif given.command == "export":
        answer = {"schema": "bianor-audit-export/1", "at": clock.format(now),
                  "bots": record.bots(now, since),
                  "threads": [_thread(record, r["thread"], now) for r in record.rows(now, since)]}
    elif given.command == "words":
        about, why = given.message, text.clean(given.why).strip()
        if not why:
            raise UsageError("--why must say something")
        if about not in record.messages:
            return {"ok": False, "reason": "unknown-message"}
        req = record.messages[about]["req"]
        answer = dict(record.row(about, now), body=req["body"], answers=[
            {"at": e["at"], "kind": e["kind"], "bot": e["bot"], "words": e["detail"]}
            for e in record.events if e["message"] == about and e["kind"] in _WORDS])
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
        found, who = settings(given.settings), account()
        program = given.command in ("feed", "count")
        if who not in found["admins"] and not (program and who in found["readers"]):
            out.write(json.dumps({"ok": False, "reason": "not-allowed", "who": who}) + "\n")
            return 3
        if program:
            if given.start >= given.end:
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
