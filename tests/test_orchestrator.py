import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from app.orchestrator import run_autopilot_cycle


def test_end_to_end_orchestrator_cycle_from_projects_yaml(tmp_path):
    # Tạo git repo thật + inbox file thật
    repo = tmp_path / "app_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo), check=True)
    (repo / "home.dart").write_text("void f() {\n  try {} catch (e) {}\n}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "bugs.json").write_text(
        json.dumps(
            [
                {
                    "source": "linear",
                    "category": "bug",
                    "project_key": "demo_app",
                    "title": "Crash on home.dart",
                    "body": "Home.f (home.dart:2)",
                    "blame_file": "home.dart",
                    "blame_line": 2,
                    "impact_count": 5,
                }
            ]
        ),
        encoding="utf-8",
    )

    projects_yaml = tmp_path / "projects.yaml"
    projects_yaml.write_text(
        f"""
projects:
  - key: demo_app
    name: "Demo App"
    firebase_project_id: "demo-id"
    enabled: true
    console_url: "https://console.firebase.google.com/project/demo-id/crashlytics"
    repository_path: "{repo}"
    sources:
      - type: code_audit
        enabled: true
      - type: inbox_json
        enabled: true
        path: "{inbox}"
    execution:
      auto_run: true
      dry_run: true
      max_clusters_per_cycle: 2
      mechanical_checks:
        - ["{sys.executable}", "-c", "assert True"]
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

    assert summary.collection.total_events == 2  # 1 từ inbox_json + 1 từ code_audit
    assert len(summary.collection.clusters) == 2
    assert len(summary.runs) == 2
    assert all(r.overall_status == "DRY_RUN_VERIFIED" for r in summary.runs)
    assert all(len(r.steps) == 4 for r in summary.runs)
    assert (Path(summary.runs[0].artifacts_dir) / "brief.md").exists()
    assert (Path(summary.runs[0].artifacts_dir) / "pr_body.md").exists()

    # Chạy chu trình lần 2 với cùng dữ liệu -> không tạo bản ghi run trùng lặp
    summary2 = asyncio.run(
        run_autopilot_cycle(
            projects_file=str(projects_yaml),
            skip_browser_sync=True,
            store_path=tmp_path / "clusters.json",
            runs_dir=tmp_path / "runs",
        )
    )
    assert len(summary2.runs) == 0


@pytest.mark.parametrize("legacy_preview", [False, True])
def test_missing_repository_recovers_and_dry_run_does_not_skip_live_run(tmp_path, legacy_preview):
    repo = tmp_path / "recovered"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "bug.json").write_text(json.dumps([{"category": "bug", "title": "Crash", "project_key": "demo"}]))
    config_file = tmp_path / "projects.yaml"
    execution = {"dry_run": True, "verify_commands": [["git", "diff", "--check"]], "executor_command": [sys.executable, "-c", "open('fixed', 'w').close()"]}
    project = {"key": "demo", "name": "Demo", "enabled": True, "firebase_project_id": "demo",
               "console_url": "https://example.com", "repository_path": str(repo),
               "sources": [{"type": "inbox_json", "enabled": True, "path": str(inbox)}],
               "execution": execution}

    def cycle():
        config_file.write_text(yaml.safe_dump({"projects": [project]}))
        return asyncio.run(run_autopilot_cycle(projects_file=str(config_file), skip_browser_sync=True,
                                               store_path=tmp_path / "clusters.json", runs_dir=tmp_path / "runs")).runs

    blocked, = cycle()
    assert blocked.steps[0].details["reason"] == "missing_repository"
    assert cycle() == []
    subprocess.run(["git", "init", "-b", "main", repo], check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@local", "commit", "--allow-empty", "-m", "init"],
                   cwd=repo, check=True, capture_output=True)
    preview, = cycle()
    assert preview.overall_status == "DRY_RUN_VERIFIED"
    assert cycle() == []
    if legacy_preview:
        # Older installations recorded successful previews as VERIFIED_NO_CHANGES.
        report_file = Path(preview.artifacts_dir) / "report.json"
        legacy = json.loads(report_file.read_text())
        legacy["overall_status"] = "VERIFIED_NO_CHANGES"
        report_file.write_text(json.dumps(legacy))
    execution["dry_run"] = False
    live, = cycle()
    assert live.overall_status == "VERIFIED_READY_FOR_PR"
    assert live.repository_path == str(repo)
    assert (Path(live.steps[0].details["repo_root"]) / "fixed").exists()
    assert cycle() == []


def test_retry_only_updates_checklist_after_write_error(tmp_path, monkeypatch):
    from app.constrained_runner import pipeline

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", "main", repo], check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@local", "commit", "--allow-empty", "-m", "init"],
                   cwd=repo, check=True, capture_output=True)
    tasks = tmp_path / "tasks.md"
    tasks.write_text("- [ ] Fix login\n")
    executions = []
    original_execute = pipeline.ConstrainedFourStepRunner.step_3_execute_and_check
    def count_execution(*args, **kwargs):
        executions.append(1)
        return original_execute(*args, **kwargs)
    monkeypatch.setattr(pipeline.ConstrainedFourStepRunner, "step_3_execute_and_check", count_execution)
    project = {"key": "demo", "enabled": True, "repository_path": str(repo),
               "sources": [{"type": "file", "path": str(tasks)}],
               "execution": {"dry_run": False, "verify_commands": [["git", "diff", "--check"]], "executor_command": [
                   sys.executable, "-c", "open('fix.txt', 'w').write('fixed')"]}}
    cfg = tmp_path / "projects.yaml"
    cfg.write_text(yaml.safe_dump({"projects": [project]}))

    def cycle():
        return asyncio.run(run_autopilot_cycle(projects_file=str(cfg), skip_browser_sync=True,
                                               store_path=tmp_path / "queue.json", runs_dir=tmp_path / "runs")).runs

    def fail_write(*args):
        raise PermissionError("read only")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "mark_checklist_done", fail_write)
        failed, = cycle()
    assert failed.overall_status == "CHECKLIST_UPDATE_FAILED"
    assert tasks.read_text() == "- [ ] Fix login\n"
    recovered, = cycle()
    assert recovered.run_id == failed.run_id
    assert recovered.overall_status == "VERIFIED_READY_FOR_PR"
    assert tasks.read_text() == "- [x] Fix login\n"
    assert executions == [1]
    assert cycle() == []


def test_scoped_project_and_retry_preserve_other_projects(tmp_path):
    from app.context_collector import EventBufferQueue
    from app.orchestrator import build_collector_from_projects

    projects = []
    for key in ["one", "two"]:
        path = tmp_path / f"{key}.md"
        path.write_text("- [ ] First\n- [ ] Second\n")
        projects.append({"key": key, "enabled": True, "repository_path": str(tmp_path / "missing"),
                         "sources": [{"type": "file", "path": str(path)}]})
    cfg = tmp_path / "projects.yaml"
    cfg.write_text(yaml.safe_dump({"projects": projects}))
    queue_path = tmp_path / "queue.json"
    manager, _ = build_collector_from_projects(projects, queue_path)
    initial = manager.collect_all().clusters
    target = next(c for c in initial if c.project_key == "two" and c.title == "Second")
    def run(**kwargs):
        return asyncio.run(run_autopilot_cycle(str(cfg), store_path=queue_path,
                                               runs_dir=tmp_path / "runs", **kwargs)).runs
    assert {r.project_key for r in run(project_key="one")} == {"one"}
    for _ in range(2):
        retry, = run(project_key="two", cluster_id=target.cluster_id)
        assert (retry.project_key, retry.cluster_id) == ("two", target.cluster_id)
    assert {c.cluster_id for c in EventBufferQueue(queue_path).load()} == {c.cluster_id for c in initial}
    with pytest.raises(ValueError, match="rời hàng đợi"):
        run(project_key="one", cluster_id=target.cluster_id)


def test_file_sources_with_duplicate_labels_both_reach_queue(tmp_path):
    from app.orchestrator import build_collector_from_projects

    projects = []
    for key in ["alpha", "beta"]:
        path = tmp_path / f"{key}.md"
        path.write_text(f"- [ ] Fix {key}")
        projects.append({"key": key, "sources": [{"type": "file", "path": str(path), "name": "Tasks"}]})
    manager, _ = build_collector_from_projects(projects, store_path=tmp_path / "queue.json")
    result = manager.collect_all()
    assert {c.project_key for c in result.clusters} == {"alpha", "beta"}
    assert len(manager.queue.load()) == 2
    assert len(manager.collect_all(only_sources=["Tasks"]).clusters) == 2


def test_respect_schedule_honors_per_project_scan_interval(tmp_path):
    fast_md = tmp_path / "fast.md"
    slow_md = tmp_path / "slow.md"
    fast_md.write_text("- [ ] Fast task\n", encoding="utf-8")
    slow_md.write_text("- [ ] Slow task\n", encoding="utf-8")

    projects = [
        {
            "key": "fast_proj",
            "enabled": True,
            "scan_interval_minutes": 5,
            "repository_path": "",
            "sources": [{"type": "file", "path": str(fast_md)}],
            "execution": {"auto_run": False},
        },
        {
            "key": "slow_proj",
            "enabled": True,
            "scan_interval_minutes": 60,
            "repository_path": "",
            "sources": [{"type": "file", "path": str(slow_md)}],
            "execution": {"auto_run": False},
        },
    ]
    cfg = tmp_path / "projects.yaml"
    cfg.write_text(yaml.safe_dump({"projects": projects}), encoding="utf-8")
    scan_state = tmp_path / "scan_state.json"

    first = asyncio.run(
        run_autopilot_cycle(
            projects_file=str(cfg),
            skip_browser_sync=True,
            store_path=tmp_path / "clusters.json",
            runs_dir=tmp_path / "runs",
            respect_schedule=True,
            scan_state_path=scan_state,
        )
    )
    assert {c.project_key for c in first.collection.clusters} == {"fast_proj", "slow_proj"}

    # Gọi lại ngay lập tức với respect_schedule=True -> cả 2 dự án chưa đến hạn nên được skip
    second = asyncio.run(
        run_autopilot_cycle(
            projects_file=str(cfg),
            skip_browser_sync=True,
            store_path=tmp_path / "clusters.json",
            runs_dir=tmp_path / "runs",
            respect_schedule=True,
            scan_state_path=scan_state,
        )
    )
    assert second.collection.total_events == 0
    assert second.runs == []


def test_consecutive_failure_cooldown_prevents_queue_starvation(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@local", "commit", "--allow-empty", "-m", "init"],
                   cwd=str(repo), check=True, capture_output=True)

    tasks_md = tmp_path / "tasks.md"
    tasks_md.write_text("- [ ] Always fails\n- [ ] Succeeds next\n", encoding="utf-8")

    fixer = tmp_path / "selective_exec.py"
    fixer.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "brief = Path(os.environ['CRASHPILOT_BRIEF_PATH']).read_text(encoding='utf-8')\n"
        "if 'Always fails' in brief:\n"
        "    sys.exit(1)\n"
        "Path('ok.txt').write_text('done', encoding='utf-8')\n",
        encoding="utf-8",
    )

    project = {
        "key": "demo",
        "enabled": True,
        "repository_path": str(repo),
        "sources": [{"type": "file", "path": str(tasks_md)}],
        "execution": {
            "auto_run": True,
            "dry_run": False,
            "base_branch": "main",
            "max_clusters_per_cycle": 1,
            "max_retries": 0,
            "max_consecutive_failures": 2,
            "executor_command": [sys.executable, str(fixer)],
            "verify_commands": [["git", "diff", "--check"]],
        },
    }
    cfg = tmp_path / "projects.yaml"
    cfg.write_text(yaml.safe_dump({"projects": [project]}), encoding="utf-8")

    def run_cycle():
        return asyncio.run(
            run_autopilot_cycle(
                projects_file=str(cfg),
                skip_browser_sync=True,
                store_path=tmp_path / "clusters.json",
                runs_dir=tmp_path / "runs",
            )
        ).runs

    r1, = run_cycle()
    assert r1.overall_status == "FAILED"
    r2, = run_cycle()
    assert r2.overall_status == "FAILED" and r2.cluster_id == r1.cluster_id

    # Lần thứ 3: tác vụ lỗi liên tiếp vào cooldown -> tác vụ thứ 2 được thực thi thành công thay vì bị nghẽn
    r3, = run_cycle()
    assert r3.cluster_id != r1.cluster_id
    assert r3.overall_status == "VERIFIED_READY_FOR_PR"


def test_failed_project_does_not_block_other_projects_in_same_cycle(tmp_path):
    repos = {}
    tasks_files = {}
    for key in ("proj_fail", "proj_ok"):
        repo = tmp_path / key
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@local", "commit", "--allow-empty", "-m", "init"],
                       cwd=str(repo), check=True, capture_output=True)
        repos[key] = repo
        tfile = tmp_path / f"{key}.md"
        tfile.write_text(
            f"- [ ] {key} first\n- [ ] {key} second\n" if key == "proj_fail" else f"- [ ] {key} task\n",
            encoding="utf-8",
        )
        tasks_files[key] = tfile

    fail_exec = tmp_path / "fail_exec.py"
    fail_exec.write_text("import sys; sys.exit(1)\n", encoding="utf-8")
    ok_exec = tmp_path / "ok_exec.py"
    ok_exec.write_text("from pathlib import Path; Path('ok.txt').write_text('done')\n", encoding="utf-8")

    projects = [
        {
            "key": "proj_fail",
            "enabled": True,
            "repository_path": str(repos["proj_fail"]),
            "sources": [{"type": "file", "path": str(tasks_files["proj_fail"])}],
            "execution": {
                "auto_run": True,
                "dry_run": False,
                "base_branch": "main",
                "max_clusters_per_cycle": 5,
                "max_retries": 0,
                "executor_command": [sys.executable, str(fail_exec)],
                "verify_commands": [["git", "diff", "--check"]],
            },
        },
        {
            "key": "proj_ok",
            "enabled": True,
            "repository_path": str(repos["proj_ok"]),
            "sources": [{"type": "file", "path": str(tasks_files["proj_ok"])}],
            "execution": {
                "auto_run": True,
                "dry_run": False,
                "base_branch": "main",
                "max_clusters_per_cycle": 5,
                "max_retries": 0,
                "executor_command": [sys.executable, str(ok_exec)],
                "verify_commands": [["git", "diff", "--check"]],
            },
        },
    ]
    cfg = tmp_path / "projects.yaml"
    cfg.write_text(yaml.safe_dump({"projects": projects}), encoding="utf-8")

    summary = asyncio.run(
        run_autopilot_cycle(
            projects_file=str(cfg),
            skip_browser_sync=True,
            store_path=tmp_path / "clusters.json",
            runs_dir=tmp_path / "runs",
        )
    )
    by_proj = {}
    for run in summary.runs:
        by_proj.setdefault(run.project_key, []).append(run)
    # proj_fail dừng ở tác vụ đầu tiên (không chạy tác vụ thứ 2), trong khi proj_ok vẫn chạy thành công
    assert [r.overall_status for r in by_proj["proj_fail"]] == ["FAILED"]
    assert [r.overall_status for r in by_proj["proj_ok"]] == ["VERIFIED_READY_FOR_PR"]
