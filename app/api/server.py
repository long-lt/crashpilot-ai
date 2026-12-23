import json
import logging
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Body, Depends, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session, selectinload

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
from app.config import project_sources
from app.constrained_runner.models import (
    COMPLETED_RUN_STATUSES,
    FAILED_RUN_STATUSES,
    classify_run_status,
)
from app.db.database import get_db, init_db
from app.db.models import IssueModel, ProjectModel, TaskModel
from app.db.repository import current_issues
from app.db.task_lifecycle import effective_task_ui_status, task_dispatch_blocked

logger = logging.getLogger(__name__)

# FastAPI resolves these declarations for each request.
_DB_SESSION = Depends(get_db)
_REQUIRED_BODY = Body(...)
_OPTIONAL_BODY = Body(default_factory=dict)

__all__ = [
    "DASHBOARD_FILE",
    "_find_issue",
    "_issue_counts",
    "_update_agent_settings",
    "add_environment_rule_api",
    "app",
    "decide_hardening_proposal_api",
    "delete_environment_rule_api",
    "delete_project_settings_api",
    "diagnose_issue",
    "get_agent_settings_api",
    "get_context_clusters",
    "get_environment_rules_api",
    "get_issue_detail",
    "get_morning_sampling_api",
    "get_projects_settings_api",
    "get_run_diff_and_brief_api",
    "get_run_live_log_api",
    "get_wakeup_schedule_api",
    "health_check",
    "inspect_git_branches_api",
    "list_constrained_runs",
    "list_issues",
    "list_projects",
    "local_access_only",
    "patch_project_settings_api",
    "pick_local_path_api",
    "rollback_hardening_change_api",
    "run_ai_morning_sampling_api",
    "run_context_collection",
    "scan_and_probe_agents_api",
    "stream_run_live_log_api",
    "update_agent_settings_api",
    "update_wakeup_schedule_api",
    "upsert_project_settings_api",
]

DASHBOARD_FILE = Path(__file__).with_name("dashboard.html")
scheduler = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global scheduler
    import os

    from app.scheduler import scheduler_from_env

    init_db()
    scheduler = scheduler_from_env()
    if scheduler:
        startup = os.environ.get("CRASHPILOT_STARTUP_CYCLE") == "1"
        delay = scheduler.interval if startup else int(os.environ.get("CRASHPILOT_SYNC_INITIAL_DELAY_MIN", scheduler.interval))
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
        allowed = (request.client and _loopback(request.client.host) and _loopback(request.url.hostname)
                   and not any(h in request.headers for h in ("forwarded", "x-forwarded-for", "x-forwarded-host",
                                                              "x-forwarded-proto", "x-real-ip")))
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


_active_retry_lock = threading.Lock()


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
    return {"queued": queued, "reason": None if queued else "already_running",
            "project_key": project_key, "cluster_id": cluster_id}


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        s = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except Exception:
        logger.debug("Cannot parse dashboard timestamp", exc_info=True)
        return None


def _run_status(r: dict) -> str:
    status = str(r.get("overall_status") or r.get("status") or "").upper()
    if r.get("dry_run") and status == "VERIFIED_NO_CHANGES":
        return "DRY_RUN_VERIFIED"
    return status


def _run_timestamp(r: dict) -> str | None:
    return r.get("finished_at") or r.get("created_at") or r.get("started_at")


def _run_summary(r: dict) -> str:
    if r.get("summary"):
        return str(r["summary"])
    steps = r.get("steps") or []
    for s in reversed(steps):
        msg = s.get("summary") or s.get("detail")
        if msg:
            return str(msg)
    return _run_status(r)


def _compute_pipeline_steps_state(latest_run: dict | None, has_clusters: bool) -> list[dict]:
    """Tính trạng thái 4 bước Processing Flow từ dữ liệu chạy thật."""
    if not latest_run:
        return [
            {"step": 1, "key": "collect_group", "status": "completed" if has_clusters else "pending"},
            {"step": 2, "key": "prepare_context", "status": "pending"},
            {"step": 3, "key": "agent_execution", "status": "pending"},
            {"step": 4, "key": "validate_deliver", "status": "pending"},
        ]

    run_status = _run_status(latest_run)
    raw_steps = latest_run.get("steps") or []
    step_map = {int(s.get("step") or s.get("step_number") or 0): str(s.get("status") or "").upper() for s in raw_steps}

    def norm_step(num: int, fallback: str = "pending") -> str:
        st = step_map.get(num, "")
        if st in {"DONE", "PASSED", "COMPLETED", "OK", "SKIPPED"}:
            return "completed"
        if st in {"RUNNING", "IN_PROGRESS"}:
            return "running"
        if st in {"FAILED", "BLOCKED", "ERROR"}:
            return "failed"
        return fallback

    # Mapping: B1 (collect_group) luôn completed khi đã có run; B2=step1/2, B3=step3, B4=step4
    s1 = "completed"
    s2 = norm_step(1, "completed" if run_status in COMPLETED_RUN_STATUSES else "pending")
    if s2 == "completed" and step_map.get(2):
        s2 = norm_step(2, s2)
    s3 = norm_step(3, "completed" if run_status in COMPLETED_RUN_STATUSES else "pending")
    s4 = norm_step(4, "completed" if run_status in COMPLETED_RUN_STATUSES else "pending")
    if run_status in FAILED_RUN_STATUSES and "failed" not in {s2, s3, s4}:
        if s3 == "pending":
            s2 = "failed"
        elif s4 == "pending":
            s3 = "failed"
        else:
            s4 = "failed"
    return [
        {"step": 1, "key": "collect_group", "status": s1},
        {"step": 2, "key": "prepare_context", "status": s2},
        {"step": 3, "key": "agent_execution", "status": s3},
        {"step": 4, "key": "validate_deliver", "status": s4},
    ]


def _build_trend_7d(
    tasks: list[TaskModel], runs: list[dict], project_key: str | None = None,
    *, clusters: list[dict] | None = None,
) -> list[dict]:
    now = datetime.now(UTC)
    days = [(now - timedelta(days=i)).date() for i in range(6, -1, -1)]
    created_by_day = {d.isoformat(): 0 for d in days}
    completed_by_day = dict.fromkeys(created_by_day, 0)

    def day(dt):
        if isinstance(dt, str):
            dt = _parse_iso_dt(dt)
        if not dt:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).date().isoformat()

    created = {}
    completed = {}

    def task_key(project, cluster):
        if project and cluster and (not project_key or project == project_key):
            return project, cluster
        return None

    def keep_earliest(target, key, value):
        stamp = day(value)
        if key is not None and stamp is not None and (key not in target or stamp < target[key]):
            target[key] = stamp

    for task in tasks:
        key = task_key(task.project_key, task.cluster_id)
        keep_earliest(created, key, task.created_at)
        if task.raw_status == "DONE":
            keep_earliest(completed, key, task.manual_workflow_at)
    durable_keys = set(created)
    for cluster in clusters or []:
        key = task_key(cluster.get("project_key"), cluster.get("cluster_id"))
        if key is None or key in durable_keys:
            continue
        event_days = [day(event.get("collected_at")) for event in cluster.get("events", [])]
        dates = [value for value in event_days if value is not None]
        if dates:
            earliest_day = min(dates)
            if key not in created or earliest_day < created[key]:
                created[key] = earliest_day
        else:
            keep_earliest(created, key, cluster.get("updated_at"))
    for run in runs:
        key = task_key(run.get("project_key"), run.get("cluster_id"))
        if key is None:
            continue
        if key not in durable_keys:
            keep_earliest(created, key, run.get("created_at") or _run_timestamp(run))
        if not run.get("dry_run") and classify_run_status(_run_status(run)) == "completed":
            keep_earliest(completed, key, _run_timestamp(run))

    for stamp in created.values():
        if stamp in created_by_day:
            created_by_day[stamp] += 1
    for stamp in completed.values():
        if stamp in completed_by_day:
            completed_by_day[stamp] += 1

    return [
        {"date": d.isoformat(), "label": d.strftime("%b %d"),
         "created": created_by_day[d.isoformat()], "completed": completed_by_day[d.isoformat()]}
        for d in days
    ]


def _project_sources_labels(proj_cfg: dict) -> list[str]:
    labels: list[str] = []
    if any(src.get("type") == "crashlytics" for src in project_sources(proj_cfg)) and any(
        proj_cfg.get(field) for field in (
            "firebase_project_id", "console_url", "console_url_ios", "console_url_android"
        )
    ):
        labels.append("Crashlytics")
    if proj_cfg.get("repository_path"):
        labels.append("Code Scan")
    for src in proj_cfg.get("sources") or []:
        if not src.get("enabled", True):
            continue
        t = str(src.get("type") or "").lower()
        if t in {"file", "inbox_json"} and "Task File" not in labels:
            labels.append("Task File")
    return labels or ["Crashlytics"]


def _unique_created_prs(runs: list[dict]) -> list[dict]:
    result = {}
    for run in runs:  # newest first
        if run.get("dry_run"):
            continue
        value = str(run.get("pr_url") or "").strip()
        try:
            parsed = urlsplit(value)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or not parsed.path.strip("/"):
                continue
        except ValueError:
            continue
        key = (parsed.netloc.lower(), parsed.path.rstrip("/"))
        result.setdefault(key, run)
    return list(result.values())


@app.get("/api/dashboard/overview")
def get_dashboard_overview_api(
    project_key: str | None = Query(default=None),
    db: Session = _DB_SESSION,
):
    from app.config import inspect_git_repository, load_all_projects
    from app.constrained_runner import ConstrainedFourStepRunner
    from app.context_collector import EventBufferQueue

    cfg_projects = load_all_projects()
    db_projects = {p.key: p for p in db.query(ProjectModel).all()}
    issues = current_issues(db).options(selectinload(IssueModel.details)).order_by(IssueModel.events_count.desc()).all()
    queued = EventBufferQueue().load()
    clusters = [c.model_dump(mode="json") for c in queued]
    runs = [r.model_dump(mode="json") for r in ConstrainedFourStepRunner().list_runs()]
    aliases = EventBufferQueue.history_aliases(queued)
    for run in runs:
        run["cluster_id"] = aliases.get((run["project_key"], run["cluster_id"]), run["cluster_id"])
    sync_info = scheduler.status() if scheduler else {"enabled": False, "running": False}

    # Map latest run by (project_key, cluster_id)
    latest_run_by_cluster: dict[tuple[str, str], dict] = {}
    for r in runs:
        cid = r.get("cluster_id")
        pkey = str(r.get("project_key") or "")
        if cid and (pkey, cid) not in latest_run_by_cluster:
            latest_run_by_cluster[(pkey, cid)] = r

    task_models = db.query(TaskModel).all()
    stored_tasks = {(task.project_key, task.cluster_id): task for task in task_models}
    relevant = set(stored_tasks) | set(latest_run_by_cluster) | {
        (c["project_key"], c["cluster_id"]) for c in clusters if c.get("cluster_id")
    }
    configured_keys = {p["key"] for p in cfg_projects}
    all_status = dict.fromkeys(("completed", "preview", "running", "pending", "failed", "inactive"), 0)
    counts_by_project = {key: all_status.copy() for key in configured_keys}
    for key in relevant:
        if key[0] not in counts_by_project:
            continue
        status = effective_task_ui_status(stored_tasks.get(key), latest_run_by_cluster.get(key))
        all_status[status] += 1
        counts_by_project[key[0]][status] += 1
    status_counts = counts_by_project.get(project_key, dict.fromkeys(all_status, 0)) if project_key else all_status
    prs_created = len(_unique_created_prs([r for r in runs if r.get("project_key") in configured_keys]))
    total_tasks_all = sum(all_status.values())
    total_tasks_filtered = sum(status_counts.values())

    # Per-project overview
    name_map = {p["key"]: (p.get("name") or p["key"]) for p in cfg_projects}
    projects_overview = []
    for p in cfg_projects:
        pkey = p["key"]
        db_p = db_projects.get(pkey)
        p_runs = [r for r in runs if r.get("project_key") == pkey]
        p_issues = [i for i in issues if i.project_key == pkey]
        p_counts = counts_by_project[pkey]
        p_completed, p_running, p_failed = (p_counts[k] for k in ("completed", "running", "failed"))
        p_total = sum(p_counts.values())
        progress_pct = round((p_completed / p_total) * 100) if p_total > 0 else 0
        repo = str(p.get("repository_path") or "")
        git_info = inspect_git_repository(repo)
        repo_exists = git_info["repo_exists"]
        enabled = bool(p.get("enabled", True))

        if p_running > 0:
            p_status = "running"
        elif not enabled:
            p_status = "disabled"
        elif p_failed > 0 or not repo_exists:
            p_status = "attention"
        else:
            p_status = "active"

        last_cycle = None
        if p_runs:
            last_cycle = _run_timestamp(p_runs[0])
        elif db_p and db_p.last_synced_at:
            last_cycle = db_p.last_synced_at.isoformat()

        exec_cfg = p.get("execution") or {}
        projects_overview.append(
            {
                "key": pkey,
                "name": p.get("name") or pkey,
                "platform": p.get("platform") or "flutter",
                "enabled": enabled,
                "scan_interval_minutes": int(p.get("scan_interval_minutes") or 60),
                "dry_run": bool(exec_cfg.get("dry_run", True)),
                "auto_create_pr": bool(exec_cfg.get("auto_create_pr", False)),
                "auto_merge": bool(exec_cfg.get("auto_merge", False)),
                "base_branch": str(exec_cfg.get("base_branch") or git_info["default_base_branch"] or "main"),
                "current_branch": git_info["current_branch"],
                "git_branches": git_info["branches"],
                "is_git": git_info["is_git"],
                "repository_path": repo,
                "repo_exists": repo_exists,
                "tasks_count": p_total,
                "issues_count": len(p_issues),
                "completed_count": p_completed,
                "failed_count": p_failed,
                "prs_count": len(_unique_created_prs(p_runs)),
                "progress_pct": progress_pct,
                "status": p_status,
                "last_cycle_at": last_cycle,
                "sources": _project_sources_labels(p),
            }
        )

    # Recent activity from real runs + latest sync + issues
    activity = []
    for r in runs[:8]:
        r_st = _run_status(r) or "PENDING"
        st = classify_run_status(r_st)
        pkey = r.get("project_key") or ""
        pname = name_map.get(pkey, pkey)
        ts = _run_timestamp(r)
        if _unique_created_prs([r]):
            activity.append(
                {
                    "kind": "pr",
                    "title": f"PR created for {pname}",
                    "title_vi": f"Đã tạo PR cho {pname}",
                    "detail": r.get("cluster_title") or r.get("run_id"),
                    "timestamp": ts,
                }
            )
        else:
            activity.append(
                {
                    "kind": st,
                    "title": f"{r_st}: {r.get('cluster_title') or r.get('cluster_id')}",
                    "title_vi": f"{r_st}: {r.get('cluster_title') or r.get('cluster_id')}",
                    "detail": f"{pname} · {_run_summary(r)[:80]}",
                    "timestamp": ts,
                }
            )
    for iss in issues[:4]:
        pname = name_map.get(iss.project_key, iss.project_key)
        activity.append(
            {
                "kind": "collect",
                "title": f"Crashlytics: {iss.title} ({iss.events_count} events)",
                "title_vi": f"Crashlytics: {iss.title} ({iss.events_count} lượt)",
                "detail": pname,
                "timestamp": iss.updated_at.isoformat() if iss.updated_at else None,
            }
        )
    activity.sort(key=lambda x: x.get("timestamp") or "", reverse=True)

    # Failed / Blocked tasks (real — chỉ tính các dự án đang bật nếu có cấu hình)
    enabled_project_keys = {p["key"] for p in cfg_projects if p.get("enabled", True)}
    failed_tasks = []
    for r in latest_run_by_cluster.values():
        r_st = _run_status(r)
        if classify_run_status(r_st) == "failed":
            pkey = r.get("project_key") or ""
            if enabled_project_keys and pkey and pkey not in enabled_project_keys:
                continue
            failed_tasks.append(
                {
                    "run_id": r.get("run_id"),
                    "cluster_id": r.get("cluster_id"),
                    "project_key": pkey,
                    "project_name": name_map.get(pkey, pkey),
                    "title": r.get("cluster_title") or r.get("cluster_id"),
                    "status": r_st,
                    "reason": _run_summary(r),
                    "timestamp": _run_timestamp(r),
                }
            )

    active_runs = [r for r in runs if classify_run_status(_run_status(r)) == "running"]
    return {
        "kpis": {
            "total_projects": len(cfg_projects),
            "enabled_projects": sum(1 for p in cfg_projects if p.get("enabled", True)),
            "total_tasks": total_tasks_all,
            "total_issues": len(issues),
            "in_progress": all_status["running"],
            "prs_created": prs_created,
            "completed_tasks": all_status["completed"],
            "failed_tasks": all_status["failed"],
        },
        "task_status": {
            **status_counts,
            "total": total_tasks_filtered,
            "project_key": project_key,
        },
        "processing_flow": _compute_pipeline_steps_state(runs[0] if runs else None, len(clusters) > 0),
        "projects_overview": projects_overview,
        "recent_activity": activity[:6],
        "trend_7d": _build_trend_7d(
            [t for t in task_models if t.project_key in configured_keys],
            [r for r in runs if r.get("project_key") in configured_keys],
            project_key=project_key,
            clusters=[c for c in clusters if c.get("project_key") in configured_keys],
        ),
        "failed_tasks": failed_tasks[:8],
        "workers": {
            "running": len(active_runs) + (1 if sync_info.get("running") else 0),
            "active_run_id": active_runs[0].get("run_id") if active_runs else None,
            "scheduler": sync_info,
        },
    }


def _build_project_lifecycle_bundle(project_key: str, db: Session) -> dict:
    from app.config import inspect_git_repository, load_all_projects
    from app.constrained_runner import ConstrainedFourStepRunner
    from app.constrained_runner.agents import load_agent_settings
    from app.context_collector import EventBufferQueue
    from app.db.models import DiscoveryCycleModel, ProjectModel
    from app.db.task_lifecycle import (
        extract_verification_matrix,
        serialize_task,
        sync_tasks_for_project,
    )
    from app.hardening import (
        list_rule_change_history,
        load_environment_rules,
        read_rules_yaml_text,
        sample_recent_runs,
        sync_rule_proposals_to_db,
    )

    cfg_projects = load_all_projects()
    proj_cfg = next((p for p in cfg_projects if p["key"] == project_key), None)
    if not proj_cfg:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy dự án '{project_key}'")

    db_proj = db.query(ProjectModel).filter(ProjectModel.key == project_key).first()
    issues = (
        current_issues(db).options(selectinload(IssueModel.details))
        .filter(IssueModel.project_key == project_key)
        .order_by(IssueModel.events_count.desc())
        .all()
    )
    queued = [c for c in EventBufferQueue().load() if c.project_key == project_key]
    clusters = [c.model_dump(mode="json") for c in queued]
    runs = [r.model_dump(mode="json") for r in ConstrainedFourStepRunner().list_runs() if r.project_key == project_key]
    aliases = EventBufferQueue.history_aliases(queued)
    for run in runs:
        run["cluster_id"] = aliases.get((run["project_key"], run["cluster_id"]), run["cluster_id"])
    agent_cfg = load_agent_settings()

    # Đồng bộ bền vững bảng `tasks` (TASK-1001...)
    task_models = sync_tasks_for_project(db, project_key, clusters, runs, record_discovery=False)
    task_by_cluster = {t.cluster_id: t for t in task_models}

    exec_cfg = proj_cfg.get("execution") or {}
    repo = str(proj_cfg.get("repository_path") or "")
    git_info = inspect_git_repository(repo)
    default_proj_base = str(exec_cfg.get("base_branch") or git_info["default_base_branch"] or "main")
    cluster_titles = {c.get("cluster_id"): c.get("title") for c in clusters if c.get("cluster_id")}
    cluster_platforms: dict[str, list[str]] = {}
    for c_obj in queued:
        plats = sorted(
            {
                str((ev.metadata or {}).get("platform") or "").strip().lower()
                for ev in c_obj.events
                if str((ev.metadata or {}).get("platform") or "").strip()
            }
        )
        cluster_platforms[c_obj.cluster_id] = plats

    runs_by_cluster: dict[str, list[dict]] = {}
    task_id_by_run: dict[str, str] = {}
    for run in runs:
        cid = run.get("cluster_id")
        t_obj = task_by_cluster.get(str(cid or ""))
        if t_obj and not run.get("task_id"):
            run["task_id"] = t_obj.task_id
        if run.get("task_id") and run.get("run_id"):
            task_id_by_run[run["run_id"]] = run["task_id"]
        run["status_group"] = classify_run_status(_run_status(run))
        run["summary"] = _run_summary(run)
        if not run.get("cluster_title"):
            run["cluster_title"] = (t_obj.title if t_obj else None) or cluster_titles.get(cid) or cid
        s1 = next((s for s in (run.get("steps") or []) if (s.get("step_number") or s.get("step")) == 1), None)
        s4 = next((s for s in (run.get("steps") or []) if (s.get("step_number") or s.get("step")) == 4), None)
        run["base_branch"] = str(((s1 or {}).get("details") or {}).get("base_branch") or default_proj_base)
        if s4:
            run["step4"] = s4
        run["verification"] = extract_verification_matrix(run)
        if cid:
            runs_by_cluster.setdefault(cid, []).append(run)

    recent_tasks: list[dict] = []
    completed = 0
    for t_obj in task_models:
        c_runs = runs_by_cluster.get(t_obj.cluster_id, [])
        latest_r = c_runs[0] if c_runs else None
        serialized = serialize_task(t_obj, latest_run=latest_r, runs_count=len(c_runs))
        plats = cluster_platforms.get(t_obj.cluster_id, [])
        serialized["platforms"] = plats
        serialized["platform"] = plats[0] if len(plats) == 1 else ("multi" if len(plats) > 1 else "general")
        if serialized["status"] == "completed":
            completed += 1
        recent_tasks.append(serialized)

    # Sắp xếp Task Queue theo mức ưu tiên (High -> Medium -> Low) và điểm tác động
    prio_rank = {"high": 0, "medium": 1, "low": 2}
    status_rank = {"running": 0, "failed": 1, "pending": 2, "preview": 3, "completed": 4, "skipped": 5, "inactive": 5}
    task_queue = sorted(
        recent_tasks,
        key=lambda item: (
            status_rank.get(item["status"], 3),
            prio_rank.get(item["priority"], 1),
            -(item.get("impact_score") or 0),
        ),
    )

    total_tasks = len(recent_tasks)
    progress_pct = round((completed / total_tasks) * 100) if total_tasks > 0 else 0

    # --- Discovery Status (Giai đoạn 1 + 2) ---
    scan_state_file = Path("data/context_queue/scan_state.json")
    raw_last_scan: str | None = None
    if scan_state_file.is_file():
        try:
            st_map = json.loads(scan_state_file.read_text(encoding="utf-8"))
            if isinstance(st_map, dict):
                raw_last_scan = st_map.get(project_key)
        except Exception:
            logger.debug("Cannot load last scan time", exc_info=True)
            raw_last_scan = None
    last_disc = (
        db.query(DiscoveryCycleModel)
        .filter(DiscoveryCycleModel.project_key == project_key)
        .order_by(DiscoveryCycleModel.id.desc())
        .first()
    )
    last_scan_dt = (
        _parse_iso_dt(raw_last_scan)
        or (last_disc.created_at if last_disc else None)
        or (db_proj.last_synced_at if db_proj else None)
    )
    if last_scan_dt and last_scan_dt.tzinfo is None:
        last_scan_dt = last_scan_dt.replace(tzinfo=UTC)
    interval_min = int(proj_cfg.get("scan_interval_minutes") or 60)
    next_scan_iso: str | None = None
    if bool(proj_cfg.get("enabled", True)):
        if last_scan_dt:
            next_scan_iso = (last_scan_dt + timedelta(minutes=interval_min)).isoformat()
        elif scheduler and scheduler.next_run:
            next_scan_iso = scheduler.next_run.isoformat(timespec="seconds")

    last_orch_candidates = [
        *(
            [last_disc.created_at.replace(tzinfo=UTC) if last_disc.created_at.tzinfo is None else last_disc.created_at]
            if last_disc and last_disc.created_at
            else []
        ),
        *[
            t.last_orchestrated_at.replace(tzinfo=UTC) if t.last_orchestrated_at.tzinfo is None else t.last_orchestrated_at
            for t in task_models
            if t.last_orchestrated_at
        ],
    ]
    last_orch_dt = max(last_orch_candidates) if last_orch_candidates else last_scan_dt
    events_collected_total = sum(int(c.get("event_count") or len(c.get("events") or [])) for c in clusters)
    sources_labels = _project_sources_labels(proj_cfg)

    last_sync = db_proj.last_synced_at if db_proj else None
    if last_sync and last_sync.tzinfo is None:
        last_sync = last_sync.replace(tzinfo=UTC)
    discovery_status = {
        "status": last_disc.status if last_disc else None,
        "last_synced_at": last_sync.isoformat() if last_sync else None,
        "last_scan": last_scan_dt.isoformat() if last_scan_dt else None,
        "next_scan": next_scan_iso,
        "scan_interval_minutes": interval_min,
        "sources": sources_labels,
        "events_collected": events_collected_total or sum(i.events_count for i in issues),
        "clusters_detected": len(clusters),
        "tasks_generated": total_tasks,
        "ready_tasks": sum(1 for t in recent_tasks if t["lifecycle_status"] == "ready"),
        "last_orchestration": last_orch_dt.isoformat() if last_orch_dt else None,
        "auto_run": bool(exec_cfg.get("auto_run", True)),
    }

    # --- Verifications Center (Giai đoạn 4) ---
    prs = _unique_created_prs(runs)
    verif_rows: list[dict] = []
    for r in runs:
        cid = str(r.get("cluster_id") or r.get("run_id") or "")
        vm = r["verification"]
        t_obj = task_by_cluster.get(str(r.get("cluster_id") or ""))
        verif_rows.append(
            {
                "run_id": r.get("run_id"),
                "task_id": r.get("task_id") or (t_obj.task_id if t_obj else cid),
                "task_title": r.get("cluster_title") or (t_obj.title if t_obj else cid),
                "cluster_id": r.get("cluster_id"),
                "stage_4a": vm["stage_4a"],
                "stage_4b": vm["stage_4b"],
                "stage_4c": vm["stage_4c"],
                "result": vm["result"],
                "overall_status": r.get("overall_status"),
                "status_group": r.get("status_group"),
                "dry_run": bool(r.get("dry_run", False)),
                "attempts_count": vm["attempts_count"],
                "self_healed": vm["self_healed"],
                "changed_files": vm["changed_files"],
                "diff_violations": vm["diff_violations"],
                "verifier_agent": vm["verifier_agent"],
                "delivery": vm["delivery"],
                "pr_url": r.get("pr_url"),
                "created_at": r.get("created_at"),
            }
        )

    verifications_center = {
        "kpis": {
            "total": len(verif_rows),
            "passed": sum(1 for v in verif_rows if v["result"] == "PASS"),
            "failed": sum(1 for v in verif_rows if v["result"] == "FAIL"),
            "skipped": sum(1 for v in verif_rows if v["result"] == "SKIP"),
            "running": sum(1 for v in verif_rows if v["result"] == "Running"),
            "self_healed": sum(1 for v in verif_rows if v["self_healed"]),
            "prs": len(prs),
        },
        "recent": verif_rows[:30],
        "queue": [v for v in verif_rows if v["result"] == "Running"],
        "failed": [v for v in verif_rows if v["result"] == "FAIL"][:20],
        "self_healing": [v for v in verif_rows if v["self_healed"]][:20],
        "deliveries": prs,
    }

    # --- Feedback & Hardening (Giai đoạn 5) ---
    sampled = sample_recent_runs(project_key=project_key, limit=30, preloaded_reports=runs[:30])
    persisted_proposals = sync_rule_proposals_to_db(
        db,
        sampled.get("proposals") or [],
        project_key=project_key,
        task_by_cluster={cid: t.task_id for cid, t in task_by_cluster.items()},
        task_by_run=task_id_by_run,
    )
    active_rules = load_environment_rules().entries_at(project_key).model_dump(mode="json", exclude_none=True)
    rule_history = list_rule_change_history(db, project_key=project_key, limit=30)
    review_items: list[dict] = []
    for r in prs:
        if not r.get("verification", {}).get("delivery", {}).get("merged"):
            review_items.append(
                {
                    "kind": "pr_review",
                    "task_id": r.get("task_id") or r.get("cluster_id"),
                    "run_id": r.get("run_id"),
                    "title": r.get("cluster_title") or r.get("cluster_id"),
                    "status": r.get("overall_status"),
                    "pr_url": r.get("pr_url"),
                    "detail": r.get("summary") or "",
                    "timestamp": r.get("created_at"),
                }
            )
    for v in verif_rows:
        if v["result"] == "FAIL":
            va_txt = (v.get("verifier_agent") or {}).get("verdict_text") or ""
            viol = "; ".join(v.get("diff_violations") or [])
            review_items.append(
                {
                    "kind": "verification_failure",
                    "task_id": v["task_id"],
                    "run_id": v["run_id"],
                    "title": v["task_title"],
                    "status": v["overall_status"],
                    "pr_url": None,
                    "detail": (viol or va_txt or "Kiểm định độc lập báo lỗi")[:240],
                    "timestamp": v["created_at"],
                }
            )

    hardening_center = {
        "summary": {
            **sampled.get("summary", {}),
            "pending_proposals": sum(1 for p in persisted_proposals if p["status"] == "pending_review"),
            "approved_proposals": sum(1 for p in persisted_proposals if p["status"] == "approved"),
            "review_needed": len(review_items),
        },
        "review_center": review_items[:20],
        "proposals": persisted_proposals,
        "environment_rules": active_rules,
        "yaml_text": read_rules_yaml_text(),
        "change_history": rule_history,
    }

    # --- Unified Project Activity Timeline (Tab 05. Activity) ---
    activity_items: list[dict] = []
    for dc in (
        db.query(DiscoveryCycleModel)
        .filter(DiscoveryCycleModel.project_key == project_key)
        .order_by(DiscoveryCycleModel.id.desc())
        .limit(10)
        .all()
    ):
        activity_items.append(
            {
                "type": "discovery",
                "tone": "info",
                "title": f"Discovery & Task Planning · {dc.clusters_detected} cụm ({dc.events_collected} sự kiện)",
                "detail": f"Tạo mới {dc.tasks_created} task · Cập nhật {dc.tasks_updated} task",
                "timestamp": dc.created_at.isoformat() if dc.created_at else None,
            }
        )
    for r in runs[:25]:
        t_id = r.get("task_id") or r.get("cluster_id")
        vm = r["verification"]
        tone = "ok" if r["status_group"] == "completed" else ("danger" if r["status_group"] == "failed" else "info")
        activity_items.append(
            {
                "type": "run",
                "tone": tone,
                "task_id": t_id,
                "run_id": r.get("run_id"),
                "title": f"{t_id} · {r.get('cluster_title') or r.get('cluster_id')}",
                "detail": f"{r.get('overall_status')} · 4A:{vm['stage_4a']} 4B:{vm['stage_4b']} 4C:{vm['stage_4c']}"
                + (f" · Self-healed ({vm['attempts_count']} attempts)" if vm["self_healed"] else ""),
                "pr_url": r.get("pr_url"),
                "timestamp": r.get("created_at"),
            }
        )
    for ch in rule_history[:15]:
        activity_items.append(
            {
                "type": "hardening",
                "tone": "warn" if ch["action"] == "rollback" else "ok",
                "task_id": ch.get("source_task_id"),
                "run_id": ch.get("source_run_id"),
                "title": f"Hardening ({ch['action']}) · {ch['summary']}",
                "detail": f"Rule: {ch.get('rule_id') or 'YAML'}",
                "timestamp": ch.get("created_at"),
            }
        )
    activity_items.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)

    logs = []
    for r in runs[:8]:
        for s in r.get("steps") or []:
            logs.append(
                {
                    "run_id": r.get("run_id"),
                    "task_id": r.get("task_id"),
                    "step_number": s.get("step") or s.get("step_number") or 0,
                    "name": s.get("name"),
                    "status": s.get("status"),
                    "detail": s.get("summary") or s.get("detail") or "",
                    "timestamp": s.get("finished_at") or s.get("started_at") or _run_timestamp(r),
                }
            )
    file_src = next((s for s in (proj_cfg.get("sources") or []) if s.get("type") == "file"), None)
    primary_agent_id = agent_cfg.routing.get("bug_fix") or agent_cfg.default_agent
    primary_agent_label = (
        agent_cfg.profiles[primary_agent_id].label
        if primary_agent_id in agent_cfg.profiles
        else primary_agent_id
    )
    rv_cfg = exec_cfg.get("runtime_verifier") if isinstance(exec_cfg.get("runtime_verifier"), dict) else {}

    from app.config import resolve_crashlytics_backend

    return {
        "project": {
            "key": project_key,
            "name": proj_cfg.get("name") or project_key,
            "platform": proj_cfg.get("platform") or "flutter",
            "firebase_project_id": proj_cfg.get("firebase_project_id") or "",
            "crashlytics_backend": proj_cfg.get("crashlytics_backend") or "",
            "effective_crashlytics_backend": resolve_crashlytics_backend(proj_cfg),
            "console_url": proj_cfg.get("console_url") or "",
            "console_url_ios": proj_cfg.get("console_url_ios") or "",
            "console_url_android": proj_cfg.get("console_url_android") or "",
            "repository_path": repo,
            "repo_exists": git_info["repo_exists"],
            "is_git": git_info["is_git"],
            "current_branch": git_info["current_branch"],
            "git_branches": git_info["branches"],
            "default_base_branch": git_info["default_base_branch"],
            "enabled": bool(proj_cfg.get("enabled", True)),
            "scan_interval_minutes": interval_min,
            "auto_run": bool(exec_cfg.get("auto_run", True)),
            "dry_run": bool(exec_cfg.get("dry_run", True)),
            "auto_create_pr": bool(exec_cfg.get("auto_create_pr", False)),
            "auto_merge": bool(exec_cfg.get("auto_merge", False)),
            "max_clusters_per_cycle": int(exec_cfg.get("max_clusters_per_cycle") or 3),
            "max_retries": int(exec_cfg.get("max_retries") if exec_cfg.get("max_retries") is not None else 1),
            "protected_branches": list(exec_cfg.get("protected_branches", ["main", "master", "production"])),
            "runtime_verifier": {
                "enabled": bool(rv_cfg.get("enabled", False)),
                "mode": str(rv_cfg.get("mode") or ("flutter_mobile" if proj_cfg.get("platform") == "flutter" else "web_cdp")),
                "url": rv_cfg.get("url") or "",
                "device_id": rv_cfg.get("device_id") or "",
                "test_target": rv_cfg.get("test_target") or "integration_test",
            },
            "base_branch": default_proj_base,
            "input_file_path": str(file_src.get("path") or "") if file_src else "",
            "sources": sources_labels,
            "agent_label": primary_agent_label,
        },
        "kpis": {
            "tasks": total_tasks,
            "issues": len(issues),
            "progress_pct": progress_pct,
            "prs": len(prs),
            "completed": completed,
        },
        "discovery_status": discovery_status,
        "task_queue": task_queue,
        "execution_pipeline": _compute_pipeline_steps_state(runs[0] if runs else None, len(clusters) > 0),
        "progress_7d": _build_trend_7d(task_models, runs, project_key=project_key, clusters=clusters),
        "recent_tasks": recent_tasks,
        "verifications": verifications_center,
        "hardening": hardening_center,
        "activity": activity_items[:50],
        "issues": [
            {
                "issue_id": i.issue_id,
                "platform": (i.platform or "unknown").lower(),
                "title": i.title,
                "subtitle": i.subtitle,
                "issue_type": i.issue_type,
                "events_count": i.events_count,
                "users_count": i.users_count,
                "has_details": len(i.details) > 0,
                "updated_at": i.updated_at.isoformat() if i.updated_at else None,
            }
            for i in issues
        ],
        "prs": prs,
        "cycles": runs,
        "logs": logs[:50],
    }


@app.get("/api/projects/{project_key}/overview")
def get_project_detail_overview_api(project_key: str, db: Session = _DB_SESSION):
    return _build_project_lifecycle_bundle(project_key, db)


@app.post("/api/projects/{project_key}/discover")
async def run_project_discovery_api(project_key: str, db: Session = _DB_SESSION):
    """Scan the selected project with the same freshness rules as scheduled discovery."""
    from app.config import load_all_projects
    from app.db.models import TaskModel
    from app.orchestrator import run_autopilot_cycle

    proj = next((p for p in load_all_projects() if p["key"] == project_key), None)
    if not proj:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy dự án '{project_key}'")
    if not proj.get("enabled", True):
        raise HTTPException(status_code=409, detail="Dự án đang tắt.")

    result = await run_autopilot_cycle(project_key=project_key, discovery_only=True, db_session=db)
    collection = result.collection
    task_count = db.query(TaskModel).filter_by(project_key=project_key).count()
    return {
        "discovered": True,
        "project_key": project_key,
        "events_collected": collection.total_events,
        "clusters_detected": len(collection.clusters),
        "tasks_count": task_count,
        "sync_failed": bool((result.sync_results or {}).get("errors")),
    }


@app.get("/api/projects/{project_key}/tasks")
def list_project_tasks_api(project_key: str, db: Session = _DB_SESSION):
    bundle = _build_project_lifecycle_bundle(project_key, db)
    return {"project_key": project_key, "tasks": bundle["task_queue"]}


@app.get("/api/tasks/{task_ref}")
def get_task_detail_api(
    task_ref: str,
    project_key: str | None = Query(default=None),
    db: Session = _DB_SESSION,
):
    from app.constrained_runner import ConstrainedFourStepRunner
    from app.context_collector import EventBufferQueue
    from app.db.models import TaskModel
    from app.db.task_lifecycle import (
        extract_verification_matrix,
        read_run_diff_text,
        serialize_task,
    )

    q = db.query(TaskModel).filter((TaskModel.task_id == task_ref) | (TaskModel.cluster_id == task_ref))
    if project_key:
        q = q.filter(TaskModel.project_key == project_key)
    task = q.first()
    if not task:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy Task '{task_ref}'")

    cluster_obj = EventBufferQueue().get_cluster(task.cluster_id)
    all_runs = [
        r.model_dump(mode="json")
        for r in ConstrainedFourStepRunner().list_runs()
        if r.project_key == task.project_key and (r.cluster_id == task.cluster_id or r.task_id == task.task_id)
    ]
    for r in all_runs:
        r["task_id"] = task.task_id
        r["status_group"] = classify_run_status(_run_status(r))
        r["summary"] = _run_summary(r)
        r["verification"] = extract_verification_matrix(r)

    latest_r = all_runs[0] if all_runs else None
    diff_info = read_run_diff_text(latest_r["run_id"]) if latest_r else {"found": False, "patch_text": "", "patch_files": []}
    brief_md = ""
    if latest_r:
        brief_file = Path("data/runs") / latest_r["run_id"] / "brief.md"
        if brief_file.is_file():
            brief_md = brief_file.read_text(encoding="utf-8", errors="replace")[:60_000]

    return {
        "task": serialize_task(task, latest_run=latest_r, runs_count=len(all_runs)),
        "cluster": cluster_obj.model_dump(mode="json") if cluster_obj else None,
        "runs": all_runs,
        "brief_markdown": brief_md,
        "diff": diff_info,
    }


@app.patch("/api/tasks/{task_ref}")
def update_task_api(task_ref: str, payload: dict = _OPTIONAL_BODY, db: Session = _DB_SESSION):
    from app.db.models import TaskModel
    from app.db.task_lifecycle import WORKFLOW_STATUSES, serialize_task

    task = db.query(TaskModel).filter((TaskModel.task_id == task_ref) | (TaskModel.cluster_id == task_ref)).first()
    if not task:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy Task '{task_ref}'")
    if "priority" in payload and payload["priority"] in ("high", "medium", "low"):
        task.priority = payload["priority"]
        task.priority_manual = True
    if "workflow_status" in payload:
        wf = str(payload["workflow_status"] or "").strip().upper()
        if wf not in WORKFLOW_STATUSES:
            raise HTTPException(status_code=400, detail=f"Trạng thái không hợp lệ: {wf}")
        wf_to_internal = {
            "TODO": "ready",
            "IN_PROGRESS": "running",
            "IN_REVIEW": "verifying",
            "DONE": "completed",
            "CANCELLED": "skipped",
            "BLOCKED": "failed",
            "ON_HOLD": "on_hold",
            "REOPENED": "reopened",
        }
        task.status = wf_to_internal[wf]
        task.raw_status = wf
        task.manual_workflow_at = datetime.now(UTC)
    elif "status" in payload and payload["status"] in ("ready", "skipped"):
        task.status = payload["status"]
        task.raw_status = payload["status"].upper()
        task.manual_workflow_at = datetime.now(UTC)
    db.commit()
    db.refresh(task)
    return {"saved": True, "task": serialize_task(task)}


@app.post("/api/tasks/{task_ref}/retry-step")
async def retry_task_from_step_api(
    task_ref: str,
    payload: dict = _OPTIONAL_BODY,
    project_key: str | None = Query(default=None),
    db: Session = _DB_SESSION,
):
    """Tiếp tục chạy lại từ đúng bước bị lỗi (3 hoặc 4) trên worktree hiện có thay vì chạy lại từ đầu."""
    import threading

    from app.config import load_all_projects
    from app.constrained_runner import ConstrainedFourStepRunner, ConstraintConfig
    from app.context_collector import EventBufferQueue
    from app.db.models import TaskModel
    from app.db.task_lifecycle import extract_failure_info

    q = db.query(TaskModel).filter((TaskModel.task_id == task_ref) | (TaskModel.cluster_id == task_ref))
    if project_key:
        q = q.filter(TaskModel.project_key == project_key)
    task = q.first()
    if not task:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy Task '{task_ref}'")

    if task_dispatch_blocked(task):
        raise HTTPException(409, "Hãy mở lại tác vụ trước khi chạy.")
    pkey = task.project_key
    proj = next((p for p in load_all_projects() if p["key"] == pkey), None)
    if not proj:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy dự án '{pkey}'.")
    if not proj.get("enabled", False):
        raise HTTPException(409, "Dự án đang tắt.")
    repo_path = str(proj.get("repository_path") or "").strip()
    if not repo_path or not Path(repo_path).expanduser().is_dir():
        raise HTTPException(
            status_code=400,
            detail="Dự án chưa gắn đường dẫn Source Code Local. Hãy vào 04. Settings để cấu hình trước khi chạy.",
        )

    runner = ConstrainedFourStepRunner()
    req_run_id = str(payload.get("run_id") or task.latest_run_id or "").strip()
    if req_run_id and (Path(req_run_id).name != req_run_id or req_run_id in {".", ".."}):
        raise HTTPException(400, "Mã lượt chạy không hợp lệ.")
    run_dir = runner.runs_dir / req_run_id if req_run_id else None
    latest_run_dict = None
    if run_dir is not None:
        from app.constrained_runner.models import PipelineRunReport

        try:
            previous = PipelineRunReport.model_validate_json((run_dir / "report.json").read_bytes())
        except (OSError, ValueError) as exc:
            raise HTTPException(409, "Thiếu báo cáo hợp lệ. Hãy quét lại tác vụ.") from exc
        if (previous.run_id != req_run_id or previous.project_key != pkey
                or previous.cluster_id != task.cluster_id or previous.task_id not in (None, task.task_id)):
            raise HTTPException(409, "Lượt chạy không thuộc tác vụ này.")
        latest_run_dict = previous.model_dump(mode="json")
    failure = extract_failure_info(latest_run_dict)
    try:
        from_step = int(payload.get("from_step") or (failure["resume_step"] if failure else 1))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "Bước chạy không hợp lệ.") from exc
    if from_step not in {1, 2, 3, 4}:
        raise HTTPException(400, "Bước chạy không hợp lệ.")
    queue = EventBufferQueue()
    can_resume = bool(run_dir and from_step >= 3 and (run_dir / "brief.md").is_file()
                      and latest_run_dict.get("branch_name"))
    cluster = queue.retry_cluster(pkey, task.cluster_id, run_dir if can_resume else None)
    if cluster is None:
        raise HTTPException(409, "Không đủ ngữ cảnh để chạy lại. Hãy quét lại tác vụ.")

    if not can_resume:
        res = _queue_cycle(pkey, cluster.cluster_id)
        if res["queued"]:
            task.status = "reopened"
            task.raw_status = "REOPENED"
            db.commit()
        return {**res, "resumed": False, "from_step": 1, "run_id": req_run_id}

    constraint = ConstraintConfig.from_project_config(proj, repository_path=repo_path)

    if previous.repository_path != repo_path or previous.dry_run != constraint.dry_run:
        raise HTTPException(409, "Đường dẫn dự án hoặc chế độ chạy đã đổi. Hãy chạy lại từ Bước 1.")
    if (scheduler and scheduler.running) or not _active_retry_lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail="Đang có tác vụ khác chạy, chỉ chạy duy nhất 1 tác vụ tại một thời điểm.",
        )

    def _bg_resume():
        try:
            runner.resume_from_step(
                run_id=req_run_id,
                cluster=cluster,
                config=constraint,
                from_step=from_step,
                task_id=tid,
            )
        except Exception:
            logger.exception("Resume failed for %s at step %s", tid, from_step)
        finally:
            _active_retry_lock.release()

    try:
        task.status = "verifying" if from_step == 4 else "running"
        task.raw_status = "IN_REVIEW" if from_step == 4 else "IN_PROGRESS"
        task.manual_workflow_at = None
        db.commit()

        tid = task.task_id
        threading.Thread(target=_bg_resume, daemon=True, name=f"resume-{tid}").start()
    except Exception:
        _active_retry_lock.release()
        raise
    return {
        "queued": True,
        "resumed": True,
        "from_step": from_step,
        "run_id": req_run_id,
        "project_key": pkey,
        "task_id": tid,
    }


@app.post("/api/projects/{project_key}/tasks/run-filtered")
async def execute_filtered_tasks_api(
    project_key: str,
    payload: dict = _REQUIRED_BODY,
    db: Session = _DB_SESSION,
):
    from app.context_collector import EventBufferQueue
    from app.db.models import TaskModel

    raw_ids = payload.get("cluster_ids") or []
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=400, detail="Danh sách tác vụ cần chạy đang trống.")
    requested = list(dict.fromkeys(str(cid).strip() for cid in raw_ids if str(cid).strip()))
    if not requested:
        raise HTTPException(status_code=400, detail="Danh sách tác vụ cần chạy đang trống.")

    queued_clusters = {
        c.cluster_id for c in EventBufferQueue().load() if c.project_key == project_key
    }
    valid_ids = [cid for cid in requested if cid in queued_clusters]
    if not valid_ids:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy tác vụ hợp lệ nào trong hàng đợi của dự án này.",
        )

    tasks = (
        db.query(TaskModel)
        .filter(TaskModel.project_key == project_key, TaskModel.cluster_id.in_(valid_ids))
        .all()
    )
    blocked = {task.cluster_id for task in tasks if task_dispatch_blocked(task)}
    valid_ids = [cid for cid in valid_ids if cid not in blocked]
    if not valid_ids:
        raise HTTPException(409, "Hãy mở lại tác vụ trước khi chạy.")

    res = _queue_cycle(project_key, ",".join(valid_ids))
    return {**res, "cluster_ids": valid_ids, "count": len(valid_ids)}


@app.post("/api/tasks/{task_ref}/run")
async def execute_task_api(
    task_ref: str,
    project_key: str | None = Query(default=None),
    db: Session = _DB_SESSION,
):
    from app.context_collector import EventBufferQueue
    from app.db.models import TaskModel

    q = db.query(TaskModel).filter((TaskModel.task_id == task_ref) | (TaskModel.cluster_id == task_ref))
    if project_key:
        q = q.filter(TaskModel.project_key == project_key)
    task = q.first()
    cid = task.cluster_id if task else task_ref
    pkey = task.project_key if task else project_key
    cluster = EventBufferQueue().get_cluster(cid)
    if cluster is None:
        raise HTTPException(status_code=404, detail="Tác vụ không còn trong hàng đợi ngữ cảnh.")
    if pkey and pkey != cluster.project_key:
        raise HTTPException(404, "Tác vụ không thuộc dự án này.")
    if task_dispatch_blocked(task):
        raise HTTPException(409, "Hãy mở lại tác vụ trước khi chạy.")
    return _queue_cycle(pkey or cluster.project_key, cluster.cluster_id)


@app.get("/api/projects/{project_key}/verifications")
def get_project_verifications_api(project_key: str, db: Session = _DB_SESSION):
    bundle = _build_project_lifecycle_bundle(project_key, db)
    return bundle["verifications"]


@app.get("/api/projects/{project_key}/hardening")
def get_project_hardening_api(project_key: str, db: Session = _DB_SESSION):
    bundle = _build_project_lifecycle_bundle(project_key, db)
    return bundle["hardening"]


@app.get("/api/projects/{project_key}/activity")
def get_project_activity_api(project_key: str, db: Session = _DB_SESSION):
    bundle = _build_project_lifecycle_bundle(project_key, db)
    return {"project_key": project_key, "activity": bundle["activity"]}


@app.post("/api/runs/{cluster_id}/retry")
async def retry_cluster_run_api(cluster_id: str, db: Session = _DB_SESSION):
    from app.context_collector import EventBufferQueue

    cluster = EventBufferQueue().get_cluster(cluster_id)
    if cluster is None:
        raise HTTPException(404, "Tác vụ không còn trong hàng đợi.")
    from app.db.models import TaskModel

    task = db.query(TaskModel).filter_by(project_key=cluster.project_key, cluster_id=cluster.cluster_id).first()
    if task_dispatch_blocked(task):
        raise HTTPException(409, "Hãy mở lại tác vụ trước khi chạy.")
    return _queue_cycle(cluster.project_key, cluster.cluster_id)


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return HTMLResponse(content=DASHBOARD_FILE.read_text(encoding="utf-8"))
