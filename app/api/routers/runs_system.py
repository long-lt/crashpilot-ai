"""Context queue, run artifact inspection, SSE live logs, and local system helpers."""
from __future__ import annotations

import asyncio
import json
import platform as py_platform
import re
import subprocess
import time
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.api.schemas import PickPathRequest, as_dict

router = APIRouter()
_PATH_PICKER_BODY = Body(default_factory=dict)


def _resolve_run_dir(run_id: str, runs_dir: Path | None = None) -> Path:
    clean_id = str(run_id or "").strip()
    if not clean_id or not re.fullmatch(r"[\w.-]+", clean_id) or clean_id in {".", ".."}:
        raise HTTPException(status_code=400, detail="run_id không hợp lệ.")
    runs_root = (runs_dir or Path("data/runs")).resolve()
    art_dir = (runs_root / clean_id).resolve()
    if not art_dir.is_relative_to(runs_root):
        raise HTTPException(status_code=400, detail="run_id vượt ngoài thư mục data/runs.")
    if not art_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Không tìm thấy Run '{clean_id}'")
    return art_dir


def _read_report_status(art_dir: Path) -> str:
    report_file = art_dir / "report.json"
    if not report_file.is_file():
        return ""
    try:
        data = json.loads(report_file.read_text(encoding="utf-8"))
        return str(data.get("overall_status") or "").upper()
    except (OSError, ValueError):
        return ""


@router.get("/api/context/clusters")
def get_context_clusters():
    from app.context_collector import EventBufferQueue

    return [c.model_dump(mode="json") for c in EventBufferQueue().load()]


@router.post("/api/context/collect")
def run_context_collection():
    from app.config import load_projects
    from app.orchestrator import build_collector_from_projects

    manager, _ = build_collector_from_projects(load_projects())
    return manager.collect_all().model_dump(mode="json")


@router.get("/api/runs")
def list_constrained_runs():
    from app.constrained_runner import ConstrainedFourStepRunner

    return [r.model_dump(mode="json") for r in ConstrainedFourStepRunner().list_runs()]


@router.get("/api/runs/{run_id}/diff")
def get_run_diff_and_brief_api(run_id: str):
    from app.db.task_lifecycle import read_run_diff_text

    try:
        diff_info = read_run_diff_text(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    art_dir = _resolve_run_dir(run_id)
    brief_path = art_dir / "brief.md"
    brief_md = brief_path.read_text(encoding="utf-8", errors="replace")[:60_000] if brief_path.is_file() else ""
    return {**diff_info, "brief_markdown": brief_md}


@router.get("/api/runs/{run_id}/live-log")
def get_run_live_log_api(run_id: str, tail_chars: int = Query(default=40000, ge=1000, le=200000)):
    art_dir = _resolve_run_dir(run_id)
    log_file = art_dir / "live.log"
    if not log_file.is_file():
        return {"run_id": run_id, "exists": False, "log_text": "", "bytes": 0}
    raw = log_file.read_text(encoding="utf-8", errors="replace")
    return {
        "run_id": run_id,
        "exists": True,
        "log_text": raw[-tail_chars:],
        "bytes": log_file.stat().st_size,
    }


@router.get("/api/runs/{run_id}/live-log/stream")
async def stream_run_live_log_api(
    run_id: str,
    request: Request,
    tail_bytes: int = Query(default=40000, ge=1024, le=200000),
):
    """Stream live.log updates over Server-Sent Events and close promptly on finalized runs."""
    art_dir = _resolve_run_dir(run_id)
    log_file = art_dir / "live.log"

    def _sse(event: str, payload: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    async def event_gen():
        offset = 0
        if log_file.is_file():
            size = log_file.stat().st_size
            offset = max(0, size - tail_bytes)
            with log_file.open("rb") as fh:
                fh.seek(offset)
                data = fh.read()
            offset += len(data)
            if data:
                yield _sse(
                    "log",
                    {"chunk": data.decode("utf-8", errors="replace"), "offset": offset, "reset": True},
                )

        status = _read_report_status(art_dir)
        if status and status not in {"RUNNING", "IN_PROGRESS"}:
            yield _sse("done", {"status": status, "offset": offset})
            return

        deadline = time.monotonic() + 300.0
        while time.monotonic() < deadline:
            if await request.is_disconnected():
                return
            await asyncio.sleep(0.5)
            if log_file.is_file():
                size = log_file.stat().st_size
                if size < offset:
                    offset = 0
                if size > offset:
                    with log_file.open("rb") as fh:
                        fh.seek(offset)
                        data = fh.read()
                    offset += len(data)
                    if data:
                        yield _sse(
                            "log",
                            {"chunk": data.decode("utf-8", errors="replace"), "offset": offset, "reset": False},
                        )
            status = _read_report_status(art_dir)
            if status and status not in {"RUNNING", "IN_PROGRESS"}:
                yield _sse("done", {"status": status, "offset": offset})
                return
        yield _sse("done", {"status": _read_report_status(art_dir) or "TIMEOUT", "offset": offset})

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/api/runs/{run_id}/status/stream")
async def stream_run_status_api(run_id: str, request: Request):
    """Stream report.json status transitions over SSE and close when the run finishes."""
    art_dir = _resolve_run_dir(run_id)
    report_file = art_dir / "report.json"

    def _sse(event: str, payload: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def _read_snapshot() -> tuple[int, dict | None]:
        if not report_file.is_file():
            return 0, None
        try:
            st = report_file.stat()
            raw = json.loads(report_file.read_text(encoding="utf-8"))
            snap = {
                "run_id": run_id,
                "overall_status": str(raw.get("overall_status") or "").upper(),
                "current_step": raw.get("current_step"),
                "current_step_name": raw.get("current_step_name"),
                "steps": [
                    {
                        "step_number": s.get("step_number"),
                        "name": s.get("name"),
                        "status": s.get("status"),
                        "summary": s.get("summary"),
                    }
                    for s in (raw.get("steps") or [])
                ],
            }
            return st.st_mtime_ns, snap
        except (OSError, ValueError):
            return 0, None

    async def event_gen():
        last_mtime, snap = _read_snapshot()
        if snap is not None:
            yield _sse("status", snap)
            if snap["overall_status"] and snap["overall_status"] not in {"RUNNING", "IN_PROGRESS"}:
                yield _sse("done", {"status": snap["overall_status"]})
                return

        deadline = time.monotonic() + 300.0
        while time.monotonic() < deadline:
            if await request.is_disconnected():
                return
            await asyncio.sleep(0.5)
            mtime, snap = _read_snapshot()
            if snap is None:
                continue
            if mtime != last_mtime:
                last_mtime = mtime
                yield _sse("status", snap)
            if snap["overall_status"] and snap["overall_status"] not in {"RUNNING", "IN_PROGRESS"}:
                yield _sse("done", {"status": snap["overall_status"]})
                return
        yield _sse("done", {"status": _read_report_status(art_dir) or "TIMEOUT"})

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/api/system/git-branches")
def inspect_git_branches_api(repository_path: str = Query(default="")):
    """Kiểm tra nhánh Git đang đứng (current_branch) và danh sách các nhánh trong repository local."""
    from app.config import inspect_git_repository

    info = inspect_git_repository(repository_path)
    return {"repository_path": repository_path, **info}


@router.post("/api/system/pick-path")
def pick_local_path_api(payload: PickPathRequest = _PATH_PICKER_BODY):
    """Mở hộp thoại Finder/OS gốc để chọn thư mục Source Code hoặc File đầu vào."""
    mode = str(as_dict(payload).get("mode") or "folder").lower()
    if py_platform.system() != "Darwin":
        raise HTTPException(
            status_code=501,
            detail="Native folder picker hiện hỗ trợ trên macOS. Vui lòng nhập đường dẫn trực tiếp.",
        )

    if mode == "file":
        script = 'POSIX path of (choose file with prompt "Chọn file dữ liệu đầu vào")'
    else:
        script = 'POSIX path of (choose folder with prompt "Chọn thư mục Source Code Local")'

    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"cancelled": True, "path": None}

    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if "-128" in err or "User canceled" in err:
            return {"cancelled": True, "path": None}
        raise HTTPException(status_code=500, detail=f"Không mở được hộp thoại chọn đường dẫn: {err}")

    selected = (proc.stdout or "").strip().rstrip("/")
    return {"cancelled": False, "path": selected}
