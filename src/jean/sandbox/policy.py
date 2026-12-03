from __future__ import annotations

import json
import logging
import sys
from dataclasses import dataclass
from pathlib import Path

from jean.config import Settings
from jean.sandbox.landlock import abi_version
from jean.sandbox.launch import POLICY_ENV

logger = logging.getLogger("jean.sandbox")


@dataclass(frozen=True)
class Sandbox:
    """How the SDK must start the CLI so that the agent is confined."""

    cli_path: str
    env: dict[str, str]


def workspaces(settings: Settings) -> Path:
    return settings.home / "workspaces"


def agent_home(settings: Settings) -> Path:
    """The agent's own $HOME. Not jean's: that holds the package caches its MCP servers
    run from, and the parsed approver list."""
    return settings.home / "agent-home"


def claude_config_dir() -> Path:
    """Unchanged from where the CLI already writes, because LocalTranscripts reads it."""
    return Path.home() / ".claude"


def agent_dirs(settings: Settings) -> tuple[Path, ...]:
    """Where the agent keeps files, and so the only places jean may take one from."""
    return (workspaces(settings), agent_home(settings), Path("/tmp"))


def _memory_is_private() -> bool:
    """Whether a process is kept out of its parent's memory. The shell is the CLI's child
    and shares its sandbox, so Landlock does not separate those two; Yama does."""
    try:
        return int(Path("/proc/sys/kernel/yama/ptrace_scope").read_text()) >= 1
    except (OSError, ValueError):
        return False


def build_sandbox(settings: Settings) -> Sandbox | None:
    """None when confinement is off. Raises when it is on and cannot be enforced: an
    agent that quietly runs unconfined is the failure this exists to prevent."""
    if not settings.sandbox:
        logger.warning("sandbox OFF: the agent can read every credential jean holds")
        return None
    if sys.platform != "linux":
        logger.warning("sandbox OFF: it needs Linux. Fine for development, not for production")
        return None
    if abi_version() < 1:
        raise RuntimeError(
            "this kernel has no Landlock, so the agent cannot be kept away from jean's "
            "credentials. Use a kernel that has it, or accept that with JEAN_SANDBOX=false."
        )
    if settings.anthropic_api_key:
        logger.warning(
            "sandbox: ANTHROPIC_API_KEY is still visible to the agent (the CLI takes it only "
            "from its environment). CLAUDE_CODE_OAUTH_TOKEN is not."
        )
    if not _memory_is_private():
        logger.warning(
            "sandbox: kernel.yama.ptrace_scope is 0 or absent, so the agent's shell can read "
            "the CLI's memory and find the Claude token there. Set it to 1 on the host."
        )
    config_dir = claude_config_dir()
    for directory in (workspaces(settings), agent_home(settings), config_dir):
        directory.mkdir(parents=True, exist_ok=True)
    policy = {
        "home": str(agent_home(settings)),
        "config_dir": str(config_dir),
        "read": [str(settings.marketplace_cache_dir)],
        "write": [str(workspaces(settings)), str(agent_home(settings)), str(config_dir)],
        "env": list(settings.agent_env),
    }
    logger.info("sandbox ON: the agent runs without jean's credentials")
    return Sandbox(
        cli_path=str(Path(sys.executable).parent / "jean-cli"),
        env={POLICY_ENV: json.dumps(policy)},
    )
