"""Offline audit checks for guesses made by a receiving root."""
import io
import json
from pathlib import Path
import random
import tempfile
import unittest

from wake import audit, clock, lifecycle


START = "2031-05-01T23:59:59Z"
MIDNIGHT = "2031-05-02T00:00:00Z"
LATE = "2031-05-02T00:00:01Z"
END = "2031-05-02T00:00:02Z"
OUTCOMES = ("timed-out", "unclaimed")


class WetlandJournal(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.roots = {place: Path(home.name) / place for place in ("marsh", "pond")}
        for root in self.roots.values():
            root.mkdir()
        self.visible = ["pond"]

    def start(self, size, turn=1):
        self.turn = turn
        self.ids = range(size)
        # Model only the first strictly late observation of each local request.
        self.expired = {}
        for place in self.roots:
            data = dict(node=place, requests=[], events=[], bots={})
            if place == "pond":
                data["bots"]["frog"] = {"wake": "listener", "argv": None}
            for i in self.ids:
                if place == "pond":
                    req, events = lifecycle.received(
                        f"c{i}", "reed@marsh", "frog", "Rain", "Check level", MIDNIGHT,
                        dict(node="marsh", request=f"r{i}", turn=turn), clock.parse(START))
                else:
                    req, events = lifecycle.new_request(
                        f"r{i}", None, "reed", ["frog@pond"], "Rain", "Check level",
                        1, None, clock.parse(START))
                data["requests"].append(req)
                data["events"].extend(events)
            self.save(place, data)

    def save(self, place, data):
        (self.roots[place] / "state.json").write_text(json.dumps(data))

    def observe(self, place, i, at):
        data = json.loads((self.roots[place] / "state.json").read_text())
        rid = ("c" if place == "pond" else "r") + str(i)
        req = next(r for r in data["requests"] if r["id"] == rid)
        data["events"].extend(lifecycle.apply_due(req, clock.parse(at)))
        self.save(place, data)
        if at > MIDNIGHT:
            self.expired.setdefault((place, i), at)

    def comparisons(self):
        record = audit.Record({p: self.roots[p] for p in self.visible})
        now = clock.parse(END)
        compact, complete, history = [], [], []
        for i in self.ids:
            thread = f"marsh/r{i}"
            lead = thread if "marsh" in self.visible else f"pond/c{i}"
            for place in sorted(self.visible):
                mid = thread if place == "marsh" else f"pond/c{i}"
                expired = self.expired.get((place, i))
                state = "unclaimed" if expired else "sent"
                complete.append((thread, mid, state, mid != lead))
                if mid == lead:
                    compact.append((thread, mid, state))
                arrival = "handed-on" if place == "pond" and self.turn > 1 else "sent"
                history.append((thread, START, mid, arrival, "frog@pond", None))
                if expired:
                    for kind in OUTCOMES:
                        bot = "frog@pond" if kind == "timed-out" else None
                        history.append((thread, expired, mid, kind, bot, place == "pond"))
        # Stable ties preserve the local order of timed-out then unclaimed.
        history.sort(key=lambda e: e[:3])
        rows = record.rows(now)
        messages, steps = [], []
        for i in self.ids:
            thread = f"marsh/r{i}"
            view = audit._thread(record, thread, now)
            messages.extend(view["messages"])
            steps.extend((thread, s["at"], s["message"], s["kind"], s["bot"],
                          s["repeat"] if s["kind"] in OUTCOMES else None)
                         for s in view["steps"])
        confirmed = [at for (place, _), at in self.expired.items()
                     if place == "marsh" and place in self.visible]
        bots = {b["bot"]: b for b in record.bots(now)}
        counts = {(kind, low, high): audit.count(record, kind, clock.parse(low), clock.parse(high))
                  for kind in OUTCOMES for low, high in
                  ((START, END), (START, MIDNIGHT), (MIDNIGHT, END), (LATE, END))}
        expected = {key: sum(key[1] <= at < key[2] for at in confirmed) for key in counts}
        yield "compact", [(r["thread"], r["message"], r["state"]) for r in rows], sorted(
            compact, reverse=True)
        yield "messages", [(r["thread"], r["message"], r["state"], r["repeat"])
                           for r in messages], complete
        yield "steps", steps, history
        yield "ran_out", bots["frog@pond"]["ran_out"], len(confirmed)
        yield "counts", counts, expected

    def check_record(self):
        for view, actual, expected in self.comparisons():
            with self.subTest(view=view):
                self.assertEqual(actual, expected)

    def check_provisional_feed(self):
        record = audit.Record({"pond": self.roots["pond"]})
        output = io.StringIO()
        audit._program(audit._parser().parse_args(["feed", START, END]), record, output)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(
            [(r["thread"], r["message"], r["at"], r["kind"], r["repeat"])
             for r in rows if r["kind"] in OUTCOMES],
            [("marsh/r0", "pond/c0", LATE, kind, True) for kind in OUTCOMES])

    def test_receiving_only(self):
        self.start(1)
        self.observe("pond", 0, LATE)
        self.check_record()
        self.check_provisional_feed()

    def test_receiving_only_after_handover(self):
        self.start(1, turn=2)
        self.observe("pond", 0, LATE)
        self.check_record()
        self.check_provisional_feed()

    def test_exact_deadline(self):
        self.start(1)
        self.observe("pond", 0, MIDNIGHT)
        self.check_record()

    def test_sender_pending_then_confirmed_at_same_timestamp(self):
        self.start(1)
        self.visible.append("marsh")
        self.observe("pond", 0, LATE)
        self.check_record()
        self.observe("marsh", 0, LATE)
        self.check_record()

    def test_exclusive_end(self):
        self.start(1)
        self.visible.append("marsh")
        self.observe("pond", 0, LATE)
        self.observe("marsh", 0, END)
        self.check_record()

    def test_weighted_journals(self):
        for seed in range(10):
            rng = random.Random(seed)
            self.start(4)
            self.visible = ["pond"]
            first_difference = {}
            actions = rng.choices(["pond", "marsh", "toggle", "shuffle", "reload"],
                                  weights=[4, 3, 2, 2, 1], k=50)
            for index, action in enumerate(actions):
                if action == "toggle":
                    self.visible = ["pond"] if "marsh" in self.visible else ["marsh", "pond"]
                elif action == "shuffle":
                    self.visible.reverse()
                    for place, root in self.roots.items():
                        data = json.loads((root / "state.json").read_text())
                        rng.shuffle(data["requests"])
                        self.save(place, data)
                elif action != "reload":
                    self.observe(action, rng.choice(self.ids), rng.choice([MIDNIGHT, LATE, END]))
                for view, actual, expected in self.comparisons():
                    if actual != expected:
                        first_difference.setdefault(view, (index, action, actual, expected))
            for view, (index, action, actual, expected) in first_difference.items():
                with self.subTest(seed=seed, index=index, action=action, view=view):
                    self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
