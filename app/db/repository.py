import hashlib
import json
from datetime import datetime, UTC
from typing import Optional
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, aliased

from app.db.models import CrashDetailModel, IssueModel, ProjectModel
from app.models.issue import CrashDetail, CrashIssue


def utc_now():
    return datetime.now(UTC)


def sync_projects(db: Session, projects_config: list[dict]) -> None:
    """Sync projects from YAML into database."""
    for p in projects_config:
        existing = db.query(ProjectModel).filter(ProjectModel.key == p["key"]).first()
        if existing:
            existing.name = p.get("name", existing.name)
            existing.firebase_project_id = p.get("firebase_project_id", existing.firebase_project_id)
            existing.console_url = p.get("console_url", existing.console_url)
            existing.repository_path = p.get("repository_path", existing.repository_path)
            existing.platform = p.get("platform", existing.platform)
            existing.enabled = p.get("enabled", True)
        else:
            db_proj = ProjectModel(
                key=p["key"],
                name=p.get("name", p["key"]),
                firebase_project_id=p.get("firebase_project_id", ""),
                console_url=p.get("console_url", ""),
                repository_path=p.get("repository_path"),
                platform=p.get("platform"),
                enabled=p.get("enabled", True),
            )
            db.add(db_proj)
    db.commit()


def scoped_issue_id(provider_issue_id: str, source_scope: str | None) -> str:
    if not source_scope:
        return provider_issue_id
    packed = json.dumps([source_scope, provider_issue_id], separators=(",", ":"))
    # ':' is not in the Firebase/browser issue ID alphabet.
    return "scoped:" + hashlib.sha256(packed.encode()).hexdigest()


def save_or_update_issue(
    db: Session, issue: CrashIssue, *, firebase_app_id: str | None = None,
    source_scope: str | None = None,
) -> IssueModel:
    """Save exact source identity. A title/subtitle never proves two issues are the same."""
    source_scope = firebase_app_id or source_scope
    issue_id = scoped_issue_id(issue.issue_id, source_scope)
    existing = db.get(IssueModel, (issue_id, issue.project_key))

    if existing:
        existing.platform = issue.platform or existing.platform
        existing.title = issue.title
        existing.subtitle = issue.subtitle
        existing.issue_type = issue.issue_type
        existing.status = issue.status
        existing.events_count = issue.events_count
        existing.users_count = issue.users_count
        existing.first_seen = issue.first_seen or existing.first_seen
        existing.last_seen = issue.last_seen or existing.last_seen
        existing.issue_url = issue.issue_url
        existing.updated_at = utc_now()
        db.commit()
        db.refresh(existing)
        return existing
    else:
        new_issue = IssueModel(
            issue_id=issue_id,
            provider_issue_id=issue.issue_id if not issue.issue_id.startswith("row_") else None,
            source_scope=source_scope,
            firebase_app_id=firebase_app_id,
            project_key=issue.project_key,
            firebase_project_id=issue.firebase_project_id,
            platform=issue.platform,
            title=issue.title,
            subtitle=issue.subtitle,
            issue_type=issue.issue_type,
            status=issue.status,
            events_count=issue.events_count,
            users_count=issue.users_count,
            first_seen=issue.first_seen,
            last_seen=issue.last_seen,
            issue_url=issue.issue_url,
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        db.add(new_issue)
        db.commit()
        db.refresh(new_issue)
        return new_issue


def save_crash_detail(
    db: Session, project_key: str, detail: CrashDetail, *, source_scope: str | None = None,
) -> CrashDetailModel:
    """Match known event IDs exactly. Only provisional observations may use a stack fallback."""
    issue_id = scoped_issue_id(detail.issue_id, source_scope)
    event_id = (detail.event_id or "").strip() or None
    frames_str = json.dumps([f.model_dump() for f in detail.frames], ensure_ascii=False)
    logs_str = json.dumps(detail.logs, ensure_ascii=False)
    keys_str = json.dumps(detail.keys, ensure_ascii=False)

    candidates = db.query(CrashDetailModel).filter_by(issue_id=issue_id, project_key=project_key)
    existing = None
    if event_id:
        existing = candidates.filter_by(event_id=event_id).order_by(CrashDetailModel.id).first()
    elif detail.stack_trace_raw:
        existing = candidates.filter(
            CrashDetailModel.event_id.is_(None),
            CrashDetailModel.stack_trace_raw == detail.stack_trace_raw,
            CrashDetailModel.timestamp == detail.timestamp,
            CrashDetailModel.app_version == detail.app_version,
            CrashDetailModel.os_version == detail.os_version,
            CrashDetailModel.device_model == detail.device_model,
        ).order_by(CrashDetailModel.id).first()

    if existing:
        existing.timestamp = detail.timestamp or existing.timestamp
        existing.app_version = detail.app_version or existing.app_version
        existing.os_version = detail.os_version or existing.os_version
        existing.device_model = detail.device_model or existing.device_model
        existing.stack_trace_raw = detail.stack_trace_raw or existing.stack_trace_raw
        existing.frames_json = frames_str
        existing.blame_file = detail.blame_file or existing.blame_file
        existing.blame_line = detail.blame_line or existing.blame_line
        existing.logs_json = logs_str
        existing.keys_json = keys_str
        db.commit()
        db.refresh(existing)
        return existing

    model = CrashDetailModel(
        issue_id=issue_id,
        project_key=project_key,
        event_id=event_id,
        timestamp=detail.timestamp,
        app_version=detail.app_version,
        os_version=detail.os_version,
        device_model=detail.device_model,
        stack_trace_raw=detail.stack_trace_raw,
        frames_json=frames_str,
        blame_file=detail.blame_file,
        blame_line=detail.blame_line,
        logs_json=logs_str,
        keys_json=keys_str,
    )
    db.add(model)
    db.commit()
    db.refresh(model)
    return model


def current_issues(db: Session):
    """Keep legacy evidence addressable by ID, outside the live feed after resync.

    An unscoped provider ID cannot identify an app. Once scoped evidence exists
    for that ID in this project, avoid dispatching the ambiguous copy as well.
    Never collapse two scoped apps or match by title/stack trace.
    """
    scoped = aliased(IssueModel)
    replacement = select(scoped.issue_id).where(
        scoped.project_key == IssueModel.project_key,
        scoped.firebase_project_id == IssueModel.firebase_project_id,
        scoped.provider_issue_id == IssueModel.issue_id,
        scoped.source_scope.is_not(None),
        or_(IssueModel.platform.is_(None), scoped.platform.is_(None),
            scoped.platform == IssueModel.platform),
    ).exists()
    return db.query(IssueModel).filter(or_(IssueModel.source_scope.is_not(None), ~replacement))


def get_all_issues(
    db: Session,
    project_key: Optional[str] = None,
    platform: Optional[str] = None,
) -> list[IssueModel]:
    query = current_issues(db)
    if project_key:
        query = query.filter(IssueModel.project_key == project_key)
    if platform and platform.strip().lower() not in {"all", ""}:
        query = query.filter(IssueModel.platform == platform.strip().lower())
    return query.order_by(IssueModel.events_count.desc()).all()


def update_project_sync_time(db: Session, project_key: str) -> None:
    proj = db.query(ProjectModel).filter(ProjectModel.key == project_key).first()
    if proj:
        proj.last_synced_at = utc_now()
        db.commit()
