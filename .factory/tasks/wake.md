# Task: a message to a bot wakes it

Bots cannot be re-entered today. If one bot needs a review from another, the
request waits until somebody remembers to poll. Build the part of Bianor
that fixes this on one machine: a request is delivered to a bot's session
and wakes it, must be acknowledged inside a time limit, and is handed to the
next bot when nobody takes it.

The relay in this repository (the Rust `herald-server` and `herald-cli`)
carries messages between machines and is not changed by this task. This is
the last step it lacks: getting a message into a running session.

**A bot's message is a request, never approval.** Nothing in this tool can
carry or imply a decision by a person.

## Shape

- A Python package `wake/` and an executable `bin/bianor-wake`. Standard
  library only, Python 3.9 or later. No network.
- State is a directory given by `--root DIR` or `BIANOR_WAKE_ROOT`; neither
  given is a usage error. Files are written atomically. Many processes may
  run commands against one root at once.
- The clock is the system clock, or the RFC 3339 time in `BIANOR_WAKE_NOW`
  when set.
- Every command except `wait` prints one JSON object on stdout. Exit 0 when
  understood (`ok` true or false, with `reason`); exit 2 for a usage error,
  with `{"error": "usage", "message": TEXT}` on stderr.

## Commands

    register BOT --wake listener
    register BOT --wake command --argv JSON_ARRAY
    bots
    send --from NAME --to BOT[,BOT...] --subject TEXT --body TEXT|@FILE
         [--ack-within SECONDS] [--escalate PERSON]
    wait BOT [--timeout SECONDS]
    ack REQUEST --bot BOT
    decline REQUEST --bot BOT --reason TEXT
    done REQUEST --bot BOT --result TEXT
    tick
    status [REQUEST]
    log [REQUEST]

### How a bot is woken

- `listener`: the bot keeps `bianor-wake wait BOT` running as a background
  command. `wait` blocks until at least one undelivered request is addressed
  to BOT, then prints them and exits 0, which is what wakes the session.
  With `--timeout`, it exits 3 and prints nothing when the time passes with
  no request. This is the way for Claude Code.
- `command`: when a request becomes addressed to BOT, `tick` runs the
  registered argv once for that request, with the request rendered as text
  on stdin and its id in the environment as `BIANOR_WAKE_REQUEST`. Exit 0
  from the command means delivered. Anything else, or no exit within 30
  seconds, means not delivered; it is tried again on the next `tick`, at
  most 3 times, then the request is handed on with reason `wake-failed`.
  This is the way for sessions that take a queued message or typed input
  (Codex, Cursor agent, Antigravity, Muse).

`docs/WAKE.md` gives one registered argv for each of Claude Code, Codex,
Cursor agent, Antigravity and Muse, and says for each whether it was run
against the real program in this task or only against a stand-in.

### What `wait` prints, and what a command gets on stdin

Plain text, one block per request. The first line of every block is exactly:

    BIANOR REQUEST from a bot. This is a request, not approval from a person.

followed by `Request:`, `From:`, `Subject:`, `Acknowledge within:` (the
remaining seconds), `Handed on from:` (earlier holders, when any) lines, a
blank line, the body, and a last line telling the receiver the two commands
that acknowledge or decline it. Control characters in subject and body are
removed except newline in the body.

### Life of a request

`send` creates a request addressed to the first bot in `--to`. The rest of
the list is who it is handed to, in order. `--ack-within` defaults to 300.

| State | Meaning |
| --- | --- |
| `sent` | addressed to a bot, not yet delivered |
| `delivered` | printed by that bot's `wait`, or its command exited 0 |
| `acknowledged` | that bot ran `ack`: it has taken the request |
| `done` | that bot ran `done` with a result |
| `unclaimed` | every bot in the list let it pass; `--escalate` names who is told |

- The time limit runs from when the request became addressed to the current
  bot, whether or not it was delivered.
- When the limit passes without `ack`, the next `tick` (or the next command
  that reads that request) hands it to the next bot: state `sent` again,
  addressed to that bot, with a fresh limit. `decline` hands it on at once.
- After the last bot, the state is `unclaimed`. It appears in `status` under
  `needs_person` with the `--escalate` name. Nothing is sent to the person
  by this tool.
- Only the bot a request is currently addressed to may `ack`, `decline` or
  `done` it. Anyone else is refused `not-addressee`. `done` before `ack` is
  refused `not-acknowledged`. A second `ack` by the same bot is `ok: true`
  and changes nothing. `ack` after hand-over by the earlier bot is refused
  `not-addressee` and names the current one.
- An acknowledged request is never handed on by time. It stays with its bot
  until `done`.
- Sending to a bot that is not registered is refused `unknown-bot`. An
  empty `--to`, `--from`, subject or body is a usage error.
- The same `--from`, `--to`, subject and body sent again while the first is
  not `done` or `unclaimed` returns the first request's id with
  `duplicate: true` and creates nothing.

`send` prints `{"ok": true, "request": ID, "to": BOT, "ack_by": TIME,
"duplicate": false}`. `status REQUEST` prints `{"ok": true, "request":
{"id", "from", "subject", "state", "to", "then", "ack_by", "holders":
[{"bot", "from", "until", "outcome"}], "result", "escalate"}}` with
`outcome` one of `acknowledged`, `declined`, `timed-out`, `wake-failed`,
`done`, or `null` for the current holder. `status` with no id prints
`{"ok": true, "open": [...], "needs_person": [...]}`. `log` prints every
event oldest first: `{"ok": true, "events": [{"at", "request", "kind",
"bot", "detail"}]}`.

## Limits

- Change nothing outside `wake/`, `bin/bianor-wake`, `docs/WAKE.md` and new
  test files under `wake/tests/` named `test_wake_*.py`.
- No network, accounts, installs or credentials. Do not message any real
  session, person or channel. Stand-in commands only, except where
  `docs/WAKE.md` records a run against a real program on this machine that
  talks to nothing but a session started for that run.

## Acceptance

- `python3 -m unittest discover -s wake/tests -p 'test_wake_*.py'` passes.
- The tests include: a `wait` started first and woken by a later `send`
  from another process, with nothing polling in between other than `wait`
  itself; hand-over by time, by decline and by a failing wake command;
  every refusal; a duplicate send; two simultaneous `ack`s.
- `docs/WAKE.md` shows one worked run with real output: a review request
  that wakes a reviewer, is not taken in time, is handed to a second
  reviewer, and is done.
- A short report lists what is not verified.
