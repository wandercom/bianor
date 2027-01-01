"""Git as the carrier of a mail folder: pull, commit the envelopes added, push.

The mail folder is the top of a Git working copy whose current branch has an
upstream. ``git`` is the only program run: it is found on ``PATH`` and started
without a shell, with stdin closed, in a session of its own (so nothing can
ask a question on a terminal) and with a limit on its time. What the pass
relies on is passed explicitly instead of trusting the owner's configuration:

* an identity of the tool's own, so a commit never fails for want of one;
* ``pull --no-rebase`` with ``pull.ff=true``: a merge, never a rebase, also
  when the owner has set ``pull.ff=only`` (a lost push race needs a merge);
* ``commit.gpgsign=false``: nothing may wait for a passphrase;
* ``core.hooksPath`` pointed at an empty directory in the root, so the working
  copy's own hooks do not run. The hooks of the repository pushed to are not
  ours to switch off and still run.

Never used: a forced push, a rebase, a reset, an amended commit, a switch of
branch, or anything that renames or removes a file in the folder. Files are
only added, except that a node can replace one of its own whose signature its
author's present key did not make. Nobody else writes that name, so two
machines writing at once never conflict; the
one thing done about a merge that did not finish is ``git merge --abort``,
which puts the working copy back as it was so that the next pass can run.
"""
import os
import signal
import subprocess
import tempfile

from . import runner, text
from .errors import GitError

GIT_SECONDS = 120
PUSHES = 4  # the first push, then at most three more, each after a pull
# Variables that would point git at another repository than the mail folder.
_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
              "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
              "GIT_PREFIX")
_OUTPUT_READ = 65536
# How the lines begin that say why git failed, rather than what it was doing.
_TELLING = ("fatal:", "error:", "remote:", "CONFLICT", "! ")


def _reason(err, out):
    """One line of git's output for the failure message, cleaned and capped as for a wake command.

    The first line that names a failure if there is one (a rejected push
    starts with ``To URL``, a conflicted pull with ``From URL``), else the
    first line of stderr, else of stdout.
    """
    lines = []
    for handle in (err, out):
        handle.seek(0)
        for line in handle.read(_OUTPUT_READ).decode("utf-8", "replace").splitlines():
            line = text.clean(line).strip()
            if line:
                lines.append(line[:runner.REASON_CHARS])
    for line in lines:
        if line.startswith(_TELLING):
            return line
    return lines[0] if lines else ""


class Git:
    """The Git working copy at ``top``, used by ``node``'s pass on ``root``."""

    def __init__(self, top, node, root):
        self.top = top
        self._node = node
        self._hooks = os.path.join(root, "no-hooks")
        who = "bianor-wake %s" % node
        mail = "%s@bianor-wake.invalid" % node
        self._env = {k: v for k, v in os.environ.items() if k not in _REDIRECTS}
        self._env.update(
            GIT_TERMINAL_PROMPT="0", GIT_EDITOR=":", GIT_MERGE_AUTOEDIT="no",
            GIT_AUTHOR_NAME=who, GIT_AUTHOR_EMAIL=mail,
            GIT_COMMITTER_NAME=who, GIT_COMMITTER_EMAIL=mail)
        self._remote = self._ref = None

    def _run(self, step, args, accept=(0,)):
        """Run one git command; return ``(exit status, stdout)``.

        A status outside ``accept`` (``None`` accepts any) raises ``GitError``
        for ``step`` with the line of git's output that says why. Output goes
        to temporary files, not pipes, so a helper that git leaves running
        cannot keep us waiting.
        """
        argv = ["git", "-c", "core.hooksPath=" + self._hooks, "-c", "commit.gpgsign=false",
                "-c", "pull.ff=true", "-c", "core.fsmonitor=false"] + list(args)
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                proc = subprocess.Popen(
                    argv, cwd=self.top, env=self._env, stdin=subprocess.DEVNULL,
                    stdout=out, stderr=err, start_new_session=True)
            except (OSError, ValueError) as exc:
                raise GitError(step, "could not start git: %s" % exc)
            try:
                proc.wait(timeout=GIT_SECONDS)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait()
                raise GitError(step, "git %s timed out after %d seconds" % (args[0], GIT_SECONDS))
            if accept is None or proc.returncode in accept:
                out.seek(0)
                # Ref and upstream bytes must round-trip through subprocess argv.
                return proc.returncode, os.fsdecode(out.read())
            reason = _reason(err, out)
            status = ("killed by signal %d" % -proc.returncode if proc.returncode < 0
                      else "exit status %d" % proc.returncode)
            raise GitError(step, "git %s: %s%s" % (
                args[0], status, ": " + reason if reason else ""))

    def check(self):
        """Refuse anything but the top of a working copy on a branch with an upstream.

        Without this a mail folder that merely lies inside some other
        repository would have that repository pulled and pushed.
        """
        try:
            os.makedirs(self._hooks, exist_ok=True)
            empty = not os.listdir(self._hooks)
        except OSError as exc:
            raise GitError("pull", "cannot use %s: %s" % (self._hooks, exc))
        if not empty:
            raise GitError("pull", "%s must stay empty: it is where git looks for hooks"
                           % self._hooks)
        _, top = self._run("pull", ["rev-parse", "--show-toplevel"])
        try:
            same = os.path.samefile(top[:-1] if top.endswith("\n") else top, self.top)
        except OSError:
            same = False
        if not same:
            raise GitError("pull", "%s is not the top of a Git working copy" % self.top)
        # With a same-named tag, --short can return heads/<name> instead of <name>.
        code, ref = self._run("pull", ["symbolic-ref", "-q", "HEAD"], None)
        # Unicode whitespace can be part of a ref. Remove only Git's output delimiter.
        branch = ref.removesuffix("\n").removeprefix("refs/heads/")
        if code != 0 or not ref.startswith("refs/heads/") or not branch:
            raise GitError("pull", "the working copy is not on a branch")
        found = []
        for key in ("remote", "merge"):
            # Git uses the first merge entry for @{u}, but the last remote.
            lookup = "--get-all" if key == "merge" else "--get"
            code, value = self._run("pull", ["config", "-z", lookup,
                                             "branch.%s.%s" % (branch, key)], None)
            value = value.partition("\0")[0]
            if code != 0 or not value.strip(" \t\n\r\v\f"):
                raise GitError("pull", "branch %s has no upstream" % branch)
            found.append(value)
        self._remote, self._ref = found

    def _end_merge(self, step):
        """End a merge that did not finish, so that this pass or the next can run."""
        code, _ = self._run(step, ["rev-parse", "-q", "--verify", "MERGE_HEAD"], None)
        if code == 0:
            self._run(step, ["merge", "--abort"])

    def pull(self):
        """Merge what the upstream has. An upstream branch that does not exist yet has nothing."""
        self._end_merge("pull")
        try:
            # Two machines may each have made the first commit of an empty repository.
            self._run("pull", ["pull", "--no-rebase", "--no-edit", "--allow-unrelated-histories"])
        except GitError:
            self._end_merge("pull")
            if not self._upstream_unborn():
                raise

    def _upstream_unborn(self):
        """True when the remote answers and has no such branch (a fresh repository)."""
        code, _ = self._run("pull", ["rev-parse", "-q", "--verify", "@{u}"], None)
        if code == 0:
            return False
        code, _ = self._run("pull", ["ls-remote", "--exit-code", self._remote, self._ref], None)
        return code == 2

    def commit(self, paths):
        """Commit exactly ``paths`` (relative to the top), those of them not committed yet.

        The envelopes of this pass, and before the pull the ones an earlier
        failed pass left behind: staged files would stop a merge. Nothing else
        that is staged or changed in the working copy is committed.
        """
        if not paths:
            return
        self._run("commit", ["add", "--"] + paths)
        code, _ = self._run("commit", ["diff", "--cached", "--quiet", "--"] + paths, (0, 1))
        if code == 1:
            subject = "bianor-wake %s: %d envelope%s" % (
                self._node, len(paths), "" if len(paths) == 1 else "s")
            self._run("commit", ["commit", "--quiet", "-m", subject, "--"] + paths)

    def push(self):
        """Push if the branch is ahead of its upstream, whoever made the commits.

        A push that fails is tried again after a pull, ``PUSHES`` pushes in
        all; then the pass fails and the commits stay for the next pass.
        """
        if not self._ahead():
            return
        failure = None
        for attempt in range(PUSHES):
            if attempt:
                self.pull()
            try:
                self._run("push", ["push", "--quiet", self._remote, "HEAD:" + self._ref])
                return
            except GitError as exc:
                failure = exc
        raise failure

    def _ahead(self):
        if self._run("push", ["rev-parse", "-q", "--verify", "HEAD"], None)[0] != 0:
            return False  # no commit at all yet
        code, count = self._run("push", ["rev-list", "--count", "@{u}..HEAD"], None)
        return code != 0 or count.strip() != "0"  # an upstream that is not there yet: ahead
