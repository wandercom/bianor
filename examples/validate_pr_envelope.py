"""Pure fabricated validate_pr envelope normalization, not daemon execution."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from typing import Any


def identifier(value: Any) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(r"fixture-[a-z0-9-]{1,80}", value) is not None
    )


def commit(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def unique(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate fixture field")
        result[key] = value
    return result


def decode_fixture(text: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=unique)
    except RecursionError as exc:
        raise ValueError("fixture nesting too deep") from exc


def validate(value: Any) -> dict:
    if (
        not isinstance(value, dict)
        or set(value) != {"fixture_only", "envelope", "rules", "prior_receipt"}
        or value["fixture_only"] is not True
    ):
        raise ValueError("expected fabricated boundary")
    envelope, rules, prior = value["envelope"], value["rules"], value["prior_receipt"]
    if (
        not isinstance(envelope, dict)
        or set(envelope) != {"kind", "request_id", "repo", "pr", "head", "options"}
        or envelope["kind"] != "validate_pr"
    ):
        raise ValueError("invalid envelope")
    if not isinstance(rules, dict) or set(rules) != {
        "allowed_repo",
        "allowed_pr",
        "current_head",
        "allowed_profiles",
    }:
        raise ValueError("invalid fixture rules")
    if (
        not identifier(envelope["request_id"])
        or not identifier(envelope["repo"])
        or type(envelope["pr"]) is not int
        or not 1 <= envelope["pr"] <= 999999
        or not commit(envelope["head"])
        or not identifier(rules["allowed_repo"])
        or type(rules["allowed_pr"]) is not int
        or not commit(rules["current_head"])
        or envelope["repo"] != rules["allowed_repo"]
        or envelope["pr"] != rules["allowed_pr"]
        or envelope["head"] != rules["current_head"]
    ):
        raise ValueError("scope or current head mismatch")
    profiles = rules["allowed_profiles"]
    opts = envelope["options"]
    if (
        not isinstance(profiles, list)
        or not profiles
        or len(profiles) > 2
        or not all(p in ("fixture-fast", "fixture-standard") for p in profiles)
        or len(set(profiles)) != len(profiles)
        or not isinstance(opts, dict)
    ):
        raise ValueError("invalid fixture options")
    profile = opts.get("profile", "fixture-standard")
    if profile not in profiles:
        raise ValueError("profile outside fixture rule")
    normalized = {
        "kind": "validate_pr",
        "request_id": envelope["request_id"],
        "repo": envelope["repo"],
        "pr": envelope["pr"],
        "head": envelope["head"],
        "options": {"profile": profile},
    }
    receipt = {
        "schema": "herald-validate-pr-envelope-fixture/1",
        "request_id": normalized["request_id"],
        "request_digest": digest(normalized),
    }
    if prior is not None:
        if prior != receipt:
            raise ValueError("conflicting prior receipt")
        disposition = "same-receipt-preview"
    else:
        disposition = "normalized-preview"
    return {
        "fixture_only": True,
        "status": disposition,
        "receipt": receipt,
        "normalized": normalized,
        "authority": "none",
        "started": False,
        "effects": 0,
    }


def main() -> int:
    try:
        raw = sys.stdin.read(32001)
        if len(raw) > 32000:
            raise ValueError("oversize fixture")
        result = validate(decode_fixture(raw))
    except (ValueError, TypeError, KeyError, IndexError):
        print(
            json.dumps(
                {
                    "status": "refused",
                    "authority": "none",
                    "started": False,
                    "effects": 0,
                }
            )
        )
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
