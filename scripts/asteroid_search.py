#!/usr/bin/env python3
"""Search one night of one field for moving objects (photometry/shift_stack).

    asteroid_search.py ngc1055 2026-11-17            # every broadband frame of the night
    asteroid_search.py ngc1055 2026-11-17 --bin 4 --max-rate 1.5 --threshold 7

Calibrates and registers the night's frames with the stacker's own code, bins
them, removes the static sky, and tries every motion up to --max-rate
(arcsec/minute). Work files and results go to local/asteroids/<dso>_<night>/:
cube_b<bin>.npy (the registered frames, reused on the next run), result.json
(objects with position at mid-run, rate, S/N) and one cutout strip per object.
Positions are J2000 from a Gaia match of the reference frame.
"""
import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np                                   # noqa: E402
from astropy.io import fits                          # noqa: E402
from astropy.time import Time                        # noqa: E402

BROADBAND = ("L", "R", "G", "B")
PIXEL_ARCSEC = 0.264


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def night_frames(cfg, dso, night, filters):
    d = Path(cfg["nina"]["image_dir"]) / dso / "cdk17" / night / "LIGHT"
    out = []
    for p in sorted(d.glob("*.fits")):
        h = fits.getheader(p)
        f = str(h.get("FILTER", "")).strip()
        if f in filters:
            mid = Time(h["DATE-OBS"], scale="utc").mjd + float(h.get("EXPTIME", 0)) / 2 / 86400.0
            out.append({"path": p, "filter": f, "mjd": mid, "exp": float(h.get("EXPTIME", 0)),
                        "ra": h.get("RA"), "dec": h.get("DEC")})
    return out


def registered_cube(rows, b, work):
    """(N, H, W) binned, calibrated frames on the reference's grid (NaN outside
    a frame's footprint), cached in *work*."""
    from stacking import stacker
    from photometry import shift_stack as ss
    cube_p, names_p = work / ("cube_d_b%d.npy" % b), work / ("cube_d_b%d.json" % b)
    names = [r["path"].name for r in rows]
    if cube_p.exists() and names_p.exists() and json.loads(names_p.read_text()) == names:
        log("registered frames reused from %s" % cube_p.name)
        return np.load(cube_p, mmap_mode="r"), list(range(len(rows)))
    cals = {}
    for f in sorted({r["filter"] for r in rows}):
        cals[f] = stacker.calibration_from_config(f, like=[r["path"] for r in rows if r["filter"] == f])
    # the reference: the frame N.I.N.A counted the most stars in (name field 4)
    def stars(r):
        try:
            return int(r["path"].name.split("_")[3])
        except (IndexError, ValueError):
            return 0
    ref_i = max(range(len(rows)), key=lambda i: stars(rows[i]))
    # Every frame is despiked (3x3 median) BEFORE it is registered: a warm
    # pixel is fixed on the sensor, so on the sky's grid it drifts with the
    # pointing, a perfect slow "mover" seen in every frame (the first search
    # of 2026-11-15 returned seven of them beside Megaira). A star, 11 px
    # wide at full resolution, is untouched.
    def load(r):
        return stacker._despike(stacker._load_calibrated(r["path"], cals[r["filter"]]))
    ref = load(rows[ref_i])
    det = stacker._reference_control_points(ref)
    if det is None:
        det = ref
    frames, kept = [], []
    for i, r in enumerate(rows):
        if i == ref_i:
            a = ref
        else:
            a, why = stacker._register_one_array(load(r), det, ref.shape)
            if a is None:
                log("  %s dropped: %s" % (r["path"].name, why))
                continue
        frames.append(ss.bin_frame(a, b))
        kept.append(i)
        log("  registered %d/%d" % (len(frames), len(rows)))
    cube = np.stack(frames)
    if len(kept) == len(rows):
        np.save(cube_p, cube)
        names_p.write_text(json.dumps(names))
    return cube, kept


# The camera's place on the sky is nearly fixed: 1.0505"/px at bin 4, sky
# parity as stored, the frame turned -67 to -70 deg (and 180 from that after
# a meridian flip). A field the triangle match cannot solve (the Milky Way:
# IC 405, NGC 7640) is solved from that instead.
PRIOR_SCALE_BIN1 = 0.26263          # arcsec per unbinned pixel
PRIOR_ROTATION_DEG = -68.5
PRIOR_FLIP = 1


def solve_from_prior(xy, xi, eta, scale, ra0, dec0, rot0=PRIOR_ROTATION_DEG, flip=PRIOR_FLIP,
                     rot_span=8.0, rot_step=0.25, reach=900.0, cell=6.0, min_match=12):
    """Pixel -> sky from star positions *xy* (N,2) and a catalogue's tangent
    plane (*xi*, *eta*, arcsec), knowing the scale and roughly the rotation:
    for each trial rotation every star-catalogue offset is histogrammed and
    the pointing error is the cell most pairs agree on. -> the same dict as
    hubblev1_page.solve.solve, or None. Pure."""
    from skimage.transform import SimilarityTransform
    xy = np.asarray(xy, float)
    dst = np.vstack([flip * np.asarray(xi, float), np.asarray(eta, float)]).T
    if len(xy) < min_match or len(dst) < min_match:
        return None
    c = xy.mean(axis=0)
    nb = int(2 * reach / cell)
    best = None
    for base in (rot0, rot0 + 180.0):
        for rot in np.arange(base - rot_span, base + rot_span + 1e-9, rot_step):
            r = math.radians(rot)
            R = scale * np.array([[math.cos(r), -math.sin(r)], [math.sin(r), math.cos(r)]])
            p = (xy - c) @ R.T
            d = (dst[None, :, :] - p[:, None, :]).reshape(-1, 2)
            hist, xe, ye = np.histogram2d(d[:, 0], d[:, 1], bins=nb, range=[[-reach, reach], [-reach, reach]])
            # a peak that straddles a cell edge counts whole
            h2 = hist[:-1, :-1] + hist[1:, :-1] + hist[:-1, 1:] + hist[1:, 1:]
            i, j = np.unravel_index(int(np.argmax(h2)), h2.shape)
            if best is None or h2[i, j] > best[0]:
                best = (h2[i, j], R, np.array([xe[i + 1], ye[j + 1]]))
    n, R, off = best
    if n < min_match:
        return None
    tr = None
    pred = (xy - c) @ R.T + off
    for tol in (cell * 1.5, 4.0, 2.5):
        dd = np.hypot(pred[:, None, 0] - dst[None, :, 0], pred[:, None, 1] - dst[None, :, 1])
        j = np.argmin(dd, axis=1)
        ok = dd[np.arange(len(xy)), j] < tol
        if ok.sum() < min_match:
            return None
        tr = SimilarityTransform()
        tr.estimate(xy[ok], dst[j[ok]])
        pred = tr(xy)
    res = tr(xy[ok]) - dst[j[ok]]
    return {"M": tr.params.tolist(), "flip": flip, "n_match": int(ok.sum()),
            "rms_arcsec": float(np.sqrt(np.mean(np.sum(res ** 2, axis=1)))), "ra0": ra0, "dec0": dec0,
            "scale_arcsec_px": float(tr.scale), "rotation_deg": float(np.degrees(tr.rotation)),
            "method": "prior"}


def solve_reference(cube, rows, b, work):
    """Pixel (binned) -> sky for the cube's grid, from a Gaia match; None on failure."""
    try:
        from photometry import parallax
        from scripts.hubblev1_page import solve as sv
        ra0, dec0 = float(rows[0]["ra"]), float(rows[0]["dec"])
        gp = work / "gaia.json"
        if gp.exists():
            gaia = json.loads(gp.read_text())
        else:
            gaia = parallax.gaia_archive_rows(ra0, dec0, radius_arcmin=30.0, g_limit=17.0)
            gp.write_text(json.dumps(gaia))
        tmpl = np.nan_to_num(np.nanmedian(cube[:6], axis=0), nan=0.0)
        best = None
        for use_bin in (max(1, 4 // b), 1):
            try:
                best = sv.solve(tmpl, ra0, dec0, [g for g in gaia if g["g"] is not None],
                                bin_=use_bin)
                break
            except Exception as exc:      # noqa: BLE001
                log("  solve at bin %d failed: %s" % (use_bin, exc))
        if best is None or best.get("n_match", 0) < 12 or best.get("rms_arcsec", 9) > 1.5:
            xy, _fl = sv.detect(tmpl, bin_=1, nmax=600)
            cat = sorted((g for g in gaia if g["g"] is not None), key=lambda g: g["g"])[:1500]
            xi, eta = sv.gnomonic([g["ra"] for g in cat], [g["dec"] for g in cat], ra0, dec0)
            best = solve_from_prior(xy, xi, eta, PRIOR_SCALE_BIN1 * b, ra0, dec0)
            if best is not None:
                log("  solved from the camera's known scale and angle: %d stars, rms %.2f\", rotation %.1f"
                    % (best["n_match"], best["rms_arcsec"], best["rotation_deg"]))
        if best is None:
            return None, gaia
        # solve() works in arcsec with its catalogue box at the unbinned scale: scale the pixels
        return {"sol": best, "sv": sv}, gaia
    except Exception as exc:              # noqa: BLE001
        log("no astrometric solution: %s" % exc)
        return None, []


def known_objects(ra_deg, dec_deg, mjd, half_deg=0.45, timeout=120, tries=2):
    """JPL's small bodies near (ra, dec) at *mjd*, as seen from the Earth's
    centre (the request carries the field and the time, never the site):
    [{name, ra, dec, v, dra, ddec}] with rates in arcsec/hour, or None when
    the service does not answer. A topocentric position differs by a few
    arcseconds for a main-belt object."""
    import re
    import urllib.parse
    import urllib.request
    t = Time(mjd, format="mjd", scale="utc").strftime("%Y-%m-%d_%H:%M:%S")
    h = ra_deg / 15.0
    ra_s = "%02d-%02d-%02d" % (int(h), int(h * 60) % 60, int(round(h * 3600)) % 60)
    a = abs(dec_deg)
    dec_s = ("M" if dec_deg < 0 else "") + "%02d-%02d-%02d" % (int(a), int(a * 60) % 60, int(round(a * 3600)) % 60)
    q = urllib.parse.urlencode({
        "sb-kind": "a", "mpc-code": "500", "obs-time": t, "fov-ra-center": ra_s,
        "fov-dec-center": dec_s, "fov-ra-hwidth": half_deg, "fov-dec-hwidth": half_deg,
        "mag-required": "true", "two-pass": "true", "suppress-first-pass": "true", "req-elem": "false"})
    doc = None
    for k in range(tries):
        try:
            with urllib.request.urlopen("https://ssd-api.jpl.nasa.gov/sb_ident.api?" + q, timeout=timeout) as r:
                doc = json.loads(r.read().decode())
            break
        except Exception as exc:          # noqa: BLE001
            log("JPL did not answer (try %d): %s" % (k + 1, exc))
    if doc is None:
        return None
    out = []
    for row in doc.get("data_second_pass") or []:
        try:
            hh, mm, ss_ = row[1].split(":")
            m = re.match(r"([+-])(\d+) (\d+)'([\d.]+)", row[2])
            dec = (1 if m[1] == "+" else -1) * (int(m[2]) + int(m[3]) / 60.0 + float(m[4]) / 3600.0)
            out.append({"name": row[0], "ra": 15.0 * (int(hh) + int(mm) / 60.0 + float(ss_) / 3600.0),
                        "dec": dec, "v": float(row[6]), "dra": float(row[7]), "ddec": float(row[8])})
        except Exception:                 # noqa: BLE001
            continue
    return out


def match_known(obj: dict, known: list, max_sep=20.0, max_rate=6.0):
    """The known object within *max_sep* arcsec moving within *max_rate*
    arcsec/hour of *obj*, with its separation, or (None, None). Pure."""
    best, best_sep = None, None
    for k in known or []:
        sep = 3600.0 * math.hypot((k["ra"] - obj["ra"]) * math.cos(math.radians(obj["dec"])),
                                  k["dec"] - obj["dec"])
        dv = math.hypot(k["dra"] - obj["dra_arcsec_h"], k["ddec"] - obj["ddec_arcsec_h"])
        if sep <= max_sep and dv <= max_rate and (best_sep is None or sep < best_sep):
            best, best_sep = k, sep
    return best, best_sep


def identify(result: dict, known=None) -> dict:
    """Name a result's objects from JPL's list (asked here unless *known* is
    given) and record the list; result["known"] stays None when JPL does not
    answer, which is "not checked", never "unknown". In place, returned."""
    from scripts.hubblev1_page import solve as sv
    sol, shape = result.get("wcs"), result.get("shape")
    if not sol or not shape:
        return result
    hh, ww = shape
    if known is None:
        cra, cdec = sv.pix_to_sky(sol, ww / 2.0, hh / 2.0)
        known = known_objects(float(cra[0]), float(cdec[0]), result["mjd_mid"])
    if known is None:
        result["known"] = None
        return result
    for k in known:
        kx, ky = sv.sky_to_pix(sol, k["ra"], k["dec"])
        k["x"], k["y"] = float(kx[0]), float(ky[0])
        k["in_field"] = bool(0 <= k["x"] < ww and 0 <= k["y"] < hh)
        k.pop("found", None)
    for o in result.get("objects") or []:
        if "ra" not in o:
            continue
        k, sep = match_known(o, known)
        o["known"] = k["name"] if k else None
        o.pop("known_v", None)
        o.pop("known_sep_arcsec", None)
        if k:
            o["known_v"], o["known_sep_arcsec"] = k["v"], sep
            k["found"] = True
    result["known"] = known
    return result


def zero_point(prep, wcs, gaia, lo=14.0, hi=17.0):
    """(zp, n, scatter): Gaia G = zp - 2.5 log10(flux), flux being the matched
    filter's estimate on the reference filter's static sky, the same estimator
    the search reports for a mover. Stars G lo-hi, unsaturated and isolated."""
    from scipy.ndimage import convolve
    from photometry import shift_stack as ss
    sv, sol = wcs["sv"], wcs["sol"]
    t = np.nan_to_num(prep["templates"][prep["ref_filter"]], nan=0.0)
    k = ss.gaussian_kernel(prep["fwhm_px"])
    est = convolve(t, k, mode="constant") / float((k * k).sum())
    stars = [g for g in gaia if g.get("g") is not None and lo <= g["g"] <= hi]
    x, y = sv.sky_to_pix(sol, [g["ra"] for g in stars], [g["dec"] for g in stars])
    zps = []
    h, w = t.shape
    for g, xx, yy in zip(stars, x, y):
        xi, yi = int(round(xx)), int(round(yy))
        if not (8 <= xi < w - 8 and 8 <= yi < h - 8):
            continue
        win = est[yi - 2:yi + 3, xi - 2:xi + 3]
        f = float(win.max())
        if f > 0:
            zps.append(g["g"] + 2.5 * math.log10(f))
    if len(zps) < 5:
        return None, len(zps), None
    zps = np.array(zps)
    med = float(np.median(zps))
    return med, len(zps), float(1.4826 * np.median(np.abs(zps - med)))


def depth_test(cube, rows, times, prep, vels, zp, args, to_px_h, rounds=2, per_mag=6,
               mags=(18.0, 19.0, 20.0, 20.5, 21.0, 21.5, 22.0, 22.5)):
    """Inject fake movers of known magnitude into the frames, search again, and
    count what comes back. -> {mag: (found, injected)}"""
    from photometry import shift_stack as ss
    rng = np.random.default_rng(7)
    frames = [np.asarray(c) for c in cube]
    h, w = frames[0].shape
    exp_h = float(np.median([r["exp"] for r in rows])) / 3600.0
    tally = {m: [0, 0] for m in mags}
    for rd in range(rounds):
        fakes = []
        work = frames
        for m in mags:
            for _ in range(per_mag):
                rate = rng.uniform(0.2, 1.0) * to_px_h
                pa = rng.uniform(0, 2 * math.pi)
                v = (rate * math.sin(pa), rate * math.cos(pa))
                half = 0.5 * (max(times) - min(times))
                mx, my = abs(v[0]) * half + 20, abs(v[1]) * half + 20
                x0, y0 = rng.uniform(mx, w - mx), rng.uniform(my, h - my)
                flux = 10 ** (-0.4 * (m - zp))
                work = ss.inject(work, times, list(prep["scale"]), x0, y0, v, flux,
                                 prep["fwhm_px"], prep["t0"], exposure_h=exp_h)
                fakes.append((m, x0, y0, v))
        p2 = ss.prepare(work, times, [r["filter"] for r in rows], fwhm_px=prep["fwhm_px"])
        found, _rej, _best = ss.find_all(p2, vels, threshold=args.threshold)
        step = float(np.min(np.abs(np.diff(np.unique(vels[:, 0])))))
        for m, x0, y0, v in fakes:
            tally[m][1] += 1
            if any(math.hypot(c["x"] - x0, c["y"] - y0) <= 2 * prep["fwhm_px"]
                   and math.hypot(c["vx"] - v[0], c["vy"] - v[1]) <= 3 * step for c in found):
                tally[m][0] += 1
        log("depth round %d: %d fake(s) in, %d object(s) out" % (rd + 1, len(fakes), len(found)))
    return {m: tuple(v) for m, v in tally.items()}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dso")
    ap.add_argument("night")
    ap.add_argument("--bin", type=int, default=4)
    ap.add_argument("--filters", default=",".join(BROADBAND))
    ap.add_argument("--max-rate", type=float, default=1.5, help="arcsec/minute")
    ap.add_argument("--min-rate", type=float, default=0.05, help="arcsec/minute")
    ap.add_argument("--fwhm", type=float, default=3.0, help="arcsec, for the matched filter")
    ap.add_argument("--threshold", type=float, default=8.0,
                    help="S/N to report, on the noise each frame's own filtered map shows; "
                         "on NGC 1055 (11-15, 11-16) the faintest real asteroid is 8.4 and "
                         "the strongest noise peak 7.8")
    ap.add_argument("--no-known", action="store_true",
                    help="do not ask JPL which known asteroids are in the field")
    ap.add_argument("--smear", type=float, default=0.7, help="motion step, in FWHM over the run")
    ap.add_argument("--depth", action="store_true",
                    help="after the search, inject fake movers and report the magnitude reached")
    args = ap.parse_args(argv)

    from configs import config
    from photometry import shift_stack as ss
    cfg = config.data()
    work = ROOT / "local" / "asteroids" / ("%s_%s" % (args.dso, args.night))
    work.mkdir(parents=True, exist_ok=True)
    rows = night_frames(cfg, args.dso, args.night, set(args.filters.split(",")))
    if len(rows) < ss.VET_MIN_FRAMES:
        log("only %d frame(s): nothing to search" % len(rows))
        return 1
    log("%s %s: %d frames %s" % (args.dso, args.night, len(rows),
                                 {f: sum(r["filter"] == f for r in rows) for f in BROADBAND}))
    cube, kept = registered_cube(rows, args.bin, work)
    rows = [rows[i] for i in kept]
    mjd0 = min(r["mjd"] for r in rows)
    times = [(r["mjd"] - mjd0) * 24.0 for r in rows]
    span = max(times) - min(times)
    scale = PIXEL_ARCSEC * args.bin                       # arcsec per binned pixel
    fwhm_px = args.fwhm / scale
    to_px_h = 60.0 / scale                                # arcsec/min -> px/hour
    step = ss.grid_step(span, fwhm_px, args.smear)
    vels = ss.velocity_grid(args.max_rate * to_px_h, step, args.min_rate * to_px_h)
    log("span %.2f h, %.2f\"/px, FWHM %.1f px, %d motions (step %.2f px/h = %.3f\"/min)"
        % (span, scale, fwhm_px, len(vels), step, step / to_px_h))

    t = time.time()
    prep = ss.prepare([np.asarray(c) for c in cube], times, [r["filter"] for r in rows], fwhm_px=fwhm_px)
    log("static sky removed in %.0f s; frame noise %s" % (
        time.time() - t, " ".join("%.1f" % s for s in prep["sigma"])))
    t = time.time()
    found, rejected, best = ss.find_all(prep, vels, threshold=args.threshold,
                                        progress=lambda m: log(m) if m.startswith("pass") else None)
    log("searched in %.0f s" % (time.time() - t))
    log("%d object(s), %d peak(s) rejected" % (len(found), len(rejected)))

    wcs, gaia = solve_reference(cube, rows, args.bin, work)
    zp = zp_n = zp_sc = None
    if wcs is not None:
        zp, zp_n, zp_sc = zero_point(prep, wcs, gaia)
        if zp is not None:
            log("zero point %.2f from %d Gaia stars (scatter %.2f mag)" % (zp, zp_n, zp_sc))
    t0_mjd = mjd0 + prep["t0"] / 24.0
    out = []
    for c in found:
        rate = math.hypot(c["vx"], c["vy"]) / to_px_h
        o = {"x": c["x"], "y": c["y"], "x_full": (c["x"] + 0.5) * args.bin, "y_full": (c["y"] + 0.5) * args.bin,
             "vx_px_h": c["vx"], "vy_px_h": c["vy"], "rate_arcsec_min": rate, "snr": c["snr"],
             "frames": c["n"], "frames_seen": c["n_above"], "flux": c["flux"], "mjd": t0_mjd}
        if zp is not None and c["flux"] > 0:
            o["mag"] = zp - 2.5 * math.log10(c["flux"])
        if wcs is not None:
            sv, sol = wcs["sv"], wcs["sol"]
            ra, dec = sv.pix_to_sky(sol, c["x"], c["y"])
            ra2, dec2 = sv.pix_to_sky(sol, c["x"] + c["vx"], c["y"] + c["vy"])      # an hour on
            o["ra"], o["dec"] = float(ra[0]), float(dec[0])
            dra = (float(ra2[0]) - o["ra"]) * math.cos(math.radians(o["dec"])) * 3600.0
            ddec = (float(dec2[0]) - o["dec"]) * 3600.0
            o["dra_arcsec_h"], o["ddec_arcsec_h"] = dra, ddec
            o["pa_deg"] = math.degrees(math.atan2(dra, ddec)) % 360.0
        out.append(o)
    result = {"dso": args.dso, "night": args.night, "bin": args.bin, "frames": len(rows), "span_h": span,
              "mjd_mid": t0_mjd, "motions": int(len(vels)), "threshold": args.threshold,
              "shape": [int(cube.shape[1]), int(cube.shape[2])],
              "wcs": (wcs["sol"] if wcs else None), "objects": out, "zero_point": zp, "known": None}
    if wcs is not None and not args.no_known:
        identify(result)
    known = result["known"]
    for o in out:
        rate = o["rate_arcsec_min"]
        log("  S/N %6.1f  (%d, %d)  %.3f\"/min  seen in %d/%d frames%s" % (
            o["snr"], o["x"], o["y"], rate, o["frames_seen"], o["frames"],
            ("  RA %.5f Dec %+.5f  PA %.0f" % (o["ra"], o["dec"], o["pa_deg"])) if "ra" in o else "")
            + (("  mag %.1f" % o["mag"]) if "mag" in o else "")
            + (("  (JPL not asked)" if known is None else "  = %s (V %.1f, %.1f\" off)" % (
                o["known"], o["known_v"], o["known_sep_arcsec"]) if o.get("known") else "  NOT A KNOWN OBJECT")
               if "ra" in o else ""))
    if known is not None:
        missed = sorted((k for k in known if k["in_field"] and not k.get("found")), key=lambda k: k["v"])
        log("known asteroids in the field: %d, found %d; brightest missed: %s" % (
            sum(k["in_field"] for k in known), sum(bool(k.get("found")) for k in known),
            ", ".join("%s V %.1f" % (k["name"], k["v"]) for k in missed[:5]) or "none"))
    depth = None
    if args.depth and zp is not None:
        depth = depth_test(cube, rows, times, prep, vels, zp, args, to_px_h)
        for m, (a, b_) in sorted(depth.items()):
            log("  mag %.1f: %d of %d recovered" % (m, a, b_))
    result["depth"] = {str(m): list(v) for m, v in depth.items()} if depth else None
    result["rejected"] = [{k: v for k, v in r.items() if k != "frames"} for r in rejected[:50]]
    (work / "result.json").write_text(json.dumps(result, indent=1))
    np.save(work / ("best_b%d.npy" % args.bin), best)
    log("wrote %s" % (work / "result.json"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
