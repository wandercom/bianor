"""Names, text cleaning and the block a model reads."""
import re
import unicodedata

from . import clock
from .errors import UsageError

HEADER = "BIANOR REQUEST from a bot. This is a request, not approval from a person."

LINE_SEPARATORS = "\u2028\u2029"

_BOT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def check_bot(name, what="bot"):
    """Return ``name`` if it is a valid bot name, else raise ``UsageError``."""
    if not _BOT.fullmatch(name):
        raise UsageError("%s %r is not a valid bot name" % (what, name))
    return name


def clean(text, keep_newline=False):
    """Remove Unicode control characters (category Cc).

    Only the body keeps newlines (and U+2028/U+2029, which many readers treat
    as line breaks); any other field must stay on one line, or it could write
    a line of its own into the header of the rendered block.
    """
    return "".join(
        ch for ch in text
        if (keep_newline and ch == "\n")
        or (unicodedata.category(ch) != "Cc"
            and (keep_newline or ch not in LINE_SEPARATORS))
    )


def render(req, bot, now):
    """The text a woken bot receives for ``req``, addressed to ``bot``."""
    left = 0
    if req["ack_by"]:
        left = max(0, int((clock.parse(req["ack_by"]) - now).total_seconds()))
    lines = [
        HEADER,
        "Request: %s" % req["id"],
        "From: %s" % req["from"],
        "Subject: %s" % req["subject"],
        "Acknowledge within: %d seconds" % left,
    ]
    earlier = [h["bot"] for h in req["holders"][:-1]]
    if earlier:
        lines.append("Handed on from: %s" % ", ".join(earlier))
    body = req["body"]
    if not body.endswith("\n"):
        body += "\n"
    rid = req["id"]
    last = (
        "To take this request run `bianor-wake ack %s --bot %s`; to refuse it run "
        "`bianor-wake decline %s --bot %s --reason TEXT`; when finished run "
        "`bianor-wake done %s --bot %s --result TEXT`."
    ) % (rid, bot, rid, bot, rid, bot)
    return "\n".join(lines) + "\n\n" + body + last + "\n"
