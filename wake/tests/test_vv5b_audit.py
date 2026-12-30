"""Program reads stay out of the list of looks (docs/AUDIT.md, lines 29–30)."""
import json
import subprocess
import sys

from test_wake_across_support import Across
from test_wake_audit import AUDIT, ME
from test_wake_contract import at


class ProgramReads(Across):
    def test_feed_and_count_leave_only_admin_looks(self):
        self.listen("a")
        settings = self.home / "audit.json"
        config = {
            "schema": "bianor-audit/1", "roots": {"a": str(self.root("a"))},
            "admins": [ME], "readers": [], "runs_as": None,
            "looks": str(self.home / "looks.jsonl"),
        }

        def audit(*args, reader_only=False):
            roles = {"admins": [], "readers": [ME]} if reader_only else {}
            settings.write_text(json.dumps({**config, **roles}))
            settings.chmod(0o600)
            return subprocess.run(
                [sys.executable, AUDIT, "--settings", settings, *args],
                cwd=self.home, env=self.environment, capture_output=True,
                text=True, check=True, timeout=20,
            ).stdout

        audit("bots")
        window = (at(0).isoformat(), at(60).isoformat())
        audit("feed", *window)
        audit("count", "sent", *window)
        audit("feed", *window, reader_only=True)
        audit("count", "sent", *window, reader_only=True)
        looks = json.loads(audit("looks"))["looks"]
        self.assertEqual([entry["looked_at"] for entry in looks], ["bots", "looks"])
