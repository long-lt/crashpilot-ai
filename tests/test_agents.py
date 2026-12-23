from app.constrained_runner.agents import (
    AgentProfile,
    AgentSettings,
    detect_installed_agents,
    load_agent_settings,
    resolve_agent_for_need,
    save_agent_settings,
)


def test_load_and_save_agent_settings(tmp_path):
    cfg_file = tmp_path / "agents.yaml"
    settings = AgentSettings(
        enable_agent_execution=True,
        default_agent="claude",
        routing={
            "bug_fix": "claude",
            "performance": "codex",
            "code_gardening": "gemini",
            "experimental": "opencode",
            "verify_fix": "codex",
        },
        profiles={
            "claude": AgentProfile(label="Claude Code", binary="claude", args_template=["-p", "{prompt}"]),
            "codex": AgentProfile(label="Codex CLI", binary="codex", args_template=["exec", "{prompt}"]),
            "gemini": AgentProfile(label="Gemini CLI", binary="gemini", args_template=["-p", "{prompt}"]),
            "opencode": AgentProfile(label="OpenCode", binary="opencode", args_template=["run", "{prompt}"]),
        },
    )
    save_agent_settings(settings, cfg_file)
    loaded = load_agent_settings(cfg_file)
    assert loaded.enable_agent_execution is True
    assert loaded.routing["performance"] == "codex"
    assert loaded.routing["code_gardening"] == "gemini"


def test_resolve_agent_routing_and_retry_prompt(tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("# Brief", encoding="utf-8")

    settings = AgentSettings(
        enable_agent_execution=True,
        default_agent="claude",
        routing={
            "bug_fix": "claude",
            "performance": "codex",
            "code_gardening": "gemini",
            "experimental": "opencode",
            "verifier": "codex",
            "verify_fix": "claude",
        },
        profiles={
            "claude": AgentProfile(label="Claude Code", binary="claude", args_template=["-p", "{prompt}"]),
            "codex": AgentProfile(label="Codex CLI", binary="codex", args_template=["exec", "{prompt}"]),
            "gemini": AgentProfile(label="Gemini CLI", binary="gemini", args_template=["-p", "{prompt}"]),
            "opencode": AgentProfile(label="OpenCode", binary="opencode", args_template=["run", "{prompt}"]),
            "agy": AgentProfile(label="Antigravity (Agy)", binary="agy", args_template=["-p", "{prompt}"]),
        },
    )
    r_bug = resolve_agent_for_need("bug_fix", brief, settings=settings, attempt=1)
    assert r_bug is not None
    assert r_bug.agent_id == "claude"
    assert str(brief.resolve()) in r_bug.command[-1]

    r_perf = resolve_agent_for_need("performance", brief, settings=settings, attempt=1)
    assert r_perf is not None
    assert r_perf.agent_id == "codex"
    assert r_perf.command[1] == "exec"

    # Attempt 2 -> tự chuyển sang verify_fix và nhúng log lỗi lượt trước
    r_retry = resolve_agent_for_need(
        "code_gardening", brief, settings=settings, attempt=2, previous_error="pytest failed at line 45"
    )
    assert r_retry is not None
    assert r_retry.agent_id == settings.routing["verify_fix"]
    assert "pytest failed at line 45" in r_retry.command[-1]

    detected = detect_installed_agents(load_agent_settings())
    assert len(detected) == 5
    assert "agy" in {a["id"] for a in detected}


def test_agent_boundaries_and_complete_verifier_patch(tmp_path, monkeypatch):
    import sys

    from app.constrained_runner.isolation import run_agent
    from app.constrained_runner.verifier import run_verifier_agent

    repo = tmp_path / "repo"
    repo.mkdir()
    secret = tmp_path / "private.txt"
    secret.write_text("private fixture")
    monkeypatch.setenv("TEST_UNRELATED_TOKEN", "fixture")
    program = f"""
import os
from pathlib import Path
assert "TEST_UNRELATED_TOKEN" not in os.environ
p = Path({str(secret)!r})
for operation in (p.read_text, lambda: p.write_text('bad')):
    try: operation()
    except PermissionError: pass
    else: raise AssertionError('access outside working directory')
Path('allowed').write_text('done')
"""
    result = run_agent([sys.executable, "-c", program], repo, writable=True,
                       inputs=[], variables={}, timeout=10)
    assert result.returncode == 0, result.stderr
    assert secret.read_text() == "private fixture"
    brief = tmp_path / "brief.md"
    brief.write_text("fixture")
    patch = "a" * 250000 + "END"
    check = """import os
from pathlib import Path
data = Path(os.environ['CRASHPILOT_DIFF_PATH']).read_text()
assert len(data) == 250003 and data.endswith('END')
assert 'TEST_UNRELATED_TOKEN' not in os.environ
try: Path('allowed').write_text('bad')
except PermissionError: pass
else: raise AssertionError('verifier write allowed')
print('VERDICT: PASS')
"""
    verdict = run_verifier_agent(repo, brief, patch, False, [sys.executable, "-c", check])
    assert verdict.passed, verdict.verdict_text
    assert (repo / "allowed").read_text() == "done"
    verdict = run_verifier_agent(repo, brief, patch, False, [sys.executable, "-c", "print('Example VERDICT: PASS')"])
    assert not verdict.passed


def test_none_routing_persists_from_pipeline_editor(tmp_path, monkeypatch):
    from app.api import server
    from app.constrained_runner import agents

    initial = agents.load_agent_settings()
    store = tmp_path / "agents.yaml"
    monkeypatch.setattr(agents, "load_agent_settings", lambda: initial)
    monkeypatch.setattr(agents, "DEFAULT_AGENTS_CONFIG_PATH", store)
    monkeypatch.setattr(agents, "save_agent_settings", lambda settings: save_agent_settings(settings, store))
    result = server.update_agent_settings_api({"pipeline_steps": {"agent_execution": [
        {"track": "bug_fix", "agent_id": "none"}]}})
    assert result["routing"]["bug_fix"] == "none"
    assert resolve_agent_for_need("bug_fix", tmp_path / "brief.md", settings=load_agent_settings(store)) is None


def test_fallback_agents_in_pipeline_steps_are_resolved(tmp_path):
    from app.constrained_runner.agents import (
        PipelineAgentAssignment,
        resolve_agents_for_need,
        resolve_verifier_agents,
    )

    brief = tmp_path / "brief.md"
    brief.write_text("# Brief", encoding="utf-8")
    settings = AgentSettings(
        enable_agent_execution=True,
        routing={"bug_fix": "claude", "verifier": "codex"},
        pipeline_steps={
            "agent_execution": [
                PipelineAgentAssignment(name="bug-fix-agent", agent_id="claude", track="bug_fix"),
                PipelineAgentAssignment(name="fallback-exec", agent_id="agy", model="gemini-4-neon-medium", track=None),
            ],
            "validate_deliver": [
                PipelineAgentAssignment(name="verifier-agent", agent_id="codex", track="verifier"),
                PipelineAgentAssignment(name="fallback-verifier", agent_id="claude", track=None),
            ],
        },
    )
    exec_chain = resolve_agents_for_need("bug_fix", brief, settings=settings)
    assert [c.agent_id for c in exec_chain] == ["claude", "agy"]
    assert exec_chain[1].model == "gemini-4-neon-medium"

    ver_chain = resolve_verifier_agents(brief, "diff", settings=settings)
    assert [c.agent_id for c in ver_chain] == ["codex", "claude"]


def test_detect_installed_agents_runs_parallel_and_caches_empty_discovery(monkeypatch):
    import shutil

    from app.constrained_runner import agents

    calls = []

    def fake_profile_query(profile, command, timeout):
        calls.append(profile.binary)
        return type("Res", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(agents, "_profile_query", fake_profile_query)
    agents.AGENT_MODELS_CACHE.pop("empty_cli_test", None)
    agents._AGENT_MODELS_CACHE_EXPIRY.pop("empty_cli_test", None)

    settings = AgentSettings(
        profiles={
            "empty_cli_test": AgentProfile(label="Empty CLI", binary="gemini", args_template=["-p", "{prompt}"]),
        }
    )
    first = detect_installed_agents(settings, probe=False, force_refresh=False)
    second = detect_installed_agents(settings, probe=False, force_refresh=False)
    assert first[0]["available_models"] == []
    assert second[0]["available_models"] == []
    assert len(calls) == 1

    detect_installed_agents(settings, probe=False, force_refresh=True)
    assert len(calls) == 2

    # Clean up synthetic cache entry
    agents.AGENT_MODELS_CACHE.pop("empty_cli_test", None)
    agents._AGENT_MODELS_CACHE_EXPIRY.pop("empty_cli_test", None)


def test_agent_model_disk_cache_roundtrip(tmp_path, monkeypatch):
    from app.constrained_runner import agents

    disk_cache = tmp_path / "agent_models.json"
    monkeypatch.delenv("CRASHPILOT_DISABLE_MODEL_DISK_CACHE", raising=False)
    monkeypatch.setattr(agents, "AGENT_MODELS_DISK_CACHE_PATH", disk_cache)

    agents._save_models_disk_cache("disk_agent", ["model-a", "model-b"], "model-a", 300.0)
    assert disk_cache.is_file()
    loaded = agents._load_models_disk_cache("disk_agent")
    assert loaded == (["model-a", "model-b"], "model-a")
    assert agents._load_models_disk_cache("missing_agent") is None
