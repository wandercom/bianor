# Task: a woken session can always run the reply commands

`docs/WAKE.md`, "Real sessions", records a fault found with real Codex
sessions: the request a bot receives ends with the commands to acknowledge,
decline or finish it, written as the bare name `bianor-wake`. In both real
Codex sessions that command was not found, and the session went looking
for a copy and guessed its `--root`. A woken bot must be able to reply by
running exactly the line it was given.

## Required behaviour

1. **The reply lines are complete.** In the text `wait` prints and a wake
   command receives on stdin, the last line names the three reply commands
   with the absolute path of the `bianor-wake` executable that rendered the
   request and an explicit `--root` with the absolute path of the root in
   use, each shell-quoted so the line can be pasted as it is even when a
   path has spaces. Nothing else in the rendered block changes: the first
   line, the header lines and the body are byte for byte as before.
2. **The same in the environment.** A wake command also gets
   `BIANOR_WAKE_BIN` (that absolute path) and `BIANOR_WAKE_ROOT` (the
   absolute root) in its environment, beside `BIANOR_WAKE_REQUEST`.
3. **A relative root or a root given through the environment** is made
   absolute once, when the command starts, and that absolute path is what
   is rendered.
4. `bianor-wake where` prints `{"ok": true, "bin": PATH, "root": PATH}`:
   what would be rendered. It is a usage error without a root.
5. `docs/WAKE.md`: the block format section shows the new last line, and
   the Codex note says the fault is closed, with one real Codex session
   proof run again as in the earlier task (scratch folder, tmux session
   started for it, closed afterwards) in which the session acknowledges
   and finishes by running the rendered lines unchanged. If Codex stops on
   a question, do not work around it: the run's operator answers folder
   trust for the scratch folder; record exactly who answered.

## Limits

- Change only `wake/`, `bin/bianor-wake` and `docs/WAKE.md`. New tests in
  new files `wake/tests/test_wake_replypath_*.py`; existing tests keep
  passing, except those that assert the old last line, which are changed
  to the new one and listed in the report.
- Standard library only. Message no person, channel or session other than
  the scratch session this task starts. Change no harness setting and read
  no harness settings file.

## Acceptance

- `python3 -m unittest discover -s wake/tests -p 'test_wake_*.py'` passes.
- The tests run the rendered acknowledge line, unchanged, through `sh -c`
  from another working directory with an empty `PATH` apart from the
  system folders, for a root whose path contains a space.
- A short report lists what is not verified.
