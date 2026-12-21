"""Regression tests for effective task status, reporting and dashboard filters."""
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from test_crashpilot_review import cycle
from test_crashpilot_review import sandbox as _sandbox

from app.context_collector.base import ContextEvent, EventCategory
from app.context_collector.queue import EventBufferQueue
from app.db.task_lifecycle import (
    extract_verification_matrix,
    infer_specialist,
    sync_tasks_for_project,
)
from app.hardening.morning_sampler import _extract_run_digest

sandbox = _sandbox


@pytest.mark.parametrize("workflow", ["BLOCKED", "IN_PROGRESS", "IN_REVIEW", "DONE", "ON_HOLD"])
def test_dashboard_and_projects_share_manual_task_state(sandbox, workflow):
    _, _, _, sessions, client = sandbox
    cycle(discovery_only=True)
    response = client.patch("/api/tasks/TASK-1001", json={"workflow_status": workflow})
    task = response.json()["task"]
    assert task["workflow_status"] == workflow
    dash = client.get("/api/dashboard/overview").json()
    proj = client.get("/api/projects/one/overview").json()
    assert proj["recent_tasks"][0]["workflow_status"] == workflow
    assert proj["recent_tasks"][0]["status"] == task["status"]
    assert dash["task_status"][task["status"]] == 1
    assert dash["projects_overview"][0]["progress_pct"] == proj["kpis"]["progress_pct"]
    if workflow == "DONE":
        assert dash["projects_overview"][0]["progress_pct"] == 100
        assert sum(day["completed"] for day in dash["trend_7d"]) == 1
        assert sum(day["completed"] for day in proj["progress_7d"]) == 1
    if workflow == "IN_REVIEW":
        new_report = {"run_id": "run-new", "project_key": "one", "cluster_id": task["cluster_id"],
                      "overall_status": "VERIFICATION_FAILED"}
        clusters = [c.model_dump() for c in EventBufferQueue().load()]
        with sessions() as db:
            rows = sync_tasks_for_project(db, "one", clusters, [new_report])
            assert rows[0].raw_status == "VERIFICATION_FAILED"
            assert rows[0].manual_workflow_at is None


def test_pr_counts_exclude_preview_and_dedupe_retries(sandbox):
    from app.constrained_runner.models import AgentTrack, PipelineRunReport

    _, repo, _, _, client = sandbox
    cycle(discovery_only=True)
    cluster = EventBufferQueue().load()[0]
    reports = [
        PipelineRunReport(
            run_id=f"fixture-{i}", cluster_id=cluster.cluster_id, project_key="one",
            track=AgentTrack.BUG_FIX, repository_path=str(repo), artifacts_dir=".",
            dry_run=dry_run, overall_status="DRY_RUN_VERIFIED" if dry_run else "PR_CREATED",
            pr_url=url,
        )
        for i, (dry_run, url) in enumerate([
            (True, None), (True, "https://github.com/test/test/pull/9"),
            (False, "https://github.com/test/test/pull/1"),
            (False, "https://github.com/test/test/pull/1/?a=b"),
            (False, "https://github.com/test/test/pull/2"),
        ])
    ]
    with patch("app.constrained_runner.ConstrainedFourStepRunner.list_runs", return_value=reports):
        proj = client.get("/api/projects/one/overview").json()
        dash = client.get("/api/dashboard/overview").json()
        assert proj["kpis"]["prs"] == proj["verifications"]["kpis"]["prs"] == dash["kpis"]["prs_created"] == 2
        assert len(proj["hardening"]["review_center"]) == 2
        assert len(proj["verifications"]["recent"]) == 5
    with patch("app.constrained_runner.ConstrainedFourStepRunner.list_runs", return_value=reports[:1]):
        proj = client.get("/api/projects/one/overview").json()
        assert proj["kpis"]["prs"] == 0 and proj["hardening"]["review_center"] == []
        assert proj["recent_tasks"][0]["workflow_status"] == "IN_REVIEW"


def test_crashlytics_users_are_not_dropped_or_double_counted(sandbox):
    _, _, _, sessions, _ = sandbox
    events = [
        ContextEvent(event_id=f"e{i}", project_key="one", title="An issue", fingerprint="same",
                     source="crashlytics", category=EventCategory.CRASH, impact_count=23,
                     metadata={"users_count": count})
        for i, count in enumerate([7, 5])
    ]
    queue = EventBufferQueue()
    for candidate in (events[:1], events):
        cluster = queue.cluster_events(candidate)[0]
        assert cluster.total_users == 7
        with sessions() as db:
            assert sync_tasks_for_project(db, "one", [cluster.model_dump()], [])[0].users_count == 7


@pytest.mark.parametrize("overall,last,rounds,expected", [
    ("VERIFICATION_FAILED", "failed", ["FAIL", "FAIL"], False),
    ("DRY_RUN_VERIFIED", "passed", ["FAIL", "PASS"], True),
    ("DRY_RUN_VERIFIED", "passed", ["PASS", "PASS"], False),
    ("VERIFICATION_FAILED", "passed", ["FAIL", "PASS"], False),
])
def test_self_healed_requires_failed_attempt_then_success(overall, last, rounds, expected):
    report = {"overall_status": overall, "steps": [{"step_number": 4, "status": last}],
              "verification_rounds": [{"verdict": result} for result in rounds]}
    assert extract_verification_matrix(report)["self_healed"] is expected
    assert _extract_run_digest(report)["self_healed"] is expected


def test_default_specialist_matches_runner():
    from app.constrained_runner.pipeline import classify_track

    for category in EventCategory:
        assert infer_specialist(category.value) == classify_track(category).value


def test_browser_task_filters_do_not_edit_or_run_hidden_tasks(sandbox):
    from playwright.sync_api import sync_playwright

    _, _, _, _, client = sandbox
    chromium = os.environ.get("CRASHPILOT_TEST_CHROMIUM")
    cycle(discovery_only=True)
    overview = client.get("/api/projects/one/overview").json()
    task = overview["recent_tasks"][0]
    paths = ["/", "/api/dashboard/overview", "/api/projects/one/overview",
             "/api/settings/agents", "/api/sync/status"]
    pages = {path: client.get(path) for path in paths}
    with sync_playwright() as pw:
        if not chromium and not Path(pw.chromium.executable_path).exists():
            pytest.skip("Install Playwright Chromium or set CRASHPILOT_TEST_CHROMIUM.")
        browser = pw.chromium.launch(executable_path=chromium)
        page = browser.new_page(viewport={"width": 1440, "height": 920})
        page.set_default_timeout(6000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def route_fixture(route):
            origin = "http://127.0.0.1"
            url = route.request.url
            if not url.startswith(origin + "/") or route.request.method != "GET":
                route.abort()
                return
            payload = pages.get(url.removeprefix(origin).split("?")[0])
            if payload is None:
                route.abort()
                return
            route.fulfill(status=payload.status_code, content_type=payload.headers["content-type"],
                          body=payload.content)

        page.route("**/*", route_fixture)
        page.goto("http://127.0.0.1/")
        page.wait_for_selector(".sb-proj-row")
        page.click("#nav-projects")
        page.wait_for_function("document.querySelector('#pd-name').textContent === 'One'")
        page.click('[data-subtab="tasks"]')
        page.evaluate("""([pd, task]) => {
            state.projectDetail = { ...pd, recent_tasks: [
                { ...task, workflow_status: "IN_REVIEW", status: "preview",
                  latest_run: {steps: [{step_number: 3, status: "passed"}, {step_number: 4, status: "passed"}]} },
                { ...task, id: "held-id", cluster_id: "held-id", title: "Held task",
                  workflow_status: "ON_HOLD", status: "inactive"},
            ] };
            renderProjectsView();
        }""", [overview, task])
        status = page.locator("#task-status-filter")
        status.select_option("IN_REVIEW")
        assert page.locator(".task-inbox-row").count() == 1
        assert page.locator("#task-workflow-status-select").input_value() == "IN_REVIEW"
        assert page.locator("#run-filtered-tasks-btn").is_disabled()
        status.select_option("DONE")
        assert page.locator(".task-inbox-row").count() == 0
        assert page.locator("#task-workflow-status-select").count() == 0
        status.select_option("ON_HOLD")
        assert page.locator(".task-inbox-row").count() == 1
        assert page.locator("#run-filtered-tasks-btn").is_disabled()
        assert page.locator("#run-single-task-btn").count() == 0
        assert not errors, errors
        browser.close()


@pytest.mark.parametrize("body,valid", [("groups: []", True), ("groups: INVALID", False)])
def test_firebase_cli_distinguishes_empty_and_malformed_reports(body, valid):
    from app.firebase_cli import FirebaseCliClient, FirebaseCliError

    source = FirebaseCliClient(command=["never-launched"])
    project = {"key": "one", "firebase_project_id": "fixture"}
    with patch.object(source, "call_tool", return_value=body):
        if valid:
            assert list(source.issues(project, "1:123:android:abc")) == []
        else:
            with pytest.raises(FirebaseCliError):
                list(source.issues(project, "1:123:android:abc"))


def test_firebase_flutter_errors_supply_structured_stack():
    from app.firebase_cli import parse_mcp_event_detail

    detail = parse_mcp_event_detail("demo", {
        "errors": [{"frames": [{"symbol": "Demo.build", "file": "lib/demo.dart", "line": 12,
                                "owner": "DEVELOPER"}]}],
        "version": {"displayVersion": "1.2.3"},
    })
    assert detail.app_version == "1.2.3"
    assert "lib/demo.dart:12" in detail.stack_trace_raw
    assert [(frame.file_path, frame.line_number) for frame in detail.frames] == [("lib/demo.dart", 12)]
