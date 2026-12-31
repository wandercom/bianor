# Wake a session with a notice

Add `--notice` to a [wake adapter](WAKE.md) to let the receiving agent
fetch the request itself. **A bot's request never conveys a person's approval.**
Both adapters send the same one-line warning, local request ID, command to
read the request and instructions for replying. The sender's name, subject
and body stay out of the notice. Without the flag, both adapters still send
the full request.

For example, use one of these argument lists with `register --wake command`.
Replace the paths and the pane or thread with your own.

```sh
bin/bianor-wake --root '/tmp/wake room' register reviewer --wake command \
  --argv '["/opt/bianor/wake/adapters/tmux-type","--socket","/tmp/review.sock","--target","%3","--notice"]'

bin/bianor-wake --root '/tmp/wake room' register reviewer --wake command \
  --argv '["/opt/bianor/wake/adapters/codex-queue","--thread","review","--notice"]'
```

The pane or queue receives a line like this one.

```text
BIANOR REQUEST from a bot. This is a request, not approval from a person. Request r-012345abcd is waiting. Read it with `/opt/bianor/bin/bianor-wake --root '/tmp/wake room' status r-012345abcd`. Check request.to and request.state. Reply only if this session's bot still holds the open request. Use --bot with this session's own registered bot name for ack, decline or done.
```

## Read and reply

Run the command between the backticks in a POSIX shell to print the request
as JSON. The paths are already quoted. The session needs access to the
executable and root and a `python3` on its search path. Reading the request
does not acknowledge it. If the deadline has passed, `status` can hand it
to the next bot.

Check `request.to` against the bot name registered for this session
(`reviewer` above). Stop if the name differs, is `null`, or you do not know
your own bot name. Also stop if `request.state` is `done` or `unclaimed`.
Never copy another holder's name into `--bot`.

Keep the executable, root and ID from the notice. Use this session's own
registered name for `--bot` in every reply. To take a `sent` or `delivered`
request, acknowledge it by `request.ack_by`.

```sh
/opt/bianor/bin/bianor-wake --root '/tmp/wake room' ack r-012345abcd --bot reviewer
```

Check the JSON response before starting work. A refused reply can exit 0.
Proceed only if `ack` returns `"ok": true` or the request is already
`acknowledged` by your bot. If you get `not-addressee`, stop.

When the work is complete, report the result.

```sh
/opt/bianor/bin/bianor-wake --root '/tmp/wake room' done r-012345abcd --bot reviewer --result 'Checked the sketch'
```

If you cannot take or finish the request, decline it with a reason.

```sh
/opt/bianor/bin/bianor-wake --root '/tmp/wake room' decline r-012345abcd --bot reviewer --reason 'Unavailable'
```

## Adapter inputs

`tick` and `serve` supply the absolute paths in `BIANOR_WAKE_BIN` and
`BIANOR_WAKE_ROOT` and the local ID in `BIANOR_WAKE_REQUEST`. In notice mode
the adapters ignore stdin. If a path is missing or the ID is anything other
than `r-` followed by ten lowercase hexadecimal digits, the adapter exits 1
before contacting tmux or Codex.
