"""sentry/camera_host: a camera that changed address is found by its name."""
import json

from sentry import camera_host as ch

CAMS = [{"ip": "192.168.87.57", "alias": "Iris cam"},
        {"ip": "192.168.87.78", "alias": "Iris North"},
        {"ip": "192.168.87.52", "alias": "Sky camera"}]


def _resolve(tmp_path, up, cams=CAMS, default="192.168.87.65", now=lambda: 1000.0, calls=None):
    def discover():
        if calls is not None:
            calls.append(1)
        return cams
    return ch.resolve("Iris cam", default, cache_path=str(tmp_path / "hosts.json"),
                      answers=lambda h: h in up, discover=discover, now=now)


def setup_function(_):
    ch._failed_at.clear()


def test_pick_needs_exactly_one_camera_of_that_name():
    assert ch.pick(CAMS, "iris cam ") == "192.168.87.57"
    assert ch.pick(CAMS, "Basement camera") is None
    assert ch.pick(CAMS + [{"ip": "192.168.87.9", "alias": "Iris cam"}], "Iris cam") is None
    assert ch.pick(None, "Iris cam") is None


def test_an_answering_default_is_used_without_discovery(tmp_path):
    calls = []
    assert _resolve(tmp_path, {"192.168.87.65"}, calls=calls) == "192.168.87.65"
    assert calls == []


def test_a_moved_camera_is_found_by_name_and_remembered(tmp_path):
    calls = []
    assert _resolve(tmp_path, {"192.168.87.57"}, calls=calls) == "192.168.87.57"
    saved = json.loads((tmp_path / "hosts.json").read_text())
    assert saved["Iris cam"]["ip"] == "192.168.87.57" and saved["Iris cam"]["was"] == "192.168.87.65"
    # the next read goes straight to the remembered address
    assert _resolve(tmp_path, {"192.168.87.57"}, calls=calls) == "192.168.87.57"
    assert len(calls) == 1


def test_a_camera_nobody_finds_keeps_its_address_and_is_not_asked_every_read(tmp_path):
    calls = []
    t = [1000.0]
    for _ in range(3):
        assert _resolve(tmp_path, set(), cams=[], calls=calls, now=lambda: t[0]) == "192.168.87.65"
    assert len(calls) == 1
    t[0] += ch.RETRY_AFTER_S + 1
    _resolve(tmp_path, set(), cams=[], calls=calls, now=lambda: t[0])
    assert len(calls) == 2


def test_a_found_address_that_does_not_answer_is_not_adopted(tmp_path):
    assert _resolve(tmp_path, set()) == "192.168.87.65"
    assert not (tmp_path / "hosts.json").exists()


def test_the_vision_grab_and_the_audio_capture_look_the_camera_up():
    import inspect
    import pytest
    pytest.importorskip("kasa")
    pytest.importorskip("cv2")
    try:
        from sentry import kasa_audio, kasa_state
    except Exception as e:  # noqa: BLE001 -- no private config on a bare runner
        pytest.skip("observatory modules not importable here: %s" % e)
    assert "camera_host.resolve" in inspect.getsource(kasa_state._grab)
    assert "camera_host.resolve" in inspect.getsource(kasa_audio.capture_av)
