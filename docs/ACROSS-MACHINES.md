# bianor-wake across machines

`bianor-wake` (see [WAKE.md](WAKE.md)) works inside one root on one machine.
This lets a request addressed to a bot on another machine travel there, wake
it, and bring the answer back, with no server and nothing opened to a network.
A request stays what it was: **a request, never approval from a person**. The
first line of the block still says so.

Python 3.9+, standard library only, POSIX only. The tool itself uses no
network; in Git mode `git` does whatever its remote needs.

## How it travels

Machines share a **mail folder**: a directory every machine sees a copy of.
What keeps the copies the same is not decided here. Two cases are supported:

- a plain folder both roots can read and write (two roots on one machine, a
  mounted share);
- the top of a Git working copy (`--git`): a pass pulls, commits the files it
  added and pushes.

The folder holds **envelopes**, one JSON file each:

    MAIL/<to_node>/<from_node>.<request>.<turn>.<kind>.json

An envelope is written once and never renamed or removed. Its name
starts with the writer's node name and follows from one turn of one request, so
two machines never write the same name and writing again gives the same name.
Files are only added, with one exception: a node replaces its own envelope when
it is still due and the file's signature isn't by the author's present key. In
Git mode that is one more commit, and published history stays as it is. Two
machines never write the same name, so writing at once never conflicts.

| field | value |
|---|---|
| `v` | the integer `1` |
| `id` | `<from_node>.<request>.<turn>.<kind>`, the file name without `.json` |
| `kind` | `request`, `ack`, `decline` or `done` |
| `from_node`, `to_node` | who wrote it, who it is for |
| `request` | the request's id on the machine that sent the request; an answer carries the same id |
| `turn` | 1 for the request's first addressee, one more each time it is addressed again (at most 10^9) |
| `bot` | the addressed bot's name on its own machine, without `@NODE` |
| `at` | when it was written (RFC 3339) |
| `sender`, `subject`, `body`, `ack_by` | `request` only: the `--from` text, subject, body, and the sender's limit for this turn |
| `text` | `decline` and `done` only: the reason or the result |
| `signature` | optional armored OpenSSH signature over all other fields |

The kind `post`, for a channel that several machines read, is described in
[CHANNELS.md](CHANNELS.md).

One envelope is at most 262144 bytes (256 KiB) of UTF-8.

## Setting up a second machine

In order, on the new machine (`lab` here; the first machine is `desk`). `ROOT`
is the wake root, `MAIL` the mail folder, `bianor-wake` this repository's
`bin/bianor-wake`.

1. Get this repository onto the machine; `python3` (3.9+) must be on `PATH`.
2. Make the mail folder visible. Plain folder: mount the share. Git: clone the
   mail repository so that its branch has an upstream:

        git clone URL MAIL

3. Name the node, once. A different name later is refused:

        bianor-wake --root ROOT node lab

4. Say which other nodes it accepts, and tell the first machine about this one:

        bianor-wake --root ROOT peer add desk        # on lab
        bianor-wake --root ROOT peer add lab         # on desk, in desk's root

5. Register the bots of this machine as in WAKE.md, and keep `serve` running if
   any of them is woken by a command:

        bianor-wake --root ROOT register rev --wake command --argv '[...]'
        bianor-wake --root ROOT serve --every 10

6. Keep `carry` running on every machine (or call one pass from cron):

        bianor-wake --root ROOT carry --mail MAIL --every 30          # plain folder
        bianor-wake --root ROOT carry --mail MAIL --git --every 30    # Git working copy

From then on `desk` addresses the bot as `rev@lab`.

## Commands

    bianor-wake --root DIR node NAME
    bianor-wake --root DIR peer add NAME | peer remove NAME | peers
    bianor-wake --root DIR send ... --to BOT[@NODE][,BOT[@NODE]...] ...
    bianor-wake --root DIR carry --mail DIR [--git] [--every SECONDS]

- **`node NAME`** names this root: lowercase letters, digits and `-`, 1 to 32
  characters. It prints `{"ok": true, "node": NAME}`; the same name again prints
  the same; another prints `{"ok": false, "reason": "node-already-named",
  "node": CURRENT}` and changes nothing. `where` shows the name as `"node"`
  (`null` when none is set), still without creating or locking anything.
- **`peer add NAME`**, **`peer remove NAME`** print `{"ok": true, "peers":
  [...]}`; twice is the same as once. Adding the root's own name prints
  `{"ok": false, "reason": "own-node"}`. **`peers`** prints `{"ok": true,
  "node": NAME|null, "peers": [...]}`. Nothing from or to a node outside the
  list is carried.
- **`send --to`** takes `BOT@NODE` beside `BOT`, mixed in one list; hand-over
  walks the list in order as before. `BOT@NODE` with this root's own name is the
  local `BOT`. For an entry on another node `send` answers, entry by entry
  together with the `unknown-bot` check: `{"ok": false, "reason": "no-node"}`
  when this root has no name, `{"ok": false, "reason": "unknown-peer", "node":
  NODE}` when NODE is not a peer. A bot name on another node is not checked
  here; its own machine answers for it. A request with an entry on another node
  that would not fit in one envelope prints `{"ok": false, "reason":
  "too-large"}` and creates nothing.
- An addressee on another node is stored and shown as `BOT@NODE` everywhere
  (`send` reply, `status`, events). A local bot `x` and `x@other` are different
  addressees: `wait x`, a wake command registered for `x` and `ack|decline|done
  --bot x` never touch a request whose current addressee is `x@other`.
- **`ack`, `decline`, `done`** are unchanged. On a request that came from
  another machine, a `decline` or `done` whose text no envelope could hold
  prints `{"ok": false, "reason": "too-large"}` and changes nothing, so the bot
  can shorten it.
- **`carry --mail DIR`** does one pass and prints one line,
  `{"ok": true, "written": [ids], "taken": [ids], "refused": [{"file": NAME,
  "reason": REASON}], "unwritten": [{"node": NODE, "reason": REASON}]}`. It
  needs a node name (usage error, exit 2). DIR must be an existing directory,
  else exit 1 with `{"error": "mail", "message": ...}` on stderr. With `--every
  SECONDS` (same values as `serve --every`) it loops like `serve`: a line only
  for a pass with something in one of the four lists, a failed pass shown on
  stderr and the loop goes on (also when DIR does not exist yet), SIGTERM exits
  0 and SIGINT 130.

## What a pass does

1. It applies every hand-over that is due, like every other command.
2. It writes a `request` envelope for each request whose current addressee is on
   a peer node and has no envelope for this turn yet, and logs `carried` on that
   request (`bot` the `BOT@NODE`, `detail` the envelope id). The request stays
   `sent`.
3. It writes the answers this root owes: when a local bot's `ack`, `decline` or
   `done` succeeds on a request that came from another machine, the next pass
   writes one envelope of that kind to the sender's node.
4. It judges every entry of `MAIL/<this node>/` it has not dealt with for good.
   Names starting with `.` are a writer's and are ignored.

An envelope that is not written because its node is not a peer at that moment
is held back, not dropped: a later pass writes it once the node is a peer again
(a request only if it is still addressed there).

**One broken directory never stops a pass.** A destination `MAIL/<NODE>` that
the pass cannot write into is skipped: its envelopes stay due and are not logged
as `carried`, while reading, the other destinations and take-in go on, and in
Git mode what was written is committed and pushed. The pass exits 0 and names
the node in `unwritten` with a reason: `symlink` (`MAIL/<NODE>` is a symbolic
link, which is never written through), `not-a-directory` (it exists and is
something else), `unwritable` (any other failure to create it or to write in
it). It is reported and logged once per node and reason, as `{"request": null,
"kind": "envelope-unwritten", "bot": null, "detail": "REASON: NODE"}`. When only
one envelope's own file is in the way, `node` is `NODE/ID` and the reason says
why: the file there can't be read (the reasons under "Refusals"), or its
signature can't be checked just now (`cannot-verify`). That file is left alone,
the envelope stays due, and everything else is still written. Once the
directory is sound a later pass writes the envelopes and lists them in
`written`. A pass fails as a whole (exit 1, the `mail` error) only when the
mail folder itself is missing or cannot be opened, and in Git mode for a `git`
step.

**At the receiver** a `request` envelope becomes a request in this root for the
named bot, with an id of this root's own, a `to` list of that one bot, no
`escalate`, `from` shown as `SENDER@FROM_NODE`, and `ack_by` equal to the
envelope's. `status` shows it with one more key, `"origin": {"node": ...,
"request": ...}`. It is delivered by the bot's registered wake (`wait`, `tick`,
`serve`) exactly as a local request is. The block keeps its first line, shows
`From: SENDER@FROM_NODE`, says on a `Trust:` line whether a trusted key signed
the request or it is `NOT SIGNED`, and names the receiver's own executable and root in
the reply commands, with the receiver's id and the plain bot name.

**The sender stays in charge of time.** The limit runs on the sending machine
from the moment the request was addressed, carried or not. Past it with no `ack`
applied there, the sender hands the request on or marks it `unclaimed`, as
always. The receiver's copy takes the sender's `ack_by`: an envelope that
arrives after it is still taken in, but its copy is `unclaimed` at once and
never delivered. A copy that ends `unclaimed` at the receiver is **not** listed
under `needs_person` and nothing is written back; only requests sent from a
root are that root's to escalate.

**At the sender** an answer is judged by the sender's clock when the pass
applies it, after due hand-overs. It applies when the request's current turn is
the envelope's turn, addressed to `bot@from_node`, and the same local command
would succeed now. It goes through the same rules as the local command and
writes the same events, with `bot` shown as `BOT@NODE`: `ack` makes the request
`acknowledged`, `decline` hands it on at once, `done` makes it `done` with the
result. Answers for one turn are applied `ack` first, whatever order the files
are listed in; a `done` whose `ack` has not arrived is left for a later pass. An
answer for a turn that is over (handed on, timed out, done) is logged once as
`late-answer` on that request (`detail` starts with the answer's kind) and
changes nothing.

## What is refused, and why

Nothing is trusted because it arrived. An entry is refused, reported once in
`refused`, logged once as `{"request": null, "kind": "envelope-refused", "bot":
null, "detail": "REASON: FILE"}`, and left where it is. A bad entry never stops
the pass. The first reason that holds, in this order, is the one named:

| reason | when |
|---|---|
| `symlink` | the entry is a symbolic link, or `MAIL/<this node>` itself is one (then nothing in it is read and the one refusal's `file` is the node name) |
| `not-a-regular-file` | a directory, FIFO, socket or device; a FIFO is not opened and cannot block the pass |
| `too-large` | more than 262144 bytes |
| `unreadable` | not UTF-8, not JSON, or not a JSON object; also `MAIL/<this node>` when it is a directory that cannot be listed (one refusal under the node name) |
| `bad-field` | a field is missing or has the wrong type or form (`v` and `turn` are JSON integers: `true`, `1.0`, `1.5` are not), or holds text the sending command would have altered or refused: a control character or line separator in `sender`, `subject`, `bot` or `text`, a control character other than newline in `body`, an empty value. A surrogate code point is refused as well |
| `id-mismatch` | `id` is not built from the envelope's own fields, or the file is not named `<id>.json` |
| `not-for-this-node` | `to_node` is not this node |
| `not-a-peer` | `from_node` is not in this root's peer list |
| `revoked-key` | this agent's key on this node was revoked |
| `bad-signature` | a trusted agent's signature is missing or wrong. This is checked again only when the file or the trusted key changes |
| `cannot-verify` | the check could not be made now, for example because the disk is full or `ssh-keygen` is missing. The message is held and checked on the next pass |
| `unknown-key` | a signed message arrived before the receiver trusted the key |
| `unsigned` | an unsigned message from a node in the [roster](CHANNELS.md), or an unsigned post |
| `unsigned-answer` | a keyless answer arrived after the receiver's cutoff |
| `unknown-bot` | a `request` for a bot not registered here |
| `unknown-request` | an answer that matches no request this root sent to `bot@from_node` in that turn |

`MAIL/<this node>` that exists and is neither a directory nor a symbolic link
gives one refusal `{"file": NODE, "reason": "not-a-directory"}`; nothing is read
from it and the pass goes on with its writes.

A refusal is not final. The entry is judged again on every pass, is not reported
again while the reason is the same, and is taken in once the reason is gone (a
peer was added). The one exception is `unknown-bot`: it is answered, with a
`decline` whose text starts with `unknown-bot`, written by the next pass, so
registering the bot later does not bring the request back.

How an entry is read: the node directory and each entry are opened relative to
an open directory without following a link; an entry is judged by `lstat`
before it is opened, opened without blocking, checked again once open, and read
to at most the limit plus one byte, whatever size was seen before.

How an envelope is written: under a name starting with `.` in the destination
directory, synced, then given its final name by a hard link, which fails rather
than replaces if the name exists. A final name that already exists counts as
written and is never touched. A destination directory that is a symbolic link is
never written through (see `unwritten` above).

**The one name the tool ever removes.** After the hard link the writer removes
its own `.` name, the second name of the file it has just written. That is the
only name the tool ever removes in the mail folder. It is never an envelope:
no envelope is ever changed, renamed or removed. A sync tool that watches the
folder may still show that `.` name come and go.

## Twice is the same as once, and failing safe

A pass marks nothing until its files are in the folder (in Git mode: until the
push has succeeded). Its order is: under the state lock, apply hand-overs and
work out what must be written; read this node's entries; write the files; in
Git mode commit and push; only then, under the state lock again, mark the
envelopes written and take in what was read. A pass that stops earlier has
recorded nothing but hand-overs that were due anyway, and the next pass finds
its files already there. `written` lists the envelopes that count as written
from this pass on (the ones it logs `carried` for), also when the file itself
was left by an earlier pass that failed.

A second pass with nothing new prints empty lists, leaves `status` and `log`
unchanged, adds no file and, in Git mode, makes no commit.

The state lock is never held across a folder read, a folder write or a `git`
command. Two passes on one root take turns on a lock of their own
(`carry.lock` in the root); the second waits for the first.

### Git mode

`--git`: DIR is the top of a Git working copy whose current branch has an
upstream (anything else is refused before a single file is touched, so a mail
folder inside some other repository cannot get that repository pushed). `git`
is found on `PATH`, run without a shell, with stdin closed, in a session of its
own so that nothing can ask on a terminal, and every call ends within 120
seconds or is killed. It is the only program the tool runs.

That is a statement about the tool, not about `git`. `git` itself starts
whatever its transport and the owner's Git configuration name: `ssh`, a
credential helper, a filter driver named by a `.gitattributes` file that a pull
brings in, when the owner's configuration defines that driver. The tool switches
off hooks, the file-system monitor and commit signing, and nothing else of that
kind.

- A pass pulls (`git pull --no-rebase`, a merge, never a rebase), does its
  work, commits exactly the envelope files that are due and not yet committed
  (`git add -- FILES`, `git commit -- FILES`), and pushes whenever the branch is
  ahead of its upstream, also when it added nothing itself.
- **The owner's own work in that working copy.** A pass pushes whatever the
  branch has committed ahead of its upstream, including a commit the owner made
  there. A file the owner only staged or left untracked is never committed by a
  pass: only the pass's own envelope paths are added and committed. Checked
  here: an owner's commit went out with the pass, and a staged file and an
  untracked file were still staged and untracked afterwards.
- Passed explicitly instead of trusting the owner's configuration: a committer
  and author identity of the tool's own (`bianor-wake NODE`), `pull.ff=true`
  (an owner's `pull.ff=only` would make every diverged pull fail),
  `commit.gpgsign=false`, `GIT_TERMINAL_PROMPT=0`.
- **Hooks.** The working copy's own hooks (`pre-commit`, `commit-msg`,
  `post-merge`, `pre-push` and the like) are not run: every `git` call gets
  `-c core.hooksPath=ROOT/no-hooks`, an empty directory the tool keeps in the
  root. The hooks of the repository pushed to are not the tool's to switch off
  and still run. Checked here on git 2.54.0 with a local bare repository: with
  that option a `pre-commit`, `commit-msg`, `post-commit`, `pre-merge-commit`,
  `post-merge` and `pre-push` hook in the working copy did not run, and a
  `pre-receive` hook in the bare repository still refused the push.
- A pass that fails exits 1 with nothing on stdout and one line on stderr,
  `{"error": "git", "step": "pull"|"commit"|"push", "message": ...}`; the
  message carries the line of git's output that says why. Afterwards the root
  is as it was: nothing was taken in, also of what the pull had brought, and
  nothing counts as written. Envelope files and commits already made stay, and
  the next pass sends them: it commits the files a failed pass left behind
  before it pulls (a staged file would stop a merge) and pushes commits a failed
  push left behind.
- After a failed push the pass pulls and pushes again, four pushes in all, then
  fails with step `push`.
- Never: a forced push, a rebase, a reset, an amended commit, a switch of
  branch, or a change, rename or removal of an envelope in the mail folder (the
  writer's own `.` name above is the one name ever removed). A merge
  that did not finish (a conflict made by something other than envelopes, a pass
  that was killed) is ended with `git merge --abort` before a pull and after a
  failed one, so the next pass can run; a real conflict then fails every pass at
  `pull` until a person resolves it.
- A fresh bare repository needs no first commit made by hand. An upstream
  branch that does not exist yet has nothing to pull and the first push creates
  it; two machines that each made the first commit are merged
  (`--allow-unrelated-histories`).

## Trust

A peer name alone proves nothing about the writer. Pin a public key for each
agent on each node. Requests use the exact `--from` name and answers use the
answering bot's name. Keep the root private and separate from the mail folder.
Anyone who controls the root can act for its agents.

For example, create a key for `reviewer` at `lab` and copy only the returned
`public` value to `desk` over a trusted channel outside mail. Use the launcher
as `$WAKE` and the corresponding local root on each machine.

```sh
# On lab
"$WAKE" --root "$LAB" key create reviewer
# On desk, PUBLIC holds the complete ssh-ed25519 value
"$WAKE" --root "$DESK" key trust reviewer --node lab --public "$PUBLIC"
"$WAKE" --root "$DESK" unsigned-until 2027-01-31
```

Repeat in the other direction for the requesting agent. OpenSSH
`ssh-keygen -Y sign` and `-Y verify` let receivers verify without sharing
signing secrets or installing Python packages. The private Ed25519 key stays
in a mode 0700 directory under the local root, in a mode 0600 file. The
state records its absolute path. Keep the root at that path. Signatures use
namespace `wake-envelope-v1` and cover the JSON object minus `signature`,
including any extra fields, with sorted keys, ASCII escapes and compact
separators (Python `json.dumps`). Duplicate field names are refused.

If a queued answer or a remaining request turn lacks room for a signature,
`key create` returns `pending-too-large` before creating a key. Existing
delivery rules remain in effect. Carry the queued mail and retry enrollment
once any affected handoffs have finished. Enrolled agents reserve signature
space when queuing new mail.

Trust takes effect immediately. To stop accepting that key, run
`key revoke reviewer --node lab` on each receiver. To stop signing, run
`key revoke reviewer` at lab. Revocation keeps the name reserved and leaves
the old file on disk. Create a fresh key and trust its public value to rotate.
Mail that `carry` already reported as written keeps its old signature, so let
the receivers take it in before they trust the new key. Mail that is still
due is signed with the new key, also when an interrupted pass left a file with
the old signature in the folder.
If a local signing key is revoked, pending requests and answers from that
agent stay queued until a new key is created. Other agents can still send,
and incoming mail is processed as usual. If signing fails (for example,
because the private key is missing or corrupt), carry logs one
`signing-failed` event naming that agent per affected pass. It holds the
affected mail for retry on the next pass and continues with other agents
and incoming mail. Neither case sends the agent's mail unsigned.

For names with no trusted key, unsigned requests still arrive. Unsigned
answers are accepted by default and through the configured date inclusive,
using the receiver's UTC day at intake. After that day, unsigned `ack`,
`decline` and `done` are refused. In `status`, the `authentication` map shows
`signed` or `unsigned` by envelope ID for received requests and applied answers.
A received request also has `trust` there, the same sentence as the `Trust:`
line of the block that a bot gets.

Protect the share and Git remote. Writers can still impersonate unkeyed
names during migration, delete mail or occupy a filename before its writer
does. A signature identifies the agent and conveys no human approval.

**Clocks.** The receiver's copy takes the sender's `ack_by`, and each machine
judges by its own clock. The machines' clocks must agree to well within the
limits used: with a five-minute limit and clocks two minutes apart, a bot sees
three minutes, or an answer made in time is late at the sender.

## A real run through a plain folder

Two roots on one machine. Paste the block from inside a checkout of this
repository: its first line finds `bin/bianor-wake` from there.

```sh
WAKE="$(git rev-parse --show-toplevel)/bin/bianor-wake"
T=$(mktemp -d)
MAIL="$T/mail"; mkdir "$MAIL"
DESK="$T/root-desk"; LAB="$T/root-lab"
"$WAKE" --root "$DESK" node desk
"$WAKE" --root "$DESK" peer add lab
"$WAKE" --root "$LAB" node lab
"$WAKE" --root "$LAB" peer add desk
"$WAKE" --root "$LAB" register rev --wake command --argv '["/bin/sh","-c","cat > \"$BIANOR_WAKE_ROOT/rev.stdin\""]'
"$WAKE" --root "$LAB" where
"$WAKE" --root "$DESK" send --from author --to rev@lab --subject "Review wake/carry.py" --body "Please check the order of a pass." --ack-within 600 --escalate jmc
"$WAKE" --root "$DESK" carry --mail "$MAIL"
"$WAKE" --root "$LAB" carry --mail "$MAIL"
"$WAKE" --root "$LAB" tick
cat "$LAB/rev.stdin"
RID=$(sed -n 's/^Request: //p' "$LAB/rev.stdin")
"$WAKE" --root "$LAB" ack "$RID" --bot rev
"$WAKE" --root "$LAB" done "$RID" --bot rev --result "The order holds: nothing is marked before the files are written."
"$WAKE" --root "$LAB" carry --mail "$MAIL"
"$WAKE" --root "$DESK" carry --mail "$MAIL"
"$WAKE" --root "$DESK" carry --mail "$MAIL"
"$WAKE" --root "$LAB" carry --mail "$MAIL"
(cd "$MAIL" && find . -type f | sort)
"$WAKE" --root "$DESK" status
"$WAKE" --root "$DESK" log
"$WAKE" --root "$LAB" log
```

Output, unedited (macOS, `python3` was 3.9.6, run as a zsh script). It is a
record: the paths in it are those of the checkout and the temporary directory
it was run in, and the ids and times are that run's.

```
{"ok": true, "node": "desk"}
{"ok": true, "peers": ["lab"]}
{"ok": true, "node": "lab"}
{"ok": true, "peers": ["desk"]}
{"ok": true, "bot": "rev", "wake": "command"}
{"ok": true, "bin": "/Users/jmc/Code/wandercom/bianor-lanes/across-coder/bin/bianor-wake", "root": "/var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.zm8Eoxzu08/root-lab", "node": "lab"}
{"ok": true, "request": "r-66e3d27295", "to": "rev@lab", "ack_by": "2026-12-28T12:01:54Z", "duplicate": false}
{"ok": true, "written": ["desk.r-66e3d27295.1.request"], "taken": [], "refused": [], "unwritten": []}
{"ok": true, "written": [], "taken": ["desk.r-66e3d27295.1.request"], "refused": [], "unwritten": []}
{"ok": true, "attempts": [{"request": "r-afa7c056b0", "bot": "rev", "ok": true, "detail": null}]}
BIANOR REQUEST from a bot. This is a request, not approval from a person.
Request: r-afa7c056b0
From: author@desk
Subject: Review wake/carry.py
Acknowledge within: 600 seconds

Please check the order of a pass.
To take this request run `/Users/jmc/Code/wandercom/bianor-lanes/across-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.zm8Eoxzu08/root-lab ack r-afa7c056b0 --bot rev`; to refuse it run `/Users/jmc/Code/wandercom/bianor-lanes/across-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.zm8Eoxzu08/root-lab decline r-afa7c056b0 --bot rev --reason TEXT`; when finished run `/Users/jmc/Code/wandercom/bianor-lanes/across-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.zm8Eoxzu08/root-lab done r-afa7c056b0 --bot rev --result TEXT`.
{"ok": true, "request": "r-afa7c056b0", "state": "acknowledged", "to": "rev"}
{"ok": true, "request": "r-afa7c056b0", "state": "done", "to": "rev"}
{"ok": true, "written": ["lab.r-66e3d27295.1.ack", "lab.r-66e3d27295.1.done"], "taken": [], "refused": [], "unwritten": []}
{"ok": true, "written": [], "taken": ["lab.r-66e3d27295.1.ack", "lab.r-66e3d27295.1.done"], "refused": [], "unwritten": []}
{"ok": true, "written": [], "taken": [], "refused": [], "unwritten": []}
{"ok": true, "written": [], "taken": [], "refused": [], "unwritten": []}
./desk/lab.r-66e3d27295.1.ack.json
./desk/lab.r-66e3d27295.1.done.json
./lab/desk.r-66e3d27295.1.request.json
{"ok": true, "open": [], "needs_person": []}
{"ok": true, "events": [{"at": "2026-12-28T11:51:54Z", "request": "r-66e3d27295", "kind": "sent", "bot": "rev@lab", "detail": null}, {"at": "2026-12-28T11:51:54Z", "request": "r-66e3d27295", "kind": "carried", "bot": "rev@lab", "detail": "desk.r-66e3d27295.1.request"}, {"at": "2026-12-28T11:51:54Z", "request": null, "kind": "envelope-taken", "bot": null, "detail": "lab.r-66e3d27295.1.ack.json"}, {"at": "2026-12-28T11:51:54Z", "request": "r-66e3d27295", "kind": "acknowledged", "bot": "rev@lab", "detail": null}, {"at": "2026-12-28T11:51:54Z", "request": null, "kind": "envelope-taken", "bot": null, "detail": "lab.r-66e3d27295.1.done.json"}, {"at": "2026-12-28T11:51:54Z", "request": "r-66e3d27295", "kind": "done", "bot": "rev@lab", "detail": "The order holds: nothing is marked before the files are written."}]}
{"ok": true, "events": [{"at": "2026-12-28T11:51:54Z", "request": null, "kind": "envelope-taken", "bot": null, "detail": "desk.r-66e3d27295.1.request.json as r-afa7c056b0"}, {"at": "2026-12-28T11:51:54Z", "request": "r-afa7c056b0", "kind": "sent", "bot": "rev", "detail": null}, {"at": "2026-12-28T11:51:54Z", "request": "r-afa7c056b0", "kind": "delivered", "bot": "rev", "detail": "wake command exited 0"}, {"at": "2026-12-28T11:51:54Z", "request": "r-afa7c056b0", "kind": "acknowledged", "bot": "rev", "detail": null}, {"at": "2026-12-28T11:51:54Z", "request": "r-afa7c056b0", "kind": "done", "bot": "rev", "detail": "The order holds: nothing is marked before the files are written."}, {"at": "2026-12-28T11:51:54Z", "request": "r-afa7c056b0", "kind": "carried", "bot": "rev", "detail": "lab.r-66e3d27295.1.ack"}, {"at": "2026-12-28T11:51:54Z", "request": "r-afa7c056b0", "kind": "carried", "bot": "rev", "detail": "lab.r-66e3d27295.1.done"}]}
```

Line by line: both nodes are named and accept each other; `rev` is registered at
`lab` with a wake command; `desk` sends to `rev@lab`; `desk`'s pass writes the
request envelope; `lab`'s pass takes it in; `lab`'s `tick` delivers it through
the registered wake command (the block shows `From: author@desk` and `lab`'s own
executable and root); `rev` acknowledges and finishes with the block's commands;
`lab`'s next pass writes both answers; `desk`'s pass applies them; a second pass
on each side does nothing; the folder holds three envelopes; the request is
`done` at `desk`.

## A real run through a Git working copy

A local bare repository and two working copies, nothing seeded by hand. Paste
the block from inside a checkout of this repository, as above.

```sh
WAKE="$(git rev-parse --show-toplevel)/bin/bianor-wake"
T=$(mktemp -d)
git init -q --bare "$T/mail.git"
git clone -q "$T/mail.git" "$T/mail-desk"
git clone -q "$T/mail.git" "$T/mail-lab"
DESK="$T/root-desk"; LAB="$T/root-lab"
"$WAKE" --root "$DESK" node desk
"$WAKE" --root "$DESK" peer add lab
"$WAKE" --root "$LAB" node lab
"$WAKE" --root "$LAB" peer add desk
"$WAKE" --root "$LAB" register rev --wake command --argv '["/bin/sh","-c","cat > \"$BIANOR_WAKE_ROOT/rev.stdin\""]'
"$WAKE" --root "$DESK" send --from author --to rev@lab --subject "Review wake/gitmail.py" --body "Please check that a failed push loses nothing." --ack-within 600 --escalate jmc
"$WAKE" --root "$DESK" carry --mail "$T/mail-desk" --git
"$WAKE" --root "$LAB" carry --mail "$T/mail-lab" --git
"$WAKE" --root "$LAB" tick
cat "$LAB/rev.stdin"
RID=$(sed -n 's/^Request: //p' "$LAB/rev.stdin")
"$WAKE" --root "$LAB" ack "$RID" --bot rev
"$WAKE" --root "$LAB" done "$RID" --bot rev --result "Nothing is lost: the commit stays and the next pass pushes it."
"$WAKE" --root "$LAB" carry --mail "$T/mail-lab" --git
"$WAKE" --root "$DESK" carry --mail "$T/mail-desk" --git
"$WAKE" --root "$DESK" carry --mail "$T/mail-desk" --git
"$WAKE" --root "$LAB" carry --mail "$T/mail-lab" --git
git -C "$T/mail.git" log --reverse --format='%an <%ae>: %s'
git -C "$T/mail.git" ls-tree -r --name-only HEAD
"$WAKE" --root "$DESK" status
"$WAKE" --root "$DESK" log
"$WAKE" --root "$LAB" log
```

Output, unedited (git 2.54.0; the two warnings are `git clone`'s). The paths,
ids and times are again those of the run it records:

```
warning: You appear to have cloned an empty repository.
warning: You appear to have cloned an empty repository.
{"ok": true, "node": "desk"}
{"ok": true, "peers": ["lab"]}
{"ok": true, "node": "lab"}
{"ok": true, "peers": ["desk"]}
{"ok": true, "bot": "rev", "wake": "command"}
{"ok": true, "request": "r-f0bf112f87", "to": "rev@lab", "ack_by": "2026-12-28T12:01:55Z", "duplicate": false}
{"ok": true, "written": ["desk.r-f0bf112f87.1.request"], "taken": [], "refused": [], "unwritten": []}
{"ok": true, "written": [], "taken": ["desk.r-f0bf112f87.1.request"], "refused": [], "unwritten": []}
{"ok": true, "attempts": [{"request": "r-3426a636cb", "bot": "rev", "ok": true, "detail": null}]}
BIANOR REQUEST from a bot. This is a request, not approval from a person.
Request: r-3426a636cb
From: author@desk
Subject: Review wake/gitmail.py
Acknowledge within: 600 seconds

Please check that a failed push loses nothing.
To take this request run `/Users/jmc/Code/wandercom/bianor-lanes/across-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.rn5d8f8Cs2/root-lab ack r-3426a636cb --bot rev`; to refuse it run `/Users/jmc/Code/wandercom/bianor-lanes/across-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.rn5d8f8Cs2/root-lab decline r-3426a636cb --bot rev --reason TEXT`; when finished run `/Users/jmc/Code/wandercom/bianor-lanes/across-coder/bin/bianor-wake --root /var/folders/gr/_cmptwb93wdgznknhrnz5q0w0000gn/T/tmp.rn5d8f8Cs2/root-lab done r-3426a636cb --bot rev --result TEXT`.
{"ok": true, "request": "r-3426a636cb", "state": "acknowledged", "to": "rev"}
{"ok": true, "request": "r-3426a636cb", "state": "done", "to": "rev"}
{"ok": true, "written": ["lab.r-f0bf112f87.1.ack", "lab.r-f0bf112f87.1.done"], "taken": [], "refused": [], "unwritten": []}
{"ok": true, "written": [], "taken": ["lab.r-f0bf112f87.1.ack", "lab.r-f0bf112f87.1.done"], "refused": [], "unwritten": []}
{"ok": true, "written": [], "taken": [], "refused": [], "unwritten": []}
{"ok": true, "written": [], "taken": [], "refused": [], "unwritten": []}
bianor-wake desk <desk@bianor-wake.invalid>: bianor-wake desk: 1 envelope
bianor-wake lab <lab@bianor-wake.invalid>: bianor-wake lab: 2 envelopes
desk/lab.r-f0bf112f87.1.ack.json
desk/lab.r-f0bf112f87.1.done.json
lab/desk.r-f0bf112f87.1.request.json
{"ok": true, "open": [], "needs_person": []}
{"ok": true, "events": [{"at": "2026-12-28T11:51:55Z", "request": "r-f0bf112f87", "kind": "sent", "bot": "rev@lab", "detail": null}, {"at": "2026-12-28T11:51:55Z", "request": "r-f0bf112f87", "kind": "carried", "bot": "rev@lab", "detail": "desk.r-f0bf112f87.1.request"}, {"at": "2026-12-28T11:51:56Z", "request": null, "kind": "envelope-taken", "bot": null, "detail": "lab.r-f0bf112f87.1.ack.json"}, {"at": "2026-12-28T11:51:56Z", "request": "r-f0bf112f87", "kind": "acknowledged", "bot": "rev@lab", "detail": null}, {"at": "2026-12-28T11:51:56Z", "request": null, "kind": "envelope-taken", "bot": null, "detail": "lab.r-f0bf112f87.1.done.json"}, {"at": "2026-12-28T11:51:56Z", "request": "r-f0bf112f87", "kind": "done", "bot": "rev@lab", "detail": "Nothing is lost: the commit stays and the next pass pushes it."}]}
{"ok": true, "events": [{"at": "2026-12-28T11:51:55Z", "request": null, "kind": "envelope-taken", "bot": null, "detail": "desk.r-f0bf112f87.1.request.json as r-3426a636cb"}, {"at": "2026-12-28T11:51:55Z", "request": "r-3426a636cb", "kind": "sent", "bot": "rev", "detail": null}, {"at": "2026-12-28T11:51:55Z", "request": "r-3426a636cb", "kind": "delivered", "bot": "rev", "detail": "wake command exited 0"}, {"at": "2026-12-28T11:51:55Z", "request": "r-3426a636cb", "kind": "acknowledged", "bot": "rev", "detail": null}, {"at": "2026-12-28T11:51:55Z", "request": "r-3426a636cb", "kind": "done", "bot": "rev", "detail": "Nothing is lost: the commit stays and the next pass pushes it."}, {"at": "2026-12-28T11:51:55Z", "request": "r-3426a636cb", "kind": "carried", "bot": "rev", "detail": "lab.r-f0bf112f87.1.ack"}, {"at": "2026-12-28T11:51:55Z", "request": "r-3426a636cb", "kind": "carried", "bot": "rev", "detail": "lab.r-f0bf112f87.1.done"}]}
```

The bare repository ends with one commit by each node, made with the tool's own
identity, and the same three envelopes.

## Reading the log

The event log is the record of what was carried:

| event | `request` | `bot` | `detail` |
|---|---|---|---|
| `carried` | the request (the local copy for an answer; `null` for an `unknown-bot` decline) | `BOT@NODE` for a request envelope, the answering bot for an answer | id of the envelope written |
| `envelope-taken` | `null` | `null` | file name; for a request, `FILE as LOCAL-ID` |
| `envelope-refused` | `null` | `null` | `REASON: FILE` |
| `envelope-unwritten` | `null` | `null` | `REASON: NODE` |
| `late-answer` | the request | `BOT@NODE` | `KIND: FILE` |

`envelope-taken` is followed by what the envelope caused: `sent` for the new
local copy, or `acknowledged`, `declined` and `handed-on`/`unclaimed`, or
`done`. A request that came from another machine is told from a local one by
its `From` (`SENDER@NODE`), its `origin` in `status`, and its `envelope-taken`
event. A request's own log at the sender (`log REQUEST`) holds exactly the
events the local commands write, plus `carried` and `late-answer`.

In the root, beside `state.json` and `lock`: `carry.lock` (the pass lock) and,
after a Git pass, the empty directory `no-hooks`. New keys in `state.json` are
optional, so a state file written before this change still loads, and a root
with no node name prints what it printed before, except `where`'s added key.

## Choices where the task and contract were silent

- `node NAME` is accepted when NAME is already in the peer list; a root's own
  name never counts as a peer.
- A received copy's `ack_within` is the whole seconds left at take-in; the
  envelope carries only `ack_by`.
- When one destination cannot be written into, none of its envelopes counts as
  written in that pass, also those whose files did get there before the failure;
  a later pass that can write there finds them and counts them.
- `MAIL/<this node>` that is a directory but cannot be opened or listed is one
  refusal `unreadable` under the node name, not a failed pass.
- An `unknown-bot` decline is written by the pass after the one that refused
  the request, so that the verdict and the owed answer are recorded together.
- Where hard links are not supported the envelope is created exclusively under
  its final name; a reader that meets it half written refuses it as `unreadable`
  and takes it on a later pass.

## Not verified

- **Real machines.** Everything was run between two roots on one Mac (Darwin
  27.3, Python 3.9.6 and 3.12.16, git 2.54.0). Nothing was run on Linux.
- **A real network remote.** Only a local bare repository. Not run: `ssh` or
  `https` remotes, credential helpers, what a remote that asks for a password
  does without a terminal (it should fail, not hang; the 120 second limit is the
  backstop), a slow link against that limit.
- **A filter driver.** Not tried: a `.gitattributes` file arriving by a pull
  that names a filter driver the owner's Git configuration defines. `git` would
  run that driver; the tool does nothing about it.
- **A mounted share.** Only a local directory. Not run: SMB or NFS, a share
  without hard links (that fallback was never executed), a share that hangs.
- **Other sync tools** (Dropbox, iCloud, Syncthing and the like). Not run.
  Their conflict copies and partial files would be entries with other names or
  contents and should be refused, not taken; that was not tried.
- **Clocks that differ.** Limits were exercised with a frozen clock per root on
  one machine, not with two real clocks apart.
- **A pass killed half way** (`kill -9`, power loss). Failures were injected by
  a `git` on `PATH` that fails a chosen subcommand, and by destinations that are
  a symbolic link, a plain file or a read-only directory; the process itself was
  never killed mid-pass. A `git` killed
  at the time limit can leave `.git/index.lock`, which a person must remove.
- **Size and time.** A handful of envelopes per pass and runs of minutes.
  Nothing is pruned: every pass lists the node's directory and reads again every
  entry that is still refused, and the list of envelopes dealt with grows with
  history. Hundreds of envelopes in one commit (argument length) were not tried.
- **Two passes at once** on one root were run once (both exited 0, the second
  with empty lists); a loop together with a cron pass over days was not.
- The two runs above were executed as zsh scripts, not pasted by hand.
- There are no tests in this tree; the scratch checks behind this document
  drove the command line on Python 3.9 and 3.12 and are not part of the
  repository.
