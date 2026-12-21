"""Least-privilege child process for the supported macOS desktop runner."""
from contextlib import contextmanager
from datetime import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Optional


@contextmanager
def isolated_command(
    command, repo, *, writable, inputs, variables, credential_names=(), proxy_port=None,
    listen_port=None, mobile_runtime=False, outputs=(),
):
    sandbox = Path("/usr/bin/sandbox-exec")
    if sys.platform != "darwin" or not sandbox.is_file():
        raise RuntimeError("Không thể chạy agent khi thiếu cơ chế cách ly macOS.")
    repo = Path(repo).resolve()
    executable = shutil.which(command[0])
    if not executable:
        raise FileNotFoundError(command[0])
    with tempfile.TemporaryDirectory(prefix="crashpilot-agent-") as scratch:
        private = Path(scratch).resolve()
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", *credential_names) if k in os.environ}
        env.update(variables, HOME=str(private), TMPDIR=str(private), PYTHONDONTWRITEBYTECODE="1",
                   GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1")
        if mobile_runtime:
            # Foundation and SwiftPM consult these overrides for tool caches.
            env["CFFIXED_USER_HOME"] = str(private)
            env["XDG_CACHE_HOME"] = str(private / ".cache")
        # Read access to a configured script/binary does not grant access to its parent directory.
        resolved_exec = Path(executable).resolve()
        files = [Path(executable), resolved_exec, *inputs]
        if not mobile_runtime:
            files.extend(Path(arg) for arg in command[1:] if arg.startswith("/") and len(arg) < 1024)
        system = ["/usr", "/bin", "/sbin", "/System/Library", "/Library/Apple", "/Library/Developer", "/Library/Frameworks", "/Library/Preferences", "/opt/homebrew/bin", "/opt/homebrew/share", "/opt/homebrew/Cellar", "/opt/homebrew/lib", "/opt/homebrew/etc", "/private/etc/ssl", sys.base_prefix]
        for xcode_dir in (Path("/Applications/Xcode.app"), Path("/private/var/db/xcode_select_link")):
            if xcode_dir.exists():
                system.append(str(xcode_dir))
        home = Path.home().resolve()
        # Grant a toolchain prefix only for an actual runtime bin directory. A CLI
        # installed under ~/.local/bin must not gain access to all of ~/.local.
        exec_root = resolved_exec.parent.parent
        if (resolved_exec.parent.name == "bin" and not exec_root.is_relative_to(home)
                and not home.is_relative_to(exec_root)
                and exec_root not in {Path("/tmp"), Path("/private/tmp"), Path("/private/var")}
                and not str(exec_root).startswith("/private/var/folders/")):
            system.append(str(exec_root))
        elif resolved_exec.is_relative_to(home / ".nvm/versions/node"):
            system.append(str((home / ".nvm/versions/node") / resolved_exec.relative_to(home / ".nvm/versions/node").parts[0]))
        git_link = repo / ".git"
        cli_names = {"claude", "codex", "gemini", "opencode", "agy"}
        cmd_name = Path(command[0]).name.lower()
        exec_name = resolved_exec.name.lower()
        cli_id = cmd_name if cmd_name in cli_names else (exec_name if exec_name in cli_names else None)
        if cmd_name in {"flutter", "dart"}:
            for tool_dir in (home / "Development/flutter", home / ".pub-cache"):
                if tool_dir.exists():
                    system.append(str(tool_dir))
            android_sdk = Path(os.environ.get("ANDROID_HOME") or home / "Library/Android/sdk")
            if cmd_name == "flutter" and android_sdk.is_dir():
                env["ANDROID_HOME"] = str(android_sdk)
                system.append(str(android_sdk))
            env["PUB_CACHE"] = str(home / ".pub-cache")
            env["FLUTTER_SUPPRESS_ANALYTICS"] = "true"
        is_cli_agent = cli_id is not None and not mobile_runtime
        if is_cli_agent:
            # Only explicit credential_env entries cross the sandbox boundary.
            # Never link the interactive account or Keychain into the private HOME.
            env["XDG_CONFIG_HOME"] = str(private / ".config")
            env["XDG_CACHE_HOME"] = str(private / ".cache")
            if cli_id == "codex":
                env["CODEX_HOME"] = str(private / ".codex")
            files = [Path(executable), resolved_exec, *inputs]
        files.extend(Path("/private/etc") / name for name in ("hosts", "localtime", "services", "protocols", "resolv.conf", "mime.types", "apache2/mime.types", "ssl/cert.pem"))
        venv = Path(executable).parent.parent
        if (venv / "pyvenv.cfg").is_file():
            files.append(venv / "pyvenv.cfg")
            system.append(str(venv / "lib"))
        allow_read = [f'(subpath {json.dumps(str(Path(path).resolve()))})' for path in [*system, repo, private]]
        allow_read.extend(f'(literal {json.dumps(str(path.resolve()))})' for path in files if path.is_file())
        # Flutter wrappers run git inside the SDK to resolve its engine revision.
        # A task-specific GIT_DIR would make them use the app commit as the SDK revision.
        if git_link.is_file() and cmd_name not in {"flutter", "dart"}:
            target = git_link.read_text().removeprefix("gitdir: ").strip()
            git_dir = (repo / target).resolve()
            common = (git_dir / (git_dir / "commondir").read_text().strip()).resolve()
            objects = common / "objects"
            allow_read.append(f'(subpath {json.dumps(str(objects))})')
            # Give Git its own metadata and index; the owner's config, hooks and refs stay private.
            local_git = private / "git"
            subprocess.run(["git", "init", "--bare", "--template=", str(local_git)], check=True,
                           capture_output=True, timeout=10)
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True, timeout=10)
            (local_git / "HEAD").write_text(head.strip() + "\n")
            if (git_dir / "index").is_file():
                shutil.copyfile(git_dir / "index", local_git / "index")
            env.update(GIT_DIR=str(local_git), GIT_WORK_TREE=str(repo),
                       GIT_ALTERNATE_OBJECT_DIRECTORIES=str(objects))
        writes = [private, repo] if writable else [private]
        if writable and cmd_name == "flutter" and list(command[1:3]) == ["pub", "get"]:
            # Pub registers the worktree here even when all packages are cached.
            writes.append(home / ".pub-cache/active_roots")
        if (writable or mobile_runtime) and cmd_name in {"flutter", "dart"}:
            for flutter_cache in {home / "Development/flutter/bin/cache", resolved_exec.parent / "cache"}:
                if flutter_cache.is_dir():
                    writes.append(flutter_cache.resolve())
        allow_write = " ".join([
            *(f'(subpath {json.dumps(str(p))})' for p in writes),
            *(f'(literal {json.dumps(str(Path(path).absolute()))})' for path in outputs),
        ])
        deny_clauses = [f'(literal {json.dumps(str(git_link))})']
        network = ""
        if proxy_port is not None:
            if not 1 <= proxy_port <= 65535:
                raise ValueError("Invalid loopback proxy port")
            env["HTTPS_PROXY"] = env["HTTP_PROXY"] = f"http://127.0.0.1:{proxy_port}"
            network = f'(allow network-outbound (remote tcp "localhost:{proxy_port}"))'
        elif cmd_name in {"flutter", "dart"} or mobile_runtime:
            # Dart VM service / flutter_tester / xcrun native-assets need local loopback, unix sockets & mach lookup, without external internet.
            network = '(allow network-bind network-inbound (local tcp "localhost:*"))(allow network-outbound (remote tcp "localhost:*"))(allow network* (local unix))(allow mach-lookup)'
        if listen_port is not None:
            network += f'(allow network-bind network-inbound (local tcp "localhost:{int(listen_port)}"))'
        xcrun_cache = ' (regex #"^/private/var/folders/.+/T/xcrun_db[^/]*$")' if (is_cli_agent or cmd_name in {"flutter", "dart"} or mobile_runtime) else ""
        pty_rules = "(allow pseudo-tty)" if is_cli_agent else ""
        dev_write = '(literal "/dev/null") (literal "/dev/ptmx") (regex #"^/dev/ttys[0-9]+$")' if is_cli_agent else '(literal "/dev/null")'
        xcode_atomic_writes = ""
        if mobile_runtime and cmd_name == "flutter" and len(command) > 1 and command[1] in {"build", "test"}:
            # Foundation uses the macOS temporary directory for atomic replacements even with TMPDIR set.
            temporary_items = Path(tempfile.gettempdir()).resolve() / "TemporaryItems"
            prefix = re.escape(str(temporary_items)).replace(r"\ ", " ")
            xcode_atomic_writes = (
                f' (regex #"{prefix}/NSIRD_(xcodebuild|SWBBuildService)_[A-Za-z0-9]+(/.*)?$")'
            )
        profile = (f'(version 1)(deny default)(import "dyld-support.sb")(allow process-exec process-fork sysctl-read file-read-metadata syscall* mach-bootstrap dynamic-code-generation ipc-posix-shm* ipc-posix-sem* system-socket)(allow signal (target same-sandbox)){pty_rules}'
                   f'(allow file-read* file-map-executable {" ".join(allow_read)}{xcrun_cache} (subpath "/dev"))'
                   f'(allow file-write* {allow_write}{xcrun_cache}{xcode_atomic_writes} {dev_write})'
                   f'(deny file-write* {" ".join(deny_clauses)}){network}')
        yield [str(sandbox), "-p", profile, executable, *command[1:]], env


def run_agent(
    command, repo, *, writable, inputs, variables, timeout, credential_names=(),
    proxy_port=None, mobile_runtime=False, outputs=(), log_path: Optional[Path] = None,
):
    with isolated_command(command, repo, writable=writable, inputs=inputs, variables=variables,
                          credential_names=credential_names, proxy_port=proxy_port,
                          mobile_runtime=mobile_runtime, outputs=outputs) as (argv, env):
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_lock = threading.Lock()
            cmd_preview = " ".join(str(x) for x in command[:4])
            with log_path.open("a", encoding="utf-8", errors="replace", buffering=1) as lf:
                lf.write(f"\n=== [{datetime.now().strftime('%H:%M:%S')}] Bắt đầu: {cmd_preview} ===\n")
                lf.flush()
                with subprocess.Popen(
                    argv,
                    cwd=repo,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                ) as proc:
                    out_buf: list[bytes] = []
                    err_buf: list[bytes] = []

                    def _pump(stream, buf: list[bytes], prefix: str = ""):
                        try:
                            while True:
                                chunk = stream.readline()
                                if not chunk:
                                    break
                                buf.append(chunk)
                                text = chunk.decode("utf-8", errors="replace")
                                with log_lock:
                                    lf.write(f"{prefix}{text}" if prefix else text)
                                    lf.flush()
                        finally:
                            stream.close()

                    t_out = threading.Thread(target=_pump, args=(proc.stdout, out_buf), daemon=True)
                    t_err = threading.Thread(target=_pump, args=(proc.stderr, err_buf, "[stderr] "), daemon=True)
                    t_out.start()
                    t_err.start()
                    try:
                        rc = proc.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                        proc.wait()
                        t_out.join(timeout=2)
                        t_err.join(timeout=2)
                        with log_lock:
                            lf.write(f"\n=== [{datetime.now().strftime('%H:%M:%S')}] TIMEOUT sau {timeout}s ===\n")
                            lf.flush()
                        raise subprocess.TimeoutExpired(
                            command,
                            timeout,
                            output=b"".join(out_buf).decode("utf-8", errors="replace"),
                            stderr=b"".join(err_buf).decode("utf-8", errors="replace"),
                        )
                    finally:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                    t_out.join(timeout=2)
                    t_err.join(timeout=2)
                    with log_lock:
                        lf.write(f"=== [{datetime.now().strftime('%H:%M:%S')}] Kết thúc (exit={rc}) ===\n")
                        lf.flush()
                    stdout = b"".join(out_buf).decode("utf-8", errors="replace")
                    stderr = b"".join(err_buf).decode("utf-8", errors="replace")
                    return subprocess.CompletedProcess(command, rc, stdout, stderr)

        with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
            with subprocess.Popen(argv, cwd=repo, env=env,
                                  stdin=subprocess.DEVNULL, stdout=out_f, stderr=err_f,
                                  start_new_session=True) as proc:
                try:
                    rc = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    proc.wait()
                    out_f.seek(0)
                    err_f.seek(0)
                    raise subprocess.TimeoutExpired(
                        command,
                        timeout,
                        output=out_f.read().decode("utf-8", errors="replace"),
                        stderr=err_f.read().decode("utf-8", errors="replace"),
                    )
                finally:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                out_f.seek(0)
                err_f.seek(0)
                stdout = out_f.read().decode("utf-8", errors="replace")
                stderr = err_f.read().decode("utf-8", errors="replace")
                return subprocess.CompletedProcess(command, rc, stdout, stderr)
