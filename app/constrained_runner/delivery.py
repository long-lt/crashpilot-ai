"""PR delivery resume, merge status refresh, and checklist completion helpers."""
from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from app.constrained_runner.models import PipelineRunReport, StepStatus
from app.constrained_runner.verifier import (
    PrGateOutcome,
    commit_push_and_create_pr,
    observed_pr_state,
)
from app.context_collector.base import EventCluster
from app.context_collector.sources.inbox_source import mark_checklist_done


def finish_checklist_report(
    cluster: EventCluster,
    report: PipelineRunReport,
    *,
    save_fn: Callable[[PipelineRunReport], PipelineRunReport],
    mark_checklist_fn: Callable = mark_checklist_done,
) -> PipelineRunReport:
    """Mark source checklist items complete after verified delivery."""
    step = report.steps[-1]
    try:
        for event in cluster.events:
            if event.checklist_item is not None:
                mark_checklist_fn(event.checklist_item, event.body)
    except (OSError, ValueError) as exc:
        report.overall_status = "CHECKLIST_UPDATE_FAILED"
        step.status = StepStatus.FAILED
        step.summary = f"Đã xử lý task nhưng chưa cập nhật được checklist: {exc}"
    else:
        report.overall_status = step.details["processing_status"]
        step.status = StepStatus.PASSED
        step.summary = f"{report.overall_status} — đã đánh dấu hoàn thành trong checklist."
    return save_fn(report)


def resume_delivery_report(
    cluster: EventCluster,
    report: PipelineRunReport,
    auto_merge: bool,
    *,
    save_fn: Callable[[PipelineRunReport], PipelineRunReport],
    commit_push_fn: Callable = commit_push_and_create_pr,
    mark_checklist_fn: Callable = mark_checklist_done,
) -> PipelineRunReport:
    """Resume PR creation/merge after a transient publish timeout."""
    step = report.steps[-1]
    delivery = dict(step.details["delivery"])
    # Resuming must never expand the merge permission granted during verification.
    delivery["auto_merge"] = auto_merge and delivery["auto_merge"]
    checkout = Path(report.steps[0].details["repo_root"])
    outcome = commit_push_fn(
        checkout,
        report.branch_name,
        pr_body_path=Path(step.details["pr_body_path"]),
        auto_create_pr=True,
        previous=PrGateOutcome(**step.details["pr"]),
        **delivery,
    )
    step.details["pr"] = outcome.model_dump()
    report.pr_url = outcome.pr_url
    if outcome.error:
        report.overall_status = "PR_MERGE_FAILED" if outcome.pr_created else "PR_CREATE_FAILED"
        step.summary = outcome.error
    else:
        status = (
            "AUTO_MERGED" if outcome.merged
            else "AUTO_MERGE_REQUESTED" if outcome.auto_merge_requested
            else "PR_CREATED" if outcome.pr_created
            else "PUSHED_BRANCH"
        )
        report.overall_status = status
        step.details["final_status"] = status
        step.status = StepStatus.PASSED
        step.summary = status
        subprocess.run(
            ["git", "worktree", "remove", str(checkout)],
            check=False,
            cwd=report.repository_path,
            capture_output=True,
        )
        if any(event.checklist_item for event in cluster.events):
            step.details["processing_status"] = status
            report.overall_status = "CHECKLIST_UPDATE_PENDING"
            save_fn(report)
            return finish_checklist_report(
                cluster,
                report,
                save_fn=save_fn,
                mark_checklist_fn=mark_checklist_fn,
            )
    return save_fn(report)


def refresh_requested_merge_report(
    report: PipelineRunReport,
    *,
    save_fn: Callable[[PipelineRunReport], PipelineRunReport],
    which_fn: Callable[[str], str | None] = shutil.which,
    observed_state_fn: Callable = observed_pr_state,
) -> None:
    """Poll GitHub PR status for AUTO_MERGE_REQUESTED / PR_CREATED reports."""
    gh = which_fn("gh")
    if not gh or not report.pr_url or not report.steps:
        return
    state = observed_state_fn(gh, Path(report.repository_path).expanduser(), report.pr_url)
    if state not in {"MERGED", "CLOSED"}:
        return
    merged = state == "MERGED"
    report.overall_status = "AUTO_MERGED" if merged else "PR_CLOSED"
    step = report.steps[-1]
    step.details.setdefault("pr", {})["merged"] = merged
    step.details["final_status"] = report.overall_status
    step.status = StepStatus.PASSED if merged else StepStatus.BLOCKED
    step.summary = "PR đã được merge." if merged else "PR đã đóng mà chưa merge."
    save_fn(report)
