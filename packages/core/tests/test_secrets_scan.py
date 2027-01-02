"""Hard-coded secret detection for code reviews (issue #309).

Fake secrets are assembled at runtime from fragments so this test file does not
itself contain a literal secret for credential scanners to flag.
"""

import subprocess

from redcell_core.engine import secrets_scan as ss
from redcell_core.engine.execution import ExecResult
from redcell_core.engine.runner import LiveRunner

FAKE_AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
FAKE_GH = "ghp_" + "a" * 36
FAKE_PW_LINE = "password = " + '"' + "hunter2hunter2" + '"'


def test_command_targets_path_and_skips_vendor_dirs():
    cmd = ss.build_grep_command("/src")
    assert f"test -e /src || exit {ss.MISSING_PATH_EXIT_CODE}" in cmd
    assert "grep -rHEniI" in cmd
    assert "--exclude-dir=node_modules" in cmd
    assert "/src" in cmd


def test_command_quotes_a_hostile_path():
    cmd = ss.build_grep_command("/src; rm -rf /")
    assert "rm -rf /" not in cmd.replace("'/src; rm -rf /'", "")


def test_classify_prefers_specific_patterns():
    assert ss.classify(FAKE_AWS) == "AWS access key id"
    assert ss.classify("token = " + '"' + FAKE_GH + '"') == "GitHub token"
    assert ss.classify(FAKE_PW_LINE) == "Assigned secret"
    assert ss.classify("nothing here") == "Possible secret"


def test_parse_dedupes_by_file_and_line():
    line = 'API_KEY = "' + FAKE_AWS + '"'
    out = (
        f"src/config.py:12:{line}\n"
        f"src/config.py:12:{line}\n"
        'src/app.js:3:const pw = "supersecretvalue"\n'
        "garbage line without colon number\n"
    )
    hits = ss.parse_grep_hits(out)
    assert len(hits) == 2
    assert hits[0] == {
        "file": "src/config.py", "line": 12, "kind": "AWS access key id", "snippet": line,
    }
    assert hits[1]["file"] == "src/app.js" and hits[1]["line"] == 3


def test_parse_respects_max_hits():
    out = "\n".join(f"f{i}.py:{i}:{FAKE_PW_LINE}" for i in range(50))
    assert len(ss.parse_grep_hits(out, max_hits=10)) == 10


def test_command_scans_a_single_file(tmp_path):
    target = tmp_path / "settings.py"
    target.write_text(f"DEBUG = True\n{FAKE_PW_LINE}\n", encoding="utf-8")
    proc = subprocess.run(["sh", "-c", ss.build_grep_command(str(target))], capture_output=True, text=True, check=False)
    assert proc.returncode == 0
    hits = ss.parse_grep_hits(proc.stdout)
    assert len(hits) == 1
    assert hits[0]["file"] == str(target)
    assert hits[0]["line"] == 2
    assert hits[0]["kind"] == "Assigned secret"


def test_command_clean_single_file_succeeds(tmp_path):
    target = tmp_path / "clean.py"
    target.write_text("value = 42\n", encoding="utf-8")
    proc = subprocess.run(["sh", "-c", ss.build_grep_command(str(target))], capture_output=True, text=True, check=False)
    assert proc.returncode == 0
    assert ss.parse_grep_hits(proc.stdout) == []


def test_command_reports_missing_path(tmp_path):
    missing = tmp_path / "does-not-exist"
    proc = subprocess.run(
        ["sh", "-c", ss.build_grep_command(str(missing))], capture_output=True, text=True, check=False
    )
    assert proc.returncode == ss.MISSING_PATH_EXIT_CODE


class _ShellBackend:
    async def run(self, command, on_output=None):
        proc = subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=False)
        return ExecResult(exit_code=proc.returncode, output=proc.stdout + proc.stderr)


async def test_run_secret_scan_single_file_records_finding(tmp_path, monkeypatch):
    target = tmp_path / "config.py"
    target.write_text(f"ENV = 'prod'\n{FAKE_PW_LINE}\n", encoding="utf-8")
    runner = LiveRunner(bus=None, run_id="run-1")
    runner.backend = _ShellBackend()
    recorded = []

    async def keep(item, *args, **kw):
        recorded.append(item)

    monkeypatch.setattr(runner, "_record_finding", keep)
    out = await runner._run_secret_scan({"path": str(target)})
    assert out["ok"] is True
    assert out["secrets"] == 1
    assert len(recorded) == 1
    assert recorded[0]["location"] == f"{target}:2"


async def test_run_secret_scan_missing_path_returns_error(tmp_path, monkeypatch):
    missing = str(tmp_path / "missing-dir")
    runner = LiveRunner(bus=None, run_id="run-1")
    runner.backend = _ShellBackend()
    recorded = []

    async def keep(item, *args, **kw):
        recorded.append(item)

    monkeypatch.setattr(runner, "_record_finding", keep)
    out = await runner._run_secret_scan({"path": missing})
    assert "ok" not in out
    assert missing in out["error"]
    assert recorded == []
