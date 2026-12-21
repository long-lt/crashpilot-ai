import asyncio
import json
import subprocess
import sys
from pathlib import Path

from app.constrained_runner import ConstrainedFourStepRunner, ConstraintConfig
from app.context_collector import ContextEvent, EventCategory, EventCluster
from app.context_collector.sources import CodeAuditContextSource
from app.hardening import CustomAuditRule, add_custom_audit_rule
from app.orchestrator import run_autopilot_cycle


def _setup_repo_with_bare_remote(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)

    repo = tmp_path / "app_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(repo), check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=str(repo), check=True)

    (repo / "service.dart").write_text("String load(String p) {\n  return p;\n}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(repo), check=True, capture_output=True)
    return repo, remote


def test_full_end_to_end_branch_fix_verify_and_push(tmp_path):
    repo, remote = _setup_repo_with_bare_remote(tmp_path)

    # Script executor nhỏ mô phỏng CLI Agent sửa file service.dart thật
    fixer = tmp_path / "fixer.py"
    fixer.write_text(
        "from pathlib import Path\n"
        "p = Path('service.dart')\n"
        "p.write_text('String load(String p) {\\n  if (p.isEmpty) return \"\";\\n  return p;\\n}\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "crash.json").write_text(
        json.dumps(
            [
                {
                    "source": "crashlytics",
                    "category": "crash",
                    "project_key": "ta_app",
                    "title": "Service.load empty path",
                    "body": "Service.load (service.dart:2)",
                    "blame_file": "service.dart",
                    "blame_line": 2,
                    "impact_count": 12,
                }
            ]
        ),
        encoding="utf-8",
    )

    projects_yaml = tmp_path / "projects.yaml"
    projects_yaml.write_text(
        f"""
projects:
  - key: ta_app
    name: "TA App"
    firebase_project_id: "ta-internal"
    enabled: true
    console_url: "https://console.firebase.google.com/project/ta-internal/crashlytics"
    repository_path: "{repo}"
    sources:
      - type: inbox_json
        enabled: true
        path: "{inbox}"
    execution:
      auto_run: true
      dry_run: false
      base_branch: "main"
      auto_create_pr: true
      auto_merge: false
      max_clusters_per_cycle: 1
      executor_command: ["{sys.executable}", "{fixer}"]
      mechanical_checks:
        - ["{sys.executable}", "-c", "assert 'if (p.isEmpty)' in open('service.dart').read()"]
      verify_commands:
        - ["{sys.executable}", "-c", "assert 'return p;' in open('service.dart').read()"]
""",
        encoding="utf-8",
    )

    summary = asyncio.run(
        run_autopilot_cycle(
            projects_file=str(projects_yaml),
            skip_browser_sync=True,
            store_path=tmp_path / "clusters.json",
            runs_dir=tmp_path / "runs",
        )
    )

    assert len(summary.runs) == 1
    run = summary.runs[0]
    assert run.overall_status == "PUSHED_BRANCH"
    assert run.branch_name and run.branch_name.startswith("crashpilot/")
    assert all(s.status.value == "passed" for s in run.steps)

    # Xác nhận nhánh crashpilot/... đã được push thật lên bare remote origin.git
    branches = subprocess.run(
        ["git", "branch", "-a"],
        cwd=str(remote),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert run.branch_name in branches


def test_stage4_verifier_blocks_conflict_marker_in_diff(tmp_path):
    repo, _ = _setup_repo_with_bare_remote(tmp_path)
    # Cố tình chèn merge conflict marker vào diff
    (repo / "service.dart").write_text("<<<<<<< HEAD\nString load(String p) { return p; }\n", encoding="utf-8")

    cluster = EventCluster(
        cluster_id="cls_bad_diff",
        root_cause_key="ta_app::crash::service.dart:1",
        category=EventCategory.CRASH,
        project_key="ta_app",
        title="Bad diff test",
        total_impact=2,
        event_count=1,
        sources=["crashlytics"],
        events=[
            ContextEvent(
                event_id="e1",
                source="crashlytics",
                category=EventCategory.CRASH,
                project_key="ta_app",
                title="Bad diff test",
            )
        ],
    )
    runner = ConstrainedFourStepRunner(runs_dir=tmp_path / "runs")
    cfg = ConstraintConfig(
        repository_path=str(repo),
        dry_run=True,
        mechanical_checks=[[sys.executable, "-c", "open('service.dart', 'a').write('<<<<<<< preview\\n')"]],
    )
    report = runner.run(cluster, cfg)
    assert report.overall_status == "VERIFICATION_FAILED"
    assert report.steps[-1].details["diff_violations"]


def test_stage5_environment_hardening_feedback_loop(tmp_path):
    rules_file = tmp_path / "environment_rules.yaml"
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "widget.dart").write_text("void tap() { debugPrint('leak'); }\n", encoding="utf-8")

    # Trước khi thêm luật -> không bắt debugPrint
    src = CodeAuditContextSource(repo_overrides={"app_one": str(repo)}, env_rules_path=rules_file)
    assert len(src.collect()) == 0

    # Giai đoạn 5: thêm luật vĩnh viễn cấm debugPrint
    add_custom_audit_rule(
        CustomAuditRule(id="no_debug_print", severity="medium", pattern=r"\bdebugPrint\(", extensions=[".dart"]),
        path=rules_file,
    )

    # Chu trình sau tự động phát hiện antipattern mới
    findings = src.collect()
    assert len(findings) == 1
    assert "no_debug_print" in findings[0].title


def test_stage4_verifier_agent_triggers_self_healing_loop(tmp_path):
    repo, remote = _setup_repo_with_bare_remote(tmp_path)

    # Executor: lần 1 sửa thiếu comment; lần 2 nhận CRASHPILOT_PREVIOUS_ERROR từ Verifier thì bổ sung đầy đủ
    fixer = tmp_path / "healing_fixer.py"
    fixer.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "prev = os.environ.get('CRASHPILOT_PREVIOUS_ERROR', '')\n"
        "if 'missing_guard_comment' in prev:\n"
        "    Path('service.dart').write_text('// guard_checked\\nString load(String p) { return p.isEmpty ? \"\" : p; }\\n', encoding='utf-8')\n"
        "else:\n"
        "    Path('service.dart').write_text('String load(String p) { return p.isEmpty ? \"\" : p; }\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )

    # Verifier độc lập: đòi phải có '// guard_checked', lần 1 trả VERDICT: FAIL, lần 2 trả VERDICT: PASS
    verifier_script = tmp_path / "independent_verifier.py"
    verifier_script.write_text(
        "from pathlib import Path\n"
        "content = Path('service.dart').read_text(encoding='utf-8')\n"
        "if '// guard_checked' in content:\n"
        "    print('VERDICT: PASS\\nĐã kiểm định đầy đủ.')\n"
        "else:\n"
        "    print('VERDICT: FAIL\\nmissing_guard_comment: cần chú thích kiểm tra null/empty.')\n",
        encoding="utf-8",
    )

    cluster = EventCluster(
        cluster_id="cls_self_heal",
        root_cause_key="ta_app::crash::service.dart:2",
        category=EventCategory.CRASH,
        project_key="ta_app",
        title="Self-healing test",
        total_impact=8,
        event_count=1,
        sources=["crashlytics"],
        events=[
            ContextEvent(
                event_id="e_heal",
                source="crashlytics",
                category=EventCategory.CRASH,
                project_key="ta_app",
                title="Self-healing test",
            )
        ],
    )
    runner = ConstrainedFourStepRunner(runs_dir=tmp_path / "runs")
    cfg = ConstraintConfig(
        repository_path=str(repo),
        dry_run=False,
        auto_create_pr=True,
        max_retries=1,
        executor_command=[sys.executable, str(fixer)],
        verifier_command=[sys.executable, str(verifier_script)],
        mechanical_checks=[[sys.executable, "-c", "pass"]],
    )
    report = runner.run(cluster, cfg)

    assert report.overall_status == "PUSHED_BRANCH"
    assert report.steps[-1].details["verifier_agent"]["passed"] is True
    published = subprocess.check_output(["git", "show", f"{report.branch_name}:service.dart"], cwd=remote, text=True)
    assert "// guard_checked" in published
    assert "// guard_checked" not in (repo / "service.dart").read_text(encoding="utf-8")
