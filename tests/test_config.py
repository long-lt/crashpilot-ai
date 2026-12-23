from app.config import (
    delete_project_config,
    load_all_projects,
    load_projects,
    toggle_project_enabled,
    upsert_project_config,
)


def test_fresh_install_starts_empty_until_first_project_is_saved(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CRASHPILOT_PROJECTS_FILE", raising=False)

    assert load_all_projects() == []
    assert load_projects() == []
    assert not (tmp_path / "config").exists()

    upsert_project_config({"key": "first_project", "enabled": True})
    assert [project["key"] for project in load_projects()] == ["first_project"]


def test_load_projects_filters_disabled(tmp_path):
    config = tmp_path / "projects.yaml"
    config.write_text(
        "projects:\n"
        "  - key: enabled_one\n    enabled: true\n"
        "  - key: disabled_one\n    enabled: false\n",
        encoding="utf-8",
    )
    projects = load_projects(str(config))
    assert [p["key"] for p in projects] == ["enabled_one"]


def test_upsert_toggle_and_delete_project_config(tmp_path):
    cfg = tmp_path / "projects.yaml"

    # Thêm dự án mới (kèm đường dẫn 1 file đầu vào)
    created = upsert_project_config(
        {
            "key": "app_new",
            "name": "New App",
            "firebase_project_id": "fb-new",
            "platform": "flutter",
            "repository_path": "/tmp/my-repo",
            "input_file_path": "/tmp/crash.log",
            "enabled": True,
        },
        path=str(cfg),
    )
    assert created["key"] == "app_new"
    assert any(s.get("type") == "file" and s.get("path") == "/tmp/crash.log" for s in created["sources"])
    assert len(load_projects(str(cfg))) == 1

    # Tắt dự án tức thì
    toggle_project_enabled("app_new", False, path=str(cfg))
    assert len(load_projects(str(cfg))) == 0
    assert len(load_all_projects(str(cfg))) == 1

    # Bật lại & xóa
    toggle_project_enabled("app_new", True, path=str(cfg))
    assert len(load_projects(str(cfg))) == 1
    assert delete_project_config("app_new", path=str(cfg)) is True
    assert len(load_all_projects(str(cfg))) == 0


def test_editing_primary_file_preserves_other_sources_and_metadata(tmp_path):
    from app.config import save_projects_config, upsert_project_config

    path = str(tmp_path / "projects.yaml")
    sources = [{"type": "file", "path": "first.md", "enabled": False, "name": "backlog"},
               {"type": "file", "path": "second.md", "category": "bug"}]
    save_projects_config([{"key": "a", "sources": sources}], path)
    def edit(**changes):
        return upsert_project_config({"key": "a", **changes}, path)["sources"]
    assert edit(name="Renamed") == sources
    assert edit(input_file_path="first.md") == sources
    assert edit(input_file_path="new.md") == [{**sources[0], "path": "new.md"}, sources[1]]
    assert edit(input_file_path="") == sources[1:]


def test_concurrent_config_writes_and_invalid_settings(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    import pytest

    from app.config import load_all_projects, upsert_project_config
    from app.hardening.rules_manager import CustomAuditRule

    path = str(tmp_path / "projects.yaml")
    def save(i):
        upsert_project_config({"key": f"p{i}"}, path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(save, range(8)))
    assert len(load_all_projects(path)) == 8
    for payload in [{"key": "../x"}, {"key": "p1", "console_url": "file:///tmp/a"}]:
        with pytest.raises(ValueError):
            upsert_project_config(payload, path)
    with pytest.raises(ValueError):
        CustomAuditRule(id="invalid", pattern="[")


def test_inspect_git_repository_detects_checked_out_and_all_branches(tmp_path):
    import subprocess

    import pytest

    from app.config import inspect_git_repository, upsert_project_config

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True)
    (repo / "README.md").write_text("# Test\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-b", "develop"], cwd=str(repo), check=True, capture_output=True)

    info = inspect_git_repository(str(repo))
    assert info["repo_exists"] is True
    assert info["is_git"] is True
    assert info["current_branch"] == "develop"
    assert set(info["branches"]) == {"develop", "main"}
    assert info["default_base_branch"] == "develop"

    cfg = str(tmp_path / "projects.yaml")
    saved = upsert_project_config({"key": "my_proj", "repository_path": str(repo)}, path=cfg)
    assert saved["execution"]["base_branch"] == "develop"

    saved_main = upsert_project_config(
        {"key": "my_proj", "repository_path": str(repo), "base_branch": "main"},
        path=cfg,
    )
    assert saved_main["execution"]["base_branch"] == "main"

    with pytest.raises(ValueError, match="không tồn tại"):
        upsert_project_config(
            {"key": "my_proj", "repository_path": str(repo), "base_branch": "non_existent_branch"},
            path=cfg,
        )


def test_inspect_git_repository_cache_hits_and_invalidates_on_new_branch(tmp_path, monkeypatch):
    import subprocess

    from app import config

    repo = tmp_path / "repo_cache"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True)
    (repo / "README.md").write_text("# Cache\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    first = config.inspect_git_repository(str(repo))
    assert first["current_branch"] == "main"
    assert first["branches"] == ["main"]

    # Lần 2 không được gọi lại subprocess.run nhờ cache signature
    orig_run = subprocess.run
    calls = []

    def tracking_run(*args, **kwargs):
        calls.append(args[0])
        return orig_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", tracking_run)
    second = config.inspect_git_repository(str(repo))
    assert second == first
    assert calls == []

    # Tạo nhánh mới -> signature đổi -> cache tự vô hiệu hóa và đọc được nhánh mới
    monkeypatch.setattr(subprocess, "run", orig_run)
    orig_run(["git", "checkout", "-b", "feat/cache-test"], cwd=str(repo), check=True, capture_output=True)
    third = config.inspect_git_repository(str(repo))
    assert third["current_branch"] == "feat/cache-test"
    assert set(third["branches"]) == {"main", "feat/cache-test"}
