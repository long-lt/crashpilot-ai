"""Kiểm thử thực tế cho bộ lập lịch thức dậy hằng ngày (Crontab & LaunchAgent) và Agent Bước 1-2."""
import plistlib
import sys
from pathlib import Path
from typing import ClassVar

from app.constrained_runner.agents import (
    AgentProfile,
    AgentSettings,
    PipelineAgentAssignment,
    build_collect_triage_prompt,
    build_prepare_context_prompt,
    resolve_step_agents,
)
from app.constrained_runner.models import ConstraintConfig
from app.constrained_runner.pipeline import ConstrainedFourStepRunner
from app.context_collector.base import ContextEvent, EventCategory, EventCluster
from app.wakeup_schedule import (
    apply_wakeup_schedule,
    build_crontab_line,
    build_launchd_plist_bytes,
    get_wakeup_status,
    normalize_daily_time,
    validate_cron_expr,
)


def test_wakeup_config_and_plist_generation(tmp_path):
    hour, minute, norm = normalize_daily_time("7:30")
    assert (hour, minute, norm) == (7, 30, "07:30")
    assert validate_cron_expr("30 7 * * *") == "30 7 * * *"

    cron_line = build_crontab_line("30 7 * * *", action="ensure_server_and_cycle", port=8787, project_dir=tmp_path)
    assert "30 7 * * *" in cron_line
    assert "wakeup-run" in cron_line
    assert "# crashpilot-ai-sync" in cron_line

    plist_raw = build_launchd_plist_bytes(7, 30, action="ensure_server_and_cycle", port=8787, project_dir=tmp_path)
    parsed = plistlib.loads(plist_raw)
    assert parsed["Label"] == "com.crashpilot.wakeup"
    assert parsed["StartCalendarInterval"] == {"Hour": 7, "Minute": 30}
    assert parsed["ProgramArguments"][-1] == "wakeup-run"

    cfg_file = tmp_path / "wakeup.yaml"
    st = apply_wakeup_schedule(
        {"enabled": True, "schedule_mode": "daily", "daily_time": "08:15", "action": "cycle_only"},
        config_path=cfg_file,
        apply_system=False,
    )
    assert st["config"]["daily_time"] == "08:15"
    assert st["config"]["cron_expr"] == "15 8 * * *"
    assert st["config"]["action"] == "cycle_only"
    reloaded = get_wakeup_status(config_path=cfg_file)
    assert reloaded["config"]["daily_time"] == "08:15"


def test_step1_triage_and_step2_context_agents_execute_in_pipeline(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "app_core.py").write_text("def calc():\n    return 41\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    triage_script = (
        "print('TRACK: performance\\nROOT_CAUSE: Cần tối ưu hàm calc trong app_core.py')"
    )
    context_script = (
        "print('MAPPED_FILES: app_core.py, missing_ghost.py\\n- Hàm calc hiện trả về 41 tại dòng 2.')"
    )
    exec_script = (
        "from pathlib import Path; Path('app_core.py').write_text('def calc():\\n    return 42\\n')"
    )
    verify_script = "print('VERDICT: PASS\\nĐã kiểm tra thay đổi chuẩn xác.')"

    settings = AgentSettings(
        enable_agent_execution=True,
        default_agent="triage_py",
        routing={
            "collect_group": "triage_py",
            "prepare_context": "ctx_py",
            "performance": "exec_py",
            "experimental": "exec_py",
            "verifier": "ver_py",
        },
        pipeline_steps={
            "collect_group": [PipelineAgentAssignment(name="triage", agent_id="triage_py", track="collect_group")],
            "prepare_context": [PipelineAgentAssignment(name="ctx", agent_id="ctx_py", track="prepare_context")],
            "agent_execution": [PipelineAgentAssignment(name="perf", agent_id="exec_py", track="performance")],
            "validate_deliver": [PipelineAgentAssignment(name="ver", agent_id="ver_py", track="verifier")],
        },
        profiles={
            "triage_py": AgentProfile(label="TriagePy", binary=sys.executable, args_template=["-c", triage_script]),
            "ctx_py": AgentProfile(label="CtxPy", binary=sys.executable, args_template=["-c", context_script]),
            "exec_py": AgentProfile(label="ExecPy", binary=sys.executable, args_template=["-c", exec_script]),
            "ver_py": AgentProfile(label="VerPy", binary=sys.executable, args_template=["-c", verify_script]),
        },
    )

    dummy_file = tmp_path / "dummy.json"
    dummy_file.write_text("{}", encoding="utf-8")
    assert resolve_step_agents("collect_group", build_collect_triage_prompt(dummy_file), dummy_file, settings=settings)[0].agent_id == "triage_py"
    assert resolve_step_agents("prepare_context", build_prepare_context_prompt(dummy_file), dummy_file, settings=settings)[0].agent_id == "ctx_py"

    ev = ContextEvent(
        event_id="ev_1",
        source="file_input",
        project_key="demo",
        category=EventCategory.OTHER,
        title="Tối ưu hàm calc",
        body="Kiểm tra hiệu năng hàm calc",
    )
    cluster = EventCluster(
        cluster_id="cls_step12",
        project_key="demo",
        category=EventCategory.OTHER,
        root_cause_key="fp_1",
        title="Tối ưu hàm calc",
        sources=["file_input"],
        event_count=1,
        total_impact=1,
        events=[ev],
    )

    runner = ConstrainedFourStepRunner(runs_dir=tmp_path / "runs", agent_settings=settings)
    cfg = ConstraintConfig(
        repository_path=str(repo),
        dry_run=False,
        base_branch="main",
        mechanical_checks=[[sys.executable, "-c", "import app_core; assert app_core.calc() == 42"]],
        verify_commands=[[sys.executable, "-c", "import app_core; assert app_core.calc() == 42"]],
        auto_create_pr=False,
    )
    report = runner.run(cluster, cfg)
    assert report.overall_status == "VERIFIED_READY_FOR_PR"
    assert report.track.value == "performance"
    assert report.steps[0].details["collector_agent"]["executed"] is True
    assert report.steps[0].details["collector_agent"]["recommended_track"] == "performance"
    assert report.steps[1].details["context_agent"]["executed"] is True
    assert report.steps[1].details["context_agent"]["discovered_files"] == ["app_core.py"]
    brief_content = Path(report.steps[1].details["brief_path"]).read_text(encoding="utf-8")
    assert "AI Triage Hypothesis (Step 1)" in brief_content
    assert "Khảo sát Ngữ cảnh Mã nguồn (Step 2 Context Agent)" in brief_content


def test_step1_and_step2_agent_timeout_falls_back_gracefully(tmp_path):
    """Khi Agent Bước 1 hoặc Bước 2 bị TimeoutExpired, pipeline không crash mà fallback an toàn sang Bước 3."""
    import subprocess

    repo = tmp_path / "repo_timeout"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "develop"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "app_core.py").write_text("def calc():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    slow_script = "import time; time.sleep(5)"
    exec_script = "from pathlib import Path; Path('app_core.py').write_text('def calc():\\n    return 2\\n')"
    verify_script = "print('VERDICT: PASS\\nOK')"

    settings = AgentSettings(
        enable_agent_execution=True,
        default_agent="exec_py",
        routing={
            "collect_group": "slow_triage",
            "prepare_context": "slow_ctx",
            "bug_fix": "exec_py",
            "experimental": "exec_py",
            "verifier": "ver_py",
        },
        pipeline_steps={
            "collect_group": [PipelineAgentAssignment(name="triage", agent_id="slow_triage", track="collect_group")],
            "prepare_context": [PipelineAgentAssignment(name="ctx", agent_id="slow_ctx", track="prepare_context")],
            "agent_execution": [PipelineAgentAssignment(name="exp", agent_id="exec_py", track="experimental")],
            "validate_deliver": [PipelineAgentAssignment(name="ver", agent_id="ver_py", track="verifier")],
        },
        profiles={
            "slow_triage": AgentProfile(label="SlowTriage", binary=sys.executable, args_template=["-c", slow_script], timeout_sec=1),
            "slow_ctx": AgentProfile(label="SlowCtx", binary=sys.executable, args_template=["-c", slow_script], timeout_sec=1),
            "exec_py": AgentProfile(label="ExecPy", binary=sys.executable, args_template=["-c", exec_script], timeout_sec=30),
            "ver_py": AgentProfile(label="VerPy", binary=sys.executable, args_template=["-c", verify_script], timeout_sec=30),
        },
    )

    ev = ContextEvent(
        event_id="ev_to",
        source="file_input",
        project_key="demo",
        category=EventCategory.OTHER,
        title="Fix calc timeout fallback",
        body="Cập nhật calc trả về 2",
    )
    cluster = EventCluster(
        cluster_id="cls_timeout",
        project_key="demo",
        category=EventCategory.OTHER,
        root_cause_key="fp_to",
        title="Fix calc timeout fallback",
        sources=["file_input"],
        event_count=1,
        total_impact=1,
        events=[ev],
    )

    runner = ConstrainedFourStepRunner(runs_dir=tmp_path / "runs", agent_settings=settings)
    cfg = ConstraintConfig(
        repository_path=str(repo),
        dry_run=False,
        base_branch="develop",
        mechanical_checks=[[sys.executable, "-c", "import app_core; assert app_core.calc() == 2"]],
        verify_commands=[[sys.executable, "-c", "import app_core; assert app_core.calc() == 2"]],
        auto_create_pr=False,
    )
    report = runner.run(cluster, cfg)
    assert report.overall_status == "VERIFIED_READY_FOR_PR"
    assert report.steps[0].details["collector_agent"]["timed_out"] is True
    assert report.steps[1].status.value == "passed"
    assert report.steps[1].details["context_agent"]["timed_out"] is True
    assert report.steps[1].details["context_agent"]["fallback"] is True
    attempt, = report.steps[1].details["context_agent"]["attempts"]
    assert attempt["status"] == "timeout"
    assert attempt["timeout_sec"] == 1
    assert attempt["elapsed_sec"] >= 0.9
    assert "fallback brief nháp" in report.steps[1].summary


def test_execute_cluster_cli_uses_project_execution_config(monkeypatch, tmp_path):
    """execute_cluster_cli phải nạp base_branch và cấu hình execution từ projects.yaml thay vì hardcode main."""
    import app.config as cfg_mod
    import app.constrained_runner as cr_mod
    import app.context_collector as cc_mod
    from app.main import execute_cluster_cli

    ev = ContextEvent(
        event_id="ev_cli",
        source="file_input",
        project_key="lichviet_app",
        category=EventCategory.OTHER,
        title="Test CLI config",
        body="body",
    )
    cluster = EventCluster(
        cluster_id="cls_cli_cfg",
        project_key="lichviet_app",
        category=EventCategory.OTHER,
        root_cause_key="fp_cli",
        title="Test CLI config",
        sources=["file_input"],
        event_count=1,
        total_impact=1,
        events=[ev],
    )

    captured: dict = {}

    class DummyQueue:
        def get_cluster(self, cid):
            return cluster if cid == "cls_cli_cfg" else None

    class DummyRunner:
        def run(self, cl, config):
            captured["config"] = config

            class DummyReport:
                run_id = "run_dummy"
                cluster_id = cl.cluster_id
                track = type("T", (), {"value": "experimental"})()
                overall_status = "VERIFIED_READY_FOR_PR"
                steps: ClassVar[list] = []
                artifacts_dir = str(tmp_path)

            return DummyReport()

    monkeypatch.setattr(cc_mod, "EventBufferQueue", DummyQueue)
    monkeypatch.setattr(cr_mod, "ConstrainedFourStepRunner", DummyRunner)
    monkeypatch.setattr(
        cfg_mod,
        "load_projects",
        lambda: [
            {
                "key": "lichviet_app",
                "repository_path": str(tmp_path),
                "execution": {
                    "base_branch": "develop",
                    "dry_run": False,
                    "auto_create_pr": False,
                    "auto_merge": False,
                    "runtime_verifier": {"enabled": True, "mode": "flutter_mobile"},
                },
            }
        ],
    )

    execute_cluster_cli("cls_cli_cfg", repo_path=None, apply_changes=True)
    cfg = captured["config"]
    assert cfg.base_branch == "develop"
    assert cfg.dry_run is False
    assert cfg.auto_create_pr is False
    assert cfg.runtime_verifier is not None
    assert cfg.runtime_verifier.enabled is True
    assert cfg.runtime_verifier.mode == "flutter_mobile"
