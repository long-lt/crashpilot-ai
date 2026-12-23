import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.server import get_issue_detail, health_check, list_issues, list_projects
from app.db.database import Base
from app.db.repository import save_crash_detail, save_or_update_issue, sync_projects
from app.models.issue import CrashDetail, CrashIssue


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()


def test_health_check():
    res = health_check()
    assert res["status"] == "ok"


def test_api_projects_and_issues_flow(db_session):
    sync_projects(
        db_session,
        [
            {
                "key": "app_one",
                "name": "TA App",
                "firebase_project_id": "ta-internal",
                "console_url": "https://console.firebase.google.com/project/ta-internal/crashlytics",
                "platform": "flutter",
                "enabled": True,
            }
        ],
    )
    save_or_update_issue(
        db_session,
        CrashIssue(
            issue_id="abc123",
            project_key="app_one",
            firebase_project_id="ta-internal",
            title="FlutterError",
            events_count=7,
            users_count=3,
            issue_url="https://console.firebase.google.com/.../issues/abc123",
        ),
    )
    save_crash_detail(
        db_session,
        "app_one",
        CrashDetail(
            issue_id="abc123",
            app_version="1.1.36",
            blame_file="upload_files_services.dart",
            blame_line=45,
            stack_trace_raw="UploadFilesService.uploadFiles (upload_files_services.dart:45)",
        ),
    )

    projects = list_projects(db=db_session)
    assert len(projects) == 1
    assert projects[0]["issue_count"] == 1

    issues = list_issues(project_key="app_one", issue_type=None, db=db_session)
    assert len(issues) == 1
    assert issues[0]["issue_id"] == "abc123"
    assert issues[0]["has_details"] is True

    detail = get_issue_detail("abc123", db=db_session)
    assert detail["latest_detail"]["blame_file"] == "upload_files_services.dart"

    with pytest.raises(HTTPException) as exc:
        get_issue_detail("non_existent", db=db_session)
    assert exc.value.status_code == 404


@pytest.mark.parametrize(("status", "group"), [
    ("PR_CREATED", "pending"), ("PUSHED_BRANCH", "completed"),
    ("VERIFIED_NO_CHANGES", "completed"), ("VERIFIED_READY_FOR_PR", "completed"),
    ("DRY_RUN_VERIFIED", "preview"), ("PR_CREATE_FAILED", "failed"),
    ("CHECKLIST_UPDATE_FAILED", "failed"), ("CHECKLIST_UPDATE_PENDING", "pending"),
])
def test_runner_outcomes_on_dashboard(status, group):
    from app.api.server import _run_status
    from app.constrained_runner.models import classify_run_status
    assert classify_run_status(status) == group
    assert classify_run_status(_run_status({"overall_status": "VERIFIED_NO_CHANGES", "dry_run": True})) == "preview"


def test_dashboard_keeps_drafts_and_sends_project_scope(tmp_path, db_session, monkeypatch):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from app import config
    from app.api import server
    from app.constrained_runner import ConstrainedFourStepRunner
    from app.context_collector import EventBufferQueue

    project = {"key": "demo", "enabled": True, "execution": {"auto_merge": True}}
    monkeypatch.setattr(config, "load_all_projects", lambda: [project])
    save_or_update_issue(db_session, CrashIssue(issue_id="crash", project_key="demo", firebase_project_id="demo",
                                              title="Failure", issue_url="local"))
    save_crash_detail(db_session, "demo", CrashDetail(issue_id="crash", blame_file="widget.dart", blame_line=42))
    monkeypatch.setattr(EventBufferQueue, "load", lambda self: [])
    monkeypatch.setattr(ConstrainedFourStepRunner, "list_runs", lambda self: [])
    overview = server.get_dashboard_overview_api(None, db_session)
    detail = server.get_project_detail_overview_api("demo", db_session)
    steps = [{"step_number": n, "status": "passed"} for n in (1, 2, 3, 4)]
    detail["recent_tasks"] = [
        {"id": "first", "title": "First task", "source": "Code Scan", "status": "pending"},
        {"id": "second", "title": "Second task", "source": "Task File", "status": "completed",
         "latest_run": {"steps": steps, "overall_status": "VERIFIED_READY_FOR_PR"}},
    ]
    latest = detail["recent_tasks"][1]["latest_run"]
    latest.update(run_id="run-new", cluster_id="second", status_group="completed")
    old = {"run_id": "run-old", "cluster_id": "second", "status_group": "failed",
           "overall_status": "FAILED", "steps": [{"step_number": 3, "status": "failed",
           "details": {"attempts": [{"attempt": 1, "checks": [
               {"cmd": "dart analyze", "exit_code": 3, "output_tail": "old run only"}]}]}}]}
    detail["cycles"] = [latest, old]
    scheduler = {"enabled": True, "running": True, "phase": "checking_session", "interval_minutes": 30}
    overview["workers"]["scheduler"] = scheduler
    responses = {"/api/dashboard/overview": overview, "/api/projects/demo/overview": detail,
                 "/api/settings/agents": server.get_agent_settings_api(), "/api/sync/status": scheduler}
    overview["projects_overview"][0]["dry_run"] = False
    responses["/api/settings/agents"]["enable_agent_execution"] = False
    responses["/api/issues/crash"] = server.get_issue_detail("crash", db_session, "demo")
    responses["/api/issues/crash/diagnose"] = server.diagnose_issue("crash", db_session, "demo")
    requests = []
    project_updates = []
    def respond(route):
        url = urlsplit(route.request.url)
        if url.path == "/":
            route.fulfill(content_type="text/html", body=server.DASHBOARD_FILE.read_text())
        elif url.path == "/api/settings/projects/demo":
            project_updates.append(route.request.post_data_json)
            route.fulfill(json={"saved": True})
        elif url.path == "/api/sync/run":
            requests.append(url.query)
            route.fulfill(json={"queued": True})
        else:
            route.fulfill(json=responses.get(url.path, {}))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        page = browser.new_page()
        page.route("**/*", respond)
        page.goto("http://dashboard.test/")
        expect(page.locator("#cycle-text")).to_contain_text("Đang kiểm tra phiên Google")
        expect(page.locator("#mode-pill")).to_contain_text("Live")
        page.locator("#nav-projects").click()
        page.locator("#pd-run-btn").click()
        expect(page.locator("#pd-run-btn")).to_be_enabled()
        assert requests == ["project_key=demo"]
        page.locator('[data-subtab="tasks"]').click()
        picker = page.locator("#workflow-task")
        expect(page.locator(".task-inbox-row")).to_have_count(2)
        expect(picker).to_have_count(0)
        page.locator("#task-status-filter").select_option("DONE")
        expect(page.locator(".task-inbox-row")).to_have_count(1)
        page.locator('[data-pick-task="second"]').click()
        expect(page.locator(".task-heading")).to_contain_text("Second task")
        expect(page.locator(".task-inbox-row")).to_have_count(1)
        expect(page.locator(".task-subtab-btn")).to_have_count(4)
        expect(page.locator(".task-content")).to_contain_text("3.4")
        page.locator('[data-open-run="run-old"]').click()
        expect(page.locator("#pd-subtab-body")).to_contain_text("old run only")
        page.evaluate("() => refreshData({background:true})")
        expect(page.locator("#pd-subtab-body")).to_contain_text("run-old")
        page.locator("#run-task-back").click()
        expect(page.locator(".task-heading")).to_contain_text("Second task")
        page.locator('[data-subtab="verification"]').click()
        expect(page.locator('[data-pick-b4-task="second"]')).to_have_count(1)
        page.locator('[data-subtab="overview"]').click()
        expect(picker).to_have_count(0)
        page.locator('[data-task-filter="pending"]').click()
        expect(page.locator(".task-inbox-row")).to_have_count(1)
        page.locator('[data-pick-task="first"]').click()
        expect(page.locator(".task-heading")).to_contain_text("First task")
        page.locator('[data-subtab="tasks"]').click()
        page.locator('[data-issue-id="crash"]').click()
        page.locator("#inline-diagnose-btn").click()
        expect(page.locator("#inline-diagnose-out")).to_contain_text("widget.dart:42")
        page.evaluate("() => refreshData({background:true})")
        expect(page.locator("#inline-diagnose-out")).to_contain_text("widget.dart:42")
        assert page.evaluate('webUrl("ftp://example.test")') == ""
        assert page.evaluate('webUrl("https://example.test/")') == "https://example.test/"
        page.locator('[data-subtab="config"]').click()
        expect(page.locator("#ep-automerge")).to_be_checked()
        page.locator("#ep-automerge").uncheck()
        page.locator('#edit-project-form button[type="submit"]').click()
        expect(page.locator("#ep-automerge")).to_be_checked()  # fixture reloads the saved project
        assert project_updates[-1]["auto_merge"] is False
        assert "input_file_path" not in project_updates[-1]
        field = page.locator("#ep-name")
        field.fill("Bản nháp")
        field.press("ArrowLeft")
        caret = field.evaluate("el => el.selectionStart")
        await_refresh = "() => refreshData({background:true})"
        page.evaluate(await_refresh)
        expect(field).to_have_value("Bản nháp")
        expect(field).to_be_focused()
        assert field.evaluate("el => el.selectionStart") == caret
        page.locator("#nav-settings").click()
        agent = page.locator('[data-field="name"]').first
        agent.fill("Agent draft")
        page.evaluate(await_refresh)
        expect(agent).to_have_value("Agent draft")
        expect(agent).to_be_focused()
        page.locator("#add-pipe-agent-btn").click()
        expect(page.locator("#add-agent-modal")).to_have_class("modal-backdrop open")
        expect(page.locator("#aa-step")).to_be_visible()
        expect(page.locator("#aa-provider")).to_be_visible()
        expect(page.locator("#aa-model")).to_be_visible()
        page.locator("#aa-save-btn").click()
        expect(agent).to_have_value("Agent draft")
        page.locator('[data-remove-row^="agent_execution:"]').last.click()
        expect(agent).to_have_value("Agent draft")
        assert not page.locator("#mp-interval, #ep-interval, #pd-interval-select, [data-dash-interval]").count()
        scheduler.update(running=False, last_finished="2026-11-23T12:00:00", last_status="login_required")
        page.evaluate(await_refresh)
        expect(page.locator("#cycle-text")).to_contain_text("Cần đăng nhập Google")
        expect(page.locator("#cycle-text")).to_contain_text("30 phút")
        browser.close()


def test_duplicate_issue_ids_require_project(db_session):
    from app.api.server import diagnose_issue
    from app.db.models import IssueModel
    for key in ("alpha", "beta"):
        db_session.add(IssueModel(issue_id="same", project_key=key, firebase_project_id=key, title=key, issue_url="local"))
    db_session.commit()
    for handler in (get_issue_detail, diagnose_issue):
        with pytest.raises(HTTPException) as ambiguous:
            handler("same", db_session)
        assert ambiguous.value.status_code == 409
        with pytest.raises(HTTPException) as missing:
            handler("same", db_session, "missing")
        assert missing.value.status_code == 404
    assert get_issue_detail("same", db_session, "beta")["title"] == "beta"


@pytest.mark.parametrize(("peer", "host", "origin", "expected"), [
    ("127.0.0.1", "localhost", "http://localhost", 200),
    ("192.0.2.1", "localhost", "http://localhost", 403),
    ("127.0.0.1", "example.org", "http://example.org", 403),
    ("127.0.0.1", "localhost", "http://example.org", 403),
])
def test_dashboard_access_is_local_and_same_origin(peer, host, origin, expected):
    import asyncio

    from starlette.requests import Request
    from starlette.responses import Response

    from app.api.server import local_access_only
    req = Request({"type":"http", "method":"POST", "scheme":"http", "path":"/", "root_path":"",
                   "query_string":b"", "client":(peer, 1234), "server":("localhost", 80),
                   "headers":[(b"host",host.encode()),(b"origin",origin.encode())]})
    async def success(request):
        return Response(status_code=200)
    assert asyncio.run(local_access_only(req, success)).status_code == expected


def test_crash_collection_and_sync_respect_project_sources(db_session, tmp_path, monkeypatch):
    import asyncio

    from app import collector
    from app.context_collector.sources import crashlytics_source
    from app.orchestrator import build_collector_from_projects

    path = tmp_path / "tasks.md"
    path.write_text("- [ ] File task")
    projects = [{"key": "file", "sources": [{"type": "file", "path": str(path)}]},
                {"key": "crash", "sources": [{"type": "crashlytics"}]}]
    for project in projects:
        key = project["key"]
        save_or_update_issue(db_session, CrashIssue(issue_id="issue", project_key=key, firebase_project_id=key,
                                                   title="Crash", issue_url="local"))
    monkeypatch.setattr(crashlytics_source, "init_db", lambda: None)
    monkeypatch.setattr(crashlytics_source, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(crashlytics_source, "DATABASE_FILE", path)
    manager, _ = build_collector_from_projects(projects, store_path=tmp_path / "queue.json")
    assert {(c.project_key, c.title) for c in manager.collect_all().clusters} == {("file", "File task"), ("crash", "Crash")}
    monkeypatch.setattr(collector, "init_db", lambda: None)
    monkeypatch.setattr(collector, "load_projects", lambda path: projects)
    monkeypatch.setattr(collector, "FirebaseBrowser", lambda *a, **kw: pytest.fail("opened browser for file project"))
    assert asyncio.run(collector.sync_crashlytics(project_key="file"))["synced_projects"] == 0


def test_scoped_cli_and_constant_query_count(db_session):
    from sqlalchemy import event

    from app.db.models import IssueModel
    from app.main import _cli_issue
    for i in range(6):
        key = f"project-{i}"
        sync_projects(db_session, [{"key": key}])
        db_session.add(IssueModel(issue_id="same", project_key=key, firebase_project_id=key, title=key, issue_url="local"))
    db_session.commit()
    with pytest.raises(SystemExit, match="--project"):
        _cli_issue(db_session, "same", None)
    assert _cli_issue(db_session, "same", "project-2").title == "project-2"
    statements = []
    event.listen(db_session.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2]))
    assert len(list_projects(db_session)) == 6
    assert len(list_issues(None, None, db_session)) == 6
    assert len(statements) <= 4


def test_failed_firebase_project_does_not_skip_next(db_session, tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from app import collector
    monkeypatch.setenv("CRASHPILOT_CRASHLYTICS_BACKEND", "browser")
    monkeypatch.chdir(tmp_path)
    projects = [{"key": key, "firebase_project_id": key, "name": key, "console_url": "https://example.test/"+key}
                for key in ["bad", "good"]]
    page = AsyncMock()
    page.url = "https://example.test/good"
    page.goto.side_effect = [TimeoutError("fixture"), None]
    browser = AsyncMock()
    browser.start.return_value = page
    extractor = AsyncMock()
    extractor.is_login_required.return_value = False
    extractor.extract_issues_list.return_value = []
    monkeypatch.setattr(collector, "FirebaseBrowser", lambda *a, **kw: browser)
    monkeypatch.setattr(collector, "CrashlyticsExtractor", lambda page: extractor)
    monkeypatch.setattr(collector, "load_projects", lambda path: projects)
    monkeypatch.setattr(collector, "init_db", lambda: None)
    monkeypatch.setattr(collector, "SessionLocal", lambda: db_session)
    result = asyncio.run(collector.sync_crashlytics())
    assert result["synced_projects"] == 1
    assert result["errors"] == [{"project": "bad", "error": "fixture"}]
    browser.close.assert_awaited_once()


def test_task_lifecycle_6_tabs_verifications_and_hardening_rollback(tmp_path, db_session, monkeypatch):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from app import config
    from app.api import server
    from app.constrained_runner import ConstrainedFourStepRunner
    from app.constrained_runner.models import AgentTrack, PipelineRunReport, StepResult, StepStatus
    from app.context_collector import ContextEvent, EventBufferQueue, EventCategory, EventCluster
    from app.hardening import morning_sampler, rules_manager

    repo_dir = tmp_path / "demo_repo"
    repo_dir.mkdir()
    rules_path = tmp_path / "environment_rules.yaml"
    runs_dir = tmp_path / "runs"
    monkeypatch.setattr(rules_manager, "DEFAULT_ENV_RULES_PATH", rules_path)
    monkeypatch.setattr(config, "load_all_projects", lambda: [{
        "key": "demo",
        "name": "Demo App",
        "enabled": True,
        "platform": "flutter",
        "repository_path": str(repo_dir),
        "scan_interval_minutes": 30,
        "sources": [{"type": "code_audit", "enabled": True}],
        "execution": {"auto_run": False, "dry_run": False, "base_branch": "main"},
    }])

    cluster = EventCluster(
        cluster_id="cls_demo_1001",
        root_cause_key="demo::crash::image_cache.dart:12",
        category=EventCategory.CRASH,
        project_key="demo",
        title="Fix image cache memory leak",
        total_impact=15,
        event_count=3,
        sources=["crashlytics"],
        blame_file="lib/image_cache.dart",
        blame_line=12,
        events=[
            ContextEvent(
                event_id="ev1",
                source="crashlytics",
                category=EventCategory.CRASH,
                severity="high",
                project_key="demo",
                title="Fix image cache memory leak",
                body="ImageCache.putIfAbsent (lib/image_cache.dart:12)",
                impact_count=15,
            )
        ],
    )
    run_id = "run_cls_demo_1001_20261125T030000Z_abc123"
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "attempt_1.patch").write_text("--- a/pubspec.yaml\n+++ b/pubspec.yaml\n+user_defines:\n", encoding="utf-8")
    (run_dir / "verified.patch").write_text("--- a/lib/image_cache.dart\n+++ b/lib/image_cache.dart\n+  clearLiveImages();\n", encoding="utf-8")
    (run_dir / "brief.md").write_text("# Execution Brief\nFix image cache", encoding="utf-8")
    report = PipelineRunReport(
        run_id=run_id,
        cluster_id="cls_demo_1001",
        project_key="demo",
        cluster_impact=15,
        track=AgentTrack.BUG_FIX,
        repository_path=str(repo_dir),
        branch_name="crashpilot/" + run_id,
        dry_run=False,
        overall_status="VERIFICATION_FAILED",
        steps=[
            StepResult(step_number=1, name="Scope & Constraint Guard", status=StepStatus.PASSED, summary="Worktree OK", details={"base_branch": "main"}),
            StepResult(step_number=2, name="Context & Brief Synthesis", status=StepStatus.PASSED, summary="Brief OK", details={"mapped_files": ["lib/image_cache.dart"], "brief_path": str(run_dir / "brief.md")}),
            StepResult(step_number=3, name="Isolated Execution & Mechanical Checks", status=StepStatus.PASSED, summary="2 attempts", details={
                "selected_agent": "claude (Claude Code)",
                "attempts": [
                    {"attempt": 1, "executor": {"agent": "claude"}, "checks": [{"cmd": "dart analyze", "exit_code": 0, "passed": True}]},
                    {"attempt": 2, "executor": {"agent": "claude"}, "checks": [{"cmd": "dart analyze", "exit_code": 0, "passed": True}]},
                ],
            }),
            StepResult(step_number=4, name="Independent Verification & PR Gate", status=StepStatus.FAILED, summary="Verifier rejected pubspec user_defines", details={
                "changed_files": ["pubspec.yaml", "lib/image_cache.dart"],
                "stage_4a": "PASS",
                "stage_4b": "SKIP",
                "stage_4c": "FAIL",
                "verifier_agent": {"executed": True, "agent": "agy", "passed": False, "verdict_text": "VERDICT: FAIL\nKhông được thêm user_defines cho sqlite3 source: system trong pubspec.yaml"},
            }),
        ],
        verification_rounds=[
            {"attempt": 1, "agent": "claude", "mechanical_passed": True, "stage_4a": "PASS", "stage_4b": "SKIP", "stage_4c": "FAIL", "passed": False, "verdict": "FAIL"},
            {"attempt": 2, "agent": "claude", "mechanical_passed": True, "stage_4a": "PASS", "stage_4b": "PASS", "stage_4c": "FAIL", "passed": False, "verdict": "FAIL"},
        ],
        artifacts_dir=str(run_dir),
    )
    (run_dir / "report.json").write_text(report.model_dump_json(), encoding="utf-8")

    monkeypatch.setattr(EventBufferQueue, "load", lambda self: [cluster])
    monkeypatch.setattr(ConstrainedFourStepRunner, "list_runs", lambda self: [report])
    from app import hardening as hardening_pkg
    orig_sample = morning_sampler.sample_recent_runs
    patched_sample = lambda **kw: orig_sample(runs_dir=runs_dir, env_rules_path=rules_path, limit=kw.get("limit", 25), project_key=kw.get("project_key"))
    monkeypatch.setattr(morning_sampler, "sample_recent_runs", patched_sample)
    monkeypatch.setattr(hardening_pkg, "sample_recent_runs", patched_sample)

    from app.db.task_lifecycle import read_run_diff_text, sync_tasks_for_project
    # Đồng bộ 2 lần liên tiếp -> kiểm tra chống trùng Task (TASK-1001 duy nhất)
    t1 = sync_tasks_for_project(db_session, "demo", [cluster.model_dump(mode="json")], [report.model_dump(mode="json")], record_discovery=True)
    t2 = sync_tasks_for_project(db_session, "demo", [cluster.model_dump(mode="json")], [report.model_dump(mode="json")], record_discovery=True)
    assert len(t1) == 1 and len(t2) == 1
    assert t1[0].task_id == "TASK-1001"
    assert t1[0].priority == "high"
    assert t1[0].specialist == "bug_fix"

    # Kiểm tra đọc diff thật từ runs_dir & chặn path traversal
    diff_res = read_run_diff_text(run_id, runs_dir=runs_dir)
    assert diff_res["found"] is True
    assert diff_res["active_patch"] == "verified.patch"
    assert len(diff_res["patch_sha256"]) == 16
    with pytest.raises(ValueError):
        read_run_diff_text("../etc", runs_dir=runs_dir)
    with pytest.raises(HTTPException) as bad_diff:
        server.get_run_diff_and_brief_api("..%2fetc")
    assert bad_diff.value.status_code == 400

    # Kiểm tra PATCH /api/tasks/{task_id} & bảo toàn trạng thái skipped qua sync khi chưa có run mới
    updated = server.update_task_api("TASK-1001", {"priority": "low", "status": "skipped"}, db=db_session)
    assert updated["task"]["priority"] == "low"
    assert updated["task"]["lifecycle_status"] == "skipped"
    t3 = sync_tasks_for_project(db_session, "demo", [cluster.model_dump(mode="json")], [report.model_dump(mode="json")], record_discovery=False)
    assert t3[0].status == "skipped"
    server.update_task_api("TASK-1001", {"status": "ready"}, db=db_session)

    # Kiểm tra toàn bộ bundle 6 tabs + Approve Proposal + Rollback (trả proposal về pending_review)
    detail = server.get_project_detail_overview_api("demo", db_session)
    assert detail["discovery_status"]["clusters_detected"] == 1
    assert detail["task_queue"][0]["task_id"] == "TASK-1001"
    assert detail["verifications"]["kpis"]["self_healed"] == 0  # Last verification failed.
    assert detail["verifications"]["kpis"]["skipped"] == 0
    assert detail["verifications"]["recent"][0]["stage_4a"] == "PASS"
    assert detail["verifications"]["recent"][0]["stage_4c"] == "FAIL"
    assert len(detail["hardening"]["proposals"]) >= 1

    prop = next(p for p in detail["hardening"]["proposals"] if p["rule_key"] == "no_pubspec_user_defines_override")
    assert prop["source_task_id"] == "TASK-1001"
    assert prop["source_run_id"] == run_id

    approved = morning_sampler.decide_rule_proposal(db_session, prop["proposal_id"], "approve", scope="global", env_rules_path=rules_path)
    assert approved["status"] == "approved"
    assert any(r.id == "no_pubspec_user_defines_override" for r in rules_manager.load_environment_rules(rules_path).forbidden_diff_patterns)

    rb = rules_manager.rollback_rule_change(db_session, approved["change_id"], path=rules_path)
    assert rb["rolled_back"] is True
    assert not any(r.id == "no_pubspec_user_defines_override" for r in rules_manager.load_environment_rules(rules_path).forbidden_diff_patterns)

    detail_after = server.get_project_detail_overview_api("demo", db_session)
    reopened_prop = next(p for p in detail_after["hardening"]["proposals"] if p["proposal_id"] == prop["proposal_id"])
    assert reopened_prop["status"] == "pending_review"
    overview = server.get_dashboard_overview_api(None, db_session)
    responses = {
        "/api/dashboard/overview": overview,
        "/api/projects/demo/overview": detail_after,
        "/api/settings/agents": server.get_agent_settings_api(),
        "/api/sync/status": {"enabled": True, "running": False, "interval_minutes": 30},
        f"/api/runs/{run_id}/diff": diff_res,
    }
    def respond(route):
        url = urlsplit(route.request.url)
        if url.path == "/":
            route.fulfill(content_type="text/html", body=server.DASHBOARD_FILE.read_text())
        else:
            route.fulfill(json=responses.get(url.path, {}))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        page = browser.new_page()
        page.route("**/*", respond)
        page.goto("http://dashboard.test/")
        page.locator("#nav-projects").click()
        expect(page.locator("#pd-subtabs .subtab-btn")).to_have_count(5)
        expect(page.locator("#pd-subtab-body")).to_contain_text("TASK-1001")
        page.locator('[data-pick-task="cls_demo_1001"]').first.click()
        expect(page.locator(".task-subtab-btn")).to_have_count(4)
        page.locator('[data-task-tab="diff"]').click()
        expect(page.locator("#pd-subtab-body")).to_contain_text("clearLiveImages")
        page.locator('[data-subtab="verification"]').click()
        expect(page.locator("#pd-subtab-body")).to_contain_text("4A")
        page.locator('[data-subtab="hardening"]').click()
        expect(page.locator("#pd-subtab-body")).to_contain_text("Change History")
        browser.close()


def test_retry_task_from_step_rejects_path_traversal(tmp_path, db_session, monkeypatch):
    import asyncio

    from app import config
    from app.api import server
    from app.db.models import TaskModel

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    monkeypatch.setattr(
        config,
        "load_all_projects",
        lambda: [{"key": "demo", "repository_path": str(repo_dir), "enabled": True}],
    )
    db_session.add(
        TaskModel(
            task_id="TASK-9001",
            project_key="demo",
            cluster_id="cls_demo_9001",
            dedup_key="demo::cls_demo_9001",
            title="Path traversal check",
        )
    )
    db_session.commit()

    for bad_run_id in ("../etc", "..", "foo/bar", "/etc/passwd"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                server.retry_task_from_step_api(
                    "TASK-9001",
                    payload={"run_id": bad_run_id, "from_step": 3},
                    project_key=None,
                    db=db_session,
                )
            )
        assert exc.value.status_code == 400


def test_global_settings_hardening_renders_and_deletes_path_and_check_rules():
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from app.api import server

    deleted_payloads = []
    rules_payload = {
        "forbidden_path_patterns": [".env"],
        "extra_mechanical_checks": [["dart", "format", "."]],
        "forbidden_diff_patterns": [],
        "custom_audit_rules": [],
        "project_rules": {
            "demo": {
                "forbidden_path_patterns": ["ios/Secret.plist"],
                "extra_mechanical_checks": [],
            }
        },
    }
    responses = {
        "/api/dashboard/overview": {
            "kpis": {},
            "task_status": {"total": 0},
            "processing_flow": [],
            "projects_overview": [],
            "recent_activity": [],
            "trend_7d": [],
            "failed_tasks": [],
            "workers": {"running": 0, "scheduler": {"enabled": False, "running": False}},
        },
        "/api/settings/agents": {
            "enable_agent_execution": False,
            "default_agent": "claude",
            "routing": {},
            "pipeline_steps": {},
            "need_labels": {},
            "agents": [],
        },
        "/api/sync/status": {"enabled": False, "running": False},
        "/api/hardening/rules": rules_payload,
        "/api/hardening/sampling": {"summary": {}, "proposals": [], "flaw_runs": []},
    }

    def respond(route):
        url = urlsplit(route.request.url)
        if url.path == "/":
            route.fulfill(content_type="text/html", body=server.DASHBOARD_FILE.read_text())
        elif url.path == "/api/hardening/rules/delete":
            deleted_payloads.append(route.request.post_data_json)
            route.fulfill(json={"deleted": True})
        else:
            route.fulfill(json=responses.get(url.path, {}))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        page = browser.new_page()
        page.route("**/*", respond)
        page.goto("http://dashboard.test/")
        page.locator("#nav-settings").click()
        page.locator('#settings-subtabs [data-stab="validation"]').click()

        body = page.locator("#settings-body")
        expect(body).to_contain_text(".env")
        expect(body).to_contain_text("ios/Secret.plist · demo")
        expect(body).to_contain_text("dart format .")

        with page.expect_response("**/api/hardening/rules/delete"):
            body.locator('[data-del-rule="forbidden_path"][data-del-target=".env"]').click()
        assert deleted_payloads[0] == {
            "kind": "forbidden_path",
            "target": ".env",
            "project_key": "",
        }

        with page.expect_response("**/api/hardening/rules/delete"):
            body.locator('[data-del-rule="extra_check"][data-del-target="0"]').click()
        assert deleted_payloads[1] == {
            "kind": "extra_check",
            "target": "0",
            "project_key": "",
        }
        browser.close()


def test_live_log_sse_stream_returns_chunks_and_closes_on_completed_run(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api import server

    runs_dir = tmp_path / "data" / "runs"
    run_id = "run_sse_demo_20261223T000000Z_abc123"
    art_dir = runs_dir / run_id
    art_dir.mkdir(parents=True)
    (art_dir / "live.log").write_text("line 1\nline 2\n", encoding="utf-8")
    (art_dir / "report.json").write_text('{"overall_status": "VERIFIED_READY_FOR_PR"}', encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRASHPILOT_SYNC_INTERVAL_MIN", "0")
    with TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 5001)) as client:
        resp = client.get(f"/api/runs/{run_id}/live-log/stream")
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        assert "event: log" in resp.text
        assert "line 1\\nline 2\\n" in resp.text
        assert "event: done" in resp.text
        assert "VERIFIED_READY_FOR_PR" in resp.text

        bad = client.get("/api/runs/..%2fetc/live-log/stream")
        assert bad.status_code in (400, 404)


def test_live_log_sse_stream_tails_running_run_until_done(tmp_path, monkeypatch):
    import fcntl
    import threading
    import time

    from fastapi.testclient import TestClient

    from app.api import server

    run_id = "run_sse_tail_20261223T000000Z_xyz789"
    art_dir = tmp_path / "data" / "runs" / run_id
    art_dir.mkdir(parents=True)
    log_file = art_dir / "live.log"
    report_file = art_dir / "report.json"
    log_file.write_text("boot\n", encoding="utf-8")
    report_file.write_text('{"overall_status": "RUNNING"}', encoding="utf-8")

    # Giữ run.lock để đảm bảo trạng thái RUNNING được stream trực tiếp
    lock_fh = (art_dir / "run.lock").open("a")
    fcntl.flock(lock_fh, fcntl.LOCK_EX)

    def writer():
        time.sleep(0.2)
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write("step-3-output\n")
        time.sleep(0.3)
        report_file.write_text('{"overall_status": "VERIFIED_READY_FOR_PR"}', encoding="utf-8")

    t = threading.Thread(target=writer, daemon=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRASHPILOT_SYNC_INTERVAL_MIN", "0")
    try:
        t.start()
        with TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 5001)) as client:
            resp = client.get(f"/api/runs/{run_id}/live-log/stream")
            assert resp.status_code == 200
            assert '"reset": true' in resp.text
            assert "boot\\n" in resp.text
            assert '"reset": false' in resp.text
            assert "step-3-output\\n" in resp.text
            assert "event: done" in resp.text
            assert "VERIFIED_READY_FOR_PR" in resp.text
    finally:
        t.join(timeout=5)
        fcntl.flock(lock_fh, fcntl.LOCK_UN)
        lock_fh.close()


def test_run_status_sse_stream_closes_on_completed_run(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api import server

    run_id = "run_status_done_20261223T000000Z_abc"
    art_dir = tmp_path / "data" / "runs" / run_id
    art_dir.mkdir(parents=True)
    (art_dir / "report.json").write_text(
        '{"overall_status": "DRY_RUN_VERIFIED", "current_step": null, '
        '"steps": [{"step_number": 1, "name": "Guard", "status": "passed", "summary": "ok"}]}',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRASHPILOT_SYNC_INTERVAL_MIN", "0")
    with TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 5001)) as client:
        resp = client.get(f"/api/runs/{run_id}/status/stream")
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        assert "event: status" in resp.text
        assert "DRY_RUN_VERIFIED" in resp.text
        assert "event: done" in resp.text

        bad = client.get("/api/runs/..%2fetc/status/stream")
        assert bad.status_code in (400, 404)


def test_dashboard_sse_eventsource_updates_live_log_in_browser():
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from app.api import server

    run_id = "run_browser_sse_1"
    project_bundle = {
        "project": {
            "key": "demo",
            "name": "Demo SSE",
            "platform": "flutter",
            "enabled": True,
            "repo_exists": True,
            "repository_path": "/tmp/demo",
            "base_branch": "main",
            "dry_run": False,
        },
        "kpis": {"tasks": 1, "issues": 0, "progress_pct": 0, "prs": 0, "completed": 0},
        "discovery_status": {},
        "task_queue": [],
        "execution_pipeline": [],
        "progress_7d": [],
        "recent_tasks": [
            {
                "task_id": "TASK-1001",
                "id": "cls_sse",
                "cluster_id": "cls_sse",
                "title": "Running SSE task",
                "status": "running",
                "workflow_status": "IN_PROGRESS",
                "priority": "high",
                "specialist": "bug_fix",
                "specialist_label": "Bug Fix",
                "source": "Crashlytics",
                "latest_run_id": run_id,
                "latest_run": {
                    "run_id": run_id,
                    "cluster_id": "cls_sse",
                    "overall_status": "RUNNING",
                    "status_group": "running",
                    "steps": [{"step_number": 3, "name": "Execution", "status": "running", "summary": "Working"}],
                    "verification": {},
                },
            }
        ],
        "verifications": {"kpis": {}, "recent": [], "queue": [], "failed": [], "self_healing": [], "deliveries": []},
        "hardening": {"summary": {}, "review_center": [], "proposals": [], "environment_rules": {}, "change_history": []},
        "activity": [],
        "issues": [],
        "prs": [],
        "cycles": [
            {
                "run_id": run_id,
                "cluster_id": "cls_sse",
                "overall_status": "RUNNING",
                "status_group": "running",
                "steps": [{"step_number": 3, "name": "Execution", "status": "running", "summary": "Working"}],
                "verification": {},
            }
        ],
        "logs": [],
    }
    overview = {
        "kpis": {"total_projects": 1, "enabled_projects": 1, "total_tasks": 1, "in_progress": 1},
        "task_status": {"total": 1, "running": 1},
        "processing_flow": [],
        "projects_overview": [{"key": "demo", "name": "Demo SSE", "enabled": True, "status": "running", "tasks_count": 1}],
        "recent_activity": [],
        "trend_7d": [],
        "failed_tasks": [],
        "workers": {"running": 1, "scheduler": {"enabled": False, "running": False}},
    }

    def respond(route):
        url = urlsplit(route.request.url)
        if url.path == "/":
            route.fulfill(content_type="text/html", body=server.DASHBOARD_FILE.read_text())
        elif url.path == "/api/dashboard/overview":
            route.fulfill(json=overview)
        elif url.path == "/api/projects/demo/overview":
            route.fulfill(json=project_bundle)
        elif url.path == f"/api/runs/{run_id}/live-log/stream":
            sse_body = (
                'event: log\ndata: {"chunk": "SSE_LIVE_LINE_42\\n", "offset": 17, "reset": true}\n\n'
                'event: done\ndata: {"status": "VERIFIED_READY_FOR_PR", "offset": 17}\n\n'
            )
            route.fulfill(content_type="text/event-stream", body=sse_body)
        elif url.path == f"/api/runs/{run_id}/live-log":
            route.fulfill(json={"run_id": run_id, "exists": False, "log_text": "", "bytes": 0})
        elif url.path == "/api/settings/agents":
            route.fulfill(json={"enable_agent_execution": True, "default_agent": "claude", "routing": {}, "agents": []})
        elif url.path == "/api/sync/status":
            route.fulfill(json={"enabled": False, "running": False})
        else:
            route.fulfill(json={})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium")
        page = browser.new_page()
        page.route("**/*", respond)
        page.goto("http://dashboard.test/")
        page.locator("#nav-projects").click()
        page.locator("#pd-subtabs [data-subtab='tasks']").click()
        expect(page.locator("#live-log-pre")).to_contain_text("SSE_LIVE_LINE_42")
        browser.close()
