"""File-backed regression checks for disposable ledger setup."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
sys.path.insert(0, str(EXAMPLES))
from validate_pr_mock_ledger import MockValidatePr, initialize, observe

TABLES = {"fixture_requests", "fixture_events"}


def connect_autocommit(path):
    if sys.version_info >= (3, 12):
        return sqlite3.connect(path, autocommit=True)
    return sqlite3.connect(path, isolation_level=None)


def tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


class LedgerInitialization(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name).resolve() / "ledger.db"
        self.envelope = json.loads((EXAMPLES / "validate_pr_envelope.json").read_text())

    def test_autocommit_connection_persists_insert_without_explicit_commit(self):
        with closing(connect_autocommit(self.path)) as db:
            db.execute("CREATE TABLE sample (id INTEGER)")
            db.execute("INSERT INTO sample VALUES (1)")
            self.assertFalse(db.in_transaction)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT id FROM sample").fetchall(), [(1,)])

    def test_autocommit(self):
        with closing(connect_autocommit(self.path)) as db:
            initialize(db)
            self.assertFalse(db.in_transaction)
            result = observe(db, "fixture-event-1", self.envelope, MockValidatePr("completed"))
            self.assertEqual(result["mock_phase"], "completed")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(tables(db), TABLES)

    def test_autocommit_rolls_back_failed_setup(self):
        with closing(connect_autocommit(self.path)) as db:
            db.execute("CREATE TABLE fixture_events (id INTEGER)")
            with self.assertRaises(sqlite3.OperationalError):
                initialize(db)
            self.assertFalse(db.in_transaction)
            self.assertEqual(tables(db), {"fixture_events"})

    def test_interrupted_setup_and_retry(self):
        child = """
import os
import sqlite3
import sys
from validate_pr_mock_ledger import initialize

def interrupt(statement):
    if statement.strip().startswith("CREATE TABLE fixture_events"):
        os._exit(71)

db = sqlite3.connect(sys.argv[1])
db.set_trace_callback(interrupt)
initialize(db)
"""
        result = subprocess.run([sys.executable, "-B", "-c", child, self.path], cwd=EXAMPLES)
        self.assertEqual(result.returncode, 71)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(tables(db), set())
            initialize(db)
            self.assertEqual(tables(db), TABLES)
            handler = MockValidatePr("completed")
            first = observe(db, "fixture-event-1", self.envelope, handler)
            second = observe(db, "fixture-event-1", self.envelope, handler)
            self.assertFalse(first["replay"])
            self.assertTrue(second["replay"])
            self.assertEqual(handler.calls, 1)


if __name__ == "__main__":
    unittest.main()
