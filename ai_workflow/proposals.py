"""Persist the exact parameter proposal approved by a Telegram user."""

from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
from sqlite3 import connect
from time import time
from typing import Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pybinbot import BotModel

from ai_workflow.config import DATABASE_PATH


APPROVAL_TIMEOUT_SECONDS = 15 * 60


@dataclass(frozen=True)
class ExpiredMessage:
    proposal_id: str
    chat_id: int
    message_id: int


class ExitParameters(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    stop_loss: float = Field(ge=0, le=100)
    trailing_profit: float = Field(ge=0, le=100)
    trailing_deviation: float = Field(ge=0, le=100)


class ExitProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(default_factory=lambda: uuid4().hex, pattern=r"^[a-f0-9]{32}$")
    bot_id: UUID
    symbol: str = Field(pattern=r"^[A-Za-z0-9]+$")
    before: ExitParameters
    after: ExitParameters
    created_at: float = Field(default_factory=time)
    expires_at: float

    @model_validator(mode="after")
    def validate_update(self) -> Self:
        if self.before == self.after:
            raise ValueError("A proposal must change at least one parameter")
        if not 0 < self.after.trailing_deviation < self.after.trailing_profit:
            raise ValueError(
                "Trailing deviation must be positive and below trailing profit"
            )
        if self.after.stop_loss <= 0:
            raise ValueError("The proposed stop loss must be positive")
        if self.expires_at <= self.created_at:
            raise ValueError("The proposal must expire after it is created")
        return self

    @property
    def changes(self) -> dict[str, float]:
        return {
            key: value
            for key, value in self.after.model_dump().items()
            if value != getattr(self.before, key)
        }


def exit_parameters(bot: BotModel) -> ExitParameters:
    return ExitParameters(
        stop_loss=bot.stop_loss,
        trailing_profit=bot.trailing_profit,
        trailing_deviation=bot.trailing_deviation,
    )


class ProposalStore:
    def __init__(self, path: Path = DATABASE_PATH) -> None:
        self.path = path
        with closing(connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS proposals (
                    id TEXT PRIMARY KEY,
                    bot_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER,
                    buttons_removed INTEGER NOT NULL DEFAULT 0,
                    decided_by INTEGER,
                    decided_at REAL,
                    error TEXT
                )
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(proposals)")}
            if "buttons_removed" not in columns:
                db.execute(
                    "ALTER TABLE proposals ADD COLUMN buttons_removed INTEGER NOT NULL DEFAULT 0"
                )
            db.execute(
                "CREATE INDEX IF NOT EXISTS ix_proposals_status_expiry ON proposals(status, expires_at)"
            )
            db.execute("""
                CREATE TABLE IF NOT EXISTS assessments (
                    id INTEGER PRIMARY KEY,
                    bot_id TEXT NOT NULL,
                    recorded_at REAL NOT NULL,
                    evidence TEXT NOT NULL,
                    decision TEXT NOT NULL
                )
            """)

    def record_assessment(self, bot_id: UUID, evidence: dict, decision: dict) -> None:
        now = time()
        with closing(connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO assessments (bot_id, recorded_at, evidence, decision) VALUES (?, ?, ?, ?)",
                (
                    str(bot_id),
                    now,
                    json.dumps(evidence, allow_nan=False),
                    json.dumps(decision, allow_nan=False),
                ),
            )
            db.execute(
                "DELETE FROM assessments WHERE recorded_at < ?", (now - 7 * 86400,)
            )

    def previous_decision(self, bot_id: UUID) -> dict | None:
        with closing(connect(self.path)) as db:
            row = db.execute(
                "SELECT decision FROM assessments WHERE bot_id = ? ORDER BY id DESC LIMIT 1",
                (str(bot_id),),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def supersede_pending(self, bot_id: UUID) -> None:
        with closing(connect(self.path)) as db, db:
            db.execute(
                "UPDATE proposals SET status = 'superseded' WHERE bot_id = ? AND status = 'pending'",
                (str(bot_id),),
            )

    def should_notify(self, proposal: ExitProposal, now: float) -> bool:
        with closing(connect(self.path)) as db:
            rows = db.execute(
                "SELECT payload, status, expires_at, decided_at FROM proposals WHERE bot_id = ?",
                (str(proposal.bot_id),),
            ).fetchall()
        for payload, status, expiry, decided_at in rows:
            if status == "applying" or status == "pending" and expiry > now:
                return (
                    False  # Wait for a decision/expiry or resolve an uncertain write.
                )
            prior = ExitProposal.model_validate_json(payload)
            same = prior.before == proposal.before and prior.after == proposal.after
            if same and (
                status == "denied"
                and decided_at is not None
                and now - decided_at < 3600
            ):
                return False
        return True

    def awaiting_response(self, bot_id: UUID, now: float) -> bool:
        with closing(connect(self.path)) as db:
            row = db.execute(
                "SELECT 1 FROM proposals WHERE bot_id = ? AND "
                "(status = 'applying' OR (status = 'pending' AND expires_at > ?)) LIMIT 1",
                (str(bot_id), now),
            ).fetchone()
        return row is not None

    def expired_messages(self, now: float) -> list[ExpiredMessage]:
        with closing(connect(self.path)) as db, db:
            db.execute(
                "UPDATE proposals SET status = 'expired' WHERE status = 'pending' AND expires_at <= ?",
                (now,),
            )
            rows = db.execute(
                "SELECT id, chat_id, message_id FROM proposals "
                "WHERE status = 'expired' AND buttons_removed = 0 AND message_id IS NOT NULL"
            ).fetchall()
        return [ExpiredMessage(*row) for row in rows]

    def mark_buttons_removed(self, proposal_id: str) -> None:
        with closing(connect(self.path)) as db, db:
            db.execute(
                "UPDATE proposals SET buttons_removed = 1 WHERE id = ?", (proposal_id,)
            )

    def recent_status(self) -> list[dict]:
        with closing(connect(self.path)) as db:
            rows = db.execute(
                "SELECT id, bot_id, status, expires_at FROM proposals ORDER BY rowid DESC LIMIT 10"
            ).fetchall()
        return [
            dict(zip(("id", "bot_id", "status", "expires_at"), row)) for row in rows
        ]

    def create(self, proposal: ExitProposal, chat_id: int) -> None:
        with closing(connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO proposals (id, bot_id, payload, status, expires_at, chat_id) "
                "VALUES (?, ?, ?, 'sending', ?, ?)",
                (
                    proposal.id,
                    str(proposal.bot_id),
                    proposal.model_dump_json(),
                    proposal.expires_at,
                    chat_id,
                ),
            )

    def attach_message(self, proposal: ExitProposal, message_id: int) -> None:
        with closing(connect(self.path)) as db, db:
            db.execute(
                "UPDATE proposals SET status = 'expired' "
                "WHERE bot_id = ? AND id != ? AND status = 'pending' AND expires_at <= ?",
                (str(proposal.bot_id), proposal.id, time()),
            )
            db.execute(
                "UPDATE proposals SET status = 'superseded' "
                "WHERE bot_id = ? AND id != ? AND status = 'pending'",
                (str(proposal.bot_id), proposal.id),
            )
            db.execute(
                "UPDATE proposals SET status = 'pending', message_id = ?, payload = ?, expires_at = ? "
                "WHERE id = ? AND status = 'sending'",
                (
                    message_id,
                    proposal.model_dump_json(),
                    proposal.expires_at,
                    proposal.id,
                ),
            )

    def decide(
        self,
        proposal_id: str,
        *,
        approve: bool,
        chat_id: int,
        message_id: int,
        user_id: int,
        now: float,
    ) -> ExitProposal | None:
        with closing(connect(self.path)) as db, db:
            db.execute(
                "UPDATE proposals SET status = 'expired' "
                "WHERE id = ? AND status = 'pending' AND expires_at <= ?",
                (proposal_id, now),
            )
            result = db.execute(
                "UPDATE proposals SET status = ?, decided_by = ?, decided_at = ? "
                "WHERE id = ? AND status = 'pending' AND expires_at > ? "
                "AND chat_id = ? AND message_id = ?",
                (
                    "applying" if approve else "denied",
                    user_id,
                    now,
                    proposal_id,
                    now,
                    chat_id,
                    message_id,
                ),
            )
            if result.rowcount != 1:
                return None
            payload = db.execute(
                "SELECT payload FROM proposals WHERE id = ?", (proposal_id,)
            ).fetchone()[0]
        return ExitProposal.model_validate_json(payload)

    def finish(
        self, proposal_id: str, *, applied: bool, error: str | None = None
    ) -> None:
        with closing(connect(self.path)) as db, db:
            db.execute(
                "UPDATE proposals SET status = ?, error = ? "
                "WHERE id = ? AND status IN ('sending', 'applying')",
                ("applied" if applied else "failed", error, proposal_id),
            )
