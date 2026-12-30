"""Offline reads of private state files with untrusted node names."""
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wake.store import peek_node


class PeekNodeNames(unittest.TestCase):
    def fixture(self, fields, peers=(), description=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        state = dict(bots={}, requests=[], events=[], peers=peers, **fields)
        if description is not None:
            state["description"] = description
        path = root / "state.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(state), encoding="utf-8")
        return root

    def test_empty(self):
        self.assertIsNone(peek_node(self.fixture({"node": ""})))

    def test_too_long(self):
        self.assertIsNone(peek_node(self.fixture({"node": "a" * 33})))

    def test_max_length(self):
        name = "a" * 32
        self.assertEqual(peek_node(self.fixture({"node": name})), name)

    def test_missing(self):
        self.assertIsNone(peek_node(self.fixture({})))

    @patch("wake.store.fcntl.flock", side_effect=AssertionError("unexpected lock"))
    def test_alternating_reads(self, flock):
        for seed in range(10):
            rng = random.Random(seed)
            name = "node-" + str(rng.randrange(10000))
            for peers in ([], ["east", "west"]):
                for description in ("", "x" * 4096):
                    with self.subTest(seed=seed, peers=peers, size=len(description)):
                        good = self.fixture({"node": name}, peers, description)
                        bad = self.fixture({"node": name + "_"}, peers, description)
                        for root, expected in [(good, name), (bad, None)] * 3:
                            path = root / "state.json"
                            before = path.stat()
                            self.assertEqual(peek_node(root), expected)
                            self.assertEqual(list(root.iterdir()), [path])
                            self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
                            self.assertEqual(path.stat().st_ino, before.st_ino)
        flock.assert_not_called()
