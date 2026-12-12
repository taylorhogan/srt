"""The roof check before the unpark of a gap park (2026-12-12): the unpark runs
only on a fresh read of an open roof AND the conductor's yes; a read that
cannot answer is retried, a roof read shut is not; a refusal rings and runs
the configured action; a crash is a refusal."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from end_points import handover_roof_check as h


def _run(reads, asks=None, tries=3):
    reads, asks, slept, asked = list(reads), list(asks or []), [], []

    def read():
        r = reads.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def ask(*ev):
        asked.append(ev)
        return asks.pop(0)

    ok, why = h.check(read, ask, tries, 180, sleep=slept.append)
    return ok, why, slept, asked


def test_open_and_allowed_passes_at_once():
    ok, why, slept, asked = _run([(True, False, True)], [(True, None)])
    assert ok and slept == [] and asked == [(True, False, True)]


def test_an_unknown_read_is_retried_and_a_later_open_passes():
    ok, why, slept, _ = _run([(True, False, False), RuntimeError("camera"), (True, False, True)],
                             [(True, None)])
    assert ok and slept == [180, 180] and "try 3" in why


def test_never_confirmed_refuses_without_asking():
    ok, why, slept, asked = _run([(True, False, False)] * 3)
    assert not ok and asked == [] and slept == [180, 180]
    assert "could not confirm" in why


def test_a_roof_read_shut_refuses_at_once():
    ok, why, slept, asked = _run([(True, True, False)])
    assert not ok and slept == [] and asked == [] and "SHUT" in why


def test_the_conductor_refusing_refuses_even_with_an_open_read():
    ok, why, slept, _ = _run([(True, False, True)] * 2, [(False, "roof_open"), (False, "ESTOP")], tries=2)
    assert not ok and "conductor refused: ESTOP" in why and slept == [180]


def test_an_unparked_looking_scope_does_not_block_an_open_roof():
    ok, *_ = _run([(False, False, True)], [(True, None)])
    assert ok


def test_settings_defaults_and_overrides():
    assert h.settings({})["on_fail"] == "stop" and h.settings({})["tries"] == 3
    s = h.settings({"nina": {"handover_roof_check": {"on_fail": "abort", "tries": 0}}})
    assert s["on_fail"] == "abort" and s["tries"] == 1 and s["retry_s"] == 180


def test_main_exit_codes_and_the_refusal_action(monkeypatch):
    import types
    from configs import config
    monkeypatch.setattr(config, "data", lambda: {"nina": {"handover_roof_check": {"retry_s": 0}}})
    monkeypatch.setitem(sys.modules, "cmd_processing.jobs", types.SimpleNamespace(adopt_imaging_job=lambda: None))
    said = []
    monkeypatch.setitem(sys.modules, "cmd_processing.social_server",
                        types.SimpleNamespace(post_social_message=said.append))
    import cmd_processing
    monkeypatch.setattr(cmd_processing, "jobs", sys.modules["cmd_processing.jobs"], raising=False)
    monkeypatch.setattr(cmd_processing, "social_server", sys.modules["cmd_processing.social_server"], raising=False)
    refused = []
    monkeypatch.setattr(h, "_refuse", lambda why, slot, on_fail: refused.append((why, slot, on_fail)))
    monkeypatch.setattr(h, "_ask", lambda *ev: (True, None))

    monkeypatch.setattr(h, "_read", lambda: (True, False, True))
    assert h.main(["x", "2"]) == h.EXIT_OPEN and refused == [] and "slot 2" in said[-1]

    monkeypatch.setattr(h, "_read", lambda: (True, True, False))
    assert h.main(["x", "2"]) == h.EXIT_REFUSED
    assert refused[-1] == ("vision reads the roof SHUT", "2", "stop")

    def boom():
        raise RuntimeError("no config")
    monkeypatch.setattr(config, "data", boom)
    assert h.main(["x", "3"]) == h.EXIT_REFUSED
    assert "the check itself failed" in refused[-1][0] and refused[-1][2] == "stop"
