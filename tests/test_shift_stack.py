"""Shift-and-stack finds a mover no single frame shows (2026-12-18)."""
import math

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
from photometry import shift_stack as ss  # noqa: E402


def test_the_velocity_grid_is_an_annulus_on_a_square_lattice():
    v = ss.velocity_grid(10, 2, min_rate=3)
    r = np.hypot(v[:, 0], v[:, 1])
    assert r.max() <= 10 and r.min() >= 3 and len(v) == len({tuple(x) for x in v})
    assert [0.0, 0.0] not in v.tolist() and [10.0, 0.0] in v.tolist()
    assert ss.grid_step(2.0, 3.0, smear=1.0) == 3.0


def test_bins_and_shifts_do_not_wrap():
    a = np.arange(16, dtype=np.float32).reshape(4, 4)
    assert ss.bin_frame(a, 2).tolist() == [[2.5, 4.5], [10.5, 12.5]]
    acc = np.zeros((4, 4), np.float32)
    ss._add_shifted(acc, a, 3, 0)                 # acc[y, x] += a[y, x + 3]
    assert acc[:, 0].tolist() == a[:, 3].tolist() and acc[:, 1:].sum() == 0


def _night(n=16, shape=(120, 160), seed=1):
    rng = np.random.default_rng(seed)
    static = np.full(shape, 100.0, np.float32)
    yy, xx = np.mgrid[:shape[0], :shape[1]]
    for _ in range(25):                                         # stars
        cx, cy, f = rng.uniform(5, shape[1] - 5), rng.uniform(5, shape[0] - 5), rng.uniform(500, 5000)
        static += f * np.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * 1.3 ** 2)) / (2 * math.pi * 1.3 ** 2)
    times = list(np.linspace(0.0, 2.0, n))
    filters = ["L"] * n
    frames = [static + rng.normal(0, 3.0, shape).astype(np.float32) for _ in range(n)]
    return frames, times, filters


def test_a_mover_below_any_single_frame_is_found_at_its_motion():
    frames, times, filters = _night()
    vel = (14.0, -8.0)                                          # px/hour
    # peak 4.5 counts on a 3-count sky: 1.5 sigma a pixel in one frame
    flux = 4.5 * 2 * math.pi * 1.3 ** 2
    inj = ss.inject(frames, times, [1.0] * len(frames), 80.0, 60.0, vel, flux, fwhm_px=3.06, t0=1.0)
    prep = ss.prepare(inj, times, filters, fwhm_px=3.0)
    vels = ss.velocity_grid(20, 2.0, min_rate=3)
    best, idx = ss.search(prep, vels, device="cpu")
    found, _rej = ss.candidates(prep, best, idx, vels, threshold=7.0)
    assert found, "nothing found"
    c = found[0]
    assert math.hypot(c["x"] - 80, c["y"] - 60) <= 2 and abs(c["vx"] - 14) <= 2 and abs(c["vy"] + 8) <= 2
    assert c["snr"] > 9 and c["n_above"] >= 10
    assert 0.6 * flux < c["flux"] < 1.4 * flux                  # the PSF-fitted flux comes back
    # and with nothing injected, nothing is found
    prep0 = ss.prepare(frames, times, filters, fwhm_px=3.0)
    best0, idx0 = ss.search(prep0, vels, device="cpu")
    assert ss.candidates(prep0, best0, idx0, vels, threshold=7.0)[0] == []


def test_one_bright_frame_is_not_an_object():
    assert "two frames" in ss.vet({"n": 12, "n_above": 9, "top2": 0.9})
    assert "seen in" in ss.vet({"n": 20, "n_above": 5, "top2": 0.2})
    assert "cover" in ss.vet({"n": 3, "n_above": 3, "top2": 0.4})
    assert ss.vet({"n": 20, "n_above": 12, "top2": 0.2}) == ""


def test_a_faint_mover_is_found_under_a_bright_ones_echoes():
    frames, times, filters = _night(seed=3)
    peak = 2 * math.pi * 1.3 ** 2
    inj = ss.inject(frames, times, [1.0] * len(frames), 60.0, 40.0, (12.0, 6.0), 400 * peak, 3.06, t0=1.0)
    inj = ss.inject(inj, times, [1.0] * len(frames), 110.0, 80.0, (-10.0, 14.0), 4.5 * peak, 3.06, t0=1.0)
    prep = ss.prepare(inj, times, filters, fwhm_px=3.0)
    vels = ss.velocity_grid(20, 2.0, min_rate=3)
    found, _rej, _best = ss.find_all(prep, vels, threshold=7.0, device="cpu")
    spots = sorted((round(c["x"] / 10), round(c["y"] / 10)) for c in found)
    assert spots == [(6, 4), (11, 8)], [(c["x"], c["y"], c["snr"]) for c in found]


def test_light_that_stays_put_is_not_a_mover():
    # a faint static streak along the trial motion: every frame has it, so a
    # motion along it stacks, but it is still there after the "object" left
    frames, times, filters = _night(seed=5)
    n = len(frames)
    yy, xx = np.mgrid[:120, :160]
    streak = 4.0 * np.exp(-((xx - 80) ** 2) / (2 * 1.3 ** 2)) * ((yy > 30) & (yy < 90))
    # it is not in the static median only if it differs frame to frame: shift it a pixel either way
    withs = [f + np.roll(streak, (i % 3) - 1, axis=1).astype(np.float32) * (1.0 + 0.5 * (i % 2)) for i, f in enumerate(frames)]
    prep = ss.prepare(withs, times, filters, fwhm_px=3.0)
    vels = ss.velocity_grid(20, 2.0, min_rate=3)
    found, rejected, _b = ss.find_all(prep, vels, threshold=7.0, device="cpu")
    assert found == [], [(c["x"], c["y"], c["vx"], c["vy"], c["snr"]) for c in found]
    assert any("stays" in r.get("why", "") or "not a point" in r.get("why", "") for r in rejected) or not rejected
    c = {"x": 80, "y": 60, "vx": 0.0, "vy": 14.0, "snr": 10.0,
         "frames": [{"i": i, "x": 80, "y": int(round(60 + 14.0 * prep["t"][i]))} for i in range(n)]}
    assert ss.off_track_snr(prep, c) is not None
    assert ss.off_track_snr(prep, dict(c, vx=0.0, vy=0.5)) is None       # too slow to have left


def test_a_crowded_field_is_solved_from_the_cameras_known_scale_and_angle():
    import math
    from scripts import asteroid_search as a
    rng = np.random.default_rng(3)
    cat = rng.uniform(-1200, 1200, (900, 2))                    # tangent plane, arcsec
    for rot in (-70.3, 111.2):                                  # as mounted, and after a flip
        r = math.radians(rot)
        R = 1.0505 * np.array([[math.cos(r), -math.sin(r)], [math.sin(r), math.cos(r)]])
        t = np.array([37.0, -212.0])                            # the pointing error
        pix = (cat - t) @ np.linalg.inv(R).T + np.array([1197.0, 798.0])
        inside = (pix[:, 0] > 0) & (pix[:, 0] < 2394) & (pix[:, 1] > 0) & (pix[:, 1] < 1597)
        xy = pix[inside][:400] + rng.normal(0, 0.2, (min(400, inside.sum()), 2))
        xy = np.vstack([xy, rng.uniform(0, 1500, (60, 2))])     # stars the catalogue lacks
        sol = a.solve_from_prior(xy, cat[:, 0], cat[:, 1], 1.0505, 10.0, 20.0)
        assert sol is not None and sol["n_match"] > 200 and sol["rms_arcsec"] < 0.6
        back = (np.array(sol["M"]) @ np.array([pix[inside][0][0], pix[inside][0][1], 1.0]))[:2]
        assert np.hypot(*(back - cat[inside][0])) < 1.0
    assert a.solve_from_prior(rng.uniform(0, 1500, (300, 2)), cat[:, 0], cat[:, 1], 1.0505, 0, 0) is None


def test_a_mover_on_the_frames_edge_is_not_an_object():
    frames, times, filters = _night()
    flux = 9.0 * 2 * math.pi * 1.3 ** 2
    inj = ss.inject(frames, times, [1.0] * len(frames), 80.0, 6.0, (14.0, 0.0), flux, fwhm_px=3.06, t0=1.0)
    prep = ss.prepare(inj, times, filters, fwhm_px=3.0)
    vels = ss.velocity_grid(20, 2.0, min_rate=3)
    best, idx = ss.search(prep, vels, device="cpu")
    found, rej = ss.candidates(prep, best, idx, vels, threshold=7.0)
    assert found == [] and any("edge" in r["why"] for r in rej)


def test_a_faint_track_in_a_bright_stars_glare_is_not_an_object():
    static = np.zeros((80, 120), bool)
    yy, xx = np.mgrid[:80, :120]
    static[(yy - 40) ** 2 + (xx - 60) ** 2 <= 7 ** 2] = True        # a saturated star
    static[10, 10] = static[10, 11] = True                          # an ordinary one: no zone
    g = ss.glare_zone(static)
    assert g[40, 60 + 15] and not g[40, 60 + 19] and not g[10, 14]
    prep = {"glare": g}
    beside = {"frames": [{"i": i, "x": 60 + 12, "y": 36 + i} for i in range(10)]}
    crossing = {"frames": [{"i": i, "x": 20 + 8 * i, "y": 40} for i in range(10)]}
    assert ss.glare_share(prep, beside) == 1.0                      # creeps along the halo's edge
    assert ss.glare_share(prep, crossing) <= ss.GLARE_MAX_SHARE     # an asteroid passing through
    assert ss.glare_share({}, beside) == 0.0
