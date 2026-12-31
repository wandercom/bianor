"""Shared fixtures for the reply-path tests. It holds no test of its own.

Oracle for every expected value in the reply-path suites: the task
`.factory/tasks/wake-command-path.md` and the Validator's interface decisions
(last line = the old line with each `bianor-wake` replaced by
`Q(BIN) --root Q(ROOT)`, `Q` being `shlex.quote`; BIN and ROOT exact text for
canonical paths). A backtick would end the printed command early, so `Q` spells
a path that holds one through `printf`, as octal 140. Nothing is read from the
tool's code.

Real tool, driven as a subprocess; no imports from `wake`, no patching.
The only stand-ins are wake commands (a small recorder program) registered
through the tool's own `register --wake command`.
"""

import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
CLI = REPO / "bin" / "bianor-wake"
NOW = "2026-01-01T00:00:00Z"
SYSTEM_PATH = "/usr/bin:/bin"
FIRST = "BIANOR REQUEST from a bot. This is a request, not approval from a person."
BODY = "Review café\nsecond line"

RECORDER = r'''
import json, os, sys
data = sys.stdin.buffer.read()
rid = os.environ.get("BIANOR_WAKE_REQUEST")
names = ("BIANOR_WAKE_BIN", "BIANOR_WAKE_ROOT", "BIANOR_WAKE_REQUEST")
record = {"stdin": data.decode("utf-8"), "env": {k: os.environ.get(k) for k in names}}
path = os.path.join(sys.argv[1], "%s.json" % rid)
with open(path + ".part", "w", encoding="utf-8") as out:
    json.dump(record, out)
os.replace(path + ".part", path)
'''


def block(rid, bot, root, program=CLI, sender="sender", subject="review", body="patch",
          seconds=300, previous=()):
    """The whole rendered block, as the interface decisions define it (final newline included)."""
    lines = [FIRST, "Request: " + rid, "From: " + sender, "Subject: " + subject,
             "Acknowledge within: %d seconds" % seconds]
    if previous:
        lines.append("Handed on from: " + ", ".join(previous))
    lines.append("")
    lines.extend(body.split("\n"))
    lines.append(last_line_for(rid, bot, root, program))
    return "\n".join(lines) + "\n"


def quoted(path):
    """``path`` as one shell word with no backtick in it."""
    if "`" not in path:
        return shlex.quote(path)
    pieces = path.split("`")
    return '"$(printf \'%s\' %s)"' % ("\\140".join(["%s"] * len(pieces)), shlex.join(pieces))


def last_line_for(rid, bot, root, program=CLI):
    prefix = "%s --root %s" % (quoted(str(program)), quoted(str(root)))
    return ("To take this request run `%s ack %s --bot %s`; to refuse it run `%s decline %s "
            "--bot %s --reason TEXT`; when finished run `%s done %s --bot %s --result TEXT`."
            % (prefix, rid, bot, prefix, rid, bot, prefix, rid, bot))


def last_line(text):
    assert text.endswith("\n"), "block does not end with a newline: %r" % text[-80:]
    return text[:-1].split("\n")[-1]


_TAKE = "To take this request run `"
_REFUSE = "`; to refuse it run `"
_FINISH = "`; when finished run `"
_END = "`."


def commands(line):
    """The three commands between the pinned markers, exactly as printed."""
    assert line.startswith(_TAKE) and line.endswith(_END), "unexpected last line: %r" % line
    parts = line[len(_TAKE):-len(_END)].split(_REFUSE)
    assert len(parts) == 2, "cannot find the refuse marker once in: %r" % line
    middle = parts[1].split(_FINISH)
    assert len(middle) == 2, "cannot find the finish marker once in: %r" % line
    return parts[0], middle[0], middle[1]


_probe = []


def system_python_problem():
    """None when `/usr/bin/env python3` finds Python 3.9+ in the system folders, else the reason."""
    if not _probe:
        try:
            p = subprocess.run(
                ["/usr/bin/env", "-i", "PATH=" + SYSTEM_PATH, "python3", "-c",
                 "import sys; print(sys.version_info[0] * 100 + sys.version_info[1])"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=20)
            found = int(p.stdout.decode().strip() or 0) if p.returncode == 0 else 0
        except (OSError, ValueError, subprocess.TimeoutExpired):
            found = 0
        _probe.append(None if found >= 309 else
                      "`/usr/bin/env python3` with PATH=%s finds no Python 3.9+" % SYSTEM_PATH)
    return _probe[0]


class Result:
    def __init__(self, argv, code, out, err):
        self.argv, self.code, self.out, self.err = argv, code, out, err

    def __repr__(self):
        return "Result(argv=%r, code=%r, stdout=%r, stderr=%r)" % (
            self.argv, self.code, self.out, self.err)

    def text(self):
        return self.out.decode("utf-8")

    def json(self):
        lines = self.out.decode("utf-8").splitlines()
        assert len(lines) == 1, "expected one JSON line: %r" % self
        return json.loads(lines[0])


def kill_group(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass


DEFAULT = object()


class Case(unittest.TestCase):
    """Every test has its own canonical temporary tree and builds its own environments."""

    def setUp(self):
        self.assertTrue(CLI.is_file(), "no real tool at %s" % CLI)
        base = tempfile.mkdtemp(prefix="replypath-")
        self.addCleanup(shutil.rmtree, base, True)
        # macOS: /var is a link to /private/var; the exact-text cases need canonical paths.
        self.tmp = Path(os.path.realpath(base))
        for name in ("cwd", "elsewhere", "toolhome", "shhome", "roots", "rec"):
            (self.tmp / name).mkdir()
        self.cwd = self.tmp / "cwd"              # where ordinary tool calls start
        self.elsewhere = self.tmp / "elsewhere"  # where rendered commands are run: not the repo,
        self.roots = self.tmp / "roots"          # and not the parent of any root
        self.root = self.roots / "my root"
        script = self.tmp / "stand-in.py"
        script.write_text(RECORDER, encoding="utf-8")
        self.recorder_argv = [sys.executable, str(script), str(self.tmp / "rec")]

    # ---- processes -------------------------------------------------------------------

    def run_process(self, argv, cwd, env, stdin=b"", timeout=30):
        p = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True)
        try:
            out, err = p.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_group(p)
            out, err = p.communicate()
            self.fail("timed out after %ss: %r\nstdout=%r\nstderr=%r" % (timeout, argv, out, err))
        finally:
            kill_group(p)  # nothing a command left behind outlives the test
        return Result(argv, p.returncode, out, err)

    def spawn(self, argv, cwd, env):
        """A long-running process; ended and reaped when the test is over."""
        p = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True)

        def reap():
            kill_group(p)
            p.communicate()
        self.addCleanup(reap)
        return p

    def env(self, **extra):
        env = {"PATH": SYSTEM_PATH, "HOME": str(self.tmp / "toolhome"), "PYTHONUTF8": "1",
               "PYTHONNOUSERSITE": "1", "BIANOR_WAKE_NOW": NOW}
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return env

    def argv(self, *args, root=DEFAULT, program=None):
        root = self.root if root is DEFAULT else root
        prefix = [] if root is None else ["--root", str(root)]
        return [sys.executable, str(program or CLI), *prefix, *map(str, args)]

    def tool(self, *args, root=DEFAULT, program=None, cwd=None, stdin=b"", timeout=30, **env):
        return self.run_process(self.argv(*args, root=root, program=program),
                                cwd or self.cwd, self.env(**env), stdin, timeout)

    def ok(self, *args, **kw):
        r = self.tool(*args, **kw)
        self.assertEqual(r.code, 0, r)
        obj = r.json()
        self.assertIs(obj.get("ok"), True, r)
        return obj

    def sh(self, command, cwd=None):
        """A session running a line it was given: `sh -c`, from another working directory,
        with an environment built from nothing. The clock is frozen to the same instant as
        the tool's own runs (NOW), so a request sent under the frozen clock is not overdue
        and is not handed on by real time; it is neither PATH nor one of the two variables
        that must be absent."""
        env = {"PATH": SYSTEM_PATH, "HOME": str(self.tmp / "shhome"), "BIANOR_WAKE_NOW": NOW}
        return self.run_process(["/bin/sh", "-c", command], cwd or self.elsewhere, env)

    # ---- domain helpers --------------------------------------------------------------

    def send(self, to, subject="review", body="patch", **kw):
        return self.ok("send", "--from", "sender", "--to", to, "--subject", subject,
                       "--body", body, **kw)["request"]

    def wait(self, bot, **kw):
        r = self.tool("wait", bot, "--timeout", "5", **kw)
        self.assertEqual(r.code, 0, r)
        return r.text()

    def register_recorder(self, bot, **kw):
        self.ok("register", bot, "--wake", "command", "--argv",
                json.dumps(self.recorder_argv), **kw)

    def recorded(self, rid):
        path = self.tmp / "rec" / (rid + ".json")
        self.assertTrue(path.is_file(), "the wake command never ran for %s" % rid)
        return json.loads(path.read_text(encoding="utf-8"))

    def events(self, rid, **kw):
        return [(e["kind"], e["bot"], e["detail"]) for e in self.ok("log", rid, **kw)["events"]]

    def reply_all(self, text1, rid1, text2, rid2, **kw):
        """Run the three printed commands unchanged: `ack` then `done` on request 1 (result is the
        word TEXT) and `decline` on request 2 (reason TEXT), each judged by its reply and by
        `status` / `log` afterwards, on the root the line names."""
        ack, _, done = commands(last_line(text1))
        _, decline, _ = commands(last_line(text2))
        for command, rid, want in ((ack, rid1, {"state": "acknowledged", "to": "A"}),
                                   (done, rid1, {"state": "done", "to": "A"}),
                                   (decline, rid2, {"state": "sent", "to": "B"})):
            r = self.sh(command)
            self.assertEqual(r.code, 0, (command, r))
            reply = r.json()
            self.assertIs(reply["ok"], True, (command, r))
            self.assertEqual(reply["request"], rid)
            for key, value in want.items():
                self.assertEqual(reply[key], value, (command, r))
        first = self.ok("status", rid1, **kw)["request"]
        self.assertEqual((first["state"], first["to"], first["result"]), ("done", "A", "TEXT"))
        second = self.ok("status", rid2, **kw)["request"]
        self.assertEqual((second["state"], second["to"]), ("sent", "B"))
        done_events = self.events(rid1, **kw)
        self.assertEqual([(k, b) for k, b, _ in done_events], [
            ("sent", "A"), ("delivered", "A"), ("acknowledged", "A"), ("done", "A")])
        self.assertEqual(done_events[3][2], "TEXT")
        declined = self.events(rid2, **kw)
        self.assertEqual([(k, b) for k, b, _ in declined], [
            ("sent", "A"), ("delivered", "A"), ("declined", "A"), ("handed-on", "B")])
        self.assertEqual(declined[2][2], "TEXT")
        # No command strayed into the directory it ran from or into $HOME.
        self.assertEqual(os.listdir(self.elsewhere), [])
        # The system python3 caches bytecode under HOME by itself (Apple's: Library/Caches), lazily
        # and module by module, so the tree cannot be compared before and after. What a wrong
        # line could leave there (a state file, a lock, a planted `touch`) is a regular file
        # that is not interpreter bytecode: none may exist.
        strays = [f for f in self.tree(self.tmp / "shhome")
                  if os.path.isfile(f) and not f.endswith(".pyc")]
        self.assertEqual(strays, [])

    @staticmethod
    def tree(folder):
        found = []
        for here, dirs, files in os.walk(str(folder)):
            found.extend(os.path.join(here, n) for n in dirs + files)
        return sorted(found)

    def scenario_wait(self, root, program=None, **kw):
        """Listener way: two requests, their blocks printed by `wait`, all three commands run."""
        kw = dict(kw, root=root, program=program)
        for bot in ("A", "B"):
            self.ok("register", bot, "--wake", "listener", **kw)
        rid1 = self.send("A", **kw)
        text1 = self.wait("A", **kw)
        self.assertEqual(text1, block(rid1, "A", root, program or CLI))
        rid2 = self.send("A,B", subject="second", **kw)
        text2 = self.wait("A", **kw)
        self.assertEqual(text2, block(rid2, "A", root, program or CLI, subject="second"))
        self.reply_all(text1, rid1, text2, rid2, **kw)

    def scenario_command(self, root, program=None, **kw):
        """Command way: the blocks a wake command received on stdin, all three commands run."""
        kw = dict(kw, root=root, program=program)
        for bot in ("A", "B"):
            self.register_recorder(bot, **kw)
        rid1 = self.send("A", **kw)
        self.ok("tick", **kw)
        text1 = self.recorded(rid1)["stdin"]
        self.assertEqual(text1, block(rid1, "A", root, program or CLI))
        rid2 = self.send("A,B", subject="second", **kw)
        self.ok("tick", **kw)
        text2 = self.recorded(rid2)["stdin"]
        self.assertEqual(text2, block(rid2, "A", root, program or CLI, subject="second"))
        self.reply_all(text1, rid1, text2, rid2, **kw)
