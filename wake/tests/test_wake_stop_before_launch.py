"""Shutdown on either side of a wake command's launch."""
from contextlib import contextmanager
import os
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from wake import clock, commands, delivery, lifecycle, runner
from wake.store import Store


class StopBeforeLaunch(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(root.name)
        frozen = patch.object(clock, "now", return_value=clock.parse("2030-01-01T00:00:00Z"))
        frozen.start()
        self.addCleanup(frozen.stop)
        commands.register(self.store, "worker", "command", ["/unused/command"])
        self.rid = commands.send(self.store, "sender", ["worker"], "Review", "Draft",
                                 300, None)["request"]
        self.stopped = False

    def tick(self):
        return delivery.tick_with_events(self.store, "/tools/wake", lambda: self.stopped)

    def stop_after_claim(self, on_stop=None):
        transaction = self.store.transaction

        @contextmanager
        def wrapped():
            with transaction() as data:
                yield data
            if not self.stopped and data["requests"][0]["claim"]:
                self.stopped = True
                if on_stop:
                    on_stop()

        with patch.object(self.store, "transaction", wrapped):
            return self.tick()

    def assert_delivered_once(self, result, added):
        self.assertEqual(result["attempts"], [
            {"request": self.rid, "bot": "worker", "ok": True, "detail": None}])
        self.assertEqual([event["kind"] for event in added], ["delivered"])
        with self.store.transaction() as data:
            req, = data["requests"]
            self.assertEqual(req["state"], "delivered")
            self.assertIsNone(req["claim"])
            self.assertEqual(req["attempts"], 0)
            self.assertEqual(data["events"][1:], added)

    @patch.object(runner, "run", return_value=(True, None))
    def test_stop_after_claim_leaves_request_for_next_tick(self, run):
        result, added = self.stop_after_claim()
        self.assertTrue(self.stopped)
        run.assert_not_called()
        self.assertEqual(result["attempts"], [])
        self.assertEqual(added, [])
        with self.store.transaction() as data:
            req, = data["requests"]
            self.assertEqual(req["state"], "sent")
            self.assertIsNone(req["claim"])
            self.assertEqual(req["attempts"], 0)
            self.assertEqual([event["kind"] for event in data["events"]], ["sent"])

        self.stopped = False
        self.assert_delivered_once(*self.tick())
        run.assert_called_once()

    @patch.object(runner, "run", return_value=(True, None))
    def test_stop_preserves_another_ticks_claim(self, run):
        def reclaim():
            # Another tick can expire the original claim while this one is paused.
            with self.store.transaction() as data:
                req, = data["requests"]
                later = req["claim"]["real"] + lifecycle.CLAIM_STALE_SECONDS
                data["events"].extend(lifecycle.expire_stale_claim(req, clock.now(), later))
                lifecycle.claim_attempt(req, "replacement", later)

        result, added = self.stop_after_claim(reclaim)
        run.assert_not_called()
        self.assertEqual(result["attempts"], [])
        self.assertEqual(added, [])
        with self.store.transaction() as data:
            req, = data["requests"]
            self.assertEqual(req["claim"]["token"], "replacement")
            self.assertEqual(req["attempts"], 1)

    def test_stop_inside_runner_still_records_success(self):
        def finish(*args):
            self.stopped = True
            return True, None

        with patch.object(runner, "run", side_effect=finish) as run:
            self.assert_delivered_once(*self.tick())
            run.assert_called_once()
        self.assertTrue(self.stopped)

    def test_stop_inside_runner_still_records_timeout(self):
        def wait(timeout=None):
            if timeout is None:  # Reap the child after the timeout.
                return -signal.SIGKILL
            self.assertEqual(timeout, 30)
            self.stopped = True
            raise subprocess.TimeoutExpired("command", timeout)

        with patch.object(subprocess, "Popen") as start, patch.object(os, "killpg") as kill:
            child = start.return_value
            child.wait.side_effect = wait
            result, added = self.tick()
            start.assert_called_once()
            kill.assert_called_once_with(child.pid, signal.SIGKILL)

        self.assertTrue(self.stopped)
        detail = "timed out after 30 seconds"
        self.assertEqual(result["attempts"], [
            {"request": self.rid, "bot": "worker", "ok": False, "detail": detail}])
        self.assertEqual([(e["kind"], e["detail"]) for e in added],
                         [("wake-attempt-failed", detail)])
        with self.store.transaction() as data:
            req, = data["requests"]
            self.assertEqual(req["state"], "sent")
            self.assertIsNone(req["claim"])
            self.assertEqual(req["attempts"], 1)
            self.assertEqual(data["events"][1:], added)
