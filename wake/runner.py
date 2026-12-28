"""Run one wake command as a bounded child process."""
import os
import signal
import subprocess
import tempfile

from . import text

WAKE_TIMEOUT_SECONDS = 30
REASON_CHARS = 200
_STDERR_READ = 4096


def _first_line(handle):
    """The first non-empty stderr line, cleaned and capped, or ``""``.

    Stderr goes to a temporary file, not a pipe: the end of the stream must not
    decide when the command has finished (a background child may keep it open),
    and a chatty command cannot fill our memory.
    """
    handle.seek(0)
    raw = handle.read(_STDERR_READ).decode("utf-8", "replace")
    for line in raw.splitlines():
        line = text.clean(line).strip()
        if line:
            return line[:REASON_CHARS]
    return ""


def _with_reason(summary, err):
    reason = _first_line(err)
    return "%s: %s" % (summary, reason) if reason else summary


def run(argv, stdin_text, request_id, root):
    """Run ``argv`` (no shell) with the block on stdin; return ``(ok, detail)``.

    The child gets its own process group so that on timeout everything it
    started is killed. Its stdout is discarded and never reaches tick's own
    stdout. The first line of its stderr is kept in the failure detail: with
    nobody watching ``serve`` the log is the only record of why a wake failed.
    Real time, not ``BIANOR_WAKE_NOW``, bounds it.
    """
    # The block tells the session to run `bianor-wake ack ...` without --root,
    # so the session must find the root in its environment.
    env = dict(os.environ, BIANOR_WAKE_REQUEST=request_id,
               BIANOR_WAKE_ROOT=os.path.abspath(root))
    with tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=err, env=env, start_new_session=True)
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
            return False, _with_reason(
                "timed out after %d seconds" % WAKE_TIMEOUT_SECONDS, err)
        if proc.returncode == 0:
            return True, None
        if proc.returncode < 0:
            return False, _with_reason("killed by signal %d" % -proc.returncode, err)
        return False, _with_reason("exit status %d" % proc.returncode, err)
