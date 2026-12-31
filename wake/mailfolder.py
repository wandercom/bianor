"""The mail folder: ``MAIL/<to_node>/<id>.json``, read without trust, written once.

Every machine sees a copy of the folder. What keeps the copies the same is not
this module's business; it only reads this node's directory and adds files to
the directories of other nodes. Nothing here changes, renames or removes an
envelope. All paths are opened relative to an open directory, so a link that
is swapped in between a check and its use is not followed.
"""
from contextlib import contextmanager, suppress
import errno
import os
import secrets
import stat

from . import envelope
from .errors import MailError

_DIR = os.O_RDONLY | os.O_DIRECTORY
_NO_HARD_LINKS = (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS)


def path(env):
    """Where ``env`` lives, relative to the mail folder."""
    return os.path.join(env["to_node"], env["id"] + ".json")


def present(mail_dir, env):
    """Whether the envelope is in the folder as a regular file not reached through a link."""
    try:
        top = os.open(mail_dir, _DIR)
        try:
            fd = os.open(env["to_node"], _DIR | os.O_NOFOLLOW, dir_fd=top)
            try:
                return stat.S_ISREG(os.lstat(env["id"] + ".json", dir_fd=fd).st_mode)
            finally:
                os.close(fd)
        finally:
            os.close(top)
    except OSError:
        return False


def read(mail_dir, node, settled):
    """Judge every entry of ``MAIL/<node>/``; return ``[(name, reason, envelope)]``.

    ``reason`` is ``None`` for an envelope that is whole, well formed and for
    this node; then ``envelope`` is the decoded object. Otherwise ``reason``
    names why the entry is refused and ``envelope`` is ``None``. Names starting
    with ``.`` are a writer's and are skipped; so are envelopes whose id is in
    ``settled``, which are never looked at again. A node directory that is a
    link, is not a directory or cannot be listed is one refusal under the
    node's name, and nothing in it is read. Nothing found here raises; only a
    mail folder that cannot be opened at all does.
    """
    top = _open(mail_dir)
    try:
        try:
            seen = os.lstat(node, dir_fd=top)
            if stat.S_ISLNK(seen.st_mode):
                return [(node, "symlink", None)]
            if not stat.S_ISDIR(seen.st_mode):
                return [(node, "not-a-directory", None)]
            fd = os.open(node, _DIR | os.O_NOFOLLOW, dir_fd=top)
        except FileNotFoundError:
            return []  # nothing has been written for this node yet
        except OSError:
            return [(node, "unreadable", None)]
        try:
            try:
                names = sorted(os.listdir(fd))
            except OSError:
                return [(node, "unreadable", None)]
            entries = []
            for name in names:
                if name.startswith(".") or (name.endswith(".json") and name[:-5] in settled):
                    continue
                reason, env = _entry(fd, name, node)
                entries.append((name, reason, env))
            return entries
        finally:
            os.close(fd)
    finally:
        os.close(top)


def _entry(fd, name, node):
    reason, raw = _bytes(fd, name)
    if reason:
        return reason, None
    env = envelope.decode(raw)
    if env is None:
        return "unreadable", None
    reason = envelope.check(env, name, node)
    return (reason, None) if reason else (None, env)


def _bytes(fd, name):
    """``(reason, None)`` or ``(None, content)`` for one entry of an open directory.

    The entry is judged by ``lstat`` first, so a link or a FIFO is refused
    without being opened. The open itself still refuses a link and does not
    block, in case the entry changed in between, and the size seen earlier is
    not trusted: at most the limit plus one byte is read.
    """
    try:
        seen = os.lstat(name, dir_fd=fd)
    except OSError:
        return "unreadable", None
    if stat.S_ISLNK(seen.st_mode):
        return "symlink", None
    if not stat.S_ISREG(seen.st_mode):
        return "not-a-regular-file", None
    if seen.st_size > envelope.MAX_BYTES:
        return "too-large", None
    try:
        entry = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except OSError as exc:
        return ("symlink" if exc.errno == errno.ELOOP else "unreadable"), None
    try:
        if not stat.S_ISREG(os.fstat(entry).st_mode):
            return "not-a-regular-file", None
        raw = b""
        while len(raw) <= envelope.MAX_BYTES:
            chunk = os.read(entry, envelope.MAX_BYTES + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
    except OSError:
        return "unreadable", None
    finally:
        os.close(entry)
    if len(raw) > envelope.MAX_BYTES:
        return "too-large", None
    return None, raw


def write(mail_dir, envelopes):
    """Add ``envelopes`` to the folder; return ``(written, unwritten)``.

    ``written`` are the envelopes that are in the folder now. A name that
    already exists counts and is left alone: an earlier pass that failed later
    on put it there. ``unwritten`` is ``{node: reason}`` for each destination
    directory that could not be written into; none of its envelopes counts,
    and the other destinations are not affected. A destination is made if
    missing and is never entered through a symbolic link.
    """
    top = _open(mail_dir)
    try:
        unwritten = {}
        for node in sorted({env["to_node"] for env in envelopes}):
            reason = _write_node(top, node, [e for e in envelopes if e["to_node"] == node])
            if reason:
                unwritten[node] = reason
    finally:
        os.close(top)
    return [env for env in envelopes if env["to_node"] not in unwritten], unwritten


def _open(mail_dir):
    try:
        return os.open(mail_dir, _DIR)
    except OSError as exc:
        raise MailError("cannot open mail folder %s: %s" % (mail_dir, exc))


def _write_node(top, node, envelopes):
    """Write into ``MAIL/<node>``; ``None``, or why that directory cannot be written into."""
    try:
        try:
            os.mkdir(node, dir_fd=top)
        except FileExistsError:
            pass
        seen = os.lstat(node, dir_fd=top)
        if stat.S_ISLNK(seen.st_mode):
            return "symlink"
        if not stat.S_ISDIR(seen.st_mode):
            return "not-a-directory"
        fd = os.open(node, _DIR | os.O_NOFOLLOW, dir_fd=top)
        try:
            for env in envelopes:
                _once(fd, env["id"] + ".json", envelope.encode(env))
        finally:
            os.close(fd)
    except OSError:
        return "unwritable"
    return None


def _once(fd, final, data):
    """Create ``final`` with ``data`` so that a reader never sees half of it.

    The bytes go to a name starting with ``.`` (which readers skip), are
    synced, and get their final name by a hard link, which fails rather than
    replaces if the name exists. Where hard links are not supported the file
    is created exclusively under its final name instead; a reader that meets
    it half written refuses it as unreadable and takes it on a later pass.
    """
    try:
        os.lstat(final, dir_fd=fd)
        return
    except FileNotFoundError:
        pass
    published, unlink_error = _publish_by_link(fd, final, data)
    if not published:
        # Reuse the temporary file's descriptor slot for the destination.
        try:
            with _new_file(fd, final) as handle:
                _write(handle, data)
        except FileExistsError:
            pass
    if unlink_error is not None:
        # Report the cleanup failure. The next pass will find the final name.
        raise unlink_error
    try:
        os.fsync(fd)
    except OSError:
        pass  # not every share can sync a directory; the file itself is synced


def _try_link(fd, tmp, final, opened):
    """Return False only when the share needs exclusive creation instead."""
    try:
        os.link(tmp, final, src_dir_fd=fd, dst_dir_fd=fd)
    except FileExistsError:
        pass
    except OSError as exc:
        if exc.errno not in _NO_HARD_LINKS:
            raise
        # EPERM can also mean a directory replaced the source. Only fall
        # back when it was our file that the share refused to link.
        if not os.path.samestat(opened, os.lstat(tmp, dir_fd=fd)):
            raise
        return False
    return True


def _publish_by_link(fd, final, data):
    """Return (published, unlink_error) so fallback can run before reporting cleanup errors."""
    name = ".%s.%s" % (final, secrets.token_hex(4))
    ours = False
    try:
        with _new_file(fd, name) as handle:
            opened = os.fstat(handle)
            try:
                _write(handle, data)
            except BaseException:
                # Check while the handle prevents inode reuse. If this fails,
                # leave the name alone and propagate the original failure.
                with suppress(OSError):
                    ours = os.path.samestat(opened, os.lstat(name, dir_fd=fd))
                raise
            ours = True
        # A share can report a delayed write error on close.
        published = _try_link(fd, name, final, opened)
    except BaseException:
        # Cleanup must not turn an interrupt into an ordinary unwritable node.
        if ours:
            with suppress(OSError):
                _remove_temporary(fd, name, opened)
        raise
    return published, _remove_temporary(fd, name, opened)


def _remove_temporary(fd, name, opened):
    """Raise on an unreadable identity. Return any unlink error for reporting after fallback."""
    # Some shares require close before unlink. Check for a swap during close or link.
    if os.path.samestat(opened, os.lstat(name, dir_fd=fd)):
        try:
            # A same-user writer can still swap the name between this lstat and unlink.
            os.unlink(name, dir_fd=fd)
        except OSError as exc:
            # Even after an unlink error the share may allow exclusive creation.
            return exc
    return None


@contextmanager
def _new_file(fd, name):
    handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=fd)
    try:
        yield handle
    except BaseException:
        with suppress(OSError):
            os.close(handle)
        raise
    else:
        os.close(handle)


def _write(handle, data):
    with os.fdopen(handle, "wb", closefd=False) as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
