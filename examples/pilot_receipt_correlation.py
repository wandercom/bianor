"""Compare a supplied synthetic pilot observation with a fixture event."""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from typing import Any

from validate_pr_envelope import digest, identifier, unique, validate

PILOT = {
    "project": "wander-factory",
    "region": "us-central1",
    "job": "bianor-worker-launch-pilot",
}


def instant(value: Any) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z", value, re.ASCII
    ):
        raise ValueError("invalid supplied observation timestamp")
    # Python 3.9's fromisoformat rejects Z and some fractional widths.
    fmt = "%Y-%m-%dT%H:%M:%S.%f%z" if "." in value else "%Y-%m-%dT%H:%M:%S%z"
    return datetime.strptime(value, fmt)


def correlate(value: Any) -> dict:
    if (
        not isinstance(value, dict)
        or set(value)
        != {"fixture_only", "event_id", "envelope", "provider_observation"}
        or value["fixture_only"] is not True
        or not identifier(value["event_id"])
    ):
        raise ValueError("expected synthetic event")
    validated = validate(value["envelope"])["receipt"]
    p = value["provider_observation"]
    if (
        not isinstance(p, dict)
        or set(p)
        != {
            "kind",
            "project",
            "region",
            "job",
            "execution",
            "event_id",
            "request_id",
            "request_digest",
            "started_at",
            "finished_at",
            "terminal",
        }
        or p["kind"] != "caller-supplied-pilot-observation"
        or any(p[key] != expected for key, expected in PILOT.items())
        or not isinstance(p["execution"], str)
        or not re.fullmatch(
            r"bianor-worker-launch-pilot-[a-z0-9]{1,32}", p["execution"]
        )
        or p["event_id"] != value["event_id"]
        or p["request_id"] != validated["request_id"]
        or p["request_digest"] != validated["request_digest"]
        or p["terminal"] not in ("succeeded", "failed")
        or instant(p["started_at"]) > instant(p["finished_at"])
    ):
        raise ValueError("unrecognized or ambiguous pilot observation")
    return {
        "schema": "herald-fixture-pilot-receipt-correlation/1",
        "fixture_only": True,
        "authority": "none",
        "effects": 0,
        "event_id": value["event_id"],
        "normalization_receipt": validated,
        "observation_digest": digest(p),
        "provider_observation": p.copy(),
        "correlation": "matching-caller-declared-identifiers",
        "provider_verified": False,
        "actual_validation_started": False,
        "validation_result": None,
    }


def main() -> int:
    try:
        text = sys.stdin.read(32001)
        if len(text) > 32000:
            raise ValueError("oversize fixture")
        try:
            value = json.loads(text, object_pairs_hook=unique)
        except RecursionError as exc:
            raise ValueError("fixture nesting too deep") from exc
        result = correlate(value)
    except (ValueError, TypeError, KeyError, IndexError):
        print(json.dumps({"status": "refused", "authority": "none", "effects": 0}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
