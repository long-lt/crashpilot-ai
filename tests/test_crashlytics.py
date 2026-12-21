import asyncio
from unittest.mock import MagicMock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import collector
from app.crashlytics import CRASHLYTICS_API, FIREBASE_API
from app.db.database import Base
from app.db.models import CrashDetailModel, IssueModel


def test_api_sync_fetches_app_pages_issues_and_sample_event(monkeypatch):
    engine = create_engine(
        'sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False}
    )
    Base.metadata.create_all(engine)
    open_session = sessionmaker(bind=engine)
    project = {
        "key": "demo",
        "firebase_project_id": "demo-project",
        "console_url": "https://console.firebase.google.com/project/demo-project/crashlytics/app/android:com.demo/issues",
    }
    app_id = "1:123:android:abc"
    app_url = f"{CRASHLYTICS_API}/projects/123/apps/{app_id}"
    report = f"{app_url}/reports/topIssues"
    apps = f"{FIREBASE_API}/projects/demo-project:searchApps"

    def group(issue_id):
        return {
            "issue": {
                "id": issue_id, "title": f"Crash {issue_id}", "errorType": "NON_FATAL",
                "state": "OPEN", "uri": f"https://console.firebase.google.com/issues/{issue_id}",
            },
            "metrics": [{"eventsCount": "42", "impactedUsersCount": "12"}],
        }

    calls = []

    def request(url, *, params, timeout):
        calls.append((url, params))
        if url == apps:
            data = {"apps": [
                {"appId": app_id, "platform": "ANDROID", "namespace": "com.demo"},
                {"appId": "1:123:ios:def", "platform": "IOS", "namespace": "com.demo"},
            ]}
        elif url == report:
            data = (
                {"groups": [group("other")]} if params.get("pageToken") else
                {"groups": [group("main")], "nextPageToken": "next"}
            )
        else:
            data = {"events": [{
                "eventId": "event-1",
                "version": {"displayVersion": "2.1"},
                "threads": [
                    {"frames": [{"symbol": "idle"}]},
                    {"blamed": True, "frames": [{
                        "file": "lib/main.dart", "line": "42", "symbol": "load",
                        "owner": "DEVELOPER", "blamed": True,
                    }]},
                ],
            }]}
        response = MagicMock()
        response.__enter__.return_value.json.return_value = data
        return response

    session = MagicMock()
    session.get.side_effect = request
    monkeypatch.setenv("CRASHPILOT_CRASHLYTICS_BACKEND", "api")
    monkeypatch.setattr(collector.CrashlyticsClient, "authorize", lambda: session)
    monkeypatch.setattr(collector, "load_projects", lambda path: [project])
    monkeypatch.setattr(collector, "init_db", lambda: None)
    monkeypatch.setattr(collector, "SessionLocal", open_session)

    def fail_browser(*args, **kwargs):
        raise AssertionError("API sync opened the browser")

    monkeypatch.setattr(collector, "FirebaseBrowser", fail_browser)
    result = asyncio.run(collector.sync_crashlytics(fetch_details_limit=1))
    assert result == {
        "synced_projects": 1, "total_issues_found": 2, "details_extracted": 1, "errors": [],
    }
    assert [url for url, _ in calls] == [apps, report, report, f"{app_url}/events"]
    assert calls[-1][1]["filter.issue.id"] == "main"
    with open_session() as db:
        issue = db.query(IssueModel).filter_by(provider_issue_id="main", firebase_app_id=app_id).one()
        assert (issue.platform, issue.issue_type, issue.events_count, issue.users_count) == (
            "android", "non_fatal", 42, 12,
        )
        detail = db.query(CrashDetailModel).one()
        assert (detail.event_id, detail.app_version, detail.blame_file, detail.blame_line) == (
            "event-1", "2.1", "lib/main.dart", 42,
        )
    engine.dispose()
