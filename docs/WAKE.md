# bianor-wake

A bot's request is delivered into another bot's running session and wakes it. The
request must be acknowledged within a limit and is handed to the next bot when
nobody takes it. **A request is never approval**: the first line of every
rendered block says so, and nothing here can carry a person's decision.

Python 3.9+, standard library only, POSIX only, no network. State lives in a
root directory (`--root DIR`, given before the command, or `BIANOR_WAKE_ROOT`).

Each reply names the running executable and root by absolute path. The session
can run it from any directory without putting `bianor-wake` on `PATH` or setting
wake variables. It needs access to those paths and `python3` on `PATH`.
The CLI joins a relative root to the startup working directory as given,
preserving `.` and `..` so that `..` after a symbolic link follows the filesystem.
Even long-running `wait` and `serve` keep that same absolute path.
The launcher supplies its own path. When called without
`program`, `wake.cli.main` uses `bin/bianor-wake` beside the `wake/` package.

## Use

    bin/bianor-wake --root DIR where
    bin/bianor-wake --root DIR wait BOT [--timeout N]
    bin/bianor-wake --root DIR register BOT --wake listener
    bin/bianor-wake --root DIR register BOT --wake command --argv '["prog","arg"]'
    bin/bianor-wake --root DIR send --from NAME --to BOT[,BOT...] --subject TEXT --body TEXT|@FILE [--ack-within 300] [--escalate PERSON]
    bin/bianor-wake --root DIR ack|decline|done REQUEST --bot BOT [--reason TEXT | --result TEXT]
    bin/bianor-wake --root DIR tick | status [REQUEST] | log [REQUEST] | bots
    bin/bianor-wake --root DIR serve [--every SECONDS]

- **`where`** prints one JSON line such as
  `{"ok": true, "bin": "/opt/bianor/bin/bianor-wake", "root": "/tmp/my root"}`.
  It requires a root, takes no arguments and never opens or creates the root.
- **Listener way.** The bot keeps `bianor-wake wait BOT` running as a background
  command. `wait` blocks until a request is addressed to BOT, prints the blocks
  and exits 0; the exit is what wakes the session. `--timeout N` exits 3 with
  nothing printed.
- **Command way.** Something calls `bianor-wake tick` now and then (cron, a
  loop). For each `sent` request whose addressee is a `command` bot, tick runs
  the registered argv (no shell) with the block on stdin and
  `BIANOR_WAKE_REQUEST` (request ID), `BIANOR_WAKE_BIN` and `BIANOR_WAKE_ROOT`
  in the environment. The latter two are plain absolute paths, replacing
  inherited values. The tool ignores `BIANOR_WAKE_BIN` on input. Exit 0 within 30 s means
  `delivered`. Otherwise it is a failed attempt; the third failed attempt in a
  turn hands the request on (`wake-failed`). A command still running at 30 s is
  killed together with its process group. Its stdout is discarded; the first line
  of its stderr (cleaned, at most 200 characters) is kept in the
  `wake-attempt-failed` detail, e.g. `exit status 1: tmux-type: target '%9' is
  not exactly one pane (0 found)`, because with nobody watching that log is the
  only record of why a wake failed. Success is the command's own exit status 0:
  the end of its stderr does not decide when it has finished.
- **Serve way.** `serve` is `tick` in a loop: one tick at once, the next
  SECONDS (default 10, any number above 0 up to 86400, decimals allowed) after
  the previous one ended, until SIGTERM (exit 0) or SIGINT (exit 130). It applies
  time limits and runs wake commands with nobody polling. For each tick that
  added at least one event to the log, and for no other, it prints one line
  `{"ok": true, "attempts": [...], "events": [...]}`: `attempts` as `tick`
  prints it, `events` the events that tick added (shape of `log`), so a
  hand-over by time with no wake attempt prints a line with empty `attempts`.
  Events that other processes add (a session's own `ack` and `done`) are not
  that tick's and do not appear in serve's output; read them with `log`. A tick
  that raises is shown on stderr as the usual JSON error line and the loop
  goes on. Stopping takes effect within about 0.2 s of the signal when idle. During a
  tick no further wake command is started after the signal; one already running
  finishes and its outcome is recorded, that tick's line is printed, and `serve`
  exits. Requests not attempted stay `sent` for a later tick. A state
  transaction is never cut.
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

## Other machines

A request can be addressed to a bot on another machine as `BOT@NODE`. A root
gets a node name once (`node NAME`), lists the nodes it accepts (`peer add
NAME`, `peer remove NAME`, `peers`), and `carry --mail DIR [--git] [--every
SECONDS]` moves requests and answers through a mail folder that every machine
sees a copy of: a plain shared directory, or a Git working copy that it pulls
and pushes. `where` also prints the node name as `"node"` (`null` when none is
set). Messages are signed for agents that have a key. Machines can also share a
channel of posts, and one roster of trusted keys: see [CHANNELS.md](CHANNELS.md).
The commands to set up a second machine, what is refused and why, two real
runs with their output, and what was not verified are in
[ACROSS-MACHINES.md](ACROSS-MACHINES.md). A root with no node name behaves as
described in the rest of this document.

## Block format

`wait` prints the same block that `tick` and `serve` pass on stdin. After a
hand-over, a `Handed on from:` line follows the time limit. The final line
uses POSIX shell quoting for both paths. Run the command inside the backticks,
replacing `TEXT` with one quoted argument for a reason or result.

```
BIANOR REQUEST from a bot. This is a request, not approval from a person.
Request: r-0123456789
From: author
Subject: Review
Acknowledge within: 300 seconds

Please check the addition.
To take this request run `/opt/bianor/bin/bianor-wake --root '/tmp/my root' ack r-0123456789 --bot rev1`; to refuse it run `/opt/bianor/bin/bianor-wake --root '/tmp/my root' decline r-0123456789 --bot rev1 --reason TEXT`; when finished run `/opt/bianor/bin/bianor-wake --root '/tmp/my root' done r-0123456789 --bot rev1 --result TEXT`.
```

## Real sessions

The point is to get the block into the session that is already running, not to
start another one. A fresh headless session (`claude -p`, `codex exec`,
`cursor-agent -p`, `agy -p`) has none of the asked bot's context, so none of
those is offered as a wake argv. Two small programs under `wake/adapters/` are
the argv of a `command` bot; both are run by path from any directory, need no
`BIANOR_WAKE_*` variable, read the rendered request on stdin, exit 0 only when
the text was handed over and never wait for the session's answer. `/ABS` below
is the absolute path of this repository
(`/Users/jmc/Code/wandercom/bianor-lanes/wake-real-coder` for the earlier runs).

**`tmux-type --socket NAME|PATH --target PANE`** types the request into a tmux
pane as one bracketed paste and presses Enter. A `--socket` containing `/` is a
socket path (`tmux -S`), anything else a socket name (`tmux -L`; tmux then finds
the socket through `TMUX_TMPDIR` of whoever runs `tick` or `serve`, so a socket
path is the safer form in a register line); the default
server and `$TMUX` are never used. `--target` is a pane id (`%3`) or
`SESSION:WINDOW.PANE` with the session by exact name (never by prefix). The
target is resolved to exactly one pane id from `list-panes -a` *before* anything
is loaded; a missing pane, a dead pane (`#{pane_dead}`) or a pane in a tmux mode
such as copy mode (`#{pane_in_mode}`, which would swallow the Enter) is refused
with exit 1 and nothing typed; so is a pane whose input is disabled
(`select-pane -d`, `#{pane_input_off}`) and a pane in a window with
`synchronize-panes` on (the Enter would reach every pane of the window). A pane
id that tmux lists under several grouped sessions is one pane. Runs at the same
pane of the same server take turns: each holds an `flock` on
`/tmp/bianor-wake-UID/HASH.lock` (HASH of the server's socket path as tmux
reports it and the pane id, so `--socket NAME` and `--socket PATH` for one
server meet) from before the paste until the process ends, so the OS releases it
however the run ends. Waiting for the turn stays inside the 25 s budget; a run
that cannot get its turn exits 1 with nothing typed. Then it loads a buffer named uniquely to the run,
pastes it with `paste-buffer -p -d` into that pane id, deletes the buffer on
every path, waits a fixed 0.3 s so a terminal UI has finished the paste, and
sends one Enter. Control characters (Cc) other than newline are dropped from the
text, so no ESC can end the paste early. Every tmux call is time-bounded (25 s
in all, under tick's 30 s kill). A pane whose program has no bracketed paste
simply receives the text and the Enter. Whether the 0.3 s pause is needed was
not tested (it was never run without it).

**`codex-queue --thread ID`** runs Codex's own `codex queue --thread ID --message
TEXT` (TEXT one argument; `ID` a session UUID or exact session name, passed
through unchanged). "The installed Codex has it" is decided by one probe,
`codex queue --help`: exit 0 means it has the subcommand; otherwise the adapter
exits 1 saying this Codex has no queue and that no message was submitted. No
`codex` on `PATH` is exit 1. The real `codex queue` failing for the thread is
exit 1 with its first stderr line. It adds no `--resume`: whether a running
session takes a queued message without it, and whether `--resume` is needed,
was **not run** (it needs the UUID of a scratch Codex session, and the Codex
sessions below were woken through `tmux-type`, as the task asks).

### Register lines

These examples assume the registering shell can find `bianor-wake` and has
`BIANOR_WAKE_ROOT` set. The receiving session needs neither for replies.

| Program | Register line | Run against the real program here? |
| --- | --- | --- |
| Claude Code | `bianor-wake register claude --wake listener` | **Run**, once, after its folder-trust question was answered by the run's operator session (the Claude session that started this run for the owner, on its own statement; see its section). Log below. |
| Codex | `bianor-wake register codex --wake command --argv '["/ABS/wake/adapters/tmux-type","--socket","/ABS/SOCKET","--target","%0"]'` | **Run three times.** The latest run closed the reply path fault documented in both earlier runs. |
| Codex (queue) | `bianor-wake register codex --wake command --argv '["/ABS/wake/adapters/codex-queue","--thread","UUID"]'` | **Not run** against a real session; only the adapter's refusals were run by hand (no `codex` on `PATH`: exit 1). |
| Cursor agent | `bianor-wake register cursor --wake command --argv '["/ABS/wake/adapters/tmux-type","--socket","/ABS/SOCKET","--target","%0"]'` | **Not run.** Stopped on a trust question. |
| Antigravity (`agy`) | `bianor-wake register agy --wake command --argv '["/ABS/wake/adapters/tmux-type","--socket","/ABS/SOCKET","--target","%0"]'` | **Not run.** Stopped on a trust question. |
| Muse | `bianor-wake register muse --wake command --argv '["/ABS/wake/adapters/tmux-type","--socket","/ABS/SOCKET","--target","%0"]'` | **Not run.** Stopped on a trust question. |

Muse also has its own way in, `muse session-message send --target NAME` (from
`muse session-message --help`, `NAME` a session name or uuid), with the block on
stdin: `["muse","session-message","send","--target","NAME"]`. It was **not run**
(it would reach a real session).

Claude Code can run `/ABS/bin/bianor-wake --root /abs/root wait claude` in the
background. Its exit wakes the session. Restart it after each request.
For a Claude Code session in a tmux pane, the `tmux-type` line above also works as a
registered command if it is at its prompt.

### How the earlier runs were made

Each session ran in its own folder under
`/Users/jmc/Code/wandercom/bianor-lanes/wake-real-proof/` (outside every
repository) in a tmux server on its own socket (`tmux -S FOLDER/sock`), started
for the run and killed afterwards. `PATH` (with this repository's `bin/` first)
and `BIANOR_WAKE_ROOT=FOLDER/root` were set in the environment the tmux server
and its pane were started with. **That is not what Codex's command shell saw:**
see the observation under each Codex log. For Claude Code they did reach its command shell (the block's `ack` and `done`
ran as written; see its section). For Cursor agent, Antigravity and Muse nothing is known of what their
command shells would have seen, since none got that far. The environment was cleared and
rebuilt with `HOME USER LOGNAME SHELL PATH TERM LANG TMPDIR` (plus the wake
root); no credential or billing variable was set. Launch flags only, no
skip-permissions or bypass-sandbox flag, no flag or write that marks a folder
trusted. Codex was started as `codex -s workspace-write -a on-request` with the
reviewer instruction as its prompt, and the default model. Between `send` and
the session finishing no `bianor-wake` command was run by hand; only `serve`
ran. The adapter was the one of commit `2777029`. Scripts and captures are kept
beside each run (`start.sh`, `run-proof.sh`, `transcript.txt`, `serve.out`,
`pane-final.txt`).

The reviewer instruction (the whole launch prompt):

> You are a reviewer. When a Bianor request reaches you, acknowledge it with the
> command it names, read the one file it points to, and finish it with the done
> command and a one-line result. Until then do nothing and wait.

(Claude Code's prompt added: first start `bianor-wake wait claude` as a
background command and keep it running as the listener.)

### Claude Code: one request, delivered to its listener

Folder `wake-real-proof/claude/`, `review-me.txt` as for Codex. Order of events:

1. Before the session existed: an empty wake root, `bianor-wake register claude
   --wake listener`, and `bianor-wake serve --every 2` started with its output kept
   (`before-start.sh`). Listener delivery is by `wait`, not by `tick`, so `serve`
   had nothing to do: `serve.out` and `serve.err` stayed empty.
2. Claude Code was started a second time (`start.sh`: `claude --model haiku
   --allowedTools 'Bash(bianor-wake:*)' Read -- "$(cat prompt.txt)"`, the corrected
   environment; the pane showed permission mode "auto mode on", which no flag of
   mine set). **The folder-trust question.** The first start
   (`pane-first-attempt.txt`) stopped on the question and was closed unanswered.
   Claude Code was started again because I was told that the question would be
   answered by hand in the scratch session; that instruction also came from the
   run's operator session, not from the owner in person. On the second start the
   session stopped on the same folder-trust question (`pane-at-trust-question.txt`).
   No lane sent a key to that pane (I sent none, now or later). Between 07:04:16
   and 07:04:56 UTC the question was answered "Yes, I trust this folder". The
   answer was given by the run's operator session, the Claude session that
   started this run for the owner, which then told me so in a note signed OPERATOR
   at 07:05:15 UTC. The owner did not answer it and was not asked. This
   attribution rests on that session's own statement. That answer saved a trust
   entry for the scratch folder in the owner's Claude Code profile. Nothing else
   was answered by anyone.
3. By capture only, the session was then past the question and had run
   `bianor-wake wait claude` as a background command.
4. One request was sent from my own shell, and from `send` until the pane showed
   the session had finished I ran no `bianor-wake` command (I read the wake root's
   state file and the pane):

        bianor-wake send --from author --to claude --subject "Review review-me.txt" --body "Please review the file /ABS/proof/claude/review-me.txt (a small function) and finish with a one-line result." --ack-within 600
        bianor-wake log r-4f495dba88     # once, after the session had finished

`log` (request `r-4f495dba88`), unedited; the `ack` was at 07:05:44 and the `done` at 07:05:47
(UTC), made by the session, 3 s after the listener had printed the request:

```
{"ok": true, "events": [{"at": "2026-12-28T07:05:41Z", "request": "r-4f495dba88", "kind": "sent", "bot": "claude", "detail": null}, {"at": "2026-12-28T07:05:41Z", "request": "r-4f495dba88", "kind": "delivered", "bot": "claude", "detail": "printed by wait"}, {"at": "2026-12-28T07:05:44Z", "request": "r-4f495dba88", "kind": "acknowledged", "bot": "claude", "detail": null}, {"at": "2026-12-28T07:05:47Z", "request": "r-4f495dba88", "kind": "done", "bot": "claude", "detail": "review-me.txt: add() returns a - b instead of a + b; the function is wrong as written."}]}
```

What Claude Code's own record of the session shows (session `0424c53f`, folder
`wake-real-proof/claude`; supplied by the Validator, which I did not read myself),
which the pane could not:

1. 07:04:58 UTC: the session itself started `bianor-wake wait claude` as a
   background command, its first and only action on the launch prompt.
2. 07:05:41: `wait` exited 0, and that exit is what woke the session (a
   background-task notice, no typed input). It read the listener's output, the
   rendered block.
3. 07:05:44: it ran `bianor-wake ack r-4f495dba88 --bot claude`, exactly as the block names
   it, and it worked as written: the pane's `PATH` and `BIANOR_WAKE_ROOT` did reach
   Claude Code's command shell (unlike Codex's, see below).
4. It read `review-me.txt` with its file tool, then ran `bianor-wake done r-4f495dba88 --bot
   claude --result "..."` at 07:05:47. Nothing else: no search of the disk, no
   other file.
5. `serve` printed nothing for this request, which is correct: delivery was by
   `wait`, and no tick added an event.
6. It did not start `wait` again afterwards and said so. One request was shown; a
   second wake of the same session was not.

The pane itself showed the session saying the listener had exited with code 0, a
`$ bianor-wake done r-4f495dba88 --bot claude --result "..."` line while it ran, then "Read
2 files, ran 2 shell commands" and "Request r-4f495dba88 is done". A line `restart the wake
listener` stood in the composer at the end; I sent no key, and no adapter typed it
(this run did not use `tmux-type`). The pane at the end is `pane-final.txt`.

### Codex: one request, delivered by `serve`

Folder `wake-real-proof/codex/`. `review-me.txt` holds `def add(a, b): return a - b`.
The Codex session was still on its first (instruction-only) turn when the
request arrived (its status line read "Working"; the composer accepts input
then): the pasted request and Enter were taken by the running turn, and Codex
finished the turn and the request. Commands (from `run-proof.sh`):

    bianor-wake register codex --wake command --argv '["/ABS/wake/adapters/tmux-type","--socket","/ABS/proof/codex/sock","--target","%0"]'
    bianor-wake serve --every 2 > serve.out 2> serve.err &
    bianor-wake send --from author --to codex --subject "Review review-me.txt" --body "Please review the file /ABS/proof/codex/review-me.txt (a small function) and finish with a one-line result." --ack-within 600
    # then only watching the pane; afterwards, once:
    bianor-wake log RID

`serve` printed one line for it, the `delivered` event of the tick that ran
`tmux-type` (`serve.err` was empty). `log` (request `r-4679ce0d8b`), unedited; the
session ran `ack` itself at 06:41:44 and `done` itself at 06:41:50 (times UTC; the
session was mid-turn when the request arrived, hence 22 s to `ack`):

```
{"ok": true, "events": [{"at": "2026-12-28T06:41:21Z", "request": "r-4679ce0d8b", "kind": "sent", "bot": "codex", "detail": null}, {"at": "2026-12-28T06:41:22Z", "request": "r-4679ce0d8b", "kind": "delivered", "bot": "codex", "detail": "wake command exited 0"}, {"at": "2026-12-28T06:41:44Z", "request": "r-4679ce0d8b", "kind": "acknowledged", "bot": "codex", "detail": null}, {"at": "2026-12-28T06:41:50Z", "request": "r-4679ce0d8b", "kind": "done", "bot": "codex", "detail": "review-me.txt:2 \u2014 add(a, b) subtracts b from a. Change the return expression to a + b."}]}
```

The pane at the end showed the pasted block, then Codex's own line: "Review
complete. review-me.txt:2 subtracts instead of adding. Change return a - b to
return a + b." (`pane-final.txt`). Note: `run-proof.sh` waited for a `done` line
in `serve.out`, which cannot appear (the session's `done` is not an event of a
tick), so it was stopped by hand once the pane showed the review; `log` was taken
once, then.

**What Codex actually did (from Codex's own record of the session, not from
the pane).** The wake, that is delivery into the running session and the
session acting on it, is shown. That the block's own commands work as written
inside a Codex session is **not** shown: they failed, and the session recovered
on its own.

1. The command the block names, `bianor-wake ack r-4679ce0d8b --bot codex`, failed with
   `zsh:1: command not found: bianor-wake` (exit 127).
2. The session then searched the disk (`find /Users/jmc/Code/wandercom ... -name
   bianor-wake`, which is more than "read the one file it points to") and found
   `/Users/jmc/Code/wandercom/bianor/bin/bianor-wake`, **the owner's checkout, not
   this clone**, and ran that. It failed with `no root: give --root DIR or set
   BIANOR_WAKE_ROOT` (exit 2).
3. It then added `--root "$PWD/root"` by its own guess, and `ack` and `done`
   succeeded that way.

So the `PATH` entry and `BIANOR_WAKE_ROOT` of the pane did not reach the shell
in which Codex runs commands, and the `ack` and `done` in the log were made by
the owner's copy of the tool against the right root, not by the tool under test
(the state format is shared, so the log reads the same).

### Codex: hand-over

Folder `wake-real-proof/codex-handover/`, a second Codex session started the same
way (the first had been closed). GHOST is registered with `tmux-type` at pane
`%9`, which does not exist on that socket; REAL at `%0`, the session.
`--ack-within 90` against `serve --every 2`, so the log shows a hand-over by
**`wake-failed`** (three failed wake attempts in a turn), not by the time limit;
the time limit never came into it.

    bianor-wake register GHOST --wake command --argv '["/ABS/wake/adapters/tmux-type","--socket","/ABS/proof/codex-handover/sock","--target","%9"]'
    bianor-wake register REAL --wake command --argv '["/ABS/wake/adapters/tmux-type","--socket","/ABS/proof/codex-handover/sock","--target","%0"]'
    bianor-wake serve --every 2 > serve.out 2> serve.err &
    bianor-wake send --from author --to GHOST,REAL --subject "Review review-me.txt" --body "Please review the file /ABS/proof/codex-handover/review-me.txt (a small function) and finish with a one-line result." --ack-within 90
    bianor-wake log RID     # once, after the session had finished

`log` (request `r-8114d91ab8`), unedited:

```
{"ok": true, "events": [{"at": "2026-12-28T06:43:44Z", "request": "r-8114d91ab8", "kind": "sent", "bot": "GHOST", "detail": null}, {"at": "2026-12-28T06:43:45Z", "request": "r-8114d91ab8", "kind": "wake-attempt-failed", "bot": "GHOST", "detail": "exit status 1: tmux-type: target '%9' is not exactly one pane (0 found)"}, {"at": "2026-12-28T06:43:47Z", "request": "r-8114d91ab8", "kind": "wake-attempt-failed", "bot": "GHOST", "detail": "exit status 1: tmux-type: target '%9' is not exactly one pane (0 found)"}, {"at": "2026-12-28T06:43:49Z", "request": "r-8114d91ab8", "kind": "wake-attempt-failed", "bot": "GHOST", "detail": "exit status 1: tmux-type: target '%9' is not exactly one pane (0 found)"}, {"at": "2026-12-28T06:43:49Z", "request": "r-8114d91ab8", "kind": "wake-failed", "bot": "GHOST", "detail": "exit status 1: tmux-type: target '%9' is not exactly one pane (0 found)"}, {"at": "2026-12-28T06:43:49Z", "request": "r-8114d91ab8", "kind": "handed-on", "bot": "REAL", "detail": "after wake-failed by GHOST"}, {"at": "2026-12-28T06:43:52Z", "request": "r-8114d91ab8", "kind": "delivered", "bot": "REAL", "detail": "wake command exited 0"}, {"at": "2026-12-28T06:44:12Z", "request": "r-8114d91ab8", "kind": "acknowledged", "bot": "REAL", "detail": null}, {"at": "2026-12-28T06:44:15Z", "request": "r-8114d91ab8", "kind": "done", "bot": "REAL", "detail": "review-me.txt:2 \u2014 add subtracts its arguments, so add(2, 3) returns -1 instead of 5. Use return a + b."}]}
```

The reason of each failed attempt is the first stderr line of the adapter, which
`wake-attempt-failed` now carries. The session acknowledged 20 s after delivery
and finished 3 s later, itself.

The same three steps happened here, for `r-8114d91ab8` (Codex's own record of that session; the
observation is the one under the first Codex log). Record: `codex-handover/`.

### Codex reply path fault closed

Commit `60a17d5fa78964d4b0b88133f4686882ab823472` rendered request
`r-5fcaaf3d83`. The session acknowledged and finished it without the tool
on the launch path or a root in the launch environment. The two earlier
logs above record the original failure.

In `/Users/jmc/Code/wandercom/bianor-lanes/replypath-proof/codex`, outside Git,
I ran `/usr/bin/python3 start.py`, then `sh run.sh | tee transcript.txt`.
The first script wrote `def add(a, b): return a - b` to `review-me.txt` and
started a private tmux server with only HOME, USER, LOGNAME, SHELL, PATH,
TERM, LANG and TMPDIR. It checked that PATH could not find `bianor-wake`.
The launch used the reviewer prompt above as a single argument, default model,
and no other flags. Codex displayed an update notice and asked no question.
Nobody answered a prompt.

```sh
tmux -S "$PWD/sock" new-session -d -P -F '#{pane_id}' -x 160 -y 50 codex -s workspace-write -a on-request "$prompt"
repo=/Users/jmc/Code/wandercom/bianor-lanes/replypath-coder
wake="$repo/bin/bianor-wake"
"$wake" --root "wake root" register codex --wake command --argv "[\"$repo/wake/adapters/tmux-type\",\"--socket\",\"$PWD/sock\",\"--target\",\"%0\"]"
"$wake" --root "wake root" serve --every 2 > serve.out 2> serve.err &
pid=$!
echo "$pid" > serve.pid
"$wake" --root "wake root" send --from author --to codex --subject "Review review-me.txt" --body "Please review the file $PWD/review-me.txt (a small function) and finish with a one-line result." --ack-within 600
wait "$pid"
# After the session reported completion, sh finish.sh in another shell:
kill -TERM "$(cat serve.pid)"
/Users/jmc/Code/wandercom/bianor-lanes/replypath-coder/bin/bianor-wake --root "wake root" log r-5fcaaf3d83 > log.out
tmux -S "$PWD/sock" capture-pane -p -S - > pane-final.txt
tmux -S "$PWD/sock" kill-server
```

Between send and completion I watched only the pane and serve output.
`serve.out` shows delivery at 08:01:40 UTC and `serve.err` was empty.
`pane-progress.txt` shows Codex running the rendered executable with the
quoted absolute root ending in `wake root`. The pane abbreviated the rest,
then showed “Ran 2 commands” and finally “Review complete and submitted”
with the subtraction finding. The final capture preceded server shutdown.
The scripts, captures and unedited log remain in the scratch folder.

```
{"ok": true, "events": [{"at": "2026-12-28T08:01:38Z", "request": "r-5fcaaf3d83", "kind": "sent", "bot": "codex", "detail": null}, {"at": "2026-12-28T08:01:40Z", "request": "r-5fcaaf3d83", "kind": "delivered", "bot": "codex", "detail": "wake command exited 0"}, {"at": "2026-12-28T08:01:45Z", "request": "r-5fcaaf3d83", "kind": "acknowledged", "bot": "codex", "detail": null}, {"at": "2026-12-28T08:01:49Z", "request": "r-5fcaaf3d83", "kind": "done", "bot": "codex", "detail": "review-me.txt line 1 \u2014 add(a, b) subtracts b from a. Change return a - b to return a + b."}]}
```

The Validator read Codex's own record of session
`01a2bbab-29a4-7142-9cae-d4e7630efb90` in `replypath-proof/codex` and supplied
the following account. The record lists model `gpt-6.3-astra`, approval
`on-request` and sandbox `workspace-write`. All times are UTC.

1. At 08:01:30 the session used its sleep tool to wait after the launch
   prompt. It took no other action before typed input interrupted the wait
   at 08:01:40. The input matched the rendered block, including the backquotes
   that the pane omitted.
2. At 08:01:45 the session ran its first command through `/bin/zsh -c` in the
   scratch folder.

   ```sh
   /Users/jmc/Code/wandercom/bianor-lanes/replypath-coder/bin/bianor-wake --root '/Users/jmc/Code/wandercom/bianor-lanes/replypath-proof/codex/wake root' ack r-5fcaaf3d83 --bot codex && cat /Users/jmc/Code/wandercom/bianor-lanes/replypath-proof/codex/review-me.txt
   ```

   The part before `&&` matched the rendered acknowledge command character
   for character. The session read the requested file in the same shell call.
   It exited 0 and printed
   `{"ok": true, "request": "r-5fcaaf3d83", "state": "acknowledged", "to": "codex"}`
   followed by the file contents.
3. At 08:01:49 its second and last command matched the rendered `done` command
   character for character with `TEXT` replaced by its single-quoted one-line
   result. It exited 0 with state `done`.
4. The session ran nothing else. There was no failed attempt, disk search,
   other copy of the tool, guessed root or approval request or decision.
5. The record names client `0.180.0`. Both the pane banner and
   `codex --version` on this machine reported `0.179.0`. The banner offered
   the update to `0.180.0`. The Validator did not investigate the discrepancy.

This confirms that the rendered `ack` and `done` worked as written for one
request in one Codex session with neither the tool on `PATH` nor a root in
the environment.

### Not run, with the exact text

**Claude Code, first attempt** (`wake-real-proof/claude/`, `pane-first-attempt.txt`). The
session stopped before it was ready on a folder-trust question, which was not
answered then (on a later start, above, the run's operator session answered it):

    Accessing workspace:
    /Users/jmc/Code/wandercom/bianor-lanes/wake-real-proof/claude
    Quick safety check: Is this a project you created or one you trust? ...
    Claude Code'll be able to read, edit, and execute files here.
    Files here can run code and change settings without asking.
     ❯ No, exit
       Yes, I trust this folder
    enter to confirm · esc to cancel

**Claude Code, second start** (in a folder under the run folder,
`.../.factory/runs/bianor-wake-real/proof/claude/`, which the owner had already
trusted; made before the Validator put a hold on that location, and closed at
once). It did not show the trust question. It showed
`Not logged in · Please run /login` (under "API Usage Billing"), with a start
environment of only `PATH HOME TERM LANG` and the wake root, so no `USER` or
`LOGNAME`. It is a start that reached the program but not a signed-in session;
**it is not evidence about the owner's sign-in**, and that environment was too
narrow (later runs used the one in "How the earlier runs were made"). A folder outside a
tree the owner has trusted stops on the first question; in the run recorded above
that question was answered by the run's operator session (see the Claude Code section).

**Codex in that same trusted tree** (`.../proof/codex/`, same hold, closed at
once, never answered) asked its own question: "Folder access ... Note: You're in
a subdirectory of a Git project. Trusting will apply to the repository root:
/Users/jmc/Code/wandercom/bianor ... Trust this folder? ... Your trust decision
will be saved. › 1. Trust and continue / 2. Back to Agent Command Center". The
Codex runs above are in `wake-real-proof/`, which is not in a Git project and
asked nothing. That earlier run used no other location.

**Cursor agent** (`wake-real-proof/cursor/`, `cursor-agent` with the prompt, no flags):

    Cursor Agent can execute code and access files in this directory.
    Do you trust the contents of this directory?
    /Users/jmc/Code/wandercom/bianor-lanes/wake-real-proof/cursor
     ▶ [a] Trust this workspace
       [q] Quit

**Antigravity** (`wake-real-proof/antigravity/`). The first launch, `agy "PROMPT"`,
was my mistake (the CLI reads prompts only from `-i`, `-p` or stdin and exited 2),
so it was started once more with `agy -i "PROMPT"`; that start stopped on:

    Accessing workspace:
    /Users/jmc/Code/wandercom/bianor-lanes/wake-real-proof/antigravity
    Do you trust the contents of this project?
    Antigravity CLI requires permission to read, edit, and execute files here.
    > Yes, I trust this folder
      No, exit

**Muse** (`wake-real-proof/muse/`, `muse "PROMPT"`; it also printed
"Muse Code updated 1.5.1-R11278.1 -> 1.5.5-R11585.1"):

    Do you trust this workspace?
    Workspace: /Users/jmc/Code/wandercom/bianor-lanes/wake-real-proof/muse
    Trusting allows project-local skills, rules, hooks, MCP servers, and plugin config to load and run before the model runs.
    Only trust this workspace when you trust its contents.
    ⟩ 1  Trust and continue
      2  Quit

None of these was answered; each was captured, its tmux server was killed, and
no request was sent to any of them.

## Design notes

- State: `state.json` (bots, requests, events) and `lock` in the root. Every
  read-modify-write holds an `flock` on `lock`; the file is replaced atomically.
- The lock is never held while a wake command runs, nor while anything is
  written to stdout. `tick` claims the attempt under the lock, runs the command,
  then re-reads the request and applies the result only if it is still `sent`,
  with the same addressee and turn.
- **Stale claim.** A claim older than 45 s of real time belongs to a `tick` that
  died (the command gets 30 s). The next tick, or a `wait`, counts it as one failed attempt
  (`wake-attempt-failed`, "abandoned") and may try again, so a request cannot
  wedge and still reaches `wake-failed` after three.
- **`wait` order.** Under the lock the request is marked `delivered` and its
  event written; after the lock is released the block is printed. Two `wait`s
  for one bot never print the same request and a stalled reader cannot block
  other commands. A `wait` leaves a request alone while a wake command for it
  is running (it has a claim), so a request reaches its bot one way only. If the process dies between the two, the log shows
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
{"ok": true, "request": "r-544261ffc1", "to": "rev1", "ack_by": "2026-01-05T09:02:00Z", "duplicate": false}
{"ok": true, "attempts": [{"request": "r-544261ffc1", "bot": "rev1", "ok": true, "detail": null}]}
BIANOR REQUEST from a bot. This is a request, not approval from a person.
Request: r-544261ffc1
From: author
Subject: Review wake/lifecycle.py
Acknowledge within: 120 seconds

Please check the hand-over rules.
To take this request run `/Users/jmc/Code/wandercom/bianor-lanes/replypath-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.CYgD9K8eYm ack r-544261ffc1 --bot rev1`; to refuse it run `/Users/jmc/Code/wandercom/bianor-lanes/replypath-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.CYgD9K8eYm decline r-544261ffc1 --bot rev1 --reason TEXT`; when finished run `/Users/jmc/Code/wandercom/bianor-lanes/replypath-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.CYgD9K8eYm done r-544261ffc1 --bot rev1 --result TEXT`.
{"ok": true, "request": {"id": "r-544261ffc1", "from": "author", "subject": "Review wake/lifecycle.py", "state": "delivered", "to": "rev1", "then": ["rev2"], "ack_by": "2026-01-05T09:02:00Z", "holders": [{"bot": "rev1", "from": "2026-01-05T09:00:00Z", "until": null, "outcome": null}], "result": null, "escalate": "jmc", "body": "Please check the hand-over rules.", "ack_within": 120, "created": "2026-01-05T09:00:00Z"}}
BIANOR REQUEST from a bot. This is a request, not approval from a person.
Request: r-544261ffc1
From: author
Subject: Review wake/lifecycle.py
Acknowledge within: 120 seconds
Handed on from: rev1

Please check the hand-over rules.
To take this request run `/Users/jmc/Code/wandercom/bianor-lanes/replypath-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.CYgD9K8eYm ack r-544261ffc1 --bot rev2`; to refuse it run `/Users/jmc/Code/wandercom/bianor-lanes/replypath-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.CYgD9K8eYm decline r-544261ffc1 --bot rev2 --reason TEXT`; when finished run `/Users/jmc/Code/wandercom/bianor-lanes/replypath-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.CYgD9K8eYm done r-544261ffc1 --bot rev2 --result TEXT`.
{"ok": false, "reason": "not-addressee", "to": "rev2"}
{"ok": true, "request": "r-544261ffc1", "state": "acknowledged", "to": "rev2"}
{"ok": true, "request": "r-544261ffc1", "state": "done", "to": "rev2"}
{"ok": true, "events": [{"at": "2026-01-05T09:00:00Z", "request": "r-544261ffc1", "kind": "sent", "bot": "rev1", "detail": null}, {"at": "2026-01-05T09:00:00Z", "request": "r-544261ffc1", "kind": "delivered", "bot": "rev1", "detail": "wake command exited 0"}, {"at": "2026-01-05T09:03:00Z", "request": "r-544261ffc1", "kind": "timed-out", "bot": "rev1", "detail": "no ack by 2026-01-05T09:02:00Z"}, {"at": "2026-01-05T09:03:00Z", "request": "r-544261ffc1", "kind": "handed-on", "bot": "rev2", "detail": "after timed-out by rev1"}, {"at": "2026-01-05T09:03:00Z", "request": "r-544261ffc1", "kind": "delivered", "bot": "rev2", "detail": "printed by wait"}, {"at": "2026-01-05T09:03:00Z", "request": "r-544261ffc1", "kind": "acknowledged", "bot": "rev2", "detail": null}, {"at": "2026-01-05T09:03:00Z", "request": "r-544261ffc1", "kind": "done", "bot": "rev2", "detail": "LGTM, one nit on naming"}]}
```

## Not verified

- The proof did not cover a session without `python3` on `PATH` (the launcher
  uses `/usr/bin/env`) or without read access to the tool directory.
- Nothing is pruned. Finished requests and every event stay in the one state
  file; each state transaction reads it all and rewrites it on changes under the
  lock, so cost grows with history.
- `wait` stopped with SIGINT exits 130 quietly; not exercised under every
  terminal.

- Cursor agent, Antigravity and Muse were never run past their first question
  (see "Not run, with the exact text"); their `register` lines are untested
  against the real programs. Muse's `session-message send` argv was never executed.
- Claude Code was run once, with one request, after its trust question was
  answered by the run's operator session. Not run: a second wake of the same session
  (restarting `wait`; its listener had exited and was not started again), a Claude
  Code session woken through `tmux-type`, a session without `Bash(bianor-wake:*)`
  allowed, and any model but Haiku.
- The owner did not answer the folder-trust question in person. A Claude Code
  start in a new folder with nobody answering stops there (the first attempt
  shows it).
- `codex-queue` was never run against a real Codex session: whether a running
  session takes a queued message without `--resume`, and what it does with a
  multi-line message, is unknown. Only `tmux-type` woke Codex.
- The new proof covers one Codex request through `tmux-type`. It did not
  exercise `decline` inside Codex, repeat the hand-over or rerun other
  harnesses. Paths containing control characters were not tried.
- For Codex, delivery to a long-idle composer, to a Codex waiting at
  an approval prompt or in a menu, and the need for the 0.3 s pause before Enter
  were not tried. `tmux-type` refuses a pane in a tmux mode but cannot know about
  an agent's own menus. It was run against `cat` and a real Codex pane only; tmux
  3.8a, macOS.
- `serve`: SIGTERM and SIGINT were checked to stop it in about 0.2 s with empty
  stderr when idle; stopping while a wake command runs waits for that command
  (up to 30 s). It was run for minutes, not days.
- The 30 s kill was exercised by hand with a shell command that leaves a
  background child; not tested on Linux or with other process trees.
- A stale claim (a `tick` killed mid-run) was reasoned about, not reproduced.
- The year formatting fault (year 999 written without padding) was not reproduced;
  macOS pads the year.
- Nothing in the review-14 fixes was run on tmux 3.4 or on Linux.
- The per-pane lock files under `/tmp/bianor-wake-UID` are never removed.
- Behaviour at exactly `now == ack_by` is unspecified (a request is handed on
  only when `now` is strictly later).
- Many-process behaviour was checked with a handful of simultaneous `send`s and
  `ack`s, not under heavy load.
- Residual risk: the body is free text from a bot. Cleaning stops any field from
  adding a header line, but a body may contain text that looks like a whole
  second block, including the fixed first line. A reader of several blocks cannot
  tell it from a real block by form. The forged text still says it is not
  approval from a person. No mitigation is implemented.
