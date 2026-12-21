"""Additional integration tests for scheduling, recovery and agent isolation."""

import json
import plistlib
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import test_crashpilot_review as review
from test_crashpilot_review import _executor, cycle, prepare_live_run

from app.config import load_projects, project_sources, save_projects_config
from app.constrained_runner import agents, isolation, pipeline
from app.constrained_runner import runtime_verifier as rv
from app.context_collector import EventBufferQueue
from app.db.models import DiscoveryCycleModel
from app.db.repository import save_or_update_issue, sync_projects
from app.models.issue import CrashIssue

sandbox = review.sandbox


@pytest.mark.parametrize("decision", ["ON_HOLD", "CANCELLED", "DONE"])
def test_requires_explicit_reopen(sandbox, decision):
    _, _, _, _, client = sandbox
    cluster = cycle(discovery_only=True).collection.clusters[0]
    task = "/api/tasks/TASK-1001"
    assert client.patch(task, json={"workflow_status": decision}).status_code == 200
    assert not cycle().runs
    result = client.get("/api/projects/one/tasks").json()["tasks"]
    assert result[0]["workflow_status"] == decision
    assert client.post(task + "/run").status_code == 409
    assert client.post(task + "/retry-step", json={"from_step": 4}).status_code == 409
    batch = client.post(
        "/api/projects/one/tasks/run-filtered", json={"cluster_ids": [cluster.cluster_id]}
    )
    assert batch.status_code == 409
    assert client.patch(task, json={"workflow_status": "REOPENED"}).status_code == 200
    assert [run.task_id for run in cycle().runs] == ["TASK-1001"]


def test_only_successful_sources_dispatch_with_partial_sync(sandbox):
    project, _, _, sessions, _ = sandbox
    projects = []
    for key in ("one", "two", "three"):
        sources = [{"type": "crashlytics", "enabled": True}]
        if key == "one":
            sources.extend(project["sources"])
        projects.append({**project, "key": key, "firebase_project_id": key, "sources": sources})
    save_projects_config(projects)
    with sessions() as session:
        sync_projects(session, projects)
        for item in projects:
            key = item["key"]
            save_or_update_issue(
                session,
                CrashIssue(
                    project_key=key,
                    firebase_project_id=key,
                    issue_id="incident-" + key,
                    title="Crash " + key,
                    issue_url="https://example.invalid/" + key,
                    events_count=10,
                ),
            )
    cycle(skip_browser_sync=True, discovery_only=True)
    queue = EventBufferQueue()
    before = {c.cluster_id for c in queue.load()}
    assert len(before) == 4
    queue.store_path.with_name("scan_state.json").write_text(
        json.dumps({"three": datetime.now(UTC).isoformat()})
    )
    sync = AsyncMock(
        return_value={
            "synced_projects": 1,
            "errors": [{"project": "one", "error": "login required"}],
        }
    )
    with patch("app.orchestrator.sync_crashlytics", new=sync):
        result = cycle(respect_schedule=True)
    assert sync.await_args.kwargs["project_keys"] == {"one", "two"}
    assert {c.cluster_id for c in queue.load()} == before
    active = {(e.project_key, e.source) for c in result.collection.clusters for e in c.events}
    assert active == {("one", "file_input_1"), ("two", "crashlytics")}
    assert {r.cluster_id for r in result.runs} == {c.cluster_id for c in result.collection.clusters}
    with sessions() as session:
        failed = session.query(DiscoveryCycleModel).filter_by(status="error").all()
        assert [record.project_key for record in failed] == ["one"]


@pytest.mark.parametrize(
    "change", ["removed", "deleted_directory", "corrupt_patch", "edited_worktree"]
)
def test_retry_verifies_original_changes(sandbox, change):
    project, repo, task, _, _ = sandbox
    cluster, runner, cfg = prepare_live_run(project)
    with patch.object(pipeline, "run_agent", side_effect=_executor):
        old = runner.run(cluster, cfg)
    assert old.overall_status == "VERIFICATION_INSUFFICIENT"
    folder = Path(old.artifacts_dir)
    checkout = (folder / "worktree").resolve()
    assert (checkout / "demo.txt").read_text() == "after\n"
    if change == "deleted_directory":
        shutil.rmtree(checkout)
    elif change == "edited_worktree":
        (checkout / "demo.txt").write_text("unexpected\n")
    else:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(checkout)], cwd=repo, check=True
        )
        if change == "corrupt_patch":
            (folder / "attempt_1.patch").write_text("invalid")
    cfg.verify_commands = [["verify"]]
    with (
        patch("app.constrained_runner.verifier.run_agent", side_effect=_executor) as verify,
        patch.object(pipeline, "commit_push_and_create_pr") as publish,
    ):
        new = runner.resume_from_step(old.run_id, cluster, cfg, 4)
    assert (repo / "demo.txt").read_text() == "before\n"
    publish.assert_not_called()
    if change in {"removed", "deleted_directory"}:
        assert new.overall_status == "VERIFIED_READY_FOR_PR"
        assert new.steps[-1].details["patch_sha256"] == old.steps[-1].details["patch_sha256"]
        assert task.read_text().startswith("- [x]")
        verify.assert_called_once()
    else:
        assert new.overall_status == "BLOCKED"
        assert task.read_text().startswith("- [ ]")
        verify.assert_not_called()


def test_retry_checklist_only(sandbox):
    project, _, task, _, _ = sandbox
    cluster, runner, cfg = prepare_live_run(project, mechanical_checks=[["mock-check"]])
    with (
        patch.object(pipeline, "run_agent", side_effect=_executor),
        patch.object(
            pipeline, "mark_checklist_done", side_effect=OSError("temporarily unavailable")
        ),
    ):
        old = runner.run(cluster, cfg)
    assert old.overall_status == "CHECKLIST_UPDATE_FAILED"
    with (
        patch.object(pipeline, "run_agent") as executor,
        patch.object(pipeline, "commit_push_and_create_pr") as publish,
    ):
        new = runner.resume_from_step(old.run_id, cluster, cfg, 4)
    assert new.overall_status == "VERIFIED_READY_FOR_PR"
    assert task.read_text().startswith("- [x]")
    executor.assert_not_called()
    publish.assert_not_called()


def test_explicitly_disabled_source_remains_off(sandbox):
    project, _, _, _, client = sandbox
    project["sources"].append({"type": "crashlytics", "enabled": False})
    save_projects_config([project])
    response = client.patch("/api/settings/projects/one", json={"firebase_project_id": "new-id"})
    assert response.status_code == 200
    assert [s["type"] for s in project_sources(load_projects()[0])] == ["file"]


@pytest.mark.parametrize(
    "launch,alive,expected",
    [
        ("example.test: 242", True, True),
        ("example.test: 242", False, False),
        ("different.bundle: 242", True, False),
        ("example.test: 0", True, False),
    ],
)
def test_ios_requires_matching_live_process(sandbox, launch, alive, expected):
    _, repo, _, _, _ = sandbox
    bundle = repo / "build/ios/iphonesimulator/Runner.app"
    bundle.mkdir(parents=True)
    (bundle / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "example.test"}))
    config = rv.RuntimeVerifierConfig(enabled=True, mode="flutter_mobile")
    commands = []

    def simulate(argv, **kwargs):
        commands.append(argv)
        if "screenshot" in argv:
            Path(argv[-1]).write_bytes(b"sample")
        return subprocess.CompletedProcess(argv, 0, launch if "launch" in argv else "", "")

    with (
        patch.object(rv, "_detect_flutter_device", return_value=("sim", "ios", True)),
        patch.object(rv.shutil, "which", side_effect=lambda name: name),
        patch.object(rv.subprocess, "run", side_effect=simulate),
        patch.object(rv.time, "sleep"),
        patch.object(rv.os, "kill", side_effect=None if alive else ProcessLookupError()) as check,
    ):
        result = rv.run_runtime_verifier(repo, config, Path("out"))
    assert result.passed is expected
    assert "terminate" in commands[-1]
    if launch == "example.test: 242":
        check.assert_called_once_with(242, 0)
    else:
        check.assert_not_called()


@pytest.mark.parametrize("port", [None, 8123])
def test_cli_profile_scope(tmp_path, monkeypatch, port):
    """Inspect the generated profile. This does not emulate macOS enforcement."""
    home = tmp_path / "account"
    cli = home / ".local/bin/codex"
    cli.parent.mkdir(parents=True)
    cli.touch(mode=0o755)
    for path in (".codex", ".gemini", "Library/Keychains"):
        (home / path).mkdir(parents=True)
    repo = tmp_path / "checkout"
    repo.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("TEST_TOKEN", "automation")
    monkeypatch.setenv("UNRELATED_TOKEN", "desktop")
    monkeypatch.setenv("HTTP_PROXY", "http://example.invalid")
    monkeypatch.setattr(isolation.sys, "platform", "darwin")
    real_file = Path.is_file
    monkeypatch.setattr(
        Path, "is_file", lambda p: str(p) == "/usr/bin/sandbox-exec" or real_file(p)
    )
    with isolation.isolated_command(
        [str(cli)],
        repo,
        writable=False,
        inputs=[],
        variables={},
        credential_names=["TEST_TOKEN"],
        proxy_port=port,
    ) as (argv, env):
        profile = argv[2]
        private = Path(env["HOME"])
        assert private != home and Path(env["CODEX_HOME"]).parent == private
        assert not (private / ".codex").is_symlink()
        assert env["TEST_TOKEN"] == "automation" and "UNRELATED_TOKEN" not in env
        assert "Keychains" not in profile and "securityd" not in profile
        assert f'(subpath "{home}' not in profile
        assert "localhost:*" not in profile
        if port:
            assert env["HTTPS_PROXY"] == env["HTTP_PROXY"] == f"http://127.0.0.1:{port}"
            assert profile.count("network-outbound") == 1 and f"localhost:{port}" in profile
        else:
            assert "HTTP_PROXY" not in env and "network-outbound" not in profile
    assert not private.exists()


def test_health_check_never_falls_back_to_desktop(monkeypatch):
    profile = agents.AgentProfile(label="isolated", binary="codex")
    monkeypatch.setattr(isolation.sys, "platform", "linux")
    with (
        patch.object(agents.shutil, "which", return_value="/example/codex"),
        patch.object(agents.subprocess, "run") as direct,
    ):
        result = agents.probe_cli_agent("test-isolated", profile)
    assert result["working"] is False
    direct.assert_not_called()


def test_manual_discovery_excludes_stale_events(sandbox):
    project, _, _, sessions, client = sandbox
    project["sources"].append({"type": "crashlytics", "enabled": True})
    project["firebase_project_id"] = "demo"
    save_projects_config([project])
    with sessions() as session:
        save_or_update_issue(
            session,
            CrashIssue(
                project_key="one",
                firebase_project_id="demo",
                issue_id="previous",
                title="Old crash",
                issue_url="https://example.invalid",
                events_count=10,
            ),
        )
    cycle(discovery_only=True, skip_browser_sync=True)
    sync = AsyncMock(
        return_value={
            "synced_projects": 0,
            "errors": [{"project": "one", "error": "login required"}],
        }
    )
    with patch("app.orchestrator.sync_crashlytics", new=sync):
        response = client.post("/api/projects/one/discover")
    assert response.status_code == 200, response.text
    assert response.json()["sync_failed"] is True
    assert response.json()["events_collected"] == 1
    assert len(EventBufferQueue().load()) == 2
    overview = client.get("/api/projects/one/overview").json()
    assert overview["discovery_status"]["status"] == "error"


def test_model_discovery_requires_credentials_and_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sample")
    profile = agents.AgentProfile(label="Claude", binary="claude")
    with patch("http.client.HTTPSConnection") as connect:
        agents.discover_agent_models("test-models", "claude", None, True, profile)
        connect.assert_not_called()
        profile.credential_env = ["ANTHROPIC_API_KEY"]
        agents.discover_agent_models("test-models", "claude", None, True, profile)
        connect.assert_not_called()
        profile.loopback_proxy_port = 8123
        conn = connect.return_value
        conn.getresponse.return_value.__enter__.return_value.read.return_value = (
            b'{"data":[{"id":"example"}]}'
        )
        models, _ = agents.discover_agent_models("test-models", "claude", None, True, profile)
        assert models == ["example"]
        connect.assert_called_once_with("127.0.0.1", 8123, timeout=5)
        conn.set_tunnel.assert_called_once_with("api.anthropic.com", 443)
        conn.close.assert_called_once()


@pytest.mark.parametrize("state, workflow", [("CLOSED", "BLOCKED"), ("MERGED", "DONE")])
def test_refresh_pr_without_another_execution(sandbox, state, workflow):
    from app.constrained_runner.verifier import PrGateOutcome
    from app.db.models import TaskModel
    from app.db.task_lifecycle import map_workflow_status

    project, _, _, sessions, client = sandbox
    project["execution"].update(dry_run=False, auto_create_pr=True)
    save_projects_config([project])
    cluster, runner, cfg = prepare_live_run(
        project, mechanical_checks=[["mock-check"]], verify_commands=[["verify"]]
    )
    cfg.auto_create_pr = True
    outcome = PrGateOutcome(
        committed=True, pushed=True, pr_created=True, pr_url="https://example.invalid/pr/1"
    )
    with (
        patch.object(pipeline, "run_agent", side_effect=_executor),
        patch("app.constrained_runner.verifier.run_agent", side_effect=_executor),
        patch.object(pipeline, "commit_push_and_create_pr", return_value=outcome),
    ):
        run = runner.run(cluster, cfg)
    assert run.overall_status == "PR_CREATED"
    assert client.get("/api/dashboard/overview").json()["kpis"]["completed_tasks"] == 0
    with (
        patch.object(pipeline.shutil, "which", return_value="gh"),
        patch.object(pipeline, "observed_pr_state", return_value=state),
        patch.object(pipeline.ConstrainedFourStepRunner, "run") as rerun,
    ):
        assert not cycle().runs
        rerun.assert_not_called()
    with sessions() as session:
        task = session.query(TaskModel).one()
        assert map_workflow_status(task) == workflow
    assert client.get("/api/dashboard/overview").json()["kpis"]["completed_tasks"] == int(
        state == "MERGED"
    )
