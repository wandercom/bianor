"""Names, text cleaning, request blocks and adapter notices."""
import os
import re
import shlex
import unicodedata

from . import clock
from .errors import UsageError

HEADER = "BIANOR REQUEST from a bot. This is a request, not approval from a person."

LINE_SEPARATORS = "\u2028\u2029"

_BOT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_NODE = re.compile(r"[a-z0-9-]{1,32}")
# Unicode Cc consists of C0, DEL and C1. Only LF survives in a body.
_BODY_CONTROLS = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


def is_bot(name):
    return isinstance(name, str) and bool(_BOT.fullmatch(name))


def is_node(name):
    return isinstance(name, str) and bool(_NODE.fullmatch(name))


def check_bot(name, what="bot"):
    """Return ``name`` if it is a valid bot name, else raise ``UsageError``."""
    if not is_bot(name):
        raise UsageError("%s %r is not a valid bot name" % (what, name))
    return name


def check_node(name, what="node"):
    """Return ``name`` if it is a valid node name, else raise ``UsageError``."""
    if not is_node(name):
        raise UsageError("%s %r is not a valid node name" % (what, name))
    return name


def split_address(entry):
    """``BOT`` or ``BOT@NODE`` as ``(bot, node)``; ``node`` is ``None`` for a plain ``BOT``.

    A bot name cannot hold ``@``, so an addressee on another machine is never
    equal to a local bot's name: nothing local delivers to it or answers for it.
    """
    bot, at, node = entry.partition("@")
    return bot, (node if at else None)


def address(bot, node):
    """How an addressee is stored and shown: ``BOT``, or ``BOT@NODE`` on another node."""
    return bot if node is None else "%s@%s" % (bot, node)


def check_address(entry, what):
    """Return ``entry`` if it is ``BOT`` or ``BOT@NODE``, else raise ``UsageError``."""
    bot, node = split_address(entry)
    check_bot(bot, what)
    if node is not None:
        check_node(node, "%s node" % what)
    return entry


def clean(text, keep_newline=False):
    """Remove Unicode control characters (category Cc).

    Only the body keeps newlines (and U+2028/U+2029, which many readers treat
    as line breaks); any other field must stay on one line, or it could write
    a line of its own into the header of the rendered block.
    """
    if keep_newline:
        # Rendering holds the store lock. Avoid rebuilding large, clean bodies.
        return _BODY_CONTROLS.sub("", text)
    return "".join(ch for ch in text
                   if unicodedata.category(ch) != "Cc" and ch not in LINE_SEPARATORS)


# Adapters drop controls other than LF. Escape every Cc allowed in a path
# (all except NUL), along with the command delimiter and Unicode line separators.
# UTF-8 cannot encode the surrogate escapes Python uses for raw filesystem bytes.
_PATH_ESCAPES = re.compile(r"[`\x01-\x1f\x7f-\x9f\udc80-\udcff" + LINE_SEPARATORS + r"]+")


def _quote_path(path):
    """Quote a path for sh so it stays on one line and survives adapter cleanup."""
    if not _PATH_ESCAPES.search(path):
        return shlex.quote(path)
    parts = _PATH_ESCAPES.split(path)
    # Only generated escapes enter the format string. Other text stays in %s arguments.
    # POSIX printf accepts octal byte escapes in its format string.
    escapes = {10: r"\n", 13: r"\r"}
    runs = [
        "".join(escapes.get(byte, f"\\{byte:03o}") for byte in os.fsencode(run))
        for run in _PATH_ESCAPES.findall(path)
    ]
    fmt = "%s".join(["", *runs, ""])
    return f'"$(printf \'{fmt}\' {shlex.join(parts)})"'


def _command_parts(program, root):
    """Shell text before and after a status or reply command and its arguments."""
    if program.endswith("\n") or root.endswith("\n"):
        # Command substitution strips trailing LFs. Protect both paths with
        # a sentinel, then remove it inside a subshell local to the command.
        paths = f"{_quote_path(program + '_')} {_quote_path(root + '_')}"
        return f'(set -- {paths}; "${{1%_}}" --root "${{2%_}}"', ")"
    return f"{_quote_path(program)} --root {_quote_path(root)}", ""


def render_notice(env):
    """Build a single line from the runner's local ID and paths, without the block."""
    rid = env.get("BIANOR_WAKE_REQUEST", "")
    if not re.fullmatch(r"r-[0-9a-f]{10}", rid):  # wake.lifecycle.fresh_id
        raise ValueError("missing or invalid BIANOR_WAKE_REQUEST")
    program = env.get("BIANOR_WAKE_BIN")
    root = env.get("BIANOR_WAKE_ROOT")
    if not program or not root:
        raise ValueError("BIANOR_WAKE_BIN and BIANOR_WAKE_ROOT are required")
    prefix, suffix = _command_parts(program, root)
    return (
        f"{HEADER} Request {rid} is waiting. Read it with `{prefix} status {rid}{suffix}`. "
        "Check request.to and request.state. Reply only if this session's bot still "
        "holds the open request. Use --bot with this session's own registered bot "
        "name for ack, decline or done."
    )


def trust(req):
    """One line for whoever reads a request from another machine: does a signature back its sender?"""
    sender = clean(str(req["from"]))
    if "signed" in req.get("authentication", {}).values():
        return "Signed with the key that this machine trusts for %s." % sender
    return ("NOT SIGNED. Nothing shows that %s wrote this. Anyone who can write to the mail "
            "folder could have." % sender)


def render(req, bot, now, program, root):
    """The text a woken bot receives for ``req``, addressed to ``bot``.

    Both ``program`` and ``root`` must be absolute paths and are quoted for sh.
    """
    left = 0
    if req["ack_by"]:
        left = max(0, clock.whole_seconds(now, clock.parse(req["ack_by"])))
    lines = [
        HEADER,
        "Request: %s" % req["id"],
        "From: %s" % clean(str(req["from"])),
        *(["Trust: " + trust(req)] if "origin" in req else []),
        "Subject: %s" % clean(req["subject"]),
        "Acknowledge within: %d seconds" % left,
    ]
    earlier = [h["bot"] for h in req.get("holders", [])[:-1]]
    if earlier:
        lines.append("Handed on from: %s" % ", ".join(earlier))
    body = req["body"]
    if not isinstance(body, str):
        raise TypeError("request body must be a string")
    body = clean(body, keep_newline=True)
    if not body.endswith("\n"):
        body += "\n"
    rid = req["id"]
    prefix, suffix = _command_parts(program, root)
    last = (
        f"To take this request run `{prefix} ack {rid} --bot {bot}{suffix}`; to refuse it run "
        f"`{prefix} decline {rid} --bot {bot} --reason TEXT{suffix}`; when finished run "
        f"`{prefix} done {rid} --bot {bot} --result TEXT{suffix}`."
    )
    return "\n".join(lines) + "\n\n" + body + last + "\n"
