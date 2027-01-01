"""Exceptions that the command line turns into exit codes."""

from copy import deepcopy


class UsageError(Exception):
    """The caller gave something invalid; exit code 2."""

    def __deepcopy__(self, memo):
        """Copy args as one tuple so annotations can refer back to it."""
        snapshot = type(self)()
        memo[id(self)] = snapshot
        args = self.args
        # As in GitError, copy nested arguments before entering the tuple copier.
        if id(args) not in memo:
            for arg in args:
                memo[id(arg)] = deepcopy(arg, memo)
        snapshot.args = deepcopy(args, memo)
        snapshot.__dict__ = deepcopy(self.__dict__, memo)
        return snapshot

    def __setstate__(self, state):
        """The constructor already restored args. An "args" key is metadata."""
        self.__dict__.update(state)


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
        """Restore edited args separately from the two constructor arguments."""
        return type(self), (self.step, ""), (self.args, self.__dict__)

    def __deepcopy__(self, memo):
        """Copy each argument and the metadata at their original nesting depth."""
        snapshot = type(self)(self.step, "")
        memo[id(self)] = snapshot
        args = self.args
        # Copy deeply nested arguments outside the tuple's extra stack frames.
        # Let deepcopy handle tuple reuse, cycles and the source tuple's lifetime.
        if id(args) not in memo:
            for arg in args:
                memo[id(arg)] = deepcopy(arg, memo)
        snapshot.__setstate__((deepcopy(args, memo), deepcopy(self.__dict__, memo)))
        return snapshot

    def __setstate__(self, state):
        """On PyPy, updating __dict__ alone leaves the exception message blank."""
        if isinstance(state, dict):  # Older pickles used a plain dictionary.
            attributes = state.copy()
            args = attributes.pop("args", self.args)
        else:
            args, attributes = state
        self.args = args
        self.__dict__.update(attributes)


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
