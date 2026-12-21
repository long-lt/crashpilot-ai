"""Offline Flutter readiness and per-requirement test evidence."""
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from app.constrained_runner.isolation import run_agent


def sqlite_preflight(source: Path, worktree: Path, log: Path, timeout: int) -> dict | None:
    package_file = worktree / ".dart_tool/package_config.json"
    if not package_file.resolve().is_relative_to(worktree):
        return {"passed": False, "cause": "package_config nằm ngoài worktree"}
    if not package_file.exists():
        return None
    packages = {p["name"] for p in json.loads(package_file.read_text())["packages"]}
    if not {"sqlite3", "flutter_test"} <= packages:
        return None

    # The sqlite3 build hook verifies the cached bytes against its own pinned hash.
    cache = Path(".dart_tool/hooks_runner/shared/sqlite3/build")
    for binary in (source / cache).glob("download-*/*"):
        if (binary.name in {"libsqlite3.dylib", "libsqlite3.so", "sqlite3.dll"}
                and binary.is_file() and binary.resolve().is_relative_to(source)):
            dest = worktree / binary.relative_to(source)
            if dest.resolve().is_relative_to(worktree) and not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(binary, dest)

    with tempfile.TemporaryDirectory(dir=worktree / ".dart_tool") as tmp:
        probe = Path(tmp) / "sqlite_test.dart"
        probe.write_text("""import 'package:flutter_test/flutter_test.dart';
import 'package:sqlite3/sqlite3.dart';
void main() {
  test('CrashPilot SQLite readiness', () {
    final db = sqlite3.openInMemory();
    try {
      expect(db.select('SELECT 1 AS ready').single['ready'], 1);
    } finally {
      db.dispose();
    }
  });
}
""")
        cmd = ["flutter", "test", "--no-pub", "--reporter", "expanded", str(probe)]
        try:
            result = run_agent(cmd, worktree, writable=True, inputs=[], variables={}, timeout=timeout, log_path=log)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            return {"passed": False, "cause": str(exc)}
        tail = (result.stdout + "\n" + result.stderr).strip()
        cause = next((line for line in tail.splitlines() if "Original cause:" in line), tail[-1600:])
        return {"passed": result.returncode == 0, "exit_code": result.returncode, "cause": cause}


def acceptance_results(output: str, required: list[str], failures: dict | None = None) -> dict[str, str]:
    tests = {}
    results = dict.fromkeys(required, "not_run")
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "testStart":
            test = event["test"]
            if test["name"] in results:
                tests[test["id"]] = test["name"]
        elif event.get("type") in {"print", "error"} and failures is not None and event.get("testID") in tests:
            message = str(event.get("message") or event.get("error") or "")
            if event["type"] == "error" or "EXCEPTION CAUGHT" in message:
                failures.setdefault(tests[event["testID"]], message[:1500])
        elif event.get("type") == "testDone" and event.get("testID") in tests:
            name = tests[event["testID"]]
            if results[name] in {"failed", "skipped"}:
                continue
            results[name] = ("skipped" if event.get("skipped") else
                             "passed" if event.get("result") == "success" and not event.get("hidden") else "failed")
    return results
