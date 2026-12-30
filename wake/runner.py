"""Run one wake command as a bounded child process."""
import codecs
import os
import signal
import subprocess
import tempfile
from time import monotonic

from . import text

WAKE_TIMEOUT_SECONDS = 30
REASON_CHARS = 200
_STDERR_READ = 4096
# Leave room to settle the 45-second claim even after a 30-second timeout.
_STDERR_SCAN_SECONDS = 1


def _first_line(handle):
    """The first non-empty stderr line, cleaned and capped, or ``""``.

    Stderr goes to a temporary file, not a pipe: the end of the stream must not
    decide when the command has finished (a background child may keep it open),
    and a chatty command cannot fill our memory.
    If the scan budget expires, keep only the reason collected so far.
    """
    # Read only the bytes present at exit, without moving a background
    # writer's shared file offset or following its later output.
    deadline = monotonic() + _STDERR_SCAN_SECONDS
    fd = handle.fileno()
    size = os.fstat(fd).st_size
    offset = 0
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    reason = ""
    while offset < size and monotonic() < deadline:
        chunk = os.pread(fd, min(_STDERR_READ, size - offset), offset)
        offset += len(chunk)
        raw = decoder.decode(chunk, final=offset == size or not chunk)
        for part in raw.splitlines(keepends=True):
            reason += text.clean(part)
            reason = reason.lstrip()
            # Spaces at the cap may be internal if more text follows.
            if len(reason.rstrip()) >= REASON_CHARS:
                return reason[:REASON_CHARS]
            reason = reason[:REASON_CHARS]
            if reason and part[-1] in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029":
                return reason.rstrip()
        if not chunk:
            break
    return reason.rstrip()


def _with_reason(summary, err):
    reason = _first_line(err)
    return "%s: %s" % (summary, reason) if reason else summary


def run(argv, stdin_text, request_id, program, root):
    """Run ``argv`` (no shell) with the block on stdin; return ``(ok, detail)``.

    Supply ``program`` and ``root`` as absolute paths for the child environment.
    The child gets its own process group so that on timeout everything it
    started is killed. Its stdout is discarded and never reaches tick's own
    stdout. The first line of its stderr is kept in the failure detail: with
    nobody watching ``serve`` the log is the only record of why a wake failed.
    Real time, not ``BIANOR_WAKE_NOW``, bounds it.
    """
    env = dict(os.environ, BIANOR_WAKE_REQUEST=request_id,
               BIANOR_WAKE_BIN=program, BIANOR_WAKE_ROOT=root)
    # The block is stdin from a temporary file, not a pipe: a command that reads
    # none of it, or a background child that keeps stdin open, cannot make us
    # wait on a stream. Only the command's own exit (or the limit) decides.
    with tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as inp:
        try:
            inp.write(stdin_text.encode("utf-8"))
        except UnicodeEncodeError:
            return False, "could not encode wake input as UTF-8"
        inp.flush()
        inp.seek(0)
        try:
            proc = subprocess.Popen(
                argv, stdin=inp, stdout=subprocess.DEVNULL,
                stderr=err, env=env, start_new_session=True)
        except (OSError, ValueError) as exc:
            return False, "could not start: %s" % exc
        try:
            proc.wait(timeout=WAKE_TIMEOUT_SECONDS)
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
