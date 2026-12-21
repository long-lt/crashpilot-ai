"""Kiểm thử toàn diện Giai đoạn 5: Morning Sampling, Phát hiện Antipattern, AI Rule Proposal & Hardening CRUD."""
import json
import sys

from app.constrained_runner.agents import AgentProfile, AgentSettings
from app.hardening import (
    CustomAuditRule,
    DiffRule,
    add_custom_audit_rule,
    add_diff_rule,
    add_extra_mechanical_check,
    add_forbidden_path_pattern,
    delete_environment_rule,
    load_environment_rules,
    propose_rules_with_ai_agent,
    sample_recent_runs,
)


def test_stage5_rules_crud_and_closed_feedback_loop(tmp_path):
    rules_path = tmp_path / "environment_rules.yaml"
    runs_dir = tmp_path / "runs"
    run_folder = runs_dir / "run_cls_demo_1"
    run_folder.mkdir(parents=True)

    # Tạo 1 biên bản chạy bị Verifier từ chối giống hệt tình huống thật (hooks.user_defines + BlendMode.srcIn trên .svg)
    (run_folder / "report.json").write_text(
        json.dumps(
            {
                "run_id": "run_cls_demo_1",
                "project_key": "example_app",
                "cluster_id": "cls_demo",
                "track": "experimental",
                "dry_run": False,
                "overall_status": "VERIFICATION_FAILED",
                "created_at": "2026-11-25T01:00:00Z",
                "steps": [
                    {"step_number": 3, "status": "passed", "details": {"attempts": [{"attempt": 1}, {"attempt": 2}]}},
                    {
                        "step_number": 4,
                        "status": "failed",
                        "details": {
                            "changed_files": ["pubspec.yaml", "lib/home.dart"],
                            "verifier_agent": {
                                "executed": True,
                                "agent": "agy",
                                "passed": False,
                                "verdict_text": (
                                    "VERDICT: FAIL\n1. Bản vá tự ý thêm user_defines cho sqlite3 source: system trong pubspec.yaml.\n"
                                    "2. Áp BlendMode.srcIn sai trên file ic_ngay_le.svg đa lớp."
                                ),
                            },
                        },
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    sampled = sample_recent_runs(runs_dir=runs_dir, env_rules_path=rules_path)
    assert sampled["summary"]["total_sampled"] == 1
    assert sampled["summary"]["verifier_rejected"] == 1
    assert sampled["summary"]["self_healed"] == 0  # Multiple attempts ended in failure.
    prop_ids = {p["id"] for p in sampled["proposals"]}
    assert "no_pubspec_user_defines_override" in prop_ids
    assert "review_svg_srcin_tint" in prop_ids

    # Áp dụng cả 4 loại ràng buộc môi trường
    add_diff_rule(
        DiffRule(
            id="no_pubspec_user_defines_override",
            pattern=r"^\+\s*user_defines\s*:",
            message="Chặn user_defines trong pubspec.yaml",
        ),
        path=rules_path,
    )
    add_custom_audit_rule(
        CustomAuditRule(
            id="review_svg_srcin_tint",
            severity="medium",
            pattern=r"ColorFilter\.mode\([^)]*BlendMode\.srcIn\)",
            extensions=[".dart"],
            description="Kiểm tra SVG tint",
        ),
        path=rules_path,
    )
    add_forbidden_path_pattern("android/key.properties", path=rules_path)
    add_extra_mechanical_check("dart format --output=none .", path=rules_path)

    loaded = load_environment_rules(rules_path)
    assert any(r.id == "no_pubspec_user_defines_override" for r in loaded.forbidden_diff_patterns)
    assert any(r.id == "review_svg_srcin_tint" for r in loaded.custom_audit_rules)
    assert "android/key.properties" in loaded.forbidden_path_patterns
    assert ["dart", "format", "--output=none", "."] in loaded.extra_mechanical_checks

    # Vòng khép kín: sau khi áp dụng, các đề xuất này không còn báo chưa áp dụng nữa
    sampled_after = sample_recent_runs(runs_dir=runs_dir, env_rules_path=rules_path)
    assert sampled_after["proposals"] == []

    # Kiểm tra xóa từng loại luật
    assert delete_environment_rule("diff_rule", "no_pubspec_user_defines_override", path=rules_path)["deleted"] is True
    assert delete_environment_rule("audit_rule", "review_svg_srcin_tint", path=rules_path)["deleted"] is True
    assert delete_environment_rule("forbidden_path", "android/key.properties", path=rules_path)["deleted"] is True
    assert delete_environment_rule("extra_check", 0, path=rules_path)["deleted"] is True


def test_stage5_ai_agent_proposes_valid_regex_rules(tmp_path):
    rules_path = tmp_path / "environment_rules.yaml"
    runs_dir = tmp_path / "runs"
    rdir = runs_dir / "run_flaw_ai"
    rdir.mkdir(parents=True)
    (rdir / "report.json").write_text(
        json.dumps(
            {
                "run_id": "run_flaw_ai",
                "project_key": "demo",
                "cluster_id": "cls_ai",
                "overall_status": "VERIFICATION_FAILED",
                "steps": [
                    {
                        "step_number": 4,
                        "status": "failed",
                        "details": {
                            "changed_files": ["lib/api.dart"],
                            "verifier_agent": {"passed": False, "verdict_text": "VERDICT: FAIL\nHardcoded http:// endpoint"},
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    ai_script = (
        'import json; print(json.dumps(['
        '{"id":"no_insecure_http","kind":"diff_rule","pattern":r"^\\+.*http://(?!127\\.0\\.0\\.1|localhost)",'
        '"message":"Không dùng HTTP không mã hóa","rationale":"Từ run_flaw_ai","source_runs":["run_flaw_ai"]},'
        '{"id":"bad_regex","kind":"diff_rule","pattern":"[unclosed","message":"invalid"}'
        ']))'
    )
    settings = AgentSettings(
        enable_agent_execution=True,
        default_agent="ai_s5",
        routing={"verifier": "ai_s5"},
        profiles={"ai_s5": AgentProfile(label="Stage5AI", binary=sys.executable, args_template=["-c", ai_script])},
    )
    res = propose_rules_with_ai_agent(runs_dir=runs_dir, env_rules_path=rules_path, agent_settings=settings)
    assert res["ai_executed"] is True
    assert res["ai_added_count"] == 1
    assert [p["id"] for p in res["proposals"]] == ["no_insecure_http"]
