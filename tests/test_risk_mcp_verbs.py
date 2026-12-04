from __future__ import annotations

import pytest

from jean.approval.risk import Risk, classify_risk, deny_message


def _risk(tool: str) -> Risk:
    return classify_risk(tool, {})


# --- the gap this closes ---------------------------------------------------


@pytest.mark.parametrize(
    "tool",
    [
        # Argo CD: `sync` IS a deploy, and `run_resource_action` is how a restart,
        # a pause or any other Lua resource action is invoked. Neither word was in
        # the verb list, so both ran unattended -- an agent could ship to
        # production without an approval click.
        "mcp__plugin_argocd_argocd__sync_application",
        "mcp__plugin_argocd_argocd__run_resource_action",
    ],
)
def test_argocd_deploy_verbs_ask(tool: str):
    assert _risk(tool) is Risk.RISKY


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__plugin_x_y__resync_repo",
        "mcp__plugin_x_y__run_workflow_action",
        "mcp__plugin_x_y__trigger_action",
        "mcp__plugin_x_y__rollback_release",
        "mcp__plugin_x_y__promote_release",
        "mcp__plugin_x_y__abort_rollout",
        "mcp__plugin_x_y__suspend_resource",
        "mcp__plugin_x_y__resume_resource",
    ],
)
def test_other_effecting_verbs_ask(tool: str):
    """The same class of word: it makes something happen elsewhere. Added
    together so the next server with a synonym is covered before it ships."""
    assert _risk(tool) is Risk.RISKY


# --- reads stay silent -----------------------------------------------------


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__plugin_argocd_argocd__list_applications",
        "mcp__plugin_argocd_argocd__get_application",
        "mcp__plugin_argocd_argocd__get_resource_actions",
        "mcp__plugin_argocd_argocd__get_application_resource_tree",
        "mcp__plugin_argocd_argocd__list_clusters",
        "mcp__plugin_argocd_argocd__get_appproject",
        "mcp__plugin_kubectl_kubernetes__pods_list",
        "mcp__plugin_grafana_grafana__query_prometheus",
    ],
)
def test_reads_do_not_ask(tool: str):
    """Routine work must not start costing a click -- that is the friction the
    whole classifier exists to avoid."""
    assert _risk(tool) is Risk.SAFE


def test_get_resource_actions_is_a_read_despite_the_word_action():
    """Listing which actions EXIST is how the agent discovers `restart` before
    asking to run it. Matching a bare `action` would gate the lookup too, and the
    agent would need approval merely to find out what it could ask for."""
    assert _risk("mcp__plugin_argocd_argocd__get_resource_actions") is Risk.SAFE


def test_unsuspend_changes_something_too():
    """Same negation trap the cordon rule already documents."""
    assert _risk("mcp__plugin_x_y__unsuspend_resource") is Risk.RISKY


# --- the existing verbs are untouched --------------------------------------


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__plugin_kubectl_kubernetes__pods_delete",
        "mcp__plugin_argocd_argocd__delete_application",
        "mcp__plugin_argocd_argocd__create_application",
        "mcp__plugin_argocd_argocd__update_application",
        "mcp__plugin_kubectl_kubernetes__resources_scale",
    ],
)
def test_previously_risky_verbs_still_ask(tool: str):
    assert _risk(tool) is Risk.RISKY


def test_a_tool_that_returns_the_kubeconfig_is_refused_not_asked_about():
    name = "mcp__plugin_kubectl_kubernetes__configuration_view"
    assert classify_risk(name, {}) is Risk.DENY
    assert "configuration_contexts_list" in deny_message(name)
    allowed = "mcp__plugin_kubectl_kubernetes__configuration_contexts_list"
    assert classify_risk(allowed, {}) is Risk.SAFE


@pytest.mark.parametrize(
    "tool",
    [
        "grafana__alerting_rules_write",
        "grafana__install_plugin",
        "superset__manage_dashboard_owners",
        "gateway__jira__edit_issue",
        "gateway__slack__reply",
        "gateway__github__pull_request_review_write",
        "gateway__portico__publish_html",
        "gateway__portico__disconnect",
        "new_server__frobnicate",
        "new_server__get_or_create_thing",
    ],
)
def test_a_tool_asks_unless_it_is_known_to_be_fine(tool: str):
    assert classify_risk(f"mcp__{tool}", {}) is Risk.RISKY


@pytest.mark.parametrize(
    "tool",
    [
        "argocd__get_application_workload_logs",
        "kubernetes__pods_log",
        "kubernetes__resources_list",
        "clickhouse__run_query",
        "grafana__alerting_rules_read",
        "superset__health_check",
        "atlassian__getJiraIssue",
        "gateway__gcal__find_free_busy",
        "gateway__jira__add_comment",
        "gateway__github__create_pull_request",
        "superset__generate_chart",
        "jean_usage__claude_usage",
    ],
)
def test_reads_and_a_few_visible_writes_run(tool: str):
    assert classify_risk(f"mcp__{tool}", {}) is Risk.SAFE


def test_a_tool_that_reaches_any_endpoint_is_judged_by_its_method():
    tool = "mcp__grafana__grafana_api_request"
    assert classify_risk(tool, {"method": "GET"}) is Risk.SAFE
    assert classify_risk(tool, {"method": "POST"}) is Risk.RISKY
    assert classify_risk(tool, {}) is Risk.RISKY
