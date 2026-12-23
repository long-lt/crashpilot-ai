"""Agent, project, and wakeup schedule settings endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.routers.issues import _issue_counts
from app.api.schemas import (
    AgentScanRequest,
    AgentSettingsUpdate,
    ProjectUpsertRequest,
    WakeupScheduleRequest,
    as_dict,
)
from app.config_files import editing_config
from app.db.database import get_db
from app.db.models import ProjectModel

router = APIRouter()
_DB_SESSION = Depends(get_db)
_REQUIRED_BODY = Body(...)
_OPTIONAL_BODY = Body(default_factory=dict)


@router.get("/api/settings/agents")
def get_agent_settings_api():
    from app.constrained_runner.agents import (
        NEED_LABELS,
        detect_installed_agents,
        load_agent_settings,
    )

    settings = load_agent_settings()
    return {
        "enable_agent_execution": settings.enable_agent_execution,
        "default_agent": settings.default_agent,
        "routing": settings.routing,
        "pipeline_steps": {
            k: [item.model_dump() for item in v]
            for k, v in settings.pipeline_steps.items()
        },
        "need_labels": NEED_LABELS,
        "agents": detect_installed_agents(settings),
    }


@router.put("/api/settings/agents")
def update_agent_settings_api(payload: AgentSettingsUpdate = _REQUIRED_BODY):
    from app.constrained_runner.agents import DEFAULT_AGENTS_CONFIG_PATH
    with editing_config(DEFAULT_AGENTS_CONFIG_PATH):
        return _update_agent_settings(as_dict(payload))


def _update_agent_settings(payload):
    from app.constrained_runner.agents import (
        NEED_LABELS,
        PIPELINE_ROUTES,
        PipelineAgentAssignment,
        detect_installed_agents,
        load_agent_settings,
        save_agent_settings,
        sync_step_routing,
    )

    settings = load_agent_settings()
    valid_ids = set(settings.profiles.keys()) | {"none"}

    if "enable_agent_execution" in payload:
        if not isinstance(payload["enable_agent_execution"], bool):
            raise HTTPException(status_code=422, detail="'enable_agent_execution' phải là boolean.")
        settings.enable_agent_execution = payload["enable_agent_execution"]
    if "default_agent" in payload:
        da = str(payload["default_agent"])
        if da not in valid_ids:
            raise HTTPException(status_code=400, detail=f"Agent không hợp lệ: {da}")
        settings.default_agent = da
    if "routing" in payload and isinstance(payload["routing"], dict):
        for need, agent_id in payload["routing"].items():
            aid = str(agent_id)
            if aid not in valid_ids:
                raise HTTPException(status_code=400, detail=f"Agent không hợp lệ cho '{need}': {aid}")
            settings.routing[need] = aid
        # Đồng bộ ngược sang pipeline_steps để không bị lệch giữa 2 cấu trúc
        for step_key, routes in PIPELINE_ROUTES.items():
            for i, item in enumerate(settings.pipeline_steps.get(step_key) or []):
                route = step_key if len(routes) == 1 and i == 0 else item.track
                if route and route in payload["routing"]:
                    item.agent_id = settings.routing[route]
        sync_step_routing(settings, PIPELINE_ROUTES)
    if "models" in payload and isinstance(payload["models"], dict):
        for agent_id, model_val in payload["models"].items():
            if agent_id in settings.profiles:
                settings.profiles[agent_id].model = str(model_val or "").strip()
    if "profiles" in payload and isinstance(payload["profiles"], dict):
        for agent_id, pdata in payload["profiles"].items():
            if agent_id in settings.profiles and isinstance(pdata, dict):
                if "model" in pdata:
                    settings.profiles[agent_id].model = str(pdata.get("model") or "").strip()
                if pdata.get("timeout_sec"):
                    settings.profiles[agent_id].timeout_sec = max(30, int(pdata["timeout_sec"]))
    if "pipeline_steps" in payload and isinstance(payload["pipeline_steps"], dict):
        new_steps: dict[str, list[PipelineAgentAssignment]] = {}
        for step_key, items in payload["pipeline_steps"].items():
            if step_key not in PIPELINE_ROUTES or not isinstance(items, list):
                raise HTTPException(status_code=422, detail=f"Bước hoặc danh sách phân công không hợp lệ: {step_key}")
            parsed: list[PipelineAgentAssignment] = []
            for item in items:
                if not isinstance(item, dict):
                    raise HTTPException(status_code=422, detail=f"Phân công không hợp lệ cho bước '{step_key}'.")
                aid = str(item.get("agent_id") or "").strip()
                if aid not in valid_ids:
                    raise HTTPException(status_code=400, detail=f"Agent không hợp lệ cho bước '{step_key}': {aid}")
                parsed.append(
                    PipelineAgentAssignment(
                        name=str(item.get("name") or f"{aid}-agent").strip() or f"{aid}-agent",
                        agent_id=aid,
                        role=str(item.get("role") or "Primary").strip() or "Primary",
                        description=str(item.get("description") or "").strip(),
                        model=str(item.get("model") or "").strip(),
                        track=str(item.get("track")).strip() if item.get("track") else None,
                    )
                )
            new_steps[step_key] = parsed
        if new_steps:
            settings.pipeline_steps.update(new_steps)
            try:
                sync_step_routing(settings, new_steps, strict=True)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

    saved_path = save_agent_settings(settings)
    return {
        "saved": True,
        "path": str(saved_path),
        "enable_agent_execution": settings.enable_agent_execution,
        "default_agent": settings.default_agent,
        "routing": settings.routing,
        "pipeline_steps": {
            k: [item.model_dump() for item in v]
            for k, v in settings.pipeline_steps.items()
        },
        "need_labels": dict(NEED_LABELS),
        "agents": detect_installed_agents(settings),
    }


@router.post("/api/settings/agents/scan")
def scan_and_probe_agents_api(payload: AgentScanRequest = _OPTIONAL_BODY):
    """Quét CLI Coding Agents trên máy, kiểm tra hoạt động thực tế (health probe) và danh sách model."""
    from concurrent.futures import ThreadPoolExecutor

    from app.constrained_runner.agents import (
        NEED_LABELS,
        detect_installed_agents,
        load_agent_settings,
        probe_cli_agent,
    )

    data = as_dict(payload)
    settings = load_agent_settings()
    target_id = str(data.get("agent_id") or "").strip()
    model_overrides: dict = data.get("models") if isinstance(data.get("models"), dict) else {}

    for aid, mval in model_overrides.items():
        if aid in settings.profiles and mval is not None:
            settings.profiles[aid].model = str(mval).strip()

    to_probe = (
        [(target_id, settings.profiles[target_id])]
        if (target_id and target_id in settings.profiles)
        else list(settings.profiles.items())
    )

    def _run_one(item):
        aid, prof = item
        override = model_overrides.get(aid) if aid in model_overrides else None
        return aid, probe_cli_agent(aid, prof, model_override=override)

    with ThreadPoolExecutor(max_workers=max(1, len(to_probe))) as pool:
        list(pool.map(_run_one, to_probe))

    return {
        "scanned": True,
        "enable_agent_execution": settings.enable_agent_execution,
        "default_agent": settings.default_agent,
        "routing": settings.routing,
        "need_labels": NEED_LABELS,
        "agents": detect_installed_agents(settings, probe=False, force_refresh=True),
    }


@router.get("/api/settings/projects")
def get_projects_settings_api(db: Session = _DB_SESSION):
    from app.config import inspect_git_repository, load_all_projects, resolve_crashlytics_backend

    projects = load_all_projects()
    counts = _issue_counts(db)
    out = []
    for p in projects:
        repo = str(p.get("repository_path") or "")
        git_info = inspect_git_repository(repo)
        repo_exists = git_info["repo_exists"]
        exec_cfg = p.get("execution") or {}
        file_src = next((s for s in (p.get("sources") or []) if s.get("type") == "file"), None)
        out.append(
            {
                "key": p["key"],
                "name": p.get("name") or p["key"],
                "firebase_project_id": p.get("firebase_project_id") or "",
                "crashlytics_backend": p.get("crashlytics_backend") or "",
                "effective_crashlytics_backend": resolve_crashlytics_backend(p),
                "console_url": p.get("console_url") or "",
                "console_url_ios": p.get("console_url_ios") or "",
                "console_url_android": p.get("console_url_android") or "",
                "repository_path": repo,
                "repo_exists": repo_exists,
                "is_git": git_info["is_git"],
                "current_branch": git_info["current_branch"],
                "git_branches": git_info["branches"],
                "default_base_branch": git_info["default_base_branch"],
                "platform": p.get("platform") or "flutter",
                "enabled": bool(p.get("enabled", True)),
                "scan_interval_minutes": int(p.get("scan_interval_minutes") or 60),
                "dry_run": bool(exec_cfg.get("dry_run", True)),
                "auto_create_pr": bool(exec_cfg.get("auto_create_pr", False)),
                "auto_merge": bool(exec_cfg.get("auto_merge", False)),
                "base_branch": str(exec_cfg.get("base_branch") or git_info["default_base_branch"] or "main"),
                "input_file_path": str(file_src.get("path") or "") if file_src else "",
                "issue_count": counts.get(p["key"], 0),
            }
        )
    return out


@router.post("/api/settings/projects")
def upsert_project_settings_api(payload: ProjectUpsertRequest = _REQUIRED_BODY, db: Session = _DB_SESSION):
    from app.config import ProjectConfigValidationError, load_all_projects, upsert_project_config
    from app.db.repository import sync_projects

    try:
        saved = upsert_project_config(as_dict(payload))
    except ProjectConfigValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    sync_projects(db, load_all_projects())
    return {"saved": True, "project": saved}


@router.patch("/api/settings/projects/{project_key}")
def patch_project_settings_api(
    project_key: str,
    payload: ProjectUpsertRequest = _REQUIRED_BODY,
    db: Session = _DB_SESSION,
):
    from app.config import ProjectConfigValidationError, load_all_projects, upsert_project_config
    from app.db.repository import sync_projects

    try:
        saved = upsert_project_config({**as_dict(payload), "key": project_key}, existing_only=True)
    except ProjectConfigValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    sync_projects(db, load_all_projects())
    return {"saved": True, "project": saved}


@router.delete("/api/settings/projects/{project_key}")
def delete_project_settings_api(project_key: str, db: Session = _DB_SESSION):
    from app.config import delete_project_config

    deleted = delete_project_config(project_key)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy dự án '{project_key}'")

    db_proj = db.query(ProjectModel).filter(ProjectModel.key == project_key).first()
    if db_proj:
        db_proj.enabled = False
        db.commit()
    return {"deleted": True, "key": project_key}


@router.get("/api/settings/wakeup")
def get_wakeup_schedule_api():
    from app.wakeup_schedule import get_wakeup_status

    return get_wakeup_status()


@router.put("/api/settings/wakeup")
def update_wakeup_schedule_api(payload: WakeupScheduleRequest = _OPTIONAL_BODY):
    from app.wakeup_schedule import apply_wakeup_schedule

    try:
        return apply_wakeup_schedule(as_dict(payload))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
