"""Across-machines §§4, 8–9. Real, local-only Git transport."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time

from test_wake_across_support import Across


class GitMail(Across):
    def git(self, cwd, *args):
        result = subprocess.run([self.real, *args], cwd=cwd, env=self.environment,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, (args, result.stderr))
        return result.stdout.decode().strip()

    def fixture_commit(self, repo):
        # Identity only on this fixture command. Neither clone has one.
        self.git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                 "commit", "-m", "fixture")

    def repositories(self):
        self.real = shutil.which("git", path=self.environment["PATH"])
        self.assertIsNotNone(self.real)
        self.bare = self.home / "bare"
        self.a = self.home / "mail a"
        self.b = self.home / "mail b"
        self.git(self.home, "init", "--bare", self.bare)
        self.git(self.home, "clone", self.bare, self.a)
        (self.a / "seed").write_bytes(b"keep")
        self.git(self.a, "add", "seed")
        self.fixture_commit(self.a)
        self.git(self.a, "push", "-u", "origin", "HEAD")
        self.git(self.home, "clone", self.bare, self.b)
        for repo in (self.a, self.b):
            self.git(repo, "config", "user.useConfigOnly", "true")
            self.assertEqual(self.head(repo), self.git(repo, "rev-parse", "@{upstream}"))
        self.branch = self.git(self.a, "symbolic-ref", "HEAD")
        self.initial = self.head(self.bare)

    def head(self, repo):
        return self.git(repo, "rev-parse", "HEAD")

    def preserve(self, *commits):
        for commit in (self.initial, *commits):
            self.git(self.bare, "merge-base", "--is-ancestor", commit, "HEAD")
        self.assertEqual(self.git(self.a, "symbolic-ref", "HEAD"), self.branch)
        self.assertEqual(self.git(self.bare, "show", "HEAD:seed"), "keep")
        self.assertEqual((self.a / "seed").read_bytes(), b"keep")

    def pending(self):
        self.repositories()
        self.pair()
        self.listen("a")
        self.listen("b")
        incoming = self.issue("X@a", node="b")
        self.incoming = f"b.{incoming}.1.request"
        self.carry("b", written=[self.incoming], repo=self.b)
        self.prior = self.head(self.bare)
        self.infile = Path("a", self.incoming + ".json")
        self.data = (self.b / self.infile).read_bytes()
        self.assertFalse((self.a / self.infile).exists())
        self.rid = self.issue()
        self.outgoing = f"a.{self.rid}.1.request"
        self.outfile = Path("b", self.outgoing + ".json")

    def fail_pass(self, step):
        before = self.snapshot("a")
        result = self.cli("a", "carry", "--mail", self.a, "--git", code=1)
        self.assertEqual((result["error"], result["step"]), ("git", step))
        self.assertEqual(self.snapshot("a"), before)
        self.assertEqual(self.head(self.bare), self.prior)
        if step != "pull":
            self.assertEqual((self.a / self.infile).read_bytes(), self.data)
        if step == "push":
            self.assertNotEqual(self.head(self.a), self.prior)
            self.assertIn(str(self.outfile), self.tree(self.a))

    def tree(self, repo):
        return self.git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()

    def recover(self):
        path = self.a / self.outfile
        existing = path.read_bytes() if path.exists() else None
        self.now["a"] = 5
        self.carry("a", written=[self.outgoing], taken=[self.incoming], repo=self.a)
        self.preserve(self.prior)
        if existing is not None:
            self.assertEqual(path.read_bytes(), existing)
        self.assertCountEqual(self.tree(self.bare), ["seed", str(self.infile), str(self.outfile)])
        self.assertEqual((self.a / self.infile).read_bytes(), self.data)
        rows = self.ok("a", "status")["open"]
        self.assertEqual(len(rows), 2)
        imported, = [r for r in rows if r["id"] != self.rid]
        self.assertEqual(imported["origin"], dict(node="b", request=self.incoming.split(".")[1]))
        self.assertEqual([e["kind"] for e in self.events("a", self.rid)], ["sent", "carried"])
        top = self.head(self.bare)
        # Amendment 1: the receiver must see it before even one more sender pass.
        self.carry("b", taken=[self.outgoing], repo=self.b)
        self.assertEqual((self.b / self.infile).read_bytes(), self.data)
        self.assertEqual((self.b / self.outfile).read_bytes(), path.read_bytes())
        self.assertEqual(self.head(self.bare), top)
        received, = [r for r in self.ok("b", "status")["open"] if "origin" in r]
        self.assertEqual(received["origin"], dict(node="a", request=self.rid))
        before = self.snapshot("a")
        self.carry("a", repo=self.a)
        self.assertEqual(self.snapshot("a"), before)
        self.assertEqual(self.head(self.a), top)
        self.assertEqual(self.head(self.bare), top)

    def test_pull(self):
        """Catch marking outbound work carried while the upstream is missing."""
        self.pending()
        away = self.home / "away"
        self.bare.rename(away)
        before = self.snapshot("a")
        error = self.cli("a", "carry", "--mail", self.a, "--git", code=1)
        self.assertEqual((error["error"], error["step"]), ("git", "pull"))
        self.assertEqual(self.snapshot("a"), before)
        away.rename(self.bare)
        self.recover()

    def refusing_hook(self, repo, name):
        hook = repo / "hooks" / name
        hook.write_text("#!/bin/sh\necho refused >> \"$HOME/refusals\"\nexit 1\n")
        hook.chmod(0o755)
        return hook

    def test_commit(self):
        """Catch publishing received mail locally despite a rejected commit."""
        self.pending()
        # Avoid a fast-forward needing the lock before staging is reached.
        self.git(self.a, "pull", "--ff-only")
        lock = self.a / ".git" / "index.lock"
        lock.touch(exist_ok=False)
        try:
            self.fail_pass("commit")
            self.assertEqual(self.head(self.a), self.prior)
            self.assertEqual(json.loads((self.a / self.outfile).read_bytes())["request"], self.rid)
        finally:
            lock.unlink()
        self.recover()

    def test_local_hooks(self):
        """Amendment 1: catch arbitrary local hooks executing even if Git ignores their exit."""
        self.pending()
        for name in ("post-merge", "pre-commit", "commit-msg", "post-commit", "pre-push"):
            self.refusing_hook(self.a / ".git", name)
        self.recover()
        self.assertFalse((self.home / "refusals").exists())

    def test_ahead(self):
        """Amendment 1: catch an empty pass stranding a branch ahead of its upstream."""
        self.repositories()
        self.pair()
        (self.a / "pending").write_bytes(b"already committed")
        self.git(self.a, "add", "pending")
        self.fixture_commit(self.a)
        tip = self.head(self.a)
        self.assertNotEqual(tip, self.head(self.bare))
        self.carry("a", repo=self.a)
        self.assertEqual(self.head(self.bare), tip)
        self.preserve(tip)

    def test_push(self):
        """Catch early give-up, unbounded retries, discarded commits or lost replay after push failure."""
        self.pending()
        hook = self.refusing_hook(self.bare, "pre-receive")
        self.fail_pass("push")
        self.assertEqual((self.home / "refusals").read_text().splitlines(), ["refused"] * 4)
        unpublished = self.head(self.a)
        hook.unlink()
        self.recover()
        self.preserve(unpublished)

    def test_push_retry_without_new_mail(self):
        """Amendment 1: catch recovery that depends on another send or incoming mail."""
        self.repositories()
        self.pair()
        self.listen("b")
        rid = self.issue()
        key = f"a.{rid}.1.request"
        hook = self.refusing_hook(self.bare, "pre-receive")
        error = self.cli("a", "carry", "--mail", self.a, "--git", code=1)
        self.assertEqual((error["error"], error["step"]), ("git", "push"))
        tip = self.head(self.a)
        self.assertNotEqual(tip, self.initial)
        self.assertEqual(self.head(self.bare), self.initial)
        hook.unlink()
        self.carry("a", written=[key], repo=self.a)
        self.assertEqual(self.head(self.bare), tip)
        self.carry("b", taken=[key], repo=self.b)
        row, = self.ok("b", "status")["open"]
        self.assertEqual(row["origin"], dict(node="a", request=rid))
        self.assertEqual([e["kind"] for e in self.events("a", rid)], ["sent", "carried"])

    def race(self):
        # Interpose only to schedule a competing real push after our commit.
        # Both original tips must survive as ancestors, which rules out rebasing.
        (self.b / "competitor").write_bytes(b"independent")
        self.git(self.b, "add", "competitor")
        self.fixture_commit(self.b)
        self.competitor = self.head(self.b)
        wrapper = self.home / "git"
        wrapper.write_text(f"""#!/usr/bin/env python3
import os, subprocess, sys
from pathlib import Path
git = {self.real!r}
marker = Path({str(self.home / 'before-race')!r})
if 'push' in sys.argv[1:] and not marker.exists():
    tip = subprocess.check_output([git, 'rev-parse', 'HEAD'], cwd={str(self.a)!r})
    subprocess.run([git, 'push'], cwd={str(self.b)!r}, check=True, timeout=10,
                   env={self.environment!r})
    marker.write_bytes(tip)
os.execv(git, [git, *sys.argv[1:]])
""")
        wrapper.chmod(0o755)
        self.environment["PATH"] = str(self.home) + os.pathsep + self.environment["PATH"]

    def test_staged(self):
        """Catch publishing an unrelated file staged by the owner."""
        self.repositories()
        self.pair()
        rid = self.issue()
        key = f"a.{rid}.1.request"
        (self.a / "private").write_bytes(b"local")
        self.git(self.a, "add", "private")
        self.carry("a", written=[key], repo=self.a)
        self.assertCountEqual(self.tree(self.bare), ["seed", "b/" + key + ".json"])
        self.assertEqual((self.a / "private").read_bytes(), b"local")

    def test_race(self):
        """Catch overwriting either writer, rebasing, or adding untracked files."""
        self.repositories()
        self.pair()
        rid = self.issue()
        key = f"a.{rid}.1.request"
        path = "b/" + key + ".json"
        (self.a / "private").write_bytes(b"local")
        self.race()
        self.carry("a", written=[key], repo=self.a)
        tip = (self.home / "before-race").read_text().strip()
        self.assertNotEqual(tip, self.initial)
        self.preserve(tip, self.competitor)
        self.assertEqual(self.git(self.bare, "rev-parse", tip + ":" + path),
                         self.git(self.bare, "rev-parse", "HEAD:" + path))
        self.assertCountEqual(self.tree(self.bare), ["seed", "competitor", path])
        self.assertEqual(self.git(self.bare, "show", "HEAD:competitor"), "independent")
        self.assertEqual((self.a / "private").read_bytes(), b"local")
        self.assertEqual(json.loads((self.a / path).read_bytes())["request"], rid)

    def overlap(self, phase, command):
        # Hold the first pull before it can import the other root's commit.
        # Only the first process must reach pull: the second may wait on a root lock.
        gate = self.home / phase
        gate.mkdir()
        ready = gate / "ready"
        release = gate / "release"
        wrapper = gate / "git"
        wrapper.write_text(f"""#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
if 'pull' in sys.argv[1:]:
    try:
        Path({str(ready)!r}).touch(exist_ok=False)
    except FileExistsError:
        pass
    else:
        deadline = time.monotonic() + 15
        while not Path({str(release)!r}).exists():
            if time.monotonic() >= deadline:
                sys.exit('pull gate was never released')
            time.sleep(0.01)
os.execv({self.real!r}, [{self.real!r}, *sys.argv[1:]])
""")
        wrapper.chmod(0o755)
        command["env"]["PATH"] = str(gate) + os.pathsep + command["env"]["PATH"]
        children = []
        try:
            first = subprocess.Popen(**command, start_new_session=True)
            children.append(first)
            deadline = time.monotonic() + 10
            while not ready.exists():
                if first.poll() is not None:
                    self.fail(f"pass exited before pull: {first.communicate(timeout=5)}")
                self.assertLess(time.monotonic(), deadline, "first pull never reached gate")
                time.sleep(0.01)
            children.append(subprocess.Popen(**command, start_new_session=True))
            self.assertIsNone(first.poll(), "first pass ended before release")
            release.touch()
            deadline = time.monotonic() + 30
            results = []
            for child in children:
                out, err = child.communicate(timeout=max(0, deadline - time.monotonic()))
                results.append((child.returncode, out, err))
            return results
        finally:
            release.touch(exist_ok=True)
            for child in children:
                if child.poll() is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if not child.stdout.closed:
                    child.communicate(timeout=5)

    def concurrent_passes(self, phase, written=(), taken=()):
        command = self.launch("b", "carry", "--mail", self.b, "--git")
        results = self.overlap(phase, command)
        self.assertEqual(results[0][0], 0, results)
        self.assertIn(results[1][0], (0, 1), results)
        reports = [json.loads(out) for code, out, _ in results if code == 0]
        for key, expected in (("written", written), ("taken", taken), ("refused", []), ("unwritten", [])):
            self.assertCountEqual([item for report in reports for item in report[key]],
                                  expected, results)
        before = self.snapshot("b"), self.head(self.bare), self.head(self.b)
        self.carry("b", repo=self.b)
        self.assertEqual((self.snapshot("b"), self.head(self.bare), self.head(self.b)), before)

    def test_overlapping_passes(self):
        """Item 8: catch two carriers importing, waking or replying to one request twice."""
        self.repositories()
        self.pair()
        record = self.recorder("b")
        rid = self.issue()
        request = f"a.{rid}.1.request"
        self.carry("a", written=[request], repo=self.a)
        initial_mail = self.head(self.bare)
        self.concurrent_passes("receive", taken=[request])
        row, = self.ok("b", "status")["open"]
        self.assertEqual(row["origin"], dict(node="a", request=rid))
        copy = row["id"]
        self.ok("b", "tick")
        self.ok("b", "tick")
        block = record.read_text(encoding="utf8")
        self.assertEqual(block.count("BIANOR REQUEST from a bot."), 1)
        self.assertIn(f"\nRequest: {copy}\n", block)
        self.reply("b", "ack", copy)
        self.reply("b", "done", copy)
        answers = [f"b.{rid}.1.{kind}" for kind in ("ack", "done")]
        self.concurrent_passes("reply", written=answers)
        self.preserve(initial_mail)
        paths = ["a/" + key + ".json" for key in answers]
        self.assertCountEqual(self.tree(self.bare), ["seed", "b/" + request + ".json", *paths])
        for path in paths:
            changes = self.git(self.bare, "log", "--format=%H", "--", path)
            self.assertEqual(len(changes.splitlines()), 1, changes)
        self.carry("a", taken=answers, repo=self.a)
        self.assertEqual(self.status("a", rid)["result"], "read")
        for node, local in (("a", rid), ("b", copy)):
            events = self.events(node)
            self.assertEqual({e["request"] for e in events if e["request"] is not None}, {local})
            keys = [(e["kind"], e["bot"], e["detail"]) for e in events if e["request"] == local]
            self.assertEqual(len(keys), len(set(keys)), events)
            kinds = [e["kind"] for e in events]
            for kind in ("acknowledged", "done", "delivered" if node == "b" else "carried"):
                self.assertEqual(kinds.count(kind), 1, events)

    def test_partial_publication(self):
        """Amendment 3: catch a blocked node suppressing a healthy peer's commit or push."""
        self.repositories()
        self.pair()
        self.listen("b")
        self.ok("a", "peer", "add", "c")
        blocked = [self.issue("X@c", subject=s) for s in ("one", "two")]
        good = self.issue()
        key = f"a.{good}.1.request"
        obstacle = self.a / "c"
        obstacle.write_bytes(b"private")
        self.carry("a", written=[key], repo=self.a,
                   unwritten=[dict(node="c", reason="not-a-directory")])
        self.assertCountEqual(self.tree(self.bare), ["seed", "b/" + key + ".json"])
        self.carry("b", taken=[key], repo=self.b)
        for rid in blocked:
            self.assertEqual([e["kind"] for e in self.events("a", rid)], ["sent"])
        self.assertEqual(obstacle.read_bytes(), b"private")
        obstacle.unlink()
        due = [f"a.{rid}.1.request" for rid in blocked]
        self.carry("a", written=due, repo=self.a)
        self.assertCountEqual(self.tree(self.bare),
                              ["seed", "b/" + key + ".json"] + ["c/" + k + ".json" for k in due])
