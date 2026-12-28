"""Exceptions that the command line turns into exit codes."""


class UsageError(Exception):
    """The caller gave something invalid; exit code 2."""


class StoreError(Exception):
    """State could not be read or written; exit code 1."""
