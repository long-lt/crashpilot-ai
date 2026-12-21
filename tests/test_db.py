import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db.repository import get_all_issues, save_crash_detail, save_or_update_issue, sync_projects
from app.models.issue import CrashDetail, CrashIssue, StackFrame


@pytest.fixture
def db_session():
    test_engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=test_engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)
    session = TestingSessionLocal()
    yield session
    session.close()


def test_sync_projects_and_upsert_issue(db_session):
    projects_config = [
        {
            "key": "app_test",
            "name": "Test App",
            "firebase_project_id": "test-internal",
            "console_url": "https://console.firebase.google.com/project/test-internal/crashlytics",
            "platform": "flutter",
            "enabled": True,
        }
    ]
    sync_projects(db_session, projects_config)

    issue = CrashIssue(
        issue_id="test_issue_123",
        project_key="app_test",
        firebase_project_id="test-internal",
        platform="flutter",
        title="FlutterError: Null check operator used on a null value",
        subtitle="main.dart:45 in _MyHomePageState.build",
        events_count=10,
        users_count=5,
        issue_url="https://console.firebase.google.com/.../issues/test_issue_123",
    )
    saved = save_or_update_issue(db_session, issue)
    assert saved.issue_id == "test_issue_123"
    assert saved.events_count == 10

    # Update issue count
    issue.events_count = 15
    updated = save_or_update_issue(db_session, issue)
    assert updated.events_count == 15

    all_issues = get_all_issues(db_session, "app_test")
    assert len(all_issues) == 1


def test_save_crash_detail(db_session):
    projects_config = [
        {
            "key": "app_test",
            "name": "Test App",
            "firebase_project_id": "test-internal",
            "console_url": "https://console.firebase.google.com/project/test-internal/crashlytics",
            "enabled": True,
        }
    ]
    sync_projects(db_session, projects_config)

    issue = CrashIssue(
        issue_id="test_issue_123",
        project_key="app_test",
        firebase_project_id="test-internal",
        title="Exception",
        issue_url="url",
    )
    save_or_update_issue(db_session, issue)

    detail = CrashDetail(
        issue_id="test_issue_123",
        event_id="evt_001",
        app_version="1.0.0 (1)",
        os_version="iOS 17.5",
        device_model="iPhone 15",
        stack_trace_raw="#0 Object.noSuchMethod\n#1 main (package:app/main.dart:45:5)",
        frames=[
            StackFrame(index=0, symbol_name="Object.noSuchMethod", is_app_code=False),
            StackFrame(index=1, file_path="package:app/main.dart", line_number=45, is_app_code=True),
        ],
        blame_file="package:app/main.dart",
        blame_line=45,
    )
    saved_detail = save_crash_detail(db_session, "app_test", detail)
    assert saved_detail.id is not None
    assert saved_detail.blame_file == "package:app/main.dart"

    # Gọi lại với cùng event_id -> không sinh bản ghi trùng
    saved_detail_2 = save_crash_detail(db_session, "app_test", detail)
    assert saved_detail_2.id == saved_detail.id


def test_unresolved_rows_never_overwrite_provider_evidence_by_title(db_session):
    sync_projects(
        db_session,
        [
            {
                "key": "app_test",
                "name": "Test App",
                "firebase_project_id": "test-internal",
                "console_url": "https://console.firebase.google.com/project/test-internal/crashlytics",
                "enabled": True,
            }
        ],
    )

    # 1. Lưu bản ghi ID tạm row_...
    temp_issue = CrashIssue(
        issue_id="row_1111aaaa",
        project_key="app_test",
        firebase_project_id="test-internal",
        title="Uri.decodeComponent",
        subtitle="Invalid argument",
        events_count=4,
        users_count=2,
        issue_url="https://console.firebase.google.com/list",
    )
    save_or_update_issue(db_session, temp_issue)
    assert len(get_all_issues(db_session, "app_test")) == 1

    # A matching title is insufficient evidence to delete a historical row.
    real_issue = CrashIssue(
        issue_id="d100b687f83f15767f47e5e961da9276",
        project_key="app_test",
        firebase_project_id="test-internal",
        title="Uri.decodeComponent",
        subtitle="Invalid argument",
        events_count=6,
        users_count=4,
        issue_url="https://console.firebase.google.com/issues/d100b687f83f15767f47e5e961da9276",
    )
    save_or_update_issue(db_session, real_issue)
    issues = get_all_issues(db_session, "app_test")
    assert {i.issue_id for i in issues} == {temp_issue.issue_id, real_issue.issue_id}

    temp_again = CrashIssue(
        issue_id="row_2222bbbb",
        project_key="app_test",
        firebase_project_id="test-internal",
        title="Uri.decodeComponent",
        subtitle="Invalid argument",
        events_count=9,
        users_count=5,
        issue_url="https://console.firebase.google.com/list",
    )
    save_or_update_issue(db_session, temp_again)
    issues = get_all_issues(db_session, "app_test")
    assert {i.issue_id: i.events_count for i in issues} == {
        real_issue.issue_id: 6, temp_issue.issue_id: 4, temp_again.issue_id: 9,
    }


def test_sqlite_runtime_and_indexes(tmp_path):
    import sqlite3

    from app.db.database import sqlite_defaults
    with sqlite3.connect(tmp_path / "db") as db:
        sqlite_defaults(db, None)
        for key, expected in {"foreign_keys": 1, "journal_mode": "wal", "busy_timeout": 5000}.items():
            assert db.execute("pragma " + key).fetchone()[0] == expected
