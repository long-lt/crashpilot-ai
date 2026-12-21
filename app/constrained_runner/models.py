from datetime import datetime, UTC
from enum import Enum
from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(UTC)


class AgentTrack(str, Enum):
    BUG_FIX = "bug_fix"
    PERFORMANCE = "performance"
    CODE_GARDENING = "code_gardening"
    EXPERIMENTAL = "experimental"


class StepStatus(str, Enum):
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"
    SKIPPED = "skipped"


class RuntimeVerifierConfig(BaseModel):
    """Cấu hình Giai đoạn 4 — Verifier chạy app tự động (Web CDP/Playwright hoặc Flutter Mobile)."""

    enabled: bool = False
    mode: Literal["web_cdp", "flutter_mobile"] = "web_cdp"
    # Cho mode web_cdp:
    url: Optional[str] = None
    start_command: Optional[list[str]] = None
    startup_timeout_sec: int = Field(default=30, ge=1, strict=True)
    fuzz_clicks: int = Field(default=8, ge=0, strict=True)
    # Cho mode flutter_mobile:
    device_id: Optional[str] = None
    test_target: str = "integration_test"
    android_package: Optional[str] = None
    monkey_events: int = Field(default=0, ge=0, strict=True)
    timeout_sec: int = Field(default=180, ge=1, strict=True)


class ConstraintConfig(BaseModel):
    """Các ràng buộc cơ học của môi trường thực thi (Inner Loop Guardrails)."""

    repository_path: str
    protected_branches: list[str] = Field(default_factory=lambda: ["main", "master", "production"])
    forbidden_path_patterns: list[str] = Field(
        default_factory=lambda: [".env", "browser_profiles/", ".pem", ".key", ".keystore", "secrets"]
    )
    mechanical_checks: list[list[str]] = Field(default_factory=list)
    verify_commands: list[list[str]] = Field(default_factory=list)
    flutter_acceptance: dict[str, list[str]] = Field(default_factory=dict)
    runtime_verifier: Optional[RuntimeVerifierConfig] = None
    executor_command: Optional[list[str]] = None
    verifier_command: Optional[list[str]] = None
    max_retries: int = 1
    check_timeout_sec: int = 120
    dry_run: bool = True
    base_branch: str = "main"
    auto_create_pr: bool = False
    auto_merge: bool = False
    cleanup_on_failure: bool = False

    @classmethod
    def from_project_config(
        cls,
        project_cfg: dict[str, Any] | None,
        *,
        repository_path: str | None = None,
    ) -> "ConstraintConfig":
        """Khởi tạo ConstraintConfig thống nhất từ cấu hình dự án trong config/projects.yaml."""
        proj = project_cfg or {}
        exec_cfg = proj.get("execution") or {}
        repo = str(
            repository_path if repository_path is not None else (proj.get("repository_path") or "")
        ).strip()
        rv_raw = exec_cfg.get("runtime_verifier")
        runtime_verifier = (
            RuntimeVerifierConfig.model_validate(rv_raw) if isinstance(rv_raw, dict) else None
        )
        return cls(
            repository_path=repo,
            base_branch=str(exec_cfg.get("base_branch") or "main"),
            dry_run=bool(exec_cfg.get("dry_run", True)),
            **{
                key: exec_cfg[key]
                for key in ("protected_branches", "forbidden_path_patterns")
                if key in exec_cfg
            },
            mechanical_checks=exec_cfg.get("mechanical_checks") or [],
            verify_commands=exec_cfg.get("verify_commands") or [],
            runtime_verifier=runtime_verifier,
            flutter_acceptance=exec_cfg.get("flutter_acceptance") or {},
            executor_command=exec_cfg.get("executor_command"),
            verifier_command=exec_cfg.get("verifier_command"),
            max_retries=int(exec_cfg.get("max_retries", 1)),
            auto_create_pr=bool(exec_cfg.get("auto_create_pr", False)),
            auto_merge=bool(exec_cfg.get("auto_merge", False)),
        )


class StepResult(BaseModel):
    step_number: int
    name: str
    status: StepStatus
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)


class PipelineRunReport(BaseModel):
    run_id: str
    cluster_id: str
    task_id: Optional[str] = None
    project_key: str
    cluster_impact: Optional[int] = None
    track: AgentTrack
    repository_path: str
    branch_name: Optional[str] = None
    pr_url: Optional[str] = None
    dry_run: bool = True
    overall_status: str  # RUNNING, VERIFIED_READY_FOR_PR, VERIFIED_NO_CHANGES, BLOCKED, FAILED
    current_step: Optional[int] = None
    current_step_name: Optional[str] = None
    steps: list[StepResult] = Field(default_factory=list)
    flutter_acceptance_results: dict[str, str] = Field(default_factory=dict)
    verification_rounds: list[dict[str, Any]] = Field(default_factory=list)
    artifacts_dir: str
    created_at: datetime = Field(default_factory=utc_now)


COMPLETED_RUN_STATUSES = {"VERIFIED_READY_FOR_PR", "VERIFIED_NO_CHANGES", "PUSHED_BRANCH", "VERIFIED_READY_FOR_REVIEW", "VERIFIED_MERGED", "AUTO_MERGED", "COMPLETED"}
FAILED_RUN_STATUSES = {"INTERRUPTED", "PR_CLOSED", "PR_MERGE_FAILED", "VERIFICATION_INSUFFICIENT", "FAILED", "BLOCKED", "VERIFICATION_FAILED", "PR_CREATE_FAILED", "CHECKLIST_UPDATE_FAILED", "ERROR"}
_RUNNING_RUN_STATUSES = {"RUNNING", "IN_PROGRESS"}


def classify_run_status(status: str) -> str:
    st = (status or "").upper()
    if st == "DRY_RUN_VERIFIED":
        return "preview"
    if st in COMPLETED_RUN_STATUSES:
        return "completed"
    if st in _RUNNING_RUN_STATUSES:
        return "running"
    if st in FAILED_RUN_STATUSES:
        return "failed"
    return "pending"



def was_self_healed(run: dict[str, Any]) -> bool:
    """Do not infer a successful recovery from the number of attempts."""
    steps = run.get("steps") or []
    exec_step = next((s for s in steps if (s.get("step_number") or s.get("step")) == 3), {})
    verify_step = next((s for s in steps if (s.get("step_number") or s.get("step")) == 4), {})
    status = str(run.get("overall_status") or "").upper()
    if status in FAILED_RUN_STATUSES or status in _RUNNING_RUN_STATUSES or verify_step.get("status") != "passed":
        return False
    rounds = run.get("verification_rounds") or []
    failures = {"FAIL", "FAILED", "BLOCKED"}
    if rounds:
        last = rounds[-1]
        if str(last.get("verdict") or "").upper() != "PASS" and last.get("passed") is not True:
            return False
        if any(str(r.get("verdict") or "").upper() in failures or r.get("passed") is False
               for r in rounds[:-1]):
            return True
    attempts = (exec_step.get("details") or {}).get("attempts") or []
    return any(
        (att.get("executor") or {}).get("exit_code") not in (0, None)
        or bool((att.get("executor") or {}).get("error"))
        or any(chk.get("passed") is False for chk in att.get("checks") or [])
        for att in attempts[:-1]
    )
