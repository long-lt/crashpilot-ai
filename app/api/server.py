import logging
import threading
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from app.api.routers.dashboard_tasks import (
    _build_project_lifecycle_bundle,
    _build_trend_7d,
    _compute_pipeline_steps_state,
    _parse_iso_dt,
    _project_sources_labels,
    _run_status,
    _run_summary,
    _run_timestamp,
    _unique_created_prs,
    execute_filtered_tasks_api,
    execute_task_api,
    get_dashboard_overview_api,
    get_project_activity_api,
    get_project_detail_overview_api,
    get_project_hardening_api,
    get_project_verifications_api,
    get_task_detail_api,
    list_project_tasks_api,
    retry_cluster_run_api,
    retry_task_from_step_api,
    run_project_discovery_api,
    sync_project_state_api,
    update_task_api,
)
from app.api.routers.dashboard_tasks import router as dashboard_tasks_router
from app.api.routers.hardening import (
    add_environment_rule_api,
    decide_hardening_proposal_api,
    delete_environment_rule_api,
    get_environment_rules_api,
    get_morning_sampling_api,
    rollback_hardening_change_api,
    run_ai_morning_sampling_api,
)
from app.api.routers.hardening import router as hardening_router
from app.api.routers.issues import (
    _find_issue,
    _issue_counts,
    diagnose_issue,
    get_issue_detail,
    list_issues,
    list_projects,
)
from app.api.routers.issues import router as issues_router
from app.api.routers.runs_system import (
    get_context_clusters,
    get_run_diff_and_brief_api,
    get_run_live_log_api,
    inspect_git_branches_api,
    list_constrained_runs,
    pick_local_path_api,
    run_context_collection,
    stream_run_live_log_api,
    stream_run_status_api,
)
from app.api.routers.runs_system import router as runs_system_router
from app.api.routers.settings import (
    _update_agent_settings,
    delete_project_settings_api,
    get_agent_settings_api,
    get_projects_settings_api,
    get_wakeup_schedule_api,
    patch_project_settings_api,
    scan_and_probe_agents_api,
    update_agent_settings_api,
    update_wakeup_schedule_api,
    upsert_project_settings_api,
)
from app.api.routers.settings import router as settings_router
from app.db.database import init_db

logger = logging.getLogger(__name__)

__all__ = [
    "DASHBOARD_FILE",
    "_build_project_lifecycle_bundle",
    "_build_trend_7d",
    "_compute_pipeline_steps_state",
    "_find_issue",
    "_issue_counts",
    "_parse_iso_dt",
    "_project_sources_labels",
    "_run_status",
    "_run_summary",
    "_run_timestamp",
    "_unique_created_prs",
    "_update_agent_settings",
    "add_environment_rule_api",
    "app",
    "decide_hardening_proposal_api",
    "delete_environment_rule_api",
    "delete_project_settings_api",
    "diagnose_issue",
    "execute_filtered_tasks_api",
    "execute_task_api",
    "get_agent_settings_api",
    "get_context_clusters",
    "get_dashboard_overview_api",
    "get_environment_rules_api",
    "get_issue_detail",
    "get_morning_sampling_api",
    "get_project_activity_api",
    "get_project_detail_overview_api",
    "get_project_hardening_api",
    "get_project_verifications_api",
    "get_projects_settings_api",
    "get_run_diff_and_brief_api",
    "get_run_live_log_api",
    "get_task_detail_api",
    "get_wakeup_schedule_api",
    "health_check",
    "inspect_git_branches_api",
    "list_constrained_runs",
    "list_issues",
    "list_project_tasks_api",
    "list_projects",
    "local_access_only",
    "patch_project_settings_api",
    "pick_local_path_api",
    "retry_cluster_run_api",
    "retry_task_from_step_api",
    "rollback_hardening_change_api",
    "run_ai_morning_sampling_api",
    "run_context_collection",
    "run_project_discovery_api",
    "scan_and_probe_agents_api",
    "stream_run_live_log_api",
    "stream_run_status_api",
    "sync_project_state_api",
    "sync_run_now",
    "sync_status",
    "update_agent_settings_api",
    "update_task_api",
    "update_wakeup_schedule_api",
    "upsert_project_settings_api",
]

DASHBOARD_FILE = Path(__file__).with_name("dashboard.html")
scheduler = None
_active_retry_lock = threading.Lock()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global scheduler
    import os

    from app.scheduler import scheduler_from_env

    init_db()
    scheduler = scheduler_from_env()
    if scheduler:
        startup = os.environ.get("CRASHPILOT_STARTUP_CYCLE") == "1"
        delay = scheduler.interval if startup else int(
            os.environ.get("CRASHPILOT_SYNC_INITIAL_DELAY_MIN", scheduler.interval)
        )
        scheduler.start(initial_delay_minutes=delay, startup=startup)
    try:
        yield
    finally:
        if scheduler:
            await scheduler.stop()


app = FastAPI(
    title="CrashPilot AI",
    description="Local-first Firebase Crashlytics Monitoring & Analysis Dashboard",
    version="0.4.0",
    lifespan=lifespan,
)
app.include_router(issues_router)
app.include_router(settings_router)
app.include_router(hardening_router)
app.include_router(runs_system_router)
app.include_router(dashboard_tasks_router)


def _loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host or "").is_loopback
    except ValueError:
        return False


@app.middleware("http")
async def local_access_only(request, call_next):
    # The supported deployment is a single-user desktop, without a reverse proxy.
    try:
        allowed = (
            request.client
            and _loopback(request.client.host)
            and _loopback(request.url.hostname)
            and not any(
                h in request.headers
                for h in ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip")
            )
        )
        origin = request.headers.get("origin")
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            allowed = allowed and request.headers.get("sec-fetch-site") not in {"cross-site", "same-site"}
            if origin:
                allowed = allowed and origin == str(request.base_url).rstrip("/")
    except ValueError:
        allowed = False
    if not allowed:
        return JSONResponse({"detail": "Dashboard chỉ cho phép truy cập cục bộ."}, status_code=403)
    return await call_next(request)


@app.get("/health")
@app.get("/api/health")
def health_check():
    return {"status": "ok", "service": "crashpilot-ai"}


@app.get("/api/sync/status")
def sync_status():
    if not scheduler:
        return {"enabled": False}
    return scheduler.status()


@app.post("/api/sync/run")
async def sync_run_now(project_key: str | None = None):
    return _queue_cycle(project_key)


def _queue_cycle(project_key=None, cluster_id=None):
    from app.config import load_all_projects

    if project_key is not None:
        project = next((p for p in load_all_projects() if p["key"] == project_key), None)
        if project is None:
            raise HTTPException(404, "Không tìm thấy dự án.")
        if not project.get("enabled", False):
            raise HTTPException(409, "Dự án đang tắt.")
    if not scheduler:
        raise HTTPException(status_code=503, detail="Bộ xử lý đồng bộ chưa sẵn sàng.")
    queued = not _active_retry_lock.locked() and scheduler.trigger_now(project_key, cluster_id)
    return {
        "queued": queued,
        "reason": None if queued else "already_running",
        "project_key": project_key,
        "cluster_id": cluster_id,
    }


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return HTMLResponse(content=DASHBOARD_FILE.read_text(encoding="utf-8"))
