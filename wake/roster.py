"""The roster: one file that says which agents, on which nodes, sign with which public key.

The file is JSON, ``{"agents": [{"agent": NAME, "node": NODE, "public": "ssh-ed25519 ..."}]}``.
Applying it makes each node in it a peer and trusts each key. From then on
nothing unsigned is taken from those nodes. What an earlier roster listed and
this one does not is revoked. Peers and keys added by hand are left alone
until a roster lists them: from then on the roster decides about them, so that
taking an agent off it always ends the trust.
This node's own agents are only compared with the keys kept here.

Whoever can change the file decides who is believed, so it must come from a
place where changes are reviewed, never from the mail folder itself.
"""
import json

from . import envelope, text
from .errors import UsageError


def read(path):
    """``{node: {agent: public key}}``, or ``UsageError``: a doubtful roster changes nothing."""
    try:
        with open(path, encoding="utf-8") as handle:
            roster = json.load(handle, object_pairs_hook=envelope.unique_object)
        if (not isinstance(roster, dict) or set(roster) != {"agents"}
                or not isinstance(roster["agents"], list)):
            raise ValueError('a roster is {"agents": [...]} and nothing else')
        listed = {}
        for entry in roster["agents"]:
            if not isinstance(entry, dict) or set(entry) != {"agent", "node", "public"}:
                raise ValueError("an entry has an agent, a node and a public key, and nothing else")
            agent, node, public = entry["agent"], entry["node"], entry["public"]
            if (not isinstance(agent, str) or not agent or text.clean(agent) != agent
                    or not text.is_node(node)):
                raise ValueError("%r at %r is not an agent at a node" % (agent, node))
            if not envelope.is_public_key(public):
                raise ValueError("%s has no ssh-ed25519 public key that ssh-keygen can read"
                                 % text.address(agent, node))
            if agent in listed.setdefault(node, {}):
                raise ValueError("%s is listed twice" % text.address(agent, node))
            listed[node][agent] = public
    except (OSError, ValueError, RecursionError) as exc:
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
