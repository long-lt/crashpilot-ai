import http.server
import socketserver
import threading
from pathlib import Path

from app.constrained_runner.models import RuntimeVerifierConfig
from app.constrained_runner.runtime_verifier import run_runtime_verifier


def _start_local_html_server(html_body: str):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html_body.encode("utf-8"))

        def log_message(self, format, *args):
            pass

    server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/"


def test_runtime_verifier_web_cdp_passes_and_captures_screenshot(tmp_path):
    html = """<!doctype html><html><body>
      <button id="ok-btn" onclick="document.body.dataset.clicked='1'">Click OK</button>
    </body></html>"""
    server, url = _start_local_html_server(html)
    try:
        cfg = RuntimeVerifierConfig(enabled=True, mode="web_cdp", url=url, fuzz_clicks=3, timeout_sec=20)
        res = run_runtime_verifier(tmp_path, cfg, tmp_path)
        assert res.executed is True
        assert res.passed is True
        assert res.clicks_performed >= 1
        assert res.console_errors == []
        assert res.page_errors == []
        assert res.screenshot_path and Path(res.screenshot_path).exists()
    finally:
        server.shutdown()
        server.server_close()


def test_runtime_verifier_web_cdp_catches_runtime_click_crash(tmp_path):
    html = """<!doctype html><html><body>
      <button id="crash-btn" onclick="throw new Error('boom_on_click')">Trigger Crash</button>
    </body></html>"""
    server, url = _start_local_html_server(html)
    try:
        cfg = RuntimeVerifierConfig(enabled=True, mode="web_cdp", url=url, fuzz_clicks=3, timeout_sec=20)
        res = run_runtime_verifier(tmp_path, cfg, tmp_path)
        assert res.executed is True
        assert res.passed is False
        assert any("boom_on_click" in err for err in res.page_errors)
    finally:
        server.shutdown()
        server.server_close()


def test_managed_web_check_rejects_another_listener_and_accepts_owned_port(tmp_path):
    import sys

    old, url = _start_local_html_server("<title>old</title>")
    try:
        cfg = RuntimeVerifierConfig(enabled=True, url=url, start_command=[sys.executable, "-c", "exit(1)"],
                                    startup_timeout_sec=2, fuzz_clicks=0)
        assert not run_runtime_verifier(tmp_path, cfg, tmp_path).passed
        cfg.start_command = [sys.executable, "-c", "import time; time.sleep(10)"]
        assert not run_runtime_verifier(tmp_path, cfg, tmp_path).passed
    finally:
        old.shutdown()
        old.server_close()
    (tmp_path / "index.html").write_text("<title>Current build</title><link rel='icon' href='data:,'>")
    cfg.url = "http://127.0.0.1:{port}/"
    cfg.start_command = [sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"]
    res = run_runtime_verifier(tmp_path, cfg, tmp_path)
    assert res.passed, res.server_errors + res.page_errors
