"""Usage diagnostics preserve the caller's text across repeated formatting."""

import random
import unittest

from wake.errors import UsageError, shown


class UsageDiagnostics(unittest.TestCase):
    def test_seeded_diagnostics(self):
        for seed in range(10):
            rng = random.Random(seed)
            messages = [
                "missing fold",
                "UsageError: missing fold",
                "",
                "   ",
                "while opening fold: UsageError: missing fold",
            ]
            for _ in range(45):
                label = rng.choice(("fold", "fold-1", "fold-10"))
                template = rng.choice((
                    "missing {}",
                    "UsageError: missing {}",
                    "  wrapped [UsageError: missing {}]\n  ",
                    "cannot open {}: missing fold",
                ))
                messages.append(template.format(label))
            rng.shuffle(messages)

            for action, message in enumerate(messages):
                with self.subTest(seed=seed, action=action, message=message):
                    usage = UsageError(message)
                    unexpected = ValueError(message)
                    for _ in range(2):
                        self.assertEqual(shown(usage), {
                            "error": "usage", "message": message,
                        })
                        self.assertEqual(shown(unexpected), {
                            "error": "internal", "message": "ValueError: " + message,
                        })
