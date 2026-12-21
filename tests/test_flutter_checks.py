import json
import subprocess

from app.constrained_runner.flutter_checks import acceptance_results, sqlite_preflight


def test_acceptance_requires_completed_unskipped_matching_test():
    events = [
        {"type": "testStart", "test": {"id": i, "name": name}}
        for i, name in enumerate(["pass", "skip", "failure", "unfinished"])
    ]
    events.extend([
        {"type": "testDone", "testID": 0, "result": "success"},
        {"type": "testDone", "testID": 1, "result": "success", "skipped": True},
        {"type": "testDone", "testID": 2, "result": "error"},
    ])
    output = "\n".join(json.dumps(ev) for ev in events)
    expected = {"pass": "passed", "skip": "skipped", "failure": "failed",
                "unfinished": "not_run", "absent": "not_run"}
    assert acceptance_results(output, list(expected)) == expected


def test_preflight_records_offline_failure_and_removes_probe(tmp_path, monkeypatch):
    repo = tmp_path / "worktree"
    dart = repo / ".dart_tool"
    dart.mkdir(parents=True)
    (dart / "package_config.json").write_text(json.dumps({
        "packages": [{"name": "sqlite3"}, {"name": "flutter_test"}]
    }))

    def fail(cmd, worktree, **kwargs):
        assert worktree == repo
        assert "--no-pub" in cmd
        from pathlib import Path
        assert "SELECT 1" in Path(cmd[-1]).read_text()
        return subprocess.CompletedProcess(cmd, 1, "", "Original cause: connection blocked")

    monkeypatch.setattr("app.constrained_runner.flutter_checks.run_agent", fail)
    result = sqlite_preflight(tmp_path / "source", repo, tmp_path / "live.log", 30)
    assert result == {"passed": False, "exit_code": 1, "cause": "Original cause: connection blocked"}
    assert not list(dart.rglob("*.dart"))


def test_reports_distinguish_prior_evidence_from_unverified_retry(tmp_path):
    from app.constrained_runner.models import AgentTrack, ConstraintConfig, StepResult, StepStatus
    from app.constrained_runner.pipeline import ConstrainedFourStepRunner
    from app.context_collector.base import EventCategory, EventCluster

    runner = ConstrainedFourStepRunner(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    cluster = EventCluster(cluster_id="cluster", project_key="project", title="UI",
                           root_cause_key="ui", category=EventCategory.OTHER)
    check = {"acceptance": {"card": "passed", "empty state": "failed"}}
    report = runner._write_report(
        "run", cluster, AgentTrack.BUG_FIX,
        ConstraintConfig(repository_path=str(tmp_path), flutter_acceptance={"cluster": ["card", "empty state"]}),
        "branch", "FAILED", [StepResult(step_number=3, name="executor", status=StepStatus.FAILED,
                                        summary="timeout")], run_dir,
        verification_rounds=[{"attempt": 1, "verify_checks": [check]}],
    )
    saved = json.loads((run_dir / "report.json").read_text())
    assert saved["verification_rounds"][0]["verify_checks"][0] == check
    assert report.flutter_acceptance_results == {"card": "not_run", "empty state": "not_run"}
