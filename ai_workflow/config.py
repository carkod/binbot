"""Local workflow configuration; credentials never belong in model input."""

from dataclasses import dataclass, field
from os import environ
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values


WORKFLOW_DIR = Path(__file__).resolve().parent
DATABASE_PATH = WORKFLOW_DIR / "state.sqlite3"


@dataclass(frozen=True)
class WorkflowConfig:
    api_base_url: str
    api_token: str = field(repr=False)
    terminal_url: str
    telegram_token: str = field(repr=False)
    chat_id: int
    approver_id: int
    codex_model: str | None = None
    codex_timeout: int = 120
    interval_seconds: int = 900


def load_config(*, include_environment: bool = True) -> WorkflowConfig:
    values: dict[str, str] = {}
    for path in (
        Path.home() / "binquant/.env",
        Path.home() / "binquant/.env.local",
        WORKFLOW_DIR.parent / ".env",
        WORKFLOW_DIR.parent / ".env.local",
        WORKFLOW_DIR / ".env",
    ):
        values.update(
            {
                key: value
                for key, value in dotenv_values(path).items()
                if value is not None
            }
        )
    if include_environment:
        values.update(environ)
    required = (
        "BINBOT_TERMINAL_API_BASE_URL",
        "BINBOT_TERMINAL_API_TOKEN",
        "TELEGRAM_BOT_KEY",
        "TELEGRAM_USER_ID",
    )
    missing = [key for key in required if not values.get(key)]
    if missing:
        raise ValueError(f"Missing configuration: {', '.join(missing)}")
    api_url = values["BINBOT_TERMINAL_API_BASE_URL"].rstrip("/")
    parsed = urlsplit(api_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("BINBOT_TERMINAL_API_BASE_URL must be an HTTP(S) URL")
    terminal_url = values.get("BINBOT_TERMINAL_URL") or api_url.removesuffix("/api")
    parsed_terminal = urlsplit(terminal_url)
    if parsed_terminal.scheme not in {"http", "https"} or not parsed_terminal.netloc:
        raise ValueError("BINBOT_TERMINAL_URL must be an HTTP(S) URL")
    chat_id = int(values["TELEGRAM_USER_ID"])
    approver = values.get("AI_WORKFLOW_TELEGRAM_APPROVER_ID")
    if not approver and chat_id <= 0:
        raise ValueError("Group chats require AI_WORKFLOW_TELEGRAM_APPROVER_ID")
    approver_id = int(approver) if approver else chat_id
    if approver_id <= 0:
        raise ValueError("The Telegram approver must be a positive user ID")
    codex_timeout = int(values.get("AI_WORKFLOW_CODEX_TIMEOUT", "120"))
    if not 1 <= codex_timeout <= 600:
        raise ValueError("AI_WORKFLOW_CODEX_TIMEOUT must be between 1 and 600 seconds")
    return WorkflowConfig(
        api_base_url=api_url,
        api_token=values["BINBOT_TERMINAL_API_TOKEN"],
        terminal_url=terminal_url.rstrip("/"),
        telegram_token=values["TELEGRAM_BOT_KEY"],
        chat_id=chat_id,
        approver_id=approver_id,
        codex_model=values.get("AI_WORKFLOW_CODEX_MODEL") or None,
        codex_timeout=codex_timeout,
        interval_seconds=900,
    )
