"""``carry``: one pass between this root and the mail folder, or a loop of passes.

The order of a pass is what makes it safe to fail anywhere:

1. Take the pass lock, so two passes on one root never run over each other.
2. Under the state lock: apply due hand-overs and work out which envelopes
   must be written. Nothing is marked.
3. Git mode: recover files left by an earlier pass, then pull. A confirmed
   staged file must not block a merge when a sibling cannot be checked.
4. Read this node's entries. No lock is held: a mounted share can hang.
5. Write the envelopes that are due. A name that is already there counts. A
   destination directory that cannot be written into is skipped and reported;
   its envelopes stay due and everything else goes on.
6. Git mode: defer a destination if any of its files cannot be confirmed.
   Commit the rest, then push if the branch is ahead of its upstream,
   whichever pass made the commits.
7. Under the state lock again: mark the envelopes written and take in what
   was read.

One broken directory never stops a pass. Only a mail folder that is missing
or cannot be opened does, and in Git mode a failed ``git`` step.

A pass that stops before step 7 has recorded nothing but hand-overs that were
due anyway: nothing was taken in, also of what a pull brought, and nothing
counts as written. An envelope's name follows from its turn, so the next pass
finds its files already there, commits and pushes what is not yet committed
or pushed, and writes nothing twice. The state lock is never held across a
folder read, a folder write or a ``git`` command.
"""
import fcntl
import io
import json
import os
import time

from . import channel, clock, commands, exchange, gitmail, mailfolder, serve
from .errors import MailError, StoreError, UsageError


def carry(store, mail_dir, use_git, every, out):
    """Run one pass and print its line, or loop every ``every`` seconds; the exit code."""
    with store.transaction() as data:
        if data.get("node") is None:
            raise UsageError("carry needs a node name: run `node NAME` on this root first")
    if every is None:
        line = json.dumps(once(store, mail_dir, use_git)) + "\n"
        try:
            out.write(line)
            out.flush()
        except BrokenPipeError:
            try:
                serve.discard_stdout(out)
            except (AttributeError, OSError):
                # A buffered wrapper without a usable descriptor can still
                # retry at shutdown. Close it while we can handle the error.
                if isinstance(out, io.IOBase):
                    try:
                        out.close()
                    except OSError:
                        pass
            return 1
        return 0

    def step(stop):
        result = once(store, mail_dir, use_git, stop)
        if result and any(result[k] for k in ("written", "taken", "refused", "unwritten")):
            return result
        return None

    return serve.loop(every, out, step)


def once(store, mail_dir, use_git, stop=None):
    """One pass; the object to print. ``None`` if ``stop`` came true while waiting its turn."""
    lock = _pass_lock(store.root, stop)
    if lock is None:
        return None
    try:
        return _pass(store, mail_dir, use_git)
    finally:
        os.close(lock)  # closing releases the flock, as the end of the process would


def _pass_lock(root, stop):
    """An ``flock`` of the pass's own (not the state lock); waits for a pass that is running."""
    try:
        fd = os.open(os.path.join(root, "carry.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        raise StoreError("cannot open carry.lock: %s" % exc)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            pass
        if stop is not None and stop():
            os.close(fd)
            return None
        time.sleep(serve.SLICE)


def _absent(mail_dir, env):
    """Check for a missing name without following a destination symlink.

    ``present`` returns False for both missing files and I/O errors. A new
    name that is definitely absent need not hold up older files.
    """
    node, name = os.path.split(mailfolder.path(env))
    try:
        fd = os.open(os.path.join(mail_dir, node), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.lstat(name, dir_fd=fd)
        except FileNotFoundError:
            return True
        finally:
            os.close(fd)
    except OSError:
        pass
    return False


def _recovery_paths(git, mail_dir, due):
    """Recover confirmed files before pull, without crediting any destination."""
    present, missing = [], []
    for env in due:
        if mailfolder.present(mail_dir, env):
            present.append((env["to_node"], mailfolder.path(env)))
        else:
            missing.append(env)
    nodes = {node for node, _ in present}
    deferred = {env["to_node"] for env in missing
                if env["to_node"] in nodes and not _absent(mail_dir, env)}
    staged = set()
    if deferred:
        # A staged file or an intent-to-add entry (git add -N) can block the
        # merge even after its request expires and drops out of the due list.
        candidates = [path for node, path in present if node in deferred]
        _, names = git._run("commit", ["diff", "--cached", "--ita-visible-in-index",
                                       "--name-only", "-z", "--"] + candidates)
        staged = set(names.split("\0"))
    return [path for node, path in present if node not in deferred or path in staged]


def _pass(store, mail_dir, use_git):
    if not os.path.isdir(mail_dir):
        raise MailError("mail folder %s is not an existing directory" % mail_dir)
    with store.transaction() as data:
        now = clock.now()
        commands._due_all(data, now)
        node = data["node"]
        due = exchange.due(data, now, channel.due(store, data))
        channels = channel.joined(data)
        settled = exchange.settled(data)
    git = gitmail.Git(mail_dir, node, store.root) if use_git else None
    if git:
        git.check()
        git.commit(_recovery_paths(git, mail_dir, due))
        git.pull()
    entries = [entry for place in [node] + channels
               for entry in mailfolder.read(mail_dir, place, settled)]
    written, unwritten = mailfolder.write(mail_dir, due)
    if git:
        for env in written:
            if not mailfolder.present(mail_dir, env):
                unwritten[env["to_node"]] = "unwritable"
        written = [env for env in written if env["to_node"] not in unwritten]
        paths = [mailfolder.path(env) for env in written]
        git.commit(paths)
        git.push()
    with store.transaction() as data:
        now = clock.now()
        commands._due_all(data, now)
        if git and written:
            # mark_written takes the first answer with a matching id. Two peers
            # can share that id, so put confirmed paths first, preserving the
            # order of both the written answers and those left due.
            confirmed = set(paths)
            outbox = data.get("mail", {}).get("outbox", [])
            outbox.sort(key=lambda item: mailfolder.path(item["envelope"]) not in confirmed)
        ids = exchange.mark_written(data, written, now)
        skipped = exchange.note_unwritten(data, written, unwritten, now)
        taken, refused = exchange.take_in(data, entries, now,
                                          lambda env: channel.keep(store.root, env))
    return {"ok": True, "written": ids, "taken": taken, "refused": refused, "unwritten": skipped}
