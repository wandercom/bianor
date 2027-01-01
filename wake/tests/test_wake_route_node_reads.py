"""Peer listings and lock-free previews of private, restored state files."""

import fcntl
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wake import commands
from wake.errors import StoreError
from wake.store import Store, peek_node


def state_bytes(**fields):
    state = dict(bots={}, requests=[], events=[], **fields)
    return json.dumps(state, separators=(",", ":")).encode("utf-8")


def check_unlocked(root):
    with (root / "lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


class RouteNodeReads(unittest.TestCase):
    def test_invalid_node_rejected_before_yield(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(root)
            path = root / "state.json"
            for name in ("", "A", "a_b", "a" * 33, False, 0, [], {}):
                with self.subTest(name=name):
                    original = state_bytes(node=name)
                    path.write_bytes(original)
                    with self.assertRaises(StoreError):
                        with store.transaction():
                            self.fail("invalid node reached the transaction body")
                    self.assertEqual(path.read_bytes(), original)
                    check_unlocked(root)

    def check_preview(self, store, listing):
        expected = None if listing is None else listing["node"]
        with patch("wake.store.fcntl.flock", side_effect=AssertionError("preview took a lock")):
            self.assertEqual(peek_node(store.root), expected)

    def check_peers(self, store, listing):
        if listing is None:
            with self.assertRaises(StoreError):
                commands.peers(store)
        else:
            self.assertEqual(commands.peers(store), listing)
        check_unlocked(store.root)

    def test_reordered_reads_and_restores(self):
        unnamed = {"ok": True, "node": None, "peers": []}
        longest = "a-" + "9" * 30
        fixtures = [
            (state_bytes(), unnamed),
            (state_bytes(node=None), unnamed),
            (state_bytes(node=""), None),
            (state_bytes(node="a"), {"ok": True, "node": "a", "peers": []}),
            (state_bytes(node=longest, peers=["z", "b"]),
             {"ok": True, "node": longest, "peers": ["b", "z"]}),
        ]
        for seed in range(10):
            rng = random.Random(seed)
            # Five restores of each fixture, two reads per restore, 50 actions.
            restores = fixtures * 5
            rng.shuffle(restores)
            with tempfile.TemporaryDirectory() as directory:
                store = Store(Path(directory))
                path = store.root / "state.json"
                readers = [self.check_preview, self.check_peers]
                for index, (original, listing) in enumerate(restores):
                    path.write_bytes(original)
                    rng.shuffle(readers)
                    for read in readers:
                        with self.subTest(seed=seed, index=index, state=original,
                                          reader=read.__name__):
                            read(store, listing)
                            self.assertEqual(path.read_bytes(), original)
