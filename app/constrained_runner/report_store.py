"""Atomic report persistence and mtime-keyed cache for pipeline run reports."""
from __future__ import annotations

import fcntl
import json
import logging
import threading
from collections.abc import Callable
from pathlib import Path

from app.constrained_runner.models import PipelineRunReport, StepStatus

logger = logging.getLogger(__name__)

_REPORT_CACHE_LOCK = threading.Lock()
_REPORT_FILE_CACHE: dict[Path, tuple[int, int, PipelineRunReport]] = {}
_REPORT_CACHE_MAX_ENTRIES = 2000


def save_run_report(
    runs_dir: Path,
    report: PipelineRunReport,
    on_report: Callable[[PipelineRunReport], None] | None = None,
) -> PipelineRunReport:
    """Persist report.json atomically and invalidate its mtime cache entry."""
    artifacts_dir = runs_dir / report.run_id
    report_path = artifacts_dir / "report.json"
    tmp_path = artifacts_dir / "report.json.tmp"
    tmp_path.write_text(
        json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp_path.replace(report_path)
    with _REPORT_CACHE_LOCK:
        _REPORT_FILE_CACHE.pop(report_path.resolve(), None)
    if on_report:
        on_report(report)
    return report


def list_run_reports(
    runs_dir: Path,
    on_report: Callable[[PipelineRunReport], None] | None = None,
) -> list[PipelineRunReport]:
    """Load all run reports newest-first with mtime/size caching for finalized runs."""
    if not runs_dir.exists():
        return []
    reports: list[PipelineRunReport] = []
    for report_file in sorted(runs_dir.glob("*/report.json"), reverse=True):
        try:
            st = report_file.stat()
            cache_key = report_file.resolve()
            with _REPORT_CACHE_LOCK:
                cached = _REPORT_FILE_CACHE.get(cache_key)
            if (
                cached is not None
                and cached[0] == st.st_mtime_ns
                and cached[1] == st.st_size
                and cached[2].overall_status not in {"RUNNING", "IN_PROGRESS"}
            ):
                reports.append(cached[2].model_copy(deep=True))
                continue

            raw = json.loads(report_file.read_text(encoding="utf-8"))
            report = PipelineRunReport.model_validate(raw)
            if report.overall_status in {"RUNNING", "IN_PROGRESS"}:
                with (report_file.parent / "run.lock").open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        report = PipelineRunReport.model_validate_json(report_file.read_bytes())
                        if report.overall_status in {"RUNNING", "IN_PROGRESS"}:
                            report.overall_status = "INTERRUPTED"
                            report.current_step = report.current_step_name = None
                            for step in report.steps:
                                if step.status == StepStatus.RUNNING:
                                    step.status = StepStatus.FAILED
                                    step.summary = "Tiến trình đã dừng trước khi hoàn tất bước này."
                            # Observing an interrupted run must preserve its local edits and branch.
                            save_run_report(runs_dir, report, on_report=on_report)
                            st = report_file.stat()
            # Older releases counted a skipped Live executor as a completed task.
            if not report.dry_run and report.overall_status == "VERIFIED_NO_CHANGES":
                execution = next((step for step in report.steps if step.step_number == 3), None)
                attempts = execution.details.get("attempts") if execution else None
                if attempts and (attempts[-1].get("executor") or {}).get("skipped"):
                    report.overall_status = "BLOCKED"
                    execution.status = StepStatus.BLOCKED
                    execution.summary = "Lượt Live trước đây đã bỏ qua executor."
            if report.overall_status not in {"RUNNING", "IN_PROGRESS"}:
                with _REPORT_CACHE_LOCK:
                    if len(_REPORT_FILE_CACHE) >= _REPORT_CACHE_MAX_ENTRIES:
                        for old_key in list(_REPORT_FILE_CACHE)[: _REPORT_CACHE_MAX_ENTRIES // 2]:
                            _REPORT_FILE_CACHE.pop(old_key, None)
                    _REPORT_FILE_CACHE[cache_key] = (
                        st.st_mtime_ns,
                        st.st_size,
                        report.model_copy(deep=True),
                    )
            reports.append(report)
        except Exception:
            logger.debug("Skipping unreadable run report", exc_info=True)
            continue
    return sorted(reports, key=lambda report: report.created_at, reverse=True)
