"""Run one wake command as a bounded child process."""
import os
import signal
import subprocess

WAKE_TIMEOUT_SECONDS = 30


def run(argv, stdin_text, request_id, root):
    """Run ``argv`` (no shell) with the block on stdin; return ``(ok, detail)``.

    The child gets its own process group so that on timeout everything it
    started is killed. Its output is discarded: it must not reach tick's own
    stdout. Real time, not ``BIANOR_WAKE_NOW``, bounds it.
    """
    # The block tells the session to run `bianor-wake ack ...` without --root,
    # so the session must find the root in its environment.
    env = dict(os.environ, BIANOR_WAKE_REQUEST=request_id,
               BIANOR_WAKE_ROOT=os.path.abspath(root))
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    except (OSError, ValueError) as exc:
        return False, "could not start: %s" % exc
    try:
        proc.communicate(stdin_text.encode("utf-8"), timeout=WAKE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()
        return False, "timed out after %d seconds" % WAKE_TIMEOUT_SECONDS
    if proc.returncode == 0:
        return True, None
    if proc.returncode < 0:
        return False, "killed by signal %d" % -proc.returncode
    return False, "exit status %d" % proc.returncode
