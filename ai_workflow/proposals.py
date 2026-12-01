"""Persist the exact parameter proposal approved by a Telegram user."""

from contextlib import closing
from pathlib import Path
from sqlite3 import connect
from time import time
from typing import Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pybinbot import BotModel

from ai_workflow.config import DATABASE_PATH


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
                    decided_by INTEGER,
                    decided_at REAL,
                    error TEXT
                )
            """)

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
                "UPDATE proposals SET status = 'superseded' "
                "WHERE bot_id = ? AND id != ? AND status = 'pending'",
                (str(proposal.bot_id), proposal.id),
            )
            db.execute(
                "UPDATE proposals SET status = 'pending', message_id = ? "
                "WHERE id = ? AND status = 'sending'",
                (message_id, proposal.id),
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
