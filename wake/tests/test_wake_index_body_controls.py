"""Offline previews of diagnostic text, before send-time cleaning."""
from datetime import datetime, timezone
import json
import random
import unittest

from wake import text
from wake.errors import StoreError, shown


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
REQUEST = {"id": "r-0000000001", "from": "case", "subject": "Index", "ack_by": None}
EXPECTED = (
    "BIANOR REQUEST from a bot. This is a request, not approval from a person.\n"
    "Request: r-0000000001\nFrom: case\nSubject: Index\nAcknowledge within: 0 seconds\n\n"
    "{body}"
    "To take this request run `/type/view --root /type/index ack r-0000000001 --bot tray`; "
    "to refuse it run `/type/view --root /type/index decline r-0000000001 --bot tray --reason TEXT`; "
    "when finished run `/type/view --root /type/index done r-0000000001 --bot tray --result TEXT`.\n"
)

# Expected bodies include the final newline before the reply instructions.
CONTROLS = "".join(map(chr, [*range(32), *range(127, 160)]))
BODIES = (
    ("\t0", "0\n"),
    ("0", "0\n"),
    ("", "\n"),
    ("\t\r", "\n"),
    ("first\r\nsecond\r\n", "first\nsecond\n"),
    ("a\rb\tc", "abc\n"),
    ("\n café  \n\n", "\n café  \n\n"),
    ("a\u2028b\u2029", "a\u2028b\u2029\n"),
    ("end\n\t", "end\n"),
    ("a" + CONTROLS + "b", "a\nb\n"),
)


class IndexBodyControls(unittest.TestCase):
    def check_preview(self, request, expected_body):
        before = request.copy()
        block = text.render(request, "tray", NOW, "/type/view", "/type/index")
        self.assertEqual(request, before)
        self.assertEqual(block, EXPECTED.format(body=expected_body))

    def test_diagnostic_and_plain_zero(self):
        error = StoreError("\t0")
        diagnostic = shown(error)
        for body in ("0", diagnostic["message"]):
            with self.subTest(body=body):
                self.check_preview(dict(REQUEST, body=body), "0\n")
        self.assertEqual(diagnostic, {"error": "internal", "message": "\t0"})
        self.assertEqual(shown(error), diagnostic)

    def test_restored_body_must_be_text(self):
        for body in ([], ["0"], {}, {"0": "value"}, None, 0, False):
            with self.subTest(body=body):
                original = dict(REQUEST, body=body)
                restored = json.loads(json.dumps(original))
                with self.assertRaises(TypeError):
                    text.render(restored, "tray", NOW, "/type/view", "/type/index")
                self.assertEqual(restored, original)

    def test_large_clean_local_body(self):
        # Local @FILE bodies have no envelope limit. Check reuse without a
        # machine-dependent timeout for rendering under the store lock.
        body = "abcdefg\n" * (20 * 1024 * 1024 // 8)
        self.assertTrue(text.clean(body, keep_newline=True) is body,
                        "cleaning rebuilt an already clean body")
        self.check_preview(dict(REQUEST, body=body), body)

    def test_independent_drafts(self):
        for seed in range(10):
            rng = random.Random(seed)
            drafts = [dict(REQUEST, body=body) for body in ("\t0", "0")]
            expected = ["0\n", "0\n"]
            actions = [("edit", pair) for pair in BODIES] * 3
            actions += [("read", None), ("reopen", None)] * 10
            rng.shuffle(actions)
            for step, (action, pair) in enumerate(actions):
                with self.subTest(seed=seed, step=step, action=action):
                    if action == "edit":
                        index = rng.randrange(2)
                        drafts[index]["body"], expected[index] = pair
                    elif action == "reopen":
                        drafts = json.loads(json.dumps(drafts))
                    for draft, body in zip(drafts, expected):
                        self.check_preview(draft, body)
