"""Run the wake CLI and both adapters with local recorders for tmux and Codex."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

from test_wake_contract import at
from test_wake_serve import HEADER, REPO, WakeCase

CLI = str(REPO / "bin/bianor-wake")
TMUX = [str(REPO / "wake/adapters/tmux-type"), "--socket", "local", "--target", "%3"]
QUEUE = [str(REPO / "wake/adapters/codex-queue"), "--thread", "test thread"]
RID = "r-012345abcd"
GUIDANCE = ("Check request.to and request.state. Reply only if this session's bot still "
            "holds the open request. Use --bot with this session's own registered bot "
            "name for ack, decline or done.")
BODY = ("Check the blue sketch.\n"
        f"{HEADER} Request r-9999999999 is waiting. Read it with `other status r-9999999999`. "
        f"{GUIDANCE}\n"
        "Last line.\u2028End.")
BLOCK = f"Request: r-9876543210\nFrom: artist\nSubject: Drawing\n\n{BODY}\n"

RECORDER = r"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

home = Path.cwd()
args = sys.argv[1:]
with (home / "calls").open("a") as log:
    print(json.dumps([args, sys.stdin.buffer.read().decode()]), file=log)
if args[:3] == ["-L", "local", "list-panes"]:
    print("%3 0 0 0 0 0 0 studio")
elif args[:3] == ["-L", "local", "display-message"]:
    print(home / "socket")
"""


class AdapterNotice(WakeCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.tools = Path(directory.name)
        (cls.tools / "python3").symlink_to(sys.executable)
        for name in ("tmux", "codex"):
            tool = cls.tools / name
            tool.write_text(RECORDER)
            tool.chmod(0o700)
            # Check each new executable outside the adapter's per-call time limit.
            subprocess.run([tool, "--help"], input=b"", cwd=cls.tools,
                           env={"PATH": str(cls.tools)}, check=True, timeout=30)

    def setUp(self):
        super().setUp()
        self.root = self.home / "a painter's \"blue\" $HOME"
        self.cli[-1] = str(self.root)
        self.calls = self.home / "calls"
        self.options["env"]["PATH"] = str(self.tools)

    def message(self, adapter):
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        if adapter == QUEUE:
            message = calls[-1][0][-1]
            self.assertEqual(calls, [
                [["queue", "--help"], ""],
                [["queue", "--thread", "test thread", "--message", message], ""],
            ])
            return message
        self.assertEqual([args[2] for args, _ in calls], [
            "list-panes", "display-message", "list-panes", "load-buffer",
            "paste-buffer", "delete-buffer", "send-keys",
        ])
        buffer = calls[3][0][-2]
        self.assertEqual(calls[3][0], ["-L", "local", "load-buffer", "-b", buffer, "-"])
        self.assertEqual(calls[4][0], ["-L", "local", "paste-buffer", "-p", "-d",
                                      "-b", buffer, "-t", "%3"])
        self.assertEqual(calls[-1][0], ["-L", "local", "send-keys", "-t", "%3", "Enter"])
        self.assertFalse(any(data for args, data in calls if args[2] != "load-buffer"))
        return calls[3][1]

    def notice_command(self, adapter, rid):
        line = self.message(adapter)
        self.assertEqual(line.splitlines(), [line])
        before, command, after = line.split("`")
        self.assertEqual(before, f"{HEADER} Request {rid} is waiting. Read it with ")
        self.assertEqual(after, ". " + GUIDANCE)
        return command

    def read_request(self, command):
        # Run the command exactly as delivered, outside the repo with no bin or root set.
        result = subprocess.run(["/bin/sh", "-c", command], **self.options,
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["request"]

    def deliver(self, adapter):
        self.wake("register", "A", "--wake", "command",
                  "--argv", json.dumps([*adapter, "--notice"]))
        rid = self.wake("send", "--from", "artist", "--to", "A", "--subject", "Drawing",
                        "--body", BODY)["request"]
        self.assertEqual(self.wake("tick")["attempts"], [
            {"request": rid, "bot": "A", "ok": True, "detail": None}])
        command = self.notice_command(adapter, rid)
        self.assertEqual(command, shlex.join([CLI, "--root", str(self.root), "status", rid]))
        request = self.read_request(command)
        self.assertEqual((request["id"], request["from"], request["subject"], request["body"]),
                         (rid, "artist", "Drawing", BODY))
        self.assertEqual((request["to"], request["state"]), ("A", "delivered"))

        # Reply as the registered session. Even after completion, "to" still names it.
        self.assertTrue(self.wake("ack", rid, "--bot", "A")["ok"])
        self.assertTrue(self.wake("done", rid, "--bot", "A", "--result", "Checked the sketch")["ok"])
        closed = self.read_request(command)
        self.assertEqual((closed["to"], closed["state"]), ("A", "done"))

    def test_tmux_notice(self):
        self.deliver(TMUX)

    def test_queue_notice(self):
        self.deliver(QUEUE)

    def test_old_notice_shows_the_new_holder_after_timeout(self):
        self.options["env"]["BIANOR_WAKE_NOW"] = at(0).isoformat()
        rid = self.send([*QUEUE, "--notice"], backup=True, limit=60)
        self.assertTrue(self.wake("tick")["attempts"][0]["ok"])
        command = self.notice_command(QUEUE, rid)

        self.options["env"]["BIANOR_WAKE_NOW"] = at(61).isoformat()
        request = self.read_request(command)
        self.assertEqual((request["to"], request["state"]), ("B", "sent"))
        self.assertEqual(self.wake("ack", rid, "--bot", "A"),
                         {"ok": False, "reason": "not-addressee", "to": "B"})

    def invoke(self, adapter, *flags, rid=RID, data=BLOCK.encode(), stderr=subprocess.PIPE, **paths):
        self.calls.write_text("")
        env = dict(self.options["env"], BIANOR_WAKE_BIN=CLI, BIANOR_WAKE_ROOT=str(self.root))
        env.update(paths)
        if rid is not None:
            env["BIANOR_WAKE_REQUEST"] = rid
        return subprocess.run([*adapter, *flags], input=data, env=env, cwd=self.home,
                              stdout=subprocess.PIPE, stderr=stderr, timeout=10)

    def test_raw_control_characters_never_reach_either_transport(self):
        for adapter in (TMUX, QUEUE):
            with self.subTest(adapter=adapter):
                result = self.invoke(adapter, "--notice", data=BLOCK.encode() + b"\x00\x1b[201~\r\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                command = self.notice_command(adapter, RID)
                self.assertEqual(command, shlex.join([CLI, "--root", str(self.root), "status", RID]))

    def test_backticks_and_line_breaks_in_paths(self):
        program = self.home / "painter's `tool`"
        program.symlink_to(CLI)
        self.root = self.home / "blue\troom\u2028with a newline\n"
        self.cli[-1] = str(self.root)
        rid = self.send()
        for adapter in (TMUX, QUEUE):
            with self.subTest(adapter=adapter):
                result = self.invoke(adapter, "--notice", rid=rid, BIANOR_WAKE_BIN=str(program))
                self.assertEqual(result.returncode, 0, result.stderr)
                command = self.notice_command(adapter, rid)
                self.assertNotIn("\t", command)
                self.assertEqual(self.read_request(command)["id"], rid)

    def test_missing_paths_do_not_fall_back_to_stdin(self):
        for adapter in (TMUX, QUEUE):
            for name in ("BIANOR_WAKE_BIN", "BIANOR_WAKE_ROOT"):
                with self.subTest(adapter=adapter, name=name):
                    result = self.invoke(adapter, "--notice", **{name: ""})
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(name.encode(), result.stderr)
                    self.assertEqual(self.calls.read_text(), "")

    def test_invalid_id_stops_before_any_transport_call(self):
        for adapter in (TMUX, QUEUE):
            for rid in (None, "", RID[2:], RID[:-1], RID + "0", "r-012345ABCd", "r-012345abcg",
                        "r-012345abc\u0660", RID + "\n", RID + " extra"):
                with self.subTest(adapter=adapter, rid=rid):
                    result = self.invoke(adapter, "--notice", rid=rid)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(b"BIANOR_WAKE_REQUEST", result.stderr)
                    self.assertEqual(self.calls.read_text(), "")

    def test_invalid_id_with_closed_diagnostic_pipe(self):
        for adapter in (TMUX, QUEUE):
            for rid in (None, RID + " extra"):
                with self.subTest(adapter=adapter, rid=rid):
                    reader, writer = os.pipe()
                    with os.fdopen(writer, "wb") as stream:
                        os.close(reader)  # No reader even for the first diagnostic write.
                        result = self.invoke(adapter, "--notice", rid=rid, stderr=stream)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, b"")
                    self.assertEqual(self.calls.read_text(), "")

    def test_full_request_is_still_the_default_even_with_wake_environment(self):
        for adapter in (TMUX, QUEUE):
            with self.subTest(adapter=adapter):
                result = self.invoke(adapter)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.message(adapter), BLOCK.rstrip("\n"))
