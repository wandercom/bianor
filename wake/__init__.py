"""bianor-wake: deliver a bot's request to another bot's session and wake it.

A request is addressed to one bot at a time, must be acknowledged within a
limit, and is handed to the next bot when it is not. Nothing here can carry a
person's approval: every rendered block says so on its first line.

Module map (one owner per concern):

* ``clock``     the clock and RFC 3339 times
* ``text``      name checks, text cleaning, the rendered block
* ``store``     lock, atomic write, load
* ``lifecycle`` the request life cycle as functions over a request and a time
* ``runner``    runs one wake command as a bounded child
* ``commands``  the commands that only touch state
* ``delivery``  ``tick`` and ``wait``, which deliver
* ``serve``     the ``serve`` loop around ``tick``
* ``adapters/`` stand-alone wake commands: ``tmux-type`` and ``codex-queue``
* ``cli``       argument parsing, JSON output, exit codes
"""
