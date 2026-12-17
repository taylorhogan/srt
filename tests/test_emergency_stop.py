"""The stop! sequence's decisions and its ending, without hardware.

On 2026-09-10 a stop! read the roof open and the scope parked (vision), but
PWI4 was not running: get_is_parked() returned False, the sequence tried to
park through a dead PWI4, park_scope() raised, and the job died before the
roof close. The roof was closed by hand and the dehumidifier and Pegasus ports
were never touched. These tests pin the three fixes: the park reading is
three-way and PWI4 unreachable is not a denial; a failure inside the sequence
is reported rather than swallowed; and a confirmed roof close is followed by
dehumidifier-on + Pegasus-off, verified by read-back.

Needs the private config to import the command module; skipped on a bare CI
runner like the other hardware-adjacent tests.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

suc = pytest.importorskip("cmd_processing.super_user_commands")
pegasus = pytest.importorskip("hardware_control.pegasus")
pwi4_utils = pytest.importorskip("hardware_control.pwi4_utils")


# ------------------------------------------------------------- park rule

def test_park_rule_is_vision_confirmed_plus_pwi4_not_denied():
    assert suc._scope_confirmed_parked("parked", True) is True
    assert suc._scope_confirmed_parked("unknown", True) is True      # PWI4 down: tag decides
    assert suc._scope_confirmed_parked("not_parked", True) is False  # PWI4 denial wins
    assert suc._scope_confirmed_parked("parked", False) is False     # vision must confirm
    assert suc._scope_confirmed_parked("unknown", False) is False


def test_mount_park_state_is_three_way(monkeypatch):
    class Dead:
        def status(self):
            raise ConnectionRefusedError("no PWI4")

    class Alive:
        def status(self):
            return object()

    monkeypatch.setattr(pwi4_utils, "PWI4", Dead)
    assert pwi4_utils.mount_park_state() == "unknown"
    monkeypatch.setattr(pwi4_utils, "PWI4", Alive)
    monkeypatch.setattr(pwi4_utils, "get_is_parked", lambda: True)
    assert pwi4_utils.mount_park_state() == "parked"
    monkeypatch.setattr(pwi4_utils, "get_is_parked", lambda: False)
    assert pwi4_utils.mount_park_state() == "not_parked"


# ------------------------------------------------------------- pegasus

def test_pegasus_power_off_is_verified_by_read_back(monkeypatch):
    sent = []
    monkeypatch.setattr(pegasus, "_send_raw_command", lambda cmd: sent.append(cmd) or cmd)
    monkeypatch.setattr(pegasus, "read_power_ports",
                        lambda: {1: 0, 2: 0, 3: 0, 4: 0, 5: 100, 6: 0})
    ok, levels = pegasus.power_off_imaging_train()
    assert sent == ["P1:0", "P2:0", "P3:0"]
    assert ok is True and levels == {1: 0, 2: 0, 3: 0}


def test_pegasus_power_off_not_verified_when_a_port_stays_on(monkeypatch):
    monkeypatch.setattr(pegasus, "_send_raw_command", lambda cmd: cmd)
    monkeypatch.setattr(pegasus, "read_power_ports", lambda: {1: 0, 2: 100, 3: 0})
    ok, levels = pegasus.power_off_imaging_train(sleep=lambda s: None)
    assert ok is False and levels[2] == 100


def test_pegasus_power_off_not_verified_when_box_unreadable(monkeypatch):
    # An echoed command is not evidence the port is off.
    monkeypatch.setattr(pegasus, "_send_raw_command", lambda cmd: cmd)
    monkeypatch.setattr(pegasus, "read_power_ports", lambda: None)
    assert pegasus.power_off_imaging_train(sleep=lambda s: None) == (False, None)


def test_pegasus_power_off_waits_for_a_stale_report(monkeypatch):
    """2026-10-09 22:17: the read in the same second still showed the old
    levels; the box read all zeros when asked again."""
    reads = iter([{1: 100, 2: 100, 3: 100}, {1: 100, 2: 100, 3: 100}, {1: 0, 2: 0, 3: 0}])
    slept = []
    monkeypatch.setattr(pegasus, "_send_raw_command", lambda cmd: cmd)
    monkeypatch.setattr(pegasus, "read_power_ports", lambda: next(reads))
    ok, levels = pegasus.power_off_imaging_train(sleep=slept.append)
    assert ok is True and levels == {1: 0, 2: 0, 3: 0} and len(slept) == 2


# ------------------------------------------------------------- status block

def test_status_hardware_block_lists_pwi4_and_the_three_ports():
    ports = {1: ("camera", 0), 2: ("gemini", 100), 3: ("fan", 40), 4: ("Output4", 0)}
    out = suc.format_hardware_status("reachable, mount connected", ports)
    assert "PWI4      : reachable, mount connected" in out
    assert "Pegasus 1 : camera OFF" in out
    assert "Pegasus 2 : gemini ON" in out
    assert "Pegasus 3 : fan ON 40%" in out
    assert "Output4" not in out


def test_status_hardware_block_when_pegasus_unreachable():
    out = suc.format_hardware_status("unreachable", None)
    assert "PWI4      : unreachable" in out and "Pegasus   : unreachable" in out


def test_status_hardware_lines_never_raise(monkeypatch):
    def boom():
        raise OSError("unity down")
    monkeypatch.setattr(suc.pegasus, "read_power_port_details", boom)
    monkeypatch.setattr(suc, "pwi4_reach_state", lambda: "unreachable")
    assert "Pegasus   : unreachable" in suc.hardware_status_lines()


# ------------------------------------------------------------- ending

def test_power_down_after_close_does_both_and_pegasus_last(monkeypatch):
    order = []
    monkeypatch.setattr(suc.utl_shelly, "set_dehumidifier", lambda on: order.append(("dehum", on)))
    monkeypatch.setattr(suc.pegasus, "power_off_imaging_train",
                        lambda: order.append("pegasus") or (True, {1: 0, 2: 0, 3: 0}))
    monkeypatch.setattr(suc.pwi4_utils, "close_pwi4", lambda: order.append("pwi4") or "closed")
    posts = []
    monkeypatch.setattr(suc.social_server, "post_social_message", posts.append)
    suc._power_down_after_close()
    assert order == [("dehum", True), "pwi4", "pegasus"]
    assert "PWI4 closed" in posts
    assert any("Dehumidifier on" in p for p in posts)
    assert any("verified" in p for p in posts)


def test_power_down_reports_an_unverified_pegasus(monkeypatch):
    monkeypatch.setattr(suc.utl_shelly, "set_dehumidifier", lambda on: None)
    monkeypatch.setattr(suc.pegasus, "power_off_imaging_train", lambda: (False, {1: 0, 2: 100, 3: 0}))
    posts = []
    monkeypatch.setattr(suc.social_server, "post_social_message", posts.append)
    assert suc._power_off_pegasus_train() is False
    assert any("NOT verified" in p and "port 2=100" in p for p in posts)


def test_dehumidifier_failure_does_not_stop_the_pegasus_step(monkeypatch):
    def boom(on):
        raise OSError("relay unreachable")
    called = []
    monkeypatch.setattr(suc.utl_shelly, "set_dehumidifier", boom)
    monkeypatch.setattr(suc.pegasus, "power_off_imaging_train",
                        lambda: called.append(1) or (True, {1: 0, 2: 0, 3: 0}))
    monkeypatch.setattr(suc.pwi4_utils, "close_pwi4", lambda: "closed")
    monkeypatch.setattr(suc.social_server, "post_social_message", lambda m: None)
    suc._power_down_after_close()
    assert called == [1]


def test_a_pwi4_that_will_not_close_does_not_stop_the_pegasus_step(monkeypatch):
    def boom():
        raise RuntimeError("tasklist missing")
    called, posts = [], []
    monkeypatch.setattr(suc.utl_shelly, "set_dehumidifier", lambda on: None)
    monkeypatch.setattr(suc.pwi4_utils, "close_pwi4", boom)
    monkeypatch.setattr(suc.pegasus, "power_off_imaging_train",
                        lambda: called.append(1) or (True, {1: 0, 2: 0, 3: 0}))
    monkeypatch.setattr(suc.social_server, "post_social_message", posts.append)
    suc._power_down_after_close()
    assert called == [1] and any("could NOT be closed" in p for p in posts)


class _Tasks:
    """A fake tasklist/taskkill: PWI4 runs until it has been asked *polite_ok*
    (plain taskkill works) or forced."""
    def __init__(self, polite_ok):
        self.running, self.polite_ok, self.cmds = True, polite_ok, []

    def __call__(self, cmd, **kw):
        import types
        self.cmds.append(cmd[:2])
        if cmd[0] == "taskkill":
            if "/F" in cmd or self.polite_ok:
                self.running = False
            return types.SimpleNamespace(stdout="", returncode=0)
        return types.SimpleNamespace(stdout="PWI4.exe   1234 Console" if self.running else "INFO: No tasks", returncode=0)


def test_close_pwi4_polite_then_forced(monkeypatch):
    from hardware_control import pwi4_utils as pu
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(pu, "PWI4", lambda: type("P", (), {"mount_disconnect": lambda self: None})())
    polite = _Tasks(polite_ok=True)
    assert pu.close_pwi4(run=polite, sleep=lambda s: None) == "closed"
    assert ["taskkill", "/F"] not in polite.cmds
    stubborn = _Tasks(polite_ok=False)
    assert pu.close_pwi4(run=stubborn, sleep=lambda s: None, grace_s=3) == "closed"
    assert ["taskkill", "/F"] in stubborn.cmds
    gone = _Tasks(polite_ok=True); gone.running = False
    assert pu.close_pwi4(run=gone, sleep=lambda s: None) == "not_running"


def test_close_pwi4_refuses_under_pytest():
    from hardware_control import pwi4_utils as pu
    assert pu.close_pwi4(run=_Tasks(polite_ok=True), sleep=lambda s: None) == "failed"


def test_stop_sequence_reports_a_crash_instead_of_dying_silently(monkeypatch):
    def body():
        raise ConnectionRefusedError("PWI4 refused")
    monkeypatch.setattr(suc, "_emergency_stop_body", body)
    posts, pushes, noted = [], [], []
    monkeypatch.setattr(suc.social_server, "post_social_message", posts.append)
    monkeypatch.setattr(suc.pushover, "push_message",
                        lambda msg, *a, **kw: pushes.append((msg, kw.get("priority"))))
    # The conductor MUST be stubbed. Without this the except block's
    # _note_conductor() reaches the live conductor over HTTP and writes a real
    # ESTOP_FAILED into the observatory's safety journal: 40 of them between
    # 2026-09-25 and 2026-10-08, every one carrying this test's fake
    # "ConnectionRefusedError: PWI4 refused", and all of them indistinguishable
    # from a genuine failed emergency stop by anyone reading the journal.
    import iris.client as _ic
    monkeypatch.setattr(_ic, "post_event",
                        lambda event, *a, **k: noted.append(event) or None)
    suc._emergency_stop_sequence()          # must not raise
    assert noted == ["ESTOP_FAILED"]        # and it is a stub, not the real journal
    assert any("EMERGENCY STOP FAILED" in p and "PWI4 refused" in p for p in posts)
    assert pushes and pushes[0][1] == 2


# ------------------------------------------------------- image!! refusal

def test_image_cmd_refusal_is_loud_and_returns_false(monkeypatch):
    """2026-09-13: the first auto night was refused because N.I.N.A was still
    open, and the only trace was a Pushover message. A refusal must log,
    post to the feed, and tell the caller, so the scheduler never reads an
    unclaimed imaging state as a completed run."""
    posted, pushed = [], []
    monkeypatch.setattr(suc, "is_imaging", lambda: False)
    monkeypatch.setattr(suc, "is_nina_running", lambda: True)
    monkeypatch.setattr(suc.social_server, "post_social_message", lambda m: posted.append(m))
    monkeypatch.setattr(suc.pushover, "push_message", lambda m, priority=0: pushed.append(m))
    monkeypatch.setattr(suc.jobs, "spawn", lambda fn: pytest.fail("must not launch"))
    assert suc.image_cmd(["", "image!!", "1"], "iris") is False
    assert posted and "REFUSED" in posted[0] and "N.I.N.A" in posted[0]
    assert pushed and "REFUSED" in pushed[0]


# ------------------------------------------------------- blind park (2026-09-17)

from datetime import datetime, timedelta, timezone

T0 = datetime(2026, 9, 17, 0, 33, 37, tzinfo=timezone.utc)
CLEAR = dict(mount_state="not_parked",
             mount_motion={"connected": True, "tracking": True, "alt": 72.4},
             mount_powered=True, camera_ok=True,
             frame_roof_verdicts=["unknown"] * 3,
             open_confirmed=T0 - timedelta(hours=5, minutes=36),     # 18:57
             motion_possible=T0 - timedelta(hours=5, minutes=40),    # the open's own fire
             roof_plug=0, roof_lock_held=False, now=T0)


def test_blind_park_allowed_on_the_2026_09_17_evidence():
    assert suc.blind_park_refusal(**CLEAR) is None


def test_blind_park_allowed_with_no_fire_on_record():
    assert suc.blind_park_refusal(**dict(CLEAR, motion_possible=None)) is None


@pytest.mark.parametrize("change, word", [
    (dict(mount_state="unknown"), "PWI4"),
    (dict(mount_state="parked"), "PWI4"),
    (dict(mount_motion={"connected": False, "tracking": True, "alt": 72.4}), "not connected"),
    (dict(mount_motion={"connected": True, "tracking": False, "alt": 72.4}), "not be homed"),
    (dict(mount_motion={"connected": True, "tracking": False, "slewing": True, "alt": 40.0}),
     "FindHome"),
    (dict(mount_motion={"connected": True, "tracking": True, "alt": -48.7}), "not plausible"),
    (dict(mount_motion={}), "not connected"),
    (dict(mount_powered=None), "mount plug"),
    (dict(mount_powered=False), "mount plug"),
    (dict(camera_ok=False), "no frames"),
    (dict(frame_roof_verdicts=["unknown", "shut", "unknown"]), "SHUT"),
    (dict(open_confirmed=None), "no record"),
    (dict(open_confirmed=T0 - timedelta(hours=17)), "h ago"),
    (dict(motion_possible=T0 - timedelta(minutes=10)), "after it was last confirmed open"),
    (dict(roof_plug=1), "plug not confirmed OFF"),
    (dict(roof_plug=None), "plug not confirmed OFF"),
    (dict(roof_lock_held=True), "in progress"),
])
def test_blind_park_refuses(change, word):
    why = suc.blind_park_refusal(**dict(CLEAR, **change))
    assert why and word in why, why


@pytest.fixture
def stop_env(tmp_path, monkeypatch):
    """_emergency_stop_body with every hardware touch recorded, nothing real."""
    from fits_processing import frame_watcher
    from sentry import kasa_state
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(suc.utils, "set_install_dir", lambda: None)
    monkeypatch.setattr(suc, "ABORT_FLAG_PATH", str(tmp_path / "abort.flag"))
    monkeypatch.setattr(suc, "_kill_nina", lambda: None)
    monkeypatch.setattr(frame_watcher, "stop", lambda: None)
    monkeypatch.setattr(suc.time, "sleep", lambda s: None)
    monkeypatch.setattr(suc, "turn_inside_light_on", lambda d: None)
    monkeypatch.setattr(suc, "set_imaging_state", lambda s: None)
    monkeypatch.setattr(suc, "_power_down_after_close",
                        lambda pegasus=True: calls.append("power_down" if pegasus else "power_down_no_pegasus"))
    monkeypatch.setattr(suc, "_power_off_pegasus_train", lambda: calls.append("pegasus") or True)

    async def fake_map(*a, **k):
        return {"Telescope mount": "m", "Roof motor": "r", "Iris inside light": "l"}

    async def fake_do(dev_map, inst):
        calls.append(("kasa", dict(inst)))
        return {k: True for k in inst}

    calls, posts, pushes = [], [], []
    monkeypatch.setattr(suc.ku, "make_discovery_map", fake_map)
    monkeypatch.setattr(suc.ku, "kasa_do", fake_do)
    monkeypatch.setattr(suc.ku, "legacy_relay", lambda host: {"m": 1, "r": 0}[host])
    monkeypatch.setattr(suc.social_server, "post_social_message", posts.append)
    monkeypatch.setattr(suc.pushover, "push_message", lambda m, *a, **k: pushes.append(m))
    monkeypatch.setattr(suc, "_stop_mount_motion", lambda: calls.append("stop") or "stopped")
    # The conductor is asked, never reached: every post is recorded and
    # answered "unreachable" (None), which advisory mode lets proceed.
    import iris.client as _ic
    monkeypatch.setattr(_ic, "post_event",
                        lambda event, *a, **k: calls.append("conductor:" + event) or None)
    monkeypatch.setattr(suc.pwi4_utils, "park_scope", lambda: pytest.fail("blind park must not connect"))
    monkeypatch.setattr(suc, "_park_connected_mount", lambda: calls.append("park") or True)
    monkeypatch.setattr(suc, "_read_mount_motion",
                        lambda: calls.append("read") or {"connected": True, "tracking": True, "alt": 72.4})
    monkeypatch.setattr(suc.end, "do_main", lambda: calls.append("close") or True)
    monkeypatch.setattr(kasa_state, "last_detail",
                        {"camera": True, "per_frame": [{"roof": "unknown"}] * 3})
    now = datetime.now().astimezone()
    monkeypatch.setattr(suc.roof_evidence, "read", lambda: {
        "open_confirmed": now - timedelta(hours=5), "motion_possible": now - timedelta(hours=5, minutes=2)})

    def script(vision, mount):
        v, m = iter(vision), iter(mount)
        monkeypatch.setattr(suc, "get_status_with_lights", lambda: next(v))
        monkeypatch.setattr(suc.pwi4_utils, "mount_park_state", lambda: next(m))

    return calls, posts, pushes, script


BLIND = (False, False, False, None)


def test_stop_blind_parks_then_closes_on_a_fresh_read(stop_env):
    calls, posts, pushes, script = stop_env
    script([BLIND, (True, False, True, None)], ["not_parked", "parked"])
    suc._emergency_stop_body()
    assert calls.index("read") < calls.index("stop") < calls.index("park") < calls.index("close")
    assert "power_down_no_pegasus" in calls
    assert any("parking scope" in p for p in posts)


def test_stop_tells_the_conductor_before_anything_and_asks_before_the_park(stop_env):
    """ESTOP_REQUESTED is the first thing stop! does (2026-09-25); the blind
    park asks as a park with the blind assertion; the end is a note."""
    calls, posts, pushes, script = stop_env
    script([BLIND, (True, False, True, None)], ["not_parked", "parked"])
    suc._emergency_stop_sequence()
    conductor = [c for c in calls if isinstance(c, str) and c.startswith("conductor:")]
    assert calls[0] == "conductor:ESTOP_REQUESTED"
    assert conductor[1] == "conductor:MOUNT_MOVE_REQUESTED"
    assert calls.index("conductor:MOUNT_MOVE_REQUESTED") < calls.index("park")
    assert conductor[-1] == "conductor:ESTOP_DONE"


def test_stop_parks_under_mount_authority_when_the_conductor_is_unreachable(stop_env, monkeypatch):
    """Mount authority binding (2026-10-09): the physical stop never waits on
    the brain. The fixture's conductor is unreachable; the park still happens."""
    import iris.client as _ic
    monkeypatch.setattr(_ic, "mount_authority", lambda: True)
    calls, posts, pushes, script = stop_env
    script([BLIND, (True, False, True, None)], ["not_parked", "parked"])
    suc._emergency_stop_body()
    assert calls.index("conductor:MOUNT_MOVE_REQUESTED") < calls.index("park") < calls.index("close")
    assert any("stop! does not wait on the conductor" in p for p in posts)


def test_stop_obeys_a_conductor_that_answers_no_under_mount_authority(stop_env, monkeypatch):
    import iris.client as _ic
    monkeypatch.setattr(_ic, "mount_authority", lambda: True)
    calls, posts, pushes, script = stop_env

    def answer(event, *a, **k):
        calls.append("conductor:" + event)
        if event == "MOUNT_MOVE_REQUESTED":
            return {"accepted": False, "guard": "roof_open: roof not confirmed open"}
        return None
    monkeypatch.setattr(_ic, "post_event", answer)
    script([BLIND, BLIND], ["not_parked", "not_parked"])
    suc._emergency_stop_body()
    assert "park" not in calls and "close" not in calls
    assert any("conductor refused" in p for p in posts)


def test_stop_blind_refusal_stops_tracking_and_pushes_once(stop_env, monkeypatch):
    calls, posts, pushes, script = stop_env
    monkeypatch.setattr(suc.ku, "legacy_relay", lambda host: {"m": 1, "r": 1}[host])   # roof plug ON
    script([BLIND], ["not_parked"])
    suc._emergency_stop_body()
    assert "stop" in calls and "park" not in calls and "close" not in calls
    assert len(pushes) == 1 and "roof motor plug not confirmed OFF" in pushes[0]


# ------------------------------------------------- end-of-night snr words

def test_end_of_night_snr_names_its_target_where_the_parser_reads_it():
    """2026-09-24: a two-target night analysed m33 twice and ngc7380 never,
    because the target was passed at index 1 and read from words[2:]."""
    for dso in ("ngc7380", "m33"):
        words = suc.eon_snr_words(dso)
        assert " ".join(words[2:]).strip() == dso          # what _snr_run_locked reads
    assert " ".join(suc.eon_snr_words(None)[2:]).strip() == ""


def test_light_curve_monitors_are_not_given_snr(monkeypatch):
    """A Cepheid monitor gets its light curve, not a convergence curve (owner 2026-10-28)."""
    import cmd_processing.super_user_commands as suc
    queue = {"hubblev1": {"dso": "hubblev1", "lightcurve": True}, "ic410": {"dso": "ic410"}}
    monkeypatch.setattr(suc.instructions, "get_instruction_by_dso", lambda d: queue.get(d))
    assert suc.eon_lightcurve_targets(["melotte15", "hubblev1", "ic410"]) == ["hubblev1"]


def test_stop_switches_the_train_off_before_the_roof_moves(stop_env):
    """Owner, 2026-11-03: a stop! closes like a normal night, ports off first
    (the fan running made both stop! closes' audio read "bad")."""
    calls, posts, pushes, script = stop_env
    script([(True, False, True, None), (True, False, True, None)], ["parked", "parked"])
    suc._emergency_stop_body()
    assert calls.index("pegasus") < calls.index("close")
    assert calls.count("pegasus") == 1 and "power_down_no_pegasus" in calls


def test_power_down_can_leave_the_pegasus_step_out(monkeypatch):
    order = []
    monkeypatch.setattr(suc.utl_shelly, "set_dehumidifier", lambda on: order.append(("dehum", on)))
    monkeypatch.setattr(suc.pegasus, "power_off_imaging_train",
                        lambda: order.append("pegasus") or (True, {1: 0, 2: 0, 3: 0}))
    monkeypatch.setattr(suc.pwi4_utils, "close_pwi4", lambda: order.append("pwi4") or "closed")
    monkeypatch.setattr(suc.social_server, "post_social_message", lambda m: None)
    suc._power_down_after_close(pegasus=False)
    assert order == [("dehum", True), "pwi4"]


# ---- 2026-12-17: N.I.N.A aborted at its connect step, before FindHome ----------------
# The mount, powered and never homed, read altitude -48.7 with the scope at park;
# stop! believed it over the camera and drove the parked scope off its pose.

def test_stop_does_not_park_a_scope_the_camera_sees_at_park():
    assert suc.stop_park_decision(True, "not_parked", -48.7) == "camera"
    assert suc.stop_park_decision(True, "not_parked", 40.0) == "camera"


def test_stop_refuses_to_park_an_unhomed_mount_off_park():
    assert suc.stop_park_decision(False, "not_parked", -48.7) == "refuse"
    assert suc.stop_park_decision(False, "not_parked", None) == "refuse"


def test_stop_parks_the_ordinary_case_and_moves_nothing_otherwise():
    assert suc.stop_park_decision(False, "not_parked", 52.0) == "park"
    assert suc.stop_park_decision(True, "parked", 1.0) == "none"
    assert suc.stop_park_decision(False, "unknown", None) == "none"


def test_mount_position_plausible_bounds():
    assert suc.mount_position_plausible(1.0) and suc.mount_position_plausible(89.9)
    assert not suc.mount_position_plausible(-48.7)
    assert not suc.mount_position_plausible("x")


def _camera_park(monkeypatch, *, still_parked, power_off):
    posts = []
    monkeypatch.setattr(suc, "_stop_mount_motion", lambda: "stopped")
    monkeypatch.setattr(suc.social_server, "post_social_message", posts.append)
    monkeypatch.setattr(suc.time, "sleep", lambda s: None)
    monkeypatch.setattr(suc, "get_status_with_lights", lambda: (still_parked, False, True, None))

    async def kasa_do(dev_map, wants, retry=None):
        assert wants == {"Telescope mount": "off"}
        return {"Telescope mount": power_off}
    monkeypatch.setattr(suc.ku, "kasa_do", kasa_do)
    out = suc._keep_camera_park({"devices": 1}, {"alt": -48.7}, True, "not_parked")
    return out, posts


def test_camera_park_cuts_mount_power_and_rests_on_the_camera(monkeypatch):
    out, posts = _camera_park(monkeypatch, still_parked=True, power_off=True)
    assert out == (True, "unknown")
    assert suc._scope_confirmed_parked(out[1], out[0])          # the roof may close on vision
    assert any("Not parking" in p for p in posts)


def test_camera_park_leaves_the_roof_open_when_power_off_is_not_confirmed(monkeypatch):
    out, _ = _camera_park(monkeypatch, still_parked=True, power_off=False)
    assert out == (True, "not_parked")
    assert not suc._scope_confirmed_parked(out[1], out[0])


def test_camera_park_hands_back_when_the_scope_left_its_pose(monkeypatch):
    out, _ = _camera_park(monkeypatch, still_parked=False, power_off=True)
    assert out == (False, "not_parked")


def test_capture_lost_needs_two_checks_running_and_resets():
    m, lost = suc.capture_lost_verdict(False, 0)
    assert (m, lost) == (1, False)
    m, lost = suc.capture_lost_verdict(False, m)
    assert (m, lost) == (2, True)
    assert suc.capture_lost_verdict(True, 1) == (0, False)


def test_connect_equipment_gets_three_attempts():
    from nina_gen import nina_sequence_gen as g
    seq = {"Items": {"$values": [
        {"$type": "NINA.Plugins.Connector.Instructions.ConnectEquipment, NINA.Plugins.Connector",
         "Attempts": 1, "ErrorBehavior": 2},
        {"$type": "NINA.Sequencer.SequenceItem.Telescope.FindHome, NINA.Sequencer", "Attempts": 1}]}}
    assert g.retry_connect(seq) == 1
    items = seq["Items"]["$values"]
    assert items[0]["Attempts"] == 3 and items[0]["ErrorBehavior"] == 2
    assert items[1]["Attempts"] == 1
