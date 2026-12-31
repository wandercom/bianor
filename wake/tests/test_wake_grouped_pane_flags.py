"""Resolve grouped pane IDs using only fabricated list-panes records."""

from pathlib import Path
import random
import runpy
import unittest


ADAPTER = runpy.run_path(str(Path(__file__).resolve().parents[1] / "adapters/tmux-type"))
TULIP = "%7 0 0 0 0 0 0 tulip\n"
PHLOX = "%7 0 0 0 0 1 0 phlox\n"
IRIS = "%7 0 0 0 0 0 0 iris\n"
OTHER = "%8 0 0 0 0 1 0 rose\n"
UNSAFE = {
    "in_mode": "%7 0 0 1 0 0 0 phlox\n",
    "dead": "%7 0 0 0 1 0 0 phlox\n",
    "input_off": PHLOX,
    "sync": "%7 0 0 0 0 0 1 phlox\n",
}


class Listing:
    def __init__(self, rows):
        self.text = "".join(rows)

    def run(self, command, *args):
        if command != "list-panes":
            raise AssertionError(f"unexpected tmux command: {command}")
        return self.text


def resolve(*rows):
    return ADAPTER["resolve"](Listing(rows), "%7")


class GroupedPaneFlags(unittest.TestCase):
    def test_isolated_rows(self):
        self.assertEqual(resolve(TULIP), "%7")
        for flag, row in UNSAFE.items():
            with self.subTest(flag=flag), self.assertRaises(ADAPTER["Refused"]):
                resolve(row)

    def test_disagreement_in_either_order(self):
        for flag, row in UNSAFE.items():
            for rows in ((TULIP, row), (row, TULIP)):
                with self.subTest(flag=flag, rows=rows), self.assertRaises(ADAPTER["Refused"]):
                    resolve(*rows)

    def test_agreeing_aliases(self):
        self.assertEqual(resolve(TULIP, IRIS), "%7")
        with self.assertRaisesRegex(ADAPTER["Refused"], "input disabled"):
            resolve(PHLOX, "%7 0 0 0 0 1 0 tulip\n")

    def test_unrelated_disabled_pane(self):
        self.assertEqual(resolve(TULIP, OTHER), "%7")
        self.assertEqual(resolve(OTHER, TULIP), "%7")

    def test_staged_listings(self):
        for seed in range(10):
            rng = random.Random(seed)
            for step in range(50):
                unsafe = rng.choice(list(UNSAFE.values()))
                rows = [TULIP, IRIS, unsafe, OTHER]
                rng.shuffle(rows)
                # Add one record at a time, from an isolated row to the full listing.
                for end in range(1, len(rows) + 1):
                    stage = rows[:end]
                    with self.subTest(seed=seed, step=step, rows=stage):
                        if unsafe in stage or (TULIP not in stage and IRIS not in stage):
                            with self.assertRaises(ADAPTER["Refused"]):
                                resolve(*stage)
                        else:
                            self.assertEqual(resolve(*stage), "%7")
