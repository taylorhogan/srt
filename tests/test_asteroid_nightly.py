"""Which nights the asteroid search takes, and what the ledger keeps (2026-12-18)."""
from scripts import asteroid_nightly as an


def names(n, filt="L", start_min=0, step_min=5):
    return ["2026-11-15_%02d-%02d-00_%s_100_300.00s_%04d.fits" % (20 + (start_min + i * step_min) // 60,
                                                                 (start_min + i * step_min) % 60, filt, i)
            for i in range(n)]


def test_a_night_needs_frames_and_hours_of_broadband():
    s = an.night_summary(names(25) + ["WeatherData.csv"] + names(8, "Ha"))
    assert s["frames"] == 25 and abs(s["span_h"] - 2.0) < 1e-6
    assert an.wants_search("a/n", s, {}) == ""
    assert "needs 10" in an.wants_search("a/n", an.night_summary(names(6)), {})
    # a 15 minute parallax run: 56 frames, no span
    assert "needs 1.0" in an.wants_search("r/n", an.night_summary(names(56, "R", step_min=0)), {})
    assert an.night_summary(names(30, "Ha"))["frames"] == 0


def test_a_night_is_searched_once_and_again_when_its_frames_change():
    s = an.night_summary(names(25))
    led = {"searched": {"a/n": {"frames": 25}}}
    assert an.wants_search("a/n", s, led) == "already searched"
    assert an.wants_search("a/n", an.night_summary(names(27)), led) == ""


def _result(night, objs, dso="ngc1055"):
    return {"dso": dso, "night": night, "objects": objs,
            "known": [{"in_field": True}, {"in_field": False}]}


def _obj(known=None, v=None, snr=20.0):
    o = {"ra": 40.5, "dec": 0.4, "mjd": 61360.1, "rate_arcsec_min": 0.5, "pa_deg": 270.0, "snr": snr, "mag": 20.0}
    if known:
        o.update(known=known, known_v=v)
    else:
        o["known"] = None
    return o


def test_the_ledger_files_known_by_name_and_unknown_by_night():
    led = {}
    an.file_result(led, _result("2026-11-15", [_obj("464 Megaira (A901 AB)", 12.9, 5900), _obj()]), 25, "t1")
    an.file_result(led, _result("2026-11-16", [_obj("464 Megaira (A901 AB)", 12.9, 5000)]), 25, "t2")
    assert len(led["objects"]["464 Megaira (A901 AB)"]["sightings"]) == 2
    assert led["objects"]["464 Megaira (A901 AB)"]["v"] == 12.9
    unknown = [n for n, o in led["objects"].items() if not o["known"]]
    assert unknown == ["unknown 2026-11-15 ngc1055 #1"]
    e = led["searched"]["ngc1055/2026-11-15"]
    assert e["unknown"] == 1 and e["known_in_field"] == 1 and len(e["objects"]) == 2
    line = an.summary_line("ngc1055/2026-11-15", e, led)
    assert "1 known (464 Megaira)" in line and "NO known counterpart" in line
    assert "nothing moving" in an.summary_line("x/y", {"objects": []}, led)
    assert "2 night(s) searched" in an.report_text(led)


def test_a_re_search_replaces_the_nights_sightings():
    led = {}
    an.file_result(led, _result("2026-11-15", [_obj("A (x)", 19.0), _obj()]), 25, "t1")
    an.file_result(led, _result("2026-11-15", [_obj("A (x)", 19.0)]), 27, "t2")
    assert list(led["objects"]) == ["A (x)"] and len(led["objects"]["A (x)"]["sightings"]) == 1
    assert led["searched"]["ngc1055/2026-11-15"]["frames"] == 27


def test_no_answer_from_jpl_is_unchecked_and_never_unknown():
    led = {}
    r = _result("2026-11-15", [_obj(), _obj()])
    r["known"] = None                                   # JPL did not answer
    an.file_result(led, r, 25, "t1")
    e = led["searched"]["ngc1055/2026-11-15"]
    assert e["identified"] is False and e["unknown"] == 0
    assert all(o["known"] is None for o in led["objects"].values())
    assert "not named yet" in an.summary_line("ngc1055/2026-11-15", e, led)
    assert an.unknown_push("ngc1055/2026-11-15", e, led) == ""
    # asked again and answered: the same night files properly, the unchecked entries go
    an.file_result(led, _result("2026-11-15", [_obj("A (x)", 19.0), _obj()]), 25, "t1")
    assert sorted(led["objects"]) == ["A (x)", "unknown 2026-11-15 ngc1055 #1"]
    e = led["searched"]["ngc1055/2026-11-15"]
    assert "does not list" in an.unknown_push("ngc1055/2026-11-15", e, led)


def test_two_nights_unknowns_are_joined_when_the_motion_carries_one_to_the_other():
    import math
    def sighting(night, mjd, ra, dec):
        return {"dso": "f", "night": night, "mjd": mjd, "ra": ra, "dec": dec,
                "rate_arcsec_min": 0.5, "pa_deg": 270.0, "snr": 12.0, "mag": 20.5}
    # 0.5"/min due west for a day = 720" = 0.2 deg of RA at the equator
    led = {"objects": {
        "unknown 2026-12-01 f #1": {"known": False, "sightings": [sighting("2026-12-01", 61000.0, 40.0, 0.0)]},
        "unknown 2026-12-02 f #1": {"known": False, "sightings": [sighting("2026-12-02", 61001.0, 39.8, 0.005)]},
        "unknown 2026-12-02 f #2": {"known": False, "sightings": [sighting("2026-12-02", 61001.0, 40.3, 0.2)]},
        "K (x)": {"known": True, "sightings": [sighting("2026-12-02", 61001.0, 39.8, 0.0)]}}}
    pairs = an.link_unknowns(led)
    assert [(a, b) for a, b, _e, _d in pairs] == [("unknown 2026-12-01 f #1", "unknown 2026-12-02 f #1")]
    assert led["objects"]["unknown 2026-12-01 f #1"]["maybe_same_as"] == ["unknown 2026-12-02 f #1"]
    assert led["objects"]["unknown 2026-12-02 f #2"]["maybe_same_as"] == []
    err, days = an.link_error(led["objects"]["unknown 2026-12-01 f #1"]["sightings"][0],
                              led["objects"]["unknown 2026-12-02 f #1"]["sightings"][0])
    assert days == 1.0 and err < 30
