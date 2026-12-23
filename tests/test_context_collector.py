import json

import pytest

from app.context_collector import (
    ContextCollectorManager,
    ContextEvent,
    ContextSource,
    EventBufferQueue,
    EventCategory,
)
from app.context_collector.sources import CodeAuditContextSource, InboxJsonContextSource


class CustomMemorySource(ContextSource):
    name = "custom_slack"

    def __init__(self, events: list[ContextEvent]):
        self._events = events

    def is_configured(self) -> tuple[bool, str]:
        return True, "ready"

    def collect(self) -> list[ContextEvent]:
        return self._events


def test_pluggable_sources_and_clustering(tmp_path):
    # Tạo inbox file JSON thật (giả lập nguồn Linear đẩy vào)
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir()
    (inbox_dir / "linear.json").write_text(
        json.dumps(
            [
                {
                    "source": "linear",
                    "category": "crash",
                    "project_key": "app_one",
                    "title": "MultipartFile crash",
                    "fingerprint": "app_one::crash::upload_files_services.dart:45",
                    "blame_file": "upload_files_services.dart",
                    "blame_line": 45,
                    "impact_count": 3,
                }
            ]
        ),
        encoding="utf-8",
    )

    # Tạo repo nhỏ có tech debt thật cho CodeAuditContextSource
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "service.dart").write_text(
        "void f() {\n  try {} catch (e) {}\n  // FIXME: handle missing file\n}\n",
        encoding="utf-8",
    )

    queue = EventBufferQueue(store_path=tmp_path / "clusters.json")
    mgr = ContextCollectorManager(queue=queue)
    mgr.register(
        CustomMemorySource(
            [
                ContextEvent(
                    event_id="slack:1",
                    source="custom_slack",
                    category=EventCategory.CRASH,
                    project_key="app_one",
                    title="User báo lỗi upload ảnh",
                    fingerprint="app_one::crash::upload_files_services.dart:45",
                    blame_file="upload_files_services.dart",
                    blame_line=45,
                    impact_count=5,
                )
            ]
        )
    )
    mgr.register(InboxJsonContextSource(inbox_dir=inbox_dir))
    mgr.register(CodeAuditContextSource(repo_overrides={"app_one": str(repo_dir)}))

    res = mgr.collect_all()
    assert all(s.status == "ok" for s in res.statuses)
    # 2 sự kiện cùng fingerprint từ custom_slack + linear phải gom thành 1 cụm với impact = 8
    crash_cluster = next(c for c in res.clusters if c.category == EventCategory.CRASH)
    assert crash_cluster.total_impact == 8
    assert crash_cluster.event_count == 2
    assert crash_cluster.sources == ["custom_slack", "linear"]

    # Code audit phát hiện empty_catch + FIXME
    debt_clusters = [c for c in res.clusters if c.category == EventCategory.TECH_DEBT]
    assert len(debt_clusters) == 2

    # Đọc lại từ disk khớp dữ liệu đã lưu
    loaded = queue.load()
    assert len(loaded) == len(res.clusters)


def test_unconfigured_source_reported_cleanly(tmp_path):
    queue = EventBufferQueue(store_path=tmp_path / "clusters.json")
    mgr = ContextCollectorManager(queue=queue)
    mgr.register(InboxJsonContextSource(inbox_dir=tmp_path / "missing_inbox"))

    res = mgr.collect_all()
    assert len(res.statuses) == 1
    assert res.statuses[0].status == "unconfigured"
    assert res.total_events == 0


def test_single_file_input_supports_log_csv_and_json(tmp_path):
    from app.context_collector.sources import FileInputContextSource

    # 1. File .log đơn lẻ chứa stack trace Dart -> tự bắt blame_file & blame_line
    log_file = tmp_path / "crash_dump.log"
    log_file.write_text(
        "FlutterError: Null check operator used on a null value\n"
        "#0 LoginController.submit (package:ta_app/login_controller.dart:88:12)\n",
        encoding="utf-8",
    )
    src_log = FileInputContextSource(log_file, source_name="single_log", default_project_key="app_one")
    ok, msg = src_log.is_configured()
    assert ok is True and "file" in msg
    ev_log = src_log.collect()
    assert len(ev_log) == 1
    assert ev_log[0].category == EventCategory.CRASH
    assert ev_log[0].project_key == "app_one"
    assert ev_log[0].blame_file == "login_controller.dart"
    assert ev_log[0].blame_line == 88

    # 2. File .csv đơn lẻ
    csv_file = tmp_path / "bugs.csv"
    csv_file.write_text(
        "title,category,severity,impact_count,blame_file,blame_line\n"
        "Timeout API upload,bug,high,7,upload_service.dart,45\n",
        encoding="utf-8",
    )
    src_csv = FileInputContextSource(csv_file, source_name="single_csv", default_project_key="app_two")
    ev_csv = src_csv.collect()
    assert len(ev_csv) == 1
    assert ev_csv[0].title == "Timeout API upload"
    assert ev_csv[0].impact_count == 7
    assert ev_csv[0].blame_file == "upload_service.dart"
    assert ev_csv[0].blame_line == 45

    # 3. File .json đơn lẻ (object đơn)
    json_file = tmp_path / "single_issue.json"
    json_file.write_text(
        json.dumps({"title": "Slow screen load", "category": "performance", "impact_count": 4}),
        encoding="utf-8",
    )
    src_json = FileInputContextSource(json_file, source_name="single_json", default_project_key="app_one")
    ev_json = src_json.collect()
    assert len(ev_json) == 1
    assert ev_json[0].category == EventCategory.PERFORMANCE
    assert ev_json[0].impact_count == 4


@pytest.mark.parametrize("suffix", [".txt", ".md"])
def test_plain_task_list_from_one_file(tmp_path, suffix):
    path = tmp_path / ("tasks" + suffix)
    path.write_text("Sửa tìm kiếm\n\nSửa đăng nhập\n  Chi tiết lỗi\n#0 Auth.submit (auth.dart:18)\n")
    source = InboxJsonContextSource(path, default_project_key="demo")
    events = source.collect()
    assert [event.title for event in events] == ["Sửa tìm kiếm", "Sửa đăng nhập"]
    assert [event.project_key for event in events] == ["demo", "demo"]
    assert events[0].blame_file is None
    assert (events[1].blame_file, events[1].blame_line) == ("auth.dart", 18)
    assert "Chi tiết lỗi" in events[1].body
    assert events[0].event_id != events[1].event_id
    assert [e.event_id for e in events] == [e.event_id for e in source.collect()]


@pytest.mark.parametrize("suffix", [".txt", ".md"])
def test_checklist_from_directory(tmp_path, suffix):
    path = tmp_path / ("tasks" + suffix)
    path.write_text(
        "# Việc cần làm\nCác mục tuần này\n- [ ] Sửa API\n  Chi tiết API\n"
        "  ```text\n  - ví dụ trong mã\n  ```\n## Tuần sau\n"
        "* [x] Cập nhật giao diện\n1. Viết tài liệu\n[ ] Kiểm tra build\n"
    )
    events = InboxJsonContextSource(tmp_path).collect()
    assert [e.title for e in events] == ["Sửa API", "Viết tài liệu", "Kiểm tra build"]
    assert "Chi tiết API" in events[0].body
    assert "ví dụ trong mã" in events[0].body
    assert events[-1].body == "Kiểm tra build"


def test_empty_checklist_has_no_tasks(tmp_path):
    path = tmp_path / "empty.md"
    path.write_text("# Checklist\n\n- [ ]\n")
    assert InboxJsonContextSource(path).collect() == []


@pytest.mark.parametrize("suffix", [".txt", ".md"])
def test_completed_items_and_their_details_are_skipped(tmp_path, suffix):
    path = tmp_path / ("tasks" + suffix)
    path.write_text(
        "[x] Đã xử lý\n  Mô tả cũ\n"
        "- [ ] Kiểm tra đăng nhập\n  Thử trên web\n"
        "2. [X] Đã sửa lỗi\n#0 Auth.submit (auth.dart:18)\n"
        "[ ] Gửi báo cáo\n"
    )
    events = InboxJsonContextSource(path).collect()
    assert [event.body for event in events] == ["Kiểm tra đăng nhập\n  Thử trên web", "Gửi báo cáo"]


@pytest.mark.parametrize("suffix", [".txt", ".md"])
def test_fully_completed_checklist_returns_no_tasks(tmp_path, suffix):
    path = tmp_path / ("tasks" + suffix)
    path.write_text("# Danh sách\nCác việc hôm nay\n- [x] Sửa API\n* [X] Viết tài liệu\n")
    assert InboxJsonContextSource(path).collect() == []


def test_same_fingerprint_and_event_id_remain_project_scoped(tmp_path):
    queue = EventBufferQueue(tmp_path / "clusters.json")
    events = [ContextEvent(project_key=key, title=key, fingerprint="shared", event_id="same", source="test")
              for key in ("alpha", "beta")]
    clusters = queue.cluster_events(events)
    assert len({c.cluster_id for c in clusters}) == 2
    assert all([e.project_key for e in c.events] == [c.project_key] for c in clusters)
    # Split a mixed snapshot produced by the old collector before it can be used.
    mixed = clusters[0].model_copy(update={"events": events})
    queue.save([mixed])
    assert {c.cluster_id for c in queue.load()} == {c.cluster_id for c in clusters}


def test_source_failure_preserves_last_good_tasks_until_successful_empty_read(tmp_path):
    file = tmp_path / "tasks.json"
    queue = EventBufferQueue(tmp_path / "clusters.json")
    manager = ContextCollectorManager(queue)
    manager.register(InboxJsonContextSource(file))
    file.write_text('[{"source":"linear","title":"Fix login"}]')
    old, = manager.collect_all().clusters
    file.write_text("[")
    failed = manager.collect_all()
    assert failed.statuses[0].status == "error"
    assert failed.clusters == []
    assert queue.get_cluster(old.cluster_id).title == "Fix login"
    file.write_text("[]")
    assert manager.collect_all().statuses[0].status == "ok"
    assert queue.load() == []


def test_file_error_reaches_cycle_exit_code(tmp_path, monkeypatch):
    import sys

    import yaml

    from app import main
    file = tmp_path / "tasks.json"
    file.write_text("[")
    cfg = tmp_path / "projects.yaml"
    cfg.write_text(yaml.safe_dump({"projects": [{"key": "app", "enabled": True,
                   "sources": [{"type": "file", "path": str(file)}]}]}))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRASHPILOT_PROJECTS_FILE", str(cfg))
    monkeypatch.setattr(sys, "argv", ["crashpilot", "cycle", "--skip-browser-sync"])
    with pytest.raises(SystemExit) as stopped:
        main.main()
    assert stopped.value.code == 3


def test_code_audit_respects_gitignore_via_git_ls_files(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    (repo / ".gitignore").write_text("generated/\n", encoding="utf-8")
    gen = repo / "generated" / "auto.dart"
    gen.parent.mkdir()
    gen.write_text("// FIXME: ignored generated file\n", encoding="utf-8")
    app_file = repo / "lib" / "app.dart"
    app_file.parent.mkdir()
    app_file.write_text("// FIXME: real issue in app\n", encoding="utf-8")

    events = CodeAuditContextSource(repo_overrides={"demo": str(repo)}).collect()
    assert [ev.blame_file for ev in events] == ["lib/app.dart"]
