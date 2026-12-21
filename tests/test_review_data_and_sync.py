"""CrashPilot review regressions with disposable SQLite and a fake Firebase source."""
import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app import collector
from app.api import server
from app.db import database
from app.db.models import IssueModel, TaskModel
from app.db.repository import save_crash_detail, save_or_update_issue, sync_projects
from app.models.issue import CrashDetail, CrashIssue
from app.scheduler import SyncScheduler

APP_IDS = ("1:11:android:aa", "1:11:android:bb", "1:11:ios:cc")


@pytest.fixture
def db_env(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'review.db'}")

    @event.listens_for(engine, "connect")
    def fk_on(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(collector, "SessionLocal", sessions)
    database.init_db()
    with sessions() as db:
        sync_projects(db, [{"key": "game", "firebase_project_id": "firebase-game"}])
    yield engine, sessions
    engine.dispose()


def issue(app_id, *, provider_id="shared", events=7):
    return CrashIssue(
        issue_id=provider_id, project_key="game", firebase_project_id="firebase-game",
        platform=app_id.split(":")[2], title="Same title", subtitle="Same subtitle",
        issue_url=f"https://console.firebase.google.com/project/game/crashlytics/app/{app_id}/issues/{provider_id}",
        events_count=events,
    )


@pytest.mark.parametrize("backend", ["api", "cli"])
def test_same_issue_and_event_ids_are_not_shared_between_firebase_apps(db_env, monkeypatch, backend):
    _, sessions = db_env

    class Source:
        def __init__(self, *_):
            pass

        @staticmethod
        def authorize():
            return nullcontext()

        def start(self):
            pass

        def close(self):
            pass

        def app_ids(self, project):
            return APP_IDS

        def issues(self, project, app_id):
            yield issue(app_id, events=APP_IDS.index(app_id) + 4)

        def detail(self, app_id, issue_id):
            return CrashDetail(issue_id=issue_id, event_id="shared-event", app_version=app_id,
                               stack_trace_raw="same stack")

    monkeypatch.setattr(collector, "CrashlyticsClient", Source)
    monkeypatch.setattr(collector, "FirebaseCliClient", Source)
    run = collector._sync_api if backend == "api" else collector._sync_firebase_cli
    projects = [{"key": "game", "firebase_project_id": "firebase-game"}]
    for _ in range(2):
        result = run(projects, 1)
        assert result["synced_projects"] == 1 and not result["errors"]
    with sessions() as db:
        rows = db.query(IssueModel).all()
        assert len(rows) == 3
        assert {row.provider_issue_id for row in rows} == {"shared"}
        assert [row.events_count for row in sorted(rows, key=lambda r: r.events_count)] == [4, 5, 6]
        for row in rows:
            assert [d.app_version for d in row.details] == [row.firebase_app_id]
    monkeypatch.setenv("CRASHPILOT_SYNC_INTERVAL_MIN", "0")
    monkeypatch.delenv("CRASHPILOT_STARTUP_CYCLE", raising=False)
    with TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 5001)) as client:
        entries = client.get("/api/issues", params={"project_key": "game"}).json()
        assert {row["firebase_app_id"] for row in entries} == set(APP_IDS)
        for row in entries:
            detail = client.get(f"/api/issues/{row['issue_id']}", params={"project_key": "game"}).json()
            assert detail["identity_status"] == "app_scoped"
            assert detail["latest_detail"]["app_version"] == row["firebase_app_id"]


def test_equal_stacks_do_not_merge_known_event_ids_or_unknown_evidence(db_env):
    _, sessions = db_env
    app_id = APP_IDS[0]
    with sessions() as db:
        row = save_or_update_issue(db, issue(app_id), firebase_app_id=app_id)
        key = row.issue_id
        for event_id, version in [("e1", "1"), ("e2", "2"), ("e2", "2"), (None, "3"), (None, "3"), (None, "4")]:
            save_crash_detail(
                db, "game", CrashDetail(issue_id="shared", event_id=event_id, app_version=version,
                                         stack_trace_raw="same stack"), source_scope=app_id,
            )
        assert [(d.event_id, d.app_version) for d in db.get(IssueModel, (key, "game")).details] == [
            ("e1", "1"), ("e2", "2"), (None, "3"), (None, "4"),
        ]


def test_provisional_browser_row_does_not_overwrite_a_real_issue(db_env):
    _, sessions = db_env
    with sessions() as db:
        canonical = save_or_update_issue(db, issue(APP_IDS[2]), firebase_app_id=APP_IDS[2])
        provisional = save_or_update_issue(
            db, issue(APP_IDS[0], provider_id="row_abcd", events=99), firebase_app_id=APP_IDS[0],
        )
        assert db.get(IssueModel, (canonical.issue_id, "game")).events_count == 7
        assert provisional.events_count == 99 and provisional.identity_status == "provisional"
    assert collector._browser_source_scope(issue(APP_IDS[0]).issue_url)[0] == APP_IDS[0]
    assert collector._browser_source_scope(issue(APP_IDS[1]).issue_url)[1] != APP_IDS[0]
    unknown = "https://console.firebase.google.com/project/game/crashlytics/app/android:my.app"
    assert collector._browser_source_scope(unknown + "?sort=events") == collector._browser_source_scope(unknown)
    assert collector._browser_source_scope(unknown)[0] is None


def test_upgrade_preserves_legacy_links_and_does_not_guess_app(db_env):
    engine, sessions = db_env
    with sessions() as db:
        save_or_update_issue(db, issue(APP_IDS[0]))
        save_crash_detail(db, "game", CrashDetail(issue_id="shared", event_id="legacy-evidence"))
        db.add(TaskModel(task_id="TASK-1001", project_key="game", cluster_id="legacy-cluster",
                         dedup_key="game::legacy-cluster", title="Legacy", latest_run_id="old-run"))
        db.commit()
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX IF EXISTS ix_issues_provider")
        for col in ("firebase_app_id", "source_scope", "provider_issue_id"):
            conn.exec_driver_sql(f"ALTER TABLE issues DROP COLUMN {col}")
    database.init_db()
    database.init_db()
    with sessions() as db:
        new = save_or_update_issue(db, issue(APP_IDS[0]), firebase_app_id=APP_IDS[0])
        legacy = db.get(IssueModel, ("shared", "game"))
        assert legacy.firebase_app_id is None and legacy.identity_status == "unresolved"
        assert [d.event_id for d in legacy.details] == ["legacy-evidence"]
        assert not new.details
        assert db.get(TaskModel, "TASK-1001").latest_run_id == "old-run"
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []


def test_task_trend_counting_projects_retries_and_preview():
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=12)
    yesterday = now - timedelta(days=1)
    tasks = [TaskModel(project_key="game", cluster_id="old", created_at=old)]
    clusters = [{"project_key": "game", "cluster_id": "discovered",
                 "events": [{"collected_at": yesterday.isoformat()}], "updated_at": now.isoformat()}]

    def run(project, cluster, ts, *, dry=False):
        return dict(project_key=project, cluster_id=cluster, dry_run=dry,
                    finished_at=ts.isoformat(), overall_status="VERIFIED_NO_CHANGES")

    runs = [
        run("game", "old", now), run("game", "old", old),
        run("game", "new", yesterday, dry=True), run("game", "new", now),
        run("game", "new", now), run("game", "preview-only", now, dry=True),
        run("other", "new", now),
    ]
    result = server._build_trend_7d(tasks, runs, "game", clusters=clusters)
    assert sum(d["created"] for d in result) == 3
    assert result[-2]["created"] == 2 and result[-1]["created"] == 1
    assert result[-1]["completed"] == 1 and sum(d["completed"] for d in result) == 1
    assert server._build_trend_7d(tasks, runs, "other", clusters=clusters)[-1]["completed"] == 1


def test_manual_sync_via_http_remains_available_at_zero_interval(db_env, monkeypatch):
    monkeypatch.setenv("CRASHPILOT_SYNC_INTERVAL_MIN", "0")
    monkeypatch.delenv("CRASHPILOT_STARTUP_CYCLE", raising=False)
    monkeypatch.setattr("app.config.load_all_projects", lambda: [
        {"key": "game", "enabled": True}, {"key": "off", "enabled": False},
    ])
    calls = []

    async def fake_cycle(self, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(SyncScheduler, "run_once", fake_cycle)
    with TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 5001)) as client:
        status = client.get("/api/sync/status").json()
        assert status["enabled"] is False and status["next_run"] is None
        assert client.post("/api/sync/run", params={"project_key": "missing"}).status_code == 404
        assert client.post("/api/sync/run", params={"project_key": "off"}).status_code == 409
        assert client.post("/api/sync/run", params={"project_key": "game"}).json()["queued"]
        assert client.post("/api/sync/run").json()["queued"]
    assert calls == [{"project_key": "game", "cluster_id": None}, {"project_key": None, "cluster_id": None}]


def test_manual_only_worker_after_optional_startup(monkeypatch):
    async def check():
        sync = SyncScheduler(0)
        calls = []
        finished = asyncio.Event()

        async def fake_cycle(**kwargs):
            calls.append(kwargs)
            if len(calls) == 2:
                finished.set()

        monkeypatch.setattr(sync, "run_once", fake_cycle)
        sync.start(startup=True)
        try:
            assert sync.trigger_now("game", "cluster-a")
            assert not sync.trigger_now("game", "cluster-a")
            await asyncio.wait_for(finished.wait(), 1)
            assert calls == [{"startup": True}, {"project_key": "game", "cluster_id": "cluster-a"}]
        finally:
            await sync.stop()

    asyncio.run(check())


def test_resync_excludes_superseded_legacy_crash_from_live_queue(db_env, monkeypatch):
    from app.context_collector.sources import crashlytics_source as source
    from app.context_collector.queue import EventBufferQueue
    from app.db.repository import get_all_issues

    _, sessions = db_env
    monkeypatch.setattr(source, "SessionLocal", sessions)
    with sessions() as db:
        old = issue(APP_IDS[0])
        save_or_update_issue(db, old)
        save_crash_detail(db, "game", CrashDetail(issue_id="shared", event_id="history"))
        assert len(source.CrashlyticsContextSource().collect()) == 1
        for _ in range(2):
            save_or_update_issue(db, old, firebase_app_id=APP_IDS[0])
            events = source.CrashlyticsContextSource().collect()
            cluster, = EventBufferQueue().cluster_events(events)
            assert cluster.total_impact == 7 and cluster.event_count == 1
            assert [row.firebase_app_id for row in get_all_issues(db)] == [APP_IDS[0]]
        assert server.list_projects(db)[0]["issue_count"] == 1
        assert db.get(IssueModel, ("shared", "game")).details[0].event_id == "history"
        save_or_update_issue(db, issue(APP_IDS[1]), firebase_app_id=APP_IDS[1])
        assert {row.firebase_app_id for row in get_all_issues(db)} == set(APP_IDS[:2])
        assert len(source.CrashlyticsContextSource().collect()) == 2


def test_legacy_manual_decision_is_imported_only_once(db_env):
    engine, sessions = db_env
    with sessions() as db:
        db.add(TaskModel(task_id="TASK-1", project_key="game", cluster_id="one",
                         dedup_key="game::one", title="Manual", raw_status="IN_REVIEW"))
        db.commit()
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE tasks DROP COLUMN manual_workflow_at")
        conn.exec_driver_sql("ALTER TABLE tasks ADD COLUMN status_manual BOOLEAN DEFAULT 0")
        conn.exec_driver_sql("UPDATE tasks SET status_manual = 1 WHERE task_id = 'TASK-1'")
    database.init_db()
    with sessions() as db:
        task = db.get(TaskModel, "TASK-1")
        assert task.manual_workflow_at == task.updated_at
        task.manual_workflow_at = None
        db.commit()
    database.init_db()
    with sessions() as db:
        assert db.get(TaskModel, "TASK-1").manual_workflow_at is None
