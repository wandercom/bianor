"""The roster: one file that says which agents, on which nodes, sign with which public key.

The file is JSON, ``{"agents": [{"agent": NAME, "node": NODE, "public": "ssh-ed25519 ..."}]}``.
Applying it makes each node in it a peer and trusts each key. From then on
nothing unsigned is taken from those nodes. What an earlier roster listed and
this one does not is revoked. Peers and keys added by hand are left alone.
This node's own agents are only compared with the keys kept here.

Whoever can change the file decides who is believed, so it must come from a
place where changes are reviewed, never from the mail folder itself.
"""
import json

from . import text
from .errors import UsageError


def read(path):
    """``{node: {agent: public key}}``, or ``UsageError``: a doubtful roster changes nothing."""
    try:
        with open(path, encoding="utf-8") as handle:
            entries = json.load(handle)["agents"]
        listed = {}
        for entry in entries:
            agent, node, public = entry["agent"], entry["node"], entry["public"]
            if (not isinstance(agent, str) or not agent or text.clean(agent) != agent
                    or not text.is_node(node) or not text.is_public_key(public)):
                raise ValueError("an entry needs an agent, a node and an ssh-ed25519 public key")
            if agent in listed.setdefault(node, {}):
                raise ValueError("%s is listed twice" % text.address(agent, node))
            listed[node][agent] = public
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise UsageError("cannot use roster %s: %s: %s" % (path, type(exc).__name__, exc))
    return listed


def apply(store, path):
    listed = read(path)
    with store.transaction() as data:
        own = data.get("node")
        if own is None:
            return {"ok": False, "reason": "no-node"}
        mine = listed.pop(own, {})
        before = data.get("roster", {})
        trusted = data.setdefault("trusted_keys", {})
        added, changed, removed = [], [], []
        for node, agents in sorted(listed.items()):
            keys = trusted.setdefault(node, {})
            for agent, public in sorted(agents.items()):
                if keys.get(agent) != public:
                    (changed if keys.get(agent) else added).append(text.address(agent, node))
                    keys[agent] = public
        for node, agents in sorted(before.items()):
            for agent in agents:
                if agent not in listed.get(node, {}):
                    trusted.setdefault(node, {})[agent] = None
                    removed.append(text.address(agent, node))
        peers = (set(data.get("peers", ())) - set(before)) | set(listed)
        data["peers"] = sorted(peers)
        data["roster"] = {node: sorted(agents) for node, agents in listed.items()}
        if added or changed:
            forget_bad_signatures(data)
        return {"ok": True, "added": added, "changed": changed, "removed": removed,
                "own": {agent: _own(data, agent, public) for agent, public in mine.items()}}


def _own(data, agent, public):
    """Whether the others, who trust what the roster says, will believe this root's agent."""
    path = data.get("signing_keys", {}).get(agent)
    if not path:
        return "no-key-here"
    try:
        with open(path + ".pub", encoding="ascii") as handle:
            return "matches" if handle.read().strip() == public else "different-key"
    except (OSError, ValueError):
        return "no-key-here"


def forget_bad_signatures(data):
    """After a new key is trusted, judge again the posts that an older key could not open."""
    refused = data.get("mail", {}).get("refused", {})
    for name in [n for n, reason in refused.items() if reason == "bad-signature"]:
        del refused[name]
