import pytest

from app.constrained_runner import agents as agents_mod


@pytest.fixture(autouse=True)
def _isolate_agent_settings_config(tmp_path, monkeypatch):
    """Cô lập config/agents.yaml toàn cục trong mọi bài test để tránh gọi nhầm LLM thật hoặc làm lệch state."""
    isolated_agents_yaml = tmp_path / "_isolated_agents.yaml"
    default_settings = agents_mod.AgentSettings(enable_agent_execution=False)
    agents_mod.save_agent_settings(default_settings, isolated_agents_yaml)
    monkeypatch.setattr(agents_mod, "DEFAULT_AGENTS_CONFIG_PATH", isolated_agents_yaml)
    monkeypatch.setenv("CRASHPILOT_DISABLE_MODEL_DISK_CACHE", "1")
