"""The boot path (2026-12-10): the batch files run the environment's own python,
start_srt.bat keeps the launcher's exit code, a dead launcher pushes, and
requirements.txt carries what pyproject.toml asks for. On that day `uv run`
rebuilt .venv from uv.lock at boot, the launcher died on an import, the batch
file returned 0 and nothing ran at noon."""
import ast
import datetime
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import boot_alert  # noqa: E402


def _batch_files():
    return sorted(list((ROOT / "scripts").glob("*.bat")) + list((ROOT / "scripts").glob("*.cmd"))
                  + list((ROOT / "apps").glob("*.cmd")))


def _commands(path):
    return [ln.strip() for ln in path.read_text(errors="replace").splitlines()
            if ln.strip() and not ln.strip().upper().startswith("REM")]


def test_no_batch_file_runs_through_uv():
    files = _batch_files()
    assert len(files) >= 20
    for path in files:
        for ln in _commands(path):
            assert not re.search(r"\buv\s+run\b", ln, re.I), f"{path.name}: {ln}"


def test_the_launcher_batch_keeps_the_exit_code_and_alerts():
    """The launch, the alert and the exit are one block: cmd reads a block whole,
    and anything after the launch read later would be read from a file that
    `update` may have changed under it (tried on the PC, 2026-12-10)."""
    lines = _commands(ROOT / "scripts" / "start_srt.bat")
    launch = lines.index(r".venv\Scripts\python.exe end_points\start_srt.py")
    assert lines[launch - 2:launch] == ["SETLOCAL EnableDelayedExpansion", "("]
    assert lines[launch + 1:] == [
        "SET RC=!ERRORLEVEL!",
        r'IF NOT "!RC!"=="0" .venv\Scripts\python.exe scripts\boot_alert.py !RC!',
        "EXIT /b !RC!",
        ")",
    ]
    assert "EXIT /b 0" not in lines
    assert any(ln.startswith("IF NOT EXIST .venv\\Scripts\\python.exe") for ln in lines)


def test_the_alert_needs_nothing_but_the_standard_library():
    tree = ast.parse((ROOT / "scripts" / "boot_alert.py").read_text())
    for node in tree.body:
        names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                 else [node.module] if isinstance(node, ast.ImportFrom) else [])
        for name in names:
            assert name.split(".")[0] in sys.stdlib_module_names, name


def test_a_clean_exit_and_ctrl_c_are_the_owners_stop():
    assert boot_alert.is_operator_stop(0)
    assert boot_alert.is_operator_stop(3221225786)
    assert boot_alert.is_operator_stop("-1073741510")
    assert not boot_alert.is_operator_stop(1)


def test_the_cause_is_the_tracebacks_last_line():
    text = ('Traceback (most recent call last):\n  File "x.py", line 63, in <module>\n'
            "    import librosa.display\nModuleNotFoundError: No module named 'librosa'\n\n")
    assert boot_alert.last_error_line(text) == "ModuleNotFoundError: No module named 'librosa'"
    assert boot_alert.last_error_line("") == ""


class _Done:
    def __init__(self, returncode, stderr=""):
        self.returncode, self.stderr = returncode, stderr


def test_the_probe_imports_what_the_launcher_imports():
    seen = {}

    def run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return _Done(1, "ImportError: Numba needs NumPy 2.2 or less. Got NumPy 2.4.\n")

    ok, text = boot_alert.probe(python="py", run=run)
    assert not ok and "Numba needs NumPy" in text
    assert seen["cmd"][0] == "py" and "social_server" in seen["cmd"][2] and "scheduler_server" in seen["cmd"][2]
    assert seen["kw"]["timeout"] == boot_alert.PROBE_TIMEOUT_S
    src = (ROOT / "end_points" / "start_srt.py").read_text()
    assert "from cmd_processing import social_server" in src and "import scheduler_server" in src
    assert boot_alert.probe(run=lambda cmd, **kw: _Done(0, "a warning")) == (True, "")

    def broken(cmd, **kw):
        raise FileNotFoundError("no python")
    assert boot_alert.probe(run=broken) == (False, "FileNotFoundError: no python")


def test_the_message_names_the_code_the_host_and_the_cause():
    now = datetime.datetime(2026, 12, 10, 10, 37)
    text = boot_alert.message(1, "ModuleNotFoundError: No module named 'librosa'", "iris-pc", now)
    assert text.startswith("Iris: start_srt exited with code 1 on iris-pc at 10:37.")
    assert "Cause: ModuleNotFoundError: No module named 'librosa'." in text
    assert "HANDBOOK.md section 6" in text
    assert "console window" in boot_alert.message(1, "", "iris-pc", now)


class _Conn:
    def __init__(self, body, status=200):
        self.body, self.status, self.sent = body, status, None

    def __call__(self, host, timeout=None):
        return self

    def request(self, method, path, params, headers):
        self.sent = (method, path, params)

    def getresponse(self):
        return self

    def read(self):
        return self.body.encode()


def test_the_push_is_priority_one_and_checks_the_answer():
    cfg = {"pushover": {"token": "t", "user": "u"}}
    conn = _Conn('{"status":1,"request":"r"}')
    assert boot_alert.push("dead", cfg, conn)[0] is True
    assert conn.sent[:2] == ("POST", "/1/messages.json")
    assert "priority=1" in conn.sent[2] and "token=t" in conn.sent[2] and "message=dead" in conn.sent[2]
    assert boot_alert.push("dead", cfg, _Conn('{"status":0,"errors":["bad token"]}'))[0] is False
    assert boot_alert.push("dead", {}, conn)[0] is False

    def refused(host, timeout=None):
        raise OSError("no network")
    assert boot_alert.push("dead", cfg, refused) == (False, "OSError: no network")


def _wire(monkeypatch, tmp_path, probe_result=(True, "")):
    calls = {"probe": 0, "push": []}

    def probe():
        calls["probe"] += 1
        return probe_result

    def push(text):
        calls["push"].append(text)
        return True, "ok"

    monkeypatch.setattr(boot_alert, "probe", probe)
    monkeypatch.setattr(boot_alert, "push", push)
    monkeypatch.setattr(boot_alert, "LOG", str(tmp_path / "boot.log"))
    log = tmp_path / "boot.log"
    monkeypatch.setattr(boot_alert, "record", lambda lines, path=None: log.write_text("\n".join(lines)))
    return calls, log


def test_a_dead_launcher_pushes_the_failed_import(monkeypatch, tmp_path):
    trace = "Traceback (most recent call last):\nModuleNotFoundError: No module named 'librosa'\n"
    calls, log = _wire(monkeypatch, tmp_path, (False, trace))
    assert boot_alert.main(["1"]) == 0
    assert calls["probe"] == 1 and len(calls["push"]) == 1
    assert "code 1" in calls["push"][0] and "No module named 'librosa'" in calls["push"][0]
    assert "Traceback" in log.read_text() and "push accepted: True" in log.read_text()


def test_a_stop_sends_nothing_and_a_given_reason_skips_the_probe(monkeypatch, tmp_path):
    calls, log = _wire(monkeypatch, tmp_path)
    assert boot_alert.main(["0"]) == 0
    assert boot_alert.main(["3221225786"]) == 0
    assert calls == {"probe": 0, "push": []}
    assert boot_alert.main(["1", "no", ".venv"]) == 0
    assert calls["probe"] == 0 and "Cause: no .venv." in calls["push"][0]
    assert boot_alert.main(["1"]) == 0
    assert calls["probe"] == 1 and "console window" in calls["push"][1]


def _requirement_names():
    names = {}
    for ln in (ROOT / "requirements.txt").read_text().splitlines():
        m = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?\s*(==\s*(\S+))?", ln.strip())
        if m and not ln.strip().startswith(("#", "-")):
            names[re.sub(r"[-_.]+", "-", m.group(1)).lower()] = m.group(3)
    return names


def test_requirements_carry_everything_pyproject_asks_for():
    """uv.lock is built from pyproject.toml and requirements.txt is what the PC is
    installed from: photutils, soco and gTTS were in the first and not the second."""
    names = _requirement_names()
    block = re.search(r"^dependencies = \[(.*?)^\]", (ROOT / "pyproject.toml").read_text(), re.S | re.M).group(1)
    wanted = [re.sub(r"[-_.]+", "-", m).lower() for m in re.findall(r'"([A-Za-z0-9_.\-]+)', block)]
    assert len(wanted) >= 10
    for name in wanted:
        if name == "python-kasa":       # the local copy, `-e ./kasa_local`
            assert "-e ./kasa_local" in (ROOT / "requirements.txt").read_text()
            continue
        assert name in names, name


def test_the_numeric_stack_is_pinned_together():
    """numba refuses a numpy newer than it knows, at import, so the three move together."""
    names = _requirement_names()
    for name in ("numpy", "numba", "llvmlite", "typing-extensions"):
        assert names.get(name), name
