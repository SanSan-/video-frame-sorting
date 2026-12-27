from __future__ import annotations

import json
import subprocess
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_run_web_script_is_windows_powershell_51_safe() -> None:
    data = (PROJECT_ROOT / "run_web.ps1").read_bytes()

    assert not data.startswith(b"\xef\xbb\xbf")
    script = data.decode("ascii")
    assert "-UseBasicParsing" in script
    assert '"ocr-video-frame-sorting"' in script
    assert "already running" in script


def _prepare_script(tmp_path: Path) -> None:
    script = tmp_path / "run_web.ps1"
    script.write_bytes((PROJECT_ROOT / script.name).read_bytes())
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.touch()


def test_busy_port_requires_one_healthy_service(tmp_path: Path) -> None:
    _prepare_script(tmp_path)
    service = "ocr-video-frame-sorting"
    healthy = {"service": service, "status": "ok", "version": "1.0.0"}
    rejected = [
        [{"service": service, "status": "down"}, {"service": "other", "status": "ok"}],
        [healthy],
        {**healthy, "service": [service]},
        {**healthy, "status": ["ok"]},
        {**healthy, "service": "other"},
        {**healthy, "status": "down"},
        {**healthy, "status": "OK"},
        {**healthy, "status": "ok\x00"},
        {"SERVICE": service, "status": "ok"},
        {"service": service, "STATUS": "ok"},
        {},
        None,
    ]
    bodies = [json.dumps(item) for item in [healthy, *rejected]] + ["{", json.dumps(healthy)]
    (tmp_path / "responses.txt").write_text("\n".join(bodies), encoding="utf-8")
    # Подставляем только порт и ответ, выполняем настоящий сценарий без запуска сервера.
    command = r"""
$ErrorActionPreference = "Stop"
if ($PSVersionTable.PSVersion.Major -ne 5 -or $PSVersionTable.PSVersion.Minor -ne 1) { throw "PS 5.1" }
function Get-NetTCPConnection { [pscustomobject]@{ OwningProcess = 123 } }
function Invoke-WebRequest { [pscustomobject]@{ StatusCode = $code; Content = $body } }
$lines = Get-Content -Encoding UTF8 -LiteralPath .\responses.txt
for ($i = 0; $i -lt $lines.Length; ++$i) {
    $body = $lines[$i]
    $code = if ($i -eq $lines.Length - 1) { 503 } else { 200 }
    try {
        & .\run_web.ps1 -HostAddress 127.0.0.1 -Port 7863
        Write-Output "ready"
    } catch {
        if ($_.Exception.Message -notlike "Port 7863 is busy by PID=123.*") { throw }
        Write-Output "busy"
    }
}
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-Command", command],
        cwd=tmp_path, capture_output=True, check=True, timeout=20, encoding="utf-8",
    )
    assert result.stdout.count("already running") == 1
    outcomes = [line for line in result.stdout.splitlines() if line in {"ready", "busy"}]
    assert outcomes == ["ready"] + ["busy"] * (len(bodies) - 1)


def test_health_check_never_follows_redirect(tmp_path: Path) -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    _prepare_script(tmp_path)
    requests = []

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path == "/api/health":
                self.send_response(302)
                self.send_header("Location", "/other")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"service":"ocr-video-frame-sorting","status":"ok"}')

    with HTTPServer(("127.0.0.1", 0), Health) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-File", "run_web.ps1", "-HostAddress", "127.0.0.1", "-Port", str(server.server_port)],
                cwd=tmp_path, capture_output=True, timeout=30,
            )
        finally:
            server.shutdown()
            thread.join()
    assert requests == ["/api/health"]
    assert result.returncode != 0 and b"busy by PID" in result.stderr
    assert b"already running" not in result.stdout
