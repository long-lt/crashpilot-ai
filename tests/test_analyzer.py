from app.analyzer.source_mapper import build_diagnosis_report, extract_file_line_refs


def test_extract_file_line_refs_real_flutter_format():
    stack = """
Fatal Exception: io.flutter.plugins.firebase.crashlytics.FlutterError
.multipartFileFromPath (io_multipart_file.dart:16)
UploadFilesService.uploadFiles (upload_files_services.dart:45)
PDFAppController.uploadImages (pdf_app_controller.dart:771)
"""
    refs = extract_file_line_refs(stack)
    names_lines = [(r.file_name, r.line_number) for r in refs]
    assert ("io_multipart_file.dart", 16) in names_lines
    assert ("upload_files_services.dart", 45) in names_lines
    assert ("pdf_app_controller.dart", 771) in names_lines


def test_build_diagnosis_report_with_local_repo(tmp_path):
    # Create a real Dart file inside tmp_path
    src_dir = tmp_path / "lib" / "services"
    src_dir.mkdir(parents=True)
    target_file = src_dir / "upload_files_services.dart"
    lines = [f"void line_{i}() {{}}" for i in range(1, 60)]
    lines[44] = "final file = MultipartFile.fromFileSync(path); // line 45"
    target_file.write_text("\n".join(lines), encoding="utf-8")

    report = build_diagnosis_report(
        issue_id="330c2b2c",
        title=".multipartFileFromPath",
        subtitle="PathNotFoundException",
        stack_trace="UploadFilesService.uploadFiles (upload_files_services.dart:45)",
        repository_path=str(tmp_path),
    )

    assert report.repository_available is True
    assert len(report.locations) == 1
    loc = report.locations[0]
    assert loc.resolved_path == str(target_file)
    assert ">>>    45 | final file = MultipartFile.fromFileSync(path);" in loc.snippet


def test_build_diagnosis_report_missing_repo():
    report = build_diagnosis_report(
        issue_id="330c2b2c",
        title=".multipartFileFromPath",
        subtitle="PathNotFoundException",
        stack_trace="UploadFilesService.uploadFiles (upload_files_services.dart:45)",
        repository_path="/Users/YOU/Projects/non-existent-repo",
    )
    assert report.repository_available is False
    assert report.locations[0].snippet is None
    assert "Not found / Not configured yet" in report.markdown_report


def test_source_mapper_rejects_ambiguous_names_globs_and_external_links(tmp_path):
    from app.analyzer.source_mapper import find_file_in_repo
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "private.txt"
    outside.touch()
    (root / "linked.py").symlink_to(outside)
    for sub in ("a", "b"):
        (root / sub).mkdir()
        (root / sub / "duplicate.py").touch()
    for name in ("linked.py", "duplicate.py", "*.py"):
        assert find_file_in_repo(root, name) is None


def test_source_mapper_disambiguates_duplicate_filenames_using_relative_path(tmp_path):
    from app.analyzer.source_mapper import find_file_in_repo

    auth_file = tmp_path / "lib" / "features" / "auth" / "view_model.dart"
    home_file = tmp_path / "lib" / "features" / "home" / "view_model.dart"
    auth_file.parent.mkdir(parents=True)
    home_file.parent.mkdir(parents=True)
    auth_file.write_text("\n".join(f"// line {i}" for i in range(1, 20)), encoding="utf-8")
    home_file.write_text("\n".join(f"// line {i}" for i in range(1, 20)), encoding="utf-8")

    # Basename trần vẫn bị từ chối vì mơ hồ
    assert find_file_in_repo(tmp_path, "view_model.dart") is None
    assert find_file_in_repo(tmp_path, "view_model.dart", relative_hint="package:app/features/auth/view_model.dart") == auth_file
    assert find_file_in_repo(tmp_path, "view_model.dart", relative_hint="../features/auth/view_model.dart") is None

    report = build_diagnosis_report(
        issue_id="dup1",
        title="Null check",
        subtitle=None,
        stack_trace="#0 AuthVM.load (package:app/features/auth/view_model.dart:12:4)",
        repository_path=str(tmp_path),
    )
    assert len(report.locations) == 1
    assert report.locations[0].resolved_path == str(auth_file)
    assert ">>>    12 | // line 12" in (report.locations[0].snippet or "")
