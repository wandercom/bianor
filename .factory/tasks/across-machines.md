# Task: a request reaches a bot on another machine

`bianor-wake` works inside one root on one machine. The owner runs bots on three machines and wants them to hand each other work. This task lets a request addressed to a bot on another machine travel there, wake it, and bring the answer back, without any server and without opening anything to a network.

## How it travels

Machines share a **mail folder**: a directory that every machine sees a copy of. This task does not decide what keeps the copies the same; it supports two cases.

- A plain folder that both roots can read and write (two roots on one machine, a mounted share).
- A Git working copy: before a pass the tool pulls, after it the tool commits what it added and pushes. Git is the only program this mode runs, with no shell.

The mail folder holds **envelopes**: small JSON files that are written once and never changed or renamed afterwards, in a per-destination directory, named so that two machines never write the same name. Because files are only ever added, two machines adding at once never conflict.

## What to build

1. **A name for this machine.** A root gets a node name once (`bianor-wake node NAME`); `where` shows it. Names are lowercase letters, digits and `-`, 1 to 32 characters. Setting a different name later is refused.
2. **Peers.** A root keeps a list of the other node names it accepts (`peer add NAME`, `peer remove NAME`, `peers`). Nothing from or to a node outside the list is carried.
3. **Addressing.** `send --to` accepts `BOT@NODE` beside `BOT`. A plain `BOT` is on this machine, as today. A list may mix both, and hand-over walks it in order as it does now.
4. **Carrying.** `bianor-wake carry --mail DIR [--git] [--every SECONDS]` does one pass, or loops like `serve`:
   - writes an envelope for every request whose current addressee is on another machine and has not been written yet;
   - reads every envelope addressed to this node that it has not taken in yet. A request envelope becomes a local request for the named bot and is delivered by that bot's registered wake exactly as a local one is. An answer envelope (`ack`, `decline`, `done`) is applied to the original request on the machine that sent it.
   - When a local bot answers a request that came from another machine, the answer is written as an envelope for the sender on the next pass.
5. **The sender stays in charge of time.** The limit runs on the sending machine from the moment the request was addressed, carried or not. Past the limit with no `ack` applied there, the sender hands the request on or marks it `unclaimed`, as today. An answer that arrives after its addressee lost the request is recorded as late and changes nothing.
6. **The block says where it came from.** At the receiver the rendered block keeps its first line unchanged ("This is a request, not approval from a person.") and shows the sender as `NAME@NODE`. The reply commands in the block are the receiver's own executable and root.
7. **Nothing is trusted because it arrived.** An envelope is refused, logged with a named reason and left where it is when: its sender node is not a peer; it is not addressed to this node; it is larger than 256 KiB; it is not a regular file, or is reached through a symbolic link; it does not parse or lacks a field; its id does not match its file name; it names a bot this root does not have (this one is answered with a `decline` whose reason says so). A bad envelope never stops the pass and never raises.
8. **Twice is the same as once.** Taking in the same envelope again, or running `carry` again with nothing new, changes nothing and writes nothing.
9. **Git mode fails safe.** If the pull, commit or push fails, the pass reports it, leaves local state as it was, and the next pass tries again. A push that loses a race is retried after a pull, at most three times. The tool never rewrites history and never deletes a file in the mail folder.

## Documents

- `docs/ACROSS-MACHINES.md`: what it is for; the exact commands to set up a second machine, in order; one real run between two roots through a plain folder and one through a Git working copy with a local bare repository, each with its actual output; what is refused and why; what was not verified.
- One short section in `docs/WAKE.md` pointing to it.

## Limits

- Python 3.9+, standard library only. No network in the tool except what `git` does in Git mode. No server, no listening socket.
- Messages are not signed in this task. Say so in the document: who can write to the mail folder is what decides who can send.
- Tests use temporary directories and a local bare Git repository only. No network, accounts, installs or credentials. Nothing is sent to a real session.
- Existing behaviour for one machine does not change, and existing tests pass unchanged.
- Change no harness setting and read no harness settings file. Keep the hyphenated name of the Signet hook program, settings file names and force-push command lines out of shell commands.
- Do not push or open a pull request. The run's operator does that.

## Acceptance

- `python3 -m unittest discover -s wake/tests -p 'test_wake_*.py'` passes on Python 3.9 and 3.12, including new tests for each numbered item above, written through the command line.
- The Validator reproduces the two real runs in `docs/ACROSS-MACHINES.md` on the candidate.
- A short report lists what is still unverified.
