# Task: wake real sessions

`docs/WAKE.md` shows `bianor-wake` waking stand-in processes. This task
makes it wake real agent sessions on this machine and proves it with one
real review request per harness that can be run here.

## Build

1. **`bianor-wake serve [--every SECONDS]`**: runs `tick` every SECONDS
   (default 10) until stopped, printing one JSON line per tick that changed
   anything. This is what applies time limits and runs wake commands with
   nobody polling.
2. **Two wake adapters**, small executables under `wake/adapters/`, each
   usable as the `--argv` of `register BOT --wake command`. Each reads the
   rendered request on stdin, exits 0 only when it handed the text over,
   and never waits for the session to answer.
   - `tmux-type --socket NAME|PATH --target PANE`: types the request into a
     tmux pane as one bracketed paste and presses Enter. Refuses (exit 1)
     when the pane does not exist. This is the way for any session that
     takes typed input: Codex, Cursor agent, Antigravity, Muse.
   - `codex-queue --thread ID`: hands the request to a running Codex
     session with Codex's own `codex queue`, when the installed Codex has
     it; exits 1 saying so when it does not.
3. **`docs/WAKE.md`**, a new section "Real sessions": for each of Claude
   Code, Codex, Cursor agent, Antigravity and Muse, the exact `register`
   line, and whether it was run against the real program here.

## The proof (real, on this machine)

For Claude Code and for Codex, each in a new scratch folder and a tmux
session started for this purpose and closed afterwards:

- start a real session of that harness whose only instruction is: you are
  a reviewer; when a Bianor request reaches you, acknowledge it with the
  command it names, read the one file it points to, and finish it with a
  one-line result. Claude Code keeps `bianor-wake wait BOT` running as its
  background listener; Codex is registered with `tmux-type`;
- with `serve` running and nothing else polling, send one review request
  from another process, naming a small text file in the scratch folder;
- record in `docs/WAKE.md` the real `log` of that request showing sent,
  delivered, acknowledged by the session itself, and done with its result,
  with the times.

Then one hand-over: a request sent first to a registered bot whose pane
does not exist, which must pass to the real session and be done by it.

If a harness cannot be started here (not signed in, or it stops on a
question only its owner can answer), do not work around it: record the
harness, the exact question or refusal, and mark it not run. Cursor agent,
Antigravity and Muse are expected to be in that state; try each once.

## Limits

- Change only `wake/`, `bin/bianor-wake` and `docs/WAKE.md`; new tests in
  `wake/tests/test_wake_*.py` use stand-ins only (a tmux server started by
  the test for `tmux-type`).
- Message no person, channel or session other than the scratch sessions
  this task starts. No network use beyond what those harnesses do
  themselves. Change no harness setting and read no file named
  `settings.json`.
- A bot's message is a request, never approval: nothing here changes that.

## Acceptance

- `python3 -m unittest discover -s wake/tests -p 'test_wake_*.py'` passes.
- `docs/WAKE.md` has the real logs above, or the exact reason each is
  missing.
- A short report lists what is not verified.
