"""Offline status reads of interrupted and restored state files."""

import fcntl
import random
import sys
import tempfile
import time
import unittest
from pathlib import Path

from wake import commands
from wake.errors import StoreError
from wake.store import Store


class SketchDepth(unittest.TestCase):
    def test_interrupted_reads_and_recovery(self):
        start = time.monotonic()
        prefix = b'{"bots":{},"requests":[],"events":['
        # Leave room for unittest, the transaction and JSON codec frames.
        supported = min(900, sys.getrecursionlimit() - 100)
        excessive = max(9991, sys.getrecursionlimit() + 100)
        for seed in range(10):
            rng = random.Random(seed)
            with tempfile.TemporaryDirectory() as root:
                store = Store(root)
                path = Path(root) / "state.json"
                depths = [9991, 9990, supported, excessive, rng.randrange(supported)]
                rng.shuffle(depths)
                for depth in depths:
                    interrupted = prefix + b'[' * depth
                    # Reuse request IDs across restores with different event data.
                    event = b'{"request":"r-%010d","detail":%d}' % (
                        rng.randrange(2), rng.randrange(10000))
                    deep = prefix + b'[' * supported + event + b']' * supported + b']}'
                    restored = prefix + event + b']}'
                    for content in (interrupted, restored, interrupted, deep, restored):
                        path.write_bytes(content)
                        for repeat in range(2):
                            with self.subTest(seed=seed, depth=depth, repeat=repeat):
                                if content == interrupted:
                                    with self.assertRaises(StoreError) as error:
                                        commands.status(store, None)
                                    if depth == excessive:
                                        self.assertIsInstance(error.exception.__context__,
                                                              RecursionError)
                                    elif depth <= supported:
                                        self.assertIsInstance(error.exception.__context__,
                                                              ValueError)
                                else:
                                    self.assertTrue(commands.status(store, None)["ok"])
                                self.assertEqual(path.read_bytes(), content)
                                with (Path(root) / "lock").open("rb") as lock:
                                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertLess(time.monotonic() - start, 30)
