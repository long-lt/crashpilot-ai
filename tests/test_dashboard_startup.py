"""Exercise the actual launcher, web server and scheduler with offline Google/cycle stand-ins."""
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import pytest

ROOT = Path(__file__).resolve().parents[1]


def wait_until(probe, process):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        assert process.poll() is None, "Dashboard exited during startup"
        try:
            result = probe()
            if result:
                return result
        except (URLError, TimeoutError):
            pass
        time.sleep(0.05)
    pytest.fail("Timed out waiting for dashboard or background phase")


@pytest.mark.parametrize(("interval", "session_exit"), [(60, 0), (0, 2)])
def test_dashboard_opens_while_initial_work_is_running(tmp_path, interval, session_exit):
    shutil.copy2(ROOT / "run.sh", tmp_path)
    shutil.copytree(ROOT / "app", tmp_path / "app", ignore=shutil.ignore_patterns("__pycache__"))
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.write_text(f"""#!/bin/bash
case "$*" in
  '-m app.main check-session')
    echo check >> calls
    while [[ ! -f release-check ]]; do sleep .05; done
    exit {session_exit} ;;
  '-m app.main cycle '*)
    echo "$*" >> calls
    while [[ ! -f release-cycle ]]; do sleep .05; done
    exit 0 ;;
esac
exec {shlex.quote(sys.executable)} "$@"
""")
    python.chmod(0o755)
    opener = bin_dir / "open"
    opener.write_text('#!/bin/bash\ncurl -fsS "$1/api/health" > opened\n')
    opener.chmod(0o755)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"

    def fetch(route):
        with urlopen(base + route, timeout=1) as response:
            return response.read()

    def status():
        return json.loads(fetch("/api/sync/status"))

    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CRASHPILOT_PORT": str(port),
           "CRASHPILOT_HOST": "127.0.0.1", "CRASHPILOT_NO_OPEN": "",
           "CRASHPILOT_SYNC_INTERVAL_MIN": str(interval)}
    with subprocess.Popen(["./run.sh"], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL) as server:
        try:
            wait_until(lambda: status()["phase"] == "checking_session", server)
            wait_until(lambda: (tmp_path / "opened").exists() and (tmp_path / "opened").stat().st_size, server)
            assert json.loads((tmp_path / "opened").read_text())["status"] == "ok"
            assert b"CrashPilot" in fetch("/")
            assert (tmp_path / "calls").read_text().splitlines() == ["check"]
            (tmp_path / "release-check").touch()
            wait_until(lambda: status()["phase"] == "running_cycle", server)
            assert status()["running"]
            assert json.loads(fetch("/api/health"))["status"] == "ok"
            (tmp_path / "release-cycle").touch()
            wait_until(lambda: status()["last_finished"], server)
            final = status()
            assert final["last_status"] == ("login_required" if session_exit == 2 else "ok")
            assert bool(final["next_run"]) == bool(interval)
            assert final["enabled"] == bool(interval)
            calls = (tmp_path / "calls").read_text().splitlines()
            assert len(calls) == 2
            assert "--skip-browser-sync" not in calls[1]  # Never dispatch stale crashes on login failure.
        finally:
            (tmp_path / "release-check").touch()
            (tmp_path / "release-cycle").touch()
            server.terminate()
            server.wait(timeout=10)


def test_cycle_lock_rejects_overlap_regardless_of_age_and_releases(tmp_path):
    import fcntl
    shutil.copy2(ROOT / "run.sh", tmp_path)
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nif [ "$3" = cycle ]; then exit 0; fi\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)
    data = tmp_path / "data"
    data.mkdir()
    lock = data / "cycle.lock"
    with lock.open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        os.utime(lock, (1, 1))
        assert subprocess.run(["./run.sh", "cycle"], check=False, cwd=tmp_path).returncode == 75
    assert subprocess.run(["./run.sh", "cycle"], check=False, cwd=tmp_path).returncode == 0


def test_server_rejects_non_loopback_bind():
    result = subprocess.run([sys.executable, "-m", "app.main", "serve", "--host", "0.0.0.0"], check=False,
                            cwd=ROOT, capture_output=True, text=True, timeout=5)
    assert result.returncode == 2
    assert "loopback" in result.stderr


def test_run_sh_stops_existing_crashpilot_server_and_restarts(tmp_path):
    shutil.copy2(ROOT / "run.sh", tmp_path)
    shutil.copytree(ROOT / "app", tmp_path / "app", ignore=shutil.ignore_patterns("__pycache__"))
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.write_text(f"""#!/bin/bash
case "$*" in
  '-m app.main check-session') exit 0 ;;
  '-m app.main cycle '*) exit 0 ;;
esac
exec {shlex.quote(sys.executable)} "$@"
""")
    python.chmod(0o755)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "CRASHPILOT_PORT": str(port),
        "CRASHPILOT_HOST": "127.0.0.1",
        "CRASHPILOT_NO_OPEN": "1",
        "CRASHPILOT_SYNC_INTERVAL_MIN": "0",
    }

    def healthy():
        with urlopen(base + "/api/health", timeout=1) as response:
            return json.loads(response.read()).get("service") == "crashpilot-ai"

    with subprocess.Popen(["./run.sh"], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL) as first_server:
        try:
            wait_until(healthy, first_server)
            first_pid = first_server.pid
            with subprocess.Popen(["./run.sh"], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL) as second_server:
                try:
                    assert first_server.wait(timeout=10) is not None
                    wait_until(healthy, second_server)
                    assert second_server.pid != first_pid
                    assert subprocess.run(["./run.sh", "stop"], check=False, cwd=tmp_path, env=env, timeout=10).returncode == 0
                    assert second_server.wait(timeout=10) is not None
                finally:
                    if second_server.poll() is None:
                        second_server.terminate()
                        second_server.wait(timeout=10)
        finally:
            if first_server.poll() is None:
                first_server.terminate()
                first_server.wait(timeout=10)


def test_run_sh_refuses_to_kill_foreign_listener(tmp_path):
    shutil.copy2(ROOT / "run.sh", tmp_path)
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.write_text(f"#!/bin/bash\nexec {shlex.quote(sys.executable)} \"$@\"\n")
    python.chmod(0o755)

    with subprocess.Popen(
        [sys.executable, "-m", "http.server", "0", "--bind", "127.0.0.1"],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as foreign:
        try:
            deadline = time.monotonic() + 5
            port = None
            while time.monotonic() < deadline and not port:
                out = subprocess.run(
                    ["lsof", "-nP", "-a", "-p", str(foreign.pid), "-iTCP", "-sTCP:LISTEN"], check=False,
                    capture_output=True,
                    text=True,
                ).stdout
                for line in out.splitlines():
                    if "127.0.0.1:" in line:
                        port = int(line.split("127.0.0.1:")[1].split()[0])
                        break
                time.sleep(0.05)
            assert port is not None
            env = {
                **os.environ,
                "CRASHPILOT_PORT": str(port),
                "CRASHPILOT_HOST": "127.0.0.1",
                "CRASHPILOT_NO_OPEN": "1",
            }
            res = subprocess.run(["./run.sh"], check=False, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
            assert res.returncode == 1
            assert "tiến trình khác" in res.stdout
            assert foreign.poll() is None
        finally:
            foreign.terminate()
            foreign.wait(timeout=5)
