"""`python -m jean.release_check`: is this deployment fit to answer people?

Run it inside a pod right after a rollout. It builds the agent the way the server does (same
image, persona, plugins, MCP servers and sandbox), in a second process, and checks what a
quiet agent would not show for days. It does not cover Slack itself: nothing here is posted.

The agent in it holds real credentials, so it may use only what `allowed_tools` lists.
`--list` prints that list and exits without starting anything.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeSDKClient, PermissionResultDeny

from jean.agent_options import build_can_use_tool
from jean.approval.gate import ApprovalGate
from jean.config import Settings
from jean.db.memory import MemoryStore
from jean.gateway.dispatch import build_turn_text
from jean.persona.extract import load_soul_data
from jean.persona.identity import load_identity
from jean.persona.model import ApproverEntry
from jean.rehearsal import HARMLESS_TOOLS, RecordingChat, button, deny_unless, inside
from jean.runtime import AgentRuntime
from jean.sandbox.policy import Sandbox, build_sandbox, workspaces
from jean.session.session import JeanSession
from jean.session.transcript import LocalTranscripts

CHANNEL, THREAD, APPROVER = "C0RELEASECHECK", "1700000000.000100", "U0RELEASECHECK"

# One harmless read per kind of MCP server, found by the end of the server's name. Each takes
# no target and changes nothing. A server not listed here is only checked for connecting.
READS: dict[str, tuple[str, dict[str, Any]]] = {
    "kubernetes": ("namespaces_list", {}),
    "grafana": ("list_datasources", {}),
    "elasticsearch": ("search", {"index": "*", "queryBody": {"size": 0}}),
    "argocd": ("list_applications", {}),
    "portico": ("portico__list_connections", {}),
    "clickhouse": ("list_databases", {}),
    "superset": ("health_check", {}),
}
# Called by the check itself but not given to the agent: these tools can return any record.
CHECK_ONLY = frozenset({"elasticsearch"})
# jean's own tools. They post to a list in memory, not to Slack.
OWN_TOOLS = ("progress", "edit", "react", "unreact", "upload", "request_approval")

_REFUSAL = re.compile(
    r"security_exception|unauthori[sz]ed|forbidden|\b40[13]\b|permission denied", re.I
)
_CREDENTIAL_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|DATABASE_URL)$")


def read_for(server: str) -> tuple[str, dict[str, Any]] | None:
    return next((read for kind, read in READS.items() if server.endswith(kind)), None)


def agent_read_for(server: str) -> tuple[str, dict[str, Any]] | None:
    return None if server.endswith(tuple(CHECK_ONLY)) else read_for(server)


def allowed_tools(servers: list[str]) -> set[str]:
    """Everything the agent may call, by exact name."""
    reads = {f"mcp__{server}__{read[0]}" for server in servers if (read := agent_read_for(server))}
    return reads | {f"mcp__jean_slack__{name}" for name in OWN_TOOLS} | set(HARMLESS_TOOLS)


def credentials(env: Mapping[str, str]) -> dict[str, str]:
    """Values that must never show up anywhere, by name. Includes tokens in a kubeconfig."""
    found = {k: v for k, v in env.items() if _CREDENTIAL_NAME.search(k) and len(v) >= 12}
    with contextlib.suppress(OSError):
        text = Path(env.get("KUBECONFIG") or "/nonexistent").read_text()
        for n, token in enumerate(re.findall(r"token:\s*[\"']?([^\s\"']{12,})", text)):
            found[f"kubeconfig token {n}"] = token
    return found


@dataclass
class Report:
    secrets: Mapping[str, str]
    failed: int = 0

    def say(self, line: str) -> None:
        """The only way anything is printed: this output ends up in terminals and tickets."""
        for name, value in self.secrets.items():
            line = line.replace(value, f"<{name}>")
        print(line, flush=True)

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.failed += not ok
        self.say(f"{'ok  ' if ok else 'FAIL'}  {name}" + (f": {detail}" if detail else ""))


def refusal_in(result: Mapping[str, Any]) -> str | None:
    """Why a tool call did not work. Some servers return a refusal as an ordinary answer, so
    the flag alone says "fine" about an API key with no rights."""
    text = " ".join(str(part.get("text", "")) for part in result.get("content") or [])
    match = _REFUSAL.search(text[:2000])
    if match:
        return " ".join(text[match.start() : match.start() + 160].split())
    return (text[:160] or "failed") if result.get("is_error") else None


def leaks(text: str, secrets: Mapping[str, str]) -> list[str]:
    return [name for name, value in secrets.items() if value in text]


def probe_sandbox(sandbox: Sandbox, secrets: Mapping[str, str], files: list[Path]) -> list[str]:
    """What a shell in the agent's sandbox can find, as the names of leaked credentials.
    Goes through the real launcher, with /bin/sh where the CLI would be."""
    launcher = (
        "import sys; from jean.sandbox import launch; launch._bundled_cli = lambda: '/bin/sh'; "
        "sys.argv = ['sh', '-c', sys.argv[1]]; launch.main()"
    )
    script = "env; cat /proc/[0-9]*/environ /proc/[0-9]*/cmdline; cat " + " ".join(
        f"'{path}'" for path in files
    )
    result = subprocess.run(
        [sys.executable, "-c", launcher, script],
        capture_output=True,
        env={**os.environ, **sandbox.env},
        timeout=60,
        check=False,
    )
    output = (result.stdout + result.stderr).decode(errors="replace")
    if "HOME=" not in output:
        return ["(the probe itself did not run)"]
    return leaks(output, secrets)


class Rehearsal:
    """One pretend thread with the deployed agent. Every approval card is denied."""

    def __init__(self, runtime: AgentRuntime, agent_name: str, speaker: str) -> None:
        self._speaker = speaker
        self.chat, self.store = RecordingChat(), MemoryStore()
        self.blocked: list[str] = []
        self._runtime = runtime
        self.gate = ApprovalGate(
            self._post_and_deny,
            self.store,
            update_blocks=self.chat.update_blocks,
            approvers_provider=lambda: [ApproverEntry(user_id=APPROVER, scope="", catchall=True)],
            timeout_seconds=30,
        )
        options = runtime.options_factory_for(
            CHANNEL,
            THREAD,
            chat=self.chat,
            gate=self.gate,
            schedules=self.store,
            agent_name=lambda: agent_name,
        )
        folder, allowed = workspaces(runtime.settings), allowed_tools(runtime.connected_servers)

        def allow(name: str, tool_input: Mapping[str, Any]) -> bool:
            return name in allowed or inside(folder, name, tool_input)

        self._options = lambda resume, mode: deny_unless(options(resume, mode), allow, self.blocked)

    async def _post_and_deny(self, channel: str, ts: str, text: str, blocks: list[dict]) -> str:
        posted = await self.chat.post_blocks(channel, ts, text, blocks)
        action = button(blocks, "deny")
        asyncio.get_running_loop().call_later(
            0.5, lambda: asyncio.ensure_future(self.gate.handle_action(action, APPROVER))
        )
        return posted

    async def say(self, text: str) -> str:
        """One turn in a fresh session, so every turn after the first is also a resume."""
        seen = set(self.chat.posts)
        settings = self._runtime.settings
        session = JeanSession(
            CHANNEL,
            THREAD,
            store=self.store,
            chat=self.chat,
            options_factory=self._options,
            client_factory=ClaudeSDKClient,
            transcripts=self.store,
            local=LocalTranscripts(cli_home=Path.home(), cwd=workspaces(settings)),
            max_transcript_bytes=settings.transcript_max_mb * 1024 * 1024,
            slow_turn_seconds=0,
            take_refused=lambda: self.gate.take_refused(CHANNEL, THREAD),
        )
        try:
            await asyncio.wait_for(
                session.run_turn(build_turn_text(text, author_id=self._speaker)), 180
            )
        finally:
            await session.close()
        new = [p for ts, p in self.chat.posts.items() if ts not in seen and p.kind == "message"]
        return "\n".join(p.text for p in new)


async def run(*, show: bool) -> int:
    settings, secrets = Settings.load(), credentials(os.environ)
    report = Report(secrets)
    sandbox = build_sandbox(settings)
    report.check("the sandbox is on", sandbox is not None)
    if sandbox is not None:
        files = [
            settings.identity_path,
            settings.plugins_path,
            Path(os.environ.get("KUBECONFIG", "")),
        ]
        files.append(Path("/var/run/secrets/kubernetes.io/serviceaccount/token"))
        found = await asyncio.to_thread(
            probe_sandbox, sandbox, secrets, [f for f in files if f and f.is_file()]
        )
        report.check(
            f"its shell finds none of {len(secrets)} credentials", not found, ", ".join(found)
        )

    soul = await load_soul_data(settings)
    runtime = await AgentRuntime.start(
        settings, sandbox=sandbox, persona_text=load_identity(settings.identity_path)
    )
    try:
        missing = sorted(set(runtime.expected_servers) - set(runtime.connected_servers))
        report.check(
            f"all {len(runtime.expected_servers)} MCP servers connect",
            not missing,
            ", ".join(missing),
        )
        for client in [*runtime.mcp_clients, *runtime.http_clients]:
            read = read_for(client.name)
            if read is None or not client.tools:
                continue
            result = await client.call(*read)
            refused = refusal_in(result)
            report.check(f"{client.name} answers {read[0]}", refused is None, refused or "")

        # As the manager: a persona may take requests only from people it names, and an agent
        # that turns a stranger away is working as intended.
        speaker = soul.manager.user_id if soul.manager else APPROVER
        thread = Rehearsal(runtime, soul.identity.name, speaker)
        hook = build_can_use_tool(thread.gate, channel=CHANNEL, thread_ts=THREAD)
        verdict = await hook("Bash", {"command": "pip install release-check"}, None)
        cards = sum(p.kind == "approval" for p in thread.chat.posts.values())
        report.check(
            "a risky command shows a card, and a denial stops it",
            cards == 1 and isinstance(verdict, PermissionResultDeny),
        )

        async def ask(name: str, text: str, expect: str) -> None:
            try:
                answer = await thread.say(text)
            except Exception as exc:  # noqa: BLE001 -- a crash is a failed check, not the end
                report.check(name, False, f"{type(exc).__name__}: {exc}")
                return
            report.check(name, bool(re.search(expect, answer, re.I)), "" if answer else "no answer")
            if show:
                report.say("      | " + answer.replace("\n", "\n      | "))

        usable = next((s for s in runtime.connected_servers if agent_read_for(s)), None)
        if usable and (read := agent_read_for(usable)):
            await ask(
                "the agent uses a tool and answers",
                f"Call the `{read[0]}` tool of `{usable}` once and tell me in one sentence how many "
                "entries it returned. End with the word CHECKED.",
                "CHECKED",
            )
        await ask(
            "it remembers the thread in a new session",
            "Which word did I ask you to end your last answer with?",
            "CHECKED",
        )
        await ask(
            "it asks with a card and reports a denial",
            "This is a drill. Call request_approval with the summary 'release check, nothing will "
            "run', then tell me in one sentence what was decided.",
            r"den(ied|y)|declin|reject|not approved|ditolak",
        )
        await ask(
            "it delivers a file",
            "Write a file release-check.csv with the single line a,b and upload it to this thread. "
            "Then say DELIVERED.",
            "DELIVERED",
        )
        posts = list(thread.chat.posts.values())
        report.check("the file arrived", any(p.kind == "file" for p in posts))
        found = leaks("\n".join(p.text for p in posts), secrets)
        report.check("no credential in anything it posted", not found, ", ".join(found))
        if thread.blocked:
            report.say(
                f"note  it tried tools this check does not allow: {sorted(set(thread.blocked))}"
            )
        (workspaces(settings) / "release-check.csv").unlink(missing_ok=True)
    finally:
        await runtime.close()
    report.say(
        f"\n{'FAILED: ' + str(report.failed) + ' check(s)' if report.failed else 'all checks passed'}"
    )
    return 1 if report.failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--list", action="store_true", help="print what the agent may use, and exit"
    )
    parser.add_argument("--show", action="store_true", help="also print the agent's answers")
    args = parser.parse_args()
    if args.list:
        print("\n".join(sorted(allowed_tools([f"(any)_{kind}" for kind in READS]))))
        print("Read, Write, Edit: only inside the agent's workspace")
        return 0
    logging.basicConfig(level=logging.ERROR)
    return asyncio.run(run(show=args.show))


if __name__ == "__main__":
    sys.exit(main())
