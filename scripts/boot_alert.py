"""The launcher died: say so on the phone. scripts/start_srt.bat calls this.

On 2026-12-10 the PC restarted for a Windows feature update. At boot the batch
file's `uv run` rebuilt `.venv` from `uv.lock`, which holds a quarter of the
packages the observatory needs, `end_points/start_srt.py` died on
`import librosa` before its first log line, the batch file returned 0, and
nothing ran until the 12:30 watchdog found no chat and no noon check. Every
alert the system has is sent by a process the launcher starts, so a launcher
that never starts is silent.

The batch file now runs the environment's own python, keeps the launcher's
exit code, and on anything but a clean stop runs this:

    python scripts/boot_alert.py <exit code> [reason ...]

With no reason given it imports what the launcher imports, in a child process,
and the last line of that traceback is the cause in the push; the whole text
goes to `local/start_srt_boot.log`. Ctrl+C in the launcher's window is the
owner's own stop and sends nothing.

Standard library only, on purpose: it has to work in an environment that has
just lost its packages, and from the system python when `.venv` itself is gone.
"""
import datetime
import http.client
import os
import socket
import subprocess
import sys
import urllib.parse

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

LOG = os.path.join(ROOT, "local", "start_srt_boot.log")
# STATUS_CONTROL_C_EXIT as cmd reports it, unsigned and signed
OPERATOR_CODES = (0, 3221225786, -1073741510)
PRIORITY = 1
PROBE_TIMEOUT_S = 300
LOG_TAIL_CHARS = 6000
# what end_points/start_srt.py imports before its first line of work
PROBE = ("import sys; sys.path[:0] = [{root!r}, {end_points!r}]; "
         "from cmd_processing import social_server; import scheduler_server")


def is_operator_stop(code):
    """A clean exit, or Ctrl+C in the launcher's own window."""
    return int(code) in OPERATOR_CODES


def last_error_line(text):
    """The last non-blank line of a traceback, which names the exception."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:240] if lines else ""


def probe(python=None, run=subprocess.run):
    """(ok, text): do the launcher's imports still load, and what do they say if not."""
    code = PROBE.format(root=ROOT, end_points=os.path.join(ROOT, "end_points"))
    try:
        done = run([python or sys.executable, "-c", code], cwd=ROOT, capture_output=True,
                   text=True, timeout=PROBE_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001 - a probe that cannot run is itself the finding
        return False, f"{type(e).__name__}: {e}"
    return done.returncode == 0, (done.stderr or "") if done.returncode else ""


def message(code, cause="", host="", now=None):
    """The push: what died, where, when, and why when that is known."""
    now = now or datetime.datetime.now()
    text = (f"Iris: start_srt exited with code {code} on {host or 'the PC'} at {now:%H:%M}. "
            "The chat, the scheduler and the conductor are down.")
    if cause:
        text += f" Cause: {cause}."
    else:
        text += " Its imports load, so the cause is in its console window or iris.log."
    return text + " docs/HANDBOOK.md section 6; local/start_srt_boot.log has the text."


def push(text, cfg=None, connect=http.client.HTTPSConnection):
    """One priority-1 push. (accepted, detail); never raises."""
    try:
        if cfg is None:
            from configs import config
            cfg = config.data()
        params = {"token": cfg["pushover"]["token"], "user": cfg["pushover"]["user"],
                  "message": text[:1000], "priority": PRIORITY}
        conn = connect("api.pushover.net:443", timeout=20)
        conn.request("POST", "/1/messages.json", urllib.parse.urlencode(params),
                     {"Content-type": "application/x-www-form-urlencoded"})
        response = conn.getresponse()
        body = response.read().decode("utf-8", errors="replace")
        return response.status == 200 and '"status":1' in body.replace(" ", ""), body[:200]
    except Exception as e:  # noqa: BLE001 - an alert that fails must not hide the first failure
        return False, f"{type(e).__name__}: {e}"


def record(lines, path=LOG):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n\n")
    except OSError:
        pass


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 2
    try:
        code = int(argv[0])
    except ValueError:
        code = 1
    reason = " ".join(argv[1:]).strip()
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if is_operator_stop(code):
        record([f"{stamp} exit {code}: the owner's stop, nothing sent"])
        return 0
    detail = ""
    if not reason:
        ok, detail = probe()
        reason = "" if ok else last_error_line(detail) or "its imports fail with no message"
    text = message(code, reason, socket.gethostname())
    print(text)
    sent, answer = push(text)
    record([f"{stamp} exit {code}", text, f"push accepted: {sent} ({answer})",
            detail[-LOG_TAIL_CHARS:].rstrip()])
    return 0 if sent else 1


if __name__ == "__main__":
    sys.exit(main())
