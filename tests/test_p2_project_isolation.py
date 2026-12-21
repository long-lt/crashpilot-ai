"""Isolated regressions for audit items CP-01 through CP-07."""
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from test_crashpilot_review import cycle
from test_crashpilot_review import sandbox as _sandbox

from app.config import load_all_projects, save_projects_config
from app.constrained_runner import ConstrainedFourStepRunner, ConstraintConfig
from app.constrained_runner.agents import (
    default_pipeline_steps,
    load_agent_settings,
    resolve_agents_for_need,
    resolve_verifier_agents,
)
from app.hardening.rules_manager import load_environment_rules, rollback_rule_change

sandbox = _sandbox


def test_rules_are_applied_to_correct_project_at_execution_entry(sandbox):
    project, repo, task, _, client = sandbox
    second = task.with_name("two.md")
    second.write_text("- [ ] Check demo project two\n")
    save_projects_config([
        project, {**project, "key": "two", "sources": [{"type": "file", "path": str(second)}]},
    ])
    additions = [
        {"kind": "forbidden_path", "project_key": "one", "pattern": "one-only.txt"},
        {"kind": "extra_check", "project_key": "one", "command": [sys.executable, "-c", "print('one only')"]},
        {"kind": "forbidden_path", "pattern": "global.txt"},
        {"kind": "extra_check", "command": [sys.executable, "-c", "print('global')"]},
    ]
    for rule in additions:
        response = client.post("/api/hardening/rules", json=rule)
        assert response.status_code == 200, response.text
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=True)
    runner = ConstrainedFourStepRunner()
    clusters = cycle(discovery_only=True).collection.clusters
    scope = {}

    def stop_at_execution(cluster, track, config, *_args, **_kwargs):
        commands = []
        for command in config.mechanical_checks:
            if command[0] == "/usr/bin/sandbox-exec":
                assert command[2] == f"SOURCE={repo.resolve()}"
                command = command[command.index("PYTHONDONTWRITEBYTECODE=1") + 1:]
            commands.append(command)
        scope[cluster.project_key] = (config.forbidden_path_patterns, commands)
        raise StopIteration

    with patch.object(runner, "step_2_synthesize_brief", side_effect=stop_at_execution):
        for cluster in clusters:
            with pytest.raises(StopIteration):
                runner.run(cluster, cfg)
    assert set(scope) == {"one", "two"}
    assert "one-only.txt" in scope["one"][0] and "one-only.txt" not in scope["two"][0]
    assert additions[1]["command"] in scope["one"][1] and additions[1]["command"] not in scope["two"][1]
    assert all("global.txt" in paths and additions[3]["command"] in commands
               for paths, commands in scope.values())
    for key in ("one", "two"):
        data = client.get(f"/api/projects/{key}/overview").json()
        active = data["hardening"]["environment_rules"]
        assert set(active["project_rules"]) == ({"one"} if key == "one" else set())


@pytest.mark.parametrize("kind", ["audit_rule", "diff_rule", "forbidden_path", "extra_check"])
def test_rule_delete_keeps_same_target_in_other_scope(sandbox, kind):
    _, _, _, _, client = sandbox
    pattern = "same-rule"
    for project in ("one", "two", None):
        assert client.post("/api/hardening/rules", json={
            "kind": kind, "project_key": project, "id": pattern,
            "pattern": pattern, "message": "test", "command": ["check", "two words"],
        }).status_code == 200
    target = 0 if kind == "extra_check" else pattern
    delete = {"kind": kind, "target": target, "project_key": "one"}
    assert client.post("/api/hardening/rules/delete", json=delete).json()["deleted"]
    cfg = load_environment_rules()
    assert client.post("/api/hardening/rules/delete", json=delete).status_code == 404
    if kind in {"audit_rule", "diff_rule"}:
        entries = cfg.custom_audit_rules if kind == "audit_rule" else cfg.forbidden_diff_patterns
        assert {entry.project_key for entry in entries} == {"two", None}
    else:
        values = cfg.project_rules["two"]
        assert "one" not in cfg.project_rules
        if kind == "extra_check":
            assert values.extra_mechanical_checks == cfg.extra_mechanical_checks == [["check", "two words"]]
        else:
            assert pattern in values.forbidden_path_patterns and pattern in cfg.forbidden_path_patterns


def test_rule_rollback_refuses_to_erase_later_project_change(sandbox):
    _, _, _, sessions, client = sandbox
    ids = []
    for project in ("one", "two"):
        response = client.post("/api/hardening/rules", json={
            "kind": "forbidden_path", "pattern": f"{project}.txt", "project_key": project,
        })
        ids.append(response.json()["change_id"])
    with sessions() as db:
        with pytest.raises(ValueError, match="thay đổi mới hơn"):
            rollback_rule_change(db, ids[0])
        assert set(load_environment_rules().project_rules) == {"one", "two"}
        result = rollback_rule_change(db, ids[1])
        assert result["rolled_back"]
        assert set(load_environment_rules().project_rules) == {"one"}


@pytest.mark.parametrize("field", ["enabled", "dry_run", "auto_run", "auto_create_pr", "auto_merge"])
def test_project_settings_reject_string_flags_without_mutating_yaml(sandbox, field):
    _, _, _, _, client = sandbox
    config = Path("config/projects.yaml")
    before = config.read_bytes()
    assert client.patch("/api/settings/projects/one", json={field: "false"}).status_code == 422
    assert client.post("/api/settings/projects", json={"key": "new-project", field: "false"}).status_code == 422
    assert config.read_bytes() == before


@pytest.mark.parametrize("runtime", [
    {"timeout_sec": "late"}, {"timeout_sec": 0}, {"mode": "unknown"},
    {"enabled": "false"}, {"fuzz_clicks": -2}, {"typo_option": 2},
])
def test_invalid_runtime_settings_never_replace_last_valid_config(sandbox, runtime):
    _, _, _, _, client = sandbox
    base = {"enabled": False, "mode": "web_cdp", "timeout_sec": 45}
    assert client.patch("/api/settings/projects/one", json={"runtime_verifier": base}).status_code == 200
    config = Path("config/projects.yaml")
    before = config.read_bytes()
    response = client.patch("/api/settings/projects/one", json={"runtime_verifier": runtime})
    assert response.status_code == 422, response.text
    assert config.read_bytes() == before
    assert load_all_projects()[0]["execution"]["runtime_verifier"] == base


def test_partial_update_does_not_recreate_deleted_project(sandbox):
    _, _, _, _, client = sandbox
    assert client.delete("/api/settings/projects/one").status_code == 200
    assert client.patch("/api/settings/projects/one", json={"name": "stale tab"}).status_code == 404
    assert client.patch("/api/settings/projects/one", json={"enabled": True}).status_code == 404
    assert load_all_projects() == []


def test_empty_protected_branches_round_trip(sandbox):
    _, _, _, _, client = sandbox
    response = client.patch("/api/settings/projects/one", json={"protected_branches": []})
    assert response.status_code == 200, response.text
    assert load_all_projects()[0]["execution"]["protected_branches"] == []
    response = client.get("/api/projects/one/overview")
    assert response.status_code == 200, response.text
    assert response.json()["project"]["protected_branches"] == []


@pytest.mark.parametrize("step,track", [("agent_execution", "bug_fix"), ("validate_deliver", "verifier")])
def test_removed_assignment_is_no_longer_routed(sandbox, step, track, monkeypatch):
    _, _, _, _, client = sandbox
    from app.constrained_runner import agents

    monkeypatch.setattr(agents, "detect_installed_agents", lambda *_a, **_kw: [])
    cfg = load_agent_settings()
    cfg.profiles = agents.default_agent_profiles()
    cfg.routing[track] = "agy"
    cfg.pipeline_steps = default_pipeline_steps(cfg.routing)
    agents.save_agent_settings(cfg)
    removed = [item.model_dump() for item in cfg.pipeline_steps[step] if item.track != track]
    response = client.put("/api/settings/agents", json={"pipeline_steps": {step: removed}})
    assert response.status_code == 200, response.text
    assert response.json()["routing"][track] == "none"
    saved = load_agent_settings()
    assert saved.routing[track] == "none"
    brief = Path("brief.md")
    brief.write_text("synthetic fixture")
    if step == "agent_execution":
        assert resolve_agents_for_need(track, brief, saved) == []
        assert saved.routing["verifier"] == cfg.routing["verifier"]
    else:
        assert resolve_verifier_agents(brief, "", saved) == []
        assert saved.routing["bug_fix"] == cfg.routing["bug_fix"]


def test_existing_yaml_with_removed_step_overrides_legacy_route(sandbox):
    import yaml

    from app.constrained_runner.agents import DEFAULT_AGENTS_CONFIG_PATH
    path = DEFAULT_AGENTS_CONFIG_PATH
    path.write_text(yaml.safe_dump({
        "routing": {"bug_fix": "agy", "verifier": "codex"},
        "pipeline_steps": {"agent_execution": []},
    }))
    loaded = load_agent_settings()
    assert loaded.routing["bug_fix"] == "none"
    assert loaded.routing["verifier"] == "codex"
    assert loaded.pipeline_steps["validate_deliver"][0].agent_id == "codex"
