"""The Core2 desk display's status (cmd_processing/dash.py, 2026-10-22).

Read-only by construction; these pin down what the small screen is told,
above all that it never says SHUT or OPEN on a read the gate would not trust.
"""
import pytest
from datetime import datetime
from types import SimpleNamespace

from cmd_processing import dash

SUMMARY = "Tonight: m76\nRoof opens ~17:52, closes ~06:05\nm76 22:00"
PLAN = {"noon": {"plan": {"will_image": True, "slots": [
    {"dso": "ngc7790", "start": "2026-10-22T20:00-04:00"},
    {"dso": "m76", "start": "2026-10-22T22:00-04:00"}]}}, "sunset": None}


def _roof(v, at="2026-10-22 09:00"):
    return {"v": v, "at": datetime.fromisoformat(at)}


def _sum(now="2026-10-22 13:00", roof=None, scope="?", state="ARMED", disk=388.0, live=None):
    return dash.summarize(datetime.fromisoformat(now), roof, scope,
                          {"state": state} if state else None, PLAN, SUMMARY, live, disk)


def test_the_newest_read_decides_and_needs_every_frame():
    names = ["084605_0_shut.jpg", "090017_0_shut.jpg", "090017_1_shut_ir.jpg", "090017_2_shut.jpg"]
    r = dash.roof_from_names("2026-10-22", names)
    assert r["v"] == "SHUT" and r["at"] == datetime(2026, 10, 22, 9, 0, 17)
    mixed = dash.roof_from_names("2026-10-22", ["090017_0_shut.jpg", "090017_1_absent.jpg"])
    assert mixed["v"] == "?"                                     # one frame did not see it
    assert dash.roof_from_names("2026-10-22", ["090017_0_absent.jpg"])["v"] == "?"
    assert dash.roof_from_names("2026-10-22", ["notes.txt"]) is None


def test_scope_is_read_never_connected():
    def st(conn, slew=False, track=False):
        return SimpleNamespace(mount=SimpleNamespace(is_connected=conn, is_slewing=slew, is_tracking=track))
    assert dash.scope_from_status(None) == "?"
    assert dash.scope_from_status(st(False)) == "OFF"
    assert dash.scope_from_status(st(True, slew=True)) == "SLEWING"
    assert dash.scope_from_status(st(True, track=True)) == "TRACKING"
    assert dash.scope_from_status(st(True)) == "STOPPED"


def test_a_quiet_afternoon_is_all_green():
    d = _sum(roof=_roof("SHUT"))
    assert d["level"] == "g" and d["roof"] == {"v": "SHUT", "age": 240, "c": "g"}
    assert d["scope"] == {"v": "PWI4 OFF", "c": "g"}            # normal by day
    assert d["next"] == {"dso": "ngc7790", "at": "20:00"}
    assert d["tonight"]["opens"] == "17:52" and d["tonight"]["closes"] == "06:05"


def test_open_inside_the_window_is_fine_outside_it_is_flagged():
    assert _sum("2026-10-22 23:00", _roof("OPEN", "2026-10-22 22:50"), "TRACKING")["roof"]["c"] == "g"
    assert _sum("2026-10-23 02:00", _roof("OPEN", "2026-10-23 01:50"), "TRACKING")["roof"]["c"] == "g"
    d = _sum("2026-10-23 06:20", _roof("OPEN", "2026-10-23 06:15"))
    assert d["roof"]["c"] == "a" and d["level"] == "a" and "roof open off-plan" in d["alerts"]
    d = _sum("2026-10-23 08:00", _roof("OPEN", "2026-10-23 07:55"))     # 2 h past the close
    assert d["roof"]["c"] == "r" and d["level"] == "r" and "roof open late" in d["alerts"]
    assert _sum("2026-10-22 15:00", _roof("OPEN", "2026-10-22 14:55"))["roof"]["c"] == "r"
    assert _sum("2026-10-22 15:00", _roof("OPEN", "2026-10-22 14:55"), state="MANUAL_OPEN")["roof"]["c"] == "a"


def test_a_hold_promises_no_next_slot():
    assert _sum("2026-10-22 19:00", state="ESTOP")["next"] is None
    assert _sum("2026-10-22 19:00")["next"] == {"dso": "ngc7790", "at": "20:00"}


def test_no_pwi4_at_night_is_worth_a_look():
    assert _sum("2026-10-22 23:00", _roof("OPEN", "2026-10-22 22:50"))["scope"]["c"] == "a"


def test_holds_and_a_dead_conductor_are_red():
    assert _sum(state="ESTOP")["level"] == "r"
    d = _sum(state=None)
    assert d["night"] == {"v": "NO CONDUCTOR", "c": "r"} and d["level"] == "r"


def test_disk_follows_the_morning_check_thresholds():
    assert _sum(disk=150.0)["disk"]["c"] == "g"
    assert _sum(disk=60.0)["disk"]["c"] == "a"
    assert _sum(disk=20.0)["level"] == "r"


def test_after_the_last_slot_starts_there_is_no_next():
    assert _sum("2026-10-22 23:00")["next"] is None


def test_unknown_roof_is_amber():
    assert _sum(roof=None)["roof"] == {"v": "?", "age": None, "c": "a"}


# Pages 2-4 (2026-10-25): the night's FWHM, the newest picture, last night's summary.
def _row(dso, night, stamp, filt, fw, stars=400):
    return {"path": "C:/T/%s/cdk17/%s/LIGHT/%s_%s_1_300.00s_0001.fits" % (dso, night, stamp, filt),
            "filter": filt, "fwhm_arcsec": fw, "star_count": stars}


ROWS = {"m76": [_row("m76", "2026-10-24", "2026-10-24_22-05-00", "Ha", 1.80),
                _row("m76", "2026-10-24", "2026-10-25_01-45-00", "O-III", 1.45),
                _row("m76", "2026-10-23", "2026-10-23_23-00-00", "Ha", 1.90),    # the night before
                "not a dict", {"path": "x", "fwhm_arcsec": None}],
        "m1": [_row("m1", "2026-10-24", "2026-10-25_04-10-00", "S-II", 2.10)]}


def test_night_frames_keeps_the_nights_own_frames_in_time_order():
    f = dash.night_frames(ROWS, "2026-10-24")
    assert [(x[0].strftime("%d %H:%M"), x[1], x[2]) for x in f] == [
        ("24 22:05", "m76", "Ha"), ("25 01:45", "m76", "O-III"), ("25 04:10", "m1", "S-II")]


def test_fwhm_series_is_compact_and_marks_the_slots():
    s = dash.fwhm_series(dash.night_frames(ROWS, "2026-10-24"))
    assert s["start"] == "22:05" and s["f"] == ["Ha", "O-III", "S-II"]
    assert s["p"] == [[0, 180, 0], [220, 145, 1], [365, 210, 2]]
    assert s["slots"] == [[0, "m76"], [365, "m1"]] and s["med"] == 180 and s["last"] == [210, "S-II"]
    assert dash.fwhm_series([]) is None


def test_fwhm_series_thins_a_long_night():
    from datetime import timedelta
    t0 = datetime(2026, 10, 24, 20, 0)
    frames = [(t0 + timedelta(minutes=5 * i), "m76", "Ha", 2.0, 300) for i in range(400)]
    assert len(dash.fwhm_series(frames)["p"]) <= dash.MAX_POINTS


def test_night_summary_counts_filters_and_names_the_sharpest_frame():
    s = dash.night_summary(dash.night_frames(ROWS, "2026-10-24"), "2026-10-24")
    assert s["total"] == 3 and [t["dso"] for t in s["targets"]] == ["m76", "m1"]
    assert s["targets"][0]["n"] == {"Ha": 1, "O-III": 1}
    assert s["best"] == {"fwhm": 1.45, "dso": "m76", "filter": "O-III", "at": "01:45"}


# The sky camera line (2026-10-25).
def test_sky_label_reads_a_clear_sky_and_admits_what_the_moon_hides():
    from datetime import timezone, timedelta
    now = datetime(2026, 10, 25, 6, 0, tzinfo=timezone.utc)
    row = {"captured": "2026-10-25T05:58:00+00:00", "night": True, "solve_matches": 120}
    assert dash.sky_label(row, now, 200, 0.75, False) == {"v": "80%", "c": "g", "moon": False}
    assert dash.sky_label(dict(row, solve_matches=60), now, 200, 0.75, False)["c"] == "a"
    assert dash.sky_label(dict(row, solve_matches=10), now, 200, 0.75, False)["c"] == "x"
    assert dash.sky_label(dict(row, solve_matches=60), now, 200, 0.75, True) == {"v": "40%", "c": "w", "moon": True}
    assert dash.sky_label(dict(row, night=False), now, 200, 0.75, False)["v"] == "day"
    assert dash.sky_label(row, now + timedelta(minutes=30), 200, 0.75, False)["v"] == "no sky cam"
    assert dash.sky_label(None, now, 200, 0.75, False) is None


def test_sky_label_shows_the_sites_number_when_the_monitor_writes_it():
    # 2026-10-31: the Core2 said 91 % (the old index) while the site said 46 %
    # (rows 2 to 5 of the completeness table). The row's seen_pct wins.
    from datetime import timezone
    now = datetime(2026, 10, 31, 7, 30, tzinfo=timezone.utc)
    row = {"captured": "2026-10-31T07:24:58+00:00", "night": True, "solve_matches": 142,
           "seen_v5": 93, "cat_v5": 201, "seen_pct": 46}
    assert dash.sky_label(row, now, 178, 0.75, False) == {"v": "46%", "c": "g", "moon": False}
    assert dash.sky_label(dict(row, seen_pct=20), now, 178, 0.75, False)["c"] == "a"
    assert dash.sky_label(dict(row, seen_pct=5), now, 178, 0.75, False)["c"] == "x"
    assert dash.sky_label(row, now, 178, 0.75, True)["c"] == "w"


# The big-type imaging pages (2026-10-26).
def test_imaging_filters_count_and_judge_the_running_target_only():
    rows = {"m1": [_row("m1", "2026-10-25", "2026-10-26_02-10-00", "S-II", 1.90),
                   _row("m1", "2026-10-25", "2026-10-26_02-20-00", "Ha", 1.80),
                   _row("m1", "2026-10-25", "2026-10-26_02-30-00", "Ha", 1.60),
                   _row("m1", "2026-10-25", "2026-10-26_02-40-00", "Ha", 1.70)],
            "melotte15": [_row("melotte15", "2026-10-25", "2026-10-25_23-10-00", "Ha", 2.0)]}
    f = dash.imaging_filters(dash.night_frames(rows, "2026-10-25"), "m1")
    assert f == [{"f": "Ha", "n": 3, "med": 1.7, "last": 1.7},
                 {"f": "S-II", "n": 1, "med": 1.9, "last": 1.9}]
    assert dash.imaging_filters([], "m1") == []


def test_flats_and_stale_frames_are_not_imaging():
    # 2026-10-27 06:43: IN_FLATS, watcher still beating, newest light 69 min old.
    from datetime import timedelta
    now = datetime(2026, 10, 27, 10, 43)
    assert not dash.frames_coming_in("IN_FLATS", now - timedelta(minutes=69), now)
    assert not dash.frames_coming_in("IN_MAIN", now - timedelta(minutes=45), now)     # nothing for 45 min
    assert dash.frames_coming_in("IN_MAIN", now - timedelta(minutes=4), now)
    assert dash.frames_coming_in("DONE_MAIN", now - timedelta(minutes=10), now)      # slot hand-over
    assert not dash.frames_coming_in("IN_MAIN", None, now)


def test_sky_night_summary_gives_the_median_and_the_newest():
    assert dash.sky_night_summary([], False) is None
    assert dash.sky_night_summary([40, 55, 61, 52, 48], True) == {"med": 52, "last": 48, "n": 5, "moon": True}


def test_the_night_runs_from_noon_to_noon():
    # 2026-10-28: readings after midnight were dropped; the page froze at 22/25%.
    from datetime import date
    ev = date(2026, 10, 27)
    assert dash.in_night(datetime(2026, 10, 27, 21, 0), ev)
    assert dash.in_night(datetime(2026, 10, 28, 3, 15), ev)            # after midnight: still tonight
    assert not dash.in_night(datetime(2026, 10, 28, 12, 0), ev)
    assert not dash.in_night(datetime(2026, 10, 27, 11, 59), ev)


def test_sky_view_picks_the_newest_frame_in_either_folder(tmp_path):
    """The display's sky page (2026-10-29): bursts move frames to keep/."""
    from cmd_processing import dash
    (tmp_path / "keep").mkdir()
    for n in ("sky_20261028T235958Z.jpg", "note.txt"):
        (tmp_path / n).write_bytes(b"x")
    (tmp_path / "keep" / "sky_20261029T010458Z.jpg").write_bytes(b"x")
    p = dash.newest_sky_frame(tmp_path)
    assert p.name == "sky_20261029T010458Z.jpg" and p.parent.name == "keep"
    info = dash.sky_view_info(p)
    assert info["id"] == "20261029T010458" and len(info["at"]) == 5
    assert dash.newest_sky_frame(tmp_path / "missing") is None
    assert dash.sky_view_info(None) is None


def test_sky_view_jpeg_is_square_and_stretched(tmp_path):
    import io
    import pytest
    np = pytest.importorskip("numpy")
    Image = pytest.importorskip("PIL.Image")
    from cmd_processing import dash
    a = np.full((1440, 2560, 3), 20, np.uint8)
    a[700:720, 1270:1290] = 120                         # a blob 100 levels over a dark sky
    p = tmp_path / "sky_20261029T010458Z.jpg"
    Image.fromarray(a).save(p)
    im = Image.open(io.BytesIO(dash.view_jpeg(p)))
    assert im.size == (240, 240)
    assert np.asarray(im).max() > 200                    # stretched: the blob comes up bright


def test_pages_show_the_last_target_when_not_imaging():
    """Same pages day and night (owner 2026-10-29): outside imaging, the last
    target of the most recent night; while imaging, the live one."""
    t = datetime(2026, 10, 29, 1, 0)
    frames = [(t, "melotte15", "Ha", 2.1, 300), (t.replace(hour=3), "ic410", "Ha", 2.3, 900)]
    assert dash.page_target(None, frames) == "ic410"
    assert dash.page_target({"dso": "hubblev1"}, frames) == "hubblev1"
    assert dash.page_target(None, []) is None


def test_sky_view_does_not_blow_up_a_flat_frame(tmp_path):
    """2026-10-29: an even moonlit sky spanning 19 levels came out as noise."""
    import io
    import pytest
    np = pytest.importorskip("numpy")
    Image = pytest.importorskip("PIL.Image")
    rng = np.random.default_rng(1)
    a = np.clip(19 + rng.normal(0, 3, (1440, 2560, 3)), 0, 255).astype(np.uint8)
    p = tmp_path / "sky_20261030T005958Z.jpg"
    Image.fromarray(a).save(p)
    out = np.asarray(Image.open(io.BytesIO(dash.view_jpeg(p)))).astype(float)
    assert out.std() < 40 and np.median(out) < 128      # stays a dark, quiet sky


def test_night_page_is_the_chart_of_the_newest_frame_with_stars(tmp_path):
    """Owner 2026-11-04: at night the sky page is a chart of the catalog stars
    the camera saw; by day (no record near the newest frame) it is the photo."""
    from cmd_processing import dash
    (tmp_path / "keep").mkdir()
    old = tmp_path / "sky_20261104T065458Z.jpg"
    new = tmp_path / "sky_20261104T065958Z.jpg"
    for p in (old, new):
        p.write_bytes(b"x")
    seen = {"frame": old.name, "stars": [[1280.0, 790.0, 1.0]]}
    assert dash.view_frame(new, seen) == (old, [[1280.0, 790.0, 1.0]])     # one frame behind
    day = tmp_path / "sky_20261104T150458Z.jpg"
    day.write_bytes(b"x")
    assert dash.view_frame(day, seen) == (day, None)                       # stale record: photo
    assert dash.view_frame(new, None) == (new, None)
    burst = tmp_path / "keep" / "sky_20261104T065800Z.jpg"
    burst.write_bytes(b"x")
    assert dash.view_frame(burst, seen)[0] == old
    assert dash.view_frame(None, seen) == (None, None)


def test_chart_draws_a_star_where_the_photo_crop_puts_it():
    """Same crop and scale as view_jpeg, so the chart turns with the camera."""
    import pytest
    np = pytest.importorskip("numpy")
    pytest.importorskip("PIL")
    from cmd_processing import dash
    s = 1440 - dash.VIEW_TOP
    x, y = 1280 - s // 2 + s * 0.3, dash.VIEW_TOP + s * 0.6               # 30 % across, 60 % down
    a = np.asarray(dash.chart_image([x, 5.0], [y, 5.0], [0.5, 0.5]).convert("L"))
    assert a.shape == (240, 240)
    assert a[int(0.6 * 240), int(0.3 * 240)] < 50                          # black star, there
    assert a[120, 120] > 200 and a[2:10, 2:10].min() > 200                 # white; corner star clipped


def test_twilight_is_the_next_astronomical_dawn_or_dusk():
    pytest.importorskip("astral")      # not on the bare CI runner
    lat, lon, tz = 41.8096, -72.2, "America/New_York"
    night = dash.next_twilight(datetime(2026, 11, 14, 23, 0), lat, lon, tz)
    assert night["k"] == "dawn" and night["at"].startswith("05:")      # ~05:2x EST
    assert 5 * 3600 < night["s"] < 7 * 3600
    day = dash.next_twilight(datetime(2026, 11, 14, 12, 0), lat, lon, tz)
    assert day["k"] == "dusk" and day["at"].startswith("18:")          # ~18:0x EST
    morning = dash.next_twilight(datetime(2026, 11, 14, 6, 30), lat, lon, tz)   # after dawn
    assert morning["k"] == "dusk"


def _hours(*hh):
    from zoneinfo import ZoneInfo
    from datetime import timedelta
    tz = ZoneInfo("America/New_York")
    base = datetime(2026, 11, 14, 0, tzinfo=tz)
    return [base + timedelta(hours=h if h >= 12 else h + 24) for h in hh]


def test_cloud_strip_marks_splits_and_the_longest_clear_run():
    from datetime import timezone
    hours = _hours(23, 0, 2, 3, 4)
    nws = {h.astimezone(timezone.utc): c for h, c in zip(hours, (48, 38, 18, 10, 13))}
    key = lambda h: h.strftime("%Y-%m-%dT%H:00")
    models = {"best_match": dict(zip(map(key, hours), (100, 100, 87, 9, 37))),
              "ecmwf_ifs025": dict(zip(map(key, hours), (25, 19, 20, 29, 33))),
              "icon_seamless": dict(zip(map(key, hours), (100, 100, 50, 53, 63))),
              "gem_seamless": dict(zip(map(key, hours), (0, 0, 0, 0, 0))),
              "ncep_nbm_conus": dict(zip(map(key, hours), (55, 57, 44, 31, 39)))}
    s = dash.cloud_strip(hours, nws, models, 40, hours[3])
    by = {r["h"]: r for r in s["h"]}
    assert by[0]["x"] is True                    # NWS, ECMWF, GEM clear; three cloudy
    assert by[3]["x"] is False and by[3]["now"] is True
    assert by[23]["c"] == 48 and s["lim"] == 40
    assert s["clear"] == "00-05"                 # 00, 02, 03, 04: the hour gap is not a cloud


def test_cloud_strip_falls_back_to_best_match_and_says_no_clear_hours():
    hours = _hours(20, 21)
    key = lambda h: h.strftime("%Y-%m-%dT%H:00")
    s = dash.cloud_strip(hours, {}, {"best_match": {key(hours[0]): 90, key(hours[1]): 95}}, 40, hours[0])
    assert [r["c"] for r in s["h"]] == [90, 95] and s["clear"] == ""
    assert dash.cloud_strip(hours, {}, {}, 40, hours[0]) is None


def test_night_window_is_the_night_in_progress_before_dawn():
    pytest.importorskip("astral")      # not on the bare CI runner
    lat, lon, tz = 41.8096, -72.2, "America/New_York"
    dusk, dawn = dash.night_window(datetime(2026, 11, 15, 3, 0), lat, lon, tz)
    assert dusk.day == 14 and dawn.day == 15
    dusk, dawn = dash.night_window(datetime(2026, 11, 15, 12, 0), lat, lon, tz)
    assert dusk.day == 15 and dawn.day == 16


# --------------------------------------------- the real slot times (11-16)

def test_real_slot_times_replace_the_plans_when_the_timeline_matches():
    from cmd_processing import dash
    now = datetime(2026, 11, 16, 13, 0)
    plan = [{"dso": "a", "start": "2026-11-16T19:00-05:00", "end": "2026-11-16T20:00-05:00"},
            {"dso": "b", "start": "2026-11-16T21:00-05:00", "end": "2026-11-16T22:00-05:00"}]
    tl = {"written": "2026-11-16T12:05:00-05:00",
          "slots": [{"dso": "a", "start": "2026-11-16T18:13-05:00", "end": "2026-11-16T18:43-05:00"},
                    {"dso": "b", "start": "2026-11-16T18:43-05:00", "end": "2026-11-16T19:43-05:00"}]}
    got = dash.real_slot_times(plan, tl, now)
    assert [g["start"][11:16] for g in got] == ["18:13", "18:43"]
    assert dash.next_slot(got, now) == {"dso": "a", "at": "18:13"}


def test_real_slot_times_ignore_a_stale_or_different_timeline():
    from cmd_processing import dash
    now = datetime(2026, 11, 16, 13, 0)
    plan = [{"dso": "a", "start": "2026-11-16T19:00-05:00"}]
    other = {"written": "2026-11-16T12:05:00-05:00", "slots": [{"dso": "z", "start": "x"}]}
    stale = {"written": "2026-11-14T12:05:00-05:00", "slots": [{"dso": "a", "start": "x"}]}
    assert dash.real_slot_times(plan, other, now) is None
    assert dash.real_slot_times(plan, stale, now) is None
    assert dash.real_slot_times(plan, None, now) is None


def test_seeing_page_is_the_hour_under_way_and_the_nights_worst():
    pytest.importorskip("astral")      # weather imports it; not on the bare CI runner
    times = ["2026-11-25T14:00", "2026-11-25T15:00", "2026-11-25T19:00", "2026-11-25T20:00", "2026-11-25T21:00"]
    winds = [27.4, 18.0, 33.0, 46.2, None]
    s = dash.seeing_page(times, winds, "2026-11-25T14:00", times[2:])
    assert s == {"w": 27, "s": "fair", "c": "a", "mx": 46}      # 20-30 fair; the None hour is left out
    good = dash.seeing_page(times, winds, "2026-11-25T15:00")
    assert good["s"] == "good" and good["c"] == "g" and good["mx"] is None
    assert dash.seeing_page(times, winds, "2026-11-25T20:00")["c"] == "r"     # 46: bad
    assert dash.seeing_page(times, winds, "2026-11-25T21:00") is None          # no wind for the hour
    assert dash.seeing_page(times, winds, "2026-11-25T16:00") is None


def _samples(*pcts, end=1000.0, step=300.0):
    n = len(pcts)
    return [{"t": end - step * (n - 1 - i), "moving_pct": p} for i, p in enumerate(pcts)]


def test_raining_now_needs_two_fresh_samples_over_the_threshold():
    assert dash.raining_now(_samples(0.5, 40.0, 55.0), 1100.0, 10.0)
    assert not dash.raining_now(_samples(40.0, 55.0, 2.0), 1100.0, 10.0)      # it stopped
    assert not dash.raining_now(_samples(0.5, 0.6, 55.0), 1100.0, 10.0)       # one spike
    assert not dash.raining_now(_samples(55.0), 1100.0, 10.0)
    assert not dash.raining_now(_samples(40.0, 55.0), 1000.0 + 3600, 10.0)    # an old reading
    assert not dash.raining_now(_samples(40.0, 55.0, step=7200.0), 1100.0, 10.0)  # last night's + one
    assert not dash.raining_now(None, 1100.0, 10.0)
    assert not dash.raining_now([{"t": "x"}, {"moving_pct": 50}], 1100.0, 10.0)


def test_the_flash_is_rain_and_an_open_roof_together():
    wet = dash.apply_rain_flash(_sum(now="2026-10-22 23:00", roof=_roof("OPEN", "2026-10-22 18:00"),
                                     state="SLOT_IMAGING"), True)
    assert wet["flash"] == "r" and wet["level"] == "r" and wet["alerts"][0] == "RAIN, ROOF OPEN"
    assert len(wet["alerts"]) <= 3
    dry = dash.apply_rain_flash(_sum(now="2026-10-22 23:00", roof=_roof("OPEN", "2026-10-22 18:00"),
                                     state="SLOT_IMAGING"), False)
    assert dry["flash"] is None and dry["level"] != "r" and "RAIN, ROOF OPEN" not in dry["alerts"]
    for v in ("SHUT", "?"):
        shut = dash.apply_rain_flash(_sum(roof=_roof(v)), True)
        assert shut["flash"] is None and "RAIN, ROOF OPEN" not in shut["alerts"]
    assert dash.apply_rain_flash(_sum(roof=None), True)["flash"] is None


# ---- the aircraft page (2026-12-27) ----

AIR_CFG = {"location": {"latitude": 42.0, "longitude": -71.0},
           "overhead": {"radius_km": 5.0, "query_nm": 15, "horizon_s": 90}}
AIR_FEED = {"ac": [
    {"hex": "A1B2C3", "flight": "JBU1234 ", "r": "N123JB", "t": "A320", "lat": 42.01, "lon": -71.0,
     "alt_baro": 31040, "gs": 449.6, "track": 225.0},
    {"hex": "ffffff", "flight": "N55XY", "t": "C172", "lat": 42.2, "lon": -71.0,
     "alt_baro": 3000, "gs": 100.0, "track": 0.0},                      # 22 km north, flying away
    {"hex": "aaaaaa", "flight": "DAL9", "lat": 42.0, "lon": -71.0, "alt_baro": "ground"}]}
AIR_ROUTE = {"response": {"flightroute": {
    "origin": {"iata_code": "BOS", "municipality": "Boston"},
    "destination": {"iata_code": "FLL", "municipality": "Fort Lauderdale"},
    "airline": {"name": "JetBlue Airways"}}}}


def test_air_page_is_the_pass_over_the_roof_with_its_route():
    page = dash.read_air(AIR_CFG, None, now_ts=1000.0, get=lambda url: AIR_FEED,
                         route_get=lambda url: AIR_ROUTE, cache={}, routes={})
    assert page["id"] == "a1b2c3" and page["cs"] == "JBU1234"
    assert page["who"] == "JetBlue Airways" and page["ty"]
    assert (page["o"], page["d"], page["oc"], page["dc"]) == ("BOS", "FLL", "Boston", "Fort Lauderdale")
    assert page["alt"] == 31000 and page["kt"] == 450 and page["hd"] == "SW"
    assert page["side"] == "N" and page["el"] > 80 and page["km"] < 1.2
    assert page["em"] is None


def test_air_page_is_never_asked_for_while_imaging():
    asked = []
    live = {"dso": "ic1795", "filter": "Ha", "n": 3, "of": 12}
    assert dash.read_air(AIR_CFG, live, get=lambda url: asked.append(url) or AIR_FEED, cache={}) is None
    assert asked == []


def test_air_page_is_none_with_nothing_passing_a_dead_feed_or_the_page_off():
    far = {"ac": AIR_FEED["ac"][1:]}
    assert dash.read_air(AIR_CFG, None, get=lambda url: far, cache={}, routes={}) is None

    def dead(url):
        raise OSError("no route to host")
    assert dash.read_air(AIR_CFG, None, get=dead, cache={}, routes={}) is None
    off = dict(AIR_CFG, overhead=dict(AIR_CFG["overhead"], display=False))
    assert dash.read_air(off, None, get=lambda url: AIR_FEED, cache={}, routes={}) is None


def test_air_feed_is_asked_once_per_poll_period():
    calls, cache = [], {}

    def get(url):
        calls.append(url)
        return AIR_FEED
    no_table = lambda url: None                                         # noqa: E731
    first = dash.read_air(AIR_CFG, None, now_ts=1000.0, get=get, route_get=no_table, cache=cache, routes={})
    again = dash.read_air(AIR_CFG, None, now_ts=1020.0, get=get, route_get=no_table, cache=cache, routes={})
    assert again == first and len(calls) == 1                            # inside 30 s: the cached page
    dash.read_air(AIR_CFG, None, now_ts=1031.0, get=get, route_get=no_table, cache=cache, routes={})
    assert len(calls) == 2


def test_air_page_says_an_emergency_and_a_private_aircraft_has_no_route():
    rec = {"hex": "abc123", "flight": "N55XY", "reg": "N55XY", "type": "C172", "alt_ft": 2950.0,
           "gs_kt": None, "track": None, "d_min_km": 0.84, "t_min_s": -20.4,
           "bearing_from_site": 92.0, "elevation_deg": 47.2, "squawk": "7700", "emergency": "general"}
    page = dash.air_page(rec)
    assert page["who"] == "private" and page["o"] is None and page["d"] is None
    assert page["alt"] == 3000 and page["kt"] is None and page["hd"] is None
    assert page["side"] == "E" and page["el"] == 47 and page["km"] == 0.8 and page["s"] == -20
    assert page["em"] == "7700"


def test_the_last_aircraft_stays_until_the_next_but_never_while_imaging():
    cache, routes = {}, {}
    no_table = lambda url: None                                         # noqa: E731
    seen = dash.read_air(AIR_CFG, None, now_ts=1000.0, get=lambda url: AIR_FEED, route_get=no_table,
                         cache=cache, routes=routes)
    assert "past" not in seen
    gone = dash.read_air(AIR_CFG, None, now_ts=1040.0, get=lambda url: {"ac": []}, route_get=no_table,
                         cache=cache, routes=routes)
    assert gone["past"] is True and gone["id"] == seen["id"] and gone["cs"] == "JBU1234"
    assert len(gone["at"]) == 5 and gone["at"][2] == ":"                 # the clock time it was last passing

    def dead(url):
        raise OSError("feed down")
    still = dash.read_air(AIR_CFG, None, now_ts=1080.0, get=dead, cache=cache, routes=routes)
    assert still["past"] is True and still["id"] == seen["id"]           # a silent feed keeps it too
    cache["failed"] = None                                               # (the back-off has its own test)
    live = {"dso": "m82", "filter": "Ha", "n": 1, "of": 25}
    assert dash.read_air(AIR_CFG, live, now_ts=1120.0, get=lambda url: AIR_FEED, cache=cache) is None
    other = {"ac": [dict(AIR_FEED["ac"][0], hex="b0b0b0", flight="SWA22")]}
    new = dash.read_air(AIR_CFG, None, now_ts=1160.0, get=lambda url: other, route_get=no_table,
                        cache=cache, routes=routes)
    assert new["id"] == "b0b0b0" and "past" not in new


def test_the_tally_counts_the_hours_distinct_aircraft_and_names_the_last_pass():
    cache, routes = {}, {}
    no_table = lambda url: None                                         # noqa: E731
    ask = lambda feed, t: dash.read_air(AIR_CFG, None, now_ts=t, get=lambda url: feed,     # noqa: E731
                                        route_get=no_table, cache=cache, routes=routes)
    assert dash.air_tally(None, now_ts=1000.0, cache=cache) is None      # the feed has not answered yet
    t0 = 100000.0
    ask(AIR_FEED, t0)
    ask(AIR_FEED, t0 + 40)                                               # the same aircraft, still passing: one
    tally = dash.air_tally(None, now_ts=t0 + 45, cache=cache)
    assert tally["n"] == 1 and tally["min"] == 0 and len(tally["at"]) == 5
    other = {"ac": [dict(AIR_FEED["ac"][0], hex="b0b0b0", flight="SWA22")]}
    t = t0 + 40
    while t < t0 + 1800:                                                 # the display keeps polling
        t += 40
        ask({"ac": []}, t)
    ask(other, t + 40)
    tally = dash.air_tally(None, now_ts=t + 45, cache=cache)
    assert tally["n"] == 2 and tally["min"] == 30
    last_at = tally["at"]
    t += 40
    while t < t0 + 3700:
        t += 40
        ask({"ac": []}, t)
    tally = dash.air_tally(None, now_ts=t + 5, cache=cache)
    assert tally["n"] == 1 and tally["min"] == 60 and tally["at"] == last_at   # the first has aged out
    assert dash.air_tally({"dso": "m82"}, now_ts=t + 5, cache=cache) is None    # nothing while imaging
    assert dash.air_tally(None, now_ts=t + 4000, cache=cache) is None           # a watch gone silent says nothing
    ask({"ac": []}, t + 4000)                                            # back after a run: the watch restarts
    tally = dash.air_tally(None, now_ts=t + 4060, cache=cache)
    assert tally["min"] == 1 and tally["n"] == 0 and tally["at"] == last_at


def test_a_feed_that_refuses_is_not_counted_as_an_empty_sky_and_is_left_alone():
    """2026-12-28: adsb.lol answered 429 (500 requests a day) and the tally
    read hours of silence as '0 flights in the last hour'."""
    cache, routes, asked = {}, {}, []

    def refused(url):
        asked.append(url)
        raise OSError("429")
    ok = lambda url: {"ac": []}                                          # noqa: E731
    t0 = 200000.0
    dash.read_air(AIR_CFG, None, now_ts=t0, get=ok, cache=cache, routes=routes)
    assert dash.air_tally(None, now_ts=t0 + 5, cache=cache) == {"n": 0, "at": None, "min": 0}
    for k in range(1, 40):                                               # twenty minutes of refusals
        assert dash.read_air(AIR_CFG, None, now_ts=t0 + 31 * k, get=refused, cache=cache, routes=routes) is None
    assert len(asked) == 4                                               # asked again only every five minutes
    assert dash.air_tally(None, now_ts=t0 + 31 * 39, cache=cache) is None    # no page, not a zero
    assert dash.read_air(AIR_CFG, None, now_ts=t0 + 1500, get=lambda url: {"error": "x"}, cache=cache) is None
    assert dash.air_tally(None, now_ts=t0 + 1501, cache=cache) is None       # an answer with no list is a refusal too
    dash.read_air(AIR_CFG, None, now_ts=t0 + 1900, get=ok, cache=cache, routes=routes)
    assert dash.air_tally(None, now_ts=t0 + 1960, cache=cache) == {"n": 0, "at": None, "min": 1}   # the watch starts over
