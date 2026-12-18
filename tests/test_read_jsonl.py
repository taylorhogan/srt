"""A damaged line in a .jsonl log does not sink its reader (2026-12-17).

The PC went down mid-append on 2026-12-15 and left NUL bytes in front of one
record of rain_log.jsonl; `seen` failed on it every time after.
"""
import pytest

pytest.importorskip("numpy")      # CI installs pytest alone
pytest.importorskip("astropy")
from scripts import sky_transparency_report as tr  # noqa: E402


def test_nul_padding_is_stripped_and_garbage_is_skipped(tmp_path):
    p = tmp_path / "rain_log.jsonl"
    p.write_bytes(b'{"t": "a", "moving_pct": 1.0}\n'
                  + b"\x00" * 132 + b'{"t": "b", "moving_pct": 2.0}\n'
                  + b'{"t": "c", "moving\n'
                  + b"\n"
                  + b"\xff\xfe not json\n"
                  + b'{"t": "d", "moving_pct": null}\n')
    assert [r["t"] for r in tr.read_jsonl(p)] == ["a", "b", "d"]


def test_rain_spans_survives_a_damaged_log(tmp_path, monkeypatch):
    p = tmp_path / "rain_log.jsonl"
    p.write_bytes(b"\x00" * 40 + b'{"t": "2026-12-15T16:45:03+00:00", "night": false, "moving_pct": null}\n')
    monkeypatch.setattr(tr, "RAIN_LOG", str(p))
    assert tr.rain_spans("2026-12-15") == [] or isinstance(tr.rain_spans("2026-12-15"), list)
