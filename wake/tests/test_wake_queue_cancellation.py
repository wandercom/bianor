"""Cancellation of local fake queue invocations."""
import fcntl
import os
import runpy
import signal
import subprocess
import sys
import time
from unittest.mock import patch

from wake import runner
from test_wake_serve import REPO, WakeCase

ARGV = [str(REPO / "wake/adapters/codex-queue"), "--thread", "demo"]
FAKE = """#!/usr/bin/env python3
import fcntl, os, signal, sys, time
from pathlib import Path

if '--help' in sys.argv:
    sys.exit(0)
mode = sys.argv[-1]
home = Path(__file__).parent
if mode == 'neighbor':
    with (home / 'hold').open() as lock:
        (home / 'waiting').touch()
        fcntl.flock(lock, fcntl.LOCK_EX)
    sys.exit(0)
if mode == 'suspended':
    with (home / 'lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        os.kill(os.getppid(), signal.SIGSTOP)
        time.sleep(32)
        (home / 'sent').touch()
    sys.exit(0)
if mode.startswith('paused'):
    adapter = os.getppid()
    if mode == 'paused-clean-group':
        # Leave the adapter's job before the test suspends the whole job.
        if os.getpgrp() != os.getpid():
            os.setsid()
        (home / 'detached').touch()
        signal.alarm(5)
        while not (home / 'fork').exists():
            time.sleep(.01)
        signal.alarm(0)
    else:
        os.kill(adapter, signal.SIGSTOP)
    time.sleep(.1)
    if os.fork():
        os.wait()
        time.sleep(29 if mode.endswith('timeout') else 5)
        sys.exit(0)
    if os.fork():
        os._exit(0)
    os.setsid()
    with open(os.devnull, 'r+') as sink:
        for fd in range(3):
            os.dup2(sink.fileno(), fd)
    if mode != 'paused':
        os.closerange(3, os.sysconf('SC_OPEN_MAX'))
    if mode.endswith('timeout'):
        time.sleep(.2)
        os.kill(adapter, signal.SIGCONT)
    if mode.startswith('paused-clean'):
        worker = 'timeout-worker' if mode.endswith(('timeout', 'suspended')) else 'worker'
        os.execve(sys.executable, [sys.executable, __file__, worker], {})
elif mode == 'slow':
    if os.fork():
        time.sleep(29)
        sys.exit(0)
    time.sleep(27)
elif mode not in ('worker', 'timeout-worker'):
    clean = mode in ('clean', 'detached-timeout')
    if (clean or mode in ('intermediate', 'redirected', 'closed')) and os.fork():
        os.wait()
        time.sleep(29 if mode == 'detached-timeout' else 5)
        sys.exit(0)
    parent = os.getpid()
    if os.fork():
        if clean:
            os._exit(0)
        sys.exit(0)
    os.setsid()
    while os.getppid() == parent:
        time.sleep(.01)
    if clean or mode in ('redirected', 'closed'):
        with open(os.devnull, 'w') as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
    if clean or mode == 'closed':
        os.closerange(3, os.sysconf('SC_OPEN_MAX'))
    if clean:
        worker = 'timeout-worker' if mode == 'detached-timeout' else 'worker'
        os.execve(sys.executable, [sys.executable, __file__, worker], {})
if mode != 'slow':
    lock = (home / 'lock').open('w')
    fcntl.flock(lock, fcntl.LOCK_EX)
    (home / 'ready').touch()
    time.sleep(27 if mode in ('timeout-worker', 'paused-timeout') else 2)
(home / 'sent').touch()
"""


class Cancellation(WakeCase):
    def setUp(self):
        super().setUp()
        fake = self.home / "codex"
        fake.write_text(FAKE)
        fake.chmod(0o700)
        env = self.options["env"]
        env["PATH"] = str(self.home) + os.pathsep + env["PATH"]

    def wait_for(self, proc, marker, deadline):
        while not (self.home / marker).exists():
            self.assertIsNone(proc.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)

    def cancel(self, mode):
        group = mode == "paused-clean-group"
        with subprocess.Popen(ARGV, stdin=subprocess.PIPE, start_new_session=group,
                              **self.options) as proc:
            proc.stdin.write(mode.encode())
            proc.stdin.close()
            deadline = time.monotonic() + 5
            stopped_group = False
            try:
                if group:
                    self.wait_for(proc, "detached", deadline)
                    os.killpg(proc.pid, signal.SIGSTOP)
                    stopped_group = True
                    (self.home / "fork").touch()
                self.wait_for(proc, "ready", deadline)
            finally:
                if stopped_group:
                    os.killpg(proc.pid, signal.SIGCONT)
                elif mode in ("paused", "paused-closed", "paused-clean"):
                    proc.send_signal(signal.SIGCONT)
            proc.terminate()
            status = proc.wait(timeout=5)
            with (self.home / "lock").open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(status, -signal.SIGTERM)
        time.sleep(3)
        self.assertFalse((self.home / "sent").exists())

    def test_direct_orphan(self):
        self.cancel("direct")

    def test_double_fork_while_monitor_paused(self):
        self.cancel("paused")

    def test_paused_monitor_without_inherited_descriptors(self):
        self.cancel("paused-closed")

    def test_paused_clean_exec(self):
        self.cancel("paused-clean")

    def test_clean_exec_while_entire_adapter_job_is_stopped(self):
        # A second invocation of the very same executable must be left alone.
        with subprocess.Popen(ARGV, stdin=subprocess.PIPE, **self.options) as other:
            with (self.home / "hold").open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                other.stdin.write(b"neighbor")
                other.stdin.close()
                self.wait_for(other, "waiting", time.monotonic() + 5)
                self.cancel("paused-clean-group")
                self.assertIsNone(other.poll())
            self.assertEqual(other.wait(timeout=5), 0)

    def test_paused_clean_exec_timeout(self):
        self.detached_timeout("paused-clean-timeout")

    def test_intermediate_orphan(self):
        self.cancel("intermediate")

    def test_redirected_orphan(self):
        self.cancel("redirected")

    def test_orphan_without_inherited_descriptors(self):
        self.cancel("closed")

    def test_orphan_with_empty_environment(self):
        self.cancel("clean")

    def test_timeout(self):
        with patch.dict(os.environ, self.options["env"], clear=True):
            result = runner.run(ARGV, "slow", "demo", ARGV[0], str(self.home))
        self.assertEqual(result, (False, "exit status 1: codex-queue: codex timed out"))
        time.sleep(3)
        self.assertFalse((self.home / "sent").exists())

    def test_runner_timeout_with_suspended_adapter(self):
        with patch.dict(os.environ, self.options["env"], clear=True):
            result = runner.run(ARGV, "suspended", "demo", ARGV[0], str(self.home))
        self.assertEqual(result, (False, "timed out after 30 seconds"))
        with (self.home / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        time.sleep(3)
        self.assertFalse((self.home / "sent").exists())

    def test_detached_worker_with_suspended_adapter(self):
        # The queue parent stays stopped. The worker leaves the runner's
        # group and would send at 27s, between the queue and runner deadlines.
        with patch.dict(os.environ, self.options["env"], clear=True):
            result = runner.run(ARGV, "paused-clean-suspended", "demo", ARGV[0],
                                str(self.home))
        self.assertEqual(result, (False, "timed out after 30 seconds"))
        self.assertTrue((self.home / "ready").exists())
        with (self.home / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertFalse((self.home / "sent").exists())

    def test_detached_timeout(self):
        self.detached_timeout("detached-timeout")

    def test_paused_monitor_timeout_without_inherited_descriptors(self):
        self.detached_timeout("paused-timeout")

    def detached_timeout(self, mode):
        with patch.dict(os.environ, self.options["env"], clear=True):
            result = runner.run(ARGV, mode, "demo", ARGV[0], str(self.home))
        self.assertEqual(result, (False, "exit status 1: codex-queue: codex timed out"))
        self.assertTrue((self.home / "ready").exists())
        with (self.home / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        time.sleep(3)
        self.assertFalse((self.home / "sent").exists())

    def test_cancel_during_spawn(self):
        # Hold the adapter inside Popen until it has received SIGTERM.
        script = '''
import os, runpy, signal, subprocess, sys
spawn = subprocess.Popen
def cancel(argv, **kwargs):
    proc = spawn(argv, **kwargs)
    if '--message' in argv:
        os.kill(os.getpid(), signal.SIGTERM)
    return proc
subprocess.Popen = cancel
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
'''
        (self.home / "codex").write_text('''#!/usr/bin/env python3
import sys
from pathlib import Path
if '--message' in sys.argv:
    Path('sent').touch()
''')
        proc = subprocess.run([sys.executable, "-c", script, *ARGV], input=b"cancel",
                              timeout=5, **self.options)
        self.assertEqual(proc.returncode, -signal.SIGTERM)
        self.assertFalse((self.home / "sent").exists())

    def test_linux_rechecks_child_after_opening_pidfd(self):
        # A readable pidfd means exit. Simulate that with a pipe at EOF,
        # and a PID that leaves the child list just as its pidfd is opened.
        workers = runpy.run_path(ARGV[0])["LinuxWorkers"]
        owner = os.getpid() + 1
        live, exited, reused = owner + 1, owner + 2, owner + 3
        children = {live, exited, reused}
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        eof, closed = os.pipe()
        os.close(closed)
        self.addCleanup(os.close, eof)
        pinned = {}
        signals = []

        def pin(pid):
            fd = os.dup(eof if pid == exited else reader)
            pinned[fd] = pid
            if pid == reused:
                children.remove(pid)
            return fd

        def send(fd, sig):
            signals.append((pinned[fd], sig))

        with patch.object(workers, "children", lambda _: children.copy()), \
                patch.object(os, "pidfd_open", pin, create=True), \
                patch.object(signal, "pidfd_send_signal", send, create=True):
            self.assertTrue(workers(owner).kill_workers())
        self.assertEqual(signals, [(owner, 0), (live, signal.SIGKILL)])
