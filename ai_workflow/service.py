"""Run the local worker independently of a Codex/Claude chat on macOS."""

import os
import plistlib
import re
import shutil
import subprocess
import sys

from ai_workflow.config import WORKFLOW_DIR


LABEL = "in.binbot.exit-params"
PLIST = WORKFLOW_DIR / "worker.plist"
LOG = WORKFLOW_DIR / "worker.log"


def service_status() -> dict:
    if sys.platform != "darwin":
        return {"installed": False, "running": False, "mode": "foreground-only"}
    result = subprocess.run(
        ["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    pid = re.search(r"\bpid = (\d+)", result.stdout)
    return {
        "installed": result.returncode == 0,
        "running": "state = running" in result.stdout,
        "pid": int(pid.group(1)) if pid else None,
        "log": str(LOG),
    }


def start_service() -> dict:
    if sys.platform != "darwin":
        raise RuntimeError("Use 'run' in the foreground on this platform")
    status = service_status()
    if status["running"]:
        return status
    if status["installed"]:
        stop_service()
    if shutil.which("codex") is None:
        raise RuntimeError("Codex CLI is not installed")
    environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if os.environ.get("CODEX_HOME"):
        environment["CODEX_HOME"] = os.environ["CODEX_HOME"]
    payload = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "ai_workflow.main", "run"],
        "WorkingDirectory": str(WORKFLOW_DIR.parent),
        "EnvironmentVariables": environment,
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
        "RunAtLoad": True,
        "KeepAlive": False,
    }
    with PLIST.open("wb") as stream:
        plistlib.dump(payload, stream)
    result = subprocess.run(
        ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(PLIST)],
        capture_output=True,
        timeout=10,
    )
    if result.returncode:
        raise RuntimeError(
            f"launchctl could not start the worker (exit {result.returncode})"
        )
    return service_status()


def stop_service() -> None:
    if sys.platform != "darwin":
        raise RuntimeError("Stop the foreground worker with Ctrl+C")
    if not service_status()["installed"]:
        return
    result = subprocess.run(
        ["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"],
        capture_output=True,
        timeout=10,
    )
    if result.returncode:
        raise RuntimeError(
            f"launchctl could not stop the worker (exit {result.returncode})"
        )
