"""Each night's lights get the flat session nearest in date (2026-12-18).

NGC 2403's first G stack carried a ring: a dust donut on the G filter sits in
a different place in every flat session, and one master from the newest three
sets corrected for none of them.
"""
from datetime import date
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("astropy")
from stacking import stacker  # noqa: E402


def lights(night, n=2, target="ngc2403"):
    return [Path("/t/%s/cdk17/%s/LIGHT/l%d.fits" % (target, night, i)) for i in range(n)]


def flats(night, n=20):
    return [Path("/t/cdk17/%s/FLAT/f%02d.fits" % (night, i)) for i in range(n)]


def test_a_night_takes_its_own_flats_and_the_nearest_otherwise():
    fl = flats("2026-11-23") + flats("2026-12-11") + flats("2026-12-17")
    li = lights("2026-12-17") + lights("2026-12-13") + lights("2026-10-01")
    got = stacker.nearest_flat_sets(li, fl)
    used = {p.parent.parent.name: fs[0].parent.parent.name for p, fs in got.items()}
    assert used == {"2026-12-17": "2026-12-17", "2026-12-13": "2026-12-11", "2026-10-01": "2026-11-23"}
    assert len(got[li[0]]) == 20


def test_a_tie_goes_to_the_later_session_and_a_thin_one_is_no_candidate():
    fl = flats("2026-12-10") + flats("2026-12-14") + flats("2026-12-12", n=3)
    got = stacker.nearest_flat_sets(lights("2026-12-12"), fl)
    assert {fs[0].parent.parent.name for fs in got.values()} == {"2026-12-14"}


def test_frames_outside_the_dated_layout_are_left_to_the_one_master():
    odd = [Path("/x/some/l.fits"), Path("/t/m1/cdk17/notadate/LIGHT/l.fits")]
    assert stacker.nearest_flat_sets(odd, flats("2026-12-17")) == {}
    assert stacker.nearest_flat_sets(lights("2026-12-17"), [Path("/flats/G/f.fits")] * 9) == {}
    assert stacker._night_of("/t/cdk17/2026-12-17/FLAT/f.fits", "FLAT") == date(2026, 12, 17)


def _write(path, data, filt="G"):
    from astropy.io import fits
    path.parent.mkdir(parents=True, exist_ok=True)
    h = fits.Header()
    h["FILTER"], h["GAIN"], h["OFFSET"], h["EXPTIME"] = filt, 0, 10, 1.0
    fits.writeto(path, data.astype(np.float32), h, overwrite=True)
    return path


def test_stack_divides_each_night_by_its_own_flat(tmp_path, monkeypatch):
    # two flat sessions, each with its own "dust" patch; the lights carry the
    # patch of their own night, so a matched stack comes out level.
    monkeypatch.setattr(stacker, "SCRATCH", tmp_path / "scratch", raising=False)
    rng = np.random.default_rng(0)
    shape = (64, 64)
    root = tmp_path / "Targets"
    li, fl = [], []
    for night, sl in (("2026-12-11", np.s_[5:15, 5:15]), ("2026-12-17", np.s_[40:50, 40:50])):
        resp = np.ones(shape, np.float32)
        resp[sl] = 0.8
        for i in range(6):
            fl.append(_write(root / "cdk17" / night / "FLAT" / ("f%d.fits" % i),
                             20000 * resp + rng.normal(0, 5, shape)))
        for i in range(3 if night == "2026-12-17" else 0):   # lights on the last night only
            li.append(_write(root / "obj" / "cdk17" / night / "LIGHT" / ("l%d.fits" % i),
                             1000 * resp + rng.normal(0, 2, shape)))
    from configs import config
    monkeypatch.setattr(config, "data", lambda: {"calibration": {"flat_root": str(root / "cdk17")}})
    kw = dict(flat_paths=fl, register=False, max_fwhm_multiplier=None, min_star_fraction=None)
    out, info = stacker.stack(li, **kw)
    assert info["flat_sets"] == {"2026-12-17": "2026-12-17"}
    assert float(out.max() - out.min()) / float(np.median(out)) < 0.03
    monkeypatch.setattr(config, "data", lambda: {"calibration": {
        "flat_root": str(root / "cdk17"), "flat_match": "newest"}})
    old, info2 = stacker.stack(li, **kw)
    assert info2["flat_sets"] == {}
    assert float(old.max() - old.min()) / float(np.median(old)) > 0.08
