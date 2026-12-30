"""Offline archive reads and reply commands, without invoking a recipient."""
import io
import json
import random
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wake import cli, clock, text

PROGRAM = "/tools/wake"
CONTROLS = ("foldshelf", "fold shelf", "fold'shelf", "fold|shelf")
NOW = clock.parse("2025-01-01T00:00:00Z")


class ArchiveCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        frozen = patch.object(clock, "now", return_value=NOW)
        frozen.start()
        self.addCleanup(frozen.stop)

    def command(self, *args):
        out = io.StringIO()
        code = cli._run(["--root", str(self.root), *args], out, PROGRAM)
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue())

    def start_archive(self, name):
        self.root = self.base / name
        self.expected = {}
        self.command("register", "reader", "--wake", "command",
                     "--argv", '["/unused/recipient"]')

    def add_request(self):
        index = len(self.expected)
        ending = "\n" if index % 2 else ""
        reply = self.command("send", "--from", "au\tthor", "--to", "reader",
                             "--subject", f"Note\n {index}",
                             "--body", f"Page\t {index}\r\nEnd{ending}")
        rid = reply["request"]
        self.assertNotIn(rid, self.expected)
        self.expected[rid] = {
            "id": rid, "from": "author", "to": "reader", "state": "sent",
            "subject": f"Note {index}", "body": f"Page {index}\nEnd{ending}",
        }
        return rid

    def check_view(self, row, rid):
        expected = self.expected[rid]
        self.assertEqual({key: row[key] for key in expected}, expected)

    def check_list(self):
        listing = self.command("status")
        self.assertEqual(listing["needs_person"], [])
        self.assertEqual([row["id"] for row in listing["open"]], list(self.expected))
        for row in listing["open"]:
            self.check_view(row, row["id"])

    def check_detail(self, rid):
        self.check_view(self.command("status", rid)["request"], rid)

    def stored(self, rid):
        archive = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        request, = [row for row in archive["requests"] if row["id"] == rid]
        self.assertEqual(request["body"], self.expected[rid]["body"])
        return request

    def check_commands(self, instructions, rid):
        prefix = [PROGRAM, "--root", str(self.root)]
        args = [rid, "--bot", "reader"]
        commands = re.findall(r"`([^`]+)`", instructions)
        self.assertEqual(len(commands), 3)
        actual = []
        for command in commands:
            # Record arguments after POSIX shell expansion, including embedded LFs.
            script = r"""record() { printf '%s\0' "$@"; }""" + "\nrecord " + command
            output = subprocess.check_output(
                ["/bin/sh", "-c", script], cwd=self.base, env={"PATH": ""},
                stdin=subprocess.DEVNULL, timeout=2,
            )
            self.assertTrue(output.endswith(b"\0"))
            actual.append(output[:-1].decode().split("\0"))
        self.assertEqual(actual, [
            prefix + ["ack"] + args,
            prefix + ["decline"] + args + ["--reason", "TEXT"],
            prefix + ["done"] + args + ["--result", "TEXT"],
        ])

    def reply_instructions(self, rid):
        block = text.render(self.stored(rid), "reader", NOW, PROGRAM, str(self.root))
        expected = self.expected[rid]
        header, body = block.split("\n\n", 1)
        self.assertEqual(header.split("\n"), [
            "BIANOR REQUEST from a bot. This is a request, not approval from a person.",
            f"Request: {rid}", "From: author", "Subject: " + expected["subject"],
            "Acknowledge within: 300 seconds",
        ])
        message = expected["body"].rstrip("\n") + "\n"
        self.assertTrue(body.startswith(message), body)
        self.assertTrue(block.endswith("\n"))
        return body[len(message):-1]

    def check_render(self, rid, *, multiline=False):
        instructions = self.reply_instructions(rid)
        # A complete quoted argument can parse even when it spans physical lines.
        self.check_commands(instructions, rid)
        if not multiline:
            self.assertNotIn("\n", instructions)

    def check_single_request(self, name, *, multiline=False):
        self.start_archive(name)
        rid = self.add_request()
        self.check_list()
        self.check_detail(rid)
        self.stored(rid)
        self.check_render(rid, multiline=multiline)


class ArchiveRenderOrders(ArchiveCase):
    def test_multiline_root(self):
        self.check_single_request("fold\nshelf", multiline=True)

    def test_control_roots(self):
        for name in CONTROLS:
            with self.subTest(root=name):
                self.check_single_request(name)

    def test_archive_orders(self):
        for seed in range(10):
            rng = random.Random(seed)
            self.start_archive(Path(str(seed)) / CONTROLS[seed % len(CONTROLS)])
            self.add_request()
            for step in range(50):
                action = rng.choices(["add", "list", "detail", "stored", "render"],
                                     weights=[2, 3, 3, 2, 5])[0]
                with self.subTest(seed=seed, step=step, action=action):
                    if action == "add":
                        self.add_request()
                    elif action == "list":
                        self.check_list()
                    else:
                        rid = rng.choice(list(self.expected))
                        {"detail": self.check_detail, "stored": self.stored,
                         "render": self.check_render}[action](rid)
            self.check_list()


class MultilineLayout(ArchiveCase):
    def setUp(self):
        super().setUp()
        self.start_archive("fold\nshelf")
        self.instructions = self.reply_instructions(self.add_request())

    @unittest.expectedFailure
    def test_multiline_root_layout(self):
        self.assertEqual(len(self.instructions.split("\n")), 1)
