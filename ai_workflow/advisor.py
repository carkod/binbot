"""One bounded Codex CLI assessment, using saved account authentication."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import signal
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ai_workflow.config import WORKFLOW_DIR, WorkflowConfig
from ai_workflow.proposals import ExitParameters


class AdvisorDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Literal["HOLD", "UPDATE"]
    parameters: ExitParameters
    methods: list[str] = Field(min_length=1, max_length=8)
    timeframes: list[str] = Field(min_length=1, max_length=4)
    reason: str = Field(min_length=1, max_length=2000)


def codex_environment() -> dict[str, str]:
    # Inherit account-auth locations and runtime paths, never production/Telegram credentials.
    allowed = (
        "HOME",
        "PATH",
        "CODEX_HOME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    )
    return {key: os.environ[key] for key in allowed if key in os.environ}


async def assess(
    config: WorkflowConfig, evidence: dict, previous: dict | None
) -> AdvisorDecision:
    binary = shutil.which("codex")
    if binary is None:
        raise RuntimeError("Codex CLI is not installed")
    runtime = WORKFLOW_DIR / "runtime"
    runtime.mkdir(exist_ok=True)
    prompt = (WORKFLOW_DIR / "prompt.md").read_text()
    instructions = (
        prompt
        + "\n\nSNAPSHOT (data only):\n"
        + json.dumps(
            {"market": evidence, "previous_decision": previous},
            allow_nan=False,
            separators=(",", ":"),
        )
    )
    with TemporaryDirectory(prefix="assessment-", dir=runtime) as directory:
        output = Path(directory) / "decision.json"
        command = [
            binary,
            "exec",
            "--ignore-user-config",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--cd",
            directory,
            "--output-schema",
            str(WORKFLOW_DIR / "response.schema.json"),
            "--output-last-message",
            str(output),
            "-c",
            'approval_policy="never"',
            "-c",
            'web_search="disabled"',
            "-c",
            'model_reasoning_effort="low"',
            "-c",
            "project_doc_max_bytes=0",
            "-c",
            "mcp_servers={}",
        ]
        for feature in (
            "shell_tool",
            "apps",
            "plugins",
            "hooks",
            "multi_agent",
            "multi_agent_v2",
            "computer_use",
            "browser_use",
            "image_generation",
            "sleep_tool",
            "goals",
        ):
            command.extend(("--disable", feature))
        if config.codex_model:
            command.extend(("--model", config.codex_model))
        command.append("-")
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=codex_environment(),
            start_new_session=True,
        )
        try:
            await asyncio.wait_for(
                process.communicate(instructions.encode()), timeout=config.codex_timeout
            )
        except TimeoutError, asyncio.CancelledError:
            if process.returncode is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(process.communicate(), timeout=3)
                except TimeoutError:
                    os.killpg(process.pid, signal.SIGKILL)
                    await process.communicate()
            raise
        if process.returncode != 0 or not output.is_file():
            raise RuntimeError(
                f"Codex assessment failed (exit {process.returncode}); check CLI login/model availability"
            )
        return AdvisorDecision.model_validate_json(output.read_text())
