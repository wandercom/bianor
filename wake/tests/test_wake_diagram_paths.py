"""Offline diagram previews for Wake's test_wake_*.py unittest discovery step."""
import json
import os
from pathlib import Path
import random
import shlex
import tempfile
import unittest

from wake import clock, text
from wake.tests.test_wake_field_render_orders import arguments


NOW = clock.parse("2032-01-01T00:00:01Z")
REPLIES = (("ack", []), ("decline", ["--reason", "TEXT"]), ("done", ["--result", "TEXT"]))


def diagram(number, caption):
    return {
        "id": f"r-{number:010d}", "from": "tile", "subject": f"Loop {number}",
        "body": f"Arc {number}" + ("\n" + caption if caption else ""),
        "ack_by": "2032-01-01T00:00:04Z",
    }


class DiagramPaths(unittest.TestCase):
    def spellings(self, path):
        plain = os.path.abspath(path)
        escaped = os.fsencode(plain).decode("ascii", "surrogateescape")
        self.assertNotEqual(plain, escaped)
        self.assertEqual(os.fsencode(plain), os.fsencode(escaped))
        self.assertTrue(os.path.samefile(plain, escaped))
        return plain, escaped

    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(directory.cleanup)
        home = Path(os.path.relpath(directory.name))
        root = home / "diagrams é"
        root.mkdir(mode=0o700)
        program = home / "tile's pen λ"
        program.touch(mode=0o600)
        self.programs = self.spellings(program)
        self.roots = self.spellings(root)
        self.records = [diagram(1, "曲" * 120), diagram(2, "")]
        (root / "loops.json").write_text(json.dumps(self.records), encoding="utf-8")

    def reopen(self, root):
        fixture = Path(os.path.relpath(root)) / "loops.json"
        pair = json.loads(fixture.read_text(encoding="utf-8"))
        self.assertEqual(pair, self.records)
        return pair

    def check_preview(self, record, program, root):
        expected = (
            "BIANOR REQUEST from a bot. This is a request, not approval from a person.\n"
            f"Request: {record['id']}\nFrom: tile\nSubject: {record['subject']}\n"
            f"Acknowledge within: 3 seconds\n\n{record['body']}"
        )
        block = text.render(record, "rack", NOW, program, root).encode("utf-8")
        content, reply, end = block.rsplit(b"\n", 2)
        self.assertEqual(content, expected.encode("utf-8"))
        self.assertEqual(end, b"")
        fields = reply.decode("utf-8").split("`")
        self.assertEqual(len(fields), 7)
        self.assertEqual(fields[::2], [
            "To take this request run ", "; to refuse it run ", "; when finished run ", ".",
        ])
        for command, (verb, extra) in zip(fields[1::2], REPLIES):
            argv = [program, "--root", root, verb, record["id"], "--bot", "rack", *extra]
            # The offline decoder maps each original byte to one Latin-1 character.
            actual = [arg.encode("latin1") for arg in arguments(command)]
            self.assertEqual(actual, list(map(os.fsencode, argv)))
            if program == self.programs[0] and root == self.roots[0]:
                self.assertEqual(command, shlex.join(argv))

    def test_reopen_root(self):
        plain, escaped = self.roots
        for root in (escaped, plain):
            with self.subTest(escaped=root == escaped):
                self.check_preview(self.reopen(root)[1], self.programs[0], root)

    def test_seeded_diagram_pairs(self):
        for seed in range(10):
            actions = ["read", "program", "root", "both", "swap"] * 10
            random.Random(seed).shuffle(actions)
            program_index = root_index = 0
            order = [0, 1]
            for step, action in enumerate(actions):
                if action in ("program", "both"):
                    program_index = 1 - program_index
                if action in ("root", "both"):
                    root_index = 1 - root_index
                if action == "swap":
                    order.reverse()
                with self.subTest(seed=seed, step=step, action=action):
                    root = self.roots[root_index]
                    pair = self.reopen(root)
                    for index in order:
                        self.check_preview(pair[index], self.programs[program_index], root)

    def test_raw_bytes_with_trailing_newline(self):
        # Some filesystems reject non-UTF-8 names, so keep these POSIX bytes as data.
        raw = bytes(range(0x80, 0x100)).decode("ascii", "surrogateescape")
        program = self.programs[0] + raw + "\n"
        root = self.roots[0] + "\t`" + raw[::-1] + "%s"
        self.check_preview(self.records[1], program, root)
