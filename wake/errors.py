"""Exceptions that the command line turns into exit codes."""


class UsageError(Exception):
    """The caller gave something invalid; exit code 2."""


class StoreError(Exception):
    """State could not be read or written; exit code 1."""


class MailError(Exception):
    """The mail folder could not be read or written; exit code 1."""


class GitError(Exception):
    """A ``git`` command of a pass failed; exit code 1.

    ``step`` is the part of the pass it belongs to: ``pull``, ``commit`` or ``push``.
    """

    def __init__(self, step, message):
        super().__init__(message)
        self.step = step

    def __reduce__(self):
        """Let BaseException.__setstate__ restore args of any length after construction."""
        return type(self), (self.step, ""), {**self.__dict__, "args": self.args}


def shown(exc):
    """The JSON object printed on stderr for a failed pass or a failed step of a loop."""
    if isinstance(exc, UsageError):
        return {"error": "usage", "message": str(exc)}
    if isinstance(exc, GitError):
        return {"error": "git", "step": exc.step, "message": str(exc)}
    if isinstance(exc, MailError):
        return {"error": "mail", "message": str(exc)}
    if isinstance(exc, StoreError):
        return {"error": "internal", "message": str(exc)}
    return {"error": "internal", "message": "%s: %s" % (type(exc).__name__, exc)}
