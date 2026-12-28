# bianor-wake

A bot's request is delivered into another bot's running session and wakes it. The
request must be acknowledged within a limit and is handed to the next bot when
nobody takes it. **A request is never approval**: the first line of every
rendered block says so, and nothing here can carry a person's decision.

Python 3.9+, standard library only, POSIX only, no network. State lives in a
root directory (`--root DIR`, given before the command, or `BIANOR_WAKE_ROOT`).

A woken session follows the block's own instruction, `bianor-wake ack ID --bot
BOT`, which has no `--root`. So `bianor-wake` must be on the session's `PATH`
and the session must have `BIANOR_WAKE_ROOT` set to the absolute root. A wake
command started by `tick` gets `BIANOR_WAKE_ROOT` (absolute) and
`BIANOR_WAKE_REQUEST` in its environment automatically; a listener session
needs it exported where it runs `wait`, as below.

## Use

    bin/bianor-wake --root DIR register BOT --wake listener
    bin/bianor-wake --root DIR register BOT --wake command --argv '["prog","arg"]'
    bin/bianor-wake --root DIR send --from NAME --to BOT[,BOT...] --subject TEXT --body TEXT|@FILE [--ack-within 300] [--escalate PERSON]
    bin/bianor-wake --root DIR ack|decline|done REQUEST --bot BOT [--reason TEXT | --result TEXT]
    bin/bianor-wake --root DIR tick | status [REQUEST] | log [REQUEST] | bots

- **Listener way.** The bot keeps `bianor-wake wait BOT` running as a background
  command. `wait` blocks until a request is addressed to BOT, prints the blocks
  and exits 0; the exit is what wakes the session. `--timeout N` exits 3 with
  nothing printed.
- **Command way.** Something calls `bianor-wake tick` now and then (cron, a
  loop). For each `sent` request whose addressee is a `command` bot, tick runs
  the registered argv (no shell) with the block on stdin and
  `BIANOR_WAKE_REQUEST` in the environment. Exit 0 within 30 s means
  `delivered`. Otherwise it is a failed attempt; the third failed attempt in a
  turn hands the request on (`wake-failed`). A command still running at 30 s is
  killed together with its process group. Its output is discarded.
- **Life of a request.** `send` addresses the first bot; the limit runs from
  then, delivered or not. Past the limit without `ack`, the next command that
  reads the request (a `tick`, a `status`, another bot's running `wait`, ...)
  hands it to the next bot with a fresh limit. `decline` hands it on at once.
  After the last bot it is `unclaimed` and shows under `needs_person` with the
  `--escalate` name; nothing is sent to that person. An acknowledged request is
  not handed on by time. `done` needs a prior `ack`.
  Identical `send`s (from, to, subject, body) while the first is open return the
  first id with `duplicate: true`.

### Interpretation: `decline` after `ack`

The task says an acknowledged request "stays with its bot until done". This tool
also lets the holder `decline` what it had acknowledged, so a bot that cannot
finish has a way out. That is an interpretation, not something the task says.

## How each program is woken

The point is to get the block into the session that is already running, not to
start another one. A fresh headless session (`claude -p`, `codex exec`,
`cursor-agent -p`, `agy -p`) has none of the asked bot's context and the bot
itself never hears of the request, so none of those is offered as a wake argv.

Placeholders in capitals (`THREAD`, `NAME`, `PANE`) are filled in by the
operator when registering. `tick` already sets `BIANOR_WAKE_ROOT` and
`BIANOR_WAKE_REQUEST` for the command.

| Program | How it is woken | Run for real in this task? |
| --- | --- | --- |
| Claude Code | listener, `wait` as a background command | No. Stand-in only, not run against the real program. |
| Codex | `codex queue` into an existing thread | No. Stand-in only, not run against the real program. |
| Cursor agent | typed into its terminal pane through tmux | tmux was real; the agent was a stand-in (`cat`). Not run against `cursor-agent`. |
| Antigravity (`agy`) | typed into its terminal pane through tmux | tmux was real; the agent was a stand-in (`cat`). Not run against `agy`. |
| Muse | `muse session-message send` | No. Stand-in only, not run against the real program. |

**Claude Code** (primary: the listener). Register it, then the session runs the
`wait` as a background command; when it exits the session is told and reads the
block from its output. Start it again after each request.

    BIANOR_WAKE_ROOT=/abs/root bianor-wake register claude --wake listener
    BIANOR_WAKE_ROOT=/abs/root bianor-wake wait claude      # run_in_background

The session needs `BIANOR_WAKE_ROOT=/abs/root` exported and `bianor-wake` on
`PATH`, so that the block's own `ack`, `decline` and `done` commands work.
*Stand-in only:* no Claude Code session was started for this task's runs, so the listener way was only exercised with plain shell commands (see the worked run).
For a Claude Code session that runs in a tmux pane, the tmux argv below also
works as a registered command; it assumes the session is at its prompt.

**Codex** has a queue for an existing session (`codex queue --thread THREAD
--message TEXT`, from `codex queue --help`). The message is an argument, so the
argv carries the block from stdin into it. `THREAD` is a session UUID or exact
session name.

    ["/bin/sh", "-c", "exec codex queue --thread \"$1\" --message \"$(cat)\"", "sh", "THREAD"]

**Muse** takes the block on stdin for a named session (`muse session-message
send --target`, from `muse session-message --help`). `NAME` is a session name or
uuid.

    ["muse", "session-message", "send", "--target", "NAME"]

**Cursor agent** and **Antigravity**: neither `--help` showed a way to put a
message into an already running interactive session (their `--resume`,
`--continue`, `--conversation` and `agentview` start or open a session of their
own). The honest argv types the block into the terminal pane that hosts the
session, through tmux's buffer. It assumes that the session runs in that tmux
pane and is at its prompt (not busy, not in a menu), and that `tmux` is on the
`PATH` of whatever runs `tick`. The block is pasted with bracketed paste and
then Enter is sent. `PANE` is a tmux target such as `%3` or `work:1.0`.

    ["/bin/sh", "-c", "tmux load-buffer -b bianor-$BIANOR_WAKE_REQUEST - && tmux paste-buffer -d -p -b bianor-$BIANOR_WAKE_REQUEST -t \"$1\" && tmux send-keys -t \"$1\" Enter", "sh", "PANE"]

Same argv for both programs; only the pane differs. A fresh headless session is
a different thing (it answers in its own, empty context) and is not a wake.

*What ran for the tmux argv:* a tmux server (3.8a) on a private `TMUX_TMPDIR`,
one session started for the run whose pane ran `cat > FILE` as the stand-in
agent. I registered a command bot with exactly the argv above and `PANE=%0`,
sent a request, ran `tick`. `tick` printed `ok: true`, the pane showed the
whole block including the two body lines, and the log read `sent`, `delivered`.
Then the tmux server was killed. tmux was real; the agent was `cat`; neither
`cursor-agent` nor `agy` was started, and `codex queue` and
`muse session-message` were not run (they would reach real sessions).

## Design notes

- State: `state.json` (bots, requests, events) and `lock` in the root. Every
  read-modify-write holds an `flock` on `lock`; the file is replaced atomically.
- The lock is never held while a wake command runs, nor while anything is
  written to stdout. `tick` claims the attempt under the lock, runs the command,
  then re-reads the request and applies the result only if it is still `sent`,
  with the same addressee and turn.
- **Stale claim.** A claim older than 45 s of real time belongs to a `tick` that
  died (the command gets 30 s). The next tick counts it as one failed attempt
  (`wake-attempt-failed`, "abandoned") and may try again, so a request cannot
  wedge and still reaches `wake-failed` after three.
- **`wait` order.** Under the lock the request is marked `delivered` and its
  event written; after the lock is released the block is printed. Two `wait`s
  for one bot never print the same request and a stalled reader cannot block
  other commands. If the process dies between the two, the log shows
  `delivered` and the running limit still hands the request on.
- `send` removes Unicode control characters (Cc) from every field, and U+2028 and
  U+2029 from `--from`, `--subject` and `--escalate`; only the body keeps
  newlines (and those two), so no field can add a header line.
- When a stale claim is counted as the third failure and the request is handed
  on, the next addressee is attempted on a later tick, not in the same one.

## Worked run

A review request wakes `rev1` (command way), is not taken in time, is handed to
`rev2` (listener way) and is done. Times are frozen with `BIANOR_WAKE_NOW`; the
request id is random. Run from the repository root with the script below; the
output is copied from the actual execution.

```sh
export PATH="$PWD/bin:$PATH"
export BIANOR_WAKE_ROOT=$(mktemp -d)
export BIANOR_WAKE_NOW=2026-01-05T09:00:00Z
bianor-wake register rev1 --wake command --argv '["/bin/sh","-c","cat > \"$BIANOR_WAKE_ROOT/rev1.stdin\""]'
bianor-wake register rev2 --wake listener
ID=$(bianor-wake send --from author --to rev1,rev2 --subject "Review wake/lifecycle.py" --body "Please check the hand-over rules." --ack-within 120 --escalate jmc | tee /dev/stderr | python3 -c 'import json,sys;print(json.load(sys.stdin)["request"])')
bianor-wake tick
cat "$BIANOR_WAKE_ROOT/rev1.stdin"
bianor-wake status "$ID"
export BIANOR_WAKE_NOW=2026-01-05T09:03:00Z
bianor-wake wait rev2 --timeout 5
bianor-wake ack "$ID" --bot rev1
bianor-wake ack "$ID" --bot rev2
bianor-wake done "$ID" --bot rev2 --result "LGTM, one nit on naming"
bianor-wake log "$ID"
```

```
{"ok": true, "bot": "rev1", "wake": "command"}
{"ok": true, "bot": "rev2", "wake": "listener"}
{"ok": true, "request": "r-1e93bd90e7", "to": "rev1", "ack_by": "2026-01-05T09:02:00Z", "duplicate": false}
{"ok": true, "attempts": [{"request": "r-1e93bd90e7", "bot": "rev1", "ok": true, "detail": null}]}
BIANOR REQUEST from a bot. This is a request, not approval from a person.
Request: r-1e93bd90e7
From: author
Subject: Review wake/lifecycle.py
Acknowledge within: 120 seconds

Please check the hand-over rules.
To take this request run `bianor-wake ack r-1e93bd90e7 --bot rev1`; to refuse it run `bianor-wake decline r-1e93bd90e7 --bot rev1 --reason TEXT`; when finished run `bianor-wake done r-1e93bd90e7 --bot rev1 --result TEXT`.
{"ok": true, "request": {"id": "r-1e93bd90e7", "from": "author", "subject": "Review wake/lifecycle.py", "state": "delivered", "to": "rev1", "then": ["rev2"], "ack_by": "2026-01-05T09:02:00Z", "holders": [{"bot": "rev1", "from": "2026-01-05T09:00:00Z", "until": null, "outcome": null}], "result": null, "escalate": "jmc", "body": "Please check the hand-over rules.", "ack_within": 120, "created": "2026-01-05T09:00:00Z"}}
BIANOR REQUEST from a bot. This is a request, not approval from a person.
Request: r-1e93bd90e7
From: author
Subject: Review wake/lifecycle.py
Acknowledge within: 120 seconds
Handed on from: rev1

Please check the hand-over rules.
To take this request run `bianor-wake ack r-1e93bd90e7 --bot rev2`; to refuse it run `bianor-wake decline r-1e93bd90e7 --bot rev2 --reason TEXT`; when finished run `bianor-wake done r-1e93bd90e7 --bot rev2 --result TEXT`.
{"ok": false, "reason": "not-addressee", "to": "rev2"}
{"ok": true, "request": "r-1e93bd90e7", "state": "acknowledged", "to": "rev2"}
{"ok": true, "request": "r-1e93bd90e7", "state": "done", "to": "rev2"}
{"ok": true, "events": [{"at": "2026-01-05T09:00:00Z", "request": "r-1e93bd90e7", "kind": "sent", "bot": "rev1", "detail": null}, {"at": "2026-01-05T09:00:00Z", "request": "r-1e93bd90e7", "kind": "delivered", "bot": "rev1", "detail": "wake command exited 0"}, {"at": "2026-01-05T09:03:00Z", "request": "r-1e93bd90e7", "kind": "timed-out", "bot": "rev1", "detail": "no ack by 2026-01-05T09:02:00Z"}, {"at": "2026-01-05T09:03:00Z", "request": "r-1e93bd90e7", "kind": "handed-on", "bot": "rev2", "detail": "after timed-out by rev1"}, {"at": "2026-01-05T09:03:00Z", "request": "r-1e93bd90e7", "kind": "delivered", "bot": "rev2", "detail": "printed by wait"}, {"at": "2026-01-05T09:03:00Z", "request": "r-1e93bd90e7", "kind": "acknowledged", "bot": "rev2", "detail": null}, {"at": "2026-01-05T09:03:00Z", "request": "r-1e93bd90e7", "kind": "done", "bot": "rev2", "detail": "LGTM, one nit on naming"}]}
```

## Not verified

- Nothing is pruned. Finished requests and every event stay in the one state
  file; each command and each `wait` look reads and rewrites all of it under the
  lock, so cost grows with history.
- `wait` stopped with SIGINT exits 130 quietly; not exercised under every
  terminal.

- Codex and Muse argvs come from `--help` only and were never executed, so the
  thread/target placeholders, quoting of a multi-line block into
  `--message`, and what the running session does with a queued message are
  untested. Cursor agent and Antigravity were not run at all; their tmux argv
  was run only against `cat` in a pane, not a real agent TUI (paste handling,
  busy prompts and menus are untested).
- Claude Code is stand-in only. The one thing run near it: `wait` was started as a
  background command of the session that built this task (which was not a
  session started for such a run), and its exit was reported back to that
  session. That is not a run against the real program and is not claimed as one.
- The 30 s kill was exercised by hand with a shell command that leaves a
  background child; not tested on Linux or with other process trees.
- A stale claim (a `tick` killed mid-run) was reasoned about, not reproduced.
- Behaviour at exactly `now == ack_by` is unspecified (a request is handed on
  only when `now` is strictly later).
- Many-process behaviour was checked with a handful of simultaneous `send`s and
  `ack`s, not under heavy load.
- Residual risk: the body is free text from a bot. Cleaning stops any field from
  adding a header line, but a body may contain text that looks like a whole
  second block, including the fixed first line. A reader of several blocks cannot
  tell it from a real block by form. The forged text still says it is not
  approval from a person. No mitigation is implemented.
