from __future__ import annotations

import pytest

from jean.approval.risk import Risk, classify_risk


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /tmp/x",
        "git push --force origin main",
        "kubectl delete pod api-0",
        "psql -c 'DROP TABLE users'",
        "psql -c 'DELETE FROM users'",
        "git reset --hard HEAD~3",
    ],
)
def test_destructive_bash_is_risky(command):
    assert classify_risk("Bash", {"command": command}) is Risk.RISKY


@pytest.mark.parametrize(
    "command",
    [
        "cat .env",
        "kubectl get secret db-creds -o yaml",
        "cat ~/.ssh/id_rsa",
        "vault kv get secret/prod",
    ],
)
def test_secret_bash_is_risky(command):
    assert classify_risk("Bash", {"command": command}) is Risk.RISKY


@pytest.mark.parametrize(
    "command",
    ["gh pr create", "npm publish", "scp f u@h:/p", "sendmail -t < m"],
)
def test_external_bash_is_risky(command):
    assert classify_risk("Bash", {"command": command}) is Risk.RISKY


@pytest.mark.parametrize(
    "command",
    [
        "kubectl apply -f deploy.yaml",
        "kubectl rollout restart deploy/api",
        "terraform apply",
        "helm upgrade api ./chart",
        "pip install requests",
        "npm install",
    ],
)
def test_prod_infra_bash_is_risky(command):
    assert classify_risk("Bash", {"command": command}) is Risk.RISKY


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q",
        "ls -la",
        "kubectl get pods",
        "git commit -m 'wip'",
        "git status",
        "cat src/jean/config.py",
    ],
)
def test_routine_bash_is_safe(command):
    assert classify_risk("Bash", {"command": command}) is Risk.SAFE


def test_classifier_reads_the_command_not_the_description():
    # The model's paraphrase must never soften a real command.
    verdict = classify_risk(
        "Bash", {"command": "rm -rf /data", "description": "clean up a temp file"}
    )
    assert verdict is Risk.RISKY


def test_workspace_file_write_is_safe():
    assert classify_risk("Write", {"file_path": "/home/jean/workspaces/app/main.py"}) is Risk.SAFE


@pytest.mark.parametrize("path", ["/app/.env", "/home/u/.ssh/id_rsa", "/etc/secrets/db.pem"])
def test_writing_a_secret_file_is_risky(path):
    assert classify_risk("Write", {"file_path": path}) is Risk.RISKY
    assert classify_risk("Edit", {"file_path": path}) is Risk.RISKY


def test_mcp_delete_tool_is_risky():
    assert classify_risk("mcp__plugin_kubectl_kubernetes__pods_delete", {}) is Risk.RISKY


def test_mcp_apply_tool_is_risky():
    assert classify_risk("mcp__plugin_kubectl_kubernetes__apply", {}) is Risk.RISKY


def test_portico_google_writes_are_risky_and_reads_safe():
    for tool in (
        "gdocs__append_text",
        "gdocs__insert_text",
        "gsheets__append_values",
        "gsheets__update_values",
        "gslides__create_slide",
        "gdrive__create_permission",
        "gdrive__delete_file",
        "gdrive__update_file",
    ):
        assert classify_risk(f"mcp__portico__{tool}", {}) is Risk.RISKY, tool
    for tool in (
        "gdrive__search_files",
        "gdrive__read_sheet",
        "gdrive__list_permissions",
        "gdrive__download_file",
        "gdocs__get_document",
    ):
        assert classify_risk(f"mcp__portico__{tool}", {}) is Risk.SAFE, tool


def test_synthesized_oauth_tool_is_denied():
    assert classify_risk("mcp__plugin_foo__authenticate", {}) is Risk.DENY
    assert classify_risk("mcp__plugin_foo__complete_authentication", {}) is Risk.DENY


def test_unknown_tool_defaults_to_safe():
    # The four categories are the agreed line; anything unmatched must not block.
    assert classify_risk("SomeNewTool", {"whatever": 1}) is Risk.SAFE


def test_read_secret_file_is_risky():
    assert classify_risk("Read", {"file_path": "/app/.env"}) is Risk.RISKY


def test_read_workspace_file_is_safe():
    path = "/home/jean/workspaces/app/main.py"
    assert classify_risk("Read", {"file_path": path}) is Risk.SAFE


@pytest.mark.parametrize(
    "command",
    [
        "rm -r -f /data",
        "rm -f -r /data",
        "rm --force /data",
        "rm --recursive --force /data",
        "git clean -f",
        "git clean -fd",
        "git clean --force",
    ],
)
def test_multi_flag_destructive_is_risky(command):
    assert classify_risk("Bash", {"command": command}) is Risk.RISKY


def test_plain_rm_without_force_stays_safe():
    assert classify_risk("Bash", {"command": "rm file.txt"}) is Risk.SAFE


def test_scp_is_risky():
    command = "scp file user@remote:/path"
    assert classify_risk("Bash", {"command": command}) is Risk.RISKY


@pytest.mark.parametrize(
    "command",
    ["rsync -av file user@host:/path", "rsync -av file host::module"],
)
def test_rsync_to_remote_is_risky(command):
    assert classify_risk("Bash", {"command": command}) is Risk.RISKY


def test_local_rsync_is_safe():
    assert classify_risk("Bash", {"command": "rsync a b"}) is Risk.SAFE


def test_printenv_is_risky():
    assert classify_risk("Bash", {"command": "printenv"}) is Risk.RISKY


def test_echo_secret_env_var_is_risky():
    command = "echo $AWS_SECRET_KEY"
    assert classify_risk("Bash", {"command": command}) is Risk.RISKY


def test_env_prefix_command_stays_safe():
    command = "env FOO=bar cmd"
    assert classify_risk("Bash", {"command": command}) is Risk.SAFE


def test_git_push_force_still_risky_after_dedup():
    command = "git push --force origin main"
    assert classify_risk("Bash", {"command": command}) is Risk.RISKY


# --- Fix 2: privilege escalation ---
@pytest.mark.parametrize(
    "command",
    ["sudo useradd hacker", "sudo cat /etc/shadow", "doas ls"],
)
def test_privilege_escalation_bash_is_risky(command):
    assert classify_risk("Bash", {"command": command}) is Risk.RISKY


# --- Fix 3: native web tools are external/outbound ---
def test_web_fetch_is_risky():
    assert classify_risk("WebFetch", {"url": "https://example.com"}) is Risk.RISKY


def test_web_search_is_risky():
    assert classify_risk("WebSearch", {"query": "anything"}) is Risk.RISKY


# --- Fix 5: MCP mutation-verb gaps + uncordon false positive ---
def test_mcp_evict_tool_is_risky():
    assert classify_risk("mcp__x__nodes_evict", {}) is Risk.RISKY


def test_mcp_uncordon_tool_is_safe():
    assert classify_risk("mcp__x__nodes_uncordon", {}) is Risk.SAFE


@pytest.mark.parametrize(
    "tool_name",
    [
        "mcp__x__nodes_replace",
        "mcp__x__pods_remove",
        "mcp__x__instances_terminate",
    ],
)
def test_mcp_additional_mutation_verbs_are_risky(tool_name):
    assert classify_risk(tool_name, {}) is Risk.RISKY


# --- Fix 6: fewer Bash false positives on routine work ---
def test_git_clone_https_is_safe():
    command = "git clone https://github.com/x/y"
    assert classify_risk("Bash", {"command": command}) is Risk.SAFE


def test_grep_for_https_is_safe():
    command = "grep https:// file.txt"
    assert classify_risk("Bash", {"command": command}) is Risk.SAFE


def test_ls_var_mail_is_safe():
    assert classify_risk("Bash", {"command": "ls /var/mail/"}) is Risk.SAFE


def test_curl_is_judged_by_method_not_by_the_word():
    """curl left _EXTERNAL: reading changes nothing, so a GET runs. A write still
    asks, wherever it points. See tests/test_risk_fetch.py for the full rule."""
    assert classify_risk("Bash", {"command": "curl https://x"}) is Risk.SAFE
    assert classify_risk("Bash", {"command": "curl -X DELETE https://x"}) is Risk.RISKY


def test_scp_still_risky_after_narrowing():
    assert classify_risk("Bash", {"command": "scp f u@h:/p"}) is Risk.RISKY


# --- Fix 7: sensitive non-secret write paths ---
@pytest.mark.parametrize("path", ["/etc/passwd", "~/.bashrc", "~/.git/hooks/pre-commit"])
def test_sensitive_non_secret_paths_are_risky(path):
    assert classify_risk("Write", {"file_path": path}) is Risk.RISKY
    assert classify_risk("Edit", {"file_path": path}) is Risk.RISKY


@pytest.mark.parametrize(
    "path",
    ["~/.zshrc", "~/.kube/config", "~/.ssh/authorized_keys"],
)
def test_more_sensitive_non_secret_paths_are_risky(path):
    assert classify_risk("Write", {"file_path": path}) is Risk.RISKY


def test_normal_workspace_file_stays_safe_after_broadening():
    path = "/home/jean/workspaces/app/main.py"
    assert classify_risk("Write", {"file_path": path}) is Risk.SAFE
    assert classify_risk("Edit", {"file_path": path}) is Risk.SAFE


# --- opening a PR is a proposal, not a production change ---
@pytest.mark.parametrize(
    "tool_name",
    [
        "mcp__github__create_branch",
        "mcp__github__create_or_update_file",
        "mcp__github__push_files",
        "mcp__github__create_pull_request",
        # A gateway that namespaces the provider produces the longer id.
        "mcp__portico__github__create_branch",
        "mcp__portico__github__create_or_update_file",
        "mcp__portico__github__push_files",
        "mcp__portico__github__create_pull_request",
    ],
)
def test_github_pr_preparation_is_safe(tool_name):
    assert classify_risk(tool_name, {}) is Risk.SAFE


@pytest.mark.parametrize(
    "tool_name",
    [
        # What lands or removes a change still asks.
        "mcp__github__merge_pull_request",
        "mcp__github__delete_file",
        "mcp__portico__github__merge_pull_request",
        "mcp__portico__github__delete_file",
        # The exemption is anchored, so a longer name is not swept in with it.
        "mcp__github__create_branch_protection",
        # Another provider's create is untouched.
        "mcp__gitlab__create_branch",
    ],
)
def test_other_github_writes_still_ask(tool_name):
    assert classify_risk(tool_name, {}) is Risk.RISKY
