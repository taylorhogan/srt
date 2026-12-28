"""A very short observatory status for the Core2 desk display (2026-10-22).

The Core2 (M5Stack, 320x240, ESP32) shows a glanceable summary and nothing
else: no buttons act, nothing here moves or powers anything. Every input is a
file read or a read-only status call:

    roof    the newest north-camera read in local/north_archive (its verdict is
            in the file name); never a fresh read, which would drive the camera
    scope   PWI4's GET /status (3 s timeout); never get_is_parked(), which
            CONNECTS the mount when it is not connected
    night   the conductor's /v1/state and /v1/plan
    frames  frame_ticker.json and the generated sequence (read_back)

The display is dumb on purpose: the colors are decided here, where the plan
is known, so the sketch only paints what it is given. "c" is g (fine),
a (look at it), r (act now) or x (no data).
"""
import json
import logging
import os
import re
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

_logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
NORTH_ARCHIVE = ROOT / "local" / "north_archive"
NIGHT_STATUS = ROOT / "local" / "night_plan_status.json"
HOLD_STATES = ("SAFE_HOLD", "FAULT_ROOF_UNKNOWN", "ESTOP")
# The top band has room for 14 characters beside the clock.
SHORT_STATE = {"FAULT_ROOF_UNKNOWN": "ROOF FAULT", "ESTOP": "E-STOP"}


def _state_label(state: str) -> str:
    return SHORT_STATE.get(state, state.replace("_", " "))[:14]
DISK_WARN_GB, DISK_ALERT_GB = 100.0, 25.0        # the morning check / image!! thresholds
_NAME = re.compile(r"^(\d{6})_\d+_([a-z]+)(_ir)?\.jpg$")


# ----------------------------------------------------------------- pure parts

def roof_from_names(day: str, names) -> Optional[dict]:
    """{"v", "at"} from one archive day's file names (HHMMSS_i_verdict[_ir].jpg). Pure.

    The newest read is every frame with the newest stamp. It counts as SHUT or
    OPEN only when all of its frames agree, the same "every frame" bar the
    gate uses; anything else is "?"."""
    reads = {}
    for n in names:
        m = _NAME.match(n)
        if m:
            reads.setdefault(m.group(1), []).append(m.group(2))
    if not reads:
        return None
    stamp = max(reads)
    verdicts = set(reads[stamp])
    v = verdicts.pop().upper() if len(verdicts) == 1 and verdicts <= {"shut", "open"} else "?"
    at = datetime.strptime(day + stamp, "%Y-%m-%d%H%M%S")
    return {"v": v, "at": at}


def scope_from_status(status) -> str:
    """OFF / SLEWING / TRACKING / STOPPED from a PWI4 status object, or "?" without one. Pure."""
    if status is None:
        return "?"
    m = status.mount
    if not m.is_connected:
        return "OFF"
    if m.is_slewing:
        return "SLEWING"
    return "TRACKING" if m.is_tracking else "STOPPED"


def roof_window(summary: str) -> tuple:
    """("17:52", "06:05") from night_plan_status's "Roof opens ~17:52, closes ~06:05". Pure."""
    m = re.search(r"opens ~(\d{1,2}:\d{2}), closes ~(\d{1,2}:\d{2})", summary or "")
    return (m.group(1), m.group(2)) if m else (None, None)


def _in_window(now: datetime, opens: Optional[str], closes: Optional[str]) -> bool:
    """True when *now*'s clock time is inside opens..closes (which runs past midnight)."""
    if not opens or not closes:
        return False
    t = now.strftime("%H:%M")
    return t >= opens or t < closes if opens > closes else opens <= t < closes


def _plus(hhmm: str, minutes: int) -> str:
    h, m = map(int, hhmm.split(":"))
    t = (h * 60 + m + minutes) % (24 * 60)
    return "%02d:%02d" % (t // 60, t % 60)


TIMELINE_MAX_AGE_H = 20


def real_slot_times(slots, timeline, now: datetime) -> Optional[list]:
    """*slots* with "start"/"end" replaced by the sequence's simulated ones
    (local/sequence_timeline.json, written at generation: the first slot at
    astronomical dusk, a capped slot cut at its real start + cap), or None
    when the timeline is missing, older than TIMELINE_MAX_AGE_H, or names
    other targets than the plan. Pure (2026-11-16: 11-15's plan said 19:00
    and the first frame came at 17:56)."""
    try:
        rows = (timeline or {}).get("slots") or []
        written = datetime.fromisoformat(timeline["written"])
    except Exception:
        return None
    age_h = (now.replace(tzinfo=None) - written.replace(tzinfo=None)).total_seconds() / 3600.0
    if not rows or age_h > TIMELINE_MAX_AGE_H or age_h < -1:
        return None
    if [r.get("dso") for r in rows] != [s.get("dso") for s in slots or []]:
        return None
    return [dict(s, start=r.get("start") or s.get("start"), end=r.get("end") or s.get("end"))
            for s, r in zip(slots, rows)]


def next_slot(slots, now: datetime) -> Optional[dict]:
    """{"dso", "at"} of the first slot that has not started yet. Pure."""
    for s in slots or []:
        start = datetime.fromisoformat(s["start"])
        if start.replace(tzinfo=None) > now.replace(tzinfo=None):
            return {"dso": s["dso"], "at": start.strftime("%H:%M")}
    return None


def summarize(now: datetime, roof: Optional[dict], scope: str, conductor: Optional[dict],
              plan: Optional[dict], night_summary: str, live: Optional[dict],
              disk_gb: Optional[float], timeline: Optional[dict] = None) -> dict:
    """The display's whole payload, colors decided. Pure.

    *conductor* is /v1/state, *plan* /v1/plan, *live* {"dso", "filter", "n",
    "of"} when frames are coming in, else None."""
    opens, closes = roof_window(night_summary)
    alerts = []

    if roof is None:
        roof_out = {"v": "?", "age": None, "c": "a"}
    else:
        age = int((now - roof["at"]).total_seconds() // 60)
        c = "a" if roof["v"] == "?" else "g"
        if roof["v"] == "OPEN" and not _in_window(now, opens, closes):
            # Open outside tonight's planned window: worth a look, and red once
            # it is half an hour past the planned close (the dawn close that an
            # internet outage can stop, 2026-10-20).
            # A roof the operator opened by hand (MANUAL_*) is never red.
            manual = str((conductor or {}).get("state") or "").startswith("MANUAL")
            late = closes and not manual and _in_window(now, _plus(closes, 30), opens or "12:00")
            c = "r" if late else "a"
            alerts.append("roof open late" if late else "roof open off-plan")
        roof_out = {"v": roof["v"], "age": age, "c": c}

    # PWI4 is not running by day (the mount is powered off), so no answer is
    # normal then; at night, inside the roof window, it is worth a look.
    night_now = _in_window(now, opens, closes)
    if scope == "?":
        scope_out = {"v": "PWI4 OFF", "c": "a" if night_now else "g"}
    else:
        scope_out = {"v": scope, "c": "g"}

    state = (conductor or {}).get("state")
    if state is None:
        night = {"v": "NO CONDUCTOR", "c": "r"}
        alerts.append("conductor down")
    elif state in HOLD_STATES:
        night = {"v": _state_label(state), "c": "r"}
        alerts.append(_state_label(state).lower())
    else:
        night = {"v": _state_label(state), "c": "g"}

    disk = None
    if disk_gb is not None:
        c = "r" if disk_gb < DISK_ALERT_GB else "a" if disk_gb < DISK_WARN_GB else "g"
        disk = {"gb": int(disk_gb), "c": c}      # its own colored line; not repeated as an alert

    rec = (plan or {}).get("sunset") or (plan or {}).get("noon") or {}
    p = rec.get("plan") or {}
    slots = p.get("slots") or []
    slots = real_slot_times(slots, timeline, now) or slots
    tonight = {"image": bool(p.get("will_image")),
               "slots": [{"dso": s["dso"], "at": datetime.fromisoformat(s["start"]).strftime("%H:%M")}
                         for s in slots][:4],
               "opens": opens, "closes": closes}

    # A hold does not carry on by itself, so it promises no next slot.
    upcoming = None if state in HOLD_STATES else next_slot(slots, now)
    level = "r" if any(x["c"] == "r" for x in (night, roof_out, disk or {"c": "g"})) else \
        "a" if alerts or "a" in (roof_out["c"], scope_out["c"], (disk or {}).get("c")) else "g"
    return {"ok": True, "t": now.strftime("%H:%M"), "level": level,
            "roof": roof_out, "scope": scope_out,
            "night": night, "now": live, "next": upcoming,
            "tonight": tonight, "disk": disk, "alerts": alerts[:3]}


# ------------------------------------------------- rain under an open roof

# The display flashes red, silently, while the roof is OPEN and the sky
# camera says it is raining (owner, 2026-12-17). Two samples, not the
# detector's three: a false flash costs a glance, a missed one a wet scope.
FLASH_PERSIST = 2
FLASH_MAX_AGE_S = 15 * 60          # the sky monitor samples every 5 minutes


def raining_now(samples, now_ts: float, detect_pct: float,
                persist: int = FLASH_PERSIST, max_age_s: float = FLASH_MAX_AGE_S) -> bool:
    """The newest *persist* rain samples all above the detect threshold, the
    newest one fresh, and no gap between them longer than *max_age_s*. Pure."""
    tail = list(samples or [])[-persist:]
    if len(tail) < persist:
        return False
    try:
        if now_ts - float(tail[-1]["t"]) > max_age_s:
            return False
        if any(float(b["t"]) - float(a["t"]) > max_age_s for a, b in zip(tail, tail[1:])):
            return False
        return all(float(x["moving_pct"]) > detect_pct for x in tail)
    except (KeyError, TypeError, ValueError):
        return False


def apply_rain_flash(out: dict, raining: bool) -> dict:
    """Mark the payload when it rains on an open roof: "flash" for the screen,
    the words first among the alerts, the level red. Pure."""
    if raining and (out.get("roof") or {}).get("v") == "OPEN":
        out["flash"] = "r"
        out["level"] = "r"
        out["alerts"] = (["RAIN, ROOF OPEN"] + list(out.get("alerts") or []))[:3]
    else:
        out["flash"] = None
    return out


def read_raining(cfg: dict, now_ts: float) -> bool:
    try:
        from sentry import rain_detect
        t = rain_detect._tunables(cfg)
        return raining_now(rain_detect._load_state().get("samples"), now_ts,
                           float(t["rain_detect_pct"]))
    except Exception:  # noqa: BLE001 -- no rain reading is not rain
        return False


# ----------------------------------------------------------------- the reads

def read_roof() -> Optional[dict]:
    try:
        days = sorted(d for d in os.listdir(NORTH_ARCHIVE) if re.match(r"\d{4}-\d{2}-\d{2}$", d))
        for day in reversed(days[-2:]):
            r = roof_from_names(day, os.listdir(NORTH_ARCHIVE / day))
            if r:
                return r
    except OSError:
        pass
    return None


def read_scope() -> str:
    try:
        from hardware_control.pwi4_client import PWI4
        return scope_from_status(PWI4().status())
    except Exception:  # noqa: BLE001 -- PWI4 not running is a normal daytime answer
        return "?"


_plan_cache = {"mtime": None, "rows": []}


def _planned(seq_path: Path) -> dict:
    """{(dso, filter): frames per pass} from tonight's sequence file, cached on its mtime."""
    try:
        mtime = seq_path.stat().st_mtime
        if _plan_cache["mtime"] != mtime:
            from nina_gen.nina_sequence_gen import read_back
            _plan_cache["rows"] = read_back(seq_path)
            _plan_cache["mtime"] = mtime
    except Exception:  # noqa: BLE001
        return {}
    return {(name.lower(), f): n for name, counts, _e in _plan_cache["rows"] for f, n in counts.items()}


LIVE_STATES = ("IN_MAIN", "DONE_MAIN", "ACTIVE")    # DONE_MAIN: the slot hand-over
LIVE_MAX_AGE_MIN = 30          # a frame per ~5 min; an autofocus retry under cloud took 25


def frames_coming_in(imaging_state: str, frame_time_utc: Optional[datetime], now_utc: datetime) -> bool:
    """True only while the night's main phase runs AND its newest light frame is recent. Pure.

    2026-10-27 06:43: flats were running (IN_FLATS), the frame watcher still
    beat, and its newest frame was M1's last light from 05:34 -- so the
    display showed the imaging pages through the flats."""
    if imaging_state not in LIVE_STATES or frame_time_utc is None:
        return False
    return (now_utc - frame_time_utc).total_seconds() <= LIVE_MAX_AGE_MIN * 60


def read_live(cfg: dict) -> Optional[dict]:
    """{"dso", "filter", "n", "of"} while frames are coming in, else None.

    n counts this target's frames in this filter in the newest frame's own
    LIGHT folder; "of" is one pass from the sequence file (passes repeat, so n
    can pass it)."""
    try:
        from cmd_processing.web_server import _live_imaging_target
        root = Path(cfg["nina"]["image_dir"])
        ticker = json.loads((root / "frame_ticker.json").read_text())
        dso = _live_imaging_target(ticker)
        if not dso:
            return None
        from cmd_processing.super_user_commands import get_imaging_state
        t = (ticker.get("last_frame") or {}).get("time")
        ft = datetime.fromisoformat(t) if t else None          # UTC, naive
        if not frames_coming_in(get_imaging_state().value, ft, datetime.utcnow()):
            return None
        last = Path(ticker["last_frame"]["path"])
        filt = ticker["last_frame"].get("filter") or "?"
        n = sum(1 for f in last.parent.glob("*.fits") if "_%s_" % filt in f.name)
        of = _planned(Path(cfg["nina"]["sequence_output"])).get((dso, filt))
        return {"dso": dso, "filter": filt, "n": n, "of": of}
    except Exception:  # noqa: BLE001
        return None


# ----------------------------------------------------- the night's frames (2026-10-25)
#
# Pages 2-4 of the display: tonight's FWHM chart, the newest frame as a small
# picture, and last night's summary. All read frame_stats.json, which the
# frame watcher already keeps per target; nothing is measured here.

_STAMP = re.compile(r"(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_")
FILTER_ORDER = ["L", "R", "G", "B", "Ha", "O-III", "S-II"]
MAX_POINTS = 150


def night_frames(rows_by_dso: dict, night: str) -> list:
    """[(local datetime, dso, filter, fwhm, stars)] of *night*'s frames, oldest first. Pure.

    *rows_by_dso* is {dso: frame_stats rows}. A frame belongs to the night of
    the session folder N.I.N.A wrote it to (.../<rig>/<night>/LIGHT/x.fits);
    its local time comes from the file name, which N.I.N.A stamps in local
    time (the rows' own "time" is UTC)."""
    out = []
    for dso, rows in rows_by_dso.items():
        for r in rows:
            if not isinstance(r, dict) or not r.get("fwhm_arcsec"):
                continue
            p = Path(str(r.get("path", "")))
            if p.parent.parent.name != night:
                continue
            m = _STAMP.search(p.name)
            if m:
                out.append((datetime.strptime(m.group(1), "%Y-%m-%d_%H-%M-%S"), dso,
                            r.get("filter") or "?", float(r["fwhm_arcsec"]), int(r.get("star_count") or 0)))
    return sorted(out)


def fwhm_series(frames: list) -> Optional[dict]:
    """The chart's data, compact for the ESP32. Pure.

    {"start": "HH:MM", "span": minutes, "f": [filters], "p": [[minute, fwhm x100,
    filter index], ...], "slots": [[minute, dso], ...], "med": x100,
    "last": [fwhm x100, filter]} -- at most MAX_POINTS points, thinned evenly."""
    if not frames:
        return None
    t0 = frames[0][0]
    filters = [f for f in FILTER_ORDER if any(x[2] == f for x in frames)]
    filters += sorted({x[2] for x in frames} - set(filters))
    step = max(1, -(-len(frames) // MAX_POINTS))
    pts = [[int((t - t0).total_seconds() // 60), int(round(fw * 100)), filters.index(f)]
           for t, _d, f, fw, _n in frames[::step]]
    slots, prev = [], None
    for t, d, *_ in frames:
        if d != prev:
            slots.append([int((t - t0).total_seconds() // 60), d])
            prev = d
    fws = sorted(x[3] for x in frames)
    return {"start": t0.strftime("%H:%M"),
            "span": max(60, int((frames[-1][0] - t0).total_seconds() // 60) + 1),
            "f": filters, "p": pts, "slots": slots,
            "med": int(round(fws[len(fws) // 2] * 100)),
            "last": [int(round(frames[-1][3] * 100)), frames[-1][2]]}


def imaging_filters(frames: list, dso: str) -> list:
    """[{"f", "n", "med", "last"}] for *dso*'s frames tonight, in filter order. Pure.

    The big-type imaging pages (2026-10-26, owner: "simpler information while
    imaging"): page 2 is the counts, page 3 the median and last FWHM."""
    mine = [x for x in frames if x[1] == dso]
    by = {}
    for t, _d, f, fw, _n in mine:
        by.setdefault(f, []).append((t, fw))
    order = [f for f in FILTER_ORDER if f in by] + sorted(set(by) - set(FILTER_ORDER))
    out = []
    for f in order:
        fws = sorted(fw for _t, fw in by[f])
        out.append({"f": f, "n": len(by[f]), "med": round(fws[len(fws) // 2], 2),
                    "last": round(max(by[f])[1], 2)})
    return out


def page_target(live: Optional[dict], frames: list) -> Optional[str]:
    """The target the counts and FWHM pages describe: the one being imaged, else
    the last one imaged in the most recent night with frames. Pure."""
    if live:
        return live["dso"]
    return max(frames)[1] if frames else None


def night_summary(frames: list, night: str) -> Optional[dict]:
    """Per target: frames per filter and median FWHM; plus the night's sharpest frame. Pure."""
    if not frames:
        return None
    targets = []
    for dso in dict.fromkeys(x[1] for x in frames):             # running order
        mine = [x for x in frames if x[1] == dso]
        counts = {}
        for x in mine:
            counts[x[2]] = counts.get(x[2], 0) + 1
        fws = sorted(x[3] for x in mine)
        targets.append({"dso": dso, "n": counts, "fwhm": round(fws[len(fws) // 2], 2)})
    best = min(frames, key=lambda x: x[3])
    return {"night": night, "total": len(frames), "targets": targets[:5],
            "best": {"fwhm": round(best[3], 2), "dso": best[1], "filter": best[2],
                     "at": best[0].strftime("%H:%M")}}


_stats_cache: dict = {}


def _rows(stats: Path) -> list:
    """frame_stats.json rows, cached on the file's mtime."""
    try:
        mtime = stats.stat().st_mtime
    except OSError:
        return []
    hit = _stats_cache.get(stats)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        d = json.loads(stats.read_text())
        rows = list(d.values()) if isinstance(d, dict) else list(d)
    except (OSError, ValueError):
        rows = []
    _stats_cache[stats] = (mtime, rows)
    return rows


def read_night(cfg: dict, now: datetime):
    """(night, frames) for the night under way, or the last night that has frames."""
    root = Path(cfg["nina"]["image_dir"])
    for back in (0, 1, 2):
        night = (now - timedelta(hours=12) - timedelta(days=back)).strftime("%Y-%m-%d")
        dsos = {p.parent.parent.parent.name for p in root.glob("*/*/%s/LIGHT" % night)}
        if dsos:
            frames = night_frames({d: _rows(root / d / "frame_stats.json") for d in dsos}, night)
            if frames:
                return night, frames
    return None, []


# The newest frame as a 240 x 160 picture: the centre third of the field
# (targets are centred), stretched on its own sky. Baseline JPEG, which is
# what the ESP32's decoder reads. Rendered once per new frame.
THUMB_W, THUMB_H = 240, 160
_thumb = {"path": None, "jpeg": None}


def thumbnail(fits_path: Path) -> Optional[bytes]:
    if _thumb["path"] == fits_path:
        return _thumb["jpeg"]
    try:
        import io
        import numpy as np
        from astropy.io import fits
        from PIL import Image
        with fits.open(fits_path, memmap=True, do_not_scale_image_data=True) as h:
            hdr, data = h[0].header, h[0].data
            ny, nx = data.shape
            cw, ch = nx // 3, ny // 3
            x0, y0 = (nx - cw) // 2, (ny - ch) // 2
            step = max(1, cw // (THUMB_W * 2))
            a = (np.asarray(data[y0:y0 + ch:step, x0:x0 + cw:step], np.float32)
                 * float(hdr.get("BSCALE", 1.0)) + float(hdr.get("BZERO", 0.0)))
        med = float(np.median(a))
        sig = 1.4826 * float(np.median(np.abs(a - med))) or 1.0
        v = np.clip((a - (med - 1.5 * sig)) / (40.0 * sig), 0, 1)
        v = np.arcsinh(v * 12.0) / np.arcsinh(12.0)
        im = Image.fromarray((v * 255).astype(np.uint8)).resize((THUMB_W, THUMB_H), Image.LANCZOS)
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=80, progressive=False)
        _thumb.update(path=fits_path, jpeg=buf.getvalue())
        return _thumb["jpeg"]
    except Exception:  # noqa: BLE001 -- no picture is a normal answer
        _logger.debug("dash thumbnail failed for %s", fits_path, exc_info=True)
        return None


def newest_frame(cfg: dict) -> Optional[dict]:
    """{"path", "dso", "filter", "fwhm", "id"} of the newest LIGHT frame, or None."""
    try:
        root = Path(cfg["nina"]["image_dir"])
        last = json.loads((root / "frame_ticker.json").read_text()).get("last_frame") or {}
        p = Path(last["path"])
        if not p.exists():
            return None
        dso = p.relative_to(root).parts[0].lower()
        m = _STAMP.search(p.name)
        return {"path": p, "dso": dso, "filter": last.get("filter") or "?",
                "fwhm": last.get("fwhm_arcsec"),
                "at": m.group(1)[11:16].replace("-", ":") if m else "",
                "id": p.stem[-24:]}
    except Exception:  # noqa: BLE001
        return None


# The sky camera's clarity (2026-10-25): plate-solve matches over the catalogue
# stars in its field, as a fraction of a clear sky -- the dusk check's reading
# (sentry/dusk_check, clear sky = 0.75), but from the newest 5-minute frame
# only. Moonlight only ever lowers it, so a moonlit low reading is not cloud.
SKY_LOG = ROOT / "local" / "sky_log.jsonl"
SKY_MAX_AGE_MIN = 15
# Since 2026-10-31 the display shows the SAME number as the site: the sky
# monitor's seen_pct, the completeness table's rows 2 to 5 added up (owner:
# "make its number the same as the web site"; the Core2 said 91 % while the
# site said 46 %). The old index (matches to V 6 over the V 5 stars in the
# frame, over 0.75) is kept only for rows written before that field existed.
# Its 65 / 20 bands scale by tonight's pair (91 index, 46 fraction) to about
# 33 / 10; provisional until a moon-free clear night sets them.
SKY_GOOD_PCT = 35
SKY_POOR_PCT = 10


def sky_label(row: Optional[dict], now_utc: datetime, in_field: Optional[int],
              clear: float, moonlit: bool) -> Optional[dict]:
    """{"v", "c", "moon"} for the status page, or None when there is nothing to say. Pure.

    g at 65% of a clear sky or more, a below it, x (grey) under 20%: cloud is
    worth a look, never an alarm. Under a bright moon the reading cannot tell
    cloud from moonlight (10-24, a clear night, read 35-67%), so it is shown
    in neutral w with the moon named rather than amber half of every month."""
    if not row:
        return None
    try:
        t = datetime.fromisoformat(row.get("captured") or row["generated"])
    except (KeyError, ValueError):
        return None
    if t.tzinfo is None:
        from datetime import timezone
        t = t.replace(tzinfo=timezone.utc)
    if (now_utc - t).total_seconds() > SKY_MAX_AGE_MIN * 60:
        return {"v": "no sky cam", "c": "x", "moon": False}
    if not row.get("night"):
        return {"v": "day", "c": "x", "moon": False}
    if row.get("seen_pct") is not None:
        pct = int(row["seen_pct"])
        c = "w" if moonlit else ("g" if pct >= SKY_GOOD_PCT else ("x" if pct < SKY_POOR_PCT else "a"))
        return {"v": "%d%%" % pct, "c": c, "moon": moonlit}
    if row.get("solve_matches") is None or not in_field:
        return {"v": "?", "c": "a", "moon": moonlit}
    pct = int(round(100 * row["solve_matches"] / in_field / clear))
    c = "w" if moonlit else ("g" if pct >= 65 else ("x" if pct < 20 else "a"))
    return {"v": "%d%%" % pct, "c": c, "moon": moonlit}


_sky_inputs = {"key": None, "val": (None, 0.75, False)}


def read_sky() -> Optional[dict]:
    """sky_label() for the newest sky-camera frame.

    The catalogue count and the moon cost astropy work, so they are worked out
    once per frame; the label (and its age check) is recomputed every call."""
    from datetime import timezone
    try:
        with open(SKY_LOG, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 4096))
            row = json.loads(fh.read().decode("utf-8", "replace").strip().splitlines()[-1])
    except (OSError, ValueError, IndexError):
        return None
    key = row.get("generated")
    if _sky_inputs["key"] != key:
        in_field, clear, moonlit = None, 0.75, False
        try:
            if row.get("night") and row.get("solve_matches") is not None:
                from sentry import dusk_check, plate_solve
                from scripts.sky_transparency_report import in_field as _in_field
                st = dusk_check._settings()
                clear = float(st["dusk_clear_transparency"])
                t = datetime.fromisoformat(row.get("captured") or row["generated"])
                sol = plate_solve.load()
                in_field = _in_field(sol, t) if sol is not None else None
                malt, mill = dusk_check.moon_at(t)
                moonlit = bool(malt > 0 and mill >= float(st["dusk_moon_max_illum"]))
        except Exception:  # noqa: BLE001 -- the sky line is optional
            _logger.debug("dash sky reading failed", exc_info=True)
        _sky_inputs.update(key=key, val=(in_field, clear, moonlit))
    in_field, clear, moonlit = _sky_inputs["val"]
    return sky_label(row, datetime.now(timezone.utc), in_field, clear, moonlit)


_sky_pct_cache: dict = {}      # {sky_log "generated": percent of a clear sky}


def sky_night_summary(pcts: list, moon_now: bool) -> Optional[dict]:
    """{"med", "last", "n", "moon"} from tonight's readings (oldest first). Pure.

    The fourth imaging page (owner 2026-10-27): the sky camera's stars as a
    share of a clear sky, tonight's median and the newest reading."""
    if not pcts:
        return None
    s = sorted(pcts)
    return {"med": s[len(s) // 2], "last": pcts[-1], "n": len(pcts), "moon": bool(moon_now)}


def in_night(local: datetime, evening) -> bool:
    """True for a local time between noon on *evening* and noon the next day. Pure.

    2026-10-28: the night's sky readings were chosen by dusk_check's
    evening_frames, which keeps only readings DATED that evening -- right for
    dusk, wrong for a whole night: after midnight nothing new qualified and the
    page sat at 22% / 25% while the camera read 36%."""
    from datetime import time as _time
    start = datetime.combine(evening, _time(12, 0))
    return start <= local.replace(tzinfo=None) < start + timedelta(days=1)


def night_sky_frames(evening) -> list:
    """[(utc time, row)] of the sky camera's night readings with a solve, for the whole night."""
    from datetime import timezone
    from sentry import dusk_check
    tz = dusk_check._tz()
    out = []
    with open(SKY_LOG, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not r.get("night") or r.get("solve_matches") is None:
                continue
            t = datetime.fromisoformat(r.get("captured") or r["generated"])
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            if in_night(t.astimezone(tz), evening):
                out.append((t.astimezone(timezone.utc), r))
    return sorted(out, key=lambda p: p[0])


def read_sky_night(now: datetime) -> Optional[dict]:
    """sky_night_summary() over tonight's sky-camera frames (dusk_check's evening window).

    Each frame's percent costs a catalogue count, so it is worked out once and
    cached on the frame's "generated" stamp; a poll only adds the new ones."""
    try:
        from datetime import date as _date
        from sentry import dusk_check, plate_solve
        from scripts.sky_transparency_report import in_field
        evening = (now - timedelta(hours=12)).date()
        frames = night_sky_frames(_date(evening.year, evening.month, evening.day))
        sol = None
        clear = float(dusk_check._settings()["dusk_clear_transparency"])
        pcts = []
        # One scale per night: once the monitor writes seen_pct (the site's
        # number), the night's median and newest come from those rows only.
        if any(r.get("seen_pct") is not None for _t, r in frames):
            frames = [(t, r) for t, r in frames if r.get("seen_pct") is not None]
        for t, r in frames:
            key = r.get("generated")
            if r.get("seen_pct") is not None:
                _sky_pct_cache[key] = int(r["seen_pct"])
            if key not in _sky_pct_cache:
                if sol is None:
                    sol = plate_solve.load()
                    if sol is None:
                        return None
                n = in_field(sol, t)
                _sky_pct_cache[key] = int(round(100 * r["solve_matches"] / n / clear)) if n else None
            if _sky_pct_cache[key] is not None:
                pcts.append(_sky_pct_cache[key])
        last = read_sky() or {}
        return sky_night_summary(pcts, bool(last.get("moon")))
    except Exception:  # noqa: BLE001 -- the page is optional
        _logger.debug("dash sky night failed", exc_info=True)
        return None


def dew_page(env: Optional[dict]) -> Optional[dict]:
    """{"m", "rh", "t", "c"} for the dew page from a Pegasus reading, in °F. Pure."""
    from hardware_control.dew import dew_color, dew_margin_c
    if not env:
        return None
    m = dew_margin_c(env.get("temperature_c"), env.get("humidity"))
    if m is None:
        return None
    return {"m": round(m * 1.8), "rh": round(env["humidity"]), "t": round(env["temperature_f"]),
            "c": dew_color(m)}


def read_dew() -> Optional[dict]:
    """The observatory's dew margin from the Pegasus sensor, or None (Unity down)."""
    try:
        from hardware_control.pegasus import get_temperature_humidity
        return dew_page(get_temperature_humidity())
    except Exception:  # noqa: BLE001 -- the page is optional
        _logger.debug("dash dew reading failed", exc_info=True)
        return None


# The twilight page (2026-11-14): the next astronomical (sun at -18 deg) dawn
# while it is dark, the next astronomical dusk otherwise. Shown always, imaging
# or not (owner).
ASTRO_DEPRESSION = 18.0


def next_twilight(now: datetime, lat: float, lon: float, tz: str) -> Optional[dict]:
    """{"k": "dawn"|"dusk", "at": "HH:MM", "s": seconds to it}: the first
    astronomical dawn or dusk after `now` (tz-aware, or naive local). Pure."""
    from zoneinfo import ZoneInfo
    from astral import Observer
    from astral.sun import dawn, dusk
    zone = ZoneInfo(tz)
    now = now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
    obs = Observer(latitude=lat, longitude=lon)
    events = []
    for d in range(3):
        day = (now + timedelta(days=d)).date()
        for kind, fn in (("dawn", dawn), ("dusk", dusk)):
            try:
                events.append((fn(obs, date=day, tzinfo=zone, depression=ASTRO_DEPRESSION), kind))
            except ValueError:                      # the sun never reaches -18 that day
                pass
    for at, kind in sorted(events):
        if at > now:
            return {"k": kind, "at": at.strftime("%H:%M"), "s": int((at - now).total_seconds())}
    return None


def night_window(now: datetime, lat: float, lon: float, tz: str) -> Optional[tuple]:
    """(astronomical dusk, dawn), tz-aware, of the night in progress, or of
    tonight once this morning's dawn has passed. Pure."""
    from zoneinfo import ZoneInfo
    from astral import Observer
    from astral.sun import dawn, dusk
    zone = ZoneInfo(tz)
    now = now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
    obs = Observer(latitude=lat, longitude=lon)
    try:
        today = now.date()
        if now < dawn(obs, date=today, tzinfo=zone, depression=ASTRO_DEPRESSION):
            return (dusk(obs, date=today - timedelta(days=1), tzinfo=zone, depression=ASTRO_DEPRESSION),
                    dawn(obs, date=today, tzinfo=zone, depression=ASTRO_DEPRESSION))
        return (dusk(obs, date=today, tzinfo=zone, depression=ASTRO_DEPRESSION),
                dawn(obs, date=today + timedelta(days=1), tzinfo=zone, depression=ASTRO_DEPRESSION))
    except ValueError:                              # no astronomical night
        return None


# The cloud page (2026-11-15, owner): the night's planning hours, each with the
# NWS sky cover the planner uses (Open-Meteo's best match where NWS is silent),
# judged at the planner's limit, and marked "split" where the other models do
# not back that verdict: fewer than 2 in 3 of all the sources on its side
# (2026-11-14/15 00-02 h: NWS, ECMWF and GEM clear; HRRR, ICON and NBM cloudy).
# HRRR, GFS and best_match come back identical from Open-Meteo, so best_match
# stands for all three.
CLOUD_MODELS = ("best_match", "ecmwf_ifs025", "icon_seamless", "gem_seamless", "ncep_nbm_conus")
SPLIT_AGREE = 2 / 3


def cloud_strip(hours: list, nws: dict, models: dict, limit: float, now: datetime) -> Optional[dict]:
    """{"lim", "h": [{"h": hour, "c": %, "x": split, "now": bool}], "clear": "02-05"}.

    *hours* are tz-aware local hour starts; *nws* {UTC hour: %}; *models*
    {model: {local "YYYY-mm-ddTHH:00": %}}. An hour no source answers is
    left out. "clear" is the longest run of hours at or under the limit. Pure."""
    from datetime import timezone as _tz
    rows = []
    for h in hours:
        key = h.strftime("%Y-%m-%dT%H:00")
        others = [m[key] for m in models.values() if m.get(key) is not None]
        c = nws.get(h.astimezone(_tz.utc).replace(minute=0, second=0, microsecond=0))
        if c is None:
            c = (models.get("best_match") or {}).get(key)
        if c is None:
            continue
        votes = [c] + others
        same = sum((v <= limit) == (c <= limit) for v in votes)
        rows.append({"h": h.hour, "c": int(round(c)), "x": len(votes) > 1 and same / len(votes) < SPLIT_AGREE,
                     "now": h <= now < h + timedelta(hours=1)})
    if not rows:
        return None
    best = (0, 0)                                   # [start, end) of the longest clear run
    start = None
    for i, r in enumerate(rows + [None]):
        if r is not None and r["c"] <= limit:
            start = i if start is None else start
        elif start is not None:
            if i - start > best[1] - best[0]:
                best = (start, i)
            start = None
    clear = ("%02d-%02d" % (rows[best[0]]["h"], (rows[best[1] - 1]["h"] + 1) % 24)
             if best[1] > best[0] else "")
    return {"lim": int(limit), "h": rows, "clear": clear}


_cloud_cache: dict = {}
CLOUD_CACHE_S = 30 * 60


def _open_meteo_models(lat: float, lon: float, tz: str) -> dict:
    """{model: {local hour key: cloud %}} from Open-Meteo, cached 30 min."""
    import time
    import requests
    hit = _cloud_cache.get("om")
    if hit and time.monotonic() - hit[0] < CLOUD_CACHE_S:
        return hit[1]
    r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=10, params={
        "latitude": lat, "longitude": lon, "hourly": "cloud_cover", "timezone": tz,
        "models": ",".join(CLOUD_MODELS), "forecast_days": 2, "past_days": 1})
    r.raise_for_status()
    hourly = r.json()["hourly"]
    out = {}
    for m in CLOUD_MODELS:
        vals = hourly.get("cloud_cover_" + m)
        if vals:
            out[m] = {t: v for t, v in zip(hourly["time"], vals) if v is not None}
    _cloud_cache["om"] = (time.monotonic(), out)
    return out


def read_clouds(cfg: dict, now: datetime) -> Optional[dict]:
    try:
        from zoneinfo import ZoneInfo
        from control.slot_plan import dark_hour_grid
        from iris_astronomy import weather
        loc = cfg["location"]
        lat, lon, tz = float(loc["latitude"]), float(loc["longitude"]), loc["timezone"]
        win = night_window(now, lat, lon, tz)
        if win is None:
            return None
        hours = dark_hour_grid(*win)
        try:
            nws = weather.get_nws_sky_cover(lat, lon)[1]
        except Exception:  # noqa: BLE001 -- Open-Meteo alone is still a strip
            _logger.debug("dash: NWS sky cover failed", exc_info=True)
            nws = {}
        try:
            models = _open_meteo_models(lat, lon, tz)
        except Exception:  # noqa: BLE001
            _logger.debug("dash: Open-Meteo models failed", exc_info=True)
            models = {}
        limit = float((cfg.get("weather") or {}).get("max_cloud_pct", 40))
        local = now.replace(tzinfo=ZoneInfo(tz)) if now.tzinfo is None else now
        return cloud_strip(hours, nws, models, limit, local)
    except Exception:  # noqa: BLE001 -- no page is a normal answer
        _logger.debug("dash clouds failed", exc_info=True)
        return None


# The seeing page (2026-11-25, owner: "the current seeing wind speed"): the
# wind at the level that predicts this site's seeing (weather.SEEING_LEVEL_HPA,
# 850 hPa, not the jet) for the hour under way, the advisor's label for it,
# and the night's worst hour, which is the number the filter advisor plans
# the detail channel by (filter_advisor.tonight_conditions).
SEEING_COLOR = {"good": "g", "fair": "a", "poor": "r", "bad": "r"}
_seeing_cache: dict = {}


def seeing_page(times: list, winds: list, now_key: str, night_keys=()) -> Optional[dict]:
    """{"w": km/h now, "s": label, "c": color, "mx": the night's worst km/h or None}.

    *times* are Open-Meteo's local "YYYY-mm-ddTHH:00" keys parallel to *winds*;
    *now_key* is the hour under way, *night_keys* tonight's dark hours. No wind
    for the hour under way is no page. Pure."""
    from iris_astronomy.weather import seeing_from_wind
    by = {t: w for t, w in zip(times, winds) if w is not None}
    w = by.get(now_key)
    if w is None:
        return None
    night = [by[k] for k in night_keys if k in by]
    label = seeing_from_wind(w)
    return {"w": int(round(w)), "s": label, "c": SEEING_COLOR.get(label, "x"),
            "mx": int(round(max(night))) if night else None}


def _open_meteo_seeing(lat: float, lon: float, tz: str) -> tuple:
    """(local hour keys, km/h at SEEING_LEVEL_HPA) from Open-Meteo, cached 30 min."""
    import time
    import requests
    from iris_astronomy.weather import SEEING_LEVEL_HPA
    hit = _seeing_cache.get("om")
    if hit and time.monotonic() - hit[0] < CLOUD_CACHE_S:
        return hit[1]
    field = "wind_speed_%dhPa" % SEEING_LEVEL_HPA
    r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=10, params={
        "latitude": lat, "longitude": lon, "hourly": field, "timezone": tz, "forecast_days": 2})
    r.raise_for_status()
    hourly = r.json()["hourly"]
    out = (list(hourly["time"]), list(hourly[field]))
    _seeing_cache["om"] = (time.monotonic(), out)
    return out


def read_seeing(cfg: dict, now: datetime) -> Optional[dict]:
    try:
        from zoneinfo import ZoneInfo
        from control.slot_plan import dark_hour_grid
        loc = cfg["location"]
        lat, lon, tz = float(loc["latitude"]), float(loc["longitude"]), loc["timezone"]
        times, winds = _open_meteo_seeing(lat, lon, tz)
        local = now.replace(tzinfo=ZoneInfo(tz)) if now.tzinfo is None else now
        win = night_window(now, lat, lon, tz)
        keys = [h.strftime("%Y-%m-%dT%H:00") for h in dark_hour_grid(*win)] if win else []
        return seeing_page(times, winds, local.strftime("%Y-%m-%dT%H:00"), keys)
    except Exception:  # noqa: BLE001 -- no page is a normal answer
        _logger.debug("dash seeing failed", exc_info=True)
        return None


def read_twilight(cfg: dict, now: datetime) -> Optional[dict]:
    try:
        loc = cfg["location"]
        return next_twilight(now, float(loc["latitude"]), float(loc["longitude"]), loc["timezone"])
    except Exception:  # noqa: BLE001 -- no page is a normal answer
        _logger.debug("dash twilight failed", exc_info=True)
        return None


# ------------------------------------------------ the aircraft passing over

# While nothing is imaging the display gets one more page: the aircraft
# passing over the roof (owner, 2026-12-27), the same pass control/overhead
# logs in the chat. The feed is asked from here at most every display_poll_s
# (the display polls every 30 s), with short timeouts, because this runs
# inside the display's own request; a feed outage is no page.
AIR_TIMEOUT_S = 4.0
_AIR_CACHE = {"at": None, "page": None, "last": None}
AIR_TALLY_S = 3600.0          # the tally page counts the passes of the last hour
AIR_WATCH_GAP_S = 300.0       # a longer silence (imaging, a restart, a dead feed) restarts the watch
AIR_FAIL_BACKOFF_S = 300.0    # a feed that refused or did not answer is left alone this long
_AIR_ROUTES: dict = {}


def air_page(rec: dict, route: Optional[dict] = None) -> dict:
    """The display's page for one pass (a control/overhead.passes record). Pure.

    Short fields, already worded: the sketch only places them. "s" is the
    seconds to the closest approach (negative once it is past), "km" that
    closest distance, "el" how far up it stands now and "side" where."""
    from control import overhead
    cs, who = overhead.carrier(rec.get("flight"), rec.get("reg"))
    if route and route.get("airline"):
        who = route["airline"]
    route = route or {}
    t = rec.get("t_min_s")
    emergency = rec.get("emergency") not in (None, "", "none")
    return {"id": rec.get("hex") or cs,
            "cs": cs[:8], "who": (who or "")[:24],
            "ty": overhead.type_name(rec.get("type"))[:24],
            "o": route.get("origin"), "d": route.get("destination"),
            "oc": route.get("origin_city"), "dc": route.get("destination_city"),
            "alt": int(round(rec["alt_ft"], -2)),
            "kt": int(round(rec["gs_kt"])) if rec.get("gs_kt") else None,
            "hd": overhead.compass(rec["track"]) if rec.get("track") is not None else None,
            "el": int(round(rec["elevation_deg"])),
            "side": overhead.compass(rec["bearing_from_site"]),
            "km": round(float(rec["d_min_km"]), 1),
            "s": int(round(t)) if t is not None else None,
            "em": str(rec.get("squawk") or "EMERG") if emergency else None}


def read_air(cfg: dict, live: Optional[dict], now_ts: Optional[float] = None, get=None,
             route_get=None, cache: Optional[dict] = None, routes: Optional[dict] = None) -> Optional[dict]:
    """The nearest pass over the roof as a page, or None: while imaging (the
    feed is not even asked), with the page switched off, or before any pass
    has been seen. Never raises.

    The last aircraft stays (owner, 2026-12-27): with nothing passing, or the
    feed silent, the page is the last pass again with "past" set and "at" the
    clock time it was last seen passing, until the next one replaces it. It
    is kept in memory only: a server restart starts with no page."""
    if live is not None:
        return None
    cache = _AIR_CACHE if cache is None else cache
    routes = _AIR_ROUTES if routes is None else routes
    try:
        from control import overhead
        s = overhead.settings(cfg)
        if not (s["enabled"] and s["display"]):
            return None
        now_ts = time.time() if now_ts is None else float(now_ts)
        if cache.get("at") is not None and 0 <= now_ts - cache["at"] < s["display_poll_s"]:
            return cache.get("page")
        if cache.get("failed") is not None and 0 <= now_ts - cache["failed"] < AIR_FAIL_BACKOFF_S:
            return cache.get("page")
        try:
            ac = overhead.fetch(s["lat"], s["lon"], s["query_nm"], timeout=AIR_TIMEOUT_S,
                                source=s["source"], get=get, strict=True)
            cache["failed"] = None
        except Exception:  # noqa: BLE001 -- a silent feed is not an empty sky: nothing is counted
            _logger.debug("dash overhead: the feed did not answer", exc_info=True)
            cache["failed"] = now_ts
            page = dict(cache["last"], past=True) if cache.get("last") else None
            cache["at"], cache["page"] = now_ts, page
            return page
        recs = overhead.passes(ac, s["lat"], s["lon"], s["radius_km"], s["horizon_s"])
        _note_passes(cache, recs, now_ts)
        page = None
        if recs:
            rec = recs[0]                                   # the closest approach of them
            route = (overhead.believable(
                         overhead.route_for(rec["flight"], routes, now_ts, get=route_get,
                                            source=s["route_source"], timeout=AIR_TIMEOUT_S),
                         s["lat"], s["lon"])
                     if s["routes"] else None)
            page = air_page(rec, route)
            if len(routes) > 200:
                kept = overhead.prune_routes(routes, now_ts)
                routes.clear()
                routes.update(kept)
        if page is not None:
            cache["last"] = dict(page, at=datetime.fromtimestamp(now_ts).strftime("%H:%M"))
        elif cache.get("last"):
            page = dict(cache["last"], past=True)
        cache["at"], cache["page"] = now_ts, page
        return page
    except Exception:  # noqa: BLE001 -- no page is a normal answer
        _logger.debug("dash overhead failed", exc_info=True)
        return None


def _note_passes(cache: dict, recs: list, now_ts: float) -> None:
    """Every aircraft passing at this answer of the feed, by id with the time
    it was last seen passing; the watch restarts after a silence, so the
    tally can say how much of the hour it really covers."""
    prev = cache.get("asked")
    if prev is None or now_ts - prev > AIR_WATCH_GAP_S:
        cache["watch_from"] = now_ts
    cache["asked"] = now_ts
    seen = cache.setdefault("seen", {})
    for rec in recs:
        key = rec.get("hex") or (rec.get("flight") or "").strip() or rec.get("reg")
        if key:
            seen[key] = now_ts
            cache["last_pass"] = now_ts
    for key in [k for k, t in seen.items() if now_ts - t > AIR_TALLY_S]:
        del seen[key]


def air_tally(live: Optional[dict], now_ts: Optional[float] = None, cache: Optional[dict] = None) -> Optional[dict]:
    """The display's tally page (owner, 2026-12-28): how many aircraft passed
    over the roof in the last hour and when the last one did. "n" counts
    distinct aircraft, "at" is the last pass's clock time (None before any),
    "min" how many minutes of the hour the display has been watching (the
    feed is only asked while the display polls and nothing is imaging, so
    after a restart or a run the hour is not yet whole). None while imaging,
    before the feed has answered once, and when it has not answered for
    AIR_WATCH_GAP_S: a feed that refuses is not a sky with nothing in it.
    Pure but for the clock."""
    cache = _AIR_CACHE if cache is None else cache
    if live is not None or cache.get("asked") is None:
        return None
    now_ts = time.time() if now_ts is None else float(now_ts)
    if now_ts - cache["asked"] > AIR_WATCH_GAP_S:
        return None
    seen = cache.get("seen") or {}
    last = cache.get("last_pass")
    watched = min(AIR_TALLY_S, now_ts - cache.get("watch_from", now_ts))
    return {"n": sum(1 for t in seen.values() if now_ts - t <= AIR_TALLY_S),
            "at": datetime.fromtimestamp(last).strftime("%H:%M") if last else None,
            "min": int(watched // 60)}


def build(cfg: dict) -> dict:
    """Gather everything and summarize. Blocking: call it off the event loop."""
    from iris import client as conductor
    try:
        plan_text = json.loads(NIGHT_STATUS.read_text()).get("summary", "")
    except (OSError, ValueError):
        plan_text = ""
    try:
        drive = Path(cfg["nina"]["image_dir"]).drive or "C:"
        disk_gb = shutil.disk_usage(drive + "\\").free / 1024 ** 3
    except Exception:  # noqa: BLE001
        disk_gb = None
    now = datetime.now()
    # The night's date is yesterday before noon, as get_scheduler_state reads it,
    # so at 02:00 the display still shows the plan that started the night.
    night_of = (now - timedelta(hours=12)).strftime("%Y-%m-%d")
    live = read_live(cfg)
    try:
        timeline = json.load(open(ROOT / "local" / "sequence_timeline.json",
                                  encoding="utf-8"))
    except Exception:  # noqa: BLE001 -- no timeline: the plan's own times
        timeline = None
    out = summarize(now, read_roof(), read_scope(), conductor.state(2.0),
                    conductor.get_plan(night_of, 3.0), plan_text, live, disk_gb,
                    timeline=timeline)
    apply_rain_flash(out, read_raining(cfg, now.timestamp()))
    night, frames = read_night(cfg, now)
    out["fwhm"] = fwhm_series(frames)
    # While imaging, the display switches to three big-type pages: the time
    # and temperature, then the target's counts per filter, then its median
    # and last FWHM per filter (owner, 2026-10-26). "sec" lets the display
    # tick its own clock between polls.
    out["sec"] = now.hour * 3600 + now.minute * 60 + now.second
    # Since 2026-10-29 the same pages day and night (owner: "no difference
    # between imaging and non imaging hours"): outside imaging they show the
    # last target of the most recent night. "live" says which it is.
    dso = page_target(live, frames)
    out["im"] = {"dso": dso or "", "filters": imaging_filters(frames, dso) if dso else [],
                 "sky": read_sky_night(now), "live": live is not None}
    # Dimming follows the dark, not imaging, now that the pages do not change.
    try:
        from iris_astronomy import sun
        out["dark"] = sun.get_sun_angle() < 0
    except Exception:  # noqa: BLE001 -- unknown: the display keeps its normal level
        out["dark"] = None
    try:
        from cmd_processing.web_server import _read_outside_temp_f
        out["temp_f"] = _read_outside_temp_f()
    except Exception:  # noqa: BLE001 -- no temperature is a normal answer
        out["temp_f"] = None
    # The summary is for the morning after: shown while nothing is imaging.
    out["summary"] = night_summary(frames, night) if live is None else None
    f = newest_frame(cfg)
    out["img"] = ({k: f[k] for k in ("id", "dso", "filter", "fwhm", "at")} if f else None)
    out["sky"] = read_sky()
    out["dew"] = read_dew()
    out["tw"] = read_twilight(cfg, now)
    out["cl"] = read_clouds(cfg, now)
    out["se"] = read_seeing(cfg, now)
    out["air"] = read_air(cfg, live)
    out["airs"] = air_tally(live)
    # The sky camera's newest frame (?part=view); the display fetches the
    # picture only when this id changes.
    out["view"] = sky_view_info(view_frame(newest_sky_frame(_capture_dir(cfg)), read_seen())[0])
    out["fw"] = firmware_info()
    return out



# Over-the-air firmware (2026-10-26): scripts/core2_publish.py compiles and
# signs it; the Core2 compares "fw"["v"] with its own build and fetches
# ?part=firmware when they differ, booting it only if the HMAC matches.
FW_MANIFEST = ROOT / "local" / "core2_fw" / "manifest.json"
FW_BINARY = ROOT / "local" / "core2_fw" / "firmware.bin"


def firmware_info(manifest: Path = FW_MANIFEST) -> Optional[dict]:
    """{"v", "size", "hmac"} of the published firmware, or None when nothing is published."""
    try:
        m = json.loads(manifest.read_text())
        return {k: m[k] for k in ("v", "size", "hmac")}
    except (OSError, ValueError, KeyError):
        return None


# The build the Core2 last said it runs (it adds ?fw=<version> to every poll).
RUNNING = {"v": None, "at": None}


def note_running(version: str, now: Optional[datetime] = None) -> None:
    """Remember the display's reported build; anything odd is cut short, not trusted."""
    import re
    v = re.sub(r"[^A-Za-z0-9._+-]", "", str(version))[:48]
    if v:
        RUNNING.update(v=v, at=now or datetime.now())


def firmware_status(published: Optional[dict], running: dict, now: datetime) -> str:
    """The `core2 status` line: published vs running, and how long since it was heard. Pure."""
    pub = published["v"] if published else None
    run, at = running.get("v"), running.get("at")
    if run is None:
        heard = "not heard from since the chat server started"
    else:
        mins = int((now - at).total_seconds() // 60)
        heard = "running %s (heard %s)" % (run, "just now" if mins < 1 else "%d min ago" % mins)
    if pub is None:
        return "core2: nothing published; %s" % heard
    state = ("up to date" if run == pub else "update pending" if run else "unknown")
    return "core2: published %s; %s -- %s" % (pub, heard, state)


def firmware(binary: Path = FW_BINARY) -> Optional[bytes]:
    try:
        return binary.read_bytes()
    except OSError:
        return None


# The sky camera's newest frame as a page of its own (owner 2026-10-29). The
# square under the burnt-in timestamp band, centred on the frame, 240 x 240,
# each frame stretched on its own levels: the raw night frame is near black at
# this size, and stretched it shows cloud, moon glow and the brighter stars.
VIEW_PX = 240
VIEW_TOP = 140                     # below the camera's timestamp band
VIEW_MIN_RANGE = 60.0              # 8-bit levels: the stretch never spans fewer
VIEW_GAMMA = 0.85                  # 0.7 lifted the sky grain; 1.0 hid faint stars
_view = {"path": None, "jpeg": None}


def newest_sky_frame(capture_dir: Path) -> Optional[Path]:
    """The newest sky-camera frame, in the capture dir or its keep/ (bursts move there)."""
    names = []
    for d in (capture_dir, capture_dir / "keep"):
        try:
            names += [(n, d) for n in os.listdir(d) if n.startswith("sky_") and n.endswith("Z.jpg")]
        except OSError:
            pass
    if not names:
        return None
    n, d = max(names)                  # sky_YYYYmmddTHHMMSSZ sorts by time
    return d / n


def sky_view_info(path: Optional[Path]) -> Optional[dict]:
    """{"id", "at"} for the payload: the frame's stamp and its local HH:MM. Pure."""
    if path is None:
        return None
    m = re.match(r"sky_(\d{8}T\d{6})Z\.jpg$", path.name)
    if not m:
        return None
    from datetime import timezone
    t = datetime.strptime(m.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc).astimezone()
    return {"id": m.group(1), "at": t.strftime("%H:%M")}


def view_jpeg(path: Path) -> Optional[bytes]:
    if _view["path"] == path:
        return _view["jpeg"]
    try:
        import io
        import numpy as np
        from PIL import Image
        from PIL import ImageFilter
        im = Image.open(path).convert("RGB")
        w, h = im.size
        s = h - VIEW_TOP
        # Quiet, not sharp (owner 2026-10-31: "pretty noisy"). A 3 px median
        # takes the camera JPEG's speckle off before the 6x reduction, the
        # reduction averages (BOX to 4x, then Lanczos) instead of resampling
        # the noise, and black sits AT the sky's median rather than two
        # sigma below it, so the sky noise falls below black instead of
        # showing as grey grain. Stars and the moon's glow are far above.
        c = (im.crop((w // 2 - s // 2, VIEW_TOP, w // 2 + s // 2, h)).filter(ImageFilter.MedianFilter(3))
             .resize((VIEW_PX * 4, VIEW_PX * 4), Image.BOX).resize((VIEW_PX, VIEW_PX), Image.LANCZOS))
        a = np.asarray(c).astype(np.float32)
        lum = a.mean(2)
        lo, hi = float(np.median(lum)), float(np.percentile(lum, 99.7))
        # A featureless frame (an even moonlit sky, 2026-10-29: 19 levels from
        # the sky to the 99.7th percentile) must not be stretched 13x into
        # sensor noise. VIEW_MIN_RANGE caps the gain at ~4x; frames with real
        # contrast (cloud, the moon's glow) have more range and are unchanged.
        hi = max(hi, lo + VIEW_MIN_RANGE)
        v = np.clip((a - lo) / (hi - lo), 0, 1) ** VIEW_GAMMA
        buf = io.BytesIO()
        Image.fromarray((v * 255).astype(np.uint8)).save(buf, "JPEG", quality=85, progressive=False)
        _view.update(path=path, jpeg=buf.getvalue())
        return _view["jpeg"]
    except Exception:  # noqa: BLE001 -- no picture is a normal answer
        _logger.debug("dash sky view failed for %s", path, exc_info=True)
        return None


# At night the page is a chart instead (owner 2026-11-04): the catalog stars
# the sky camera actually detected in the frame, black on white inside the
# circle inscribed in the photo's square. Drawn in the frame's own pixels
# through the same crop, so it turns exactly as the camera does and a star
# sits where the photo would show it. Size follows catalog magnitude.
# The stars come from scripts/sky_monitor, which detects and matches every
# night frame anyway (~35 s here); it counts only at night, so a frame with a
# record is a night frame. Detection lags the capture, so at night the page
# shows the newest frame that has its record, at most one frame behind.
SEEN_STARS = ROOT / "local" / "sky_seen_stars.json"
CHART_MAX_LAG_S = 6 * 60
_chart = {"key": None, "jpeg": None}


def _stamp(path: Path) -> Optional[datetime]:
    m = re.match(r"sky_(\d{8}T\d{6})Z\.jpg$", path.name)
    return datetime.strptime(m.group(1), "%Y%m%dT%H%M%S") if m else None


def read_seen() -> Optional[dict]:
    try:
        return json.loads(SEEN_STARS.read_text())
    except (OSError, ValueError):
        return None


def view_frame(newest: Optional[Path], seen: Optional[dict]) -> tuple:
    """(frame, stars or None) the sky page shows. Pure.

    The chart's frame when its record is no more than CHART_MAX_LAG_S behind
    the newest frame (night); else the newest frame as a photo (day)."""
    if newest is None:
        return None, None
    if seen and seen.get("frame"):
        base = newest.parent.parent if newest.parent.name == "keep" else newest.parent
        p = base / seen["frame"]
        if not p.exists():
            p = base / "keep" / seen["frame"]       # bursts move frames there
        a, b = _stamp(p), _stamp(newest)
        if a and b and 0 <= (b - a).total_seconds() <= CHART_MAX_LAG_S:
            return p, seen.get("stars") or []
    return newest, None


def chart_image(xs, ys, mags, w: int = 2560, h: int = 1440):
    """The VIEW_PX square chart of stars given in frame pixels, as a PIL image. Pure."""
    from PIL import Image, ImageDraw
    s = h - VIEW_TOP
    x0, k = w // 2 - s // 2, VIEW_PX / s          # the photo's crop, scaled the same way
    im = Image.new("RGB", (VIEW_PX, VIEW_PX), "white")
    dr = ImageDraw.Draw(im)
    c, r = VIEW_PX / 2, VIEW_PX / 2 - 1
    dr.ellipse((c - r, c - r, c + r, c + r), outline="black")
    for x, y, m in sorted(zip(xs, ys, mags), key=lambda t: -t[2]):
        u, v = (x - x0) * k, (y - VIEW_TOP) * k
        if (u - c) ** 2 + (v - c) ** 2 > (r - 2) ** 2:
            continue
        rad = min(5.0, max(0.8, 0.6 + 0.8 * (5.0 - m)))
        dr.ellipse((u - rad, v - rad, u + rad, v + rad), fill="black")
    return im


def chart_jpeg(path: Path, stars: list) -> Optional[bytes]:
    if _chart["key"] == path.name:
        return _chart["jpeg"]
    try:
        import io
        from PIL import Image
        w, h = Image.open(path).size
        xs, ys, ms = zip(*stars) if stars else ((), (), ())
        buf = io.BytesIO()
        chart_image(xs, ys, ms, w=w, h=h).save(buf, "JPEG", quality=90, progressive=False)
        _chart.update(key=path.name, jpeg=buf.getvalue())
        return _chart["jpeg"]
    except Exception:  # noqa: BLE001 -- the photo is the fallback
        _logger.debug("dash sky chart failed for %s", path, exc_info=True)
        return None


def _capture_dir(cfg: dict) -> Path:
    return ROOT / cfg.get("sky camera", {}).get("capture_dir", "local/sky_frames")


def view(cfg: dict) -> Optional[bytes]:
    """The sky page as a 240 x 240 JPEG (GET /api/dash?part=view): the star
    chart at night, the camera's picture by day or if the chart fails."""
    p, stars = view_frame(newest_sky_frame(_capture_dir(cfg)), read_seen())
    if p is None:
        return None
    return (chart_jpeg(p, stars) if stars is not None else None) or view_jpeg(p)


def image(cfg: dict) -> Optional[bytes]:
    """The newest frame's thumbnail JPEG (GET /api/dash?part=image)."""
    f = newest_frame(cfg)
    return thumbnail(f["path"]) if f else None
