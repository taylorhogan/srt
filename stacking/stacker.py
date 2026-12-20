"""FITS image stacker with optional calibration frame support and FWHM-based weighting.

Stacking methods
----------------
MEAN             – arithmetic mean (fast, no rejection)
MEDIAN           – pixel-wise median (robust against cosmics, lower SNR than mean)
SIGMA_CLIP       – sigma-clipped mean (rejects outliers per pixel)
FWHM_WEIGHTED    – weighted mean where weight = 1 / FWHM²  (rewards sharper frames)
SIGMA_CLIP_FWHM  – sigma-clip outliers per pixel, then weighted mean of the
                   survivors by 1 / FWHM²; best general-purpose result on
                   dithered data because it rejects hot pixels/cosmics AND
                   rewards better-seeing frames.

Calibration pipeline (applied to each light frame before stacking)
------------------------------------------------------------------
  corrected = (raw − master_bias − master_dark) / master_flat

Each master is built as the median of its calibration frames.

Filter handling
---------------
Frames are grouped by the FITS FILTER header keyword before stacking.
stack_directory() produces one output file per filter, named e.g. stack_Ha.fits.
LiveStacker maintains a separate frame list per filter and only restacks the
filter group that received a new frame. Flats are filter-specific; pass
flat_dirs={filter: Path} to supply per-filter flat directories. Darks and
biases are filter-agnostic.
"""

import datetime as _dt
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from enum import Enum, auto
from pathlib import Path
from typing import Callable, NamedTuple, Optional

import numpy as np
from astropy.io import fits
from astropy.stats import sigma_clip

if __package__ is None or __package__ == "":
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

_logger = logging.getLogger(__name__)

from utils.cancellation import Cancelled


def _ckpt(cancel_cb: Optional[Callable[[], bool]]) -> None:
    """Raise :class:`Cancelled` if ``cancel_cb`` reports a cancellation."""
    if cancel_cb is not None and cancel_cb():
        raise Cancelled()


try:
    from fits_processing.fitsfwhm import calculate_fwhm as _calculate_fwhm
    _FWHM_AVAILABLE = True
except Exception:
    _FWHM_AVAILABLE = False
    _logger.warning("photutils not available — FWHM measurement disabled; FWHM_WEIGHTED will use equal weights")

try:
    import astroalign as _astroalign
    _REGISTER_AVAILABLE = True
except Exception:
    _REGISTER_AVAILABLE = False
    _logger.warning("astroalign not available — frame registration disabled")

# sep's default pixel stack (300k pixels above threshold) is sized for sparse
# fields and overflows on dense ones: a globular like m13/m92 puts millions of
# pixels over the threshold on a 61 MP frame, sep raises "internal pixel buffer
# full", astroalign re-raises it as the misleading "Input type for source not
# supported", and every frame fails to register. _count_sources swallows the
# same error and returns 0, silently breaking the reference pick too. Raise the
# limits once at import; the cost is a larger transient buffer inside sep.
try:
    import sep as _sep
    _sep.set_extract_pixstack(5_000_000)
    _sep.set_sub_object_limit(4096)
except Exception:
    _logger.warning("sep not available — extraction limits left at defaults")


# ---------------------------------------------------------------------------
# Stacking method
# ---------------------------------------------------------------------------

class StackMethod(Enum):
    MEAN = auto()
    MEDIAN = auto()
    SIGMA_CLIP = auto()
    FWHM_WEIGHTED = auto()
    SIGMA_CLIP_FWHM = auto()


# ---------------------------------------------------------------------------
# Calibration helpers
# ---------------------------------------------------------------------------

def _load_fits_2d(path: Path) -> np.ndarray:
    """Load a single FITS file, squeeze to 2-D, return float32."""
    with fits.open(path) as hdul:
        data = np.squeeze(hdul[0].data).astype(np.float32)
    if data.ndim != 2:
        raise ValueError(f"Expected 2-D frame after squeeze, got shape {data.shape} in {path}")
    return data


def _load_cube(paths: list[Path]) -> np.ndarray:
    """Load multiple FITS files into a (N, H, W) float32 array."""
    if not paths:
        raise ValueError("No paths provided to _load_cube")
    frames = []
    expected_shape: Optional[tuple] = None
    for p in paths:
        frame = _load_fits_2d(p)
        if expected_shape is None:
            expected_shape = frame.shape
        elif frame.shape != expected_shape:
            raise ValueError(
                f"Frame shape mismatch: {frame.shape} != {expected_shape} in {p}"
            )
        frames.append(frame)
    return np.stack(frames, axis=0)


# Rows per band when median-combining calibration frames. 50 bias frames at
# 61 MP is 12 GB as one cube; 400 rows at a time is under 1 GB and gives a
# bit-identical median.
_MASTER_BAND_ROWS = 400


def _build_master(paths: list[Path]) -> Optional[np.ndarray]:
    """Median-combine a list of FITS frames into a master frame.

    Reads a horizontal band from every frame at a time rather than loading the
    whole cube — a full set of 61 MP calibration frames does not fit in RAM.
    """
    if not paths:
        return None
    with fits.open(paths[0]) as hdul:
        shape = np.squeeze(hdul[0].data).shape
    if len(shape) != 2:
        raise ValueError(f"Expected 2-D calibration frame, got {shape} in {paths[0]}")

    # Read each band straight off disk rather than through hdul.data, which
    # materialises the whole frame every time it is touched: banding 100 flats
    # that way costs 16 x 100 full-frame reads (~195 GB of I/O) instead of one
    # pass. These files carry BZERO/BSCALE, which rules out astropy's memmap
    # unless scaling is deferred — so defer it and apply the scale by hand.
    master = np.empty(shape, dtype=np.float32)
    for y0 in range(0, shape[0], _MASTER_BAND_ROWS):
        y1 = min(y0 + _MASTER_BAND_ROWS, shape[0])
        band = np.empty((len(paths), y1 - y0, shape[1]), dtype=np.float32)
        for i, p in enumerate(paths):
            with fits.open(p, memmap=True, do_not_scale_image_data=True) as hdul:
                hdu = hdul[0]
                raw = np.squeeze(hdu.data[..., y0:y1, :])
                if raw.shape != (y1 - y0, shape[1]):
                    raise ValueError(
                        f"Calibration frame shape mismatch in {p}: got {raw.shape}")
                band[i] = (np.asarray(raw, dtype=np.float32)
                           * float(hdu.header.get("BSCALE", 1))
                           + float(hdu.header.get("BZERO", 0)))
        master[y0:y1] = np.median(band, axis=0)
        band = None
    return master


def build_master_bias(bias_paths: list[Path]) -> Optional[np.ndarray]:
    """Build a master bias from a list of bias frames."""
    return _build_master(bias_paths)


def build_master_dark(
    dark_paths: list[Path],
    master_bias: Optional[np.ndarray] = None,
) -> Optional[np.ndarray]:
    """Build a master dark (bias-subtracted) from a list of dark frames."""
    master = _build_master(dark_paths)
    if master is not None and master_bias is not None:
        master = master - master_bias
    return master


def build_master_flat(
    flat_paths: list[Path],
    master_bias: Optional[np.ndarray] = None,
    master_dark: Optional[np.ndarray] = None,
) -> Optional[np.ndarray]:
    """Build a normalised master flat from a list of flat frames."""
    master = _build_master(flat_paths)
    if master is None:
        return None
    if master_bias is not None:
        master = master - master_bias
    if master_dark is not None:
        master = master - master_dark
    norm = float(np.mean(master))
    if norm == 0.0:
        raise ValueError("Master flat normalisation factor is zero")
    return (master / norm).astype(np.float32)


class CalibrationSet(NamedTuple):
    """Masters on disk as .npy, plus the exposure the dark was taken at.

    Paths rather than arrays: the registration workers are separate processes,
    and a 61 MP master is 245 MB. Pickling bias+dark to each worker would cost
    1.5 GB of IPC per filter and hold a private copy in every process, where
    np.load(mmap_mode="r") lets them all share one set of OS page-cache pages.
    """
    bias_npy: Optional[Path]
    dark_npy: Optional[Path]
    dark_exptime: Optional[float]
    # Flats are per-filter, so this is filled in per channel by the caller
    # (see build_master_flat_npy) rather than by load_calibration_set.
    flat_npy: Optional[Path] = None
    # Every flat of the filter at the stack's gain (strings: this tuple is
    # pickled to workers). With it, and calibration.flat_match "nearest", a
    # frame whose path is known is divided by the master of the flat session
    # nearest its night (flat_npy_for_light) and flat_npy is the fallback.
    flat_pool: Optional[tuple] = None
    # Boolean map of defective pixels, derived from the master dark. See
    # _hot_pixel_map for why subtracting the dark is not enough on its own.
    hotmap_npy: Optional[Path] = None


def _master_cache_path(paths: list[Path], tag: str) -> Path:
    """Scratch path keyed by the exact input frames and their mtimes."""
    import hashlib
    key = "|".join(f"{p}:{p.stat().st_mtime_ns}" for p in sorted(paths))
    digest = hashlib.sha1(key.encode()).hexdigest()[:16]
    root = Path(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
    try:
        from configs import config
        scratch = root / config.data()["scratch"]["directory"]
    except Exception:
        scratch = root / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch / f"master_{tag}_{digest}.npy"


# Cached masters unused this long are deleted whenever a new one is built
# (2026-10-11). The cache had grown to 193 masters, 47 GB, because every new
# set of calibration frames is a new key and nothing ever removed the old ones;
# 21 GB of it had not been written in 30 days. A pruned master costs a rebuild
# (~1 s a frame) the next time it is wanted, nothing more.
MASTER_KEEP_DAYS = 30.0


def _master_keep_days() -> float:
    try:
        from configs import config
        return float(config.data().get("scratch", {}).get("master_keep_days", MASTER_KEEP_DAYS))
    except Exception:
        return MASTER_KEEP_DAYS


def _cache_hit(out: Path) -> Path:
    """A cached master was reused: stamp it, so its mtime means "last used"
    and prune_master_cache never takes a master that is still in service."""
    try:
        os.utime(out)
    except OSError:
        pass
    return out


def prune_master_cache(scratch: Path, keep_days: Optional[float] = None,
                       now: Optional[float] = None) -> tuple:
    """Delete cached masters (master_*.npy) unused for *keep_days*. Returns
    (count, bytes). Never raises: a master mapped by a worker (Windows refuses
    the delete) or already gone is skipped."""
    keep_days = _master_keep_days() if keep_days is None else float(keep_days)
    cutoff = (time.time() if now is None else now) - keep_days * 86400.0
    n = freed = 0
    for p in Path(scratch).glob("master_*.npy"):
        try:
            st = p.stat()
            if st.st_mtime < cutoff:
                p.unlink()
                n += 1
                freed += st.st_size
        except OSError:
            continue
    if n:
        _logger.info("Master cache: deleted %d master(s) unused for %.0f days, %.1f GB",
                     n, keep_days, freed / 1e9)
    return n, freed


def _after_build(out: Path) -> None:
    """The cache just grew: drop what has gone unused. Never breaks a stack."""
    try:
        prune_master_cache(out.parent)
    except Exception:
        _logger.exception("master cache prune failed (ignored)")


def _cached_master(paths: list[Path], tag: str, subtract: Optional[np.ndarray] = None) -> Path:
    """Build (or reuse) a master for *paths* and return its .npy path.

    Building costs ~1 s/frame, so the result is cached against the input files'
    mtimes: the masters only change when you shoot new calibration frames.
    """
    out = _master_cache_path(paths, tag)
    if out.exists():
        return _cache_hit(out)
    _logger.info("Building master %s from %d frames…", tag, len(paths))
    master = _build_master(paths)
    if master is None:
        raise ValueError(f"No frames to build master {tag}")
    if subtract is not None:
        master = master - subtract
    tmp = out.with_suffix(".tmp.npy")
    np.save(tmp, master.astype(np.float32))
    tmp.replace(out)
    _after_build(out)
    return out


# A pixel is called defective when it sits this many robust sigma away from its
# own neighbourhood in the master dark. 8 is deliberately conservative: the cost
# of a false positive is one interpolated pixel, but the cost of a false
# negative is a dotted trail across the whole stack.
_HOT_PIXEL_SIGMA = 8.0


def _hot_pixel_map(dark_npy: Path) -> Optional[Path]:
    """Boolean map of defective pixels, from the master dark. Cached beside it.

    Subtracting the dark does NOT deal with these. A hot pixel is not merely
    offset, it is non-linear and noisy: its dark current does not scale with
    exposure the way the master assumes, and it swings frame to frame far more
    than a good pixel. Subtraction leaves a residual, and because the residual
    sits at a fixed DETECTOR position while registration moves each frame onto
    the sky, the stack smears it into a dotted trail along the drift track --
    measured on bubble 2026-08-08, dozens of parallel arcs in a plain mean.

    The combine's rejection does clear them from a normal stack, so this is not
    load-bearing for the usual product. It earns its place elsewhere: anything
    with weak or no rejection sees them plainly -- a plain mean, a single-frame
    export, a two-frame difference -- and removing them at source also drops the
    measured background noise 7.9% (bubble O-III, plain mean, 0.8688 -> 0.8006).
    Better to fix the pixel than to depend on every downstream consumer
    remembering to reject.

    Flagged against a LOCAL median, not a global threshold: dark current varies
    across the sensor and amp glow lifts whole corners, so a global cut brands
    an entire region defective while missing an isolated hot pixel sitting in a
    cool one.
    """
    out = dark_npy.with_name(dark_npy.stem + "_hotmap.npy")
    if out.exists():
        return _cache_hit(out)
    dark = np.load(dark_npy).astype(np.float32)
    resid = dark - _despike(dark)          # 3x3 median: what only this pixel has
    sigma = 1.4826 * float(np.median(np.abs(resid - np.median(resid))))
    if not np.isfinite(sigma) or sigma <= 0:
        return None
    mask = np.abs(resid) > _HOT_PIXEL_SIGMA * sigma
    _logger.info("Hot-pixel map: %d of %d pixels (%.3f%%) flagged at %.1f sigma",
                 int(mask.sum()), mask.size, 100.0 * mask.mean(), _HOT_PIXEL_SIGMA)
    tmp = out.with_suffix(".tmp.npy")
    np.save(tmp, mask)
    tmp.replace(out)
    return out


def load_calibration_set(
    bias_paths: list[Path],
    dark_paths: list[Path],
) -> Optional[CalibrationSet]:
    """Build/reuse master bias and (bias-subtracted) master dark on disk.

    Darks are grouped by exposure and the largest group wins, so a directory
    holding a stray 60 s dark among 300 s ones does not poison the master.
    Returns None when there is nothing to calibrate with.
    """
    if not bias_paths and not dark_paths:
        return None

    bias_npy = _cached_master(bias_paths, "bias") if bias_paths else None
    bias_arr = np.load(bias_npy, mmap_mode="r") if bias_npy else None

    dark_npy = dark_exptime = None
    if dark_paths:
        by_exp: dict[float, list[Path]] = {}
        for p in dark_paths:
            try:
                exp = round(float(fits.getheader(p).get("EXPTIME", 0.0)), 2)
            except Exception:
                continue
            by_exp.setdefault(exp, []).append(p)
        if by_exp:
            dark_exptime, chosen = max(by_exp.items(), key=lambda kv: len(kv[1]))
            if len(by_exp) > 1:
                _logger.info(
                    "Master dark: using %d frames at %.1fs (ignoring %s)",
                    len(chosen), dark_exptime,
                    ", ".join(f"{len(v)}x{k:.0f}s" for k, v in by_exp.items()
                              if k != dark_exptime),
                )
            dark_npy = _cached_master(chosen, f"dark{dark_exptime:g}", subtract=bias_arr)
    bias_arr = None
    hotmap_npy = _hot_pixel_map(dark_npy) if dark_npy is not None else None
    return CalibrationSet(bias_npy, dark_npy, dark_exptime, hotmap_npy=hotmap_npy)


def results_dir(dso_name: str) -> Path:
    """Where finished products go: ``<image_dir>/Iris/<dso>/``.

    Beside the lights and calibration frames rather than in scratch, so a
    target's stacks and colour renders travel with its data instead of living in
    a directory that gets cleared. Nothing under Iris/ can be mistaken for a
    light frame — every path that collects lights requires the parent directory
    to be named LIGHT — so writing FITS here cannot contaminate a frame scan.
    """
    from configs import config
    out = Path(config.data()["nina"]["image_dir"]) / "Iris" / dso_name
    out.mkdir(parents=True, exist_ok=True)
    return out


def stack_like(lights, filter_name: Optional[str] = None) -> Optional[Path]:
    """The light whose camera gain the stack of *lights* will be built at, or None.

    The same rule as stack(): the house gain for the filter when any light is
    at it (house_gain), else the lights' majority (select_gain). Every caller
    that asked for calibration "like paths[0]" got the FIRST light's gain, and
    on a target shot at gain 0 before its filter moved to 26 that is the old
    gain: IC 405's every gain-26 stack to 2026-11-24 was handed the gain-0
    bias, darks and flats, which stack() then dropped as mismatched, and the
    nebula was rendered uncalibrated (no bias, no flat) while gain-26 flats sat
    on disk. *lights* may be one path too.
    """
    if lights is None:
        return None
    if isinstance(lights, (str, Path)):
        return Path(lights)
    paths = [Path(p) for p in lights]
    if not paths:
        return None
    _gain, kept, _other = select_gain(paths, house=house_gain(filter_name))
    return kept[0] if kept else paths[0]


def calibration_paths_from_config(
    filter_name: Optional[str] = None,
    like=None,
) -> tuple[list[Path], list[Path], list[Path]]:
    """(bias, dark, flat) frame paths from the ``calibration`` config block.

    Flats are only returned when *filter_name* is given, since they are
    per-filter, and they are matched by FITS header rather than by directory
    layout (see flats_by_filter). *like* is a light frame, or the stack's
    whole list of lights: with it, only the calibration at the gain the stack
    will be built at is returned (stack_like, match_calibration), since a
    master at another gain is worse than none. Pass the LIST wherever the
    lights may mix gains (2026-11-24): the first light's gain is not the
    stack's once a filter has moved to another.
    """
    from configs import config
    like = stack_like(like, filter_name)
    cal = config.data().get("calibration", {}) or {}
    bias = _collect_fits(Path(cal["bias_dir"])) if cal.get("bias_dir") else []
    dark = _collect_fits(Path(cal["dark_dir"])) if cal.get("dark_dir") else []
    flat: list[Path] = []
    if filter_name and cal.get("flat_root"):
        flat = flats_by_filter(Path(cal["flat_root"])).get(filter_name, [])
    n_sets = int(cal.get("flat_sets", 3))
    if like is None:
        return bias, dark, newest_flat_sets(flat, n_sets)
    # With the lights' gain known, every session's BIAS and DARK under the
    # calibration root are candidates too (2026-10-28): narrowband moves to
    # gain 26 while broadband stays at 0, and N.I.N.A writes each new set to
    # cdk17/<date>/BIAS|DARK, where a single configured folder never looks.
    # match_calibration then keeps only the lights' gain. Flats are matched
    # BEFORE the newest-sets cut, so older sets at another gain cannot crowd
    # the matching ones out of it.
    root = cal.get("calib_root") or cal.get("flat_root")
    if root:
        bias = _dedupe(bias + session_frames(Path(root), "BIAS"))
        dark = _dedupe(dark + session_frames(Path(root), "DARK"))
    bias, dark, flat, _note = match_calibration(camera_gain(Path(like)), bias, dark, flat)
    return bias, dark, newest_flat_sets(flat, n_sets)


def session_frames(root: Path, kind: str) -> list[Path]:
    """Every frame in root/<session>/<KIND>/ (BIAS or DARK), sorted."""
    out: list[Path] = []
    if root.is_dir():
        for d in sorted(root.glob("*/%s" % kind)):
            if d.is_dir():
                out += _collect_fits(d)
    return out


def _dedupe(paths: list[Path]) -> list[Path]:
    seen, out = set(), []
    for p in paths:
        k = str(Path(p).resolve()).lower()
        if k not in seen:
            seen.add(k)
            out.append(Path(p))
    return out


def calibration_from_config(filter_name: Optional[str] = None,
                            like=None) -> Optional[CalibrationSet]:
    """Build the masters named by ``calibration`` config, or None.

    Pass *filter_name* to get that filter's flat attached as well; without it
    the set is bias+dark only, because a flat is meaningless across filters.
    Pass *like*, the stack's lights (or one of them), to get the masters at the
    gain the stack is built at (stack_like).
    """
    try:
        bias, dark, flat = calibration_paths_from_config(filter_name, like=like)
        if not bias and not dark:
            return None
        cal = load_calibration_set(bias, dark)
        if cal is not None and flat:
            npy = build_master_flat_npy(flat, cal, (filter_name or "").replace("-", ""))
            if npy is not None:
                cal = cal._replace(flat_npy=npy)
                lights = ([] if like is None else [like] if isinstance(like, (str, Path))
                          else list(like))
                # No light named = no gain known = no pool: the one master, as before.
                if lights and flat_match_mode() == "nearest":
                    gain = camera_gain(Path(stack_like(lights, filter_name)))
                    pool = flat_pool_for(lights, flat, gain, filter_name=filter_name)
                    cal = cal._replace(flat_pool=tuple(str(p) for p in pool))
                    # Build the named lights' masters here, in the parent, so
                    # pool workers find them on disk and never race to build.
                    for lp in lights:
                        flat_npy_for_light(lp, cal)
        return cal
    except Exception:
        _logger.exception("Could not build calibration masters — using raw frames")
        return None


def _dark_exptime(dark_paths) -> Optional[float]:
    """Exposure of the dominant exposure group in *dark_paths*."""
    groups: dict[float, int] = {}
    for p in dark_paths or []:
        try:
            e = round(float(fits.getheader(p).get("EXPTIME", 0.0)), 2)
        except Exception:
            continue
        groups[e] = groups.get(e, 0) + 1
    return max(groups, key=groups.get) if groups else None


def build_master_flat_npy(flat_paths: list[Path], cal: CalibrationSet,
                          tag: str) -> Optional[Path]:
    """Bias/dark-corrected, mean-normalised master flat, cached as .npy.

    Flats are exposed long enough for dark current to matter (47.5 s on Ha here,
    against 300 s darks), so the master dark is scaled by the exposure ratio
    rather than ignored. The result is floored at 0.05 so dividing by it can
    never blow a pixel up by more than 20x, and so _apply_calibration needs no
    zero-guard on the hot path.
    """
    if not flat_paths:
        return None
    out = _master_cache_path(flat_paths, f"flat_{tag}")
    if out.exists():
        return _cache_hit(out)
    _logger.info("Building master flat %s from %d frames…", tag, len(flat_paths))
    master = _build_master(flat_paths)
    if master is None:
        return None
    try:
        exptime = float(fits.getheader(flat_paths[0]).get("EXPTIME", 0.0))
    except Exception:
        exptime = 0.0
    if cal.bias_npy is not None:
        master = master - np.asarray(np.load(cal.bias_npy, mmap_mode="r"), np.float32)
    if cal.dark_npy is not None and cal.dark_exptime and exptime:
        master = master - (np.asarray(np.load(cal.dark_npy, mmap_mode="r"), np.float32)
                           * (exptime / cal.dark_exptime))
    mean = float(np.mean(master))
    if not np.isfinite(mean) or mean == 0:
        return None
    master = np.clip(master / mean, 0.05, None).astype(np.float32)
    tmp = out.with_suffix(".%d.tmp.npy" % os.getpid())
    np.save(tmp, master)
    tmp.replace(out)
    _after_build(out)
    return out


def _apply_calibration(frame: np.ndarray, cal: Optional[CalibrationSet],
                       exptime: Optional[float], path=None) -> np.ndarray:
    """Subtract master bias and exposure-scaled master dark, in place."""
    if cal is None:
        return frame
    if cal.bias_npy is not None:
        frame -= np.load(cal.bias_npy, mmap_mode="r")
    if cal.dark_npy is not None:
        dark = np.load(cal.dark_npy, mmap_mode="r")
        # Dark current is linear in exposure, and the master is bias-subtracted,
        # so a light shot at a different length scales cleanly.
        if exptime and cal.dark_exptime and abs(exptime - cal.dark_exptime) > 1e-6:
            frame -= np.asarray(dark, dtype=np.float32) * (exptime / cal.dark_exptime)
        else:
            frame -= dark
    flat_npy = flat_npy_for_light(path, cal) if path is not None else cal.flat_npy
    if flat_npy is not None:
        # (raw - bias - dark) / flat, in that order. The master is normalised to
        # mean 1 and floored away from zero at build time, so this needs no
        # guard and no temporary the size of the frame. With the frame's path
        # known the flat is its own night's (flat_npy_for_light).
        frame /= np.load(flat_npy, mmap_mode="r")
    if cal.hotmap_npy is not None:
        # Replace known-defective pixels with their own neighbourhood. Last,
        # so the value substituted is a calibrated one. Only pixels the master
        # dark already condemned are touched -- a star landing on one loses a
        # single sample, against a dotted trail across the whole stack if it
        # does not. See _hot_pixel_map.
        mask = np.load(cal.hotmap_npy, mmap_mode="r")
        if mask.shape == frame.shape:
            frame[mask] = _despike(frame)[mask]
    return frame


def _calibrate(
    frame: np.ndarray,
    master_bias: Optional[np.ndarray],
    master_dark: Optional[np.ndarray],
    master_flat: Optional[np.ndarray],
) -> np.ndarray:
    result = frame.copy()
    if master_bias is not None:
        result -= master_bias
    if master_dark is not None:
        result -= master_dark
    if master_flat is not None:
        with np.errstate(divide="ignore", invalid="ignore"):
            result = np.where(master_flat != 0, result / master_flat, result)
    return result


# ---------------------------------------------------------------------------
# FWHM measurement
# ---------------------------------------------------------------------------

def _get_arcsec_per_pixel() -> float:
    try:
        from configs import config
        return float(config.data()["nina"]["arc_sec_per_pixel"])
    except Exception:
        return 1.0


def _count_sources(frame: np.ndarray) -> int:
    """Count detected stars in a frame using sep (astroalign dependency).

    Counts on the despiked frame: with uncalibrated lights, hot pixels dwarf
    the real star count (observed: 74,805 "sources" on an sh2-92 Ha sub whose
    true star count was ~600) and would steer the reference pick.

    Detection is deliberately coarse (thresh 8σ, deblending off): this is only
    a *relative* frame-quality proxy for the reference pick, not a science
    catalogue. On a dense field (globular, rich Milky Way) the default 3σ +
    deblend spends ~60 s/frame carving 35 k blended sources out of the cluster
    and nebulosity — pure waste for a comparison, and dominated by noise so the
    ranking is worse anyway. 8σ + no deblend gives the same *ordering* of frame
    quality in ~1.5 s/frame (40× faster on m92).
    """
    try:
        import sep
        data = np.ascontiguousarray(_despike(frame.astype(float)))
        bkg = sep.Background(data)
        sources = sep.extract(data - bkg.back(), thresh=8.0, err=bkg.rms(),
                              deblend_cont=1.0)
        return len(sources)
    except Exception:
        return 0


def _despike(frame: np.ndarray) -> np.ndarray:
    """3×3 median filter: annihilates single-pixel spikes, barely touches stars.

    OpenCV's medianBlur, then scipy. cv2 only accepts uint8/uint16/float32 at
    ksize=3, so any other dtype (the FWHM pass loads frames as float64) goes
    through a float32 copy and comes back in its own dtype: a raw frame's
    values are 16-bit integers, exact in float32, and a calibrated frame is
    float32 already, so nothing is lost; the result is only ever used for
    detection anyway.

    The OpenCV path matters: this is called once per frame in the quality
    pass and once per frame inside the registration loop, and scipy's
    generic n-d median_filter takes ~5.8 s on a 61 MP (6388×9576) frame.
    cv2.medianBlur is the same 3×3 median, specialised for 2-D, and runs it
    in ~0.02-0.08 s, bit-identical in the interior (verified on real sh2-92
    Ha subs and on IC 410 O-III, 2026-11-05). Until 2026-11-05 a torch
    median (gpu_accel.median3) was tried FIRST: measured on the Spark's GB10
    it takes 2.3 s a call, 100x slower than cv2, and the Spark paid 134 s of
    it per 53-frame filter while the PC, with no torch, took the fast path.

    Used on the DETECTION side of registration only (find_transform control
    points, reference source counts) — transforms are always applied to the
    original data. Without darks (calibration dirs are unset in config), hot
    pixels stay in the lights and outshine the stars on narrowband channels;
    astroalign then matches frames on the hot-pixel pattern, which is fixed to
    the sensor, and returns identity transforms with perfect residuals while
    the real sky drifts. Observed on sh2-92 Ha (2026-07-11): 31/31 frames
    "aligned" at identity, sky drifted 63 px over the night, every star smeared
    away — the stack's sharpest objects were the hot pixels themselves.
    """
    if frame.ndim == 2:
        try:
            import cv2
            if frame.dtype in (np.uint8, np.uint16, np.float32):
                return cv2.medianBlur(np.ascontiguousarray(frame), 3)
            out = cv2.medianBlur(np.ascontiguousarray(frame, dtype=np.float32), 3)
            return out.astype(frame.dtype, copy=False)
        except Exception:
            _logger.debug("cv2 despike unavailable, falling back to scipy", exc_info=True)
    from scipy.ndimage import median_filter
    return median_filter(frame, size=3)


def _reference_index_by_fwhm(fwhm_scores: list[float]) -> Optional[int]:
    """Return the index of the frame with the sharpest stars (lowest positive
    FWHM), or None if no frame has a measured FWHM.

    This is the preferred reference picker: the sharpest frame gives astroalign
    the cleanest control points and aligns the rest most reliably. The old
    "most detected sources" heuristic (_best_reference_idx) reliably picked the
    *worst* frame on low-SNR channels — the blurriest/noisiest sub also has the
    most detections, and astroalign could not match its bloated/noise centroids.
    Observed on ngc5907 B: the most-sources frame (also the worst FWHM, 13.8 px)
    aligned only 1/17 others, while every other candidate aligned 16-17/17.

    Guards against mis-measured FWHM: on a noise-dominated frame the per-star
    Gaussian fits collapse onto hot pixels, so the mean FWHM reads sub-pixel
    (~0.7 px). Picking that frame is just as bad as the old heuristic (observed
    on ngc5907 R: a 0.74 px "sharpest" reference aligned only 1/34). A real star
    cannot be much sharper than the session median, so we discard any frame whose
    FWHM is below 0.5x the median of measured frames before taking the minimum.
    """
    positive = [(f, i) for i, f in enumerate(fwhm_scores) if f and f > 0.0]
    if not positive:
        return None
    median_fwhm = float(np.median([f for f, _ in positive]))
    floor = 0.5 * median_fwhm
    plausible = [(f, i) for f, i in positive if f >= floor]
    if not plausible:
        # Every measured frame is implausibly sharp (degenerate fits across the
        # board) — fall back to the source-count picker rather than trust them.
        _logger.warning(
            "FWHM reference picker: all %d measured frames below floor %.2f px "
            "(median %.2f px) — falling back to source count",
            len(positive), floor, median_fwhm,
        )
        return None
    n_excluded = len(positive) - len(plausible)
    best_fwhm, best_idx = min(plausible)
    _logger.info(
        "Registration reference = frame %d (sharpest plausible, FWHM %.2f px; "
        "median %.2f px, excluded %d mis-measured)",
        best_idx, best_fwhm, median_fwhm, n_excluded,
    )
    return best_idx


def _best_reference_idx(frames: list[np.ndarray]) -> int:
    """
    Sample up to 10 evenly-spaced frames and return the index of the one
    with the most detected sources. Fallback reference picker used only when no
    FWHM is available — prefer _reference_index_by_fwhm (see its docstring for
    why source count is a poor criterion on noisy channels).
    """
    step = max(1, len(frames) // 10)
    candidates = list(range(0, len(frames), step))[:10]
    best_idx = candidates[0]
    best_count = -1
    for i in candidates:
        count = _count_sources(frames[i])
        _logger.debug("Reference candidate frame %d: %d sources", i, count)
        if count > best_count:
            best_count = count
            best_idx = i
    _logger.info("Selected frame %d as registration reference (%d sources)", best_idx, best_count)
    return best_idx


_REG_MIN_MATCHED_STARS = 10
_REG_MAX_MEDIAN_RESIDUAL_PX = 2.0

# astroalign builds its matching triangles from only the N brightest detected
# sources (default 50). When two frames have very different noise floors — e.g.
# subs taken on nights with different sky background — their brightest-50 sets
# don't overlap, and registration fails with "triangles exhausted" even though
# the field is identical. Raising this so enough real stars enter both sets
# bridges those frames. Measured on ngc5907 R (background 600 vs 250 across
# nights): 50 -> 8/35 frames registered, 200 -> 35/35. 200 is also faster than
# 100 here, because failed matches are what burn time (they exhaust the full
# triangle list before giving up).
_REG_MAX_CONTROL_POINTS = 200


def _reference_control_points(reference_det: np.ndarray) -> Optional[np.ndarray]:
    """Return the reference's (N, 2) control points, or None if unavailable.

    ``astroalign.find_transform(source, target)`` runs its own source extraction
    on *both* arguments every call, so registering N frames against one reference
    re-detects the reference's stars N times — 1.5 s of the 3.8 s per-frame
    find_transform on a 61 MP frame, repeated for nothing. find_transform also
    accepts an (N, 2) array of source positions in place of an image, so extract
    the reference's points once and pass those instead. Verified on sh2-92 Ha
    subs: the returned transform matrix is bit-identical either way.

    Returns None if astroalign's private extractor moves or finds too few
    sources; callers then pass the reference image itself, as before — same
    result, just slower.
    """
    try:
        pts = np.asarray(_astroalign._find_sources(reference_det))[:_REG_MAX_CONTROL_POINTS]
        if len(pts) >= 3:
            return pts
    except Exception:
        _logger.debug("Reference source pre-extraction unavailable", exc_info=True)
    return None


def _apply_affine(transform, frame: np.ndarray, ref_shape: tuple[int, int]):
    """Warp *frame* onto a *ref_shape* grid. Returns (aligned float32, footprint).

    Does what ``astroalign.apply_transform`` does, minus its two avoidable costs.
    On a 61 MP frame that call takes 4.1 s — about half the per-frame
    registration budget — and only 2.4 s of it is the warp anyone wanted:

      * 1.15 s warping a second, all-zero image just to learn which output
        pixels fell outside the source. That is pure geometry, and cv2 gets the
        same mask in 0.09 s (1758 differing pixels out of 61 M, all in a 1-px
        edge sliver — cv2 and skimage are bit-identical on integer shifts).
      * 0.52 s taking the median of the whole frame for the out-of-bounds fill
        value. Every pixel it fills is about to be masked anyway; a ::8
        subsample gives the same number to 1 ADU in 0.01 s.

    The data warp itself is left exactly as astroalign does it — same order-3
    spline, same clip and preserve_range — because the convergence RMSE this
    feeds is sensitive to the resampling kernel. Swapping in cv2's bicubic
    (sharpening) moved the whole curve +8%, and its bilinear (smoothing) -13%,
    which would quietly shift every stored slope in convergence.json and the
    `done` decisions made from them. 1.6x is worth more than 34x here.
    """
    try:
        from stacking import gpu_accel
        res = gpu_accel.apply_affine(np.asarray(transform.params), frame, ref_shape)
        if res is not None:
            return res
    except Exception:
        _logger.exception("GPU warp failed — falling back to CPU")

    try:
        from skimage.transform import warp

        aligned = warp(
            frame, inverse_map=transform.inverse, output_shape=ref_shape, order=3,
            mode="constant", cval=float(np.median(frame[::8, ::8])),
            clip=True, preserve_range=True,
        )
        footprint = _warp_footprint(transform, frame.shape, ref_shape)
        return aligned, footprint
    except Exception:
        _logger.debug("Fast warp unavailable, falling back to astroalign", exc_info=True)

    # apply_transform only reads the target's shape, so an unwritten array is
    # enough and costs nothing.
    return _astroalign.apply_transform(transform, frame, np.empty(ref_shape, dtype=np.float32))


def _warp_footprint(transform, src_shape: tuple[int, int], ref_shape: tuple[int, int]):
    """True where the warped output pulled from outside the source frame.

    Matches astroalign's ``warp(zeros, cval=1.0) > 0.4`` test, computed on a
    uint8 mask with cv2 when available (0.09 s vs 1.15 s).
    """
    h, w = ref_shape
    try:
        import cv2
        covered = cv2.warpAffine(
            np.ones(src_shape, dtype=np.uint8),
            np.asarray(transform.params, dtype=np.float64)[:2, :], (w, h),
            flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0,
        )
        return covered < 0.6
    except Exception:
        _logger.debug("cv2 footprint unavailable, using skimage", exc_info=True)
    from skimage.transform import warp
    return warp(np.zeros(src_shape, dtype="float32"), inverse_map=transform.inverse,
                output_shape=ref_shape, cval=1.0) > 0.4


def _load_calibrated(path: Path, cal: Optional["CalibrationSet"]) -> np.ndarray:
    """Load a light frame and remove its bias + dark pedestal."""
    frame = _load_fits_2d(path)
    if cal is None:
        return frame
    try:
        exptime = float(fits.getheader(path).get("EXPTIME", 0.0)) or None
    except Exception:
        exptime = None
    return _apply_calibration(frame, cal, exptime, path=path)


def _register_one(
    path: Path,
    det_target: np.ndarray,
    ref_shape: tuple[int, int],
    scale: int,
    cal: Optional["CalibrationSet"] = None,
    crop: Optional[tuple[int, int, int, int]] = None,
) -> tuple[Optional[np.ndarray], str]:
    """Register one frame against *det_target*, downscaled by *scale*.

    Returns (downscaled aligned frame, "") on success, or (None, reason) — the
    reason is prefixed "QA:" when the frame was rejected rather than errored.
    With *crop* = (y0, y1, x0, x1) in reference pixels, the first element is
    instead a pair (downscaled frame, native-resolution crop): the stacking
    movie shows the field small and one patch at 1:1, and a downscaled frame
    has already averaged away the noise the patch is there to show.
    Runs in a worker process (see _registration_pool), so it takes a path rather
    than an array, reports outcomes by return value rather than by logging, and
    never touches shared state.

    *det_target* is the reference's control points (see
    _reference_control_points) or, in the serial fallback, the reference image.
    """
    frame = None
    try:
        frame = _load_calibrated(path, cal)
    except Exception as exc:
        return None, f"load failed: {exc}"
    aligned, reason = _register_one_array(frame, det_target, ref_shape)
    frame = None  # free full-res copy
    if aligned is None:
        return None, reason
    small = _downsample_mean(aligned, scale)
    if crop is not None:
        y0, y1, x0, x1 = crop
        return (small, np.ascontiguousarray(aligned[y0:y1, x0:x1])), ""
    return small, ""


def _register_one_array(frame: np.ndarray, det_target: np.ndarray,
                        ref_shape: tuple[int, int]) -> tuple[Optional[np.ndarray], str]:
    """Register one already-loaded, already-calibrated frame onto *ref_shape*.

    The QA rules live here so the streaming path in stack() and the pooled path
    in _prepare_for_convergence cannot drift apart on what counts as a good
    registration.
    """
    try:
        transform, (src_pts, dst_pts) = _astroalign.find_transform(
            _despike(frame), det_target,
            max_control_points=_REG_MAX_CONTROL_POINTS,
        )
    except Exception as exc:
        return None, f"registration failed: {exc}"

    n_matched = len(src_pts) if src_pts is not None else 0
    if n_matched < _REG_MIN_MATCHED_STARS:
        return None, f"QA: dropped — {n_matched} matched stars"

    pts_tx = transform(np.asarray(src_pts))
    residuals = np.sqrt(np.sum((pts_tx - np.asarray(dst_pts)) ** 2, axis=1))
    if float(np.median(residuals)) > _REG_MAX_MEDIAN_RESIDUAL_PX:
        return None, "QA: dropped — high residual"

    try:
        aligned, footprint = _apply_affine(transform, frame, ref_shape)
    except Exception as exc:
        return None, f"apply_transform failed: {exc}"

    aligned = aligned.astype(np.float32)
    aligned[footprint.astype(bool)] = np.nan
    return aligned, ""


# Workers per registration pool. `snr` already runs its filters in parallel
# threads, so the real budget is workers x filters, and RAM binds before cores
# do: a worker peaks near 1 GB, because skimage's warp upcasts the 61 MP frame
# to float64. Measured peak RSS on the usual two-filter night was 9.7 GB at 4
# workers each; 3 holds it to 8.0 GB, which leaves room for N.I.N.A on this
# 29 GB box and costs only 9% wall-clock (347 s -> 378 s).
_REG_POOL_WORKERS = 3


def _reg_worker_init() -> None:
    """Detach a spawned worker from the app's log file.

    Windows spawn makes each worker re-import the parent's __main__ — in
    production that is start_srt.py, which pulls in the whole app and with it a
    FileHandler on iris.log. Three workers appending to the one log file is
    exactly what the logging docs warn against, and they have nothing to say
    anyway: _register_one reports outcomes through its return value.
    """
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(logging.NullHandler())


@contextmanager
def _registration_pool(enabled: bool):
    """Yield a process pool for one prep call's registration, or None.

    Created and torn down per call so the worker processes' full-resolution
    frame buffers are returned to the OS between runs rather than sitting on an
    idle long-lived pool — this module lives inside an always-on server.
    """
    if not enabled:
        yield None
        return
    try:
        from concurrent.futures import ProcessPoolExecutor
        pool = ProcessPoolExecutor(max_workers=_REG_POOL_WORKERS,
                                   initializer=_reg_worker_init)
    except Exception:
        _logger.exception("Could not start registration pool — registering serially")
        yield None
        return
    try:
        yield pool
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _register_frames(
    frames: list[np.ndarray],
    fwhm_scores: Optional[list[float]] = None,
) -> tuple[list[np.ndarray], list[int]]:
    """
    Register all frames to the best reference frame using an affine transform.
    The reference is chosen as the frame with the most detected stars.

    Returns (registered_frames, surviving_indices) where surviving_indices[i]
    is the index in the *input* list that produced registered_frames[i].  The
    caller must use these indices to keep any parallel per-frame data (e.g.
    FWHM weights) in sync with the returned frame list.

    Frames are dropped when:
      - astroalign cannot find a transform at all,
      - the transform was fit from fewer than _REG_MIN_MATCHED_STARS pairs, or
      - the median residual of the matched pairs exceeds _REG_MAX_MEDIAN_RESIDUAL_PX
        (a successful affine fit on garbage matches will still return — this
        catches that case).
    """
    if not _REGISTER_AVAILABLE or len(frames) < 2:
        return frames, list(range(len(frames)))

    ref_idx = _reference_index_by_fwhm(fwhm_scores) if fwhm_scores is not None else None
    if ref_idx is None:
        ref_idx = _best_reference_idx(frames)
    reference = frames[ref_idx]
    # Transforms are found on despiked copies (hot pixels are fixed to the
    # sensor and would vote for the identity transform — see _despike) but
    # applied to the original frames so no real signal is filtered.
    reference_det = _despike(reference)
    ref_pts = _reference_control_points(reference_det)
    if ref_pts is not None:
        reference_det = ref_pts
    registered = [reference]
    surviving_indices = [ref_idx]
    failed = 0
    poor_qa = 0
    for i, frame in enumerate(frames):
        if i == ref_idx:
            continue
        try:
            transform, (src_pts, dst_pts) = _astroalign.find_transform(
                _despike(frame), reference_det,
                max_control_points=_REG_MAX_CONTROL_POINTS,
            )
        except Exception as exc:
            failed += 1
            _logger.warning("Registration failed for frame %d: %s", i, exc)
            continue

        n_matched = len(src_pts) if src_pts is not None else 0
        if n_matched < _REG_MIN_MATCHED_STARS:
            poor_qa += 1
            _logger.warning(
                "Frame %d dropped — only %d matched stars (< %d)",
                i, n_matched, _REG_MIN_MATCHED_STARS,
            )
            continue

        transformed = transform(np.asarray(src_pts))
        residuals = np.sqrt(np.sum((transformed - np.asarray(dst_pts)) ** 2, axis=1))
        median_residual = float(np.median(residuals))
        if median_residual > _REG_MAX_MEDIAN_RESIDUAL_PX:
            poor_qa += 1
            _logger.warning(
                "Frame %d dropped — registration residual %.2f px > %.2f",
                i, median_residual, _REG_MAX_MEDIAN_RESIDUAL_PX,
            )
            continue

        try:
            aligned, footprint = _apply_affine(transform, frame, reference.shape)
        except Exception as exc:
            failed += 1
            _logger.warning("apply_transform failed for frame %d: %s", i, exc)
            continue

        aligned = aligned.astype(np.float32)
        # astroalign's footprint is True for pixels that fell outside the
        # source frame after the transform — those carry no real signal, so
        # mark them NaN and let the combine step ignore them.
        aligned[footprint.astype(bool)] = np.nan
        registered.append(aligned)
        surviving_indices.append(i)

    _logger.info(
        "Registration: %d/%d frames aligned, %d failed, %d rejected by QA",
        len(registered), len(frames), failed, poor_qa,
    )
    return registered, surviving_indices


def _measure_fwhm(path: Path) -> float:
    """Return mean FWHM in pixels, or 0.0 if measurement fails / no stars found."""
    return _measure_fwhm_and_stars(path)[0]


def _measure_fwhm_and_stars(path: Path) -> tuple[float, int]:
    """Return (mean FWHM px, detected star count).

    Both come from the same source-detection pass in _calculate_fwhm, so this
    costs no more than measuring FWHM alone. Returns (0.0, 0) if detection
    fails entirely; returns (0.0, count) if stars were found but the FWHM fit
    was degenerate — callers treat FWHM 0.0 as "unmeasured".
    """
    if not _FWHM_AVAILABLE:
        return 0.0, 0
    try:
        fwhm_px, _, count, _ = _calculate_fwhm(path, arcsec_per_pixel=_get_arcsec_per_pixel())
        count = int(count)
        if count > 0 and fwhm_px > 0:
            return float(fwhm_px), count
        return 0.0, count
    except Exception as exc:
        _logger.warning("FWHM/star measurement failed for %s: %s", path.name, exc)
    return 0.0, 0


# Workers for the quality pass (FWHM + star count per frame). The pass is
# per-frame independent and, measured on the Spark 2026-11-05 (IC 410 O-III,
# 53 frames), 62 % of a stack's wall time at 9.6 s a frame on one core:
# sigma-clipped stats 2.8 s, DAOStarFinder 2.4 s, ~1100 Gaussian+Moffat fits
# 3.0 s. Threads do not help (the fit loop is pure Python under the GIL:
# 6 threads 7.9 -> 6.9 s a frame); processes do (6 workers 1.5 s a frame,
# 12 workers 1.35, memory-bound by then), with identical answers. A worker
# peaks near 2 GB (the 61 MP frame as float64 plus its despiked and
# background-subtracted copies), so the count follows the cores, not the
# frame count: 20 cores -> 6 (the Spark), 8 -> 2 (the observatory PC, where
# the frame_stats cache usually answers anyway and N.I.N.A needs the RAM).
def _in_a_worker() -> bool:
    """True inside a multiprocessing child. A pool is never started from one:
    a caller script without an `if __name__ == "__main__"` guard would
    otherwise re-run its top level in every spawned worker and each worker
    would start its own pool (42 orphans from one scratch script,
    2026-11-05); inside a worker the per-frame work is simply done inline."""
    try:
        import multiprocessing
        return multiprocessing.parent_process() is not None
    except Exception:
        return False


def _machine_pool_workers(cap: int = 6, min_ram_gb: float = 48.0,
                          ram_gb: Optional[float] = None, cpus: Optional[int] = None) -> int:
    """Workers for a per-frame process pool on this machine: cores // 3, at
    most *cap*, and 1 (serial, the code as it was) on a box with less than
    *min_ram_gb*: a worker peaks near 2 GB, the observatory PC has 29 GB
    with N.I.N.A beside it, and its commands stack filters in threads, so
    the real budget there is workers x filters. The Spark (122 GB, 20
    cores) gets 6."""
    if ram_gb is None:
        try:
            import psutil
            ram_gb = psutil.virtual_memory().total / 2 ** 30
        except Exception:
            try:
                ram_gb = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 2 ** 30
            except Exception:
                ram_gb = 0.0
    if ram_gb < min_ram_gb:
        return 1
    return min(cap, max(1, (cpus or os.cpu_count() or 2) // 3))


_FWHM_POOL_WORKERS = _machine_pool_workers()
_FWHM_POOL_MIN_FRAMES = 4
# stack()'s streaming registration (load, calibrate, find_transform, warp,
# spill) in the same kind of pool, 2026-11-05: 2 s a frame on one core,
# astroalign's matching the CPU half of it. A SPAWN context, not fork: the
# workers warp on the GPU, and CUDA cannot be initialised in a forked child
# of a process that has already used it (the render denoises in the parent).
_STACK_REG_WORKERS = _machine_pool_workers()


def _register_spill_worker(i: int, path: Path, det_target, ref_shape, master_npys,
                           tmp_dir: str):
    """One frame of stack()'s streaming registration, in a worker or inline:
    load, calibrate against the master .npy paths, register onto the shared
    control points, level to its own sky median and spill as f<i>.npy.
    Returns (i, npy path or None, level, reason)."""
    # the flat may be per frame: {str(light): npy, None: the default} (flat_match)
    flat_npy = master_npys[2]
    if isinstance(flat_npy, dict):
        flat_npy = flat_npy.get(str(Path(path)), flat_npy.get(None))
    bias, dark, flat = (np.load(m, mmap_mode="r") if m else None
                        for m in (master_npys[0], master_npys[1], flat_npy))
    try:
        frame = _calibrate(_load_fits_2d(Path(path)), bias, dark, flat)
    except Exception as exc:
        return i, None, 0.0, f"load failed: {exc}"
    aligned, reason = _register_one_array(frame, det_target, ref_shape)
    frame = None
    if aligned is None:
        return i, None, 0.0, reason
    level = float(np.nanmedian(aligned))
    if np.isfinite(level):
        aligned = aligned - level
    else:
        level = 0.0
    out = Path(tmp_dir) / f"f{i:04d}.npy"   # i = the frame's index in `accepted`
    np.save(out, aligned.astype(np.float32, copy=False))
    return i, str(out), level, ""


def _register_many(pending: list, det_target, ref_shape, master_npys, tmp_dir: Path,
                   cancel_cb=None, progress_cb=None, n_total: int = 0,
                   workers: Optional[int] = None) -> dict:
    """{i: (npy or None, level, reason)} for every (i, path) in *pending*,
    through a spawn-context process pool when there are enough frames and
    workers, inline otherwise or when the pool cannot start. Same answers."""
    n_workers = _STACK_REG_WORKERS if workers is None else workers
    if _in_a_worker():
        n_workers = 1
    results: dict = {}
    tick = max(1, (n_total or len(pending)) // 10)
    if n_workers > 1 and len(pending) >= _FWHM_POOL_MIN_FRAMES:
        pool = None
        try:
            import multiprocessing
            from concurrent.futures import ProcessPoolExecutor
            pool = ProcessPoolExecutor(max_workers=min(n_workers, len(pending)),
                                       mp_context=multiprocessing.get_context("spawn"),
                                       initializer=_reg_worker_init)
            futs = [pool.submit(_register_spill_worker, i, p, det_target, ref_shape,
                                master_npys, str(tmp_dir)) for i, p in pending]
            for k, fut in enumerate(as_completed(futs), 1):
                _ckpt(cancel_cb)
                i, out, level, reason = fut.result()
                results[i] = (out, level, reason)
                if progress_cb and k % tick == 0:
                    progress_cb(f"registered {k}/{n_total or len(pending)}…")
            pool.shutdown(wait=True)
            return results
        except Cancelled:
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
            raise
        except Exception:
            _logger.exception("Registration pool failed — registering serially")
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
            results = {}
    for k, (i, p) in enumerate(pending, 1):
        _ckpt(cancel_cb)
        _, out, level, reason = _register_spill_worker(i, p, det_target, ref_shape,
                                                       master_npys, str(tmp_dir))
        results[i] = (out, level, reason)
        if progress_cb and k % tick == 0:
            progress_cb(f"registered {k}/{n_total or len(pending)}…")
    return results


def _measure_many(paths: list[Path], cancel_cb: Optional[Callable[[], bool]] = None,
                  workers: Optional[int] = None) -> "dict[Path, tuple[float, int]]":
    """(FWHM px, star count) for every path, measured in a process pool when
    there are enough frames to pay for one, serially otherwise or when the
    pool cannot start. The answers are the serial ones in any case."""
    n_workers = _FWHM_POOL_WORKERS if workers is None else workers
    if _in_a_worker():
        n_workers = 1
    out: dict[Path, tuple[float, int]] = {}
    if n_workers > 1 and len(paths) >= _FWHM_POOL_MIN_FRAMES:
        try:
            from concurrent.futures import ProcessPoolExecutor
            with ProcessPoolExecutor(max_workers=min(n_workers, len(paths)),
                                     initializer=_reg_worker_init) as pool:
                futs = {pool.submit(_measure_fwhm_and_stars, p): p for p in paths}
                for fut in as_completed(futs):
                    _ckpt(cancel_cb)
                    out[futs[fut]] = fut.result()
            return out
        except Cancelled:
            raise
        except Exception:
            _logger.exception("FWHM pool failed — measuring serially")
            out = {}
    for p in paths:
        _ckpt(cancel_cb)
        out[p] = _measure_fwhm_and_stars(p)
    return out


def _split_cached(
    paths: list[Path],
    precomputed: "Optional[dict[Path, tuple[float, int]]]",
) -> "tuple[dict[Path, tuple[float, int]], list[Path]]":
    """Split *paths* into cache hits and misses against *precomputed*.

    *precomputed* maps a frame path to its already-measured (FWHM px, star
    count) — typically loaded from a `stats`/`bad` frame_stats.json cache so the
    stacker doesn't redo the detection pass. Returns ({path: (fwhm_px, count)}
    for hits, [paths still needing measurement]). A None/empty map means every
    path is a miss (unchanged behaviour).
    """
    if not precomputed:
        return {}, list(paths)
    hits = {p: precomputed[p] for p in paths if p in precomputed}
    misses = [p for p in paths if p not in precomputed]
    return hits, misses


def _combine_tile(
    cube_tile: np.ndarray,
    method: "StackMethod",
    weights: Optional[np.ndarray],
    sigma: float,
) -> np.ndarray:
    """Combine an (N, h, w) cube into an (h, w) 2-D tile.

    NaN entries are treated as non-coverage. `weights` is only used by the
    FWHM-weighted methods and must already be normalised to sum to 1.
    """
    if method == StackMethod.MEAN:
        return np.nanmean(cube_tile, axis=0)

    if method == StackMethod.MEDIAN:
        return np.nanmedian(cube_tile, axis=0)

    if method == StackMethod.SIGMA_CLIP:
        clipped = sigma_clip(cube_tile, sigma=sigma, axis=0, masked=True, stdfunc="mad_std")
        fallback = np.nanmean(cube_tile, axis=0)
        return np.where(clipped.mask.all(axis=0), fallback, np.ma.mean(clipped, axis=0).data)

    if method == StackMethod.FWHM_WEIGHTED:
        nan_mask = np.isnan(cube_tile)
        w = weights[:, None, None].astype(np.float32)
        contrib = (~nan_mask).astype(np.float32) * w
        numer = np.nansum(cube_tile * w, axis=0)
        denom = contrib.sum(axis=0)
        return np.where(denom > 0, numer / np.where(denom > 0, denom, 1.0), np.nan)

    if method == StackMethod.SIGMA_CLIP_FWHM:
        clipped = sigma_clip(cube_tile, sigma=sigma, axis=0, masked=True, stdfunc="mad_std")
        valid = (~clipped.mask).astype(np.float32)
        w = weights[:, None, None].astype(np.float32) * valid
        safe = np.where(np.isnan(cube_tile), 0.0, cube_tile)
        numer = np.sum(safe * weights[:, None, None].astype(np.float32) * valid, axis=0)
        denom = w.sum(axis=0)
        fallback = np.nanmean(cube_tile, axis=0)
        return np.where(denom > 0, numer / np.where(denom > 0, denom, 1.0), fallback)

    raise ValueError(f"Unknown stack method: {method}")


# Threads for the tiled combine (2026-11-05). astropy's sigma clip is a C
# gufunc that releases the GIL, so threads scale and the result is the very
# same code on the same tiles: measured on 47-frame IC 410 O-III tiles,
# 0.32 s serial, 0.064 s at 6 threads, bit-identical. A GPU version was
# built and dropped the same day: exact only in float64 (astropy's axis
# path works in double, and a float32 clip breaks an exact tie at the
# bound the other way at ~1 pixel in 4 M, by up to 0.9 ADU), and in
# float64 the GB10 managed 0.16 s a tile. A tile cube is ~50 MB at 47
# frames, so the threads cost nothing the PC cannot spare.
_COMBINE_THREADS = min(6, max(1, (os.cpu_count() or 2) // 2))


def _combine_tiles(mmaps: list, method: "StackMethod", weights, sigma: float, tile: int,
                   result: np.ndarray, coverage: np.ndarray, cancel_cb=None, progress_cb=None,
                   threads: Optional[int] = None) -> None:
    """Fill *result* and *coverage* tile by tile from the registered frames'
    memmaps, the tiles combined on a thread pool (disjoint slices, so the
    writes need no lock). Serial when *threads* is 1."""
    H, W = result.shape
    boxes = [(y0, min(y0 + tile, H), x0, min(x0 + tile, W))
             for y0 in range(0, H, tile) for x0 in range(0, W, tile)]
    n_total = len(boxes)
    fired: set[int] = set()

    def one(box):
        y0, y1, x0, x1 = box
        cube_tile = np.stack([np.asarray(m[y0:y1, x0:x1]) for m in mmaps], axis=0)
        coverage[y0:y1, x0:x1] = np.sum(~np.isnan(cube_tile), axis=0).astype(np.int32)
        result[y0:y1, x0:x1] = _combine_tile(cube_tile, method, weights, sigma)

    def progress(done: int):
        if progress_cb:
            milestone = (done * 100 // n_total) // 25 * 25
            if milestone > 0 and milestone not in fired:
                fired.add(milestone)
                progress_cb(f"combining {milestone}%…")

    n_threads = _COMBINE_THREADS if threads is None else threads
    if n_threads <= 1 or n_total < 2:
        for k, box in enumerate(boxes, 1):
            _ckpt(cancel_cb)
            one(box)
            progress(k)
        return
    pool = ThreadPoolExecutor(max_workers=min(n_threads, n_total))
    try:
        futs = [pool.submit(one, box) for box in boxes]
        for k, fut in enumerate(as_completed(futs), 1):
            _ckpt(cancel_cb)
            fut.result()
            progress(k)
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown(wait=True)


def _fwhm_weights(fwhm_values: dict, accepted: list[Path]) -> np.ndarray:
    """Build per-frame 1/FWHM² weights, normalised to sum to 1.

    Frames with no FWHM measurement get the median weight of measured frames.
    """
    fwhms = np.array([fwhm_values.get(p, 0.0) for p in accepted], dtype=np.float64)
    zero_mask = fwhms == 0.0
    if zero_mask.any():
        measured = fwhms[~zero_mask]
        fallback_fwhm = float(np.median(measured)) if measured.size > 0 else 1.0
        fwhms[zero_mask] = fallback_fwhm
        _logger.warning(
            "%d frame(s) had no FWHM measurement; assigned median FWHM %.2f px",
            int(zero_mask.sum()), fallback_fwhm,
        )
    weights = 1.0 / (fwhms ** 2)
    weights /= weights.sum()
    return weights


def _select_by_quality(
    paths: list[Path],
    fwhm_values: dict[Path, float],
    star_counts: dict[Path, int],
    max_fwhm: Optional[float] = None,
    max_fwhm_multiplier: Optional[float] = None,
    min_star_fraction: Optional[float] = None,
) -> tuple[list[Path], list[Path], dict]:
    """The single frame-quality gate shared by every stacking path.

    A frame is rejected when, relative to the session medians of the *measured*
    frames, it is:
      * too blurry — FWHM > max_fwhm (or > max_fwhm_multiplier × median FWHM), or
      * too sparse — star count < min_star_fraction × median star count, or
      * unmeasurable — FWHM 0.0 while its peers measured fine (noise-dominated).

    Self-tunes to the night's seeing because thresholds are relative to the
    medians. It is a no-op (keeps every frame) when no frame has a measurable
    FWHM, so it can never reject everything on a host without photutils, and
    when no criterion is active (all thresholds None).

    Returns (accepted, rejected, summary). summary carries the resolved
    thresholds/medians for logging and progress messages.
    """
    measured_fwhm = np.array([v for v in fwhm_values.values() if v > 0.0])
    if measured_fwhm.size == 0:
        return list(paths), [], {"gated": False}

    median_fwhm = float(np.median(measured_fwhm))
    if max_fwhm is None and max_fwhm_multiplier:
        max_fwhm = median_fwhm * max_fwhm_multiplier

    measured_stars = np.array([s for s in star_counts.values() if s > 0], dtype=float)
    median_stars = float(np.median(measured_stars)) if measured_stars.size else None
    min_stars = (
        median_stars * min_star_fraction
        if (median_stars is not None and min_star_fraction) else None
    )

    arcsec = _get_arcsec_per_pixel()
    summary = {
        "gated": max_fwhm is not None or min_stars is not None,
        "median_fwhm": median_fwhm,
        "max_fwhm": max_fwhm,
        "median_stars": median_stars,
        "min_stars": min_stars,
        "arcsec": arcsec,
    }
    crit = []
    if max_fwhm is not None:
        crit.append(f'FWHM <= {max_fwhm * arcsec:.2f}"')
    if min_stars is not None:
        crit.append(f"stars >= {min_stars:.0f}")
    summary["crit_str"] = " & ".join(crit) if crit else "no cut"

    if not summary["gated"]:
        return list(paths), [], summary

    accepted: list[Path] = []
    rejected: list[Path] = []
    for p in paths:
        f = fwhm_values.get(p, 0.0)
        s = star_counts.get(p, 0)
        if f <= 0.0:
            rejected.append(p)
        elif max_fwhm is not None and f > max_fwhm:
            rejected.append(p)
        elif min_stars is not None and s < min_stars:
            rejected.append(p)
        else:
            accepted.append(p)
    return accepted, rejected, summary


# Background-structure gate. On 2026-10-05/06 ngc2146 rose through a tree limb
# at az ~15 deg: 31 L frames carried soft, moving blotches of +-100 ADU, yet
# kept their stars and passed the FWHM/star gate. Stacked, they terraced the
# background (sigma-clip rejected a different subset in each region) and let a
# satellite trail through (the per-pixel spread was wide enough to hide it).
# Score = robust range of a frame's coarse background map minus the session's
# median map (both normalised to their own level), after removing a plane, so
# the target itself and smooth moon/twilight gradients cancel. Measured: tree
# frames 0.12-0.36; clean frames <= 0.053 across ngc2146, m33 (frame-filling)
# and m13 (bright core).
#
# 2026-10-25: a raw frame is pedestal + sky x vignetting + target, and the
# plain difference assumed every frame mixes those in the same proportion. A
# moonlit sky three times brighter does not: on V1 -- a field inside M31's
# disk -- every frame of the moonlit 10-22 and 10-23 nights scored 0.17-0.21
# and the gate threw out all 30 ("NOTHING USABLE"). Each frame is now fitted
# as a * median + c * flat + b + plane, the flat being the filter's master
# flat at the same coarse grid (the vignetting). A median alone was tried
# first and is not enough: once the moonlit frames were the majority, V1's
# darkest night (10-08) failed instead. With the flat, every V1 frame on every
# night scores <= 0.062, the 10-05 ngc2146 tree frame still scores 0.121,
# m76/m33/ngc2276 are unchanged, and NGC 7790's moonlit dusk frames drop from
# 19 rejections to 6 borderline ones. Without a flat the fit falls back to the
# median alone.
BG_STRUCTURE_MAX = 0.08
_BG_MIN_FRAMES = 5          # the session reference needs a few frames


def _background_map(path: Path, ny: int = 8, nx: int = 12) -> np.ndarray:
    """Coarse (ny x nx) block-median background of a frame, divided by its median.

    Reads every 16th row/column through a memmap, so it costs a fraction of a
    full load. Scaled by hand: the files carry BZERO/BSCALE (see _load_cube).
    """
    with fits.open(path, memmap=True, do_not_scale_image_data=True) as hdul:
        hdr = hdul[0].header
        d = (np.asarray(hdul[0].data[::16, ::16], dtype=np.float32)
             * float(hdr.get("BSCALE", 1.0)) + float(hdr.get("BZERO", 0.0)))
    h, w = d.shape
    d = d[: h // ny * ny, : w // nx * nx]
    blocks = d.reshape(ny, h // ny, nx, w // nx).transpose(0, 2, 1, 3).reshape(ny, nx, -1)
    b = np.median(blocks, axis=2)
    level = float(np.median(b))
    return b / level if level > 0 else b


def background_structure_scores(maps: list[np.ndarray],
                                vignette: Optional[np.ndarray] = None) -> list[float]:
    """Score each normalised background map against the session median. Pure.

    Each map is fitted as a * median(maps) + c * vignette + b + plane (a:
    transparency, c: sky through the optics, b: pedestal, plane: moon/twilight
    ramp); score = 98th - 2nd percentile of what is left, as a fraction of the
    frame's level. *vignette* is the master flat on the same grid, or None.
    """
    ref = np.median(np.stack(maps), axis=0)
    ny, nx = ref.shape
    y, x = np.mgrid[0:ny, 0:nx]
    cols = [ref.ravel(), np.ones(ref.size), ((x - nx / 2) / nx).ravel(), ((y - ny / 2) / ny).ravel()]
    if vignette is not None and vignette.shape == ref.shape and float(np.median(vignette)) > 0:
        cols.insert(1, (vignette / float(np.median(vignette))).ravel())
    a = np.c_[tuple(cols)]
    out = []
    for m in maps:
        v = m.ravel()
        coef, *_ = np.linalg.lstsq(a, v, rcond=None)
        r = (v - a @ coef) / max(float(np.median(v)), 1e-6)
        out.append(float(np.percentile(r, 98) - np.percentile(r, 2)))
    return out


_VIGNETTE_CACHE: dict = {}


def _vignette_map(paths: list[Path], ny: int = 8, nx: int = 12) -> Optional[np.ndarray]:
    """The master flat of these frames' filter on the gate's coarse grid, or None.

    Sampled exactly as _background_map samples a frame (every 16th pixel, block
    medians), so the two line up cell for cell. Cached per master flat."""
    try:
        filt = str(fits.getheader(paths[0]).get("FILTER", "")).strip()
        cal = calibration_from_config(filt or None, like=paths)
        if cal is None or cal.flat_npy is None:
            return None
        key = str(cal.flat_npy)
        if key not in _VIGNETTE_CACHE:
            d = np.asarray(np.load(cal.flat_npy, mmap_mode="r")[::16, ::16], dtype=np.float32)
            h, w = d.shape
            d = d[: h // ny * ny, : w // nx * nx]
            blocks = d.reshape(ny, h // ny, nx, w // nx).transpose(0, 2, 1, 3).reshape(ny, nx, -1)
            _VIGNETTE_CACHE[key] = np.median(blocks, axis=2)
        return _VIGNETTE_CACHE[key]
    except Exception:  # noqa: BLE001 -- no flat means the median-only fit
        _logger.debug("background gate: no vignette map", exc_info=True)
        return None


def _background_gate(
    paths: list[Path],
    progress_cb: Optional[Callable[[str], None]] = None,
) -> tuple[list[Path], list[Path]]:
    """Drop frames whose background is blotchy against the rest of the session.

    No-op below _BG_MIN_FRAMES frames, and if every frame would go (no
    consensus to compare against, so keep them rather than return nothing).
    """
    if len(paths) < _BG_MIN_FRAMES:
        return list(paths), []
    try:
        scores = background_structure_scores([_background_map(p) for p in paths],
                                             vignette=_vignette_map(paths))
    except Exception:
        _logger.exception("background gate: could not score frames; keeping all")
        return list(paths), []
    kept = [p for p, s in zip(paths, scores) if s <= BG_STRUCTURE_MAX]
    dropped = [p for p, s in zip(paths, scores) if s > BG_STRUCTURE_MAX]
    if not kept:
        return list(paths), []
    if dropped:
        worst = max(scores)
        _logger.info("Background gate: rejected %d/%d frames (structure > %.2f; worst %.2f): %s",
                     len(dropped), len(paths), BG_STRUCTURE_MAX, worst,
                     ", ".join(p.name for p in dropped))
        if progress_cb:
            # Named, not just counted: the owner checks each one by eye.
            by_score = sorted(((s, p) for p, s in zip(paths, scores) if s > BG_STRUCTURE_MAX),
                              key=lambda t: -t[0])
            names = "\n".join(f"  {p.parent.parent.name}/{p.name}  (score {s:.2f})"
                              for s, p in by_score[:25])
            more = f"\n  ...and {len(by_score) - 25} more (see iris.log)" if len(by_score) > 25 else ""
            progress_cb(f"background gate — rejected {len(dropped)}/{len(paths)} frames with "
                        f"blotchy backgrounds (trees, cloud or stray light; limit "
                        f"{BG_STRUCTURE_MAX:.2f}):\n{names}{more}")
    return kept, dropped


# ---------------------------------------------------------------------------
# Core stacking
# ---------------------------------------------------------------------------

def cleanup_stale_spill_dirs(min_age_hours: float = 2.0) -> int:
    """Delete leftover srt_stack_* scratch directories. Returns bytes freed.

    A stack spills one calibrated float32 frame per sub to temp — ~245 MB each,
    tens of GB per run — and cleans up in a finally. A killed worker never
    reaches that finally, so the scratch survives (26.9 GB from one such run).
    Called at server start, where anything older than a couple of hours cannot
    belong to a live stack.
    """
    import shutil
    import tempfile
    import time as _time
    cutoff = _time.time() - min_age_hours * 3600
    freed = 0
    try:
        root = Path(tempfile.gettempdir())
        for d in root.glob("srt_stack_*"):
            try:
                if not d.is_dir() or d.stat().st_mtime > cutoff:
                    continue
                size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
                shutil.rmtree(d, ignore_errors=True)
                if not d.exists():
                    freed += size
            except OSError:
                # Usually delete-pending: a killed worker's rmtree ran while its
                # memmaps were still open, so the (now empty) directory entry
                # lingers and even listdir returns access-denied. Nothing to
                # reclaim there — skip it and leave it to the OS.
                continue
    except Exception:
        _logger.exception("stale spill cleanup failed")
    if freed:
        _logger.info("Reclaimed %.1f GB of stale stack scratch", freed / 1e9)
    return freed


COVERAGE_EDGE_SHARE = 0.98     # every edge line of the box is this well covered


def coverage_box(coverage: np.ndarray, min_cov: int, edge_share: float = COVERAGE_EDGE_SHARE):
    """(y0, y1, x0, x1): a box INSIDE the pixels at least *min_cov* frames
    covered, or None when no pixel is.

    It starts as their bounding box and loses, one line at a time, whichever
    edge row or column is least covered, until every edge is covered over
    *edge_share* of its length. The bounding box alone kept a wedge only one
    month's frames reached: IC 405's December frames sit 3 degrees round from
    its November ones (the camera was reseated in between), so above their
    slanted top edge the O-III stack was 30 frames of 73 at another sky level,
    2.2 ADU bright over 200 rows, a blue band under the x6 palette gain
    (2026-12-20). Dithers alone cost a few pixels; a rectangle is unchanged.
    """
    well = coverage >= min_cov
    if not well.any():
        return None
    rows = np.where(well.any(axis=1))[0]
    cols = np.where(well.any(axis=0))[0]
    y0, y1, x0, x1 = int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1
    bound = (y0, y1, x0, x1)
    while y1 - y0 > 1 and x1 - x0 > 1:
        shares = (float(well[y0, x0:x1].mean()), float(well[y1 - 1, x0:x1].mean()),
                  float(well[y0:y1, x0].mean()), float(well[y0:y1, x1 - 1].mean()))
        worst = int(np.argmin(shares))
        if shares[worst] >= edge_share:
            return y0, y1, x0, x1
        if worst == 0:
            y0 += 1
        elif worst == 1:
            y1 -= 1
        elif worst == 2:
            x0 += 1
        else:
            x1 -= 1
    return bound


def stack(
    light_paths: list[Path],
    method: StackMethod = StackMethod.SIGMA_CLIP,
    bias_paths: Optional[list[Path]] = None,
    dark_paths: Optional[list[Path]] = None,
    flat_paths: Optional[list[Path]] = None,
    sigma: float = 3.0,
    max_fwhm: Optional[float] = None,
    max_fwhm_multiplier: Optional[float] = 1.25,
    min_star_fraction: Optional[float] = 0.5,
    register: bool = True,
    progress_cb: Optional[Callable[[str], None]] = None,
    cancel_cb: Optional[Callable[[], bool]] = None,
    precomputed_fwhm_stars: Optional[dict[Path, tuple[float, int]]] = None,
    shared_reference: Optional[tuple[np.ndarray, tuple[int, int]]] = None,
    keep_frames_dir: Optional[Path] = None,
) -> tuple[np.ndarray, dict]:
    """
    Stack a list of FITS light frames with optional calibration and FWHM weighting.

    keep_frames_dir keeps the calibrated, registered, sky-levelled frames the
    combine read (one float32 .npy each, NaN outside the frame's footprint)
    in that directory instead of a temp dir that is deleted, and describes
    them in info["frames"] (files, source paths, the level taken off each,
    the combine weights, the level restored). The N2N re-split trainer
    (nn/resplit, 2026-10-31) builds its patch stacks from them, so it gets
    the stacker's frames and not a second registration.

    shared_reference is (control_points, shape) from
    _reference_control_points. Pass it to register these frames onto someone
    else's grid instead of picking a reference from this set — which is how a
    multi-filter colour process keeps its channels on the same pixels. Without
    it each filter would align to its own reference and the channels would sit
    apart by however far the mount drifted between them.

    Args:
        light_paths:  Ordered list of light-frame FITS paths.
        method:       Stacking algorithm to use (default SIGMA_CLIP).
        bias_paths:   Bias calibration frames.
        dark_paths:   Dark calibration frames.
        flat_paths:   Flat calibration frames.
        sigma:        Rejection sigma for SIGMA_CLIP (default 3.0).
        max_fwhm:     Reject frames whose FWHM (pixels) exceeds this absolute
                      value. Overrides max_fwhm_multiplier when set.
        max_fwhm_multiplier:
                      Derive max_fwhm as multiplier × median(measured FWHM) when
                      max_fwhm is None (default 1.25). Lets the caller say "reject
                      frames worse than 1.25× the typical sub" without knowing the
                      seeing in advance. Pass None to disable the FWHM cut.
        min_star_fraction:
                      Reject frames with fewer than this × median(star count)
                      detected stars (default 0.5). Pass None to disable.
        precomputed_fwhm_stars:
                      Optional {path: (fwhm_px, star_count)} of already-measured
                      frames (e.g. from a `stats`/`bad` frame_stats.json cache),
                      so the detection pass is skipped for cached frames. Frames
                      absent from the map are measured normally. Defaults to None
                      (measure everything, unchanged behaviour).

    Frame selection goes through the shared _select_by_quality gate, the same
    one the convergence/snr analysis uses, so "good frames" means the same thing
    everywhere. Frames whose FWHM cannot be measured (while peers measured fine)
    are rejected as noise-dominated.

    Returns:
        (stacked_array, info_dict)

        info_dict keys:
            n_frames     – number of frames that entered the stack
            rejected     – list of Path objects rejected by the quality gate
            method       – name of the method used
            fwhm_values  – {str(path): fwhm_px} for every measured frame
    """
    if not light_paths:
        raise ValueError("No light frames provided")

    # One gain per stack: the house rule's for the filter when any light is at
    # it (house_gain, 2026-11-21), else the lights' majority; the calibration
    # to match.
    house = house_gain(read_filter(Path(light_paths[0])))
    gain, light_paths, other_gain = select_gain(list(light_paths), house=house)
    if other_gain:
        rule = "the house rule's" if gain == house else "the majority's"
        _logger.warning("%d light(s) at another gain than %s %s set aside: %s",
                        len(other_gain), rule, gain_label(gain),
                        ", ".join(sorted({gain_label(camera_gain(Path(p))) for p in other_gain})))
        if progress_cb:
            progress_cb(f"{len(other_gain)} frame(s) at another camera gain set aside "
                        f"(stacking at {rule} {gain_label(gain)})")
    if not light_paths:
        raise ValueError("No light frames left at one camera gain")
    bias_paths, dark_paths, flat_paths, gain_note = match_calibration(
        gain, bias_paths, dark_paths, flat_paths, log=progress_cb)

    # Build calibration masters
    # Masters go through the scratch .npy cache keyed on the calibration frames'
    # mtimes. Rebuilding them from the raw frames every run costs ~170 frame
    # reads here (50 bias + 20 dark + 100 flats) — minutes of identical work for
    # files that only change when new calibration frames are shot.
    _logger.info("Building calibration masters…")
    if progress_cb:
        progress_cb("calibration masters…")
    master_bias = master_dark = master_flat = None
    bias_npy = dark_npy = _flat_npy = None
    flat_npy_for: dict = {}        # str(light) -> its night's master flat npy
    flat_sets_used: dict = {}      # light night -> flat session
    flat_sets_rejected: dict = {}  # flat session -> why it was passed over

    def _flat_of(path):
        npy = flat_npy_for.get(str(Path(path)))
        return np.load(npy, mmap_mode="r") if npy else master_flat
    if bias_paths:
        bias_npy = _cached_master(list(bias_paths), "bias")
        master_bias = np.load(bias_npy, mmap_mode="r")
    if dark_paths:
        dark_npy = _cached_master(list(dark_paths), "dark", subtract=master_bias)
        master_dark = np.load(dark_npy, mmap_mode="r")
    if flat_paths:
        _cal = CalibrationSet(
            _master_cache_path(list(bias_paths), "bias") if bias_paths else None,
            _master_cache_path(list(dark_paths), "dark") if dark_paths else None,
            _dark_exptime(dark_paths) if dark_paths else None,
        )
        _flat_npy = build_master_flat_npy(list(flat_paths), _cal, "stack")
        if _flat_npy is not None:
            master_flat = np.load(_flat_npy, mmap_mode="r")
        # Each night's lights against the flat session nearest in date.
        if _flat_npy is not None and flat_match_mode() == "nearest":
            matched, flat_rejected = choose_flat_sets(
                light_paths, flat_pool_for(light_paths, flat_paths, gain))
            for d, why in sorted(flat_rejected.items()):
                flat_sets_rejected[d.isoformat()] = why
                if progress_cb:
                    progress_cb("flat session %s not used: %s" % (d.isoformat(), why))
            built: dict = {}
            for lp, fs in matched.items():
                key = tuple(fs)
                if key not in built:
                    built[key] = build_master_flat_npy(list(fs), _cal, "night")
                if built[key] is not None:
                    flat_npy_for[str(lp)] = str(built[key])
                    night = Path(lp).parent.parent.name
                    flat_sets_used[night] = fs[0].parent.parent.name
            if flat_sets_used:
                _logger.info("Flats matched by night: %s", ", ".join(
                    "%s<-%s" % kv for kv in sorted(flat_sets_used.items())))
                if progress_cb:
                    progress_cb("flats matched by night (%d night(s), %d flat set(s))" % (
                        len(flat_sets_used), len(set(flat_sets_used.values()))))

    # Measure FWHM + star count (one detection pass) whenever a method needs
    # FWHM weights or any quality criterion is active. Both come from the same
    # _measure_fwhm_and_stars call, so star counts are free.
    need_fwhm = (
        method == StackMethod.FWHM_WEIGHTED
        or method == StackMethod.SIGMA_CLIP_FWHM
        or max_fwhm is not None
        or max_fwhm_multiplier is not None
        or min_star_fraction is not None
    )
    fwhm_values: dict[Path, float] = {}
    star_counts: dict[Path, int] = {}
    if need_fwhm:
        hits, misses = _split_cached(light_paths, precomputed_fwhm_stars)
        for p, (fw, sc) in hits.items():
            fwhm_values[p], star_counts[p] = fw, sc
        if hits:
            _logger.info("Reused %d/%d cached FWHM/star measurements",
                         len(hits), len(light_paths))
        if misses:
            _logger.info("Measuring FWHM + star counts for %d frames…", len(misses))
            if progress_cb:
                progress_cb(f"measuring FWHM + star counts for {len(misses)} frames…")
            for p, (fw, sc) in _measure_many(misses, cancel_cb).items():
                fwhm_values[p], star_counts[p] = fw, sc
                _logger.debug("  %s → FWHM %.2f px, %d stars", p.name, fw, sc)

    # Shared quality gate — identical logic to the convergence/snr analysis.
    accepted, rejected, q = _select_by_quality(
        light_paths, fwhm_values, star_counts,
        max_fwhm=max_fwhm,
        max_fwhm_multiplier=max_fwhm_multiplier,
        min_star_fraction=min_star_fraction,
    )

    if not accepted:
        raise ValueError(
            f"All {len(light_paths)} frames were rejected by the quality gate "
            f"({q.get('crit_str', 'n/a')})"
        )
    accepted, bg_rejected = _background_gate(accepted, progress_cb)
    rejected = rejected + bg_rejected
    rejected = rejected + list(other_gain)

    if rejected:
        _logger.info(
            "Quality gate: rejected %d/%d frames (keep %s; median FWHM %.2f px, "
            "median stars %s)",
            len(rejected), len(light_paths), q["crit_str"], q["median_fwhm"],
            f'{q["median_stars"]:.0f}' if q.get("median_stars") is not None else "n/a",
        )
    if need_fwhm and progress_cb:
        if q.get("median_fwhm") is not None:
            progress_cb(
                f'quality gate — median {q["median_fwhm"] * q["arcsec"]:.2f}", '
                f"keeping {len(accepted)}/{len(light_paths)} frames"
                + (f", rejected {len(rejected)}" if rejected else "")
            )
        else:
            progress_cb(
                f"FWHM unmeasurable — keeping {len(accepted)}/{len(light_paths)} frames"
            )

    _logger.info(
        "Loading and calibrating %d frames (rejected %d)…", len(accepted), len(rejected)
    )
    _ckpt(cancel_cb)

    # Load, calibrate, register and spill each frame one at a time. Building the
    # calibrated list first — as this used to — needs every frame in RAM at once:
    # 118 sh2-92 subs at 61 MP float32 is ~29 GB, so full resolution was not
    # actually reachable on this box. Peak is now two frames plus the tile cube.
    import shutil
    import tempfile
    if keep_frames_dir is not None:
        tmp_dir = Path(keep_frames_dir)
        tmp_dir.mkdir(parents=True, exist_ok=True)
    else:
        tmp_dir = Path(tempfile.mkdtemp(prefix="srt_stack_"))
    mmap_paths: list[Path] = []
    survivors: list[Path] = []
    failed = poor_qa = 0

    # Sky levels vary hugely between frames — moon, transparency, altitude. On
    # ngc5907 the G subs ran 149 to 442 ADU across nights. Combining them at
    # their native levels turns that spread into per-pixel NOISE: sigma-clip
    # rejects a different subset of frames at every pixel, and because those
    # frames sit at different levels the surviving mean jumps pixel to pixel.
    # Measured there: 8.04x the photon limit at 39 frames, and worse than a
    # single frame. It gets worse with MORE frames, because more frames means
    # more nights and a wider spread, which is why it hides in small tests.
    #
    # So each frame is levelled to a common sky before combining, and the level
    # is restored afterwards so the output keeps a physical ADU scale.
    frame_levels: list[float] = []

    def _spill(frame: np.ndarray, path: Path, idx: Optional[int] = None) -> Path:
        level = float(np.nanmedian(frame))
        if np.isfinite(level):
            frame = frame - level
            frame_levels.append(level)
        else:
            frame_levels.append(0.0)
        # named by the frame's index in `accepted` when registering, so the
        # reference and the pool's workers (f<i> too) never share a name
        p = tmp_dir / f"f{len(mmap_paths) if idx is None else idx:04d}.npy"
        np.save(p, frame.astype(np.float32, copy=False))
        mmap_paths.append(p)
        survivors.append(path)
        return p

    try:
        do_register = register and _REGISTER_AVAILABLE and (
            len(accepted) >= 2 or shared_reference is not None)
        if not do_register:
            if progress_cb:
                progress_cb(f"loading {len(accepted)} frames (no registration)…")
            for p in accepted:
                _ckpt(cancel_cb)
                _spill(_calibrate(_load_fits_2d(p), master_bias, master_dark,
                                  _flat_of(p)), p)
        else:
            if shared_reference is not None:
                det_target, ref_shape = shared_reference
                ref_idx = -1          # the reference is external; stack every frame
                _logger.info("Registering %d frames to a shared reference…", len(accepted))
            else:
                ref_idx = _reference_index_by_fwhm(
                    [fwhm_values.get(p, 0.0) for p in accepted])
                if ref_idx is None:
                    ref_idx = 0
                _logger.info("Registering %d frames to accepted[%d]…", len(accepted), ref_idx)
                reference = _calibrate(_load_fits_2d(accepted[ref_idx]), master_bias,
                                       master_dark, _flat_of(accepted[ref_idx]))
                ref_shape = reference.shape
                det_target = _reference_control_points(_despike(reference))
                if det_target is None:
                    det_target = _despike(reference)
                _spill(reference, accepted[ref_idx], idx=ref_idx)
                reference = None
            if progress_cb:
                progress_cb(f"registering {len(accepted)} frames (streaming)…")

            pending = [(i, p) for i, p in enumerate(accepted) if i != ref_idx]
            master_npys = (str(bias_npy) if bias_npy else None,
                           str(dark_npy) if dark_npy else None,
                           ({**flat_npy_for, None: str(_flat_npy)} if flat_npy_for
                            else (str(_flat_npy) if _flat_npy else None)))
            got = _register_many(pending, det_target, ref_shape, master_npys, tmp_dir,
                                 cancel_cb, progress_cb, n_total=len(accepted))
            for i, p in pending:
                out, level, reason = got[i]
                if out is None:
                    if reason.startswith("QA:"):
                        poor_qa += 1
                    else:
                        failed += 1
                    _logger.warning("Registration: frame %d — %s", i, reason)
                    continue
                # the worker levelled and spilled; record it as _spill would
                frame_levels.append(level)
                mmap_paths.append(Path(out))
                survivors.append(p)

            _logger.info("Registration: %d/%d aligned, %d failed, %d dropped QA",
                         len(mmap_paths), len(accepted), failed, poor_qa)
            if progress_cb:
                progress_cb(f"registration done — {len(mmap_paths)} frames aligned"
                            + (f", {failed + poor_qa} dropped" if failed + poor_qa else "")
                            + ", combining…")

        accepted = survivors
        n_frames = len(mmap_paths)
        if n_frames == 0:
            raise ValueError("All frames were dropped during registration")

        weights = None
        if method in (StackMethod.FWHM_WEIGHTED, StackMethod.SIGMA_CLIP_FWHM):
            weights = _fwhm_weights(fwhm_values, accepted)
            _logger.info("FWHM weights: min=%.4f max=%.4f", weights.min(), weights.max())

        mmaps = [np.load(p, mmap_mode="r") for p in mmap_paths]
        H, W = mmaps[0].shape

        result = np.empty((H, W), dtype=np.float32)
        coverage = np.zeros((H, W), dtype=np.int32)

        TILE = 512  # 512×512×N×4B ≈ 1 MiB per slice → ~60 MiB per tile cube at N=60
        n_ty = (H + TILE - 1) // TILE
        n_tx = (W + TILE - 1) // TILE
        n_tiles_total = n_ty * n_tx
        _logger.info(
            "Tiled combine: %d frames, %d×%d tiles of %d px, method %s",
            n_frames, n_ty, n_tx, TILE, method.name,
        )

        _combine_tiles(mmaps, method, weights, sigma, TILE, result, coverage,
                       cancel_cb, progress_cb)
    finally:
        # Drop memmaps before deleting the backing files (matters on Windows).
        mmaps = None
        if keep_frames_dir is None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # Put the sky back: the frames were levelled before combining (see _spill),
    # so add the weighted mean of what was removed. Without this the stack would
    # sit near zero and every downstream sky/ADU measurement would be wrong.
    restored = 0.0
    if frame_levels:
        lv = np.asarray(frame_levels, dtype=np.float64)
        restored = float(np.average(lv, weights=weights) if weights is not None
                         else lv.mean())
        result = result + restored
        _logger.info("Frame levelling: sky spread %.1f..%.1f ADU, restored %.1f",
                     lv.min(), lv.max(), restored)

    # Coverage-based crop: keep the bounding box where at least 80% of frames
    # contributed a real (non-NaN) pixel.
    #
    # Skipped entirely when the caller supplied a shared reference. That box
    # depends on this filter's own dither pattern and frame count, so cropping
    # per filter leaves each channel starting at a different place on the sky —
    # which is exactly what a shared reference exists to prevent. On abell2151
    # it split every galaxy into separate red, green and blue blobs. The caller
    # aligning several stacks is responsible for its own common crop.
    # The box is measured either way and reported in info["coverage_box"]
    # (reference-grid pixels), so a caller that stacks several filters onto
    # one reference can crop them all to the intersection (the morning
    # render does, since 2026-10-28): outside a stack's footprint the pixels
    # are the sky-median fill below, flat and at the GLOBAL sky level, which
    # at a vignetted edge sits above the real sky next to it, and a palette
    # gain painted that strip red along the top of every IC 410 render.
    box = coverage_box(coverage, max(1, int(round(0.8 * n_frames))))
    if shared_reference is not None:
        _logger.info("Shared reference: skipping per-filter coverage crop")
        min_cov = 0
    else:
        min_cov = max(1, int(round(0.8 * n_frames)))
    if min_cov and box is not None:
        y0, y1, x0, x1 = box
        result = result[y0:y1, x0:x1]
        _logger.info(
            # ASCII arrow: the console handler on this box is cp1252 and raises
            # UnicodeEncodeError on U+2192, which prints a logging traceback.
            "Cropped stack to high-coverage region: %dx%d -> %dx%d (>=%d/%d frames)",
            W, H, x1 - x0, y1 - y0, min_cov, n_frames,
        )

    # Any residual NaN in the cropped image is replaced with the global
    # sky median so DAOStarFinder and writers don't choke.
    nan_residual = np.isnan(result)
    if nan_residual.any():
        finite = result[~nan_residual]
        sky = float(np.median(finite)) if finite.size > 0 else 0.0
        result[nan_residual] = sky

    info = {
        "n_frames": len(accepted),
        "rejected": rejected,
        "coverage_box": list(box) if box is not None else None,
        "cropped": bool(min_cov and box is not None),
        "method": method.name,
        "fwhm_values": {str(p): v for p, v in fwhm_values.items()},
        "gain": {"gain": gain[0], "offset": gain[1],
                 "rejected_other_gain": [str(p) for p in other_gain],
                 "calibration_dropped": gain_note},
        "flat_sets": dict(flat_sets_used),
        "flat_sets_rejected": dict(flat_sets_rejected),
    }
    if keep_frames_dir is not None:
        info["frames"] = {
            "files": [str(p) for p in mmap_paths],
            "paths": [str(p) for p in accepted],
            "levels": [float(v) for v in frame_levels],
            "weights": ([float(v) for v in weights] if weights is not None
                        else [1.0 / max(n_frames, 1)] * n_frames),
            "restored": restored,
            "shape": [int(H), int(W)],
        }
    return result.astype(np.float32), info


# ---------------------------------------------------------------------------
# Camera gain: the calibration must match the lights
# ---------------------------------------------------------------------------
#
# The QHY600M writes GAIN and OFFSET into every frame. A master bias or dark
# taken at another gain sits at another floor and another scale, and until
# 2026-10-24 nothing compared them: bias and darks came from fixed directories
# and darks were matched on exposure time alone, so the first night shot at a
# new gain would have been calibrated with the old gain's masters and nothing
# would have said so. Narrowband is moving to gain 26 (the sensor's
# high-conversion-gain mode; read noise 3.7 -> 1.7 e-, each Ha sub worth 2.4
# gain-0 subs) while broadband may stay at 0, so two gains will live side by
# side on disk.
#
# Rules: the lights' majority (GAIN, OFFSET) is the stack's gain; lights at any
# other gain are rejected (they sit at another ADU scale, which the sky
# levelling cannot fix) and listed with the quality-gate rejects; bias, darks
# and flats at another gain are dropped, loudly, and a category that empties
# is stacked without. A frame with no GAIN header (the 2024 archive) matches
# anything: unknown is not a mismatch.

_GAIN_CACHE: dict[tuple[str, int], tuple[Optional[int], Optional[int]]] = {}


def camera_gain(path: Path) -> tuple[Optional[int], Optional[int]]:
    """(GAIN, OFFSET) from the FITS header; None for a header that is silent."""
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        key = (str(path), 0)
    if key in _GAIN_CACHE:
        return _GAIN_CACHE[key]
    gain = offset = None
    try:
        h = fits.getheader(path)
        if h.get("GAIN") is not None:
            gain = int(round(float(h["GAIN"])))
        if h.get("OFFSET") is not None:
            offset = int(round(float(h["OFFSET"])))
    except Exception:
        pass
    _GAIN_CACHE[key] = (gain, offset)
    return gain, offset


def gain_label(gain: tuple[Optional[int], Optional[int]]) -> str:
    g, o = gain
    return "gain ?" if g is None else f"gain {g}" + ("" if o is None else f"/offset {o}")


def _gain_compatible(a: tuple, b: tuple) -> bool:
    """Equal where both sides know; a missing value on either side matches."""
    return all(x is None or y is None or x == y for x, y in zip(a, b))


def house_gain(filter_name: Optional[str]) -> Optional[tuple]:
    """The (gain, offset) cfg["nina"]["gain"] names for *filter_name*, or None.

    The house rule (2026-11-21, the owner's call): a filter the gain table
    names is shot at that gain from now on, so its stack is built from the
    frames at that gain alone, however many were shot at the old one. On
    IC 405's first gain-26 night the majority rule stacked the 47 gain-0 Ha
    frames and rejected all 33 new ones; a target with nights ahead of it
    takes care of itself. An offset of -1 (the profile's) matches any.
    """
    if not filter_name:
        return None
    try:
        from configs import config
        raw = config.data().get("nina", {}).get("gain", {}) or {}
    except Exception:  # noqa: BLE001
        return None
    want = str(filter_name).strip().lower()
    for name, val in raw.items():
        if str(name).strip().lower() != want:
            continue
        try:
            if isinstance(val, (list, tuple)):
                gain, offset = int(val[0]), (int(val[1]) if len(val) > 1 else -1)
            else:
                gain, offset = int(val), -1
        except (TypeError, ValueError, IndexError):
            return None
        return (gain, None if offset < 0 else offset)
    return None


def select_gain(light_paths: list[Path], house: Optional[tuple] = None
                ) -> tuple[tuple[Optional[int], Optional[int]], list[Path], list[Path]]:
    """(the stack's gain, lights at it, lights at any other gain).

    *house* (house_gain(filter)) wins when any light is at it; otherwise the
    lights' majority, as before the house rule.
    """
    groups: dict[tuple, list[Path]] = {}
    for p in light_paths:
        groups.setdefault(camera_gain(Path(p)), []).append(p)
    if not groups:
        return (None, None), [], []
    # A light that KNOWS it is at the house gain brings the rule in; a silent
    # header (the 2024 archive) rides with whichever gain is chosen.
    if house is not None and any(g[0] is not None and _gain_compatible(g, house) for g in groups):
        gain = house
    else:
        gain = max(groups.items(), key=lambda kv: (len(kv[1]), kv[0] != (None, None)))[0]
    kept = [p for p in light_paths if _gain_compatible(camera_gain(Path(p)), gain)]
    other = [p for p in light_paths if p not in set(kept)]
    return gain, kept, other


def match_gain(paths: Optional[list[Path]], gain: tuple) -> tuple[list[Path], list[Path]]:
    """(matching, other) calibration frames for *gain*."""
    paths = list(paths or [])
    ok = [p for p in paths if _gain_compatible(camera_gain(Path(p)), gain)]
    return ok, [p for p in paths if p not in set(ok)]


def match_calibration(gain: tuple, bias_paths, dark_paths, flat_paths,
                      log: Optional[Callable[[str], None]] = None) -> tuple[list[Path], list[Path], list[Path], dict]:
    """Keep only the calibration frames at *gain*. Returns (bias, dark, flat, note).

    *note* records, per category, how many frames were dropped and at what
    gains; a category that empties is reported so the stack's record says
    the frames went uncalibrated for that term and why.
    """
    note: dict = {}
    out = []
    for name, paths in (("bias", bias_paths), ("dark", dark_paths), ("flat", flat_paths)):
        ok, other = match_gain(paths, gain)
        if other:
            gains = sorted({gain_label(camera_gain(Path(p))) for p in other})
            note[name] = {"kept": len(ok), "dropped": len(other), "dropped_gains": gains}
            msg = (f"{name}: {len(other)} frame(s) at {', '.join(gains)} dropped, lights are at "
                   f"{gain_label(gain)}" + ("" if ok else f" -- NO {name} at this gain, stacking without one"))
            (_logger.warning if not ok else _logger.info)(msg)
            if log:
                log(msg)
        out.append(ok)
    return out[0], out[1], out[2], note


# ---------------------------------------------------------------------------
# Filter helpers
# ---------------------------------------------------------------------------

_UNKNOWN_FILTER = "UNKNOWN"


def _collect_fits(directory: Optional[Path]) -> list[Path]:
    if directory is None:
        return []
    return sorted(directory.rglob("*.fits")) + sorted(directory.rglob("*.fit"))


def read_filter(path: Path) -> str:
    """Return the FILTER header value from a FITS file, or 'UNKNOWN' if absent."""
    try:
        with fits.open(path) as hdul:
            return str(hdul[0].header.get("FILTER", _UNKNOWN_FILTER)).strip()
    except Exception:
        return _UNKNOWN_FILTER


def group_by_filter(paths: list[Path]) -> dict[str, list[Path]]:
    """
    Partition *paths* by their FITS FILTER header value.

    Returns a dict mapping filter name → list of paths, preserving the
    original order within each group.
    """
    groups: dict[str, list[Path]] = {}
    for p in paths:
        f = read_filter(p)
        groups.setdefault(f, []).append(p)
    return groups


def _filter_output_path(output_path: Path, filter_name: str) -> Path:
    """Insert the filter name before the file suffix: stack.fits → stack_Ha.fits."""
    safe = filter_name.replace(" ", "_")
    return output_path.with_name(f"{output_path.stem}_{safe}{output_path.suffix}")


def flat_dirs_from_root(root: Optional[Path]) -> tuple[Optional[Path], Optional[dict[str, Path]]]:
    """Map a single flats root directory onto (flat_dir, flat_dirs).

    Layout convention: ``root/<FILTER>/*.fits`` where each subdirectory is
    named exactly like the FITS ``FILTER`` header value (e.g. ``Ha``, ``OIII``,
    ``R``). With subdirectories present, a filter without its own subdirectory
    gets NO flats (the fallback dir is collected recursively, so offering the
    root would blend every filter's flats into one master). A root with no
    subdirectories is treated as one shared flat directory for all filters.
    This backs the ``calibration.flat_root`` config key.
    """
    if root is None or not root.is_dir():
        return None, None
    subdirs = {d.name: d for d in root.iterdir() if d.is_dir()}
    if subdirs:
        return None, subdirs
    return root, None


FLAT_MATCH_MIN_FRAMES = 5
# A flat session is trusted only when it looks like a flat (2026-12-18): a
# night's lights are divided by ONE session now, where three used to dilute a
# bad one. Raw ADU on a 16-bit scale; the trained and auto-exposure flats sit
# at 20-35 k.
FLAT_SET_MIN_ADU = 3000.0
FLAT_SET_MAX_ADU = 58000.0
FLAT_SET_SAT_ADU = 65000.0
FLAT_SET_SAT_FRAC = 0.01
# Its illumination on the gate's coarse grid against its two neighbours in
# date (real sessions agree to 0.1 %): odd when it differs from BOTH by more
# than this while they agree.
FLAT_SET_AGREE = 0.02


def _night_of(path, kind: str):
    """The date of a frame's session folder (<night>/<KIND>/file), or None. Pure."""
    p = Path(path)
    if p.parent.name.upper() != kind:
        return None
    try:
        return _dt.datetime.strptime(p.parent.parent.name, "%Y-%m-%d").date()
    except ValueError:
        return None


def flat_sessions(flat_paths, min_frames: int = FLAT_MATCH_MIN_FRAMES) -> dict:
    """{date: [flats]} for every dated session with at least *min_frames*. Pure."""
    sessions: dict = {}
    for f in flat_paths or []:
        d = _night_of(f, "FLAT")
        if d is not None:
            sessions.setdefault(d, []).append(Path(f))
    return {d: sorted(fs) for d, fs in sessions.items() if len(fs) >= min_frames}


def nearest_flat_sets(light_paths, flat_paths, min_frames: int = FLAT_MATCH_MIN_FRAMES,
                      skip=()) -> dict:
    """{light path: [the flats of the session nearest its night]}. Pure.

    2026-12-18: NGC 2403's first G stack carried a ring 1100 px across. A dust
    donut on the G filter sits in a different place in every flat session
    (12-17 over 12-11: +-1.7 %), and one master from the newest three sets
    corrects for none of them; divided by the night's own 20 flats the ring is
    gone. So each night of lights is divided by the flat session nearest in
    date (its own when there is one; a tie goes to the later, which was shot
    hours after the lights and not days before). A session with fewer than
    *min_frames*, or whose date is in *skip* (a set that failed its check), is
    not a candidate. A light or flat outside the <YYYY-MM-DD>/LIGHT|FLAT
    layout is not matched: the light is absent from the answer and the
    caller's one master serves it.
    """
    sessions = {d: fs for d, fs in flat_sessions(flat_paths, min_frames).items()
                if d not in set(skip)}
    out: dict = {}
    if not sessions:
        return out
    for lp in light_paths or []:
        night = _night_of(lp, "LIGHT")
        if night is None:
            continue
        best = min(sessions, key=lambda d: (abs((d - night).days), -d.toordinal()))
        out[Path(lp)] = sessions[best]
    return out


def flat_set_level_fault(sig: Optional[dict]) -> str:
    """Why a flat session's own numbers rule it out, or "". Pure."""
    if not sig:
        return "could not be read"
    med, sat = float(sig.get("median", 0.0)), float(sig.get("sat_frac", 0.0))
    if sat > FLAT_SET_SAT_FRAC:
        return "saturated (%.0f %% of pixels at full scale)" % (100 * sat)
    if med > FLAT_SET_MAX_ADU:
        return "overexposed (median %.0f ADU)" % med
    if med < FLAT_SET_MIN_ADU:
        return "underexposed (median %.0f ADU)" % med
    return ""


def _grid_gap(a, b) -> float:
    a, b = np.asarray(a, np.float64), np.asarray(b, np.float64)
    if a.shape != b.shape or not a.size:
        return 0.0
    with np.errstate(divide="ignore", invalid="ignore"):
        r = (a / np.median(a)) / (b / np.median(b)) - 1.0
    r = r[np.isfinite(r)]
    return float(np.max(np.abs(r))) if r.size else 0.0


def flat_set_verdict(sig: Optional[dict], neighbours: list) -> str:
    """Why a flat session is not to be used, or "". Pure.

    Its own level first (flat_set_level_fault); then, with two sound
    neighbours, its coarse illumination against theirs: differing from both by
    more than FLAT_SET_AGREE while they agree with each other is a set shot
    with something wrong (the panel off, a stuck wheel), and a dust mote that
    moved is two orders of magnitude under that on this grid.
    """
    why = flat_set_level_fault(sig)
    if why:
        return why
    sound = [n for n in neighbours if n and not flat_set_level_fault(n)][:2]
    if len(sound) < 2:
        return ""
    g = sig.get("grid")
    gaps = [_grid_gap(g, n.get("grid")) for n in sound]
    if min(gaps) > FLAT_SET_AGREE and _grid_gap(sound[0].get("grid"), sound[1].get("grid")) <= FLAT_SET_AGREE:
        return "illumination differs from the sessions either side by %.0f %%" % (100 * min(gaps))
    return ""


_FLAT_SIG_MEMO: dict = {}


def flat_set_signature(paths, sample: int = 3) -> Optional[dict]:
    """{median, sat_frac, grid} of a flat session from *sample* of its frames
    (every 16th pixel; grid = 8 x 12 block medians), cached beside the masters
    as json. None when no frame can be read."""
    import json
    paths = sorted(Path(p) for p in paths)
    if not paths:
        return None
    try:
        out = _master_cache_path(paths, "flatsig").with_suffix(".json")
    except OSError:
        return None
    if str(out) in _FLAT_SIG_MEMO:
        return _FLAT_SIG_MEMO[str(out)]
    try:
        sig = json.loads(out.read_text())
        _FLAT_SIG_MEMO[str(out)] = sig
        return sig
    except (OSError, ValueError):
        pass
    picks = [paths[i] for i in sorted({0, len(paths) // 2, len(paths) - 1})][:sample]
    subs = []
    for p in picks:
        try:
            subs.append(_load_fits_2d(p)[::16, ::16])
        except Exception:
            continue
    if not subs:
        return None
    m = np.mean(subs, axis=0)
    ny, nx = 8, 12
    h, w = (m.shape[0] // ny) * ny, (m.shape[1] // nx) * nx
    grid = np.median(m[:h, :w].reshape(ny, h // ny, nx, w // nx), axis=(1, 3))
    sig = {"median": float(np.median(m)),
           "sat_frac": float(np.mean(np.stack(subs) >= FLAT_SET_SAT_ADU)),
           "grid": [[round(float(v), 2) for v in row] for row in grid]}
    try:
        out.write_text(json.dumps(sig))
    except OSError:
        pass
    _FLAT_SIG_MEMO[str(out)] = sig
    return sig


def choose_flat_sets(light_paths, flat_paths, min_frames: int = FLAT_MATCH_MIN_FRAMES,
                     signature=flat_set_signature) -> tuple:
    """(nearest_flat_sets' answer among the sessions that pass their check,
    {date: why} for the ones that did not). Only sessions a light would use
    are ever read, with the two nearest others in date as their neighbours."""
    sessions = flat_sessions(flat_paths, min_frames)
    rejected: dict = {}
    checked: set = set()
    while True:
        matched = nearest_flat_sets(light_paths, flat_paths, min_frames, skip=rejected)
        chosen = {_night_of(fs[0], "FLAT") for fs in matched.values()}
        new = [d for d in sorted(chosen) if d not in checked]
        if not new:
            return matched, rejected
        for d in new:
            checked.add(d)
            others = sorted((o for o in sessions if o != d and o not in rejected),
                            key=lambda o: abs((o - d).days))[:2]
            why = flat_set_verdict(signature(sessions[d]), [signature(sessions[o]) for o in others])
            if why:
                rejected[d] = why
                _logger.warning("Flat session %s not used: %s", d.isoformat(), why)


def flat_match_mode() -> str:
    """calibration.flat_match: "nearest" (default) or "newest" (one master)."""
    try:
        from configs import config
        return str((config.data().get("calibration") or {}).get("flat_match", "nearest")).lower()
    except Exception:
        return "nearest"


def flat_pool_for(light_paths, flat_paths, gain, filter_name: Optional[str] = None) -> list:
    """Every flat on disk a light of this stack may be matched to: the given
    flats plus every session of the same filter under calibration.flat_root at
    the stack's gain. Callers pass the newest sets only (newest_flat_sets), and
    an October night's own flats are not among them on the Spark."""
    pool = [Path(f) for f in flat_paths or []]
    try:
        from configs import config
        root = (config.data().get("calibration") or {}).get("flat_root")
        filt = filter_name or (str(fits.getheader(Path(light_paths[0])).get("FILTER", "")).strip()
                               if light_paths else "")
        if root and filt:
            more = flats_by_filter(Path(root)).get(filt, [])
            if gain is not None:
                _b, _d, more, _n = match_calibration(gain, [], [], more)
            pool = _dedupe(pool + list(more or []))
    except Exception:
        _logger.exception("flat pool: could not read the flat root; using the given flats")
    return pool


_FLAT_FOR_LIGHT_MEMO: dict = {}


def flat_npy_for_light(path, cal: Optional[CalibrationSet]):
    """The master flat for one light under *cal*: its night's nearest sound
    flat session out of cal.flat_pool, built (and cached) on first use, or
    cal.flat_npy when there is no pool, no dated folder, or the build fails."""
    if cal is None:
        return None
    if not cal.flat_pool or path is None:
        return cal.flat_npy
    night = _night_of(path, "LIGHT")
    if night is None:
        return cal.flat_npy
    key = (night, hash(cal.flat_pool), str(cal.bias_npy), str(cal.dark_npy))
    if key not in _FLAT_FOR_LIGHT_MEMO:
        npy = None
        try:
            matched, _rej = choose_flat_sets([path], [Path(p) for p in cal.flat_pool])
            fs = matched.get(Path(path))
            if fs:
                npy = build_master_flat_npy(list(fs), cal, "night")
        except Exception:
            _logger.exception("flat for %s: falling back to the one master", night)
        _FLAT_FOR_LIGHT_MEMO[key] = npy
    return _FLAT_FOR_LIGHT_MEMO[key] or cal.flat_npy


def newest_flat_sets(paths: list[Path], n: int) -> list[Path]:
    """The flats of the newest *n* sessions among *paths*, for building a master. Pure.

    A session is one <date>/FLAT directory; newest by the session folder's
    name (YYYY-MM-DD), which survives a copy where file times may not. On
    iris-pc `purge` keeps the newest sets on disk anyway, but the Spark's sync
    never deletes (sync_nina_targets_to_spark.bsh), so its masters averaged
    every flat set ever taken -- fine while the optics hold still (masters
    weeks apart agree to 0.2-0.3%), wrong for weeks after they are disturbed.
    Same n as the purge keeps (calibration.flat_sets). Never applied to
    flats_by_filter itself: `purge` reads that to find the OLD sets.
    """
    if n < 1:
        return list(paths)
    sessions: dict[Path, list[Path]] = {}
    for p in paths:
        sessions.setdefault(Path(p).parent, []).append(p)
    newest = sorted(sessions, key=lambda d: (d.parent.name, str(d)), reverse=True)[:n]
    return sorted(p for d in newest for p in sessions[d])


_FLATS_BY_FILTER_CACHE: dict[str, dict[str, list[Path]]] = {}
_FLATS_SIGNATURE: dict[str, tuple] = {}


def _flat_dirs_signature(root: Path) -> tuple:
    """(path, mtime) of every FLAT directory under *root*, sorted.

    A directory's mtime changes when a file is added to or removed from it, so
    this moves with every new session of flats and every purge, at the cost of
    a directory walk rather than ~1000 header reads.
    """
    out = []
    for dirpath, dirnames, _files in os.walk(root):
        if Path(dirpath).name.upper() == "FLAT":
            try:
                out.append((dirpath, os.stat(dirpath).st_mtime_ns))
            except OSError:
                pass
            dirnames[:] = []
    return tuple(sorted(out))


def flats_by_filter(root: Optional[Path]) -> dict[str, list[Path]]:
    """Collect every flat under *root* and group by its FITS FILTER header.

    Cached per root: this opens a header for every flat on disk (~1000 of them
    here), and it is called once per filter by calibration_from_config. The
    cache is rebuilt when the FLAT directories change or a cached file is gone.
    It used to live for the whole process, and the chat server runs for days:
    on 2026-10-23 `purge go` deleted old flats while the morning analysis
    rebuilt this cache mid-purge, so every master flat built in the chat
    server after that named a deleted file, failed, and fell back to RAW
    frames (end-of-night convergence, night contribution). New flats from
    each morning were invisible to it for the same reason. Child processes
    (`process`, `stack`) and the Spark start fresh and were not affected.

    flat_dirs_from_root assumes root/<FILTER>/*.fits, but N.I.N.A writes one FLAT
    directory per session with all filters mixed together
    (cdk17/2026-07-25/FLAT/...). Reading the header instead works for both
    layouts and picks up flats spread across many nights, which is what this
    observatory actually has.
    """
    out: dict[str, list[Path]] = {}
    if root is None or not root.is_dir():
        return out
    key = str(root)
    sig = _flat_dirs_signature(root)
    cached = _FLATS_BY_FILTER_CACHE.get(key)
    if (cached is not None and _FLATS_SIGNATURE.get(key) == sig
            and all(f.exists() for fs in cached.values() for f in fs)):
        return cached
    for f in sorted(root.rglob("*.fit*")):
        if f.parent.name.upper() != "FLAT":
            continue
        try:
            filt = str(fits.getheader(f).get("FILTER", "")).strip()
        except Exception:
            continue
        if filt:
            out.setdefault(filt, []).append(f)
    _FLATS_BY_FILTER_CACHE[key] = out
    _FLATS_SIGNATURE[key] = sig
    return out


def _resolve_flat_paths(
    filter_name: str,
    flat_dir: Optional[Path],
    flat_dirs: Optional[dict[str, Path]],
    by_header: Optional[dict[str, list[Path]]] = None,
) -> list[Path]:
    """Return flat paths for *filter_name*, preferring flat_dirs over flat_dir.

    *by_header* (from flats_by_filter) wins when it has this filter — it is the
    only one of the three that copes with per-session FLAT directories.
    """
    if by_header and by_header.get(filter_name):
        return by_header[filter_name]
    if flat_dirs and filter_name in flat_dirs:
        return _collect_fits(flat_dirs[filter_name])
    return _collect_fits(flat_dir)


def _write_stack(
    result: np.ndarray,
    header,
    output_path: Path,
    info: dict,
    max_fwhm: Optional[float],
) -> None:
    header["STACKMTH"] = (info["method"], "Stacking method")
    header["NFRAMES"] = (info["n_frames"], "Number of frames stacked")
    header.add_history(f"Stacked {info['n_frames']} frames with method {info['method']}")
    if info["rejected"]:
        header.add_history(f"Rejected {len(info['rejected'])} frame(s) by quality gate (FWHM/star count)")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fits.writeto(str(output_path), result, header, overwrite=True)


def sky_parity(data: np.ndarray) -> np.ndarray:
    """Return *data* in the row order every picture product is written in.

    Pictures are written with true sky parity: rotate one to north-up and
    east is on the left, as on a chart or on Astrobin. On this rig that is the
    array AS STORED, row 0 at the top. The QHY600M on the CDK delivers frames
    whose FITS-convention view (row 0 at the bottom, origin="lower") is a
    MIRROR of the sky: the plate-solved CD matrix of a 2026-09-11 ngc7380
    light has a positive determinant, and a north-up/east-left image has a
    negative one. Until 2026-09-12 every JPEG was flipped to that convention,
    so every picture was mirrored and the Wizard looked wrong-handed next to
    anyone else's.

    Parity is a property of the optical train (mirror count, camera driver),
    not of the night or the rotator angle, so this is a fixed rule rather
    than something read from a WCS. If the train changes (a diagonal, a
    different camera), this is the only line to change. The FITS products are
    untouched: they keep the stored orientation for astrometry.
    """
    return np.asarray(data)


def save_plain_jpg(data: np.ndarray, output_path: Path) -> Path:
    """Save a ZScale-stretched JPEG with no title, axes, border or resampling.

    One output pixel per data pixel — unlike _save_jpg, which draws through a
    fixed-size matplotlib figure and so downsamples a 61 MP stack to whatever
    fits in 10 inches at 150 dpi. Written with PIL rather than matplotlib
    precisely so nothing can add furniture to the image.

    Oriented by sky_parity(), like every other picture product.
    """
    from astropy.visualization import ZScaleInterval
    from PIL import Image

    vmin, vmax = ZScaleInterval().get_limits(data)
    span = float(vmax - vmin) or 1.0
    scaled = np.clip((np.asarray(data, dtype=np.float32) - vmin) / span, 0.0, 1.0)
    img = sky_parity((scaled * 255.0).astype(np.uint8))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(img).save(output_path, quality=92, optimize=True)
    return output_path


def _save_jpg(data: np.ndarray, output_path: Path, title: str = "") -> Path:
    """Save a ZScale-stretched JPEG preview alongside the stacked FITS."""
    from astropy.visualization import ZScaleInterval
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    jpg_path = output_path.with_suffix(".jpg")
    vmin, vmax = ZScaleInterval().get_limits(data)
    fig = Figure(figsize=(10, 10))
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)
    # origin="upper" draws the array as stored, which is sky parity here (see
    # sky_parity()); origin="lower" would mirror it like every JPEG before
    # 2026-09-12.
    ax.imshow(sky_parity(data), origin="upper", cmap="gray", vmin=vmin, vmax=vmax,
              interpolation="nearest")
    ax.axis("off")
    if title:
        ax.set_title(title, fontsize=10)
    fig.tight_layout(pad=0.5)
    fig.savefig(jpg_path, format="jpeg", dpi=150, bbox_inches="tight")
    return jpg_path


# ---------------------------------------------------------------------------
# Convergence curve
# ---------------------------------------------------------------------------

def _fib_counts(max_n: int) -> list[int]:
    """Fibonacci-spaced frame counts from 1 up to max_n, always including max_n."""
    a, b = 1, 2
    counts = [1]
    while b < max_n:
        counts.append(b)
        a, b = b, a + b
    counts.append(max_n)
    return counts


def _downsample_mean(frame: np.ndarray, scale: int) -> np.ndarray:
    """Block-average ``frame`` by an integer ``scale`` (NaN-aware).

    Replaces stride decimation (``frame[::scale, ::scale]``). Nearest-neighbour
    striding aliases the sensor's fixed-pattern texture (hot pixels, amp glow,
    column structure) into visible moiré in the downscaled golden/convergence
    preview; block-averaging anti-aliases and beats the noise down instead. Edge
    pixels that don't fill a whole block are cropped; all-NaN blocks (the
    registration footprint border) stay NaN.
    """
    if scale <= 1:
        return frame
    h, w = frame.shape
    h2, w2 = h - h % scale, w - w % scale
    sub = np.ascontiguousarray(frame[:h2, :w2], dtype=np.float32)
    blocks = sub.reshape(h2 // scale, scale, w2 // scale, scale)
    finite = np.isfinite(blocks)
    summed = np.where(finite, blocks, 0.0).sum(axis=(1, 3))
    count = finite.sum(axis=(1, 3))
    return np.divide(
        summed, count,
        out=np.full(summed.shape, np.nan, dtype=np.float32),
        where=count > 0,
    )


def _prepare_for_convergence(
    paths: list[Path],
    max_fwhm_multiplier: float = 1.25,
    min_star_fraction: float = 0.5,
    register: bool = True,
    downscale_to: Optional[int] = 512,
    progress_cb: Optional[Callable[[str], None]] = None,
    cancel_cb: Optional[Callable[[], bool]] = None,
    precomputed_fwhm_stars: Optional[dict[Path, tuple[float, int]]] = None,
    calibration: Optional[CalibrationSet] = None,
    shared_reference: Optional[tuple[np.ndarray, tuple[int, int]]] = None,
    crop: Optional[tuple[int, int, int, int]] = None,
    level_sky: bool = False,
) -> tuple[list[np.ndarray], list[Path], dict[Path, float]]:
    """
    Load, FWHM-filter, register, and downscale a set of FITS paths for convergence
    analysis.

    *level_sky* puts every registered frame at one common sky (its own median
    taken off, the mean of all the medians put back: level_to_common_sky),
    the rule stack() applies in _spill. convergence_curve passes True
    (2026-10-31): without it a multi-night target's subsets sat at whichever
    nights' skies they drew, the clip rejected a different night at every
    pixel, and IC 410 Ha (calibrated skies 6, 30 and 16 ADU on its three
    nights, moon) measured a flat 100 % residual that never converged; levelled,
    the same 31 frames gave 0.8 % and a clean 1/sqrt(N) decay. Off by default
    because the per-frame photometry callers (transit, night_contribution)
    read absolute levels.

    *shared_reference* is (control points, full-res shape) from another frame,
    as stack() takes it. With it every frame — the group's own sharpest one
    included — is registered onto that grid, so several filters prepared this
    way land on identical pixels and can be composed; without it each group
    picks its own reference, which is all a single-filter curve needs. Output
    order follows the input order, so a chronological input gives a
    chronological cube.

    *crop* = (y0, y1, x0, x1) in reference pixels makes every returned frame a
    pair (downscaled frame, native-resolution crop) — see _register_one.
    Registration only; the no-registration path ignores it.

    With *calibration*, every frame has its master bias and exposure-scaled
    master dark subtracted before registration, so what comes out is sky signal
    rather than sky-on-a-pedestal. That matters more than it sounds: on this
    camera the bias sits at 151 ADU and an Ha sub's sky is ~1.5 ADU, so
    uncalibrated frames are 99% pedestal.

    Uses *streaming* registration so the full-resolution cube never lives in RAM:
    the reference and one source frame are held at full resolution at a time;
    each aligned frame is immediately downscaled to ~downscale_to px before the
    next frame is loaded.  Peak memory is roughly two full-res frames plus the
    entire downscaled cube (a few hundred MB for a full-frame sensor).

    Pass downscale_to=None to keep frames at full resolution (e.g. for per-star
    aperture photometry).

    Returns (frames, accepted_paths, fwhm_values).
    fwhm_values maps every measured path; pass it with accepted_paths to
    _fwhm_weights() to get per-frame weights in registration-output order.
    """
    if not paths:
        raise ValueError("No paths provided")

    hits, misses = _split_cached(paths, precomputed_fwhm_stars)
    fwhm_values: dict[Path, float] = {}
    star_counts: dict[Path, int] = {}
    for p, (fw, sc) in hits.items():
        fwhm_values[p], star_counts[p] = fw, sc
    if hits:
        _logger.info("Reused %d/%d cached FWHM/star measurements", len(hits), len(paths))
    if misses:
        if progress_cb:
            progress_cb(f"measuring FWHM + star counts for {len(misses)} frames…")
        tick = max(1, len(misses) // 5)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = {pool.submit(_measure_fwhm_and_stars, p): p for p in misses}
            for i, fut in enumerate(as_completed(futs), 1):
                p = futs[fut]
                fwhm_values[p], star_counts[p] = fut.result()
                if progress_cb and i % tick == 0:
                    progress_cb(f"FWHM + stars: {i}/{len(misses)} frames…")
    _ckpt(cancel_cb)

    # Shared quality gate (see _select_by_quality): reject blurry / sparse /
    # unmeasurable subs relative to the session median. Same logic the real
    # stack() uses, so the convergence analysis and the stacked output agree on
    # which frames are good.
    accepted, rejected, q = _select_by_quality(
        paths, fwhm_values, star_counts,
        max_fwhm_multiplier=max_fwhm_multiplier,
        min_star_fraction=min_star_fraction,
    )
    if not q.get("gated"):
        if progress_cb:
            progress_cb(f"FWHM unmeasurable — using all {len(accepted)} frames")
    elif rejected:
        _logger.info(
            "Convergence prep: rejected %d/%d frames (keep %s; median FWHM "
            "%.2f px, median stars %s)",
            len(rejected), len(paths), q["crit_str"], q["median_fwhm"],
            f'{q["median_stars"]:.0f}' if q["median_stars"] is not None else "n/a",
        )
        if progress_cb:
            progress_cb(
                f"quality cut — rejected {len(rejected)}/{len(paths)} "
                f"(keep {q['crit_str']}), {len(accepted)} remain"
            )
    elif progress_cb:
        progress_cb(
            f'quality cut — median {q["median_fwhm"] * q["arcsec"]:.2f}", '
            f"all {len(accepted)} frames kept"
        )

    if not accepted:
        raise ValueError("All frames rejected by FWHM/star-count threshold")
    # Same background gate as stack(), so the golden here matches the real stack.
    accepted, _bg_rejected = _background_gate(accepted, progress_cb)

    if not register or not _REGISTER_AVAILABLE or len(accepted) < 2:
        if progress_cb:
            progress_cb(f"loading {len(accepted)} frames (no registration)…")
        frame0 = _load_calibrated(accepted[0], calibration)
        scale = 1 if downscale_to is None else max(1, min(frame0.shape) // downscale_to)
        frames_out = [_downsample_mean(frame0, scale)]
        frame0 = None
        for p in accepted[1:]:
            f = _load_calibrated(p, calibration)
            frames_out.append(_downsample_mean(f, scale))
            f = None
        return frames_out, accepted, fwhm_values

    # Pick the reference as the sharpest frame (lowest FWHM); FWHM is always
    # measured above. Falls back to source-count sampling only if no frame had a
    # measurable FWHM. (The old source-count-only pick selected the blurriest
    # frame on noisy channels and failed registration — see
    # _reference_index_by_fwhm.)
    if shared_reference is not None:
        # Every frame goes onto the caller's grid, this group's sharpest one
        # included, so the output order is the input order.
        ref_pts, ref_shape = shared_reference
        ref_pts = np.asarray(ref_pts)
        reference = None
        reference_det = None
        scale = 1 if downscale_to is None else max(1, min(ref_shape) // downscale_to)
        result_frames: list[np.ndarray] = []
        result_accepted: list[Path] = []
        todo = list(enumerate(accepted))
        _logger.info("Convergence: registering %d frames onto a shared reference", len(todo))
        if progress_cb:
            progress_cb(f"registering {len(accepted)} frames onto the shared reference…")
    else:
        actual_ref_idx = _reference_index_by_fwhm([fwhm_values.get(p, 0.0) for p in accepted])
        if actual_ref_idx is None:
            step = max(1, len(accepted) // 10)
            sample_indices = list(range(0, len(accepted), step))[:10]
            sample_frames = [_load_calibrated(accepted[i], calibration) for i in sample_indices]
            actual_ref_idx = sample_indices[_best_reference_idx(sample_frames)]
            sample_frames = None  # free full-res copies
        _logger.info("Convergence: reference = accepted[%d]", actual_ref_idx)

        if progress_cb:
            progress_cb(f"registering {len(accepted)} frames (streaming)…")

        reference = _load_calibrated(accepted[actual_ref_idx], calibration)
        # Same despike-for-detection as _register_frames: hot pixels must not
        # provide the control points (they'd vote for the identity transform).
        # Extracted to a point list once so find_transform doesn't redo it per frame.
        reference_det = _despike(reference)
        ref_pts = _reference_control_points(reference_det)
        scale = 1 if downscale_to is None else max(1, min(reference.shape) // downscale_to)
        ref_shape = reference.shape

        first = _downsample_mean(reference, scale)
        if crop is not None:
            y0, y1, x0, x1 = crop
            first = (first, np.ascontiguousarray(reference[y0:y1, x0:x1]))
        result_frames = [first]
        result_accepted = [accepted[actual_ref_idx]]
        todo = [(i, p) for i, p in enumerate(accepted) if i != actual_ref_idx]
    failed, poor_qa = 0, 0

    # Registering one frame is ~3 s of pure CPU (source detection, triangle
    # matching, warp) and holds the GIL throughout — sep and skimage are C, but
    # neither releases it, so threads give ~1.15x on 4 workers. Processes do
    # scale: each worker loads its own frame from disk and sends back only the
    # downscaled result (~2 MB), so there is nothing large to pickle. The full-
    # resolution path (transit photometry, downscale_to=None) stays serial —
    # there the results are 245 MB each and pickling them would cost more than
    # the registration saves.
    use_pool = ref_pts is not None and downscale_to is not None and len(todo) > 2
    det_target = reference_det if ref_pts is None else ref_pts

    def _serial_results():
        for i, p in todo:
            yield i, _register_one(p, det_target, ref_shape, scale, calibration, crop)

    def _pooled_results(pool):
        # Read back in submission order so result_frames keeps the same ordering
        # as the serial loop; anything raised here cancels the rest.
        futures = [(i, pool.submit(_register_one, p, ref_pts, ref_shape, scale, calibration, crop))
                   for i, p in todo]
        try:
            for i, fut in futures:
                yield i, fut.result()
        except BaseException:
            for _, fut in futures:
                fut.cancel()
            raise

    def _consume(results):
        frames, paths, failed, poor_qa = [], [], 0, 0
        for i, (small, reason) in results:
            _ckpt(cancel_cb)
            if small is None:
                if reason.startswith("QA:"):
                    poor_qa += 1
                else:
                    failed += 1
                _logger.warning("Convergence: frame %d — %s", i, reason)
                continue
            frames.append(small)
            paths.append(accepted[i])
        return frames, paths, failed, poor_qa

    reference = None  # free full-res reference; only its shape is needed now
    reference_det = None if ref_pts is not None else reference_det

    from concurrent.futures.process import BrokenProcessPool

    with _registration_pool(use_pool) as pool:
        if pool is None:
            registered, paths, failed, poor_qa = _consume(_serial_results())
        else:
            try:
                registered, paths, failed, poor_qa = _consume(_pooled_results(pool))
            except Cancelled:
                raise
            except BrokenProcessPool:
                # A worker died (OOM, or a bad FITS taking the interpreter down).
                # Don't lose the night's analysis over it — redo it serially.
                _logger.exception("Registration pool broke — falling back to serial")
                registered, paths, failed, poor_qa = _consume(_serial_results())

    result_frames.extend(registered)
    result_accepted.extend(paths)

    n_dropped = len(accepted) - len(result_frames)
    _logger.info(
        "Convergence prep: %d/%d frames registered, %d failed, %d dropped QA",
        len(result_frames), len(accepted), failed, poor_qa,
    )
    if progress_cb:
        progress_cb(
            f"registration done — {len(result_frames)} frames aligned"
            + (f", {n_dropped} dropped" if n_dropped > 0 else "")
            + ", building golden…"
        )

    if level_sky and result_frames:
        result_frames, common, levels = level_to_common_sky(result_frames)
        _logger.info("Convergence prep: frames levelled to a common sky of %.2f ADU "
                     "(spread %.2f..%.2f)", common, min(levels), max(levels))
    return result_frames, result_accepted, fwhm_values


def level_to_common_sky(frames: list) -> tuple[list, float, list]:
    """Put every frame at the same sky: (frames, common, levels). Pure.

    Each frame's level is the median of its downscaled image (a frame may be a
    (downscaled, native crop) pair, in which case both parts move by the same
    amount); the common level is the plain mean of the levels, so the sky
    stays a physical ADU figure and the RMSE-as-a-share-of-sky the
    convergence record reports keeps its meaning. NaN pixels (outside a
    frame's footprint) are left as NaN.
    """
    levels = []
    for f in frames:
        small = f[0] if isinstance(f, tuple) else f
        lv = float(np.nanmedian(small))
        levels.append(lv if np.isfinite(lv) else 0.0)
    common = float(np.mean(levels)) if levels else 0.0
    out = []
    for f, lv in zip(frames, levels):
        shift = np.float32(common - lv)
        if isinstance(f, tuple):
            out.append(tuple(np.asarray(part, dtype=np.float32) + shift for part in f))
        else:
            out.append(np.asarray(f, dtype=np.float32) + shift)
    return out, common, levels


NEBULA_BLOCK_NATIVE_PX = 32      # color_process.PALETTE_LEVEL_BLOCK, in native pixels


def golden_measure(golden: np.ndarray, sky_adu: float, noise_adu: float,
                   native_width: Optional[int], n_frames: int) -> dict:
    """The emission record of one filter's golden stack (ADU per frame). Pure.

    The level is color_process.nebula_level on the sky-subtracted golden: the
    90th percentile of block medians, a bright-nebula level the stars cannot
    set (the stars are the same through every narrowband filter, so a pixel
    percentile measured 1.00/1.02/1.04 on IC 410 and said nothing). The
    convergence golden is downscaled to ~512 px, so the block is the
    palette's 32 native pixels scaled to the golden's pixels, at least 2.
    """
    from stacking.color_process import nebula_level
    g = np.asarray(golden, dtype=np.float32)
    scale = (float(native_width) / g.shape[1]) if native_width and g.shape[1] else 1.0
    block = max(2, int(round(NEBULA_BLOCK_NATIVE_PX / scale)))
    level = nebula_level(g - float(sky_adu), block=block)
    return {"sky_adu": round(float(sky_adu), 4), "noise_adu": round(float(noise_adu), 4),
            "level_adu": round(float(level), 4), "block_px": block,
            "scale": round(scale, 2), "frames": int(n_frames)}


def convergence_curve(
    paths: list[Path],
    filter_name: str = "",
    output_path: Optional[Path] = None,
    golden_output_path: Optional[Path] = None,
    n_trials: int = 20,
    max_fwhm_multiplier: float = 1.25,
    min_star_fraction: float = 0.5,
    register: bool = True,
    progress_cb: Optional[Callable[[str], None]] = None,
    cancel_cb: Optional[Callable[[], bool]] = None,
    precomputed_fwhm_stars: Optional[dict[Path, tuple[float, int]]] = None,
    calibration: Optional[CalibrationSet] = None,
    measure: Optional[dict] = None,
) -> tuple[list[int], list[float], float, float]:
    """
    Measure how quickly stacking converges to the golden (all-frames) stack.

    *measure*, when a dict is passed, is filled with golden_measure() of the
    golden stack (C3 of docs/AUTOMATION_PLAN.md, 2026-10-30): the sky and the
    bright-nebula level of this filter in ADU per frame, for the emission
    ratios the filter advisor and the Spark's recipe picker read from the
    convergence record. The golden is in hand here and thrown away after the
    JPEG, so the measurement costs nothing; the return value is unchanged.

    Returns (counts, mean_residuals, slope_pct, final_rmse_pct). The annotation
    said three values until 2026-08-21 while the body returned four, so a caller
    that trusted it unpacked wrongly and failed only after the ~10 min of
    measurement that produces the tuple.

    Prepares frames via the same FWHM-filter + registration pipeline as stack(),
    then downscales to ~512 px for speed.  For each Fibonacci-spaced count k it
    draws n_trials random FWHM-weighted subsets and measures RMSE against the
    SIGMA_CLIP_FWHM golden stack.  RMSE is normalised by the golden stack's
    sigma-clipped median so the y-axis is dimensionless (0 = identical to golden).

    That normalisation is only meaningful with *calibration*. Uncalibrated, the
    golden's median is the bias pedestal (151 ADU) plus the sky (~1.5 ADU on Ha),
    so the y-axis reads as a percentage of a number that is 99% pedestal and the
    curve is compressed by ~100x. Calibrated, it is a percentage of sky signal,
    and the thresholds in the convergence config are set against that scale.

    Args:
        paths:               LIGHT-frame FITS paths (caller already split by filter).
        filter_name:         Label used in the plot title.
        output_path:         If given, save the plot as a JPEG to this path.
        n_trials:            Random subsets to average per frame count (default 20).
        max_fwhm_multiplier: Reject frames whose FWHM exceeds this × median FWHM
                             (default 1.25). Unmeasured frames are also rejected.
        min_star_fraction:   Reject frames with fewer than this × median star
                             count (default 0.5).
        register:            Register frames before stacking (default True).
        progress_cb:         Called with a status string at each major milestone.

    Returns:
        (counts, mean_residuals, slope_pct, final_rmse_pct) — Fibonacci frame counts,
        mean normalised RMSE per point, tail slope in %/frame (negative = improving),
        and the RMSE at the last (all-frames) point as a percentage.
    """
    from astropy.stats import sigma_clipped_stats
    import matplotlib.pyplot as plt
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.ticker import FuncFormatter

    rng = np.random.default_rng()

    # The same gain rule as stack(): the house gain for the filter when any
    # frame is at it, else the majority; the rest never enter the curve, so
    # the curve, the stack and the advisor's tally count the same frames.
    house = house_gain(filter_name or read_filter(Path(paths[0])))
    gain, paths, other_gain = select_gain(list(paths), house=house)
    if other_gain:
        rule = "the house rule's" if gain == house else "the majority's"
        _logger.warning("convergence %s: %d frame(s) at another gain than %s %s set aside",
                        filter_name, len(other_gain), rule, gain_label(gain))
        if progress_cb:
            progress_cb(f"{len(other_gain)} frame(s) at another camera gain set aside "
                        f"({rule} {gain_label(gain)})")

    frames, accepted, fwhm_values = _prepare_for_convergence(
        paths,
        max_fwhm_multiplier=max_fwhm_multiplier,
        min_star_fraction=min_star_fraction,
        register=register,
        level_sky=True,
        progress_cb=progress_cb,
        cancel_cb=cancel_cb,
        precomputed_fwhm_stars=precomputed_fwhm_stars,
        calibration=calibration,
    )

    n = len(frames)
    arr = np.stack(frames, axis=0)  # (N, H//scale, W//scale)
    weights = _fwhm_weights(fwhm_values, accepted)

    # Golden: SIGMA_CLIP_FWHM stack of all registered frames — same method as stack().
    golden = _combine_tile(arr, StackMethod.SIGMA_CLIP_FWHM, weights, sigma=3.0)
    nan_px = np.isnan(golden)
    if nan_px.any():
        golden[nan_px] = float(np.nanmedian(golden))

    # Denominator = sky signal once calibration has removed the pedestal. It can
    # legitimately land near zero on a dark narrowband night, and dividing by
    # that would report a meaningless three-digit RMSE, so fall back to the
    # stack's own noise — the curve stays comparable within the run, and the
    # warning says the absolute scale is not.
    _, golden_median, golden_std = sigma_clipped_stats(golden, sigma=3.0)
    if measure is not None:
        try:
            native_w = None
            try:
                native_w = int(fits.getheader(paths[0]).get("NAXIS1") or 0) or None
            except Exception:  # noqa: BLE001
                native_w = None
            measure.update(golden_measure(golden, float(golden_median), float(golden_std),
                                          native_w, n))
        except Exception:  # noqa: BLE001 -- the record is an extra, never the curve's problem
            _logger.exception("Convergence [%s]: golden measurement failed", filter_name or "?")
    if golden_median <= 0 or (golden_std > 0 and golden_median < golden_std):
        _logger.warning(
            "Convergence [%s]: sky level %.3f ADU is at or below the stack noise "
            "%.3f ADU — normalising by noise instead; RMSE%% is not comparable "
            "to other targets", filter_name or "?", golden_median, golden_std,
        )
        golden_median = float(golden_std) if golden_std > 0 else 1.0
    _logger.info("Convergence [%s]: sky %.3f ADU, stack noise %.3f ADU (%d frames)",
                 filter_name or "?", golden_median, golden_std, n)

    if golden_output_path is not None:
        golden_output_path.parent.mkdir(parents=True, exist_ok=True)
        # Say both counts on the image itself: n is what went into this stack,
        # len(paths) is what was on disk before the quality cut and registration.
        _count = f"{n} of {len(paths)} frames" if n != len(paths) else f"{n} frames"
        _label = f"{filter_name} golden  {_count}" if filter_name else f"golden  {_count}"
        _save_jpg(golden, golden_output_path, title=_label)

    _ckpt(cancel_cb)
    if progress_cb:
        progress_cb(f"sampling convergence ({n} frames, {len(_fib_counts(n))} points)…")

    counts = _fib_counts(n)

    # Each Fibonacci count is fully independent — run them all concurrently.
    # Give each worker its own seeded RNG so there is no shared mutable state.
    seeds = rng.integers(0, 2**31, size=len(counts))

    def _trials_for_k(args: tuple[int, int]) -> tuple[float, float]:
        k, seed = args
        local_rng = np.random.default_rng(seed)
        actual_trials = n_trials if k < n else 1
        trial_rmses: list[float] = []
        for _ in range(actual_trials):
            idx = local_rng.choice(n, size=k, replace=False)
            sub_w = weights[idx]
            sub_w = sub_w / sub_w.sum()
            # Combine subsets exactly as the golden is combined. Using a plain
            # weighted mean here instead put a constant floor under the whole
            # curve — the k=n point compares all the frames against all the same
            # frames, so anything it reports is pure method difference, and that
            # was 16.5% of sky on Ha and 21.2% on O-III. The floor flattened the
            # tail and swamped the slope: O-III's slope varied 2.1x between runs
            # on identical data. Same combine both sides means k=n is 0 by
            # construction and the curve measures frame count alone.
            subset_stack = _combine_tile(arr[idx], StackMethod.SIGMA_CLIP_FWHM,
                                         sub_w, sigma=3.0)
            subset_stack = np.where(np.isnan(subset_stack), golden, subset_stack)
            trial_rmses.append(
                float(np.sqrt(np.nanmean((subset_stack - golden) ** 2))) / golden_median
            )
        return float(np.mean(trial_rmses)), float(np.std(trial_rmses))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_trials_for_k, zip(counts, seeds.tolist())))

    mean_residuals = [r[0] for r in results]
    std_residuals = [r[1] for r in results]

    xs = np.array(counts)
    ys = np.array(mean_residuals)
    errs = np.array(std_residuals)

    # Fit a line to the tail, excluding the final k=n point — that point compares
    # every frame against every frame by the same method, so it is identically
    # zero and carries no information about frame count.
    tail_n = max(4, round(len(xs) * 0.4))
    xs_tail = xs[-tail_n:-1]
    ys_tail = ys[-tail_n:-1]
    tail_slope, tail_intercept = np.polyfit(xs_tail, ys_tail, 1)
    tail_fit = np.polyval([tail_slope, tail_intercept], xs_tail)
    slope_pct = tail_slope * 100  # convert fraction/frame → %/frame

    # Reference curve: where this data would sit if every frame's noise were
    # independent. Stacking k of n frames and comparing against all n leaves
    # A*sqrt(1/k - 1/n), which is zero at k=n exactly like the measured curve,
    # so the two are directly comparable over the whole x range.
    #
    # A is anchored on the k=1 point, which makes this the SAME model
    # convergence.decay_ratio reports — so the gap a human sees at the tail IS
    # that ratio, not a second differently-scaled opinion. Note what that means:
    # this is the best case *for this data's own single-frame noise*, not an
    # absolute floor. A noisier night lifts both curves together. Riding the
    # line means frames are averaging down as they should; sitting above it
    # means a correlated term — sky gradients, missing flats, thermal residual —
    # that more frames will not remove.
    ideal_xs = ideal_ys = None
    ideal_label = ""
    if len(xs) >= 3 and ys[0] > 0 and n > 1:
        amplitude = float(ys[0]) / np.sqrt(1.0 - 1.0 / n)
        ideal_xs = np.linspace(1.0, float(n), 200)
        ideal_ys = amplitude * np.sqrt(np.maximum(1.0 / ideal_xs - 1.0 / n, 0.0))
        ideal_label = "Independent-noise ideal:  A·√(1/k − 1/n)"
        try:
            from fits_processing.convergence import decay_ratio
            ratio = decay_ratio(counts, mean_residuals)
        except Exception:  # diagnostics only — never break the plot
            _logger.debug("convergence: decay_ratio unavailable", exc_info=True)
            ratio = None
        if ratio is not None:
            ideal_label += ("\ntail is riding it" if ratio < 1.15
                            else f"\ntail is {ratio:.2f}× above it")
        try:
            from fits_processing.convergence import decay_fit
            fit = decay_fit(counts, mean_residuals)
        except Exception:  # diagnostics only — never break the plot
            _logger.debug("convergence: decay_fit unavailable", exc_info=True)
            fit = None
        if fit is not None:
            # The curvature in one number: 1.00 is this ideal's own exponent.
            ideal_label += (f"\nwhole-curve decay exponent {fit['exponent']:.2f} "
                            f"(1.00 = independent);  ~{fit['effective_frames']:.0f} effective frames")

    fig = Figure(figsize=(10, 5))
    FigureCanvasAgg(fig)
    fig.patch.set_facecolor("#0d0d1a")
    ax = fig.add_subplot(111)
    ax.set_facecolor("#1a1a2e")
    ax.tick_params(colors="white")
    ax.xaxis.label.set_color("white")
    ax.yaxis.label.set_color("white")
    ax.title.set_color("white")
    for spine in ax.spines.values():
        spine.set_edgecolor("#444466")

    # Drawn first so the measured curve reads on top of it. Dotted, where the
    # measured curve is solid and the tail fit dashed: the three lines differ in
    # style as well as hue, so they stay tellable apart without colour.
    if ideal_ys is not None:
        ax.plot(ideal_xs, ideal_ys, ":", color="#f7d774", linewidth=1.8,
                label=ideal_label)
    ax.plot(xs, ys, "o-", color="#5fa8d3", label="Mean residual")
    ax.fill_between(xs, np.maximum(ys - errs, 0), ys + errs,
                    alpha=0.25, color="#5fa8d3", label="±1 σ  (trial spread)")
    ax.plot(xs_tail, tail_fit, "--", color="#ff6b5b", linewidth=1.5,
            label=f"Tail slope: {slope_pct:+.4f}% / frame")
    ax.set_xlabel("Frames stacked")
    ax.set_ylabel("Normalised RMSE  (vs golden stack)")
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.1%}"))
    ax.set_xticks(xs)
    ax.set_xticklabels([str(int(x)) for x in xs], rotation=45 if len(xs) > 8 else 0, ha="right")
    title = "Stack convergence vs golden"
    if filter_name:
        title += f"  [{filter_name}]"
    ax.set_title(title)
    legend = ax.legend()
    legend.get_frame().set_facecolor("#1a1a2e")
    legend.get_frame().set_edgecolor("#444466")
    for text in legend.get_texts():
        text.set_color("white")
    ax.grid(True, alpha=0.3, color="#444466")
    fig.tight_layout()

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(output_path, format="jpeg", dpi=150, bbox_inches="tight",
                    facecolor=fig.get_facecolor())
    else:
        plt.show()

    # Use second-to-last point: "how much worse with ~40% fewer frames?"
    # [-1] is zero by construction (see above), so it says nothing.
    penult = mean_residuals[-2] if len(mean_residuals) >= 2 else mean_residuals[-1]
    final_rmse_pct = float(penult) * 100
    return counts, mean_residuals, slope_pct, final_rmse_pct


# ---------------------------------------------------------------------------
# Convenience: stack a directory
# ---------------------------------------------------------------------------

def stack_directory(
    directory: Path,
    output_path: Path,
    method: StackMethod = StackMethod.SIGMA_CLIP,
    bias_dir: Optional[Path] = None,
    dark_dir: Optional[Path] = None,
    flat_dir: Optional[Path] = None,
    flat_dirs: Optional[dict[str, Path]] = None,
    sigma: float = 3.0,
    max_fwhm: Optional[float] = None,
    register: bool = True,
    filters: Optional[list[str]] = None,
    snr_demo: bool = False,
) -> dict[str, tuple[Path, dict]]:
    """
    Stack all .fits/.fit files in *directory*, grouped by FILTER header.

    One output file is written per filter, named by inserting the filter before
    the suffix of *output_path* (e.g. stack.fits → stack_Ha.fits, stack_R.fits).
    If all frames share the same filter, output_path is used as-is.

    Args:
        directory:   Directory containing light frames.
        output_path: Output path template; filter name is inserted before the suffix.
        method:      Stacking algorithm (default SIGMA_CLIP).
        bias_dir:    Directory of bias frames (filter-agnostic, optional).
        dark_dir:    Directory of dark frames (filter-agnostic, optional).
        flat_dir:    Fallback flat directory used when flat_dirs has no entry for a filter.
        flat_dirs:   Per-filter flat directories, e.g. {"Ha": Path("flats/Ha"), "R": ...}.
        sigma:       Sigma rejection threshold for SIGMA_CLIP.
        max_fwhm:    Drop frames whose measured FWHM exceeds this value (pixels).

    Returns:
        dict mapping filter_name → (output_path, info_dict)
    """
    lights = _collect_fits(directory)
    if not lights:
        raise FileNotFoundError(f"No .fits/.fit files found in {directory}")

    groups = group_by_filter(lights)
    _logger.info(
        "Found %d light frames in %s across %d filter(s): %s",
        len(lights), directory, len(groups), list(groups.keys()),
    )

    bias_paths = _collect_fits(bias_dir)
    dark_paths = _collect_fits(dark_dir)
    results: dict[str, tuple[Path, dict]] = {}

    active_groups = {
        f: p for f, p in groups.items()
        if filters is None or f in filters
    }
    if not active_groups:
        raise ValueError(f"No frames match the requested filter(s): {filters}")

    for filter_name, group_paths in active_groups.items():
        flat_paths = _resolve_flat_paths(filter_name, flat_dir, flat_dirs)
        _logger.info("Stacking filter %s: %d frames", filter_name, len(group_paths))

        result, info = stack(
            light_paths=group_paths,
            method=method,
            bias_paths=bias_paths,
            dark_paths=dark_paths,
            flat_paths=flat_paths,
            sigma=sigma,
            max_fwhm=max_fwhm,
            register=register,
        )

        with fits.open(group_paths[0]) as hdul:
            header = hdul[0].header.copy()

        out = output_path if len(active_groups) == 1 else _filter_output_path(output_path, filter_name)
        _write_stack(result, header, out, info, max_fwhm)
        jpg = _save_jpg(result, out, title=f"{filter_name}  {info['n_frames']} frames  ({info['method']})")
        _logger.info("Wrote %s stack → %s  preview → %s", filter_name, out, jpg)
        results[filter_name] = (out, info)

        if snr_demo:
            conv_jpg = out.with_name(out.stem + "_convergence.jpg")
            convergence_curve(
                group_paths,
                filter_name=filter_name,
                output_path=conv_jpg,
                register=register,
            )
            _logger.info("Convergence curve → %s", conv_jpg)

    return results


# ---------------------------------------------------------------------------
# Live stacker
# ---------------------------------------------------------------------------

class LiveStacker:
    """
    Watches *watch_dir* for new .fits/.fit files and re-stacks whenever a new
    frame arrives, keeping each filter's stack separate.

    Frames are grouped by their FITS FILTER header. When a new frame arrives
    for filter "Ha", only the Ha stack is recomputed — other filters are left
    untouched. Output files are named by inserting the filter before the suffix
    of *output_path* (e.g. live.fits → live_Ha.fits, live_R.fits). If only one
    filter is ever seen, *output_path* is used as-is.

    Polling is used (default every 5 s) so no extra dependencies are required.

    Usage::

        stacker = LiveStacker(
            watch_dir=Path("/data/lights"),
            output_path=Path("/data/live.fits"),
            method=StackMethod.FWHM_WEIGHTED,
            flat_dirs={"Ha": Path("flats/Ha"), "R": Path("flats/R")},
            on_stack=lambda path, info: print(f"{info['filter']} stack: {info['n_frames']} frames → {path}"),
        )
        stacker.start()
        # … later …
        stacker.stop()
    """

    _POLL_INTERVAL = 5.0  # seconds

    def __init__(
        self,
        watch_dir: Path,
        output_path: Path,
        method: StackMethod = StackMethod.SIGMA_CLIP,
        bias_dir: Optional[Path] = None,
        dark_dir: Optional[Path] = None,
        flat_dir: Optional[Path] = None,
        flat_dirs: Optional[dict[str, Path]] = None,
        sigma: float = 3.0,
        max_fwhm: Optional[float] = None,
        on_stack: Optional[Callable[[Path, dict], None]] = None,
        poll_interval: float = _POLL_INTERVAL,
    ):
        self.watch_dir = watch_dir
        self.output_path = output_path
        self.method = method
        self.bias_dir = bias_dir
        self.dark_dir = dark_dir
        self.flat_dir = flat_dir
        self.flat_dirs = flat_dirs
        self.sigma = sigma
        self.max_fwhm = max_fwhm
        self.on_stack = on_stack
        self._poll_interval = poll_interval

        # filter_name → set of known paths for that filter
        self._known_by_filter: dict[str, set[Path]] = {}
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Start the background polling thread."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop, daemon=True, name="LiveStacker"
        )
        self._thread.start()
        _logger.info("LiveStacker started, watching %s", self.watch_dir)

    def stop(self) -> None:
        """Signal the background thread to stop and wait for it to exit."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=self._poll_interval * 2)
        _logger.info("LiveStacker stopped")

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _scan_by_filter(self) -> dict[str, set[Path]]:
        """Return {filter_name: {path, ...}} for all FITS in watch_dir."""
        result: dict[str, set[Path]] = {}
        for p in _collect_fits(self.watch_dir):
            f = read_filter(p)
            result.setdefault(f, set()).add(p)
        return result

    def _poll_loop(self) -> None:
        self._known_by_filter = self._scan_by_filter()
        if self._known_by_filter:
            total = sum(len(v) for v in self._known_by_filter.values())
            _logger.info(
                "LiveStacker: %d existing frame(s) across filter(s) %s — initial stack",
                total, list(self._known_by_filter.keys()),
            )
            for filter_name in self._known_by_filter:
                self._do_stack(filter_name)

        while not self._stop_event.is_set():
            self._stop_event.wait(timeout=self._poll_interval)
            current_by_filter = self._scan_by_filter()

            # Find which filters have new frames
            dirty: set[str] = set()
            for filter_name, current_paths in current_by_filter.items():
                known_paths = self._known_by_filter.get(filter_name, set())
                new_paths = current_paths - known_paths
                if new_paths:
                    _logger.info(
                        "LiveStacker: %d new frame(s) for filter %s: %s",
                        len(new_paths), filter_name,
                        [p.name for p in sorted(new_paths)],
                    )
                    dirty.add(filter_name)

            if dirty:
                self._known_by_filter = current_by_filter
                for filter_name in dirty:
                    self._do_stack(filter_name)

    def _do_stack(self, filter_name: str) -> None:
        lights = sorted(self._known_by_filter.get(filter_name, set()))
        if not lights:
            return

        # Use output_path directly if this is the only known filter, else suffix it
        if len(self._known_by_filter) == 1:
            out = self.output_path
        else:
            out = _filter_output_path(self.output_path, filter_name)

        try:
            flat_paths = _resolve_flat_paths(filter_name, self.flat_dir, self.flat_dirs)
            result, info = stack(
                light_paths=lights,
                method=self.method,
                bias_paths=_collect_fits(self.bias_dir),
                dark_paths=_collect_fits(self.dark_dir),
                flat_paths=flat_paths,
                sigma=self.sigma,
                max_fwhm=self.max_fwhm,
            )
            info["filter"] = filter_name

            with fits.open(lights[0]) as hdul:
                header = hdul[0].header.copy()
            header.add_history(f"Live-stacked {info['n_frames']} frames")
            _write_stack(result, header, out, info, self.max_fwhm)
            _save_jpg(result, out, title=f"{filter_name}  {info['n_frames']} frames  ({info['method']})")

            _logger.info(
                "LiveStacker [%s]: wrote %s (%d frames, %d rejected)",
                filter_name, out, info["n_frames"], len(info["rejected"]),
            )
            if self.on_stack:
                self.on_stack(out, info)

        except Exception:
            _logger.exception("LiveStacker [%s]: stack failed", filter_name)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    parser = argparse.ArgumentParser(description="Stack FITS light frames")
    parser.add_argument("directory", type=Path, help="Directory of light frames")
    parser.add_argument("output", type=Path, help="Output FITS path")
    parser.add_argument(
        "--method",
        choices=[m.name for m in StackMethod],
        default="SIGMA_CLIP",
        help="Stacking method (default: SIGMA_CLIP)",
    )
    parser.add_argument("--bias-dir",  type=Path, default=None, help="Bias frame directory (filter-agnostic)")
    parser.add_argument("--dark-dir",  type=Path, default=None, help="Dark frame directory (filter-agnostic)")
    parser.add_argument("--flat-dir",  type=Path, default=None, help="Flat directory fallback (used when --flat-dirs has no entry for a filter)")
    parser.add_argument(
        "--flat-dirs", nargs="+", metavar="FILTER=DIR", default=[],
        help="Per-filter flat directories, e.g. Ha=/flats/Ha R=/flats/R",
    )
    parser.add_argument("--sigma",       type=float, default=3.0,  help="Sigma for SIGMA_CLIP")
    parser.add_argument("--max-fwhm",   type=float, default=None, help="Reject frames above this FWHM (pixels)")
    parser.add_argument("--no-register", action="store_true",     help="Disable star-based frame registration")
    parser.add_argument("--filters",    nargs="+",  default=None, help="Only process these filter(s), e.g. --filters Ha R")
    parser.add_argument("--snr-demo",   action="store_true",      help="Plot SNR vs frame count for each filter")
    parser.add_argument(
        "--live", action="store_true",
        help="Watch directory for new frames and restack on each arrival",
    )
    args = parser.parse_args()

    method = StackMethod[args.method]

    flat_dirs: Optional[dict[str, Path]] = None
    if args.flat_dirs:
        flat_dirs = {}
        for entry in args.flat_dirs:
            if "=" not in entry:
                parser.error(f"--flat-dirs entries must be FILTER=DIR, got: {entry!r}")
            filt, _, d = entry.partition("=")
            flat_dirs[filt.strip()] = Path(d.strip())

    if args.live:
        def _on_stack(path: Path, info: dict) -> None:
            filt = info.get("filter", "?")
            print(
                f"[live/{filt}] {info['n_frames']} frames → {path}"
                + (f"  (rejected {len(info['rejected'])})" if info["rejected"] else "")
            )

        ls = LiveStacker(
            watch_dir=args.directory,
            output_path=args.output,
            method=method,
            bias_dir=args.bias_dir,
            dark_dir=args.dark_dir,
            flat_dir=args.flat_dir,
            flat_dirs=flat_dirs,
            sigma=args.sigma,
            max_fwhm=args.max_fwhm,
            on_stack=_on_stack,
        )
        ls.start()
        print(f"Watching {args.directory} — press Ctrl-C to stop")
        try:
            while ls.is_running:
                time.sleep(1)
        except KeyboardInterrupt:
            ls.stop()
    else:
        results = stack_directory(
            directory=args.directory,
            output_path=args.output,
            method=method,
            bias_dir=args.bias_dir,
            dark_dir=args.dark_dir,
            flat_dir=args.flat_dir,
            flat_dirs=flat_dirs,
            sigma=args.sigma,
            max_fwhm=args.max_fwhm,
            register=not args.no_register,
            filters=args.filters,
            snr_demo=args.snr_demo,
        )
        for filt, (out, info) in results.items():
            print(f"[{filt}] Stacked {info['n_frames']} frames → {out}")
            if info["rejected"]:
                print(f"  Rejected {len(info['rejected'])} frame(s):")
                for p in info["rejected"]:
                    print(f"    {p.name}")
            if info["fwhm_values"]:
                vals = [v for v in info["fwhm_values"].values() if v > 0]
                if vals:
                    app = _get_arcsec_per_pixel()
                    print(f'  FWHM range: {min(vals)*app:.2f} – {max(vals)*app:.2f}"  (mean {np.mean(vals)*app:.2f}")')
