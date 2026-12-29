# Auditing messages by bot and by thread

`bianor-audit` answers "which bot sent what to whom, and how did it end?" for the people you name. It reads the
state that [`bianor-wake`](WAKE.md) keeps and never changes it. Python 3.9 or later, standard library only.

```sh
export BIANOR_AUDIT_SETTINGS=/etc/bianor/audit.json
bianor-audit bots                                  # every bot, with how much it sent, took, finished and refused
bianor-audit bot reviewer@desk                     # the threads that bot sent or was given
bianor-audit threads --since 2026-01-05T00:00:00Z  # every thread, newest first
bianor-audit thread desk/r-544261ffc1              # each step of one thread, in order
bianor-audit words desk/r-544261ffc1 --why "The hand-over went wrong"
bianor-audit looks                                 # who looked at what
```

A **thread** is one request and everything that happened to it: each bot it was handed to, and its copies on other
machines when their roots are in the settings too. Its id is `PLACE/REQUEST`, and a bot's full name is `BOT@PLACE`.

## Who sees what

Each reader gets the least that does its job.

| Reader | Gets | Doesn't get |
|---|---|---|
| An admin | Who, whom, when, the subject, each step, how it ended | What was said |
| An admin who asks for one message and says why | Its words and the answers | Any other message's words |
| A program that studies the stream (`feed`, `count`) | Who, when, which thread, what happened | The subject, the words, and the reason for a "no" |

- **Looking is recorded.** Each admin command adds a line to the list of looks before anything is shown: who, when,
  what, and why for words. If the line can't be written, nothing is shown. `feed` and `count` aren't listed.
- **An admin is an account on the machine,** taken from the system and named in the settings. It can't be typed.
- **Nothing here can approve, answer or resend a message.** It is a record, not another place for questions.

## Settings

One JSON file. All five settings are needed, and an unknown one is refused by name.

```json
{
  "schema": "bianor-audit/1",
  "roots": {"desk": "/home/ana/.bianor", "shed": "/srv/shed/bianor"},
  "admins": ["ana"],
  "readers": ["planner", "drift"],
  "looks": "/home/ana/.bianor-looks.jsonl"
}
```

A root that has a node name must be listed under it. `readers` may only use `feed` and `count`; admins may use both.

## The stream

`bianor-audit feed START END` prints one JSON object a line for everything from START up to but not including END:

```json
{"schema": "bianor-stream/1", "id": "desk/3-0f7c5a1be2d4", "at": "2026-01-05T09:03:00Z", "place": "desk", "thread": "desk/r-544261ffc1", "message": "desk/r-544261ffc1", "kind": "timed-out", "bot": "rev1@desk", "repeat": false}
```

- `id` never changes, so taking the same line twice does nothing. If one root can't be read, there is no output and
  the exit code is 1.
- `repeat` is true when two machines recorded the same step. Count the others.
- A step on another machine shows once its root is readable here. Ask again for the last day or so to catch up.

`bianor-audit count KIND START END` prints one number, for a program that measures over time. It prints `null` when
the answer isn't known: a root can't be read, or its record starts after START. A missing record is never a zero.
Both take times as RFC 3339, last, so a wrapper can end in `count timed-out "$@"`.

## Exit codes

0 with an answer (which can be `"ok": false`, such as `unknown-thread`), 1 when a root or the list of looks can't be
used, 2 for a wrong command or setting, 3 when this account isn't allowed.

## What it doesn't do yet

- **The sender is what the message says.** `--from` is typed by whoever sends, so read it as a claim until each bot
  has a key of its own.
- **It isn't a wall on a shared account.** A program that runs as the account that owns a root can read the state file
  and the list of looks without this command. To keep bots out, run them as another account.
- **Two requests about one matter are two threads,** because a message can't yet say which conversation it belongs to.
- **Words are kept for good.** Nothing forgets them after a request closes, and copies in a mail folder stay too.
