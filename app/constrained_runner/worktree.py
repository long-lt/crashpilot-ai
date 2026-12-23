"""Worktree, preview checkout, forbidden-path and default check helpers."""
from __future__ import annotations

import fnmatch
import hashlib
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

import yaml

from app.constrained_runner.models import PipelineRunReport

logger = logging.getLogger(__name__)


def forbidden_path(name: str, pattern: str) -> bool:
    path = Path(name.casefold())
    rule = pattern.casefold().rstrip("/")
    if not rule:
        return False
    if "/" in rule:
        return path.match(rule) or path.as_posix().startswith(rule + "/")
    if rule == ".env":
        return any(part == rule or part.startswith(".env.") for part in path.parts)
    if rule.startswith("."):
        return any(part == rule or part.endswith(rule) for part in path.parts)
    return any(fnmatch.fnmatchcase(part, rule) or part.startswith(rule + ".") for part in path.parts)


def detect_default_checks(repo_root: Path) -> list[list[str]]:
    """Tự nhận diện lệnh kiểm tra cơ học thật theo loại dự án trong repo."""
    checks: list[list[str]] = []
    if (repo_root / "pubspec.yaml").exists() and shutil.which("dart"):
        checks.append(["dart", "analyze"])
    elif (repo_root / "pyproject.toml").exists():
        venv_pytest = repo_root / ".venv" / "bin" / "pytest"
        if venv_pytest.exists():
            checks.append([str(venv_pytest), "-q"])
        elif shutil.which("pytest"):
            checks.append(["pytest", "-q"])
    elif (repo_root / "package.json").exists() and shutil.which("npm"):
        checks.append(["npm", "test", "--", "--watchAll=false"])
    return checks


def flutter_analysis_checks(worktree: Path, checks: list[list[str]]) -> list[list[str]]:
    """Resolve the post-edit manifest before each Dart analysis in a Flutter worktree."""
    manifest = worktree / "pubspec.yaml"
    if not manifest.is_file():
        return checks
    try:
        spec = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        spec = {}  # A malformed Flutter manifest should still produce a pub diagnosis.
    is_flutter = isinstance(spec, dict) and any(
        isinstance(dep, dict) and dep.get("sdk") == "flutter"
        for section in ("dependencies", "dev_dependencies")
        if isinstance(spec.get(section), dict)
        for dep in spec[section].values()
    )
    if not is_flutter and not (worktree / ".metadata").is_file():
        return checks
    ordered = []
    for cmd in checks:
        if (
            len(cmd) >= 2 and Path(cmd[0]).name == "dart" and cmd[1] == "analyze"
            and (not ordered or ordered[-1][:3] != ["flutter", "pub", "get"])
        ):
            ordered.append(["flutter", "pub", "get", "--offline"])
        ordered.append(cmd)
    return ordered


def bootstrap_flutter_worktree(source_repo: Path, worktree: Path) -> str | None:
    """Khởi tạo .dart_tool/package_config.json cho worktree Flutter/Dart mới để dart analyze không báo lỗi giả."""
    if not (worktree / "pubspec.yaml").is_file():
        return None
    pkg_cfg = worktree / ".dart_tool" / "package_config.json"
    if pkg_cfg.is_file():
        return None

    had_lock = (worktree / "pubspec.lock").is_file()
    lock_tracked = (
        subprocess.run(
            ["git", "ls-files", "--error-unmatch", "pubspec.lock"], check=False,
            cwd=worktree,
            capture_output=True,
        ).returncode
        == 0
    )

    flutter_bin = shutil.which("flutter")
    dart_bin = shutil.which("dart")
    pub_cmds: list[list[str]] = []
    if flutter_bin:
        pub_cmds.extend([[flutter_bin, "pub", "get", "--offline"], [flutter_bin, "pub", "get"]])
    elif dart_bin:
        pub_cmds.extend([[dart_bin, "pub", "get", "--offline"], [dart_bin, "pub", "get"]])

    last_err = ""
    for cmd in pub_cmds:
        try:
            res = subprocess.run(cmd, check=False, cwd=worktree, capture_output=True, text=True, timeout=60)
            if res.returncode == 0 and pkg_cfg.is_file():
                break
            last_err = (res.stderr or res.stdout or "").strip()[-300:]
        except Exception as exc:
            logger.debug("Flutter dependency setup failed", exc_info=True)
            last_err = str(exc)

    if not pkg_cfg.is_file() and (source_repo / ".dart_tool").is_dir():
        shutil.copytree(source_repo / ".dart_tool", worktree / ".dart_tool", dirs_exist_ok=True)

    # Giữ cây Git sạch như ban đầu để tránh làm bẩn diff nếu pub get tự chạm vào pubspec.lock
    if lock_tracked:
        subprocess.run(["git", "checkout", "--", "pubspec.lock"], check=False, cwd=worktree, capture_output=True)
    elif not had_lock and (worktree / "pubspec.lock").is_file():
        ig = subprocess.run(["git", "check-ignore", "-q", "pubspec.lock"], check=False, cwd=worktree).returncode == 0
        if not ig:
            (worktree / "pubspec.lock").unlink(missing_ok=True)

    return None if pkg_cfg.is_file() else (last_err or "Không tạo được .dart_tool/package_config.json")


def copy_preview_checkout(source: Path, target: Path, is_git: bool, runs_dir: Path) -> None:
    """Copy working files (including pending edits) into a disposable independent checkout."""
    if is_git:
        git_env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run(["git", "clone", "--quiet", "--no-local", "--no-checkout", str(source), str(target)],
                       check=True, capture_output=True)
        subprocess.run(["git", "remote", "remove", "origin"], cwd=target, check=True, capture_output=True, timeout=30)

        names = subprocess.check_output(
            ["git", "-c", "core.excludesFile=/dev/null", "ls-files", "-z", "--cached", "--others",
             "--exclude-standard", "--deduplicate"],
            cwd=source,
            env=git_env,
        )
        files = [source / os.fsdecode(name) for name in names.split(b"\0") if name]
        # Node/Dart checks resolve installed packages relative to their working directory.
        for name in ("node_modules", ".dart_tool", "Pods"):
            deps = source / name
            if deps.is_dir():
                files.extend([deps, *deps.rglob("*")])
    else:
        git_env = None
        target.mkdir()
        files = source.rglob("*")
    runs = runs_dir.resolve()
    for path in dict.fromkeys(files):
        if path.is_relative_to(runs) or path.is_relative_to(target.parent):
            continue
        destination = target / path.relative_to(source)
        if path.is_symlink():
            resolved = path.resolve()
            if not resolved.is_relative_to(source):
                raise ValueError(f"Liên kết vượt ngoài repository: {path.relative_to(source)}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.symlink_to(os.path.relpath(target / resolved.relative_to(source), destination.parent))
        elif path.is_file():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
        elif path.is_dir():
            destination.mkdir(parents=True, exist_ok=True)

    if is_git:
        # Establish a private baseline including the developer's uncommitted work.
        subprocess.run(
            ["git", "-c", "core.excludesFile=/dev/null", "add", "-A"],
            cwd=target, env=git_env, check=True, capture_output=True,
        )
        subprocess.run(["git", "-c", "user.name=CrashPilot Preview", "-c", "user.email=preview@localhost",
                        "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "--no-gpg-sign",
                        "-qm", "Preview baseline"], cwd=target, check=True, capture_output=True)


def restore_run_worktree(
    report: PipelineRunReport, folder: Path, worktree: Path, from_step: int,
) -> None:
    """Restore a task worktree from the recorded branch/base commit and optional verified patch."""
    owner = Path(report.repository_path).expanduser()
    branch = report.branch_name
    base = report.steps[0].details.get("base_commit")
    if not branch or not base or not owner.is_dir():
        raise ValueError("Thiếu nhánh hoặc commit cơ sở.")
    details = report.steps[-1].details
    digest = details.get("patch_sha256")
    patch = None
    if digest and from_step == 4:
        filename = details.get("attempt_patch_file") or "verified.patch"
        if not re.fullmatch(r"attempt_[0-9]+[.]patch|verified[.]patch", filename):
            raise ValueError("Tên bản vá không hợp lệ.")
        patch = (folder / filename).read_bytes()
        if hashlib.sha256(patch).hexdigest()[:16] != digest:
            raise ValueError("Mã băm bản vá không khớp.")
    elif from_step == 4:
        raise ValueError("Thiếu bản vá có thể đối chiếu. Hãy chạy lại từ Bước 3.")

    def git(*args, cwd=owner, data=None):
        return subprocess.run(
            ["git", *args], cwd=cwd, input=data, capture_output=True,
            check=True, timeout=60,
        ).stdout.decode().strip()

    exists = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False,
        cwd=owner, timeout=10,
    ).returncode == 0
    if exists:
        if git("rev-parse", f"refs/heads/{branch}") != base:
            raise ValueError("Nhánh tác vụ không còn ở commit cơ sở.")
        # A manually removed directory may still have its Git registration.
        # Only supersede a stale registration for this exact path and branch.
        entries = git("worktree", "list", "--porcelain").split("\n\n")
        registered = any(
            entry.startswith(f"worktree {worktree}\n")
            and f"branch refs/heads/{branch}" in entry.splitlines()
            and not any(line.startswith("locked") for line in entry.splitlines())
            for entry in entries
        )
        options = ["--force"] if registered and not worktree.exists() else []
        git("worktree", "add", *options, str(worktree), branch)
    else:
        git("worktree", "add", "-b", branch, str(worktree), base)
    try:
        if patch:
            git("apply", "--index", "--whitespace=nowarn", "-", cwd=worktree, data=patch)
        bootstrap_error = bootstrap_flutter_worktree(owner, worktree)
        if bootstrap_error:
            raise ValueError(bootstrap_error)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Only remove the newly created checkout, never a pre-existing user's worktree.
        git("worktree", "remove", "--force", str(worktree))
        raise
