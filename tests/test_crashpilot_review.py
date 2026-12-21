"""Regression checks for long-lt/crashpilot-ai at 428be19.

Run from the repository root with the project's development dependencies.
Invoke python -m pytest -q /path/to/test_crashpilot_review.py --tb=short.
All projects, worktrees and task files are temporary. No external service is needed.
Three tests prefixed test_policy_ document proposed behavior for ambiguous cases.
Use -k "not policy" to exclude those tests when verifying the technical fixes.
"""

import asyncio
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import server
from app.config import load_projects, save_projects_config
from app.constrained_runner import ConstrainedFourStepRunner, ConstraintConfig, pipeline
from app.constrained_runner.agents import AgentSettings
from app.context_collector import EventBufferQueue
from app.context_collector.sources import crashlytics_source
from app.db import database as db
from app.db.models import DiscoveryCycleModel
from app.db.repository import save_or_update_issue, sync_projects
from app.db.task_lifecycle import serialize_task, sync_tasks_for_project
from app.models.issue import CrashIssue
from app.orchestrator import run_autopilot_cycle


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRASHPILOT_PROJECTS_FILE", "config/projects.yaml")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    for variable in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("CRASHPILOT_SYNC_INTERVAL_MIN", "0")
    monkeypatch.delenv("CRASHPILOT_STARTUP_CYCLE", raising=False)
    Path("config").mkdir()
    Path("config/agents.yaml").write_text("enable_agent_execution: false\nprofiles: {}\n")
    Path("config/environment_rules.yaml").write_text("{}\n")
    file = tmp_path / "db.sqlite"
    engine = create_engine(f"sqlite:///{file}", connect_args={"check_same_thread": False})
    sessions = sessionmaker(autoflush=False, bind=engine)
    monkeypatch.setattr(db, "DATABASE_FILE", file)
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db, "SessionLocal", sessions)
    monkeypatch.setattr(crashlytics_source, "SessionLocal", sessions)
    monkeypatch.setattr(crashlytics_source, "DATABASE_FILE", file)
    db.init_db()
    repo = tmp_path / "demo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True)

    git("init", "-q", "-b", "main")
    (repo / "demo.txt").write_text("before\n")
    git("add", "demo.txt")
    git(
        "-c",
        "user.name=Tester",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "initial",
    )
    task = tmp_path / "one.md"
    task.write_text("- [ ] Fix demo\n")
    project = {
        "key": "one",
        "name": "One",
        "enabled": True,
        "repository_path": str(repo),
        "scan_interval_minutes": 60,
        "sources": [{"type": "file", "path": str(task), "enabled": True}],
        "execution": {
            "auto_run": True,
            "dry_run": True,
            "auto_create_pr": False,
            "mechanical_checks": [[sys.executable, "-c", 'print("checked")']],
        },
    }
    save_projects_config([project])
    with sessions() as session:
        sync_projects(session, [project])
    with TestClient(
        server.app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    ) as client:
        yield project, repo, task, sessions, client
    engine.dispose()


def cycle(**kwargs):
    return asyncio.run(run_autopilot_cycle(**kwargs))


def test_get_and_preview(sandbox):
    _project, repo, task, _sessions, client = sandbox
    for url in ["/", "/api/health", "/api/dashboard/overview", "/api/projects/one/overview"]:
        response = client.get(url)
        print(url, response.status_code)
        assert response.status_code == 200, response.text[:500]
    result = cycle()
    assert result.runs[0].overall_status == "DRY_RUN_VERIFIED"
    assert task.read_text().startswith("- [ ]")
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)
    response = client.post("/api/sync/run")
    print("manual button with setup env", response.status_code, response.text)


def test_scheduled_subset(sandbox):
    project, _repo, task, _sessions, _client = sandbox
    second_file = task.with_name("two.md")
    second_file.write_text("- [ ] Another task\n")
    second_project = {
        **project,
        "key": "two",
        "sources": [{"type": "file", "path": str(second_file)}],
    }
    save_projects_config([project, second_project])
    cycle(discovery_only=True)
    queue = EventBufferQueue()
    before = sorted(item.project_key for item in queue.load())
    assert before == ["one", "two"]
    queue.store_path.with_name("scan_state.json").write_text(
        json.dumps({"two": datetime.now(UTC).isoformat()})
    )
    cycle(respect_schedule=True, discovery_only=True)
    after = sorted(item.project_key for item in queue.load())
    print("scheduled queue", before, "->", after)
    assert after == before


def test_manual_status(sandbox):
    _project, _repo, _task, _sessions, client = sandbox
    cycle(discovery_only=True)
    response = client.patch("/api/tasks/TASK-1001", json={"workflow_status": "ON_HOLD"})
    assert response.status_code == 200, response.text
    print("PATCH", response.json()["task"]["workflow_status"])
    response = client.get("/api/projects/one/tasks")
    assert response.status_code == 200, response.text
    print("GET", response.status_code, response.json()["tasks"][0]["workflow_status"])
    assert response.json()["tasks"][0]["workflow_status"] == "ON_HOLD"


def test_cancelled_execution(sandbox):
    _project, _repo, _task, _sessions, client = sandbox
    cycle(discovery_only=True)
    response = client.patch("/api/tasks/TASK-1001", json={"workflow_status": "CANCELLED"})
    assert response.status_code == 200, response.text
    assert response.json()["task"]["workflow_status"] == "CANCELLED"
    Path("data/context_queue/scan_state.json").write_text("{}")
    result = cycle(respect_schedule=True)
    print("cancelled run", [(run.task_id, run.overall_status) for run in result.runs])
    assert not result.runs


def test_firebase_fail(sandbox):
    project, _repo, _task, sessions, _client = sandbox
    project["sources"] = [{"type": "crashlytics", "enabled": True}]
    project["firebase_project_id"] = "example"
    save_projects_config([project])
    with sessions() as session:
        save_or_update_issue(
            session,
            CrashIssue(
                project_key="one",
                firebase_project_id="example",
                issue_id="old",
                title="Old data",
                issue_url="https://example.invalid",
                events_count=23,
            ),
        )
    failure = {"synced_projects": 0, "errors": [{"project": "one", "error": "login required"}]}
    with patch("app.orchestrator.sync_crashlytics", new=AsyncMock(return_value=failure)):
        result = cycle()
    with sessions() as session:
        print("recorded discovery", session.query(DiscoveryCycleModel).one().status)
    print(
        "failed sync",
        result.login_required,
        [(run_status.source, run_status.status) for run_status in result.collection.statuses],
        [(response.task_id, response.overall_status) for response in result.runs],
    )
    assert result.login_required
    assert not result.runs


def test_pr_states(sandbox):
    _project, _repo, _task, sessions, _client = sandbox
    cycle(discovery_only=True)
    clusters = [item.model_dump(mode="json") for item in EventBufferQueue().load()]
    observed = []
    for run_status in ["AUTO_MERGE_REQUESTED", "PR_CLOSED", "AUTO_MERGED"]:
        run_data = {
            "run_id": "run_" + run_status,
            "cluster_id": clusters[0]["cluster_id"],
            "project_key": "one",
            "dry_run": False,
            "overall_status": run_status,
        }
        with sessions() as session:
            task_model = sync_tasks_for_project(session, "one", clusters, [run_data])[0]
            info = serialize_task(task_model, run_data)
            print(run_status, info["lifecycle_status"], info["workflow_status"], info["raw_status"])
            observed.append(info["workflow_status"])
    assert observed == ["IN_REVIEW", "BLOCKED", "DONE"]


def test_retry_missing_cluster(sandbox):
    _project, _repo, _task, _sessions, client = sandbox
    cycle(discovery_only=True)
    EventBufferQueue().save([])
    response = client.post("/api/tasks/TASK-1001/retry-step?project_key=one", json={"from_step": 3})
    print("missing queue retry", response.status_code, response.text[:230])
    assert response.status_code in {200, 202, 400, 404, 409, 422}, response.text


def _executor(cmd, repo, **kwargs):
    if cmd == ["mock-edit"]:
        (Path(repo) / "demo.txt").write_text("after\n")
    return subprocess.CompletedProcess(cmd, 0, "ok", "")


def prepare_live_run(project, executor="mock-edit", **kwargs):
    cluster = cycle(discovery_only=True).collection.clusters[0]
    runner = ConstrainedFourStepRunner(agent_settings=AgentSettings(enable_agent_execution=False))
    config = ConstraintConfig(
        repository_path=project["repository_path"],
        dry_run=False,
        max_retries=0,
        executor_command=[executor],
        auto_create_pr=False,
        **kwargs,
    )
    return cluster, runner, config


def test_successful_retry_finishes_checklist(sandbox):
    project, _repo, task, _sessions, _client = sandbox
    cluster, runner, cfg = prepare_live_run(
        project, mechanical_checks=[["mock-check"]], verify_commands=[["verify"]]
    )
    fail = subprocess.CompletedProcess(["verify"], 1, "not yet", "")
    with (
        patch.object(pipeline, "run_agent", side_effect=_executor),
        patch("app.constrained_runner.verifier.run_agent", return_value=fail),
    ):
        old = runner.run(cluster, cfg)
    assert old.overall_status == "VERIFICATION_FAILED"
    assert task.read_text().startswith("- [ ]")
    with patch("app.constrained_runner.verifier.run_agent", side_effect=_executor):
        new = runner.resume_from_step(old.run_id, cluster, cfg, 4)
    print(
        "successful retry",
        new.overall_status,
        new.steps[-1].details["changed_files"],
        task.read_text(),
    )
    assert new.overall_status == "VERIFIED_READY_FOR_PR"
    assert task.read_text().startswith("- [x]")


def test_normal_checklist(sandbox):
    project, repo, task, _sessions, _client = sandbox
    cluster, runner, cfg = prepare_live_run(project, mechanical_checks=[["mock-check"]])
    with patch.object(pipeline, "run_agent", side_effect=_executor):
        run = runner.run(cluster, cfg)
    print("normal finish", run.overall_status, task.read_text())
    assert run.overall_status == "VERIFIED_READY_FOR_PR" and task.read_text().startswith("- [x]")
    assert (repo / "demo.txt").read_text() == "before\n"


def test_policy_empty_patch_should_not_finish_fix(sandbox):
    """Proposed policy for a requested code fix with no task-specific evidence."""
    project, _repo, task, _sessions, _client = sandbox
    cluster, runner, cfg = prepare_live_run(
        project, executor="mock-noop", mechanical_checks=[["mock-check"]]
    )
    with patch.object(pipeline, "run_agent", side_effect=_executor):
        run = runner.run(cluster, cfg)
    print("no-op", run.overall_status, run.steps[-1].details["changed_files"], task.read_text())
    assert task.read_text().startswith("- [ ]")


def test_no_evidence_keep_patch(sandbox):
    project, _repo, _task, _sessions, _client = sandbox
    cluster, runner, cfg = prepare_live_run(project)
    with patch.object(pipeline, "run_agent", side_effect=_executor):
        old = runner.run(cluster, cfg)
    assert old.overall_status == "VERIFICATION_INSUFFICIENT"
    folder = Path(old.artifacts_dir)
    print(
        "insufficient verification",
        old.overall_status,
        "worktree exists:",
        (folder / "worktree").exists(),
        "attempt:",
        (folder / "attempt_1.patch").exists(),
        "verified:",
        (folder / "verified.patch").exists(),
    )
    cfg.verify_commands = [["verify"]]
    with (
        patch.object(pipeline, "run_agent", side_effect=_executor),
        patch("app.constrained_runner.verifier.run_agent", side_effect=_executor),
    ):
        new = runner.resume_from_step(old.run_id, cluster, cfg, 4)
    print(
        "retry after insufficient", new.overall_status, new.steps[-1].details.get("changed_files")
    )
    assert new.steps[-1].details.get("changed_files") == ["demo.txt"]


def test_policy_crashlytics_enabled_after_edit(sandbox):
    """Proposed parity with create for a source that was disabled by default."""
    from app.config import project_sources

    _project, repo, _task, _sessions, client = sandbox
    response = client.post(
        "/api/settings/projects", json={"key": "late", "repository_path": str(repo)}
    )
    assert response.status_code == 200, response.text
    response = client.patch(
        "/api/settings/projects/late",
        json={"firebase_project_id": "example-firebase", "crashlytics_backend": "firebase_cli"},
    )
    assert response.status_code == 200, response.text
    saved = next(project for project in load_projects() if project["key"] == "late")
    sources = [session["type"] for session in project_sources(saved)]
    print("firebase after edit", saved["firebase_project_id"], sources)
    assert "crashlytics" in sources


def test_saved_cluster_round_trip(sandbox):
    from pydantic import ValidationError

    from app.context_collector.base import EventCluster

    _project, repo, _task, _sessions, _client = sandbox
    cluster = cycle(discovery_only=True).collection.clusters[0]
    runner = ConstrainedFourStepRunner(agent_settings=AgentSettings(enable_agent_execution=True))
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=False)
    folder = Path("data/runs/check-triage")
    folder.mkdir(parents=True)
    step, _branch = runner.step_1_guard_environment(cluster, cfg, folder)
    with patch.object(pipeline, "resolve_step_agents", return_value=[]):
        runner._run_step1_triage_agent(
            cluster, pipeline.classify_track(cluster.category), cfg, step, folder
        )
    try:
        restored = EventCluster.model_validate_json((folder / "cluster_events.json").read_text())
    except ValidationError as exc:
        print("snapshot missing", [e["loc"] for e in exc.errors()])
        raise
    assert restored.root_cause_key == cluster.root_cause_key


def test_live_check_prevents_delivery(sandbox):
    project, _repo, task, _sessions, _client = sandbox
    cluster, runner, cfg = prepare_live_run(
        project, mechanical_checks=[["mock-check"]], verify_commands=[["verify"]]
    )
    cfg.auto_create_pr = True
    fail = subprocess.CompletedProcess(["verify"], 1, "bad", "")
    with (
        patch.object(pipeline, "run_agent", side_effect=_executor),
        patch("app.constrained_runner.verifier.run_agent", return_value=fail),
        patch.object(pipeline, "commit_push_and_create_pr") as publish,
        patch.object(pipeline, "run_runtime_verifier") as runtime,
        patch.object(pipeline, "run_verifier_agent") as ai,
    ):
        run = runner.run(cluster, cfg)
    assert run.overall_status == "VERIFICATION_FAILED"
    assert all(not hook.called for hook in [publish, runtime, ai])
    assert task.read_text().startswith("- [ ]")


def test_policy_create_preserves_delivery_settings(sandbox):
    """Expect the same explicit policy fields to be honored on create and edit."""
    _project, repo, _task, _sessions, client = sandbox
    opts = {
        "protected_branches": ["main", "release/*"],
        "max_retries": 0,
        "runtime_verifier": {"enabled": True, "mode": "flutter_mobile"},
    }
    response = client.post(
        "/api/settings/projects", json={"key": "new", "repository_path": str(repo), **opts}
    )
    assert response.status_code == 200, response.text
    settings = next(project for project in load_projects() if project["key"] == "new")["execution"]
    print("settings on create", settings)
    assert {k: settings.get(k) for k in opts} == opts


def test_ios_missing_pid(sandbox):
    import plistlib

    from app.constrained_runner import runtime_verifier as rv

    _project, repo, _task, _sessions, _client = sandbox
    bundle = repo / "build/ios/iphonesimulator/Runner.app"
    bundle.mkdir(parents=True)
    (bundle / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "example.test"}))
    cfg = rv.RuntimeVerifierConfig(enabled=True, mode="flutter_mobile")

    def sim(argv, **kwargs):
        if "screenshot" in argv:
            Path(argv[-1]).write_bytes(b"sample")
        return subprocess.CompletedProcess(argv, 0, "launched without process identifier", "")

    with (
        patch.object(rv, "_detect_flutter_device", return_value=("test-device", "ios", True)),
        patch.object(rv.shutil, "which", side_effect=lambda name: name),
        patch.object(rv.subprocess, "run", side_effect=sim),
        patch.object(rv.time, "sleep"),
        patch.object(rv.os, "kill") as check,
    ):
        result = rv.run_runtime_verifier(repo, cfg, Path("out"))
    print(
        "iOS no PID",
        result.passed,
        "process checks:",
        check.call_count,
        result.mobile_output[-170:],
    )
    assert result.executed and not result.passed
    check.assert_not_called()


def test_source_failure_keeps_last_queue(sandbox):
    _project, _repo, task, _sessions, _client = sandbox
    first = cycle(discovery_only=True)
    task.unlink()
    latest = cycle()
    assert latest.collection.statuses[0].status == "error"
    assert not latest.runs
    assert EventBufferQueue().load()[0].cluster_id == first.collection.clusters[0].cluster_id


def test_mobile_timeout_is_recorded(sandbox):
    from app.constrained_runner.models import RuntimeVerifierConfig

    project, _repo, _task, _sessions, _client = sandbox
    cluster, runner, cfg = prepare_live_run(
        project,
        mechanical_checks=[["mock-check"]],
        runtime_verifier=RuntimeVerifierConfig(enabled=True, mode="flutter_mobile"),
    )
    from app.constrained_runner import runtime_verifier as rv

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("flutter devices", 20)

    with (
        patch.object(pipeline, "run_agent", side_effect=_executor),
        patch.object(rv, "_detect_flutter_device", side_effect=timeout),
        patch.object(
            rv.shutil, "which", side_effect=lambda name: "flutter" if name == "flutter" else None
        ),
    ):
        try:
            result = runner.run(cluster, cfg)
        except subprocess.TimeoutExpired:
            raw = json.loads(next(Path("data/runs").glob("*/report.json")).read_text())
            print("timeout", raw["overall_status"], raw.get("current_step"))
            raise
    assert result.overall_status in {"VERIFICATION_FAILED", "BLOCKED", "VERIFICATION_INSUFFICIENT"}


def test_protected_base_keeps_auto_merge_off(sandbox):
    from app.constrained_runner.verifier import PrGateOutcome

    project, _repo, _task, _sessions, _client = sandbox
    cluster, runner, cfg = prepare_live_run(
        project, mechanical_checks=[["mock-check"]], verify_commands=[["verify"]]
    )
    cfg.auto_create_pr = True
    cfg.auto_merge = True
    fake_pr = PrGateOutcome(
        committed=True, pushed=True, pr_created=True, pr_url="https://example.invalid/pr/1"
    )
    with (
        patch.object(pipeline, "run_agent", side_effect=_executor),
        patch("app.constrained_runner.verifier.run_agent", side_effect=_executor),
        patch.object(pipeline, "commit_push_and_create_pr", return_value=fake_pr) as publish,
    ):
        report = runner.run(cluster, cfg)
    assert report.overall_status == "PR_CREATED"
    publish.assert_called_once()
    assert publish.call_args.kwargs["base_branch"] == "main"
    assert publish.call_args.kwargs["auto_merge"] is False


def test_changed_checklist_preserved(sandbox):
    project, _repo, task, _sessions, _client = sandbox
    cluster, runner, cfg = prepare_live_run(project, mechanical_checks=[["mock-check"]])
    changed = "- [ ] New task on the same line\n"
    task.write_text(changed)
    with patch.object(pipeline, "run_agent", side_effect=_executor):
        report = runner.run(cluster, cfg)
    assert report.overall_status == "CHECKLIST_UPDATE_FAILED"
    assert task.read_text() == changed


def test_project_scoped_cluster_ids():
    from app.context_collector.base import ContextEvent

    events = [
        ContextEvent(
            event_id="same",
            source="file",
            project_key=key,
            title="Issue",
            fingerprint="same-fingerprint",
        )
        for key in ("one", "two")
    ]
    groups = EventBufferQueue().cluster_events(events)
    assert len(groups) == 2
    assert len({group.cluster_id for group in groups}) == 2
    assert {group.project_key for group in groups} == {"one", "two"}
