#!/usr/bin/env python3
"""Search every new night for asteroids and keep the record (2026-12-18).

Run by the Spark's morning routine after the render (morning_trigger), or by
hand. A night of a target is searched once it holds MIN_FRAMES broadband
frames over MIN_SPAN_H hours (a 15-minute parallax run is not a search), and
again only if its frame count changed. The search is scripts/asteroid_search;
this script decides which nights, keeps the ledger, and tells the chat.

    asteroid_nightly.py                  # nights of the last 3 days not yet searched
    asteroid_nightly.py --since 30       # reach further back
    asteroid_nightly.py --all            # the whole archive (about 7 min a night)
    asteroid_nightly.py --list           # what would be searched, and stop
    asteroid_nightly.py --report         # the ledger, as text

local/asteroids/ledger.json:
  searched  {"<dso>/<night>": {frames, at, objects, unknown}}
  objects   {"<name>": {known, v, sightings: [{dso, night, mjd, ra, dec,
             rate_arcsec_min, pa_deg, snr, mag}]}}
A known asteroid is filed under JPL's name; one with no counterpart under
"unknown <night> <dso> #n" (known: false), which rings the owner's phone once.
When JPL did not answer, the night's objects are "unchecked ..." (known:
null), nobody is rung, and every later run asks JPL again for that night
without searching it again. Two nights' unknowns are joined (maybe_same_as)
when each one's straight-line motion lands on the other within LINK_TOL: a
suggestion for a second look, not an orbit.
The registered frames (400 MB a night) are deleted after each search.
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WORK = ROOT / "local" / "asteroids"
LEDGER = WORK / "ledger.json"
BROADBAND = ("L", "R", "G", "B")
MIN_FRAMES = 10
MIN_SPAN_H = 1.0
SINCE_DAYS = 3
# Joining two nights' sightings by straight-line motion: the miss allowed is
# LINK_TOL_BASE + LINK_TOL_PER_DAY x days apart (arcsec), out to LINK_MAX_DAYS.
# Set from the known asteroids in the NGC 1055 nights (see link_error).
LINK_MAX_DAYS = 6.0
LINK_TOL_BASE = 30.0
LINK_TOL_PER_DAY = 120.0


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# --------------------------------------------------------------------------- pure

def frame_time_h(name: str):
    """Hours (local, from the file name's own stamp) of a N.I.N.A light, or
    None: 2026-11-15_20-43-27_L_... -> a float that orders a night's frames."""
    try:
        t = dt.datetime.strptime(name[:19], "%Y-%m-%d_%H-%M-%S")
    except ValueError:
        return None
    return t.timestamp() / 3600.0


def frame_filter(name: str):
    parts = name.split("_")
    return parts[2] if len(parts) > 2 else None


def night_summary(names: list) -> dict:
    """{frames, span_h} of a night's broadband lights, from their names. Pure."""
    ts = [frame_time_h(n) for n in names if frame_filter(n) in BROADBAND and n.lower().endswith(".fits")]
    ts = [t for t in ts if t is not None]
    return {"frames": len(ts), "span_h": (max(ts) - min(ts)) if len(ts) > 1 else 0.0}


def wants_search(key: str, summary: dict, ledger: dict, min_frames: int = MIN_FRAMES,
                 min_span_h: float = MIN_SPAN_H) -> str:
    """"" when the night should be searched now, else why not. Pure."""
    if summary["frames"] < min_frames:
        return "%d broadband frame(s), needs %d" % (summary["frames"], min_frames)
    if summary["span_h"] < min_span_h:
        return "%.1f h of frames, needs %.1f" % (summary["span_h"], min_span_h)
    done = (ledger.get("searched") or {}).get(key)
    if done and done.get("frames") == summary["frames"]:
        return "already searched"
    return ""


def _step(s: dict, hours: float) -> tuple:
    """(ra, dec) of a sighting carried *hours* along its own rate and angle."""
    import math
    rate_h = (s.get("rate_arcsec_min") or 0.0) * 60.0
    pa = math.radians(s.get("pa_deg") or 0.0)
    ddec = rate_h * math.cos(pa) * hours / 3600.0
    dra = rate_h * math.sin(pa) * hours / 3600.0 / max(math.cos(math.radians(s["dec"])), 1e-6)
    return s["ra"] + dra, s["dec"] + ddec


def link_error(a: dict, b: dict) -> tuple:
    """(arcsec, days): how far apart two sightings' straight-line motions put
    them, each carried to the other's time and the two misses averaged. Pure."""
    import math
    hours = ((b["mjd"] or 0.0) - (a["mjd"] or 0.0)) * 24.0

    def sep(p, q):
        return 3600.0 * math.hypot((p[0] - q[0]) * math.cos(math.radians(q[1])), p[1] - q[1])
    e1 = sep(_step(a, hours), (b["ra"], b["dec"]))
    e2 = sep(_step(b, -hours), (a["ra"], a["dec"]))
    return 0.5 * (e1 + e2), abs(hours) / 24.0


def link_unknowns(ledger: dict) -> list:
    """Mark unknown objects of different nights that may be one object
    (entry["maybe_same_as"]); -> [(name, name, arcsec, days)]. Pure."""
    objs = ledger.get("objects") or {}
    unknown = {n: o for n, o in objs.items() if o.get("known") is False and o.get("sightings")}
    for o in unknown.values():
        o["maybe_same_as"] = []
    pairs = []
    names = sorted(unknown)
    for i, na in enumerate(names):
        for nb in names[i + 1:]:
            a, b = unknown[na]["sightings"][0], unknown[nb]["sightings"][0]
            if a["night"] == b["night"] and a["dso"] == b["dso"]:
                continue
            err, days = link_error(a, b)
            if 0 < days <= LINK_MAX_DAYS and err <= LINK_TOL_BASE + LINK_TOL_PER_DAY * days:
                unknown[na]["maybe_same_as"].append(nb)
                unknown[nb]["maybe_same_as"].append(na)
                pairs.append((na, nb, err, days))
    return pairs


def file_result(ledger: dict, result: dict, frames: int, now_iso: str) -> dict:
    """Fold one search's result.json into the ledger (in place, returned).
    -> the ledger; the night's summary is ledger["searched"][key]. Pure."""
    dso, night = result["dso"], result["night"]
    key = "%s/%s" % (dso, night)
    objects = ledger.setdefault("objects", {})
    # a re-search replaces the night's sightings
    for name in list(objects):
        o = objects[name]
        o["sightings"] = [s for s in o.get("sightings", []) if (s["dso"], s["night"]) != (dso, night)]
        if not o["sightings"]:
            del objects[name]
    names, n_unknown, n_other = [], 0, 0
    identified = result.get("known") is not None
    for o in result.get("objects") or []:
        if "ra" not in o:
            continue
        if identified and o.get("known"):
            name, known = o["known"], True
        elif identified:
            n_unknown += 1
            name, known = "unknown %s %s #%d" % (night, dso, n_unknown), False
        else:
            n_other += 1
            name, known = "unchecked %s %s #%d" % (night, dso, n_other), None
        entry = objects.setdefault(name, {"known": known, "sightings": []})
        if known and o.get("known_v") is not None:
            entry["v"] = o["known_v"]
        entry["sightings"].append({
            "dso": dso, "night": night, "mjd": o.get("mjd"), "ra": o["ra"], "dec": o["dec"],
            "rate_arcsec_min": o.get("rate_arcsec_min"), "pa_deg": o.get("pa_deg"),
            "snr": o.get("snr"), "mag": o.get("mag")})
        names.append(name)
    ledger.setdefault("searched", {})[key] = {
        "frames": frames, "at": now_iso, "objects": names, "unknown": n_unknown,
        "identified": identified,
        "known_in_field": (sum(1 for k in result.get("known") or [] if k.get("in_field"))
                           if result.get("known") is not None else None)}
    return ledger


def summary_line(key: str, entry: dict, ledger: dict) -> str:
    """One chat line for a searched night. Pure."""
    names = entry.get("objects") or []
    if not names:
        return "Asteroid search, %s: nothing moving above the threshold." % key
    if entry.get("identified") is False:
        return ("Asteroid search, %s: %d moving object(s); JPL did not answer, so they are not "
                "named yet (asked again next run)." % (key, len(names)))
    objs = ledger.get("objects") or {}
    known = [n for n in names if objs.get(n, {}).get("known")]
    first = [n for n in known if len(objs[n]["sightings"]) == 1]
    parts = ["%d known" % len(known)]
    if known:
        show = ", ".join(n.split(" (")[0] for n in known[:6]) + (" ..." if len(known) > 6 else "")
        parts[0] += " (%s)" % show
    if first and len(first) != len(known):
        parts.append("%d seen for the first time here" % len(first))
    line = "Asteroid search, %s: %s" % (key, "; ".join(parts))
    if entry.get("unknown"):
        line += ". %d with NO known counterpart: look at local/asteroids/%s/result.json" % (
            entry["unknown"], key.replace("/", "_"))
        again = sorted({m for n in names for m in objs.get(n, {}).get("maybe_same_as") or []})
        if again:
            line += " (may match %s)" % ", ".join(again[:3])
    return line + "."


def unknown_push(key: str, entry: dict, ledger: dict, min_snr: float = 10.0) -> str:
    """The phone message for a night's unknown objects, or "": only those at
    *min_snr* or seen on a second night are worth a ring. Pure."""
    if not entry.get("identified") or not entry.get("unknown"):
        return ""
    objs = ledger.get("objects") or {}
    bits = []
    for n in entry.get("objects") or []:
        o = objs.get(n) or {}
        if o.get("known") is False:
            s = o["sightings"][0]
            if (s.get("snr") or 0) < min_snr and not o.get("maybe_same_as"):
                continue                       # the noise tail reaches 9.3
            bits.append("S/N %.0f, mag %.1f, %.2f\"/min toward %.0f deg%s" % (
                s.get("snr") or 0, s.get("mag") or 0, s.get("rate_arcsec_min") or 0, s.get("pa_deg") or 0,
                " (may match %s)" % o["maybe_same_as"][0] if o.get("maybe_same_as") else ""))
    if not bits:
        return ""
    return "Iris asteroid search, %s: %d moving object(s) JPL does not list. %s" % (
        key, len(bits), "; ".join(bits[:4]))


def report_text(ledger: dict) -> str:
    objs = ledger.get("objects") or {}
    lines = ["%d night(s) searched, %d object(s) on record (%d unknown, %d not yet checked)" % (
        len(ledger.get("searched") or {}), len(objs), sum(1 for o in objs.values() if o.get("known") is False),
        sum(1 for o in objs.values() if o.get("known") is None))]
    for name, o in sorted(objs.items(), key=lambda kv: (kv[1].get("known", False), -len(kv[1]["sightings"]))):
        s = o["sightings"]
        best = max(s, key=lambda x: x.get("snr") or 0)
        lines.append("  %-28s %d night(s) %s  best S/N %.0f%s" % (
            name.split(" (")[0], len(s), ",".join(sorted({x["night"][5:] for x in s})),
            best.get("snr") or 0, ("  V %.1f" % o["v"]) if o.get("v") is not None else ""))
    return "\n".join(lines)


# --------------------------------------------------------------------------- live

def load_ledger() -> dict:
    try:
        return json.loads(LEDGER.read_text())
    except (OSError, ValueError):
        return {"searched": {}, "objects": {}}


def save_ledger(ledger: dict) -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(ledger, indent=1))
    os.replace(tmp, LEDGER)


def nights_on_disk(image_dir: Path, since_days=None, today=None) -> list:
    """[(key, dso, night, summary)] newest night first."""
    today = today or dt.date.today()
    out = []
    for light in image_dir.glob("*/cdk17/*/LIGHT"):
        night, dso = light.parent.name, light.parent.parent.parent.name
        try:
            d = dt.date.fromisoformat(night)
        except ValueError:
            continue
        if since_days is not None and (today - d).days > since_days:
            continue
        out.append(("%s/%s" % (dso, night), dso, night, night_summary(os.listdir(light))))
    return sorted(out, key=lambda r: r[2], reverse=True)


def announce(key: str, ledger: dict, args, block: dict) -> None:
    """The night's chat line, and one push when it holds an unknown object."""
    if args.no_post or not block.get("post", True):
        return
    entry = ledger["searched"][key]
    try:
        from utils.webchat_client import post_to_webchat
        post_to_webchat(summary_line(key, entry, ledger))
    except Exception as exc:                  # noqa: BLE001
        log("  could not post: %s" % exc)
    msg = unknown_push(key, entry, ledger, float(block.get("push_min_snr", 10.0)))
    if msg and block.get("push_unknown", True):
        try:
            from utils import pushover
            pushover.push_message(msg, priority=int(block.get("push_priority", 0)))
        except Exception as exc:              # noqa: BLE001
            log("  could not push: %s" % exc)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", type=int, default=SINCE_DAYS, help="days back to look (default 3)")
    ap.add_argument("--all", action="store_true", help="the whole archive")
    ap.add_argument("--dso", default="", help="only this target")
    ap.add_argument("--list", action="store_true", help="say what would be searched and stop")
    ap.add_argument("--report", action="store_true", help="print the ledger and stop")
    ap.add_argument("--max-nights", type=int, default=6, help="at most this many searches in one run")
    ap.add_argument("--no-post", action="store_true", help="do not post the summary to the chat")
    ap.add_argument("--keep-work", action="store_true", help="keep the registered frames")
    args = ap.parse_args(argv)

    from configs import config
    cfg = config.data()
    block = cfg.get("asteroids") or {}
    ledger = load_ledger()
    if args.report:
        print(report_text(ledger))
        return 0
    if not block.get("enabled", True) and not args.list:
        log("asteroids.enabled is off")
        return 0
    todo = []
    for key, dso, night, summ in nights_on_disk(Path(cfg["nina"]["image_dir"]),
                                                None if args.all else args.since):
        if args.dso and dso.lower() != args.dso.lower():
            continue
        why = wants_search(key, summ, ledger, int(block.get("min_frames", MIN_FRAMES)),
                           float(block.get("min_span_h", MIN_SPAN_H)))
        if args.list:
            print("%-28s %3d frames %.1f h  %s" % (key, summ["frames"], summ["span_h"], why or "SEARCH"))
        if not why:
            todo.append((key, dso, night, summ))
    if args.list:
        return 0
    from scripts import asteroid_search
    # nights JPL did not answer for: ask again, without searching again
    for key, e in sorted((ledger.get("searched") or {}).items()):
        if e.get("identified") is not False:
            continue
        rp = WORK / key.replace("/", "_") / "result.json"
        try:
            result = asteroid_search.identify(json.loads(rp.read_text()))
        except Exception as exc:              # noqa: BLE001
            log("  %s: could not ask JPL again: %s" % (key, exc))
            continue
        if result.get("known") is None:
            continue
        rp.write_text(json.dumps(result, indent=1))
        file_result(ledger, result, e["frames"], e["at"])
        link_unknowns(ledger)
        save_ledger(ledger)
        log("named after all: " + summary_line(key, ledger["searched"][key], ledger))
        announce(key, ledger, args, block)
    if not todo:
        log("no new night to search")
        return 0
    rc = 0
    for key, dso, night, summ in todo[:args.max_nights]:
        log("searching %s (%d frames, %.1f h)" % (key, summ["frames"], summ["span_h"]))
        work = WORK / ("%s_%s" % (dso, night))
        try:
            if asteroid_search.main([dso, night]) != 0:
                raise RuntimeError("the search returned non-zero")
            result = json.loads((work / "result.json").read_text())
        except Exception as exc:              # noqa: BLE001
            log("  %s failed: %s" % (key, exc))
            rc = 1
            continue
        finally:
            if not args.keep_work:
                for p in list(work.glob("cube_*.npy")) + list(work.glob("best_*.npy")):
                    p.unlink(missing_ok=True)
        file_result(ledger, result, summ["frames"], dt.datetime.now().astimezone().isoformat(timespec="seconds"))
        link_unknowns(ledger)
        save_ledger(ledger)
        log(summary_line(key, ledger["searched"][key], ledger))
        announce(key, ledger, args, block)
    if len(todo) > args.max_nights:
        log("%d more night(s) wait for the next run" % (len(todo) - args.max_nights))
    return rc


if __name__ == "__main__":
    sys.exit(main())
