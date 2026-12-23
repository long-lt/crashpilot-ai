"""Projects, issues, and stack-trace diagnosis endpoints."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from app.analyzer.source_mapper import build_diagnosis_report
from app.db.database import get_db
from app.db.models import IssueModel, ProjectModel
from app.db.repository import current_issues

router = APIRouter()
_DB_SESSION = Depends(get_db)


def _issue_counts(db: Session) -> dict[str, int]:
    rows = current_issues(db).with_entities(
        IssueModel.project_key, func.count(IssueModel.issue_id)
    ).group_by(IssueModel.project_key)
    return dict(rows.all())


def _find_issue(db: Session, issue_id: str, project_key: str | None):
    query = db.query(IssueModel).filter(IssueModel.issue_id == issue_id)
    if project_key is not None:
        query = query.filter(IssueModel.project_key == project_key)
    matches = query.limit(2).all()
    if not matches:
        raise HTTPException(404, "Không tìm thấy issue.")
    if len(matches) > 1:
        raise HTTPException(409, "Issue ID trùng giữa các dự án; cần project_key.")
    return matches[0]


@router.get("/api/projects")
def list_projects(db: Session = _DB_SESSION):
    counts = _issue_counts(db)
    projects = db.query(ProjectModel).all()
    return [
        {
            "key": p.key,
            "name": p.name,
            "firebase_project_id": p.firebase_project_id,
            "console_url": p.console_url,
            "repository_path": p.repository_path,
            "platform": p.platform,
            "enabled": p.enabled,
            "last_synced_at": p.last_synced_at.isoformat() if p.last_synced_at else None,
            "issue_count": counts.get(p.key, 0),
        }
        for p in projects
    ]


@router.get("/api/issues")
def list_issues(
    project_key: str | None = Query(default=None),
    issue_type: str | None = Query(default=None),
    db: Session = _DB_SESSION,
    platform: str | None = Query(default=None),
):
    query = current_issues(db).options(selectinload(IssueModel.details))
    if project_key:
        query = query.filter(IssueModel.project_key == project_key)
    if issue_type:
        query = query.filter(IssueModel.issue_type == issue_type)
    if isinstance(platform, str) and platform.strip().lower() not in {"all", ""}:
        query = query.filter(IssueModel.platform == platform.strip().lower())

    issues = query.order_by(IssueModel.events_count.desc()).all()
    return [
        {
            "issue_id": i.issue_id,
            "project_key": i.project_key,
            "firebase_project_id": i.firebase_project_id,
            "firebase_app_id": i.firebase_app_id,
            "provider_issue_id": i.provider_issue_id,
            "identity_status": i.identity_status,
            "platform": i.platform,
            "title": i.title,
            "subtitle": i.subtitle,
            "issue_type": i.issue_type,
            "status": i.status,
            "events_count": i.events_count,
            "users_count": i.users_count,
            "issue_url": i.issue_url,
            "has_details": len(i.details) > 0,
            "updated_at": i.updated_at.isoformat() if i.updated_at else None,
        }
        for i in issues
    ]


@router.get("/api/issues/{issue_id}")
def get_issue_detail(issue_id: str, db: Session = _DB_SESSION, project_key: str | None = None):
    issue = _find_issue(db, issue_id, project_key)

    latest_detail = issue.details[-1] if issue.details else None
    detail_payload = None
    if latest_detail:
        detail_payload = {
            "event_id": latest_detail.event_id,
            "timestamp": latest_detail.timestamp,
            "app_version": latest_detail.app_version,
            "os_version": latest_detail.os_version,
            "device_model": latest_detail.device_model,
            "blame_file": latest_detail.blame_file,
            "blame_line": latest_detail.blame_line,
            "stack_trace_raw": latest_detail.stack_trace_raw,
            "frames": json.loads(latest_detail.frames_json) if latest_detail.frames_json else [],
            "created_at": latest_detail.created_at.isoformat() if latest_detail.created_at else None,
        }

    return {
        "issue_id": issue.issue_id,
        "project_key": issue.project_key,
        "firebase_project_id": issue.firebase_project_id,
        "firebase_app_id": issue.firebase_app_id,
        "provider_issue_id": issue.provider_issue_id,
        "identity_status": issue.identity_status,
        "platform": issue.platform,
        "title": issue.title,
        "subtitle": issue.subtitle,
        "issue_type": issue.issue_type,
        "status": issue.status,
        "events_count": issue.events_count,
        "users_count": issue.users_count,
        "issue_url": issue.issue_url,
        "updated_at": issue.updated_at.isoformat() if issue.updated_at else None,
        "latest_detail": detail_payload,
    }


@router.get("/api/issues/{issue_id}/diagnose")
def diagnose_issue(issue_id: str, db: Session = _DB_SESSION, project_key: str | None = None):
    issue = _find_issue(db, issue_id, project_key)

    project = db.query(ProjectModel).filter(ProjectModel.key == issue.project_key).first()
    latest_detail = issue.details[-1] if issue.details else None

    report = build_diagnosis_report(
        issue_id=issue.issue_id,
        title=issue.title,
        subtitle=issue.subtitle,
        stack_trace=latest_detail.stack_trace_raw if latest_detail else "",
        blame_file=latest_detail.blame_file if latest_detail else None,
        blame_line=latest_detail.blame_line if latest_detail else None,
        repository_path=project.repository_path if project else None,
        app_version=latest_detail.app_version if latest_detail else None,
        os_version=latest_detail.os_version if latest_detail else None,
    )
    return report.model_dump()
