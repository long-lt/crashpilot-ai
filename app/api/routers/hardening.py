"""Stage 5 environment hardening rules, proposals, sampling, and rollback endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.schemas import (
    HardeningProposalDecisionRequest,
    HardeningRuleAddRequest,
    HardeningRuleDeleteRequest,
    HardeningSamplingAIRequest,
    as_dict,
)
from app.db.database import get_db

router = APIRouter()
_DB_SESSION = Depends(get_db)
_REQUIRED_BODY = Body(...)
_OPTIONAL_BODY = Body(default_factory=dict)


@router.get("/api/hardening/rules")
def get_environment_rules_api():
    from app.hardening import load_environment_rules

    return load_environment_rules().model_dump(mode="json", exclude_none=True)


@router.post("/api/hardening/rules")
def add_environment_rule_api(payload: HardeningRuleAddRequest = _REQUIRED_BODY, db: Session = _DB_SESSION):
    from app.hardening import (
        CustomAuditRule,
        DiffRule,
        add_custom_audit_rule,
        add_diff_rule,
        add_extra_mechanical_check,
        add_forbidden_path_pattern,
    )

    data = as_dict(payload)
    sess = db if isinstance(db, Session) else None
    proj_key = str(data.get("project_key") or "").strip() or None
    kind = str(data.get("kind") or "audit_rule").strip().lower()
    try:
        if kind in ("audit_rule", "custom_audit_rules"):
            rule = CustomAuditRule.model_validate({**data, "project_key": proj_key})
            return add_custom_audit_rule(rule, db=sess)
        if kind in ("diff_rule", "forbidden_diff_patterns"):
            rule = DiffRule(
                id=str(data.get("id") or "").strip(),
                pattern=str(data.get("pattern") or "").strip(),
                message=str(data.get("message") or data.get("description") or data.get("id") or "").strip(),
                project_key=proj_key,
            )
            return add_diff_rule(rule, db=sess)
        if kind in ("forbidden_path", "forbidden_path_patterns"):
            return add_forbidden_path_pattern(str(data.get("pattern") or ""), db=sess, project_key=proj_key)
        if kind in ("extra_check", "extra_mechanical_checks"):
            return add_extra_mechanical_check(
                data.get("command") or data.get("pattern") or "", db=sess, project_key=proj_key
            )
        raise ValueError(f"Loại luật không được hỗ trợ: {kind}")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Rule không hợp lệ: {exc}") from exc


@router.post("/api/hardening/rules/delete")
def delete_environment_rule_api(payload: HardeningRuleDeleteRequest = _REQUIRED_BODY, db: Session = _DB_SESSION):
    from app.hardening import delete_environment_rule

    data = as_dict(payload)
    sess = db if isinstance(db, Session) else None
    proj_key = str(data.get("project_key") or "").strip() or None
    kind = str(data.get("kind") or "").strip()
    target = data.get("target")
    if target is None:
        target = next((data[k] for k in ("id", "pattern", "index") if data.get(k) is not None), None)
    if not kind or target is None:
        raise HTTPException(status_code=400, detail="Thiếu thông tin kind hoặc target để xóa luật.")
    try:
        result = delete_environment_rule(kind, target, db=sess, project_key=proj_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not result["deleted"]:
        raise HTTPException(status_code=404, detail="Không tìm thấy luật trong phạm vi đã chọn.")
    return result


@router.get("/api/hardening/sampling")
def get_morning_sampling_api(
    limit: int = Query(default=25, ge=1, le=100),
    project_key: str | None = Query(default=None),
):
    from app.hardening import sample_recent_runs

    return sample_recent_runs(limit=limit, project_key=project_key)


@router.post("/api/hardening/sampling/ai")
def run_ai_morning_sampling_api(payload: HardeningSamplingAIRequest = _OPTIONAL_BODY, db: Session = _DB_SESSION):
    from app.db.models import TaskModel
    from app.hardening import propose_rules_with_ai_agent, sync_rule_proposals_to_db

    data = as_dict(payload)
    limit = max(1, min(50, int(data.get("limit") or 15)))
    project_key = str(data.get("project_key") or "").strip() or None
    res = propose_rules_with_ai_agent(limit=limit, project_key=project_key)
    if isinstance(db, Session):
        tasks = db.query(TaskModel).all()
        t_by_cls = {t.cluster_id: t.task_id for t in tasks}
        t_by_run = {t.latest_run_id: t.task_id for t in tasks if t.latest_run_id}
        res["saved_proposals"] = sync_rule_proposals_to_db(
            db,
            res.get("proposals") or [],
            project_key=project_key,
            task_by_cluster=t_by_cls,
            task_by_run=t_by_run,
        )
    return res


@router.post("/api/hardening/proposals/{proposal_id}/decide")
def decide_hardening_proposal_api(
    proposal_id: str,
    payload: HardeningProposalDecisionRequest = _OPTIONAL_BODY,
    db: Session = _DB_SESSION,
):
    from app.hardening import decide_rule_proposal

    data = as_dict(payload)
    decision = str(data.get("decision") or "approve").strip().lower()
    scope = str(data.get("scope") or "global").strip().lower()
    try:
        return decide_rule_proposal(db, proposal_id, decision, scope=scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/hardening/history/{change_id}/rollback")
def rollback_hardening_change_api(change_id: int, db: Session = _DB_SESSION):
    from app.hardening import rollback_rule_change

    try:
        return rollback_rule_change(db, change_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
