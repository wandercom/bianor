"""Argument parsing, JSON output and exit codes.

Parsing is hand-written because values such as ``--body -x`` must be taken as
values, which argparse refuses.
"""
from datetime import date
import json
import math
import os
import re
import sys

from . import (carry, channel, clock, commands, delivery, envelope, errors, roster, serve,
               text)
from .errors import GitError, MailError, StoreError, UsageError
from .store import Store, peek_node

MAX_ACK_WITHIN = 10 ** 9

# command -> (positional names, {option: required}); an option in FLAGS takes no value
FLAGS = ("--git",)
SPEC = {
    "node": (["NAME"], {}),
    "peer": (["add|remove", "NAME"], {}),
    "key": (["create|trust|revoke", "AGENT"], {"--node": False, "--public": False}),
    "unsigned-until": (["DATE"], {}),
    "roster": (["FILE"], {}),
    "peers": ([], {}),
    "register": (["BOT"], {"--wake": True, "--argv": False}),
    "where": ([], {}),
    "bots": ([], {}),
    "send": ([], {"--from": True, "--to": True, "--subject": True, "--body": True,
                  "--ack-within": False, "--escalate": False}),
    "channel": (["join|leave", "NAME"], {}),
    "post": (["CHANNEL"], {"--from": True, "--subject": True, "--body": True,
                           "--thread": False}),
    "posts": (["CHANNEL"], {"--after": False, "--thread": False, "--limit": False}),
    "wait": (["BOT"], {"--timeout": False}),
    "ack": (["REQUEST"], {"--bot": True}),
    "decline": (["REQUEST"], {"--bot": True, "--reason": True}),
    "done": (["REQUEST"], {"--bot": True, "--result": True}),
    "tick": ([], {}),
    "serve": ([], {"--every": False}),
    "carry": ([], {"--mail": True, "--git": False, "--every": False}),
    "status": (["REQUEST?"], {}),
    "log": (["REQUEST?"], {}),
}


def _parse(command, tokens):
    names, options = SPEC[command]
    opts, pos, i = {}, [], 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            pos.extend(tokens[i + 1:])
            break
        if tok.startswith("--"):
            name, eq, value = tok.partition("=")
            if name not in options:
                raise UsageError("unknown option %s for %s" % (name, command))
            if name in FLAGS:
                if eq:
                    raise UsageError("%s takes no value" % name)
                value = True
            elif not eq:
                if i + 1 >= len(tokens):
                    raise UsageError("%s needs a value" % name)
                i += 1
                value = tokens[i]
            if name in opts:
                raise UsageError("%s given twice" % name)
            opts[name] = value
        elif tok.startswith("-") and len(tok) > 1:
            raise UsageError("unknown option %s for %s" % (tok, command))
        else:
            pos.append(tok)
        i += 1
    for name, required in options.items():
        if required and name not in opts:
            raise UsageError("%s requires %s" % (command, name))
    most = len(names)
    least = len([n for n in names if not n.endswith("?")])
    if not least <= len(pos) <= most:
        raise UsageError("%s takes %s" % (command, " ".join(names) or "no arguments"))
    return pos, opts


def _nonempty(value, what, keep_newline=False):
    cleaned = text.clean(value, keep_newline)
    if not cleaned:
        raise UsageError("%s must not be empty" % what)
    return cleaned


def _body(value):
    if value.startswith("@"):
        try:
            with open(value[1:], encoding="utf-8", newline="") as handle:
                value = handle.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise UsageError("cannot read body file: %s" % exc)
    return _nonempty(value, "body", keep_newline=True)


def _every(opts, default):
    if "--every" not in opts:
        return default
    try:
        every = float(opts["--every"])
    except ValueError:
        every = -1.0
    if not 0 < every <= serve.MAX_EVERY:  # false for NaN as well
        raise UsageError("--every must be a number of seconds above 0 and at most %d"
                         % serve.MAX_EVERY)
    return every


def _run(argv, out, program):
    rest = list(argv)
    root = None
    if rest and (rest[0] == "--root" or rest[0].startswith("--root=")):
        if rest[0] == "--root":
            if len(rest) < 2:
                raise UsageError("--root needs a value")
            root, rest = rest[1], rest[2:]
        else:
            root, rest = rest[0][len("--root="):], rest[1:]
    if not rest:
        raise UsageError("no command given")
    command, tokens = rest[0], rest[1:]
    if command not in SPEC:
        raise UsageError("unknown command %r" % command)
    root = root if root is not None else os.environ.get("BIANOR_WAKE_ROOT")
    if not root:
        raise UsageError("no root: give --root DIR or set BIANOR_WAKE_ROOT")
    # Preserve .. after symlinks and avoid probing the root for where.
    if not os.path.isabs(root):
        root = os.path.join(os.getcwd(), root)
    if command == "where" and tokens:
        raise UsageError("where takes no arguments")
    pos, opts = _parse(command, tokens)
    clock.now()  # a bad BIANOR_WAKE_NOW is a usage error for every command

    if command == "where":
        return _emit(out, {"ok": True, "bin": program, "root": root, "node": peek_node(root)})
    if command == "node":
        return _emit(out, commands.node(Store(root), text.check_node(pos[0])))
    if command == "unsigned-until":
        try:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", pos[0]):
                raise ValueError
            day = date.fromisoformat(pos[0]).isoformat()
        except ValueError:
            raise UsageError("expected YYYY-MM-DD")
        return _emit(out, commands.unsigned_until(Store(root), day))
    if command == "key":
        action, agent = pos
        agent = _nonempty(agent, "agent")
        node = text.check_node(opts["--node"]) if "--node" in opts else None
        public = opts.get("--public")
        if action == "trust":
            if not node or not envelope.is_public_key(public):
                raise UsageError("trust requires --node NAME and --public 'ssh-ed25519 ...'")
        elif (action not in ("create", "revoke") or public is not None
              or (action == "create" and node)):
            raise UsageError("expected key create AGENT or key revoke AGENT [--node NAME]")
        return _emit(out, commands.key(Store(root), action, agent, node, public))
    if command == "peer":
        if pos[0] not in ("add", "remove"):
            raise UsageError("peer takes add NAME or remove NAME")
        name = text.check_node(pos[1])
        return _emit(out, commands.peer(Store(root), name, pos[0] == "add"))
    if command == "roster":
        return _emit(out, roster.apply(Store(root), pos[0]))
    if command == "channel":
        if pos[0] not in ("join", "leave"):
            raise UsageError("channel takes join NAME or leave NAME")
        return _emit(out, channel.member(Store(root), text.check_node(pos[1], "channel"),
                                         pos[0] == "join"))
    if command == "post":
        return _emit(out, channel.post(
            Store(root), text.check_node(pos[0], "channel"),
            text.check_bot(opts["--from"], "--from"), _nonempty(opts["--subject"], "--subject"),
            _body(opts["--body"]), opts.get("--thread")))
    if command == "posts":
        limit = opts.get("--limit", "50")
        if not re.fullmatch(r"[0-9]{1,4}", limit) or not int(limit):
            raise UsageError("--limit must be a whole number from 1 to 9999")
        return _emit(out, channel.posts(Store(root), text.check_node(pos[0], "channel"),
                                        opts.get("--after"), opts.get("--thread"), int(limit)))
    if command == "register":
        bot = text.check_bot(pos[0])
        wake, raw = opts["--wake"], opts.get("--argv")
        if wake not in ("listener", "command"):
            raise UsageError("--wake must be listener or command")
        parsed = None
        if wake == "listener" and raw is not None:
            raise UsageError("--argv is only for --wake command")
        if wake == "command":
            if raw is None:
                raise UsageError("--wake command needs --argv")
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if (not isinstance(parsed, list) or not parsed
                    or not all(isinstance(a, str) for a in parsed)):
                raise UsageError("--argv must be a JSON array of one or more strings")
        return _emit(out, commands.register(Store(root), bot, wake, parsed))
    if command == "send":
        to = opts["--to"].split(",")
        for entry in to:
            text.check_address(entry, "--to entry")
        within = opts.get("--ack-within", "300")
        if not re.fullmatch(r"[0-9]+", within) or not 0 < int(within) <= MAX_ACK_WITHIN:
            raise UsageError("--ack-within must be a positive integer")
        escalate = opts.get("--escalate")
        if escalate is not None:
            escalate = _nonempty(escalate, "--escalate")
        args = (_nonempty(opts["--from"], "--from"), to,
                _nonempty(opts["--subject"], "--subject"), _body(opts["--body"]),
                int(within), escalate)
        return _emit(out, commands.send(Store(root), *args))
    if command == "wait":
        bot = text.check_bot(pos[0])
        timeout = None
        if "--timeout" in opts:
            try:
                timeout = float(opts["--timeout"])
            except ValueError:
                timeout = -1.0
            if not math.isfinite(timeout) or timeout < 0:
                raise UsageError("--timeout must be a non-negative number")
        return delivery.wait(Store(root), bot, timeout, out.buffer, program)
    if command in ("ack", "decline", "done"):
        bot = text.check_bot(opts["--bot"], "--bot")
        store = Store(root)
        if command == "ack":
            reply = commands.ack(store, pos[0], bot)
        elif command == "decline":
            reply = commands.decline(store, pos[0], bot, _nonempty(opts["--reason"], "--reason"))
        else:
            reply = commands.done(store, pos[0], bot, _nonempty(opts["--result"], "--result"))
        return _emit(out, reply)
    if command == "serve":
        every = _every(opts, serve.DEFAULT_EVERY)
        return serve.serve(Store(root), every, out, program)
    if command == "carry":
        return carry.carry(Store(root), opts["--mail"], "--git" in opts,
                           _every(opts, None), out)
    store = Store(root)
    if command == "bots":
        return _emit(out, commands.bots(store))
    if command == "peers":
        return _emit(out, commands.peers(store))
    if command == "tick":
        return _emit(out, delivery.tick(store, program))
    rid = pos[0] if pos else None
    return _emit(out, commands.status(store, rid) if command == "status"
                 else commands.log(store, rid))


def _emit(out, obj):
    out.write(json.dumps(obj) + "\n")
    out.flush()
    return 0


def _fail(kind, exc):
    sys.stderr.write(json.dumps({"error": kind, "message": str(exc)}) + "\n")


def main(argv=None, *, program=None):
    """Return the exit code. Without an absolute program path, use this package's sibling launcher."""
    try:
        if program is None:
            base = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
            program = os.path.join(base, "bin", "bianor-wake")
        return _run(sys.argv[1:] if argv is None else argv, sys.stdout, program)
    except UsageError as exc:
        _fail("usage", exc)
        return 2
    except BrokenPipeError:
        return 1
    except KeyboardInterrupt:
        return 130
    except (GitError, MailError) as exc:
        sys.stderr.write(json.dumps(errors.shown(exc)) + "\n")
        return 1
    except StoreError as exc:
        _fail("internal", exc)
        return 1
    except Exception as exc:  # never a traceback
        _fail("internal", "%s: %s" % (type(exc).__name__, exc))
        return 1
