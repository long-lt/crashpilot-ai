import asyncio
import sys
from unittest.mock import MagicMock

import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import collector, firebase_cli
from app.db.database import Base
from app.db.models import CrashDetailModel, IssueModel
from app.firebase_cli import (
    FirebaseCliAuthError,
    FirebaseCliClient,
    parse_mcp_event_detail,
    resolve_firebase_mcp_command,
)


def test_resolve_firebase_mcp_command_prefers_v15_global(monkeypatch):
    monkeypatch.setattr(firebase_cli.shutil, "which", lambda name: f"/usr/local/bin/{name}")
    monkeypatch.setattr(firebase_cli, "_firebase_major_version", lambda _p: 15)
    assert resolve_firebase_mcp_command() == [
        "/usr/local/bin/firebase",
        "mcp",
        "--only",
        "core,crashlytics",
    ]


def test_resolve_firebase_mcp_command_falls_back_to_npx_for_v14(monkeypatch):
    monkeypatch.setattr(firebase_cli.shutil, "which", lambda name: f"/usr/local/bin/{name}")
    monkeypatch.setattr(firebase_cli, "_firebase_major_version", lambda _p: 14)
    assert resolve_firebase_mcp_command() == [
        "/usr/local/bin/npx",
        "-y",
        "firebase-tools@latest",
        "mcp",
        "--only",
        "core,crashlytics",
    ]


def test_parse_mcp_event_detail_parses_text_frames_and_yaml_fields():
    raw_event = {
        "eventId": "evt-99",
        "eventTime": "2026-11-26T01:02:03Z",
        "version": yaml.safe_dump({"displayVersion": "3.2.1", "displayName": "3.2.1 (45)"}),
        "operatingSystem": yaml.safe_dump({"displayName": "Android 15"}),
        "device": yaml.safe_dump({"displayName": "Google Pixel 9"}),
        "blameFrame": yaml.safe_dump({"file": "lib/home.dart", "line": 88}),
        "exceptions": (
            "StateError: Bad state\n"
            "at HomeController.load (lib/home.dart:88)\n"
            "at main (lib/main.dart:12)"
        ),
        "logs": "[2026-11-26T01:02:00Z] Opening home screen\n[2026-11-26T01:02:02Z] Load failed",
        "customKeys": yaml.safe_dump({"env": "prod"}),
    }

    detail = parse_mcp_event_detail("issue-1", raw_event)
    assert detail.issue_id == "issue-1"
    assert detail.event_id == "evt-99"
    assert detail.app_version == "3.2.1"
    assert detail.os_version == "Android 15"
    assert detail.device_model == "Google Pixel 9"
    assert detail.blame_file == "lib/home.dart"
    assert detail.blame_line == 88
    assert len(detail.frames) == 2
    assert detail.frames[0].file_path == "lib/home.dart"
    assert detail.frames[0].line_number == 88
    assert detail.frames[0].is_app_code is True
    assert len(detail.logs) == 2
    assert detail.keys == {"env": "prod"}


def test_firebase_cli_sync_fetches_apps_issues_and_detail_without_browser(monkeypatch):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    open_session = sessionmaker(bind=engine)

    app_id = "1:123:android:abc"
    project = {
        "key": "demo",
        "firebase_project_id": "demo-project",
        "platform": "flutter",
        "console_url": "https://console.firebase.google.com/project/demo-project/crashlytics/app/android:com.demo/issues",
    }

    calls: list[tuple[str, dict]] = []

    class FakeCliClient(FirebaseCliClient):
        def __init__(self):
            super().__init__(command=["firebase", "mcp"])

        def start(self):
            pass

        def close(self):
            pass

        def call_tool(self, name: str, arguments=None) -> str:
            arguments = arguments or {}
            calls.append((name, arguments))
            if name == "firebase_update_environment":
                return "Updated active project."
            if name == "firebase_list_apps":
                return yaml.safe_dump(
                    [
                        {"appId": app_id, "platform": "ANDROID", "namespace": "com.demo"},
                        {"appId": "1:123:ios:def", "platform": "IOS", "namespace": "com.demo"},
                    ]
                )
            if name == "crashlytics_get_report":
                groups = [
                    {
                        "issue": {
                            "id": "main-issue",
                            "title": "NullPointerException",
                            "subtitle": "HomeActivity.kt",
                            "errorType": "FATAL",
                            "state": "OPEN",
                            "uri": "https://console.firebase.google.com/issues/main-issue",
                        },
                        "metrics": [{"eventsCount": "25", "impactedUsersCount": "7"}],
                    },
                    {
                        "issue": {
                            "id": "second-issue",
                            "title": "FormatException",
                            "errorType": "NON_FATAL",
                            "state": "OPEN",
                            "uri": "https://console.firebase.google.com/issues/second-issue",
                        },
                        "metrics": [{"eventsCount": "5", "impactedUsersCount": "2"}],
                    },
                ]
                return yaml.safe_dump({"name": "topIssues", "groups": yaml.safe_dump(groups)})
            if name == "crashlytics_list_events":
                return yaml.safe_dump(
                    [
                        {
                            "eventId": "evt-1",
                            "version": yaml.safe_dump({"displayVersion": "1.5.0"}),
                            "operatingSystem": yaml.safe_dump({"displayName": "Android 14"}),
                            "device": yaml.safe_dump({"displayName": "Samsung S24"}),
                            "exceptions": "NullPointerException: missing\nat Home.run (lib/home.dart:33)",
                        }
                    ]
                )
            raise AssertionError(f"Unexpected tool call: {name}")

    monkeypatch.setenv("CRASHPILOT_CRASHLYTICS_BACKEND", "firebase_cli")
    monkeypatch.setattr(collector, "FirebaseCliClient", FakeCliClient)
    monkeypatch.setattr(collector, "load_projects", lambda path: [project])
    monkeypatch.setattr(collector, "init_db", lambda: None)
    monkeypatch.setattr(collector, "SessionLocal", open_session)
    monkeypatch.setattr(
        collector,
        "FirebaseBrowser",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Firebase CLI sync opened browser")),
    )

    result = asyncio.run(collector.sync_crashlytics(fetch_details_limit=1))
    assert result == {
        "synced_projects": 1,
        "total_issues_found": 2,
        "details_extracted": 1,
        "errors": [],
    }
    assert [name for name, _ in calls] == [
        "firebase_update_environment",
        "firebase_list_apps",
        "crashlytics_get_report",
        "crashlytics_list_events",
    ]
    assert calls[2][1]["appId"] == app_id
    assert calls[2][1]["report"] == "topIssues"
    assert calls[3][1]["filter"] == {"issueId": "main-issue"}

    with open_session() as db:
        issue = db.query(IssueModel).filter_by(provider_issue_id="main-issue", firebase_app_id=app_id).one()
        assert (issue.platform, issue.issue_type, issue.events_count, issue.users_count) == (
            "android",
            "fatal",
            25,
            7,
        )
        detail = db.query(CrashDetailModel).one()
        assert (detail.event_id, detail.app_version, detail.blame_file, detail.blame_line) == (
            "evt-1",
            "1.5.0",
            "lib/home.dart",
            33,
        )
    engine.dispose()


def test_firebase_cli_auth_error_surfaces_login_required(monkeypatch):
    class UnauthClient(FirebaseCliClient):
        def __init__(self):
            super().__init__(command=["firebase", "mcp"])

        def start(self):
            pass

        def close(self):
            pass

        def call_tool(self, name: str, arguments=None) -> str:
            raise FirebaseCliAuthError("Firebase CLI login required. Run ./run.sh login.")

    project = {"key": "demo", "firebase_project_id": "demo-project", "platform": "android"}
    monkeypatch.setenv("CRASHPILOT_CRASHLYTICS_BACKEND", "firebase_cli")
    monkeypatch.setattr(collector, "FirebaseCliClient", UnauthClient)
    monkeypatch.setattr(collector, "load_projects", lambda path: [project])
    monkeypatch.setattr(collector, "init_db", lambda: None)
    monkeypatch.setattr(collector, "SessionLocal", MagicMock())
    monkeypatch.setattr(collector, "sync_projects", lambda db, projects: None)

    result = asyncio.run(collector.sync_crashlytics())
    assert result["synced_projects"] == 0
    assert len(result["errors"]) == 1
    assert "login required" in result["errors"][0]["error"].lower()


def test_firebase_cli_jsonrpc_error_maps_401_to_auth_error():
    server = """
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    result = {}
    if request["method"] == "tools/call":
        result = {
            "isError": True,
            "content": [{"type": "text", "text": "HTTP Error: 401 Unauthenticated"}],
        }
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""
    with FirebaseCliClient([sys.executable, "-c", server], timeout=2) as client:
        try:
            client.call_tool("crashlytics_get_report", {"appId": "1:1:android:a", "report": "topIssues"})
            raise AssertionError("Expected FirebaseCliAuthError")
        except FirebaseCliAuthError as exc:
            assert "login required" in str(exc).lower()


def test_per_project_crashlytics_backend_config_and_validation(tmp_path):
    from app.config import (
        load_all_projects,
        resolve_crashlytics_backend,
        upsert_project_config,
    )

    cfg_path = tmp_path / "projects.yaml"
    saved = upsert_project_config(
        {
            "key": "app_cli",
            "name": "App CLI",
            "firebase_project_id": "proj-1",
            "crashlytics_backend": "firebase_cli",
        },
        path=str(cfg_path),
    )
    assert saved["crashlytics_backend"] == "firebase_cli"
    assert resolve_crashlytics_backend(saved) == "firebase_cli"

    updated = upsert_project_config(
        {"key": "app_cli", "crashlytics_backend": "browser"},
        path=str(cfg_path),
    )
    assert updated["crashlytics_backend"] == "browser"
    assert resolve_crashlytics_backend(updated) == "browser"
    assert load_all_projects(str(cfg_path))[0]["crashlytics_backend"] == "browser"

    try:
        upsert_project_config(
            {"key": "app_cli", "crashlytics_backend": "invalid_mode"},
            path=str(cfg_path),
        )
        raise AssertionError("Expected ValueError for invalid backend")
    except ValueError as exc:
        assert "không hợp lệ" in str(exc).lower()


def test_sync_crashlytics_dispatches_mixed_backends_per_project(monkeypatch):
    projects = [
        {"key": "p_cli", "firebase_project_id": "fb-cli", "crashlytics_backend": "firebase_cli"},
        {"key": "p_api", "firebase_project_id": "fb-api", "crashlytics_backend": "api"},
    ]
    called: dict[str, list[str]] = {"firebase_cli": [], "api": []}

    def fake_cli(projs, limit):
        called["firebase_cli"] = [p["key"] for p in projs]
        return {"synced_projects": 1, "total_issues_found": 3, "details_extracted": 1, "errors": []}

    def fake_api(projs, limit):
        called["api"] = [p["key"] for p in projs]
        return {"synced_projects": 1, "total_issues_found": 2, "details_extracted": 2, "errors": []}

    monkeypatch.setattr(collector, "init_db", lambda: None)
    monkeypatch.setattr(collector, "load_projects", lambda path: projects)
    monkeypatch.setattr(collector, "SessionLocal", MagicMock())
    monkeypatch.setattr(collector, "sync_projects", lambda db, projs: None)
    monkeypatch.setattr(collector, "_sync_firebase_cli", fake_cli)
    monkeypatch.setattr(collector, "_sync_api", fake_api)
    monkeypatch.setattr(
        collector,
        "FirebaseBrowser",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Browser should not start")),
    )

    result = asyncio.run(collector.sync_crashlytics(fetch_details_limit=2))
    assert called == {"firebase_cli": ["p_cli"], "api": ["p_api"]}
    assert result == {
        "synced_projects": 2,
        "total_issues_found": 5,
        "details_extracted": 3,
        "errors": [],
    }


def test_check_session_skips_login_when_no_crashlytics_project_enabled(monkeypatch):
    from app import config, main

    monkeypatch.setattr(
        config,
        "load_projects",
        lambda path=None: [
            {
                "key": "code_only",
                "enabled": True,
                "sources": [{"type": "crashlytics", "enabled": False}, {"type": "code_audit", "enabled": True}],
            }
        ],
    )
    monkeypatch.setattr(
        firebase_cli,
        "FirebaseCliClient",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Should not invoke Firebase CLI")),
    )
    assert asyncio.run(main.check_session()) == 0


def test_filter_crashlytics_issues_by_platform():
    from app.api import server
    from app.db.repository import get_all_issues, save_or_update_issue, sync_projects
    from app.models.issue import CrashIssue

    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    open_session = sessionmaker(bind=engine)
    with open_session() as db:
        sync_projects(db, [{"key": "demo", "firebase_project_id": "fb-demo"}])
        save_or_update_issue(
            db,
            CrashIssue(
                issue_id="iss-and",
                project_key="demo",
                firebase_project_id="fb-demo",
                platform="android",
                title="Android crash",
                events_count=20,
                issue_url="https://example.test/and",
            ),
        )
        save_or_update_issue(
            db,
            CrashIssue(
                issue_id="iss-ios",
                project_key="demo",
                firebase_project_id="fb-demo",
                platform="ios",
                title="iOS crash",
                events_count=10,
                issue_url="https://example.test/ios",
            ),
        )

        assert [i.issue_id for i in get_all_issues(db, "demo")] == ["iss-and", "iss-ios"]
        assert [i.issue_id for i in get_all_issues(db, "demo", platform="android")] == ["iss-and"]
        assert [i.issue_id for i in get_all_issues(db, "demo", platform="IOS")] == ["iss-ios"]

        api_android = server.list_issues("demo", None, db, platform="android")
        api_ios = server.list_issues("demo", None, db, platform="ios")
        assert [i["issue_id"] for i in api_android] == ["iss-and"]
        assert [i["issue_id"] for i in api_ios] == ["iss-ios"]
    engine.dispose()


def test_run_filtered_tasks_api_queues_only_selected_cluster_ids(monkeypatch):
    from app.api import server
    from app.context_collector import ContextEvent, EventBufferQueue, EventCategory, EventCluster

    c_and = EventCluster(
        cluster_id="cls_and",
        root_cause_key="demo::crash::and",
        category=EventCategory.CRASH,
        project_key="demo",
        title="Android crash",
        total_impact=10,
        event_count=1,
        sources=["crashlytics"],
        events=[
            ContextEvent(
                event_id="e1",
                source="crashlytics",
                category=EventCategory.CRASH,
                severity="high",
                project_key="demo",
                title="Android crash",
                body="trace",
                metadata={"platform": "android"},
            )
        ],
    )
    c_ios = EventCluster(
        cluster_id="cls_ios",
        root_cause_key="demo::crash::ios",
        category=EventCategory.CRASH,
        project_key="demo",
        title="iOS crash",
        total_impact=8,
        event_count=1,
        sources=["crashlytics"],
        events=[
            ContextEvent(
                event_id="e2",
                source="crashlytics",
                category=EventCategory.CRASH,
                severity="high",
                project_key="demo",
                title="iOS crash",
                body="trace",
                metadata={"platform": "ios"},
            )
        ],
    )
    queued_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(EventBufferQueue, "load", lambda self: [c_and, c_ios])
    monkeypatch.setattr(
        server,
        "_queue_cycle",
        lambda pk, cid: (
            queued_calls.append((pk, cid))
            or {"queued": True, "reason": None, "project_key": pk, "cluster_id": cid}
        ),
    )

    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    open_session = sessionmaker(bind=engine)
    with open_session() as db:
        res = asyncio.run(
            server.execute_filtered_tasks_api(
                "demo",
                {"cluster_ids": ["cls_ios", "cls_not_exist"]},
                db=db,
            )
        )
    assert res["queued"] is True
    assert res["cluster_ids"] == ["cls_ios"]
    assert res["count"] == 1
    assert queued_calls == [("demo", "cls_ios")]
    engine.dispose()


def test_workflow_statuses_missing_repo_is_todo_and_failure_info(tmp_path):
    from app.db.models import TaskModel
    from app.db.task_lifecycle import (
        derive_task_status_from_run,
        extract_failure_info,
        map_workflow_status,
    )

    missing_repo_run = {
        "run_id": "run_missing_repo",
        "overall_status": "BLOCKED",
        "steps": [
            {
                "step_number": 1,
                "name": "Scope & Constraint Guard",
                "status": "blocked",
                "summary": "Repository không tồn tại: ",
                "details": {},
            }
        ],
    }
    assert derive_task_status_from_run(missing_repo_run) == ("ready", "TODO")
    assert extract_failure_info(missing_repo_run, runs_dir=tmp_path) is None
    t_missing = TaskModel(
        task_id="TASK-1019",
        project_key="demo",
        cluster_id="c1",
        dedup_key="k1",
        title="No repo",
        status="failed",
        raw_status="BLOCKED",
    )
    assert map_workflow_status(t_missing, missing_repo_run) == "TODO"

    # Real step 4 failure with existing worktree -> can_resume=True from step 4
    run_dir = tmp_path / "run_step4_fail"
    (run_dir / "worktree").mkdir(parents=True)
    step4_fail_run = {
        "run_id": "run_step4_fail",
        "overall_status": "VERIFICATION_FAILED",
        "steps": [
            {"step_number": 1, "name": "Scope", "status": "passed", "summary": "OK", "details": {}},
            {"step_number": 2, "name": "Brief", "status": "passed", "summary": "OK", "details": {}},
            {"step_number": 3, "name": "Exec", "status": "passed", "summary": "OK", "details": {}},
            {
                "step_number": 4,
                "name": "Independent Verification & PR Gate",
                "status": "failed",
                "summary": "Verifier failed",
                "details": {"verifier_agent": {"error": "RESOURCE_EXHAUSTED 429"}},
            },
        ],
    }
    info = extract_failure_info(step4_fail_run, runs_dir=tmp_path)
    assert info is not None
    assert info["step_number"] == 4
    assert info["step_code"] == "Bước 4"
    assert info["can_resume"] is True
    assert info["resume_step"] == 4
    assert "RESOURCE_EXHAUSTED" in info["detail"]

    t_blocked = TaskModel(
        task_id="TASK-1011",
        project_key="demo",
        cluster_id="c2",
        dedup_key="k2",
        title="Step 4 fail",
        status="failed",
        raw_status="VERIFICATION_FAILED",
    )
    assert map_workflow_status(t_blocked, step4_fail_run) == "BLOCKED"
    t_hold = TaskModel(
        task_id="TASK-1012",
        project_key="demo",
        cluster_id="c3",
        dedup_key="k3",
        title="On hold",
        status="on_hold",
        raw_status="ON_HOLD",
    )
    assert map_workflow_status(t_hold, None) == "ON_HOLD"


def test_step4_fail_fast_stops_at_4a_without_running_4b_or_4c(tmp_path, monkeypatch):
    import subprocess

    from app.constrained_runner import pipeline as pl
    from app.constrained_runner.models import AgentTrack, ConstraintConfig, StepResult, StepStatus
    from app.constrained_runner.verifier import VerificationResult
    from app.context_collector import EventCategory, EventCluster

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "a.dart").write_text("void main() {}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "a.dart").write_text("void main() { print(1); }\n", encoding="utf-8")

    art = tmp_path / "art"
    art.mkdir()
    brief = art / "brief.md"
    brief.write_text("# Brief", encoding="utf-8")

    monkeypatch.setattr(
        pl,
        "run_independent_verification",
        lambda **_kw: VerificationResult(
            passed=False,
            diff_violations=[],
            checks=[{"cmd": "flutter test --no-pub", "exit_code": 1, "passed": False, "output_tail": "1 test failed"}],
        ),
    )
    monkeypatch.setattr(
        pl,
        "run_runtime_verifier",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("4B must NOT run when 4A fails")),
    )
    monkeypatch.setattr(
        pl,
        "run_verifier_agent",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("4C must NOT run when 4A fails")),
    )

    runner = pl.ConstrainedFourStepRunner(runs_dir=tmp_path / "runs")
    cluster = EventCluster(
        cluster_id="cls_ff",
        root_cause_key="demo::ff",
        category=EventCategory.CRASH,
        project_key="demo",
        title="Fail fast test",
        total_impact=1,
        event_count=1,
        sources=["crashlytics"],
        events=[],
    )
    step3 = StepResult(step_number=3, name="Exec", status=StepStatus.PASSED, summary="OK", details={})
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=True)

    step4, final_status, pr_url, feedback = runner.step_4_verify_and_pr_gate(
        cluster, AgentTrack.BUG_FIX, cfg, "branch-1", brief, step3, art, None, attempt_no=1
    )
    assert final_status == "VERIFICATION_FAILED"
    assert pr_url is None
    assert step4.details["stage_4a"] == "FAIL"
    assert step4.details["stage_4b"] == "BLOCKED"
    assert step4.details["stage_4c"] == "BLOCKED"
    assert "Dừng tại 4A" in step4.summary
    assert "1 test failed" in feedback
