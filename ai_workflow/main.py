"""Local Codex exit assessments and Telegram approval of production updates."""

import argparse
import asyncio
from contextlib import contextmanager
from fcntl import LOCK_EX, LOCK_NB, flock
import logging
import json
import shutil
import subprocess
import signal
from time import time
from typing import Iterator
from uuid import UUID

from telegram import Bot
from telegram.error import TelegramError
from telegram.ext import Application, ApplicationBuilder, CallbackQueryHandler

from ai_workflow.config import WORKFLOW_DIR, WorkflowConfig, load_config
from ai_workflow.production import ProductionApi, validate_manual_bot
from ai_workflow.proposals import (
    APPROVAL_TIMEOUT_SECONDS,
    ExitParameters,
    ExitProposal,
    ProposalStore,
    exit_parameters,
)
from ai_workflow.telegram import (
    CALLBACK_PATTERN,
    ApprovalHandler,
    log_telegram_error,
    send_proposal,
    maintain_proposals,
)
from ai_workflow.service import service_status, start_service, stop_service
from ai_workflow.worker import assessment_cycle, run_assessments


@contextmanager
def listener_lock() -> Iterator[None]:
    with (WORKFLOW_DIR / "listener.lock").open("w") as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("The approval listener is already running") from None
        yield


async def check_telegram(config: WorkflowConfig) -> None:
    async with Bot(config.telegram_token) as bot:
        info = await bot.get_webhook_info()
        if info.url:
            raise RuntimeError(
                "This Telegram bot already has a webhook; use a separate bot"
            )


async def propose(config: WorkflowConfig, args: argparse.Namespace) -> None:
    api = ProductionApi(config)
    bot = await asyncio.to_thread(api.get_bot, args.bot_id)
    validate_manual_bot(bot)
    before = exit_parameters(bot)
    values = before.model_dump()
    values.update(
        {key: getattr(args, key) for key in values if getattr(args, key) is not None}
    )
    now = time()
    proposal = ExitProposal(
        bot_id=bot.id,
        symbol=bot.pair,
        before=before,
        after=ExitParameters.model_validate(values),
        created_at=now,
        expires_at=now + APPROVAL_TIMEOUT_SECONDS,
    )
    async with Bot(config.telegram_token) as telegram_bot:
        await send_proposal(telegram_bot, config, ProposalStore(), proposal)
    print(f"Proposal sent: {proposal.id}")


def check_codex() -> None:
    binary = shutil.which("codex")
    if binary is None:
        raise RuntimeError("Codex CLI is not installed")
    result = subprocess.run(
        [binary, "login", "status"], capture_output=True, timeout=10
    )
    if result.returncode:
        raise RuntimeError("Run 'codex login' before starting the workflow")


class WorkflowRuntime:
    def __init__(
        self,
        config: WorkflowConfig,
        api: ProductionApi,
        store: ProposalStore,
        *,
        assessments: bool = True,
    ) -> None:
        self.config = config
        self.api = api
        self.store = store
        self.task: asyncio.Task | None = None
        self.maintenance_task: asyncio.Task | None = None
        self.assessments = assessments

    async def start(self, application: Application) -> None:
        self.maintenance_task = asyncio.create_task(
            maintain_proposals(application.bot, self.store)
        )
        if self.assessments:
            self.task = asyncio.create_task(
                run_assessments(self.config, self.api, self.store, application.bot)
            )

    async def stop(self, application: Application) -> None:
        tasks = [
            task for task in (self.task, self.maintenance_task) if task is not None
        ]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass

    def request_stop(self, application: Application) -> None:
        # Cancel an active Codex child before waiting for any approval API call.
        for task in (self.task, self.maintenance_task):
            if task is not None:
                task.cancel()
        application.stop_running()


def run_worker(config: WorkflowConfig, *, assessments: bool) -> None:
    api = ProductionApi(config)
    if assessments:
        check_codex()
        api.check_market_endpoint()
    with listener_lock(), asyncio.Runner() as runner:
        runner.run(check_telegram(config))
        store = ProposalStore()
        handler = ApprovalHandler(config, store, api)
        runtime = WorkflowRuntime(config, api, store, assessments=assessments)
        builder = (
            ApplicationBuilder()
            .token(config.telegram_token)
            .post_init(runtime.start)
            .post_stop(runtime.stop)
        )
        application = builder.build()
        application.add_handler(
            CallbackQueryHandler(handler.handle, pattern=CALLBACK_PATTERN)
        )
        application.add_error_handler(log_telegram_error)
        for stop_signal in (signal.SIGINT, signal.SIGTERM, signal.SIGABRT):
            runner.get_loop().add_signal_handler(
                stop_signal, runtime.request_stop, application
            )
        application.run_polling(
            allowed_updates=["callback_query"],
            close_loop=False,
            stop_signals=None,
        )


async def run_once(config: WorkflowConfig, args: argparse.Namespace) -> None:
    api = ProductionApi(config)
    check_codex()
    await asyncio.to_thread(api.check_market_endpoint)
    store = ProposalStore()
    if args.notify:
        async with Bot(config.telegram_token) as bot:
            result = await assessment_cycle(
                config, api, store, bot, notify=True, symbol=args.symbol
            )
    else:
        result = await assessment_cycle(
            config, api, store, None, notify=False, symbol=args.symbol
        )
    print(json.dumps(result, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, help_text in (
        ("start", "Start the persistent local macOS worker"),
        ("stop", "Stop the background worker"),
        ("status", "Show worker and recent proposal state"),
        ("run", "Run assessments every 15 minutes with approval listening"),
    ):
        commands.add_parser(command, help=help_text)
    once = commands.add_parser(
        "once", help="Assess active bots once; no Telegram messages by default"
    )
    once.add_argument("--symbol", type=str)
    once.add_argument(
        "--notify", action="store_true", help="Send proposals to Telegram for approval"
    )
    commands.add_parser(
        "listen", help="Receive approvals and apply them through production API"
    )
    proposal_command = commands.add_parser(
        "propose", help="Send a proposal for one active terminal bot"
    )
    proposal_command.add_argument("--bot-id", type=UUID, required=True)
    for field in ExitParameters.model_fields:
        proposal_command.add_argument(f"--{field.replace('_', '-')}", type=float)
    args = parser.parse_args()
    if args.command == "stop":
        stop_service()
        print("Worker stopped.")
        return
    if args.command == "status":
        from ai_workflow.config import DATABASE_PATH

        status = service_status()
        status["proposals"] = (
            ProposalStore().recent_status() if DATABASE_PATH.exists() else []
        )
        print(json.dumps(status, indent=2))
        return
    config = load_config()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # HTTP client info logs can contain the Telegram token as part of the URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    if args.command == "propose":
        asyncio.run(propose(config, args))
        return
    if args.command == "start":
        if service_status()["running"]:
            print(json.dumps(service_status(), indent=2))
            return
        if config != load_config(include_environment=False):
            raise RuntimeError(
                "Background jobs read env files. Put shell overrides in ai_workflow/.env or use 'run'."
            )
        check_codex()
        ProductionApi(config).check_market_endpoint()
        asyncio.run(check_telegram(config))
        print(json.dumps(start_service(), indent=2))
    elif args.command == "once":
        asyncio.run(run_once(config, args))
    else:
        run_worker(config, assessments=args.command == "run")


if __name__ == "__main__":
    try:
        main()
    except TelegramError as error:
        raise SystemExit(f"Telegram request failed ({type(error).__name__})") from None
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
