# Wake a session with a notice

Add `--notice` to a [wake adapter](WAKE.md) to let the receiving agent
fetch the request itself. The adapter sends one line with the local request
ID and a command to read it. The sender's name, subject and body stay out
of the notice. Without the flag, both adapters still send the full request.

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
Bianor request r-012345abcd is waiting. Read it with `/opt/bianor/bin/bianor-wake --root '/tmp/wake room' status r-012345abcd`.
```

Run the command between the backticks in a POSIX shell to print the request
as JSON. The paths are already quoted. The session needs access to the
executable and root and a `python3` on its search path. Reading the request
does not acknowledge it. The usual deadline and handover rules still apply.

`tick` and `serve` supply the absolute paths in `BIANOR_WAKE_BIN` and
`BIANOR_WAKE_ROOT` and the local ID in `BIANOR_WAKE_REQUEST`. In notice mode
the adapters ignore stdin. If a path is missing or the ID is anything other
than `r-` followed by ten lowercase hexadecimal digits, the adapter exits 1
before contacting tmux or Codex.
