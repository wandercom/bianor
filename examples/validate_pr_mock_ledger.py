"""Disposable fabricated validation ledger; never starts a real task."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from validate_pr_envelope import identifier, validate


@dataclass
class MockValidatePr:
    """Only a deterministic, in-process fabricated outcome and call count."""

    outcome: str
    calls: int = 0

    def observe(self) -> str:
        self.calls += 1
        return self.outcome


def initialize(db: sqlite3.Connection) -> None:
    """Create only fixture tables in a caller-provided disposable database."""
    # DDL needs an explicit transaction. With autocommit=True the connection
    # context manager cannot close it, so pair BEGIN with SQL transaction control.
    owns_transaction = not db.in_transaction
    if owns_transaction:
        db.execute("BEGIN")
    try:
        db.execute(
            "CREATE TABLE fixture_requests (request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, phase TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE fixture_events (event_id TEXT PRIMARY KEY, request_id TEXT NOT NULL)"
        )
        if owns_transaction:
            db.execute("COMMIT")
        else:
            db.commit()
    except BaseException:
        if owns_transaction and db.in_transaction:
            db.execute("ROLLBACK")
        elif not owns_transaction:
            db.rollback()
        raise


def receipt(request_id: str, digest: str, phase: str, replay: bool) -> dict:
    return {
        "schema": "herald-validate-pr-mock-ledger/1",
        "fixture_only": True,
        "request_id": request_id,
        "request_digest": digest,
        "mock_phase": phase,
        "replay": replay,
        "authority": "none",
        "actual_started": False,
        "external_effects": 0,
    }


def observe(
    db: sqlite3.Connection, event_id: str, envelope: Any, handler: MockValidatePr
) -> dict:
    if (
        not identifier(event_id)
        or type(handler) is not MockValidatePr
        or handler.outcome not in ("completed", "failed", "unknown")
    ):
        raise ValueError("expected fabricated event and registered mock")
    normalized = validate(envelope)["receipt"]
    request_id, digest = normalized["request_id"], normalized["request_digest"]
    if db.in_transaction:
        raise ValueError("expected isolated fixture transaction")
    db.execute("BEGIN IMMEDIATE")
    try:
        existing_event = db.execute(
            "SELECT request_id FROM fixture_events WHERE event_id=?", (event_id,)
        ).fetchone()
        existing_request = db.execute(
            "SELECT digest,phase FROM fixture_requests WHERE request_id=?",
            (request_id,),
        ).fetchone()
        if (existing_event and existing_event[0] != request_id) or (
            existing_request and existing_request[0] != digest
        ):
            raise ValueError("conflicting fixture identity")
        if existing_event and not existing_request:
            raise ValueError("inconsistent fixture receipt")
        if existing_request:
            if existing_request[1] not in (
                "accepted",
                "started",
                "completed",
                "failed",
                "unknown",
            ):
                raise ValueError("unrecognized fixture phase")
            if not existing_event:
                db.execute(
                    "INSERT INTO fixture_events VALUES(?,?)", (event_id, request_id)
                )
            db.commit()
            return receipt(request_id, digest, existing_request[1], True)
        db.execute(
            "INSERT INTO fixture_requests VALUES(?,?,'accepted')", (request_id, digest)
        )
        db.execute("INSERT INTO fixture_events VALUES(?,?)", (event_id, request_id))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    # Only this invocation can reach the mock. An interrupted reservation or
    # ambiguous completion is never replayed; no automatic restart is implied.
    with db:
        changed = db.execute(
            "UPDATE fixture_requests SET phase='started' WHERE request_id=? AND phase='accepted'",
            (request_id,),
        ).rowcount
        if changed != 1:
            raise ValueError("fixture reservation lost")
    outcome = handler.observe()
    with db:
        changed = db.execute(
            "UPDATE fixture_requests SET phase=? WHERE request_id=? AND phase='started'",
            (outcome, request_id),
        ).rowcount
        if changed != 1:
            raise ValueError("fixture result not recorded")
    return receipt(request_id, digest, outcome, False)
