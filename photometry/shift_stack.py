"""Faint moving objects by shift-and-stack (synthetic tracking), 2026-12-18.

A main-belt asteroid crosses this camera at ~100 px an hour: too faint for a
single frame, it adds up when a night's frames are stacked along ITS motion
instead of the stars'. The motion is unknown, so every motion in a grid is
tried, and the GPU is what makes that a matter of minutes.

    prepare(frames, times_h, filters)   registered frames -> static sky removed,
                                        one flux scale, a noise map per frame
    search(prep, velocities)            the best S/N and its motion, per pixel
    candidates(prep, best, idx, vels)   peaks -> vetted, de-duplicated objects
    velocity_grid(...)                  the trial motions                 pure

Conventions: arrays are (y, x); positions are pixels of the (binned) reference
frame at the reference time t0 (hours); a motion is (vx, vy) in px/hour, so an
object sits at p0 + v (t - t0). Frames are in "reference filter" flux units
after prepare(), whatever filter each was shot in.

The static sky is each filter's own median (a mover covers a pixel in too few
frames to move a median), scaled per frame; what is left is divided by a
per-pixel noise that is the frame's own times a map of how much noisier that
pixel is than the sky across the night (bright stars, the galaxy), and the
cores that never subtract clean are masked. The detection statistic is the
matched filter for a point source: sum(k * D / var) / sqrt(sum(k^2 * 1 / var)).
"""
from __future__ import annotations

import math
from typing import Optional

import numpy as np

# A wrong motion lines up one or two frames of a bright mover; a real object is
# in most of the frames its track crosses.
VET_MIN_FRAMES = 5
VET_MIN_FRACTION = 0.4        # of the frames covering the track, above 1 sigma
VET_TOP2_MAX = 0.5            # share of the total signal from the two best frames
NOISE_RATIO_MASK = 4.0        # a pixel this much noisier than the sky is masked
# Static light this many frame-sigmas above the sky is masked outright: a
# star's core never subtracts clean (seeing changes frame to frame, and the
# filters' images sit apart along the zenith line by atmospheric dispersion,
# which in a sequence shot L, R, G, B reads as every bright star drifting
# slowly). The temporal noise map alone misses a residual that is large in a
# minority of frames. A mover crossing a star loses those frames, no more.
# (Masking deeper costs real objects: at 6 a V 20.1 asteroid found at 12 was
# lost. Faint light that stays put is caught by off_track_snr instead.)
STATIC_MASK_SIGMAS = 12.0
# A mover leaves: where it was an hour ago there is nothing now. Light that
# is still there when the object should be elsewhere is not a mover (a
# reflection ghost drifting with the pointing, docs/GHOST_REFLECTION.md, came
# back as four or five slow objects on NGC 1055). Rejected when the signal
# at its positions in the frames where it should be at least OFF_TRACK_FWHM
# away is this share of its own.
OFF_TRACK_FWHM = 2.0
OFF_TRACK_MAX = 0.35
# An asteroid is a point: stacked at its own motion, nothing is left 2.5 FWHM
# from it. The ghost is a streak 50 px long that drifts as a whole, so the
# off-track test passes it (it does leave) while a point on a ring around the
# "object" is nearly as bright as the object. Rejected when the brightest of
# 24 ring points has this share of the centre's S/N.
# The last rows and columns of a registered frame are where its warp meets
# its border: a fixed detector edge drifts against the stars with the
# pointing and reads as a slow, bright mover (NGC 7790's 10 s series,
# 2026-10-20: S/N 100 four rows from the bottom edge on two nights).
EDGE_PX = 8
# A saturated star's halo and spikes change shape through the night (seeing,
# focus, the filter), and what is left of them after the fixed sky comes off
# creeps along the halo's edge like a slow mover: NGC 2276, 2026-11-15, S/N
# 12.8 in 40 of 53 frames, 15" from a saturated star, a point by the ring
# test and with no light left behind. The glare zone is every blob of the
# static mask at least GLARE_MIN_R px in equivalent radius, grown by
# GLARE_PX; a track with more than GLARE_MAX_SHARE of its frames inside is
# not an object. An asteroid crossing the zone on its way elsewhere is kept.
GLARE_MIN_R = 5.0
GLARE_PX = 10
GLARE_MAX_SHARE = 0.5
# A bright asteroid is its own blob: a filter with three frames has a fixed
# sky that IS one of them at each pixel, so Megaira (S/N 4380) sat in its own
# "glare" for 11 of 19 frames. The halo residuals are faint; the test is for
# faint candidates only.
GLARE_SNR_BELOW = 30.0
RING_FWHM = 2.5
RING_MAX = 0.4


# --------------------------------------------------------------------------- pure

def velocity_grid(max_rate: float, step: float, min_rate: float = 0.0) -> np.ndarray:
    """(N, 2) trial motions (vx, vy) in px/hour: a square grid of *step* cut to
    the annulus min_rate <= |v| <= max_rate. Pure."""
    n = int(math.floor(max_rate / step))
    ax = np.arange(-n, n + 1, dtype=np.float64) * step
    vx, vy = np.meshgrid(ax, ax)
    r = np.hypot(vx, vy)
    keep = (r <= max_rate + 1e-9) & (r >= min_rate - 1e-9)
    return np.stack([vx[keep], vy[keep]], axis=1)


def grid_step(span_h: float, fwhm_px: float, smear: float = 0.7) -> float:
    """The motion step (px/hour) that smears a source by *smear* x FWHM at most
    over half the run either side of t0. Pure."""
    return 2.0 * smear * fwhm_px / max(span_h, 1e-6)


def gaussian_kernel(fwhm_px: float) -> np.ndarray:
    s = max(fwhm_px, 1.0) / 2.3548
    r = max(2, int(math.ceil(3 * s)))
    y, x = np.mgrid[-r:r + 1, -r:r + 1]
    k = np.exp(-(x * x + y * y) / (2 * s * s))
    return (k / k.sum()).astype(np.float32)


def bin_frame(a: np.ndarray, b: int) -> np.ndarray:
    """Mean-bin by *b*; a block with any NaN is NaN. Pure."""
    if b <= 1:
        return a.astype(np.float32, copy=False)
    h, w = (a.shape[0] // b) * b, (a.shape[1] // b) * b
    return a[:h, :w].reshape(h // b, b, w // b, b).mean(axis=(1, 3)).astype(np.float32)


def _mad_sigma(a: np.ndarray) -> float:
    a = a[np.isfinite(a)]
    if a.size == 0:
        return float("nan")
    med = np.median(a)
    return float(1.4826 * np.median(np.abs(a - med)))


def _scale_to(frame: np.ndarray, template: np.ndarray, bright: np.ndarray) -> tuple:
    """(a, b) with frame ~ a * template + b on the *bright* pixels (stars),
    b from the sky. Robust enough: stars dominate the slope, a mover is a
    handful of pixels."""
    sky = ~bright & np.isfinite(frame) & np.isfinite(template)
    b = float(np.median(frame[sky][::7])) - 0.0
    t0 = float(np.median(template[sky][::7]))
    m = bright & np.isfinite(frame) & np.isfinite(template)
    if m.sum() < 50:
        return 1.0, b - t0
    x, y = template[m] - t0, frame[m] - b
    a = float(np.sum(x * y) / max(np.sum(x * x), 1e-9))
    if not np.isfinite(a) or a <= 0.05:
        a = 1.0
    return a, b - a * t0


def prepare(frames: list, times_h: list, filters: list, fwhm_px: float = 3.0,
            ref_filter: Optional[str] = None) -> dict:
    """Registered frames -> what search() needs. Frames are 2-D float arrays on
    one grid, NaN outside their footprint; not modified.

    -> {"num": (N,H,W) k*D/var, "den": (N,H,W) k^2*(1/var), "t": hours from t0,
        "t0", "scale": per-frame flux scale to the reference filter, "sigma":
        per-frame sky noise in reference units, "diff": (N,H,W) D (NaN masked),
        "var": (N,H,W), "templates": {filter: 2-D}, "ref_filter", "fwhm_px"}
    """
    from scipy.ndimage import binary_dilation, convolve, median_filter
    n = len(frames)
    filters = [str(f) for f in filters]
    t = np.asarray(times_h, np.float64)
    t0 = float(0.5 * (t.min() + t.max()))
    by_f: dict = {}
    for i, f in enumerate(filters):
        by_f.setdefault(f, []).append(i)
    if ref_filter is None:
        ref_filter = "L" if "L" in by_f else max(by_f, key=lambda f: len(by_f[f]))

    # each filter's static sky, and the stars' brightness in it against the reference
    # (each frame's own sky level comes off first: a sky that falls through the
    # hour orders the frames, and the median of an odd count would BE the middle
    # frame, pixel for pixel, leaving that frame no noise and no mover)
    sky = [float(np.nanmedian(np.asarray(f)[::7, ::7])) for f in frames]
    templates = {f: np.nanmedian(np.stack([frames[i] - sky[i] for i in idx]), axis=0).astype(np.float32)
                 for f, idx in by_f.items()}
    tref = templates[ref_filter]
    sky_ref = float(np.nanmedian(tref[::7, ::7]))
    sig_ref = _mad_sigma(tref[::7, ::7])
    bright = np.isfinite(tref) & (tref - sky_ref > 20 * sig_ref)
    colour = {}
    for f, tf in templates.items():
        colour[f], _b = (1.0, 0.0) if f == ref_filter else _scale_to(tf, tref, bright)

    diff = np.empty((n,) + tref.shape, np.float32)
    scale = np.ones(n)
    sigma = np.ones(n)
    for i in range(n):
        tf = templates[filters[i]]
        a, b = _scale_to(frames[i], tf, bright)
        s = a * colour[filters[i]]                 # this frame's counts per reference count
        d = (frames[i] - a * tf - b) / s
        diff[i] = d
        scale[i] = s
        sigma[i] = _mad_sigma(d[::5, ::5])

    # how much noisier each pixel is than the sky, across the night
    z = diff / sigma[:, None, None].astype(np.float32)
    med = np.nanmedian(z, axis=0)
    ratio = 1.4826 * np.nanmedian(np.abs(z - med), axis=0)
    ratio = median_filter(np.nan_to_num(ratio, nan=NOISE_RATIO_MASK * 2), size=3)
    ratio = np.clip(ratio / max(float(np.median(ratio[::7, ::7])), 1e-6), 1.0, None)
    bad = binary_dilation(ratio > NOISE_RATIO_MASK, iterations=2)
    static = np.zeros_like(bad)
    for f, tf in templates.items():
        s_f = float(np.median([sigma[i] * scale[i] for i in by_f[f]]))      # this filter's own counts
        static |= np.nan_to_num(tf, nan=0.0) > STATIC_MASK_SIGMAS * s_f
    bad |= binary_dilation(static, iterations=max(2, int(round(fwhm_px))))
    glare = glare_zone(static)

    k = gaussian_kernel(fwhm_px)
    k2 = (k * k).astype(np.float32)
    num = np.empty_like(diff)
    den = np.empty_like(diff)
    var = np.empty_like(diff)
    for i in range(n):
        v = (sigma[i] * ratio) ** 2
        ok = np.isfinite(diff[i]) & ~bad
        inv = np.where(ok, 1.0 / v, 0.0).astype(np.float32)
        d = np.where(ok, diff[i], 0.0).astype(np.float32)
        num[i] = convolve(d * inv, k, mode="constant")
        den[i] = convolve(inv, k2, mode="constant")
        # The pixel scatter is not the noise the matched filter sees. Binning
        # and the registration's resampling correlate neighbours (x1.2 on
        # every frame), and a filter with three frames has a template that IS
        # one of them at each pixel, so a third of its residual is exactly
        # zero and the MAD reads half the truth (x2.0). On NGC 1055 11-16
        # (L 16, R 3, G 3, B 3) that made 1400 "objects" at S/N 10-14 out of
        # noise. So each frame's noise is set from its own filtered map: the
        # scatter of num / sqrt(den) over the field must be 1.
        zi = (num[i] / np.sqrt(np.where(den[i] > 0, den[i], np.inf)))[::3, ::3]
        zi = zi[den[i][::3, ::3] > 0]
        m = _mad_sigma(zi) if zi.size > 100 else 1.0
        m = float(m) if np.isfinite(m) and m > 0 else 1.0
        num[i] /= m * m
        den[i] /= m * m
        v = v * (m * m)
        sigma[i] *= m
        var[i] = np.where(ok, v, np.inf)
        diff[i] = np.where(ok, diff[i], np.nan)
    return {"num": num, "den": den, "t": t - t0, "t0": t0, "scale": scale, "sigma": sigma,
            "diff": diff, "var": var, "templates": templates, "ref_filter": ref_filter,
            "fwhm_px": float(fwhm_px), "filters": filters, "noise_ratio": ratio.astype(np.float32),
            "masked": bad, "glare": glare}


def glare_zone(static: np.ndarray, min_r: float = GLARE_MIN_R, grow: int = GLARE_PX) -> np.ndarray:
    """The bright blobs of a static mask, grown by *grow* px. Pure."""
    from scipy.ndimage import binary_dilation, label
    lab, n = label(static)
    if n == 0:
        return np.zeros_like(static, dtype=bool)
    area = np.bincount(lab.ravel())
    big = area >= math.pi * min_r * min_r
    big[0] = False
    return binary_dilation(big[lab], iterations=int(grow))


def glare_share(prep: dict, c: dict) -> float:
    """The share of a track's frames that sit in a bright star's glare zone."""
    g = prep.get("glare")
    fr = c.get("frames") or []
    if g is None or not fr:
        return 0.0
    return sum(1 for f in fr if g[f["y"], f["x"]]) / float(len(fr))


def _shifts(vel: np.ndarray, t: np.ndarray) -> np.ndarray:
    """(N, 2) integer (sx, sy) per frame for one motion."""
    return np.rint(np.outer(t, vel)).astype(np.int64)


def _add_shifted(acc, a, sx: int, sy: int) -> None:
    """acc[y, x] += a[y + sy, x + sx] where both exist (no wrap-around)."""
    h, w = acc.shape[-2], acc.shape[-1]
    y0, y1 = max(0, -sy), min(h, h - sy)
    x0, x1 = max(0, -sx), min(w, w - sx)
    if y1 <= y0 or x1 <= x0:
        return
    acc[y0:y1, x0:x1] += a[y0 + sy:y1 + sy, x0 + sx:x1 + sx]


def search(prep: dict, velocities: np.ndarray, device: Optional[str] = None,
           progress=None) -> tuple:
    """(best S/N map, index into *velocities* of the motion that gave it).

    torch on *device* (cuda when there is one); numpy when torch is missing."""
    num, den, t = prep["num"], prep["den"], prep["t"]
    try:
        import torch
    except ImportError:
        torch = None
    if torch is not None:
        dev = device or ("cuda" if torch.cuda.is_available() else "cpu")
        tn, td = torch.as_tensor(num, device=dev), torch.as_tensor(den, device=dev)
        best = torch.full(tn.shape[1:], -1e9, device=dev)
        idx = torch.zeros(tn.shape[1:], dtype=torch.int32, device=dev)
        an, ad = torch.zeros_like(best), torch.zeros_like(best)
        for j, v in enumerate(velocities):
            an.zero_()
            ad.zero_()
            for i, (sx, sy) in enumerate(_shifts(v, t)):
                _add_shifted(an, tn[i], int(sx), int(sy))
                _add_shifted(ad, td[i], int(sx), int(sy))
            snr = an / torch.sqrt(torch.clamp(ad, min=1e-12))
            snr[ad <= 0] = -1e9
            better = snr > best
            best = torch.where(better, snr, best)
            idx[better] = j
            if progress and (j + 1) % max(1, len(velocities) // 10) == 0:
                progress("%d/%d motions" % (j + 1, len(velocities)))
        return best.cpu().numpy(), idx.cpu().numpy()
    best = np.full(num.shape[1:], -1e9, np.float32)
    idx = np.zeros(num.shape[1:], np.int32)
    for j, v in enumerate(velocities):
        an, ad = np.zeros_like(best), np.zeros_like(best)
        for i, (sx, sy) in enumerate(_shifts(v, t)):
            _add_shifted(an, num[i], int(sx), int(sy))
            _add_shifted(ad, den[i], int(sx), int(sy))
        with np.errstate(divide="ignore", invalid="ignore"):
            snr = np.where(ad > 0, an / np.sqrt(np.maximum(ad, 1e-12)), -1e9).astype(np.float32)
        better = snr > best
        best[better] = snr[better]
        idx[better] = j
    return best, idx


def track(prep: dict, x0: float, y0: float, vel) -> dict:
    """One object's frame-by-frame record along (x0, y0, vel): the matched
    filter's S/N in each frame that covers it, and the stack's."""
    num, den, t = prep["num"], prep["den"], prep["t"]
    h, w = num.shape[1:]
    rows = []
    for i in range(len(t)):
        x = int(round(x0 + vel[0] * t[i]))
        y = int(round(y0 + vel[1] * t[i]))
        if 0 <= x < w and 0 <= y < h and den[i, y, x] > 0:
            rows.append((i, x, y, float(num[i, y, x]), float(den[i, y, x])))
    if not rows:
        return {"n": 0, "snr": 0.0, "frames": []}
    sn = np.array([r[3] for r in rows])
    sd = np.array([r[4] for r in rows])
    per = sn / np.sqrt(sd)
    pos = np.clip(sn, 0, None)
    top2 = float(np.sort(pos)[-2:].sum() / max(pos.sum(), 1e-12))
    return {"n": len(rows), "snr": float(sn.sum() / math.sqrt(sd.sum())),
            "n_above": int((per > 1.0).sum()), "top2": top2,
            "flux": float(sn.sum() / sd.sum()),            # reference-filter counts, PSF-fitted
            "frames": [{"i": r[0], "x": r[1], "y": r[2], "snr": float(p)} for r, p in zip(rows, per)]}


def off_track_snr(prep: dict, c: dict) -> Optional[float]:
    """The stacked S/N at the object's positions in the frames where it should
    NOT be there (it has moved at least OFF_TRACK_FWHM away), or None when the
    object is too slow for any frame to qualify."""
    num, den, t = prep["num"], prep["den"], prep["t"]
    speed = math.hypot(c["vx"], c["vy"])
    need = OFF_TRACK_FWHM * prep["fwhm_px"]
    sn = sd = 0.0
    for f in c.get("frames") or []:
        for j in range(len(t)):
            if speed * abs(t[j] - t[f["i"]]) < need:
                continue
            d = float(den[j, f["y"], f["x"]])
            if d > 0:
                sn += float(num[j, f["y"], f["x"]])
                sd += d
    return (sn / math.sqrt(sd)) if sd > 0 else None


def ring_snr(prep: dict, c: dict, n_points: int = 24) -> float:
    """The largest stacked S/N, at the object's own motion, on a ring
    RING_FWHM x FWHM around it."""
    r = RING_FWHM * prep["fwhm_px"]
    best = 0.0
    for k in range(n_points):
        a = 2 * math.pi * k / n_points
        tr = track(prep, c["x"] + r * math.cos(a), c["y"] + r * math.sin(a), (c["vx"], c["vy"]))
        if tr["n"] >= VET_MIN_FRAMES:
            best = max(best, tr["snr"])
    return best


def vet(tr: dict) -> str:
    """Why a track is not an object, or "". Pure."""
    if tr["n"] < VET_MIN_FRAMES:
        return "only %d frame(s) cover it" % tr["n"]
    if tr["n_above"] < max(VET_MIN_FRAMES, VET_MIN_FRACTION * tr["n"]):
        return "seen in %d of %d frames" % (tr["n_above"], tr["n"])
    if tr["top2"] > VET_TOP2_MAX:
        return "%.0f %% of the signal is in two frames" % (100 * tr["top2"])
    return ""


def _same_object(a: dict, b: dict, t: np.ndarray, tol: float) -> bool:
    """Two tracks within *tol* px of each other at both ends of the run."""
    for tt in (float(t.min()), float(t.max())):
        ax, ay = a["x"] + a["vx"] * tt, a["y"] + a["vy"] * tt
        bx, by = b["x"] + b["vx"] * tt, b["y"] + b["vy"] * tt
        if math.hypot(ax - bx, ay - by) > tol:
            return False
    return True


def candidates(prep: dict, best: np.ndarray, idx: np.ndarray, velocities: np.ndarray,
               threshold: float = 7.0, max_peaks: int = 3000) -> tuple:
    """(objects, rejected): local maxima of the S/N map above *threshold*,
    each vetted on its own frames and merged with any brighter track it
    shadows. Sorted by S/N."""
    from scipy.ndimage import maximum_filter
    r = max(2, int(round(prep["fwhm_px"])))
    peaks = (best == maximum_filter(best, size=2 * r + 1)) & (best >= threshold)
    ys, xs = np.nonzero(peaks)
    order = np.argsort(best[ys, xs])[::-1][:max_peaks]
    kept, rejected = [], []
    tol = 2.5 * prep["fwhm_px"]
    for o in order:
        y, x = int(ys[o]), int(xs[o])
        v = velocities[int(idx[y, x])]
        tr = track(prep, x, y, v)
        c = {"x": x, "y": y, "vx": float(v[0]), "vy": float(v[1]), "snr": float(best[y, x]),
             "n": tr["n"], "n_above": tr.get("n_above", 0), "top2": tr.get("top2", 1.0),
             "flux": tr.get("flux", 0.0), "frames": tr["frames"]}
        why = vet(tr)
        edge = min(x, y, best.shape[1] - 1 - x, best.shape[0] - 1 - y)
        if not why and edge < EDGE_PX:
            why = "%d px from the frame's edge" % edge
        if why:
            c["why"] = why
            rejected.append(c)
            continue
        if any(_same_object(c, k, prep["t"], tol) for k in kept):
            continue
        ring = ring_snr(prep, c)
        c["ring_snr"] = ring
        if ring > RING_MAX * c["snr"]:
            c["why"] = "not a point: S/N %.1f beside it against %.1f on it" % (ring, c["snr"])
            rejected.append(c)
            continue
        share = glare_share(prep, c)
        c["glare_share"] = share
        if share > GLARE_MAX_SHARE and c["snr"] < GLARE_SNR_BELOW:
            c["why"] = "in a bright star's glare for %d of %d frames" % (round(share * c["n"]), c["n"])
            rejected.append(c)
            continue
        off = off_track_snr(prep, c)
        c["off_track_snr"] = off
        if off is not None and off > OFF_TRACK_MAX * c["snr"]:
            c["why"] = "light stays where it has left (S/N %.1f off its track against %.1f on)" % (off, c["snr"])
            rejected.append(c)
            continue
        # a bright mover's wrong-motion echoes cross its track in a few frames
        shadow = None
        for k in kept:
            hits = sum(1 for f in c["frames"] for g in k["frames"]
                       if f["i"] == g["i"] and math.hypot(f["x"] - g["x"], f["y"] - g["y"]) <= tol)
            if hits >= 2 and k["snr"] > 1.5 * c["snr"]:
                shadow = k
                break
        if shadow is not None:
            c["why"] = "echo of the object at (%d, %d)" % (shadow["x"], shadow["y"])
            rejected.append(c)
            continue
        kept.append(c)
    return kept, rejected


# A bright mover lights up thousands of wrong motions (each lines up a frame
# or two of it), and those echoes outrank every faint object in the peak
# list. So the search runs in passes: what a pass finds above this S/N is cut
# out of the frames along its track, and the next pass sees what was under it.
CLEAN_SNR = 30.0
CLEAN_MAX_PASSES = 4


def mask_track(prep: dict, c: dict) -> None:
    """Cut one object out of prep's frames along its track, in place. The
    radius grows with the object's brightness in a single frame (PSF wings)."""
    num, den, t = prep["num"], prep["den"], prep["t"]
    h, w = num.shape[1:]
    per = max((f["snr"] for f in c.get("frames") or []), default=c["snr"])
    r = int(math.ceil(prep["fwhm_px"] * (2.0 + 1.5 * math.log10(max(per, 10.0) / 10.0))))
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
    disc = (xx * xx + yy * yy) <= r * r
    for i in range(len(t)):
        x = int(round(c["x"] + c["vx"] * t[i]))
        y = int(round(c["y"] + c["vy"] * t[i]))
        y0, y1, x0, x1 = max(0, y - r), min(h, y + r + 1), max(0, x - r), min(w, x + r + 1)
        if y1 <= y0 or x1 <= x0:
            continue
        d = disc[y0 - (y - r):y1 - (y - r), x0 - (x - r):x1 - (x - r)]
        num[i, y0:y1, x0:x1][d] = 0.0
        den[i, y0:y1, x0:x1][d] = 0.0


def find_all(prep: dict, velocities: np.ndarray, threshold: float = 7.0, device: Optional[str] = None,
             progress=None, clean_snr: float = CLEAN_SNR, max_passes: int = CLEAN_MAX_PASSES) -> tuple:
    """(objects, rejected of the last pass, best map of the last pass): search,
    keep what is found, cut the bright ones out, search again until a pass
    finds nothing bright. prep's num/den are modified (the cuts)."""
    objects: list = []
    rejected: list = []
    best = None
    for p in range(max_passes):
        best, idx = search(prep, velocities, device=device, progress=progress)
        found, rejected = candidates(prep, best, idx, velocities, threshold=threshold)
        new = [c for c in found if not any(_same_object(c, o, prep["t"], 2.5 * prep["fwhm_px"])
                                           for o in objects)]
        objects += new
        bright = [c for c in new if c["snr"] >= clean_snr]
        if progress:
            progress("pass %d: %d new object(s), %d bright enough to cut out" % (p + 1, len(new), len(bright)))
        if not bright:
            break
        for c in bright:
            mask_track(prep, c)
    objects.sort(key=lambda c: -c["snr"])
    return objects, rejected, best


def inject(frames: list, times_h: list, scales: list, x0: float, y0: float, vel, flux: float,
           fwhm_px: float, t0: float, exposure_h: float = 0.0) -> list:
    """Copies of *frames* with a point source of *flux* (reference-filter
    counts, total) moving at *vel*, trailed over *exposure_h*; *scales* are
    each frame's counts per reference count. For measuring what is found."""
    s = max(fwhm_px, 1.0) / 2.3548
    out = []
    for f, t, sc in zip(frames, times_h, scales):
        g = np.array(f, np.float32, copy=True)
        steps = max(1, int(math.ceil(abs(exposure_h) * math.hypot(*vel) / 0.5))) if exposure_h else 1
        for q in range(steps):
            tq = (t - t0) + (((q + 0.5) / steps - 0.5) * exposure_h if steps > 1 else 0.0)
            cx, cy = x0 + vel[0] * tq, y0 + vel[1] * tq
            r = int(math.ceil(4 * s))
            xa, xb = int(cx) - r, int(cx) + r + 1
            ya, yb = int(cy) - r, int(cy) + r + 1
            if xa < 0 or ya < 0 or xb > g.shape[1] or yb > g.shape[0]:
                continue
            yy, xx = np.mgrid[ya:yb, xa:xb]
            psf = np.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * s * s))
            g[ya:yb, xa:xb] += (flux * sc / steps) * psf / (2 * math.pi * s * s)
        out.append(g)
    return out
