import fcntl
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import yaml

from app.analyzer.source_mapper import build_diagnosis_report
from app.constrained_runner.agents import (
    AgentSettings,
    build_collect_triage_prompt,
    build_prepare_context_prompt,
    load_agent_settings,
    resolve_agents_for_need,
    resolve_step_agents,
)
from app.constrained_runner.flutter_checks import sqlite_preflight
from app.constrained_runner.isolation import run_agent
from app.constrained_runner.models import (
    AgentTrack,
    ConstraintConfig,
    PipelineRunReport,
    StepResult,
    StepStatus,
)
from app.constrained_runner.runtime_verifier import run_runtime_verifier
from app.constrained_runner.verifier import (
    PrGateOutcome,
    commit_push_and_create_pr,
    detect_independent_verify_checks,
    observed_pr_state,
    run_independent_verification,
    run_verifier_agent,
)
from app.context_collector.base import EventCategory, EventCluster
from app.context_collector.sources.inbox_source import mark_checklist_done
from app.hardening import load_environment_rules

logger = logging.getLogger(__name__)

_REPORT_CACHE_LOCK = threading.Lock()
_REPORT_FILE_CACHE: dict[Path, tuple[int, int, PipelineRunReport]] = {}
_REPORT_CACHE_MAX_ENTRIES = 2000


def forbidden_path(name: str, pattern: str) -> bool:
    path = Path(name.casefold())
    rule = pattern.casefold().rstrip("/")
    if not rule:
        return False
    if "/" in rule:
        return path.match(rule) or path.as_posix().startswith(rule + "/")
    if rule == ".env":
        return any(part == rule or part.startswith(".env.") for part in path.parts)
    if rule.startswith("."):
        return any(part == rule or part.endswith(rule) for part in path.parts)
    return any(fnmatch.fnmatchcase(part, rule) or part.startswith(rule + ".") for part in path.parts)


def classify_track(category: EventCategory) -> AgentTrack:
    if category in (EventCategory.CRASH, EventCategory.BUG):
        return AgentTrack.BUG_FIX
    if category == EventCategory.PERFORMANCE:
        return AgentTrack.PERFORMANCE
    if category == EventCategory.TECH_DEBT:
        return AgentTrack.CODE_GARDENING
    return AgentTrack.EXPERIMENTAL


def detect_default_checks(repo_root: Path) -> list[list[str]]:
    """Tự nhận diện lệnh kiểm tra cơ học thật theo loại dự án trong repo."""
    checks: list[list[str]] = []
    if (repo_root / "pubspec.yaml").exists() and shutil.which("dart"):
        checks.append(["dart", "analyze"])
    elif (repo_root / "pyproject.toml").exists():
        venv_pytest = repo_root / ".venv" / "bin" / "pytest"
        if venv_pytest.exists():
            checks.append([str(venv_pytest), "-q"])
        elif shutil.which("pytest"):
            checks.append(["pytest", "-q"])
    elif (repo_root / "package.json").exists() and shutil.which("npm"):
        checks.append(["npm", "test", "--", "--watchAll=false"])
    return checks


def flutter_analysis_checks(worktree: Path, checks: list[list[str]]) -> list[list[str]]:
    """Resolve the post-edit manifest before each Dart analysis in a Flutter worktree."""
    manifest = worktree / "pubspec.yaml"
    if not manifest.is_file():
        return checks
    try:
        spec = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        spec = {}  # A malformed Flutter manifest should still produce a pub diagnosis.
    is_flutter = isinstance(spec, dict) and any(
        isinstance(dep, dict) and dep.get("sdk") == "flutter"
        for section in ("dependencies", "dev_dependencies")
        if isinstance(spec.get(section), dict)
        for dep in spec[section].values()
    )
    if not is_flutter and not (worktree / ".metadata").is_file():
        return checks
    ordered = []
    for cmd in checks:
        if (
            len(cmd) >= 2 and Path(cmd[0]).name == "dart" and cmd[1] == "analyze"
            and (not ordered or ordered[-1][:3] != ["flutter", "pub", "get"])
        ):
            ordered.append(["flutter", "pub", "get", "--offline"])
        ordered.append(cmd)
    return ordered


def bootstrap_flutter_worktree(source_repo: Path, worktree: Path) -> str | None:
    """Khởi tạo .dart_tool/package_config.json cho worktree Flutter/Dart mới để dart analyze không báo lỗi giả."""
    if not (worktree / "pubspec.yaml").is_file():
        return None
    pkg_cfg = worktree / ".dart_tool" / "package_config.json"
    if pkg_cfg.is_file():
        return None

    had_lock = (worktree / "pubspec.lock").is_file()
    lock_tracked = (
        subprocess.run(
            ["git", "ls-files", "--error-unmatch", "pubspec.lock"], check=False,
            cwd=worktree,
            capture_output=True,
        ).returncode
        == 0
    )

    flutter_bin = shutil.which("flutter")
    dart_bin = shutil.which("dart")
    pub_cmds: list[list[str]] = []
    if flutter_bin:
        pub_cmds.extend([[flutter_bin, "pub", "get", "--offline"], [flutter_bin, "pub", "get"]])
    elif dart_bin:
        pub_cmds.extend([[dart_bin, "pub", "get", "--offline"], [dart_bin, "pub", "get"]])

    last_err = ""
    for cmd in pub_cmds:
        try:
            res = subprocess.run(cmd, check=False, cwd=worktree, capture_output=True, text=True, timeout=60)
            if res.returncode == 0 and pkg_cfg.is_file():
                break
            last_err = (res.stderr or res.stdout or "").strip()[-300:]
        except Exception as exc:
            logger.debug("Flutter dependency setup failed", exc_info=True)
            last_err = str(exc)

    if not pkg_cfg.is_file() and (source_repo / ".dart_tool").is_dir():
        shutil.copytree(source_repo / ".dart_tool", worktree / ".dart_tool", dirs_exist_ok=True)

    # Giữ cây Git sạch như ban đầu để tránh làm bẩn diff nếu pub get tự chạm vào pubspec.lock
    if lock_tracked:
        subprocess.run(["git", "checkout", "--", "pubspec.lock"], check=False, cwd=worktree, capture_output=True)
    elif not had_lock and (worktree / "pubspec.lock").is_file():
        ig = subprocess.run(["git", "check-ignore", "-q", "pubspec.lock"], check=False, cwd=worktree).returncode == 0
        if not ig:
            (worktree / "pubspec.lock").unlink(missing_ok=True)

    return None if pkg_cfg.is_file() else (last_err or "Không tạo được .dart_tool/package_config.json")


class ConstrainedFourStepRunner:
    """Quy trình 4 bước gói gọn để thực thi trong môi trường ràng buộc (Inner Loop).

    Bước 1: Khóa phạm vi & Ràng buộc môi trường (Scope & Constraint Guard)
    Bước 2: Tổng hợp ngữ cảnh & Kế hoạch chuyên trách (Context & Brief Synthesis)
    Bước 3: Thực thi cách ly & Kiểm tra cơ học (Isolated Execution & Mechanical Checks)
    Bước 4: Kiểm định độc lập & Cổng tạo PR (Independent Verification & PR Gate)
    """

    def __init__(self, runs_dir: Path | str = "data/runs", agent_settings: AgentSettings | None = None):
        self.runs_dir = Path(runs_dir)
        self._agent_settings = agent_settings
        self.on_report = None

    def run(
        self, cluster: EventCluster, config: ConstraintConfig, task_id: str | None = None
    ) -> PipelineRunReport:
        if config.dry_run:
            with tempfile.TemporaryDirectory(prefix="crashpilot-preview-") as temp:
                return self._run(cluster, config, Path(temp) / "repo", task_id=task_id)
        return self._run(cluster, config, None, task_id=task_id)

    def resume_from_step(
        self,
        run_id: str,
        cluster: EventCluster,
        config: ConstraintConfig,
        from_step: int,
        task_id: str | None = None,
    ) -> PipelineRunReport:
        """Tiếp tục chạy lại từ đúng bước bị lỗi (3 hoặc 4) trên worktree hiện có thay vì chạy lại từ đầu."""
        if Path(run_id).name != run_id or run_id in {"", ".", ".."}:
            raise ValueError("Mã lượt chạy không hợp lệ.")
        artifacts_dir = self.runs_dir / run_id
        report_file = artifacts_dir / "report.json"
        worktree = (artifacts_dir / "worktree").resolve()
        brief_path = artifacts_dir / "brief.md"
        if from_step < 3 or config.dry_run or not report_file.is_file():
            return self.run(cluster, config, task_id=task_id)

        with (artifacts_dir / "run.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            prev = PipelineRunReport.model_validate_json(report_file.read_bytes())
            if (prev.run_id != run_id or prev.project_key != cluster.project_key
                    or prev.cluster_id != cluster.cluster_id or prev.dry_run
                    or prev.repository_path != config.repository_path
                    or (task_id and prev.task_id and task_id != prev.task_id)):
                raise ValueError("Lượt chạy không khớp với tác vụ, dự án hoặc chế độ thực thi.")
            prev_steps = {step.step_number: step for step in prev.steps}
            step1, step2 = prev_steps.get(1), prev_steps.get(2)
            if not step1 or not step2 or not brief_path.is_file():
                return self.run(cluster, config, task_id=task_id)
            if prev.overall_status in {"CHECKLIST_UPDATE_PENDING", "CHECKLIST_UPDATE_FAILED"}:
                return self.finish_checklist(cluster, prev)

            try:
                if config.base_branch != step1.details.get("base_branch"):
                    raise ValueError("Nhánh cơ sở đã đổi. Hãy chạy lại từ đầu.")
                if (from_step == 4 and prev.steps[-1].step_number == 4
                        and not prev.steps[-1].details.get("patch_sha256")):
                    raise ValueError("Thiếu mã băm bản vá. Hãy chạy lại từ Bước 3.")
                if not worktree.is_dir():
                    self._restore_worktree(prev, artifacts_dir, worktree, from_step)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                # Preserve the last patch identity so recovery can be retried safely.
                failed = StepResult(
                    step_number=from_step, name="Restore worktree", status=StepStatus.BLOCKED,
                    summary=f"Không khôi phục được bản sửa: {exc}",
                    details=prev_steps[from_step].details if from_step in prev_steps else {},
                )
                prev.steps = [step for step in prev.steps if step.step_number < from_step] + [failed]
                prev.overall_status = "BLOCKED"
                prev.current_step = prev.current_step_name = None
                return self._save_report(prev)

            return self._resume_locked(
                prev=prev,
                step1=step1,
                step2=step2,
                prev_step3=prev_steps.get(3),
                from_step=from_step,
                cluster=cluster,
                config=config,
                artifacts_dir=artifacts_dir,
                worktree=worktree,
                brief_path=brief_path,
                task_id=task_id or prev.task_id,
            )

    @staticmethod
    def _restore_worktree(
        report: PipelineRunReport, folder: Path, worktree: Path, from_step: int,
    ) -> None:
        owner = Path(report.repository_path).expanduser()
        branch = report.branch_name
        base = report.steps[0].details.get("base_commit")
        if not branch or not base or not owner.is_dir():
            raise ValueError("Thiếu nhánh hoặc commit cơ sở.")
        details = report.steps[-1].details
        digest = details.get("patch_sha256")
        patch = None
        if digest and from_step == 4:
            filename = details.get("attempt_patch_file") or "verified.patch"
            if not re.fullmatch(r"attempt_[0-9]+[.]patch|verified[.]patch", filename):
                raise ValueError("Tên bản vá không hợp lệ.")
            patch = (folder / filename).read_bytes()
            if hashlib.sha256(patch).hexdigest()[:16] != digest:
                raise ValueError("Mã băm bản vá không khớp.")
        elif from_step == 4:
            raise ValueError("Thiếu bản vá có thể đối chiếu. Hãy chạy lại từ Bước 3.")

        def git(*args, cwd=owner, data=None):
            return subprocess.run(
                ["git", *args], cwd=cwd, input=data, capture_output=True,
                check=True, timeout=60,
            ).stdout.decode().strip()

        exists = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False,
            cwd=owner, timeout=10,
        ).returncode == 0
        if exists:
            if git("rev-parse", f"refs/heads/{branch}") != base:
                raise ValueError("Nhánh tác vụ không còn ở commit cơ sở.")
            # A manually removed directory may still have its Git registration.
            # Only supersede a stale registration for this exact path and branch.
            entries = git("worktree", "list", "--porcelain").split("\n\n")
            registered = any(
                entry.startswith(f"worktree {worktree}\n")
                and f"branch refs/heads/{branch}" in entry.splitlines()
                and not any(line.startswith("locked") for line in entry.splitlines())
                for entry in entries
            )
            options = ["--force"] if registered and not worktree.exists() else []
            git("worktree", "add", *options, str(worktree), branch)
        else:
            git("worktree", "add", "-b", branch, str(worktree), base)
        try:
            if patch:
                git("apply", "--index", "--whitespace=nowarn", "-", cwd=worktree, data=patch)
            bootstrap_error = bootstrap_flutter_worktree(owner, worktree)
            if bootstrap_error:
                raise ValueError(bootstrap_error)
        except (OSError, ValueError, subprocess.SubprocessError):
            # Only remove the newly created checkout, never a pre-existing user's worktree.
            git("worktree", "remove", "--force", str(worktree))
            raise

    def _resume_locked(
        self,
        *,
        prev: PipelineRunReport,
        step1: StepResult,
        step2: StepResult,
        prev_step3: StepResult | None,
        from_step: int,
        cluster: EventCluster,
        config: ConstraintConfig,
        artifacts_dir: Path,
        worktree: Path,
        brief_path: Path,
        task_id: str | None,
    ) -> PipelineRunReport:
        run_id = prev.run_id
        track = prev.track
        branch_name = prev.branch_name
        verification_rounds = list(prev.verification_rounds or [])
        steps: list[StepResult] = [step1, step2]
        if from_step == 4 and prev_step3 and prev_step3.status == StepStatus.PASSED:
            steps.append(prev_step3)
        else:
            from_step = 3

        execution_config = config.model_copy(update={"repository_path": str(worktree)})
        defaults = detect_default_checks(worktree)
        execution_config.auto_merge = config.auto_merge and not any(
            fnmatch.fnmatchcase(config.base_branch, rule) for rule in config.protected_branches
        )
        env_rules_stage1 = load_environment_rules().for_project(cluster.project_key)
        execution_config.forbidden_path_patterns = list(
            dict.fromkeys([*config.forbidden_path_patterns, *env_rules_stage1.forbidden_path_patterns])
        )
        execution_config.mechanical_checks = flutter_analysis_checks(
            worktree,
            [*(config.mechanical_checks or defaults), *env_rules_stage1.extra_mechanical_checks],
        )

        def mark_running(step_num: int, step_name: str) -> None:
            running_step = StepResult(
                step_number=step_num,
                name=step_name,
                status=StepStatus.RUNNING,
                summary=f"Đang chạy lại từ Bước {step_num}/4: {step_name}...",
            )
            self._write_report(
                run_id=run_id,
                cluster=cluster,
                track=track,
                config=config,
                branch_name=branch_name,
                overall_status="RUNNING",
                steps=[*[s for s in steps if s.step_number < step_num], running_step],
                artifacts_dir=artifacts_dir,
                current_step=step_num,
                current_step_name=step_name,
                task_id=task_id,
                verification_rounds=verification_rounds,
            )

        cumulative_attempts = list((prev_step3.details.get("attempts") or []) if prev_step3 else [])
        if from_step == 3:
            mark_running(3, "Isolated Execution & Mechanical Checks")
            step3 = self.step_3_execute_and_check(
                cluster,
                track,
                execution_config,
                brief_path,
                start_attempt=len(cumulative_attempts) + 1,
            )
            cumulative_attempts.extend(list(step3.details.get("attempts") or []))
            step3.details["attempts"] = list(cumulative_attempts)
            steps = [step1, step2, step3]
            if step3.status != StepStatus.PASSED:
                return self._finalize(
                    run_id, cluster, track, config, branch_name,
                    "BLOCKED" if step3.status == StepStatus.BLOCKED else "FAILED",
                    steps, artifacts_dir, task_id=task_id, verification_rounds=verification_rounds,
                )
        else:
            step3 = prev_step3
            assert step3 is not None

        attempt_no = len(verification_rounds) + 1
        mark_running(4, "Independent Verification & PR Gate")
        step4, final_status, pr_url, verifier_feedback = self.step_4_verify_and_pr_gate(
            cluster, track, execution_config, branch_name, brief_path, step3, artifacts_dir,
            step1.details.get("base_commit"), attempt_no=attempt_no,
            expected_patch_sha256=prev.steps[-1].details.get("patch_sha256") if from_step == 4 else None,
        )
        if from_step == 4 and step4.status != StepStatus.PASSED:
            for key in ("patch_sha256", "attempt_patch_file"):
                if prev.steps[-1].details.get(key) and not step4.details.get(key):
                    step4.details[key] = prev.steps[-1].details[key]
        steps = [step1, step2, step3, step4]
        s4_det = step4.details or {}
        last_att = cumulative_attempts[-1] if cumulative_attempts else {}
        verification_rounds.append(
            {
                "attempt": attempt_no,
                "agent": (last_att.get("executor") or {}).get("agent") or step3.details.get("selected_agent"),
                "mechanical_passed": True,
                "mechanical_checks": last_att.get("checks") or [],
                "stage_4a": s4_det.get("stage_4a", "PASS" if step4.status == StepStatus.PASSED else "FAIL"),
                "stage_4b": s4_det.get("stage_4b", "BLOCKED" if step4.status != StepStatus.PASSED else "SKIP"),
                "stage_4c": s4_det.get("stage_4c", "BLOCKED" if step4.status != StepStatus.PASSED else "SKIP"),
                "passed": step4.status == StepStatus.PASSED,
                "verdict": "PASS" if step4.status == StepStatus.PASSED else "FAIL",
                "feedback": verifier_feedback,
                "patch_file": s4_det.get("attempt_patch_file"),
                "patch_sha256": s4_det.get("patch_sha256"),
            }
        )
        return self._complete_attempt(
            run_id, cluster, track, config, branch_name, final_status, steps, artifacts_dir,
            pr_url, task_id, verification_rounds,
        )

    def _run(
        self,
        cluster: EventCluster,
        config: ConstraintConfig,
        preview: Path | None,
        task_id: str | None = None,
    ) -> PipelineRunReport:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        run_id = f"run_{cluster.cluster_id}_{stamp}_{uuid4().hex[:12]}"
        artifacts_dir = self.runs_dir / run_id
        artifacts_dir.mkdir(parents=True, exist_ok=True)

        with (artifacts_dir / "run.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._run_steps(cluster, config, preview, run_id, artifacts_dir, task_id=task_id)

    def _run_steps(
        self,
        cluster: EventCluster,
        config: ConstraintConfig,
        preview: Path | None,
        run_id: str,
        artifacts_dir: Path,
        task_id: str | None = None,
    ) -> PipelineRunReport:
        track = classify_track(cluster.category)
        steps: list[StepResult] = []
        verification_rounds: list[dict] = []
        branch_name: str | None = None

        def mark_running(step_num: int, step_name: str) -> None:
            print(f"    [B{step_num}/4] Đang chạy: {step_name}...", flush=True)
            running_step = StepResult(
                step_number=step_num,
                name=step_name,
                status=StepStatus.RUNNING,
                summary=f"Đang thực thi Bước {step_num}/4: {step_name}...",
            )
            self._write_report(
                run_id=run_id,
                cluster=cluster,
                track=track,
                config=config,
                branch_name=branch_name,
                overall_status="RUNNING",
                steps=[*steps, running_step],
                artifacts_dir=artifacts_dir,
                current_step=step_num,
                current_step_name=step_name,
                task_id=task_id,
                verification_rounds=verification_rounds,
            )

        # --- BƯỚC 1: Khóa phạm vi & Ràng buộc môi trường + AI Triage (nếu gán Agent) ---
        mark_running(1, "Scope & Constraint Guard")
        step1, branch_name = self.step_1_guard_environment(cluster, config, artifacts_dir, preview)
        triage_hypothesis = ""
        if step1.status == StepStatus.PASSED:
            track, triage_hypothesis = self._run_step1_triage_agent(
                cluster, track, config, step1, artifacts_dir
            )
        steps.append(step1)
        print(f"    [B1/4] -> {step1.status.value.upper()}: {step1.summary}", flush=True)
        if step1.status != StepStatus.PASSED:
            return self._finalize(
                run_id, cluster, track, config, branch_name, "BLOCKED", steps, artifacts_dir,
                task_id=task_id, verification_rounds=verification_rounds,
            )

        execution_config = config.model_copy(update={"repository_path": step1.details["repo_root"]})

        defaults = detect_default_checks(Path(execution_config.repository_path))
        if preview and (preview / "pyproject.toml").exists():
            local_pytest = Path(config.repository_path).expanduser().resolve() / ".venv/bin/pytest"
            if local_pytest.is_file():
                defaults = [[str(local_pytest), "-q"]]
        execution_config.auto_merge = config.auto_merge and not any(
            fnmatch.fnmatchcase(config.base_branch, rule) for rule in config.protected_branches)
        env_rules_stage1 = load_environment_rules().for_project(cluster.project_key)
        execution_config.forbidden_path_patterns = list(
            dict.fromkeys([*config.forbidden_path_patterns, *env_rules_stage1.forbidden_path_patterns])
        )
        execution_config.mechanical_checks = [
            *(config.mechanical_checks or defaults),
            *env_rules_stage1.extra_mechanical_checks,
        ]
        execution_config.mechanical_checks = flutter_analysis_checks(
            Path(execution_config.repository_path), execution_config.mechanical_checks
        )
        if preview is not None and sys.platform == "darwin":
            # A configured check may use an absolute path back into the original checkout.
            profile = '(version 1)(allow default)(deny file-write* (subpath (param "SOURCE")))'
            guard = ["/usr/bin/sandbox-exec", "-D", f"SOURCE={Path(config.repository_path).expanduser().resolve()}", "-p", profile]
            guard.extend(["/usr/bin/env", f"TMPDIR={preview.parent}", f"XDG_CACHE_HOME={preview.parent}/cache",
                          "PYTHONDONTWRITEBYTECODE=1"])
            execution_config.mechanical_checks = [guard + cmd for cmd in
                execution_config.mechanical_checks]
            preview_checks = list(config.verify_commands or detect_independent_verify_checks(preview))
            if config.flutter_acceptance.get(cluster.cluster_id):
                flutter_cmd = [shutil.which("flutter") or "flutter", "test", "--no-pub"]
                if flutter_cmd not in preview_checks:
                    preview_checks.append(flutter_cmd)
            execution_config.verify_commands = [guard + cmd for cmd in preview_checks]
        # --- BƯỚC 2: Tổng hợp ngữ cảnh & Kế hoạch chuyên trách ---
        mark_running(2, "Context & Brief Synthesis")
        step2, brief_path = self.step_2_synthesize_brief(
            cluster, track, execution_config, artifacts_dir, triage_hypothesis=triage_hypothesis
        )
        steps.append(step2)
        print(f"    [B2/4] -> {step2.status.value.upper()}: {step2.summary}", flush=True)
        if step2.status != StepStatus.PASSED:
            return self._finalize(
                run_id, cluster, track, config, branch_name, "FAILED", steps, artifacts_dir,
                task_id=task_id, verification_rounds=verification_rounds,
            )

        # --- BƯỚC 3 & BƯỚC 4 + Vòng Self-healing khi Verifier (Bước 4) báo FAIL ---
        feedback_from_verifier = ""
        max_heal_rounds = 1 if config.dry_run else (config.max_retries + 1)
        cumulative_attempts: list[dict] = []

        for heal_round in range(1, max_heal_rounds + 1):
            mark_running(3, "Isolated Execution & Mechanical Checks")
            step3 = self.step_3_execute_and_check(
                cluster,
                track,
                execution_config,
                brief_path,
                initial_error=feedback_from_verifier,
                start_attempt=len(cumulative_attempts) + 1,
            )
            round_attempts = list(step3.details.get("attempts") or [])
            cumulative_attempts.extend(round_attempts)
            step3.details["attempts"] = list(cumulative_attempts)
            # Giữ bản mới nhất của Bước 3 trong danh sách 4 bước (kèm trọn lịch sử attempts)
            steps = [s for s in steps if s.step_number < 3] + [step3]
            print(f"    [B3/4] -> {step3.status.value.upper()}: {step3.summary}", flush=True)
            if step3.status != StepStatus.PASSED:
                return self._finalize(
                    run_id, cluster, track, config, branch_name,
                    "BLOCKED" if step3.status == StepStatus.BLOCKED else "FAILED", steps, artifacts_dir,
                    task_id=task_id, verification_rounds=verification_rounds,
                )

            mark_running(4, "Independent Verification & PR Gate")
            step4, final_status, pr_url, verifier_feedback = self.step_4_verify_and_pr_gate(
                cluster, track, execution_config, branch_name, brief_path, step3, artifacts_dir,
                step1.details.get("base_commit"), attempt_no=heal_round,
            )
            steps = [s for s in steps if s.step_number < 4] + [step4]
            s4_det = step4.details or {}
            last_att = cumulative_attempts[-1] if cumulative_attempts else {}
            verification_rounds.append(
                {
                    "attempt": heal_round,
                    "agent": (last_att.get("executor") or {}).get("agent") or step3.details.get("selected_agent"),
                    "mechanical_passed": True,
                    "mechanical_checks": last_att.get("checks") or [],
                    "verify_checks": s4_det.get("verify_checks") or [],
                    "stage_4a": s4_det.get("stage_4a", "PASS" if step4.status == StepStatus.PASSED else "FAIL"),
                    "stage_4b": s4_det.get("stage_4b", "SKIP"),
                    "stage_4c": s4_det.get("stage_4c", "SKIP"),
                    "passed": step4.status == StepStatus.PASSED,
                    "verdict": "PASS" if step4.status == StepStatus.PASSED else "FAIL",
                    "feedback": verifier_feedback,
                    "patch_file": s4_det.get("attempt_patch_file"),
                    "patch_sha256": s4_det.get("patch_sha256"),
                }
            )
            print(f"    [B4/4] -> {step4.status.value.upper()}: {step4.summary}", flush=True)

            if final_status == "VERIFICATION_FAILED" and heal_round < max_heal_rounds and verifier_feedback:
                print(
                    f"    [Self-healing] Verifier báo chưa đạt (vòng {heal_round}/{max_heal_rounds - 1}) "
                    "-> đẩy phản hồi về Bước 3 (verify_fix) để tự sửa lại...",
                    flush=True,
                )
                feedback_from_verifier = verifier_feedback
                continue

            return self._complete_attempt(
                run_id, cluster, track, config, branch_name, final_status, steps, artifacts_dir,
                pr_url, task_id, verification_rounds,
            )

        return self._finalize(
            run_id, cluster, track, config, branch_name, "VERIFICATION_FAILED", steps, artifacts_dir,
            task_id=task_id, verification_rounds=verification_rounds,
        )

    def _complete_attempt(
        self, run_id: str, cluster: EventCluster, track: AgentTrack, config: ConstraintConfig,
        branch_name: str | None, final_status: str, steps: list[StepResult], artifacts_dir: Path,
        pr_url: str | None, task_id: str | None, verification_rounds: list[dict],
    ) -> PipelineRunReport:
        """Use the same delivery and checklist rules for initial runs and retries."""
        step3, step4 = steps[-2:]
        attempts = step3.details.get("attempts") or []
        executor = (attempts[-1].get("executor") or {}) if attempts else {}
        update = (
            not config.dry_run and step4.status == StepStatus.PASSED
            and executor.get("exit_code") == 0 and bool(step4.details.get("changed_files"))
            and any(event.checklist_item for event in cluster.events)
        )
        if update:
            step4.details["processing_status"] = final_status
        report = self._finalize(
            run_id, cluster, track, config, branch_name,
            "CHECKLIST_UPDATE_PENDING" if update else final_status,
            steps, artifacts_dir, pr_url=pr_url, task_id=task_id, verification_rounds=verification_rounds,
        )
        if update:
            report = self.finish_checklist(cluster, report)
            if final_status in {"PUSHED_BRANCH", "PR_CREATED", "AUTO_MERGE_REQUESTED", "AUTO_MERGED"}:
                subprocess.run(
                    ["git", "worktree", "remove", str((artifacts_dir / "worktree").resolve())], check=False,
                    cwd=Path(config.repository_path).expanduser(), capture_output=True, timeout=30,
                )
        return report

    # ------------------------------------------------------------------
    # BƯỚC 1: Scope & Constraint Guard
    # ------------------------------------------------------------------
    def _copy_preview(self, source: Path, target: Path, is_git: bool) -> None:
        """Copy working files (including pending edits) into a disposable independent checkout."""
        if is_git:
            git_env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
            subprocess.run(["git", "clone", "--quiet", "--no-local", "--no-checkout", str(source), str(target)],
                           check=True, capture_output=True)
            subprocess.run(["git", "remote", "remove", "origin"], cwd=target, check=True, capture_output=True, timeout=30)

            names = subprocess.check_output(
                ["git", "-c", "core.excludesFile=/dev/null", "ls-files", "-z", "--cached", "--others",
                 "--exclude-standard", "--deduplicate"],
                cwd=source,
                env=git_env,
            )
            files = [source / os.fsdecode(name) for name in names.split(b"\0") if name]
            # Node/Dart checks resolve installed packages relative to their working directory.
            for name in ("node_modules", ".dart_tool", "Pods"):
                deps = source / name
                if deps.is_dir():
                    files.extend([deps, *deps.rglob("*")])
        else:
            git_env = None
            target.mkdir()
            files = source.rglob("*")
        runs = self.runs_dir.resolve()
        for path in dict.fromkeys(files):
            if path.is_relative_to(runs) or path.is_relative_to(target.parent):
                continue
            destination = target / path.relative_to(source)
            if path.is_symlink():
                resolved = path.resolve()
                if not resolved.is_relative_to(source):
                    raise ValueError(f"Liên kết vượt ngoài repository: {path.relative_to(source)}")
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.symlink_to(os.path.relpath(target / resolved.relative_to(source), destination.parent))
            elif path.is_file():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)
            elif path.is_dir():
                destination.mkdir(parents=True, exist_ok=True)

        if is_git:
            # Establish a private baseline including the developer's uncommitted work.
            subprocess.run(
                ["git", "-c", "core.excludesFile=/dev/null", "add", "-A"],
                cwd=target, env=git_env, check=True, capture_output=True,
            )
            subprocess.run(["git", "-c", "user.name=CrashPilot Preview", "-c", "user.email=preview@localhost",
                            "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "--no-gpg-sign",
                            "-qm", "Preview baseline"], cwd=target, check=True, capture_output=True)

    def step_1_guard_environment(
        self, cluster: EventCluster, config: ConstraintConfig, artifacts_dir: Path, preview: Path | None = None
    ) -> tuple[StepResult, str | None]:
        repo_root = Path(config.repository_path).expanduser()
        if not config.repository_path or not repo_root.is_dir():
            return (
                StepResult(
                    step_number=1,
                    name="Scope & Constraint Guard",
                    status=StepStatus.BLOCKED,
                    summary=f"Repository không tồn tại: {config.repository_path}",
                    details={"repository_path": config.repository_path, "reason": "missing_repository"},
                ),
                None,
            )

        from app.config import inspect_git_repository

        git_info = inspect_git_repository(repo_root)
        is_git = (repo_root / ".git").exists()
        checked_out_branch = git_info.get("current_branch")
        available_branches = git_info.get("branches") or []
        current_branch: str | None = None
        base_commit = None
        readiness = None
        if not config.dry_run:
            worktree = (artifacts_dir / "worktree").resolve()
            current_branch = f"crashpilot/{artifacts_dir.name}"
            if any(fnmatch.fnmatchcase(current_branch, rule) for rule in config.protected_branches):
                return StepResult(step_number=1, name="Scope & Constraint Guard", status=StepStatus.BLOCKED,
                                  summary=f"Nhánh thực thi được bảo vệ: {current_branch}"), None
            base_ref = f"refs/heads/{config.base_branch}"
            if is_git:
                has_local = subprocess.run(
                    ["git", "show-ref", "--verify", "--quiet", base_ref], check=False,
                    cwd=repo_root, capture_output=True, text=True,
                ).returncode == 0
                if not has_local:
                    remote_ref = f"refs/remotes/origin/{config.base_branch}"
                    has_remote = subprocess.run(
                        ["git", "show-ref", "--verify", "--quiet", remote_ref], check=False,
                        cwd=repo_root, capture_output=True, text=True,
                    ).returncode == 0
                    if has_remote:
                        base_ref = remote_ref
            checkout = subprocess.run(
                ["git", "worktree", "add", "-b", current_branch, str(worktree), base_ref], check=False,
                cwd=repo_root, capture_output=True, text=True,
            ) if is_git else None
            if checkout is None or checkout.returncode:
                return StepResult(
                    step_number=1, name="Scope & Constraint Guard", status=StepStatus.BLOCKED,
                    summary=(
                        f"Không thể tạo worktree từ nhánh cơ sở '{config.base_branch}' "
                        f"(đang đứng: {checked_out_branch or 'N/A'}, các nhánh: {', '.join(available_branches) or 'N/A'})."
                    ),
                    details={"reason": "worktree_failed",
                             "base_branch": config.base_branch,
                             "checked_out_branch": checked_out_branch,
                             "available_branches": available_branches,
                             "error": checkout.stderr.strip() if checkout else "Không phải Git repository"},
                ), None
            source_repo = repo_root.resolve()
            repo_root = worktree
            base_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_root, text=True).strip()
            bootstrap_err = bootstrap_flutter_worktree(source_repo, worktree)
            if bootstrap_err:
                return StepResult(
                    step_number=1,
                    name="Scope & Constraint Guard",
                    status=StepStatus.BLOCKED,
                    summary=f"Không thể khởi tạo dependencies Flutter/Dart trong worktree: {bootstrap_err}",
                    details={"reason": "pub_get_failed", "repo_root": str(worktree), "base_commit": base_commit},
                ), current_branch
            readiness = sqlite_preflight(source_repo, worktree, artifacts_dir / "live.log", config.check_timeout_sec)
            if readiness and not readiness["passed"]:
                return StepResult(
                    step_number=1, name="Scope & Constraint Guard", status=StepStatus.BLOCKED,
                    summary=f"Môi trường Flutter test chưa sẵn sàng (SQLite): {readiness['cause']}",
                    details={"reason": "flutter_sqlite_preflight", "flutter_sqlite": readiness,
                             "repo_root": str(worktree), "base_commit": base_commit},
                ), current_branch
        elif preview is not None:
            try:
                self._copy_preview(repo_root.resolve(), preview, is_git)
            except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                return StepResult(step_number=1, name="Scope & Constraint Guard", status=StepStatus.BLOCKED,
                                  summary=f"Không tạo được bản sao chạy thử: {exc}"), None
            repo_root = preview

        checks = config.mechanical_checks or detect_default_checks(repo_root)
        return (
            StepResult(
                step_number=1,
                name="Scope & Constraint Guard",
                status=StepStatus.PASSED,
                summary=(
                    f"Môi trường hợp lệ (git={is_git}, đang đứng={checked_out_branch or 'N/A'}, "
                    f"base={config.base_branch}, branch={current_branch or 'N/A'}, checks={len(checks)})."
                ),
                details={
                    "repo_root": str(repo_root.resolve()),
                    "flutter_sqlite": readiness,
                    "is_git": is_git,
                    "checked_out_branch": checked_out_branch,
                    "base_branch": config.base_branch,
                    "available_branches": available_branches,
                    "base_commit": base_commit,
                    "branch": current_branch,
                    "dry_run": config.dry_run,
                    "mechanical_checks": [" ".join(c) for c in checks],
                },
            ),
            current_branch,
        )

    def _run_step1_triage_agent(
        self,
        cluster: EventCluster,
        default_track: AgentTrack,
        config: ConstraintConfig,
        step1: StepResult,
        artifacts_dir: Path,
    ) -> tuple[AgentTrack, str]:
        cluster_file = artifacts_dir / "cluster_events.json"
        cluster_file.write_text(cluster.model_dump_json(indent=2), encoding="utf-8")
        agent_settings = self._agent_settings or load_agent_settings()
        if config.dry_run or config.executor_command or not agent_settings.enable_agent_execution:
            step1.details["collector_agent"] = {"executed": False, "skipped_reason": "dry_run hoặc tắt CLI agent"}
            return default_track, ""

        prompt = build_collect_triage_prompt(cluster_file)
        candidates = [
            c for c in resolve_step_agents("collect_group", prompt, cluster_file, settings=agent_settings)
            if c.installed
        ]
        if not candidates:
            step1.details["collector_agent"] = {"executed": False, "skipped_reason": "Chưa gán hoặc chưa cài Agent Bước 1"}
            return default_track, ""

        ansi_re = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
        repo_dir = Path(step1.details.get("repo_root") or config.repository_path).expanduser().resolve()
        valid_tracks = {t.value: t for t in AgentTrack}
        chosen_track = default_track
        hypothesis = ""

        for cand in candidates:
            prof = agent_settings.profiles.get(cand.agent_id)
            triage_timeout = min(cand.timeout_sec, 180)
            try:
                res = run_agent(
                    cand.command,
                    repo_dir,
                    writable=False,
                    inputs=[cluster_file],
                    variables={"CI": "1"},
                    timeout=triage_timeout,
                    credential_names=prof.credential_env if prof else (),
                    proxy_port=prof.loopback_proxy_port if prof else None,
                    log_path=cluster_file.with_name("live.log"),
                )
            except subprocess.TimeoutExpired:
                step1.details["collector_agent"] = {
                    "executed": True,
                    "agent": f"{cand.agent_id} ({cand.label})",
                    "exit_code": -1,
                    "timed_out": True,
                    "error_tail": f"Triage agent timeout sau {triage_timeout}s — dùng track mặc định ({default_track.value}).",
                }
                continue
            except OSError as exc:
                step1.details["collector_agent"] = {
                    "executed": True,
                    "agent": f"{cand.agent_id} ({cand.label})",
                    "exit_code": -1,
                    "error_tail": str(exc)[-300:],
                }
                continue
            clean_out = ansi_re.sub("", (res.stdout or "")).strip()
            if res.returncode == 0 and clean_out:
                m_track = re.search(
                    r"(?im)^\s*TRACK\s*:\s*(bug_fix|performance|code_gardening|experimental)\b",
                    clean_out,
                )
                m_root = re.search(r"(?im)^\s*ROOT_CAUSE\s*:\s*(.+)$", clean_out)
                if m_track:
                    chosen_track = valid_tracks[m_track.group(1).lower()]
                if m_root:
                    hypothesis = m_root.group(1).strip()
                elif not m_track:
                    hypothesis = clean_out.splitlines()[0][:240]
                step1.details["collector_agent"] = {
                    "executed": True,
                    "agent": f"{cand.agent_id} ({cand.label})",
                    "exit_code": 0,
                    "recommended_track": chosen_track.value,
                    "root_cause": hypothesis[:300],
                }
                step1.summary = f"{step1.summary[:-1]}, triage={cand.agent_id}->{chosen_track.value})."
                return chosen_track, hypothesis
            step1.details["collector_agent"] = {
                "executed": True,
                "agent": f"{cand.agent_id} ({cand.label})",
                "exit_code": res.returncode,
                "error_tail": ((res.stderr or res.stdout or "").strip())[-300:],
            }

        return chosen_track, hypothesis

    # ------------------------------------------------------------------
    # BƯỚC 2: Context & Brief Synthesis
    # ------------------------------------------------------------------
    def step_2_synthesize_brief(
        self,
        cluster: EventCluster,
        track: AgentTrack,
        config: ConstraintConfig,
        artifacts_dir: Path,
        triage_hypothesis: str = "",
    ) -> tuple[StepResult, Path]:
        primary_ev = cluster.events[0] if cluster.events else None
        stack_trace = primary_ev.body if primary_ev else ""
        meta = primary_ev.metadata if primary_ev else {}

        diagnosis = build_diagnosis_report(
            issue_id=cluster.cluster_id,
            title=cluster.title,
            subtitle=f"Sources: {', '.join(cluster.sources)} | Total impact: {cluster.total_impact}",
            stack_trace=stack_trace,
            blame_file=cluster.blame_file,
            blame_line=cluster.blame_line,
            repository_path=config.repository_path,
            app_version=meta.get("app_version"),
            os_version=meta.get("os_version"),
        )

        header_lines = [
            f"# Execution Brief — `{cluster.cluster_id}`",
            "",
            f"- **Agent Track**: `{track.value}`",
            f"- **Project**: `{cluster.project_key}`",
            f"- **Category**: `{cluster.category.value}`",
            f"- **Sources**: `{', '.join(cluster.sources)}`",
            f"- **Total Impact**: `{cluster.total_impact}` ({cluster.event_count} events)",
            f"- **Forbidden Paths**: `{', '.join(config.forbidden_path_patterns)}`",
        ]
        if triage_hypothesis:
            header_lines.append(f"- **AI Triage Hypothesis (Step 1)**: {triage_hypothesis}")
        header_lines.extend(["", diagnosis.markdown_report])

        criteria = config.flutter_acceptance.get(cluster.cluster_id, [])
        if criteria:
            header_lines.extend(["", "## Kiểm thử nghiệm thu Flutter",
                ("Tạo widget test riêng cho từng yêu cầu với tên chính xác bên dưới. "
                "Dựng trạng thái dữ liệu, cuộn vào viewport và kiểm tra nội dung hiển thị. "
                "Với tiêu chí bố cục, đo khung chữ, clipping và ellipsis ở đúng chiều rộng "
                "hoặc đối chiếu golden. Chỉ tìm nhãn hoặc kiểm tra exception là chưa đủ."),
                *[f"- {name}" for name in criteria]])
        brief_md = "\n".join(header_lines)
        brief_path = artifacts_dir / "brief.md"
        brief_path.write_text(brief_md, encoding="utf-8")

        mapped_files = [loc.resolved_path for loc in diagnosis.locations if loc.resolved_path]
        agent_settings = self._agent_settings or load_agent_settings()
        context_agent_info: dict = {"executed": False}
        context_attempts = []
        used_ctx_agent = ""

        if not config.dry_run and not config.executor_command and agent_settings.enable_agent_execution:
            prompt = build_prepare_context_prompt(brief_path)
            candidates = [
                c for c in resolve_step_agents("prepare_context", prompt, brief_path, settings=agent_settings)
                if c.installed
            ]
            repo_dir = Path(config.repository_path).expanduser().resolve()
            ansi_re = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
            for cand in candidates:
                prof = agent_settings.profiles.get(cand.agent_id)
                ctx_timeout = cand.timeout_sec
                started = time.monotonic()
                attempt = {"agent": cand.agent_id, "timeout_sec": ctx_timeout}
                context_attempts.append(attempt)
                try:
                    res = run_agent(
                        cand.command,
                        repo_dir,
                        writable=False,
                        inputs=[brief_path],
                        variables={"CI": "1"},
                        timeout=ctx_timeout,
                        credential_names=prof.credential_env if prof else (),
                        proxy_port=prof.loopback_proxy_port if prof else None,
                        log_path=brief_path.with_name("live.log"),
                    )
                except subprocess.TimeoutExpired as exc:
                    attempt.update(status="timeout", stdout_present=bool(exc.output), stderr_present=bool(exc.stderr))
                    context_agent_info = {
                        "executed": True,
                        "agent": f"{cand.agent_id} ({cand.label})",
                        "exit_code": -1,
                        "timed_out": True,
                        "fallback": True,
                        "error_tail": f"Context agent timeout sau {ctx_timeout}s — dùng bản nháp brief.md để tiếp tục Bước 3.",
                    }
                    continue
                except OSError as exc:
                    attempt["status"] = "launch_error"
                    context_agent_info = {
                        "executed": True,
                        "agent": f"{cand.agent_id} ({cand.label})",
                        "exit_code": -1,
                        "fallback": True,
                        "error_tail": str(exc)[-300:],
                    }
                    continue
                finally:
                    attempt["elapsed_sec"] = round(time.monotonic() - started, 1)
                attempt.update(status="exited", exit_code=res.returncode)
                clean_out = ansi_re.sub("", (res.stdout or "")).strip()
                if res.returncode == 0 and clean_out:
                    discovered: list[str] = []
                    m_files = re.search(r"(?im)^\s*MAPPED_FILES\s*:\s*(.+)$", clean_out)
                    if m_files:
                        raw_list = m_files.group(1).strip()
                        if raw_list.upper() != "NONE":
                            for part in raw_list.split(","):
                                rel = part.strip().strip("`'\"")
                                if not rel:
                                    continue
                                candidate_file = (repo_dir / rel).resolve()
                                if candidate_file.is_relative_to(repo_dir) and candidate_file.is_file():
                                    rel_norm = str(candidate_file.relative_to(repo_dir))
                                    if rel_norm not in discovered:
                                        discovered.append(rel_norm)
                                    if rel_norm not in mapped_files:
                                        mapped_files.append(rel_norm)
                    notes_lines = [
                        ln for ln in clean_out.splitlines()
                        if not re.match(r"(?i)^\s*MAPPED_FILES\s*:", ln)
                    ]
                    notes_text = "\n".join(notes_lines).strip()
                    if notes_text or discovered:
                        extra_section = "\n\n## Khảo sát Ngữ cảnh Mã nguồn (Step 2 Context Agent)\n\n"
                        if discovered:
                            extra_section += "- **File nguồn liên quan đã xác thực**: " + ", ".join(f"`{p}`" for p in discovered) + "\n\n"
                        if notes_text:
                            extra_section += notes_text[:3000] + "\n"
                        brief_path.write_text(brief_md + extra_section, encoding="utf-8")
                    used_ctx_agent = f"{cand.agent_id} ({cand.label})"
                    context_agent_info = {
                        "executed": True,
                        "agent": used_ctx_agent,
                        "exit_code": 0,
                        "discovered_files": discovered,
                    }
                    break
                context_agent_info = {
                    "executed": True,
                    "agent": f"{cand.agent_id} ({cand.label})",
                    "exit_code": res.returncode,
                    "error_tail": ((res.stderr or res.stdout or "").strip())[-300:],
                }

        if context_attempts:
            context_agent_info["attempts"] = context_attempts
        total_locs = max(len(diagnosis.locations), len(mapped_files))
        if used_ctx_agent:
            agent_suffix = f", agent={used_ctx_agent}"
        elif context_agent_info.get("timed_out"):
            agent_suffix = ", fallback brief nháp (context agent timeout)"
        elif context_agent_info.get("fallback"):
            agent_suffix = ", fallback brief nháp (context agent lỗi)"
        else:
            agent_suffix = ""
        return (
            StepResult(
                step_number=2,
                name="Context & Brief Synthesis",
                status=StepStatus.PASSED,
                summary=(
                    f"Đã sinh Execution Brief ({track.value}), ánh xạ được "
                    f"{len(mapped_files)}/{total_locs} file nguồn{agent_suffix}."
                ),
                details={
                    "track": track.value,
                    "brief_path": str(brief_path),
                    "mapped_files": mapped_files,
                    "context_agent": context_agent_info,
                },
            ),
            brief_path,
        )

    # ------------------------------------------------------------------
    # BƯỚC 3: Isolated Execution & Mechanical Checks (+ Self-healing Retry)
    # ------------------------------------------------------------------
    def step_3_execute_and_check(
        self,
        cluster: EventCluster,
        track: AgentTrack,
        config: ConstraintConfig,
        brief_path: Path,
        initial_error: str = "",
        start_attempt: int = 1,
    ) -> StepResult:
        repo_root = Path(config.repository_path).expanduser()
        checks = config.mechanical_checks or detect_default_checks(repo_root)
        agent_settings = self._agent_settings or load_agent_settings()

        initial_candidates = []
        if not config.executor_command:
            initial_candidates = resolve_agents_for_need(
                track.value, brief_path, settings=agent_settings, attempt=start_attempt, previous_error=initial_error
            )
        resolved_first = next((c for c in initial_candidates if c.installed), initial_candidates[0] if initial_candidates else None)

        will_run_executor = bool(
            not config.dry_run
            and (
                config.executor_command
                or (agent_settings.enable_agent_execution and resolved_first and resolved_first.installed)
            )
        )

        attempts_log: list[dict] = []
        max_attempts = (config.max_retries + 1) if will_run_executor else 1
        previous_error = initial_error

        for offset in range(max_attempts):
            attempt = start_attempt + offset
            attempt_entry: dict = {"attempt": attempt, "executor": None, "checks": []}

            exec_candidates: list[tuple[str | None, list[str], str, int]] = []
            if config.executor_command and not config.dry_run:
                exec_candidates = [(None, config.executor_command, "custom_executor", config.check_timeout_sec)]
                agent_label = "custom_executor"
            elif resolved_first and not config.dry_run and agent_settings.enable_agent_execution:
                resolved_list = resolve_agents_for_need(
                    track.value,
                    brief_path,
                    settings=agent_settings,
                    attempt=attempt,
                    previous_error=previous_error,
                )
                installed_list = [r for r in resolved_list if r.installed]
                exec_candidates = [
                    (r.agent_id, r.command, f"{r.agent_id} ({r.label})", r.timeout_sec) for r in installed_list
                ]
                agent_label = (
                    exec_candidates[0][2]
                    if exec_candidates
                    else (resolved_list[0].agent_id if resolved_list else "none")
                )
            else:
                agent_label = f"{resolved_first.agent_id} ({resolved_first.label})" if resolved_first else "none"

            if exec_candidates:
                env = {
                    "CRASHPILOT_BRIEF_PATH": str(brief_path.resolve()),
                    "CRASHPILOT_REPO_PATH": str(repo_root.resolve()),
                    "CRASHPILOT_CLUSTER_ID": cluster.cluster_id,
                    "CRASHPILOT_ATTEMPT": str(attempt),
                    "CRASHPILOT_PREVIOUS_ERROR": previous_error[:2000],
                }
                for cand_id, exec_cmd, cand_label, exec_timeout in exec_candidates:
                    agent_label = cand_label
                    try:
                        profile = agent_settings.profiles.get(cand_id) if cand_id else None
                        exec_res = run_agent(
                            exec_cmd,
                            repo_root,
                            writable=True,
                            inputs=[brief_path],
                            variables=env,
                            timeout=exec_timeout,
                            credential_names=profile.credential_env if profile else (),
                            proxy_port=profile.loopback_proxy_port if profile else None,
                            log_path=brief_path.with_name("live.log"),
                        )
                        attempt_entry["executor"] = {
                            "agent": agent_label,
                            "exit_code": exec_res.returncode,
                            "stdout_tail": exec_res.stdout[-500:],
                            "stderr_tail": exec_res.stderr[-500:],
                        }
                        if exec_res.returncode == 0:
                            break
                    except subprocess.TimeoutExpired:
                        attempt_entry["executor"] = {
                            "agent": agent_label, "exit_code": -1, "timeout_sec": exec_timeout,
                            "stdout_tail": "", "stderr_tail": f"Hết thời gian sau {exec_timeout}s",
                        }
                    except Exception as exc:
                        logger.debug("Executor failed", exc_info=True)
                        attempt_entry["executor"] = {
                            "agent": agent_label,
                            "exit_code": -1,
                            "stdout_tail": "",
                            "stderr_tail": str(exc),
                        }
            else:
                reason = (
                    "dry_run=True"
                    if config.dry_run
                    else ("enable_agent_execution=False" if not agent_settings.enable_agent_execution else "agent chưa cài hoặc tắt")
                )
                attempt_entry["executor"] = {"agent": agent_label, "skipped": True, "reason": reason}

            if not config.dry_run and not exec_candidates:
                return StepResult(step_number=3, name="Isolated Execution & Mechanical Checks",
                                  status=StepStatus.BLOCKED, summary="Live cần executor đã bật và sẵn sàng.",
                                  details={"attempts": [*attempts_log, attempt_entry]})

            # Chạy toàn bộ kiểm tra cơ học thật
            executor = attempt_entry["executor"]
            all_passed = executor.get("exit_code", 0) == 0
            failed_outputs: list[str] = []
            if not all_passed:
                failed_outputs.append(f"Executor exit {executor['exit_code']}: {executor['stderr_tail']}")
            for cmd in checks:
                try:
                    if config.dry_run:
                        res = subprocess.run(cmd, check=False, cwd=repo_root, capture_output=True, text=True, timeout=config.check_timeout_sec)
                    else:
                        res = run_agent(cmd, repo_root, writable=True, inputs=[], variables={}, timeout=config.check_timeout_sec, log_path=brief_path.with_name("live.log"))
                    passed = res.returncode == 0
                    tail = (res.stdout + "\n" + res.stderr).strip()[-600:]
                    if not passed:
                        all_passed = False
                        failed_outputs.append(f"$ {' '.join(cmd)}\n{tail}")
                    attempt_entry["checks"].append(
                        {
                            "cmd": " ".join(cmd),
                            "exit_code": res.returncode,
                            "passed": passed,
                            "output_tail": tail,
                        }
                    )
                except Exception as exc:
                    logger.debug("Mechanical check failed", exc_info=True)
                    all_passed = False
                    failed_outputs.append(f"$ {' '.join(cmd)}\n{exc}")
                    attempt_entry["checks"].append(
                        {"cmd": " ".join(cmd), "exit_code": -1, "passed": False, "output_tail": str(exc)}
                    )

                if cmd[-3:] == ["pub", "get", "--offline"] and not attempt_entry["checks"][-1]["passed"]:
                    last_chk = attempt_entry["checks"][-1]
                    last_out = str(last_chk.get("output_tail") or "")
                    cache_miss = last_chk.get("exit_code") == 69 or "without --offline" in last_out
                    if cache_miss and not config.dry_run:
                        online_cmd = cmd[:-1]
                        try:
                            res_online = run_agent(
                                online_cmd, repo_root, writable=True, inputs=[], variables={}, timeout=config.check_timeout_sec
                            )
                            online_ok = res_online.returncode == 0
                            online_tail = (res_online.stdout + "\n" + res_online.stderr).strip()[-600:]
                            attempt_entry["checks"].append(
                                {
                                    "cmd": " ".join(online_cmd),
                                    "exit_code": res_online.returncode,
                                    "passed": online_ok,
                                    "output_tail": online_tail,
                                }
                            )
                            if online_ok:
                                # Phục hồi trạng thái passed cho bước pub get để tiếp tục chạy dart analyze
                                all_passed = executor.get("exit_code", 0) == 0
                                if failed_outputs and failed_outputs[-1].startswith(f"$ {' '.join(cmd)}"):
                                    failed_outputs.pop()
                                continue
                            failed_outputs.append(f"$ {' '.join(online_cmd)}\n{online_tail}")
                        except Exception as exc:
                            logger.debug("Online package retry failed", exc_info=True)
                            failed_outputs.append(f"$ {' '.join(online_cmd)}\n{exc}")
                            attempt_entry["checks"].append(
                                {"cmd": " ".join(online_cmd), "exit_code": -1, "passed": False, "output_tail": str(exc)}
                            )
                    break

            previous_error = "\n\n".join(failed_outputs)
            attempts_log.append(attempt_entry)
            if all_passed:
                return StepResult(
                    step_number=3,
                    name="Isolated Execution & Mechanical Checks",
                    status=StepStatus.PASSED,
                    summary=f"Đạt {len(checks)}/{len(checks)} kiểm tra cơ học sau {attempt} lượt (agent={agent_label}, dry_run={config.dry_run}).",
                    details={"selected_agent": agent_label, "attempts": attempts_log},
                )

        return StepResult(
            step_number=3,
            name="Isolated Execution & Mechanical Checks",
            status=StepStatus.FAILED,
            summary=f"Lượt {attempt} ({agent_label}): {previous_error[:600]}",
            details={"selected_agent": agent_label, "attempts": attempts_log},
        )

    # ------------------------------------------------------------------
    # BƯỚC 4: Independent Verification & PR Gate
    # ------------------------------------------------------------------
    def step_4_verify_and_pr_gate(
        self,
        cluster: EventCluster,
        track: AgentTrack,
        config: ConstraintConfig,
        branch_name: str | None,
        brief_path: Path,
        step3: StepResult,
        artifacts_dir: Path,
        base_commit: str | None = None,
        attempt_no: int = 1,
        expected_patch_sha256: str | None = None,
    ) -> tuple[StepResult, str, str | None, str]:
        repo_root = Path(config.repository_path).expanduser()
        env_rules = load_environment_rules().for_project(cluster.project_key)
        changed_files: list[str] = []
        diff_stat = ""
        diff_text = ""

        deleted_files: set[str] = set()
        tree = None
        if not config.dry_run or (repo_root / ".git").exists():
            try:
                def git(*args: str, env=None) -> str:
                    return subprocess.check_output(
                        ["git", *args], cwd=repo_root, env=env, stderr=subprocess.PIPE,
                        text=True, errors="replace", timeout=config.check_timeout_sec,
                    )

                head = git("rev-parse", "HEAD").strip()
                if base_commit and (head != base_commit or git("branch", "--show-current").strip() != branch_name):
                    raise ValueError("Executor đã thay đổi HEAD hoặc nhánh của worktree.")
                with tempfile.TemporaryDirectory() as temp:
                    env = None
                    if config.dry_run:
                        env = {
                            **os.environ,
                            "GIT_INDEX_FILE": str(Path(temp) / "index"),
                            "GIT_CONFIG_GLOBAL": "/dev/null",
                            "GIT_CONFIG_NOSYSTEM": "1",
                        }
                        index_path = Path(git("rev-parse", "--path-format=absolute", "--git-path", "index").strip())
                        if index_path.exists():
                            shutil.copyfile(index_path, env["GIT_INDEX_FILE"])
                        else:
                            git("read-tree", head, env=env)
                    git("add", "-A", "--", ".", ":!.local_flutter", ":!.tmp_config", ":!.tmp_home", env=env)
                    for scratch_dir in (".local_flutter", ".tmp_config", ".tmp_home"):
                        subprocess.run(["git", "reset", "-q", "HEAD", "--", scratch_dir], check=False, cwd=repo_root, env=env, capture_output=True)
                    tree = git("write-tree", env=env).strip()
                args = ("--no-ext-diff", "--no-renames", head, tree)
                changed_files = git("diff", "--name-only", "-z", *args).split("\0")[:-1]
                deleted_files = set(git("diff", "--name-only", "--diff-filter=D", "-z", *args).split("\0")[:-1])
                diff_stat = git("diff", "--stat", *args).strip()
                diff_text = subprocess.check_output(["git", "diff", "--binary", "--full-index", "--no-textconv", *args],
                                                    cwd=repo_root, timeout=config.check_timeout_sec).decode("utf-8", "surrogateescape")
            except (subprocess.SubprocessError, ValueError) as exc:
                return StepResult(
                    step_number=4, name="Independent Verification & PR Gate",
                    status=StepStatus.FAILED, summary=f"Không thể xác định bản vá để kiểm định: {exc}",
                ), "VERIFICATION_FAILED", None, ""

        # Kiểm tra vi phạm đường dẫn cấm (hợp nhất từ config + environment_rules.yaml)
        forbidden_pats = set(config.forbidden_path_patterns) | set(
            env_rules.forbidden_path_patterns
        )
        task_text = "\n".join([cluster.title or "", *(ev.body or "" for ev in cluster.events)])
        violations = [
            f for f in changed_files
            if any(forbidden_path(f, pat) for pat in forbidden_pats)
            and not (f in deleted_files and (f in task_text or Path(f).name in task_text))
        ]
        if violations:
            return (
                StepResult(
                    step_number=4,
                    name="Independent Verification & PR Gate",
                    status=StepStatus.BLOCKED,
                    summary=f"Vi phạm ràng buộc bảo mật — chạm vào file cấm: {', '.join(violations)}",
                    details={"violations": violations, "changed_files": changed_files},
                ),
                "BLOCKED",
                None,
                "",
            )

        # Lưu patch riêng của từng Attempt để phục vụ đối chiếu và liên kết PR
        diff_bytes = diff_text.encode("utf-8", errors="surrogateescape")
        patch_sha256 = hashlib.sha256(diff_bytes).hexdigest()[:16] if diff_bytes else None
        if expected_patch_sha256 and patch_sha256 != expected_patch_sha256:
            return StepResult(
                step_number=4, name="Independent Verification & PR Gate", status=StepStatus.BLOCKED,
                summary="Bản vá khác lần thử trước. Hãy chạy lại Bước 3 để kiểm tra thay đổi.",
                details={"patch_sha256": expected_patch_sha256, "changed_files": changed_files},
            ), "BLOCKED", None, ""
        attempt_patch_name: str | None = None
        if diff_bytes:
            att_patch = artifacts_dir / f"attempt_{attempt_no}.patch"
            att_patch.write_bytes(diff_bytes)
            attempt_patch_name = att_patch.name

        # Kiểm định độc lập Giai đoạn 4A (diff rules + independent verify commands)
        verification = run_independent_verification(
            repo_root=repo_root,
            verify_commands=config.verify_commands,
            diff_text=diff_text,
            isolate=not config.dry_run,
            env_rules=env_rules,
            timeout_sec=config.check_timeout_sec,
            project_key=cluster.project_key,
            **({"flutter_acceptance": config.flutter_acceptance[cluster.cluster_id]}
               if config.flutter_acceptance.get(cluster.cluster_id) else {}),
        )
        stage_4a = "PASS" if verification.passed else "FAIL"

        # Rule fail-fast: Lỗi ở bước nào DỪNG NGAY tại bước đó — không chạy bước sau khi bước trước lỗi.
        from app.constrained_runner.runtime_verifier import RuntimeVerifyOutcome
        from app.constrained_runner.verifier import VerifierAgentOutcome

        if not verification.passed:
            runtime_outcome = RuntimeVerifyOutcome(
                executed=False,
                mode=(config.runtime_verifier.mode if config.runtime_verifier else "disabled"),
                passed=True,
                skipped_reason="stopped_at_4a",
            )
            verifier_outcome = VerifierAgentOutcome(
                executed=False,
                agent="none",
                passed=True,
                skipped_reason="stopped_at_4a",
            )
            verification.verifier_agent = verifier_outcome
            stage_4b = "BLOCKED"
            stage_4c = "BLOCKED"
            stopped_at = "4A"
        else:
            # Kiểm định độc lập Giai đoạn 4B (Runtime Verifier — tự khởi chạy App & Fuzzing / CDP)
            runtime_outcome = run_runtime_verifier(
                repo_root=repo_root,
                cfg=config.runtime_verifier,
                artifacts_dir=artifacts_dir,
                live=not config.dry_run,
            )
            runtime_required = bool(config.runtime_verifier and config.runtime_verifier.enabled)
            if runtime_required and not runtime_outcome.executed:
                runtime_outcome.passed = False
            if not runtime_outcome.passed:
                stage_4b = "FAIL"
            elif runtime_outcome.executed:
                stage_4b = "PASS"
            else:
                stage_4b = "SKIP"
            if not runtime_outcome.passed:
                verification.passed = False
                verifier_outcome = VerifierAgentOutcome(
                    executed=False,
                    agent="none",
                    passed=True,
                    skipped_reason="stopped_at_4b",
                )
                verification.verifier_agent = verifier_outcome
                stage_4c = "BLOCKED"
                stopped_at = "4B"
            else:
                # Kiểm định độc lập Giai đoạn 4C (Verifier AI Agent độc lập review git diff)
                verifier_outcome = run_verifier_agent(
                    repo_root=repo_root,
                    brief_path=brief_path,
                    diff_text=diff_text,
                    dry_run=config.dry_run,
                    custom_verifier_command=config.verifier_command,
                    agent_settings=self._agent_settings,
                    timeout_sec=config.check_timeout_sec,
                )
                verification.verifier_agent = verifier_outcome
                stage_4c = ("PASS" if verifier_outcome.passed else "FAIL") if verifier_outcome.executed else "SKIP"
                stopped_at = "4C" if not verifier_outcome.passed else ""
                if not verifier_outcome.passed:
                    verification.passed = False

        evidence = bool(verification.checks or runtime_outcome.executed or verifier_outcome.executed
                        or any(a.get("checks") for a in step3.details.get("attempts", [])))
        runtime_required = bool(config.runtime_verifier and config.runtime_verifier.enabled)
        missing_runtime = runtime_required and (not runtime_outcome.executed or
            (not config.dry_run and runtime_outcome.mode == "web_cdp" and not config.runtime_verifier.start_command))
        missing_merge_check = (not config.dry_run and config.auto_merge and
                               not (verification.checks or runtime_outcome.executed))
        missing_change = (not config.dry_run and not changed_files
                          and any(event.checklist_item for event in cluster.events))
        if verification.passed and (missing_runtime or missing_merge_check or not evidence or missing_change):
            return StepResult(
                step_number=4, name="Independent Verification & PR Gate", status=StepStatus.BLOCKED,
                summary=("Chưa có thay đổi cho mục checklist. Hãy kiểm tra lại Bước 3."
                         if missing_change else "Chưa đủ bằng chứng kiểm định: chưa chạy được kiểm tra bắt buộc."),
                details={"attempt_patch_file": attempt_patch_name, "patch_sha256": patch_sha256,
                         "changed_files": changed_files, "verify_checks": verification.checks,
                         "runtime_verifier": runtime_outcome.model_dump(),
                         "verifier_agent": verifier_outcome.model_dump()},
            ), "VERIFICATION_INSUFFICIENT", None, ""

        if not verification.passed:
            feedback_parts = list(verification.diff_violations)
            for chk in verification.checks:
                if not chk.get("passed"):
                    feedback_parts.append(f"Check failed ({chk.get('cmd')}): {chk.get('output_tail')}")
            if not runtime_outcome.passed:
                if runtime_outcome.executed:
                    feedback_parts.append(
                        f"Runtime Verifier ({runtime_outcome.mode}) FAILED: "
                        f"console_errors={runtime_outcome.console_errors}, "
                        f"page_errors={runtime_outcome.page_errors}, "
                        f"server_errors={runtime_outcome.server_errors} {runtime_outcome.mobile_output[:500]}"
                    )
                else:
                    feedback_parts.append(
                        f"Runtime Verifier ({runtime_outcome.mode}) FAILED: "
                        f"{runtime_outcome.skipped_reason or 'Không thể thực thi kiểm định 4B.'}"
                    )
            if verifier_outcome.executed and not verifier_outcome.passed:
                feedback_parts.append(f"Verifier Agent ({verifier_outcome.agent}): {verifier_outcome.verdict_text}")
            return (
                StepResult(
                    step_number=4,
                    name="Independent Verification & PR Gate",
                    status=StepStatus.FAILED,
                    summary=(
                        f"Dừng tại {stopped_at}: kiểm định độc lập thất bại "
                        f"(4A={stage_4a}, 4B={stage_4b}, 4C={stage_4c})."
                    ),
                    details={
                        "changed_files": changed_files,
                        "diff_violations": verification.diff_violations,
                        "verify_checks": verification.checks,
                        "runtime_verifier": runtime_outcome.model_dump(),
                        "verifier_agent": verifier_outcome.model_dump(),
                        "stage_4a": stage_4a,
                        "stage_4b": stage_4b,
                        "stage_4c": stage_4c,
                        "attempt_patch_file": attempt_patch_name,
                        "patch_sha256": patch_sha256,
                    },
                ),
                "VERIFICATION_FAILED",
                None,
                "\n".join(feedback_parts),
            )

        # Sinh PR body artifact sẵn sàng tạo PR
        verifier_line = (
            f"PASSED by {verifier_outcome.agent}"
            if verifier_outcome.executed
            else f"SKIPPED ({verifier_outcome.skipped_reason or 'disabled'})"
        )
        pr_body = "\n".join(
            [
                f"## [{track.value}] {cluster.title}",
                "",
                f"- **Cluster ID**: `{cluster.cluster_id}`",
                f"- **Sources**: `{', '.join(cluster.sources)}`",
                f"- **Impact**: {cluster.total_impact} ({cluster.event_count} events)",
                f"- **Branch**: `{branch_name or 'N/A'}`",
                f"- **Mechanical Checks**: {step3.summary}",
                f"- **Independent Verification**: PASSED ({len(verification.checks)} check(s)) | Verifier Agent: {verifier_line}",
                "",
                "### Changed Files",
                *([f"- `{f}`" for f in changed_files] if changed_files else ["- _(Không có thay đổi file — dry-run / verify-only)_"]),
                "",
                "### Diff Summary",
                "```text",
                diff_stat or "(no changes)",
                "```",
            ]
        )
        pr_body_path = artifacts_dir / "pr_body.md"
        pr_body_path.write_text(pr_body, encoding="utf-8")

        pr_url: str | None = None
        pr_details: dict = {}
        if changed_files and not config.dry_run and config.auto_create_pr and branch_name:
            pr_title = f"fix(crashpilot): {cluster.title[:65]} [{cluster.cluster_id}]"
            pr_out = commit_push_and_create_pr(
                repo_root=repo_root,
                branch_name=branch_name,
                base_branch=config.base_branch,
                pr_title=pr_title,
                pr_body_path=pr_body_path,
                auto_create_pr=config.auto_create_pr,
                auto_merge=config.auto_merge,
                verified_tree=tree,
                base_commit=base_commit,
            )
            pr_details = pr_out.model_dump()
            pr_url = pr_out.pr_url
            if pr_out.error:
                return (
                    StepResult(
                        step_number=4,
                        name="Independent Verification & PR Gate",
                        status=StepStatus.FAILED,
                        summary=f"Kiểm định đạt chuẩn nhưng bước tạo PR gặp lỗi: {pr_out.error}",
                        details={
                            "changed_files": changed_files,
                            "attempt_patch_file": attempt_patch_name,
                            "patch_sha256": patch_sha256,
                            "pr_body_path": str(pr_body_path),
                            "verify_checks": verification.checks,
                            "runtime_verifier": runtime_outcome.model_dump(),
                            "verifier_agent": verifier_outcome.model_dump(),
                            "stage_4a": stage_4a,
                            "stage_4b": stage_4b,
                            "stage_4c": stage_4c,
                            "pr": pr_details,
                            "delivery": {"base_commit": base_commit, "verified_tree": tree, "base_branch": config.base_branch,
                                         "pr_title": pr_title, "auto_merge": config.auto_merge},
                        },
                    ),
                    "PR_MERGE_FAILED" if pr_out.pr_created else "PR_CREATE_FAILED",
                    pr_url,
                    "",
                )
            if pr_out.auto_merge_requested and not pr_out.merged:
                final_status = "AUTO_MERGE_REQUESTED"
            elif pr_out.merged:
                final_status = "AUTO_MERGED"
            elif pr_out.pr_created:
                final_status = "PR_CREATED"
            elif pr_out.pushed:
                final_status = "PUSHED_BRANCH"
            else:
                final_status = "VERIFIED_READY_FOR_PR"
        elif config.dry_run:
            final_status = "DRY_RUN_VERIFIED"
        else:
            final_status = "VERIFIED_READY_FOR_PR" if changed_files else "VERIFIED_NO_CHANGES"

        if diff_bytes:
            (artifacts_dir / "verified.patch").write_bytes(diff_bytes)

        return (
            StepResult(
                step_number=4,
                name="Independent Verification & PR Gate",
                status=StepStatus.PASSED,
                summary=f"Kiểm định độc lập đạt chuẩn ({final_status}, verifier={verifier_outcome.agent}). PR body: {pr_body_path}",
                details={
                    "changed_files": changed_files,
                    "violations": [],
                    "verify_checks": verification.checks,
                    "runtime_verifier": runtime_outcome.model_dump(),
                    "verifier_agent": verifier_outcome.model_dump(),
                    "stage_4a": stage_4a,
                    "stage_4b": stage_4b,
                    "stage_4c": stage_4c,
                    "attempt_patch_file": attempt_patch_name,
                    "patch_sha256": patch_sha256,
                    "verified_patch_sha256": patch_sha256,
                    "verified_attempt": attempt_no,
                    "pr_body_path": str(pr_body_path),
                    "pr": pr_details,
                    "final_status": final_status,
                },
            ),
            final_status,
            pr_url,
            "",
        )

    def resume_delivery(self, cluster: EventCluster, report: PipelineRunReport, auto_merge: bool) -> PipelineRunReport:
        step = report.steps[-1]
        delivery = dict(step.details["delivery"])
        # Resuming must never expand the merge permission granted during verification.
        delivery["auto_merge"] = auto_merge and delivery["auto_merge"]
        checkout = Path(report.steps[0].details["repo_root"])
        outcome = commit_push_and_create_pr(checkout, report.branch_name, pr_body_path=Path(step.details["pr_body_path"]),
                                            auto_create_pr=True, previous=PrGateOutcome(**step.details["pr"]), **delivery)
        step.details["pr"] = outcome.model_dump()
        report.pr_url = outcome.pr_url
        if outcome.error:
            report.overall_status = "PR_MERGE_FAILED" if outcome.pr_created else "PR_CREATE_FAILED"
            step.summary = outcome.error
        else:
            status = ("AUTO_MERGED" if outcome.merged else "AUTO_MERGE_REQUESTED" if outcome.auto_merge_requested
                      else "PR_CREATED" if outcome.pr_created else "PUSHED_BRANCH")
            report.overall_status = status
            step.details["final_status"] = status
            step.status = StepStatus.PASSED
            step.summary = status
            subprocess.run(["git", "worktree", "remove", str(checkout)], check=False, cwd=report.repository_path, capture_output=True)
            if any(event.checklist_item for event in cluster.events):
                step.details["processing_status"] = status
                report.overall_status = "CHECKLIST_UPDATE_PENDING"
                self._save_report(report)
                return self.finish_checklist(cluster, report)
        return self._save_report(report)

    def refresh_requested_merge(self, report: PipelineRunReport) -> None:
        gh = shutil.which("gh")
        if not gh or not report.pr_url or not report.steps:
            return
        state = observed_pr_state(gh, Path(report.repository_path).expanduser(), report.pr_url)
        if state not in {"MERGED", "CLOSED"}:
            return
        merged = state == "MERGED"
        report.overall_status = "AUTO_MERGED" if merged else "PR_CLOSED"
        step = report.steps[-1]
        step.details.setdefault("pr", {})["merged"] = merged
        step.details["final_status"] = report.overall_status
        step.status = StepStatus.PASSED if merged else StepStatus.BLOCKED
        step.summary = "PR đã được merge." if merged else "PR đã đóng mà chưa merge."
        self._save_report(report)

    def finish_checklist(self, cluster: EventCluster, report: PipelineRunReport) -> PipelineRunReport:
        step = report.steps[-1]
        try:
            for event in cluster.events:
                if event.checklist_item is not None:
                    mark_checklist_done(event.checklist_item, event.body)
        except (OSError, ValueError) as exc:
            report.overall_status = "CHECKLIST_UPDATE_FAILED"
            step.status = StepStatus.FAILED
            step.summary = f"Đã xử lý task nhưng chưa cập nhật được checklist: {exc}"
        else:
            report.overall_status = step.details["processing_status"]
            step.status = StepStatus.PASSED
            step.summary = f"{report.overall_status} — đã đánh dấu hoàn thành trong checklist."
        return self._save_report(report)

    def _write_report(
        self,
        run_id: str,
        cluster: EventCluster,
        track: AgentTrack,
        config: ConstraintConfig,
        branch_name: str | None,
        overall_status: str,
        steps: list[StepResult],
        artifacts_dir: Path,
        current_step: int | None = None,
        current_step_name: str | None = None,
        pr_url: str | None = None,
        task_id: str | None = None,
        verification_rounds: list[dict] | None = None,
    ) -> PipelineRunReport:
        acceptance = dict.fromkeys(config.flutter_acceptance.get(cluster.cluster_id, []), "not_run")
        for step in steps:
            for check in step.details.get("verify_checks", []):
                acceptance.update(check.get("acceptance", {}))
        report = PipelineRunReport(
            flutter_acceptance_results=acceptance,
            run_id=run_id,
            cluster_id=cluster.cluster_id,
            task_id=task_id,
            project_key=cluster.project_key,
            cluster_impact=cluster.total_impact,
            track=track,
            repository_path=config.repository_path,
            branch_name=branch_name,
            pr_url=pr_url,
            dry_run=config.dry_run,
            overall_status=overall_status,
            current_step=current_step,
            current_step_name=current_step_name,
            steps=steps,
            verification_rounds=list(verification_rounds or []),
            artifacts_dir=str(artifacts_dir),
        )
        return self._save_report(report)

    def _save_report(self, report: PipelineRunReport) -> PipelineRunReport:
        artifacts_dir = self.runs_dir / report.run_id
        report_path = artifacts_dir / "report.json"
        # Ghi atomic qua file tạm để Dashboard/API không bao giờ đọc phải JSON dở dang
        tmp_path = artifacts_dir / "report.json.tmp"
        tmp_path.write_text(
            json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp_path.replace(report_path)
        with _REPORT_CACHE_LOCK:
            _REPORT_FILE_CACHE.pop(report_path.resolve(), None)
        if self.on_report:
            self.on_report(report)
        return report

    def _finalize(
        self,
        run_id: str,
        cluster: EventCluster,
        track: AgentTrack,
        config: ConstraintConfig,
        branch_name: str | None,
        overall_status: str,
        steps: list[StepResult],
        artifacts_dir: Path,
        pr_url: str | None = None,
        task_id: str | None = None,
        verification_rounds: list[dict] | None = None,
    ) -> PipelineRunReport:
        # Giữ lại worktree và branch cho các trạng thái cần retry/kiểm định hoặc đã sẵn sàng PR.
        # Mặc định giữ worktree khi fail để cho phép retry từ đúng bước lỗi; chỉ dọn dẹp khi cleanup_on_failure=True.
        keep = {
            "VERIFIED_READY_FOR_PR",
            "CHECKLIST_UPDATE_PENDING",
        }
        if not config.cleanup_on_failure:
            keep.update({
                "FAILED",
                "BLOCKED",
                "VERIFICATION_FAILED",
                "VERIFICATION_INSUFFICIENT",
                "DIFF_CHECK_FAILED",
                "ANALYSIS_FAILED",
                "TESTS_FAILED",
                "PR_CREATE_FAILED",
                "PR_MERGE_FAILED",
            })
        if branch_name and not config.dry_run and overall_status not in keep and steps:
            checkout = (artifacts_dir / "worktree").resolve()
            if (steps[0].details.get("repo_root") == str(checkout)
                    and not steps[-1].details.get("pr", {}).get("timed_out")):
                owner = Path(config.repository_path).expanduser()
                base = steps[0].details.get("base_commit")
                if checkout.exists():
                    subprocess.run(["git", "worktree", "remove", "--force", str(checkout)], check=False,
                                   cwd=owner, capture_output=True, timeout=30)
                if base and not checkout.exists():
                    # Compare-and-delete only an unmodified generated branch.
                    subprocess.run(["git", "update-ref", "-d", f"refs/heads/{branch_name}", base], check=False,
                                   cwd=owner, capture_output=True, timeout=15)
        return self._write_report(
            run_id=run_id,
            cluster=cluster,
            track=track,
            config=config,
            branch_name=branch_name,
            overall_status=overall_status,
            steps=steps,
            artifacts_dir=artifacts_dir,
            current_step=None,
            current_step_name=None,
            pr_url=pr_url,
            task_id=task_id,
            verification_rounds=verification_rounds,
        )

    def list_runs(self) -> list[PipelineRunReport]:
        if not self.runs_dir.exists():
            return []
        reports: list[PipelineRunReport] = []
        for report_file in sorted(self.runs_dir.glob("*/report.json"), reverse=True):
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
                                self._save_report(report)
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
