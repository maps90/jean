"""The agent must not be able to reach jean's credentials, whatever command it runs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from jean.sandbox.files import OutsideError, read_within, write_within
from jean.sandbox.landlock import abi_version
from jean.sandbox.launch import clean_env

needs_landlock = pytest.mark.skipif(abi_version() < 1, reason="needs Linux with Landlock")


def test_the_agents_environment_is_an_allowlist():
    env = {
        "PATH": "/bin",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "100",
        "JEAN_SLACK_BOT_TOKEN": "x",
        "JEAN_DATABASE_URL": "x",
        "SOMETHING_ADDED_LATER": "x",
        "ANTHROPIC_API_KEY": "x",
        "ANTHROPIC_CUSTOM_HEADERS": "x",
        "CLAUDE_CODE_OAUTH_TOKEN": "x",
        "WANTED": "y",
    }
    assert clean_env(env, extra=["WANTED"]) == {
        "PATH": "/bin",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "100",
        "WANTED": "y",
    }


@needs_landlock
def test_a_confined_process_cannot_reach_secrets_by_any_route(tmp_path):
    """Runs the real restriction in a child and tries what an agent would try."""
    mine, secret = tmp_path / "workspace", tmp_path / "secret"
    mine.mkdir()
    secret.write_text("hunter2")
    (mine / "link").symlink_to(secret)
    probe = f"""
import json, os, subprocess, sys
from jean.sandbox.landlock import restrict
restrict(read=["/usr", "/bin", "/lib", "/lib64", "/proc", {sys.prefix!r}, {sys.base_prefix!r}],
         write=["/dev", {str(mine)!r}])
def sh(cmd):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None
print(json.dumps({{
    "file": sh("cat {secret}"),
    "symlink": sh("cat {mine}/link"),
    "environ": sh("cat /proc/{os.getpid()}/environ"),
    "root": sh("cat /proc/{os.getpid()}/root{secret}"),
    "write": sh("echo x > {tmp_path}/new"),
    "own": sh("echo ok > {mine}/f && cat {mine}/f"),
    "devnull": sh("echo x > /dev/null && echo ok"),
}}))
"""
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == {
        "file": None,
        "symlink": None,
        "environ": None,
        "root": None,
        "write": None,
        "own": "ok\n",
        "devnull": "ok\n",
    }


def test_jean_does_not_follow_the_agents_symlinks(tmp_path):
    mine, secret = tmp_path / "workspace", tmp_path / "secret"
    mine.mkdir()
    secret.write_text("hunter2")
    (mine / "link").symlink_to(secret)
    (mine / "dir").symlink_to(tmp_path)
    (mine / "ok").write_text("fine")

    assert read_within(mine / "ok", [mine]) == b"fine"
    for path in (secret, mine / "link", mine / "dir" / "secret", mine / ".." / "secret"):
        with pytest.raises(OutsideError):
            read_within(path, [mine])
        with pytest.raises(OutsideError):
            write_within(path, b"overwritten", [mine])
    assert secret.read_text() == "hunter2"


def test_a_fifo_does_not_hang_jean(tmp_path: Path):
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(OutsideError):
        read_within(tmp_path / "pipe", [tmp_path])
