import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.constrained_runner import ConstrainedFourStepRunner, ConstraintConfig, StepStatus
from app.context_collector import ContextEvent, EventCategory, EventCluster


def _sample_cluster() -> EventCluster:
    return EventCluster(
        cluster_id="cls_test1234",
        root_cause_key="app_one::crash::upload_files_services.dart:3",
        category=EventCategory.CRASH,
        project_key="app_one",
        title=".multipartFileFromPath",
        total_impact=4,
        event_count=1,
        sources=["crashlytics"],
        blame_file="upload_files_services.dart",
        blame_line=3,
        events=[
            ContextEvent(
                event_id="crashlytics:1",
                source="crashlytics",
                category=EventCategory.CRASH,
                project_key="app_one",
                title=".multipartFileFromPath",
                body="UploadFilesService.uploadFiles (upload_files_services.dart:3)",
                blame_file="upload_files_services.dart",
                blame_line=3,
                impact_count=4,
            )
        ],
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "upload_files_services.dart").write_text("line1\nline2\nfinal f = File(p);\nline4\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def test_four_step_pipeline_passes_and_maps_code(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    runner = ConstrainedFourStepRunner(runs_dir=tmp_path / "runs")
    cfg = ConstraintConfig(
        repository_path=str(repo),
        mechanical_checks=[[sys.executable, "-c", "assert 1 + 1 == 2"]],
        dry_run=True,
    )
    report = runner.run(_sample_cluster(), cfg)

    assert report.overall_status == "DRY_RUN_VERIFIED"
    assert len(report.steps) == 4
    assert all(s.status == StepStatus.PASSED for s in report.steps)
    assert (Path(report.artifacts_dir) / "brief.md").exists()
    assert (Path(report.artifacts_dir) / "pr_body.md").exists()
    assert (Path(report.artifacts_dir) / "report.json").exists()
    assert "final f = File(p);" in (Path(report.artifacts_dir) / "brief.md").read_text(encoding="utf-8")


def test_step_1_blocks_when_repo_missing(tmp_path):
    runner = ConstrainedFourStepRunner(runs_dir=tmp_path / "runs")
    cfg = ConstraintConfig(repository_path=str(tmp_path / "does_not_exist"), dry_run=True)
    report = runner.run(_sample_cluster(), cfg)

    assert report.overall_status == "BLOCKED"
    assert len(report.steps) == 1
    assert report.steps[0].status == StepStatus.BLOCKED


def test_step_3_fails_when_mechanical_check_fails(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    runner = ConstrainedFourStepRunner(runs_dir=tmp_path / "runs")
    cfg = ConstraintConfig(
        repository_path=str(repo),
        mechanical_checks=[[sys.executable, "-c", "import sys; sys.exit(1)"]],
        dry_run=True,
    )
    report = runner.run(_sample_cluster(), cfg)

    assert report.overall_status == "FAILED"
    assert len(report.steps) == 3
    assert report.steps[2].status == StepStatus.FAILED


def test_step_4_blocks_forbidden_file_modification(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    # Cố tình tạo file nhạy cảm chưa commit trong repo
    (repo / ".env").write_text("SECRET=123\n", encoding="utf-8")

    runner = ConstrainedFourStepRunner(runs_dir=tmp_path / "runs")
    cfg = ConstraintConfig(
        repository_path=str(repo),
        mechanical_checks=[[sys.executable, "-c", "open('.env', 'a').write('changed')"]],
        dry_run=True,
    )
    report = runner.run(_sample_cluster(), cfg)

    assert report.overall_status == "BLOCKED"
    assert len(report.steps) == 4
    assert report.steps[3].status == StepStatus.BLOCKED
    assert ".env" in report.steps[3].details["violations"]


def test_live_step_progress_written_during_execution(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    runs_dir = tmp_path / "runs"

    # Lệnh kiểm tra ở Bước 3 sẽ đọc chính file report.json đang chạy để xác nhận trạng thái RUNNING ở Bước 3
    probe_code = (
        "import glob, json; "
        f"p = glob.glob('{runs_dir}/*/report.json')[0]; "
        "d = json.load(open(p)); "
        "assert d['overall_status'] == 'RUNNING', d; "
        "assert d['current_step'] == 3, d; "
        "assert d['steps'][-1]['status'] == 'running', d"
    )
    runner = ConstrainedFourStepRunner(runs_dir=runs_dir)
    cfg = ConstraintConfig(
        repository_path=str(repo),
        mechanical_checks=[[sys.executable, "-c", probe_code]],
        dry_run=True,
    )
    report = runner.run(_sample_cluster(), cfg)

    assert report.overall_status == "DRY_RUN_VERIFIED"
    assert report.current_step is None
    assert len(report.steps) == 4
    assert all(s.status == StepStatus.PASSED for s in report.steps)


def test_two_live_clusters_publish_only_their_own_files(tmp_path):
    repo = tmp_path / "repo"
    remote = tmp_path / "origin.git"
    _init_git_repo(repo)
    subprocess.run(["git", "init", "--bare", remote], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", remote], cwd=repo, check=True)
    subprocess.run(["git", "switch", "-c", "developer"], cwd=repo, check=True)
    (repo / "draft.txt").write_text("unfinished")
    subprocess.run(["git", "add", "draft.txt"], cwd=repo, check=True)
    tracked = repo / "upload_files_services.dart"
    tracked.write_text("local edit")
    (repo / "notes").write_text("local notes")
    before = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)
    runner = ConstrainedFourStepRunner(tmp_path / "runs")
    branches = set()
    for cluster_id in ["first", "second"]:
        cluster = _sample_cluster().model_copy(update={"cluster_id": cluster_id})
        cfg = ConstraintConfig(
            repository_path=str(repo), dry_run=False, auto_create_pr=True,
            verify_commands=[[sys.executable, "-c", f"assert open('{cluster_id}').read() == 'fix'"]],
            executor_command=[sys.executable, "-c", f"open('{cluster_id}', 'w').write('fix')"],
        )
        report = runner.run(cluster, cfg)
        assert report.overall_status == "PUSHED_BRANCH"
        branches.add(report.branch_name)
        files = subprocess.check_output(
            ["git", "diff", "--name-only", "main", report.branch_name], cwd=repo, text=True,
        ).splitlines()
        assert files == [cluster_id]
        assert subprocess.check_output(["git", "show", f"{report.branch_name}:{cluster_id}"], cwd=remote) == b"fix"
    assert len(branches) == 2
    assert subprocess.check_output(["git", "branch", "--show-current"], cwd=repo).strip() == b"developer"
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo) == before
    assert tracked.read_text() == "local edit"


@pytest.mark.parametrize("staged", [True, False], ids=["staged", "untracked"])
def test_live_verification_inspects_new_file_content(tmp_path, staged):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    script = "from pathlib import Path\nPath('new.txt').write_text('<<<<<<< HEAD\\n')"
    if staged:
        script += "\nimport subprocess\nsubprocess.run(['git', 'add', 'new.txt'], check=True)"
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=False, auto_create_pr=True,
                           max_retries=0, executor_command=[sys.executable, "-c", script])
    report = ConstrainedFourStepRunner(tmp_path / "runs").run(_sample_cluster(), cfg)
    assert report.overall_status == "VERIFICATION_FAILED"
    assert report.steps[-1].details["diff_violations"]


def test_verifier_cannot_publish_a_later_index(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    verifier = """from pathlib import Path
import subprocess
Path('extra').write_text('late change')
subprocess.run(['git', 'add', 'extra'], check=True)
print('VERDICT: PASS')
"""
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=False, auto_create_pr=True,
                           executor_command=[sys.executable, "-c", "open('fix', 'w').write('ok')"],
                           verifier_command=[sys.executable, "-c", verifier])
    report = ConstrainedFourStepRunner(tmp_path / "runs").run(_sample_cluster(), cfg)
    assert report.overall_status == "VERIFICATION_FAILED"
    assert not report.pr_url
    assert not report.steps[-1].details["verifier_agent"]["passed"]


def test_pr_failure_after_successful_push(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    remote = tmp_path / "github.com" / "origin.git"
    subprocess.run(["git", "init", "--bare", remote], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", remote], cwd=repo, check=True)
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\necho 'PR creation failed' >&2\nexit 1\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=False, auto_create_pr=True,
                           verify_commands=[[sys.executable, "-c", "assert open('fix').read() == 'ok'"]],
                           executor_command=[sys.executable, "-c", "open('fix', 'w').write('ok')"])
    report = ConstrainedFourStepRunner(tmp_path / "runs").run(_sample_cluster(), cfg)
    assert report.overall_status == "PR_CREATE_FAILED"
    step = report.steps[-1]
    assert step.status == StepStatus.FAILED
    assert step.details["pr"]["pushed"] and not step.details["pr"]["pr_created"]
    assert "PR creation failed" in step.details["pr"]["error"]
    assert subprocess.check_output(["git", "show", f"{report.branch_name}:fix"], cwd=remote) == b"ok"


@pytest.mark.parametrize("suffix", [".txt", ".md"])
def test_live_success_marks_only_processed_checkbox(tmp_path, suffix):
    from app.context_collector.queue import EventBufferQueue
    from app.context_collector.sources import FileInputContextSource

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    path = tmp_path / ("tasks" + suffix)
    original = "\r\n# Công việc\r\n- [ ] Sửa lỗi\r\n- [X] Mục cũ\r\n  2. [ ] Sửa lỗi"
    path.write_bytes(original.encode())
    source = FileInputContextSource(path)
    queue = EventBufferQueue(tmp_path / "queue.json")
    queue.save(queue.cluster_events(source.collect()))
    first, second = queue.load()
    runner = ConstrainedFourStepRunner(tmp_path / "runs")
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=False,
                           verify_commands=[[sys.executable, "-c", "open('fixed').close()"]],
                           executor_command=[sys.executable, "-c", "open('fixed', 'w').close()"])
    report = runner.run(second, cfg)
    assert report.overall_status == "VERIFIED_READY_FOR_PR"
    assert path.read_bytes() == original.replace("2. [ ]", "2. [x]").encode()
    remaining, = queue.cluster_events(source.collect())
    assert remaining.cluster_id == first.cluster_id


@pytest.mark.parametrize(("mode", "expected"), [
    ("preview", "DRY_RUN_VERIFIED"),
    ("executor_error", "FAILED"),
    ("verifier_error", "VERIFICATION_FAILED"),
    ("no_executor", "BLOCKED"),
    ("edited", "CHECKLIST_UPDATE_FAILED"),
])
def test_checklist_remains_open_when_not_completed(tmp_path, mode, expected):
    from app.context_collector.queue import EventBufferQueue
    from app.context_collector.sources import FileInputContextSource

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    path = tmp_path / "tasks.md"
    path.write_text("- [ ] Task\n  context\n")
    cluster, = EventBufferQueue().cluster_events(FileInputContextSource(path).collect())
    if mode == "edited":
        path.write_text("- [ ] Task\n  updated context\n")
    before = path.read_bytes()
    executor = [sys.executable, "-c", "raise SystemExit(1)" if mode == "executor_error" else "pass"]
    if mode == "edited":
        executor = [sys.executable, "-c", "open('change.txt', 'w').write('fixed')"]
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=mode == "preview", max_retries=0,
                           executor_command=None if mode == "no_executor" else executor,
                           verify_commands=[[sys.executable, "-c", "raise SystemExit(1)"]] if mode == "verifier_error" else [["git", "diff", "--check"]])
    report = ConstrainedFourStepRunner(tmp_path / "runs").run(cluster, cfg)
    assert report.overall_status == expected
    assert path.read_bytes() == before


def test_preview_writes_only_its_copy(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "local-edit.txt").write_text("unsaved")
    script = "from pathlib import Path\np=Path('local-edit.txt')\nassert p.read_text()=='unsaved'\np.write_text('preview')"
    if sys.platform == "darwin":
        script += f"\ntry: Path({str(repo / 'forbidden')!r}).touch()\nexcept PermissionError: pass\nelse: raise AssertionError('source writable')"
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=True, mechanical_checks=[[sys.executable, "-c", script]])
    report = ConstrainedFourStepRunner(tmp_path / "runs").run(_sample_cluster(), cfg)
    assert report.overall_status == "DRY_RUN_VERIFIED"
    assert (repo / "local-edit.txt").read_text() == "unsaved"
    assert not (repo / "forbidden").exists()


@pytest.mark.parametrize("auto_merge", [False, True])
def test_no_evidence_blocks_delivery(tmp_path, auto_merge):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=False, auto_create_pr=True, auto_merge=auto_merge,
                           executor_command=[sys.executable, "-c", "open('change','w').close()"])
    report = ConstrainedFourStepRunner(tmp_path / "runs").run(_sample_cluster(), cfg)
    assert report.overall_status == "VERIFICATION_INSUFFICIENT"
    assert report.steps[-1].status == StepStatus.BLOCKED
    assert not report.pr_url


@pytest.mark.parametrize(("state", "expected"), [("OPEN", "AUTO_MERGE_REQUESTED"), ("MERGED", "AUTO_MERGED")])
def test_auto_merge_reports_observed_pr_state(tmp_path, monkeypatch, state, expected):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    remote = tmp_path / "github.com" / "local.git"
    subprocess.run(["git", "init", "--bare", remote], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", remote], cwd=repo, check=True)
    gh = tmp_path / "gh"
    gh.write_text(f'#!/bin/sh\ncase "$2" in\ncreate) echo local-pr;;\nmerge) exit 0;;\nview) echo {state};;\nesac\n')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=False, protected_branches=[], auto_merge=True, auto_create_pr=True,
                           executor_command=[sys.executable, "-c", "open('change','w').close()"],
                           verify_commands=[[sys.executable, "-c", "open('change').close()"]])
    report = ConstrainedFourStepRunner(tmp_path / "runs").run(_sample_cluster(), cfg)
    assert report.overall_status == expected
    if state == "OPEN":
        gh.write_text("#!/bin/sh\necho MERGED\n")
        runner = ConstrainedFourStepRunner(tmp_path / "runs")
        runner.refresh_requested_merge(report)
        assert runner.list_runs()[0].overall_status == "AUTO_MERGED"


def test_interrupted_report_recovery_requires_released_run_lock(tmp_path):
    import fcntl

    from app.constrained_runner.models import classify_run_status

    runner = ConstrainedFourStepRunner(tmp_path / "runs")
    report = runner.run(_sample_cluster(), ConstraintConfig(repository_path=str(tmp_path / "missing")))
    report.overall_status = "RUNNING"
    report.steps[-1].status = StepStatus.RUNNING
    runner._save_report(report)
    with (Path(report.artifacts_dir) / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert runner.list_runs()[0].overall_status == "RUNNING"
    recovered, = runner.list_runs()
    assert recovered.overall_status == "INTERRUPTED"
    assert classify_run_status(recovered.overall_status) == "failed"
    assert recovered.steps[-1].status == StepStatus.FAILED
    assert runner.list_runs()[0] == recovered


def test_listing_interrupted_run_preserves_branch_and_worktree(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    runner = ConstrainedFourStepRunner(tmp_path / "runs")
    report = runner.run(_sample_cluster(), ConstraintConfig(repository_path=str(tmp_path / "missing")))
    report.repository_path = str(repo)
    report.dry_run = False
    report.branch_name = "crashpilot/interrupted"
    report.overall_status = "RUNNING"
    report.steps[0].status = StepStatus.RUNNING
    report.steps[0].details["base_commit"] = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    checkout = Path(report.artifacts_dir) / "worktree"
    subprocess.run(["git", "worktree", "add", "-b", report.branch_name, checkout], cwd=repo, check=True)
    pending = checkout / "pending.txt"
    pending.write_text("uncommitted")
    runner._save_report(report)
    assert runner.list_runs()[0].overall_status == "INTERRUPTED"
    assert pending.read_text() == "uncommitted"
    assert subprocess.check_output(["git", "branch", "--show-current"], cwd=checkout, text=True).strip() == report.branch_name


def test_timed_out_pr_create_resumes_verified_commit(tmp_path, monkeypatch):
    from app.constrained_runner import verifier

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    remote = tmp_path / "github.com" / "origin.git"
    subprocess.run(["git", "init", "--bare", remote], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", remote], cwd=repo, check=True)
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\n[ "$GH_PROMPT_DISABLED:$GIT_TERMINAL_PROMPT" = 1:0 ] || exit 1\nexec sleep 10\n')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(verifier, "PUBLISH_TIMEOUT_SEC", 1)
    runner = ConstrainedFourStepRunner(tmp_path / "runs")
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=False, auto_create_pr=True,
                           executor_command=[sys.executable, "-c", "open('fix', 'x').close()"],
                           verify_commands=[["git", "diff", "--check"]])
    cluster = _sample_cluster()
    report = runner.run(cluster, cfg)
    assert report.overall_status == "PR_CREATE_FAILED"
    progress = report.steps[-1].details["pr"]
    assert progress["timed_out"] and progress["pushed"]
    gh.write_text('#!/bin/sh\n[ "$2" = list ] || exit 1\necho existing-pr\n')
    result = runner.resume_delivery(cluster, runner.list_runs()[0], False)
    assert result.overall_status == "PR_CREATED" and result.pr_url == "existing-pr"
    assert result.steps[-1].details["pr"]["commit_sha"] == progress["commit_sha"]


def test_skipped_live_executor_blocks_even_when_checks_pass_and_recovers_legacy_report(tmp_path, monkeypatch):
    from app.constrained_runner import pipeline

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    settings = pipeline.load_agent_settings().model_copy(update={"enable_agent_execution": False})
    monkeypatch.setattr(pipeline, "load_agent_settings", lambda: settings)
    runner = ConstrainedFourStepRunner(tmp_path / "runs")
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=False, mechanical_checks=[["git", "diff", "--check"]])
    report = runner.run(_sample_cluster(), cfg)
    assert report.overall_status == "BLOCKED"
    assert report.steps[-1].details["attempts"][-1]["executor"]["skipped"]
    report.overall_status = "VERIFIED_NO_CHANGES"
    runner._save_report(report)
    assert runner.list_runs()[0].overall_status == "BLOCKED"


def test_protected_branch_and_extra_checks(tmp_path, monkeypatch):
    from app.constrained_runner import pipeline
    from app.hardening.rules_manager import EnvironmentRules

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    runner = ConstrainedFourStepRunner(tmp_path / "runs")
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=False, protected_branches=["crashpilot/*"])
    report = runner.run(_sample_cluster(), cfg)
    assert report.overall_status == "BLOCKED" and len(report.steps) == 1
    cfg.protected_branches = []
    cfg.executor_command = [sys.executable, "-c", "pass"]
    cfg.max_retries = 0
    cfg.cleanup_on_failure = True
    rules = EnvironmentRules(extra_mechanical_checks=[[sys.executable, "-c", "exit(17)"]])
    monkeypatch.setattr(pipeline, "load_environment_rules", lambda: rules)
    report = runner.run(_sample_cluster(), cfg)
    assert report.overall_status == "FAILED"
    assert report.steps[-1].details["attempts"][0]["checks"][0]["exit_code"] == 17
    assert not (Path(report.artifacts_dir) / "worktree").exists()
    assert not subprocess.check_output(["git", "branch", "--list", "crashpilot/*"], cwd=repo)
    for name in [".ENV", "app/.Env.local", "config/KEY.PEM", "src/secrets/a"]:
        assert any(pipeline.forbidden_path(name, rule) for rule in [".env", ".pem", "secrets"])
    assert not pipeline.forbidden_path("app.environment.dart", ".env")


def test_unborn_preview_uses_dirty_baseline_and_installed_dependencies(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    (repo / ".gitignore").write_text("node_modules/\n")
    dependency = repo / "node_modules" / "fixture"
    dependency.parent.mkdir()
    dependency.write_text("original")
    (repo / ".env").write_text("developer draft")
    cfg = ConstraintConfig(repository_path=str(repo), mechanical_checks=[[sys.executable, "-c",
        "from pathlib import Path; p=Path('node_modules/fixture'); assert p.read_text()=='original'; p.write_text('test')"]])
    report = ConstrainedFourStepRunner(tmp_path / "runs").run(_sample_cluster(), cfg)
    assert report.overall_status == "DRY_RUN_VERIFIED"
    assert report.steps[-1].details["changed_files"] == []
    assert dependency.read_text() == "original"


def test_preview_ignores_host_global_gitignore(tmp_path, monkeypatch):
    excludes = tmp_path / "global_ignore"
    excludes.write_text(".gitignore\n")
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(f"[core]\n\texcludesFile = {excludes}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    (repo / ".gitignore").write_text("node_modules/\n")
    dependency = repo / "node_modules" / "fixture"
    dependency.parent.mkdir()
    dependency.write_text("original")

    cfg = ConstraintConfig(repository_path=str(repo), mechanical_checks=[[sys.executable, "-c",
        "from pathlib import Path; p=Path('node_modules/fixture'); assert p.read_text()=='original'; p.write_text('modified')"]])
    report = ConstrainedFourStepRunner(tmp_path / "runs").run(_sample_cluster(), cfg)
    assert report.overall_status == "DRY_RUN_VERIFIED"
    assert report.steps[-1].details["changed_files"] == []
    assert dependency.read_text() == "original"


def test_protected_base_allows_pr_but_never_auto_merges(tmp_path, monkeypatch):
    from app.constrained_runner import pipeline
    from app.constrained_runner.verifier import PrGateOutcome

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    deliveries = []
    def publish(**kwargs):
        deliveries.append(kwargs)
        return PrGateOutcome(pr_created=True, pr_url="test-pr")
    monkeypatch.setattr(pipeline, "commit_push_and_create_pr", publish)
    cfg = ConstraintConfig(repository_path=str(repo), dry_run=False, auto_merge=True, auto_create_pr=True,
                           executor_command=[sys.executable, "-c", "open('change','w').close()"],
                           verify_commands=[["git", "diff", "--check"]])
    report = ConstrainedFourStepRunner(tmp_path / "runs").run(_sample_cluster(), cfg)
    assert report.overall_status == "PR_CREATED"
    assert deliveries[0]["auto_merge"] is False


def test_flutter_resolves_packages_immediately_before_analysis(tmp_path):
    from app.constrained_runner.pipeline import flutter_analysis_checks

    manifest = tmp_path / "pubspec.yaml"
    checks = [["dart", "format", "."], ["dart", "analyze"]]
    manifest.write_text("dependencies: {flutter: {sdk: flutter}}")
    ordered = [checks[0], ["flutter", "pub", "get", "--offline"], checks[1]]
    assert flutter_analysis_checks(tmp_path, checks) == ordered
    assert flutter_analysis_checks(tmp_path, ordered) == ordered
    manifest.write_text("name: pure_dart")
    assert flutter_analysis_checks(tmp_path, checks) == checks


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS process isolation")
def test_agy_auth_scope_is_private_and_sdk_uses_its_own_git(tmp_path, monkeypatch):
    from app.constrained_runner.isolation import isolated_command

    home = tmp_path / "user"
    scope = Path("Library/Application Support/antigravity/credential-user-scope")
    (home / scope).parent.mkdir(parents=True)
    (home / scope).write_text("test-scope")
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "checkout"
    repo.mkdir()
    bins = tmp_path / "bin"
    bins.mkdir()
    monkeypatch.setenv("PATH", str(bins))
    for name in ["agy", "flutter", "dart"]:
        exe = bins / name
        exe.touch(mode=0o755)
    options = {"writable": True, "inputs": [], "variables": {}}
    with isolated_command(["agy"], repo, **options) as (_, env):
        private_scope = Path(env["HOME"]) / scope
        assert not private_scope.exists()  # Interactive credentials must stay outside.
        private_scope.parent.mkdir(parents=True, exist_ok=True)
        private_scope.write_text("updated")
        assert (home / scope).read_text() == "test-scope"
    (repo / ".git").write_text("gitdir: /unused-by-sdk")
    for command in [["flutter", "pub", "get", "--offline"], ["dart", "analyze"]]:
        with isolated_command(command, repo, **options) as (_, env):
            assert "GIT_DIR" not in env
            assert "GIT_WORK_TREE" not in env
            assert env["PUB_CACHE"] == str(home / ".pub-cache")


def test_failed_run_preserves_worktree_and_allows_resume_step(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    runs_dir = tmp_path / "runs"
    runner = ConstrainedFourStepRunner(runs_dir=runs_dir)
    cluster = _sample_cluster()

    # Step 3 intentionally fails on mechanical check
    cfg = ConstraintConfig(
        repository_path=str(repo),
        executor_command=[sys.executable, "-c", "pass"],
        mechanical_checks=[[sys.executable, "-c", "import sys; sys.exit(1)"]],
        dry_run=False,
    )
    report = runner.run(cluster, cfg, task_id="TASK-9999")
    assert report.overall_status in {"FAILED", "BLOCKED"}
    worktree = Path(report.artifacts_dir) / "worktree"
    # Worktree MUST be preserved so the developer or agent can retry from failed step
    assert worktree.is_dir(), "Worktree should not be deleted on failure to allow retry"

    # Resume from step 3 with passing check
    cfg_fixed = ConstraintConfig(
        repository_path=str(repo),
        executor_command=[sys.executable, "-c", "pass"],
        mechanical_checks=[[sys.executable, "-c", "assert 1 + 1 == 2"]],
        dry_run=False,
    )
    resumed = runner.resume_from_step(
        run_id=report.run_id,
        cluster=cluster,
        config=cfg_fixed,
        from_step=3,
        task_id="TASK-9999",
    )
    assert resumed.run_id == report.run_id
    assert resumed.steps[2].status == StepStatus.PASSED


def test_list_runs_cache_hits_and_invalidates_on_file_update(tmp_path, monkeypatch):
    import json

    from app.constrained_runner import report_store

    runs_dir = tmp_path / "runs"
    run_dir = runs_dir / "run_cache_test_1"
    run_dir.mkdir(parents=True)
    report_file = run_dir / "report.json"
    base = {
        "run_id": "run_cache_test_1",
        "cluster_id": "cls_cache",
        "project_key": "demo",
        "track": "bug_fix",
        "repository_path": str(tmp_path),
        "overall_status": "DRY_RUN_VERIFIED",
        "artifacts_dir": str(run_dir),
    }
    report_file.write_text(json.dumps(base), encoding="utf-8")

    runner = ConstrainedFourStepRunner(runs_dir=runs_dir)
    first = runner.list_runs()
    assert len(first) == 1 and first[0].overall_status == "DRY_RUN_VERIFIED"

    # Lần 2 dùng cache (không gọi lại json.loads)
    orig_loads = json.loads
    monkeypatch.setattr(json, "loads", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should hit cache")))
    second = runner.list_runs()
    assert len(second) == 1 and second[0].run_id == "run_cache_test_1"

    # Sửa nội dung & mtime -> cache tự vô hiệu hóa và đọc giá trị mới
    monkeypatch.setattr(json, "loads", orig_loads)
    updated = {**base, "overall_status": "PR_CREATED", "pr_url": "https://github.com/org/repo/pull/1"}
    report_file.write_text(json.dumps(updated), encoding="utf-8")
    third = runner.list_runs()
    assert third[0].overall_status == "PR_CREATED"
    assert third[0].pr_url == "https://github.com/org/repo/pull/1"

    # Cleanup synthetic cache entry
    with report_store._REPORT_CACHE_LOCK:
        report_store._REPORT_FILE_CACHE.pop(report_file.resolve(), None)
