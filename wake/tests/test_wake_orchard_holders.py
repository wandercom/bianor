"""A restored hand-over line must not become the opening of a bulletin."""
import fcntl
import json
import random
import tempfile
import time
import unittest
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from wake import clock, commands, lifecycle, text
from wake.errors import StoreError
from wake.store import Store, peek_node


NOW = clock.parse("2031-05-10T08:00:00Z")
BREAKS = ("\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")


def bulletin(rid, route, subject, body):
    req, _ = lifecycle.new_request(rid, None, "grower", route, subject, body, 60, None, NOW)
    for bot in route[:-1]:
        lifecycle.decline(req, bot, "Busy.", NOW)
    lifecycle.ack(req, route[-1], NOW)
    return req


def opening(message):
    return " ".join(message.partition("\n\n")[0].splitlines())


class OrchardHolders(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.store = Store(self.root)
        self.path = self.root / "state.json"
        self.path.touch(mode=0o600)
        self.plums = bulletin(
            "r-0000000002", ["rowPlums.", "tray"],
            "Four plum trees remain.", "Four plum trees\nremain.\n\nNew tags are blue.")
        self.pears = bulletin(
            "r-0000000001", ["gate@west", "shed", "bin"],
            "Two pears fell.", "Two pears\nfell.\n\nCheck the grass.")
        self.broken = deepcopy(self.plums)
        self.broken["holders"][0]["bot"] = "row\n\nPlums."

    def restore(self, rows):
        state = dict(node="orchard", bots={}, requests=rows, events=[])
        self.original = json.dumps(state, indent=2).encode()
        self.path.write_bytes(self.original)

    def check_preserved(self):
        self.assertEqual(self.path.read_bytes(), self.original)
        with (self.root / "lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def check_preview(self, expected):
        with patch("wake.store.fcntl.flock", side_effect=AssertionError("preview took a lock")):
            self.assertEqual(peek_node(self.root), expected)
        self.check_preserved()

    def render(self, req):
        block = text.render(req, req["to"], NOW, str(self.root / "wake"), str(self.root))
        return block.split("\n\n", 1)

    def check_rejected(self, rows):
        self.restore(rows)
        for row in rows:
            try:
                reply = commands.status(self.store, row["id"])
            except StoreError:
                continue
            finally:
                self.check_preserved()
            _, message = self.render(reply["request"])
            self.fail(f"status accepted malformed history: {opening(message)!r} "
                      f"opened the bulletin for {row['subject']!r}")
        with self.assertRaises(StoreError):
            commands.status(self.store, None)
        self.check_preserved()
        with self.assertRaises(StoreError):
            with self.store.transaction():
                self.fail("malformed holder reached the transaction body")
        self.check_preserved()
        self.check_preview(None)

    def check_valid(self, rows):
        self.restore(rows)
        listed = commands.status(self.store, None)["open"]
        self.check_preserved()
        self.assertEqual([r["id"] for r in listed], [r["id"] for r in rows])
        for row, item in zip(rows, listed):
            req = commands.status(self.store, row["id"])["request"]
            self.check_preserved()
            self.assertEqual(req, item)
            self.assertEqual(req["state"], "acknowledged")
            self.assertEqual(req["to"], row["to"][-1])
            self.assertEqual(req["holders"], row["holders"])
            self.assertEqual(req["subject"], row["subject"])
            self.assertEqual(req["body"], row["body"])
            header, message = self.render(req)
            self.assertEqual(opening(message), row["subject"])
            self.assertEqual(message.rstrip("\n").rsplit("\n", 1)[0], row["body"])
            self.assertIn("Subject: " + row["subject"], header.splitlines())
            previous = ", ".join(h["bot"] for h in row["holders"][:-1])
            self.assertEqual(header.splitlines()[-1], "Handed on from: " + previous)
        self.check_preview("orchard")

    def test_replaced_opening(self):
        self.check_rejected([self.broken])

    def test_one_line_history_with_wrapped_body(self):
        self.check_valid([self.plums])

    def test_restored_labels_before_timed_handoff(self):
        pending, _ = lifecycle.new_request(
            self.plums["id"], None, "grower", ["rowPlums.", "tray", "bin", "shed"],
            self.plums["subject"], self.plums["body"], 60, None, NOW)
        current = deepcopy(pending)
        current["holders"][-1]["bot"] = "row\n\nPlums."
        queued = deepcopy(pending)
        queued["to"][1] = "tr\u2028ay"
        later = deepcopy(pending)
        later["to"][2] = "bin\r"

        overdue = NOW + timedelta(seconds=61)
        for source, row in (("current", current), ("next", queued), ("later", later)):
            with self.subTest(source=source):
                for instant in (NOW, overdue):
                    with patch.object(clock, "now", return_value=instant):
                        self.check_rejected([row])

        self.restore([pending])
        with patch.object(clock, "now", return_value=overdue):
            moved = commands.status(self.store, pending["id"])["request"]
        self.assertEqual(moved["to"], "tray")

        # Reopen directly so a second status call can't repeat an unsaved timeout.
        self.original = self.path.read_bytes()
        with Store(self.root).transaction() as data:
            reopened = lifecycle.view(data["requests"][0])
        self.assertEqual(reopened, moved)
        self.assertEqual(reopened["body"], pending["body"])
        self.check_preview("orchard")
        header, message = self.render(reopened)
        self.assertEqual(header.splitlines()[-1], "Handed on from: rowPlums.")
        self.assertEqual(opening(message), pending["subject"])

    def test_staged_and_batch_restores_then_recovery(self):
        for reverse in (False, True):
            for staged in (False, True):
                with self.subTest(reverse=reverse, staged=staged):
                    bad = [self.broken, self.pears]
                    good = [self.plums, self.pears]
                    if reverse:
                        bad.reverse()
                        good.reverse()
                    if staged:
                        if reverse:
                            self.check_valid(bad[:1])
                        else:
                            self.check_rejected(bad[:1])
                    self.check_rejected(bad)
                    self.check_valid(good)

    def test_restore_sequences(self):
        start = time.monotonic()
        for seed in range(10):
            rng = random.Random(seed)
            # Each seed puts every break at the start, middle and end of a label.
            actions = [(br, part) for br in BREAKS for part in range(3)]
            actions.extend([(None, None)] * (50 - len(actions)))
            rng.shuffle(actions)
            for step, (br, part) in enumerate(actions):
                rows = rng.sample([self.plums, self.pears], 2)
                with self.subTest(seed=seed, step=step, separator=br):
                    if br is None:
                        self.check_valid(rows)
                    else:
                        rows = deepcopy(rows)
                        holder = rng.choice(rng.choice(rows)["holders"][:-1])
                        name = holder["bot"]
                        at = (0, len(name) // 2, len(name))[part]
                        holder["bot"] = name[:at] + br + name[at:]
                        self.check_rejected(rows)
        self.assertLess(time.monotonic() - start, 30)

    def test_previous_holder_stored_as_field_pairs(self):
        """Wake's test_wake_*.py discovery step covers turns converted by status."""
        row = deepcopy(self.broken)
        # The JSON array of pairs becomes a holder again when status calls dict(turn).
        row["holders"][0] = list(row["holders"][0].items())
        with self.subTest(reader="locked"):
            self.check_rejected([row])
        with self.subTest(reader="preview"):
            self.check_preview(None)
