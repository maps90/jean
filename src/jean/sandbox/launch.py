"""`jean-cli`: what the SDK starts instead of the claude CLI.

It drops everything the agent must not have, then becomes the CLI. Wrapping the CLI
rather than its shell is deliberate: Read and Grep run inside the CLI process, so a
restricted shell alone would leave `Read /etc/<mounted secret>` working.

Imports nothing from jean's runtime: it runs once per session and must start fast.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from jean.sandbox.landlock import restrict

POLICY_ENV = "JEAN_SANDBOX_POLICY"

# Allowlisted, never denylisted: a deployment adds credentials without telling jean.
_ENV_NAMES = frozenset(
    [
        "PATH",
        "LANG",
        "LANGUAGE",
        "TZ",
        "TERM",
        "USER",
        "LOGNAME",
        "SHELL",
        "PWD",
        "TMPDIR",
        "NODE_PATH",
        "NPM_CONFIG_PREFIX",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    ]
)
_ENV_PREFIXES = ("LC_", "CLAUDE_", "ANTHROPIC_")
_CREDENTIAL = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIALS?|HEADERS)$")

# Readable system trees. /etc is handled separately, and /var, /run, /home and /root are
# left out: that is where secrets get mounted and where jean keeps its own state.
_SYSTEM_READ = [
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib32",
    "/lib64",
    "/opt",
    "/app",
    "/proc",
    "/sys",
    "/var/cache/fontconfig",
]
# Bind-mounted by the container runtime, so the same-device rule below would drop them.
_ETC_RUNTIME_FILES = ("/etc/resolv.conf", "/etc/hosts", "/etc/hostname")


def clean_env(env: Mapping[str, str], *, extra: list[str]) -> dict[str, str]:
    """The variables the agent may see. `extra` is the operator naming one on purpose."""
    return {
        name: value
        for name, value in env.items()
        if name in extra
        or name in _ENV_NAMES
        or (name.startswith(_ENV_PREFIXES) and not _CREDENTIAL.search(name))
    }


def etc_paths(etc: str = "/etc") -> list[str]:
    """/etc without anything mounted into it. Secrets and config maps arrive as their
    own mounts (a different device), so this holds for mounts nobody told jean about."""
    device = os.stat(etc).st_dev
    paths = []
    for entry in os.scandir(etc):
        try:
            if entry.stat().st_dev == device:
                paths.append(entry.path)
        except OSError:
            continue  # a dangling symlink
    return [*paths, *_ETC_RUNTIME_FILES]


def _bundled_cli() -> str:
    # find_spec, not import: the SDK takes long enough to import to notice.
    spec = importlib.util.find_spec("claude_agent_sdk")
    for root in (spec.submodule_search_locations if spec else None) or []:
        cli = Path(root) / "_bundled" / "claude"
        if cli.is_file():
            return str(cli)
    raise SystemExit("jean-cli: the claude CLI bundled with claude-agent-sdk is missing")


def _through_a_pipe(secret: str) -> int:
    """A descriptor holding `secret`, good for one read. The CLI drains it at startup,
    so unlike an env var there is nothing left for the agent's commands to find."""
    reader, writer = os.pipe()
    os.write(writer, secret.encode())
    os.close(writer)
    os.set_inheritable(reader, True)
    return reader


def main() -> None:
    cli, args = _bundled_cli(), sys.argv[1:]
    raw_policy = os.environ.get(POLICY_ENV)
    if raw_policy is None:
        if args != ["-v"]:  # the SDK's version probe, which gets no options
            raise SystemExit(f"jean-cli: {POLICY_ENV} is not set; refusing to run unrestricted")
        os.execve(cli, [cli, *args], clean_env(os.environ, extra=[]))

    policy = json.loads(raw_policy)
    env = clean_env(os.environ, extra=policy["env"])
    env["HOME"] = policy["home"]
    env["CLAUDE_CONFIG_DIR"] = policy["config_dir"]
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    oauth = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if api_key:
        # The CLI accepts an API key only from its environment, where the agent can see
        # it. server.py warns about this at boot.
        env["ANTHROPIC_API_KEY"] = api_key
    elif oauth:
        env["CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"] = str(_through_a_pipe(oauth))

    restrict(
        read=[*_SYSTEM_READ, *etc_paths(), *policy["read"]],
        write=["/dev", "/tmp", *policy["write"]],
    )
    os.execve(cli, [cli, *args], env)


if __name__ == "__main__":
    main()
