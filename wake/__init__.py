"""bianor-wake: deliver a bot's request to another bot's session and wake it.

A request is addressed to one bot at a time, must be acknowledged within a
limit, and is handed to the next bot when it is not. Nothing here can carry a
person's approval: every rendered block says so on its first line.

Module map (one owner per concern):

* ``clock``      the clock and RFC 3339 times
* ``text``       name checks (bot, node, ``BOT@NODE``), text cleaning, the rendered block
* ``store``      lock, atomic write, load, the node name read without a lock
* ``lifecycle``  the request life cycle as functions over a request and a time
* ``runner``     runs one wake command as a bounded child
* ``commands``   the commands that only touch state
* ``delivery``   ``tick`` and ``wait``, which deliver
* ``serve``      the ``serve`` loop around ``tick``; the loop itself, which ``carry`` shares
* ``envelope``   a request or an answer on its way to another machine: fields, id, checks
* ``mailfolder`` the mail folder: an entry read without trust, an envelope written once
* ``gitmail``    Git as the carrier of a mail folder: pull, commit what was added, push
* ``exchange``   what the state says about mail: what must go out, taking in what came
* ``carry``      one pass between a root and the mail folder, in a safe order; its loop
* ``adapters/``  stand-alone wake commands: ``tmux-type`` and ``codex-queue``
* ``cli``        argument parsing, JSON output, exit codes

A request for a bot on another machine (``docs/ACROSS-MACHINES.md``) stays an
ordinary request here; only ``carry`` moves anything between machines.
"""
