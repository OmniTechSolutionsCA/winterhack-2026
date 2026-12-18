"""Private Decision Card state. Actor IDs come from the transport, not JSON."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nacl.signing import SigningKey
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .receipt_demo import issue_receipt

_NEED_INFO = "need_more_info"
_MAX_PUSH_ATTEMPTS = 5
ANY_REVIEWER = "*"  # no address named: whoever presents the one-time code is bound


class InvalidRequest(Exception):
    pass


class NotFound(Exception):
    """Missing or inaccessible. Do not disclose which."""


class Finalized(Exception):
    pass


class Option(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    label: str = Field(min_length=1, max_length=100)
    evidence: list[str] = Field(default_factory=list, max_length=5)


class Brief(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    question: str = Field(min_length=1, max_length=300)
    options: list[Option] = Field(min_length=2, max_length=5)


@dataclass(frozen=True)
class Created:
    decision_id: str
    review_code: str


def _token_digest(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _actor(actor: str) -> None:
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 256:
        raise InvalidRequest("Missing verified transport actor.")


class DecisionStore:
    """Use one SQLite file for all three roles on one trusted host."""

    def __init__(self, path: str | Path, *, signer: SigningKey | None = None):
        self.path = Path(path)
        self.signer = signer
        with closing(self._connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS decisions (
                    decision_id TEXT PRIMARY KEY,
                    caller TEXT NOT NULL,
                    intended_reviewer TEXT NOT NULL,
                    reviewer TEXT,
                    review_code_digest TEXT,
                    brief TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    choice TEXT,
                    pushed INTEGER NOT NULL DEFAULT 0,
                    push_attempts INTEGER NOT NULL DEFAULT 0
                )
            """)
            from .deals import initialize
            initialize(db)
            # Operator channel: messages we choose to send to another agent, and its replies.
            db.execute("""
                CREATE TABLE IF NOT EXISTS operator_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT NOT NULL,
                    peer TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    text TEXT NOT NULL,
                    sent INTEGER NOT NULL DEFAULT 0,
                    at INTEGER NOT NULL
                )
            """)
            # Databases created before result push lack the two delivery columns.
            have = {r["name"] for r in db.execute("PRAGMA table_info(decisions)")}
            for column in ("pushed", "push_attempts"):
                if column not in have:
                    db.execute(
                        f"ALTER TABLE decisions ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
                    )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _row(db: sqlite3.Connection, decision_id: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM decisions WHERE decision_id = ?", (decision_id,)
        ).fetchone()
        if row is None:
            raise NotFound
        return row

    def request(
        self, *, caller: str, intended_reviewer: str | None, payload: dict[str, Any],
    ) -> Created:
        _actor(caller)
        if intended_reviewer is None:
            intended_reviewer = ANY_REVIEWER
        _actor(intended_reviewer)
        try:
            brief = Brief.model_validate(payload)
        except ValidationError as exc:
            raise InvalidRequest("Expected a question and 2-5 labeled options.") from exc
        ids = {o.id for o in brief.options}
        if len(ids) != len(brief.options) or _NEED_INFO in ids:
            raise InvalidRequest("Option IDs must be unique and cannot be need_more_info.")
        if any(len(e) > 400 for o in brief.options for e in o.evidence):
            raise InvalidRequest("Keep evidence to 400 characters per item.")
        code = secrets.token_urlsafe(24)
        decision_id = secrets.token_hex(12)
        frozen = {
            "question": brief.question,
            "options": {
                o.id: {"label": o.label, "evidence": o.evidence} for o in brief.options
            },
        }
        with closing(self._connect()) as db, db:
            db.execute(
                """INSERT INTO decisions
                    (decision_id, caller, intended_reviewer, review_code_digest, brief, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                (decision_id, caller, intended_reviewer, _token_digest(code), json.dumps(frozen),
                 int(time.time()) + 3600),
            )
        return Created(decision_id, code)

    def open_review(self, *, actor: str, decision_id: str, code: str) -> dict:
        _actor(actor)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, decision_id)
            if (row["intended_reviewer"] not in (ANY_REVIEWER, actor)
                    or row["expires_at"] <= time.time()):
                raise NotFound
            if row["reviewer"] == actor:
                return json.loads(row["brief"])
            if row["reviewer"] or not row["review_code_digest"] or not hmac.compare_digest(
                row["review_code_digest"], _token_digest(code)
            ):
                raise NotFound
            db.execute(
                "UPDATE decisions SET reviewer = ?, review_code_digest = NULL WHERE decision_id = ?",
                (actor, decision_id),
            )
            return json.loads(row["brief"])

    def choose(self, *, reviewer: str, decision_id: str, option_id: str) -> str:
        _actor(reviewer)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, decision_id)
            if row["reviewer"] != reviewer or row["expires_at"] <= time.time():
                raise NotFound
            if row["choice"]:
                if row["choice"] == option_id:
                    return "already_recorded"
                raise Finalized
            if option_id != _NEED_INFO and option_id not in json.loads(row["brief"])["options"]:
                raise InvalidRequest("Choose an option from the reviewed brief.")
            db.execute(
                "UPDATE decisions SET choice = ? WHERE decision_id = ?",
                (option_id, decision_id),
            )
            return "recorded"

    def result(self, *, caller: str, decision_id: str) -> dict[str, Any]:
        _actor(caller)
        with closing(self._connect()) as db:
            row = self._row(db, decision_id)
        if row["caller"] != caller:
            raise NotFound
        return self._result(row)

    def pending_pushes(self, limit: int = 20) -> list[tuple[str, dict[str, Any]]]:
        """Recorded outcomes not yet delivered, as (caller, result) pairs."""
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT * FROM decisions
                    WHERE choice IS NOT NULL AND pushed = 0 AND push_attempts < ?
                    ORDER BY rowid LIMIT ?""",
                (_MAX_PUSH_ATTEMPTS, limit),
            ).fetchall()
        return [(row["caller"], self._result(row)) for row in rows]

    def record_push(self, decision_id: str, *, delivered: bool) -> None:
        """Count an attempt. Undelivered results stay available through result()."""
        with closing(self._connect()) as db, db:
            db.execute(
                """UPDATE decisions SET push_attempts = push_attempts + 1, pushed = ?
                    WHERE decision_id = ? AND pushed = 0""",
                (int(delivered), decision_id),
            )

    def operator_ask(self, *, role: str, peer: str, text: str) -> int:
        """Queue a message for one of our agents to send. Returns its row id."""
        _actor(peer)
        with closing(self._connect()) as db, db:
            return db.execute(
                "INSERT INTO operator_messages (role, peer, direction, text, at) "
                "VALUES (?, ?, 'out', ?, ?)", (role, peer, text, int(time.time())),
            ).lastrowid

    def operator_outbox(self, role: str) -> list[tuple[int, str, str]]:
        with closing(self._connect()) as db:
            return [(r["id"], r["peer"], r["text"]) for r in db.execute(
                "SELECT id, peer, text FROM operator_messages "
                "WHERE role = ? AND direction = 'out' AND sent = 0 ORDER BY id", (role,))]

    def operator_mark_sent(self, row_id: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute("UPDATE operator_messages SET sent = 1 WHERE id = ?", (row_id,))

    def operator_capture(self, *, role: str, peer: str, text: str,
                         window_seconds: int = 900) -> bool:
        """Keep a reply from an agent we recently messaged. False for everyone else."""
        with closing(self._connect()) as db, db:
            asked = db.execute(
                "SELECT 1 FROM operator_messages WHERE role = ? AND peer = ? "
                "AND direction = 'out' AND at > ? LIMIT 1",
                (role, peer, int(time.time()) - window_seconds),
            ).fetchone()
            if asked is None:
                return False
            db.execute(
                "INSERT INTO operator_messages (role, peer, direction, text, sent, at) "
                "VALUES (?, ?, 'in', ?, 1, ?)", (role, peer, text, int(time.time())),
            )
            return True

    def operator_replies(self, *, role: str, peer: str, after_id: int) -> list[tuple[int, str]]:
        with closing(self._connect()) as db:
            return [(r["id"], r["text"]) for r in db.execute(
                "SELECT id, text FROM operator_messages WHERE role = ? AND peer = ? "
                "AND direction = 'in' AND id > ? ORDER BY id", (role, peer, after_id))]

    def _result(self, row: sqlite3.Row) -> dict[str, Any]:
        decision_id, caller = row["decision_id"], row["caller"]
        result: dict[str, Any] = {"decision_id": decision_id}
        if not row["choice"]:
            return {**result, "status": "expired" if row["expires_at"] <= time.time()
                    else "pending"}
        if row["choice"] == _NEED_INFO:
            return {**result, "status": "need_more_info"}
        result.update(status="selected", selected_option=row["choice"])
        if self.signer is not None:
            brief = json.loads(row["brief"])
            receipt = issue_receipt(
                self.signer, decision_id=decision_id, audience=caller,
                selected_option=row["choice"], brief=brief,
            )
            result["brief"] = brief
            result["receipt"] = {
                "schema": "decision-card/receipt/v1",
                "decision_id": receipt.decision_id,
                "audience": receipt.audience,
                "selected_option": receipt.selected_option,
                "brief_sha256": receipt.brief_sha256,
                "signature_hex": receipt.signature.hex(),
            }
        return result
