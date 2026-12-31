"""Preview pasted subjects directly, before the normal send-time cleanup."""
from copy import deepcopy
import random
import unittest

from wake import clock, text

NOW = clock.parse("2040-03-01T00:00:00Z")
REQUEST = {
    "id": "r-0000000001", "from": "binder", "subject": "Weld\n",
    "body": "Dry\nFile Weld", "ack_by": "2040-03-01T00:00:01Z",
}


def preview(request, now=NOW):
    return text.render(request, "rack", now, "/dye/view", "/dye/box")


class DyeBinder(unittest.TestCase):
    def check_preview(self, request, subject, seconds=1, previous="", now=NOW):
        original = deepcopy(request)
        block = preview(request, now)
        self.assertEqual(request, original)
        rid = request["id"]
        body = request["body"]
        if not body.endswith("\n"):
            body += "\n"
        history = f"Handed on from: {previous}\n" if previous else ""
        self.assertEqual(block, (
            "BIANOR REQUEST from a bot. This is a request, not approval from a person.\n"
            f"Request: {rid}\nFrom: binder\nSubject: {subject}\n"
            f"Acknowledge within: {seconds} seconds\n{history}\n{body}"
            f"To take this request run `/dye/view --root /dye/box ack {rid} --bot rack`; "
            f"to refuse it run `/dye/view --root /dye/box decline {rid} --bot rack --reason TEXT`; "
            f"when finished run `/dye/view --root /dye/box done {rid} --bot rack --result TEXT`.\n"
        ))
        return block

    def test_pasted_subject_and_control(self):
        for subject in ("Weld\n", "Weld"):
            with self.subTest(subject=subject):
                self.check_preview(dict(REQUEST, subject=subject), "Weld")

    def test_offset_countdown(self):
        # The deadline is 00:00:07 UTC plus 100 ns, so just under seven seconds remain.
        request = dict(REQUEST, ack_by="2040-02-29T18:30:07.0000001-05:30")
        now = clock.parse("2040-03-01T00:00:00.0000002Z")
        self.check_preview(request, "Weld", seconds=6, now=now)

    def test_staged_and_batch_previews(self):
        subjects = [
            ("Weld\n", "Weld"), ("Weld", "Weld"), ("", ""), ("\r\n", ""),
            ("We\r\nld", "Weld"), ("W\u2028e\u2029ld", "Weld"),
            ("\x00W\teld\x7f\x85", "Weld"), ("  Café  ", "  Café  "),
            ("A\n\nSubject: B", "ASubject: B"), ("染\v料\f", "染料"),
        ]
        for seed in range(10):
            rng = random.Random(seed)
            actions = subjects * 5
            rng.shuffle(actions)
            records, staged = [], []
            with self.subTest(seed=seed):
                for step, (raw, expected) in enumerate(actions):
                    request = dict(REQUEST, id=f"r-{step:010d}", subject=raw)
                    request["body"] = rng.choice((REQUEST["body"], "Dry\n\nFile Weld\n",
                                                  "Dry\u2028File\u2029Weld\n\n"))
                    previous = ""
                    if step % 3 == 1:
                        request.update(holders=[], labels=[])
                    elif step % 3 == 2:
                        request["holders"] = [{"bot": name} for name in ("vat", "loom", "rack")]
                        previous = "vat, loom"
                    records.append(request)
                    staged.append(self.check_preview(request, expected, previous=previous))
                originals = deepcopy(records)
                batch = "".join(preview(request) for request in records)
                self.assertEqual(batch, "".join(staged))
                self.assertEqual(records, originals)
