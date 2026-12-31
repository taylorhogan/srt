"""Cloning the template's target container once per slot (nina_sequence_gen).

A synthetic template with the same shape N.I.N.A writes -- Newtonsoft $id /
$ref reference tracking, a TargetAreaContainer holding one
DeepSkyObjectContainer, WaitForTime / TimeCondition nodes, an ExternalScript
prototype -- because the real one lives outside the repo. What must hold:
every $id unique, every $ref resolvable, each clone patched for its own
target and window, and the hand-over scripts on the second slot only.
"""
import json
import pytest
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nina_gen import nina_sequence_gen as g  # noqa: E402

NS = "NINA.Sequencer"


def _se(idn, filt_id, iters):
    return {"$id": str(idn), "$type": f"{NS}.SequenceItem.Imaging.SmartExposure, {NS}",
            "Conditions": {"$id": str(idn + 1), "$type": "x", "$values": [
                {"$id": str(idn + 2), "$type": f"{NS}.Conditions.LoopCondition, {NS}",
                 "Iterations": iters, "CompletedIterations": 0}]},
            "Items": {"$id": str(idn + 3), "$type": "x", "$values": [
                {"$id": str(idn + 4), "$type": f"{NS}.SequenceItem.FilterWheel.SwitchFilter, {NS}",
                 "Filter": {"$id": str(idn + 5), "$type": "NINA.Core.Model.Equipment.FilterInfo, NINA.Core",
                            "_name": filt_id, "_position": 1}},
                {"$id": str(idn + 6), "$type": f"{NS}.SequenceItem.Imaging.TakeExposure, {NS}",
                 "ExposureTime": 300.0}]},
            "Triggers": {"$id": str(idn + 7), "$type": "x", "$values": [
                {"$id": str(idn + 8), "$type": f"{NS}.Trigger.Guider.DitherAfterExposures, {NS}",
                 "AfterExposures": 1}]},
            "Parent": {"$ref": "29"}}          # the IMAGING container


def _template():
    dso = {"$id": "20", "$type": f"{NS}.Container.DeepSkyObjectContainer, {NS}",
           "Name": "M 94",
           "Target": {"$id": "21", "$type": "NINA.Astrometry.InputTarget, NINA.Astrometry",
                      "TargetName": "M 94", "PositionAngle": 0.0,
                      "InputCoordinates": {"$id": "22", "$type": "NINA.Astrometry.InputCoordinates, NINA.Astrometry",
                                           "RAHours": 12, "RAMinutes": 50, "RASeconds": 0,
                                           "NegativeDec": False, "DecDegrees": 41, "DecMinutes": 0, "DecSeconds": 0}},
           "Conditions": {"$id": "23", "$type": "x", "$values": [
               {"$id": "24", "$type": f"{NS}.Conditions.TimeCondition, {NS}", "Hours": 4, "Minutes": 3, "Seconds": 57, "MinutesOffset": 0}]},
           "Items": {"$id": "25", "$type": "x", "$values": [
               {"$id": "26", "$type": f"{NS}.Container.SequentialContainer, {NS}", "Name": "Wait",
                "Items": {"$id": "27", "$type": "x", "$values": [
                    {"$id": "28", "$type": f"{NS}.SequenceItem.Utility.WaitForTime, {NS}",
                     "Hours": 21, "Minutes": 13, "Seconds": 0, "MinutesOffset": -10,
                     "SelectedProvider": {"$id": "60", "$type": f"{NS}.Utility.DateTimeProvider.NauticalDuskProvider, {NS}"},
                     "Parent": {"$ref": "26"}},
                    {"$id": "62", "$type": f"{NS}.SequenceItem.Platesolving.Center, {NS}",
                     "Inherited": True, "Parent": {"$ref": "26"}},
                    {"$id": "61", "$type": f"{NS}.SequenceItem.Autofocus.RunAutofocus, {NS}",
                     "Parent": {"$ref": "26"}}]},
                "Parent": {"$ref": "20"}},
               {"$id": "29", "$type": f"{NS}.Container.SequentialContainer, {NS}", "Name": "IMAGING",
                "Items": {"$id": "30", "$type": "x", "$values": [_se(31, "Ha", 20), _se(40, "O-III", 30)]},
                "Parent": {"$ref": "20"}}]},
           "Parent": {"$ref": "10"}}
    end = {"$id": "50", "$type": f"{NS}.Container.SequentialContainer, {NS}", "Name": "end",
           "Items": {"$id": "51", "$type": "x", "$values": [
               {"$id": "52", "$type": "WhenPlugin.When.ExternalScript, WhenPlugin",
                "Script": '"C:\\\\x\\\\smessage.bat" "done"', "Parent": {"$ref": "50"}}]},
           "Parent": {"$ref": "10"}}
    return {"$id": "1", "$type": f"{NS}.Container.SequenceRootContainer, {NS}",
            "Items": {"$id": "2", "$type": "x", "$values": [
                {"$id": "10", "$type": f"{NS}.Container.TargetAreaContainer, {NS}", "Name": "Targets",
                 "Items": {"$id": "11", "$type": "x", "$values": [dso, end]}, "Parent": {"$ref": "1"}}]}}


def _ids_refs(node, ids, refs):
    if isinstance(node, dict):
        if "$id" in node:
            ids.append(node["$id"])
        if "$ref" in node:
            refs.append(node["$ref"])
        for v in node.values():
            _ids_refs(v, ids, refs)
    elif isinstance(node, list):
        for v in node:
            _ids_refs(v, ids, refs)


def _gen(tmp_path, slots, script="C:\\\\srt\\\\set_imaging_state.bat"):
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(_template()))
    out = tmp_path / "out.json"
    plans = g.generate_slots_sequence(tpl, slots, out, state_script=script, lint_scripts=False)
    return json.loads(out.read_text()), plans


SLOTS = [
    {"name": "squid", "ra_hours": 21.196, "dec_degrees": 59.95, "seconds": None,
     "start": datetime(2026, 9, 7, 21, 0), "end": datetime(2026, 9, 8, 2, 15)},
    {"name": "ngc7380", "ra_hours": 22.79, "dec_degrees": 58.1, "seconds": None,
     "start": datetime(2026, 9, 8, 2, 15), "end": datetime(2026, 9, 8, 4, 40)},
]


def test_two_slots_give_two_target_containers_with_sound_references(tmp_path):
    seq, plans = _gen(tmp_path, SLOTS)
    ids, refs = [], []
    _ids_refs(seq, ids, refs)
    assert len(ids) == len(set(ids)), "duplicate $id would alias two objects in N.I.N.A"
    assert set(refs) <= set(ids), sorted(set(refs) - set(ids))
    area = g._find_target_area(seq)
    dsos = [it for it in g._items_of(area) if g._short_type(it) == "DeepSkyObjectContainer"]
    assert [d["Name"] for d in dsos] == ["squid", "ngc7380"]
    assert [d["Target"]["TargetName"] for d in dsos] == ["squid", "ngc7380"]
    # the end container is still there, after both targets
    assert g._short_type(g._items_of(area)[-1]) == "SequentialContainer"
    assert len(plans) == 2


def test_every_slot_gets_a_hard_end_and_starts_are_untouched(tmp_path):
    """The last slot ends at its window end too (2026-09-10). The window end
    is the planner's: earliest of horizon, dawn and weather. Before this the
    last container kept the template's dawn and looped past the plan."""
    seq, _ = _gen(tmp_path, SLOTS)
    dsos = [it for it in g._items_of(g._find_target_area(seq))
            if g._short_type(it) == "DeepSkyObjectContainer"]
    prov_ids = set()
    for d, slot in zip(dsos, SLOTS):
        tc = g._find_first(d, "TimeCondition")
        assert (tc["Hours"], tc["Minutes"]) == (slot["end"].hour, slot["end"].minute)
        prov = tc["SelectedProvider"]
        # the fixed Time provider: defined once, the second slot $refs it
        if "$type" in prov:
            assert "TimeProvider" in prov["$type"]
            prov_ids.add(prov["$id"])
        else:
            assert prov["$ref"] in prov_ids
    # WaitForTime keeps the template's provider and offset in both slots
    for d in dsos:
        wt = g._find_first(d, "WaitForTime")
        assert wt["MinutesOffset"] == -10
    for d, slot in zip(dsos, SLOTS):
        ic = g._find_first(d, "InputCoordinates")
        assert ic["RAHours"] == int(slot["ra_hours"])
        assert ic["DecDegrees"] == int(slot["dec_degrees"])


def test_a_slot_without_an_end_keeps_the_templates_dawn(tmp_path):
    slots = [dict(SLOTS[0], end=None)]
    seq, _ = _gen(tmp_path, slots)
    d = g._find_first(g._find_target_area(seq), "DeepSkyObjectContainer")
    tc = g._find_first(d, "TimeCondition")
    assert (tc["Hours"], tc["Minutes"]) == (4, 3)
    assert "TimeProvider" not in tc.get("SelectedProvider", {}).get("$type", "")


def test_single_target_generate_sequence_takes_an_end(tmp_path):
    """The one-target path (scheduler single-slot night, webchat `sequence`)
    pins the same hard end; without end= it is the template's dawn."""
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(_template()))
    out = tmp_path / "out.json"
    end = datetime(2026, 9, 11, 1, 0)
    g.generate_sequence(tpl, "ngc7380", 22.79, 58.1, out, end=end, lint_scripts=False)
    seq = json.loads(out.read_text())
    d = g._find_first(g._find_target_area(seq), "DeepSkyObjectContainer")
    tc = g._find_first(d, "TimeCondition")
    assert (tc["Hours"], tc["Minutes"]) == (1, 0)
    assert "TimeProvider" in tc["SelectedProvider"]["$type"]
    ids, refs = [], []
    _ids_refs(seq, ids, refs)
    assert len(ids) == len(set(ids)) and set(refs) <= set(ids)
    g.generate_sequence(tpl, "ngc7380", 22.79, 58.1, out, lint_scripts=False)
    seq = json.loads(out.read_text())
    tc = g._find_first(g._find_first(g._find_target_area(seq), "DeepSkyObjectContainer"), "TimeCondition")
    assert (tc["Hours"], tc["Minutes"]) == (4, 3)


def test_hand_over_scripts_bracket_the_second_slots_setup_only(tmp_path):
    seq, _ = _gen(tmp_path, SLOTS)
    dsos = [it for it in g._items_of(g._find_target_area(seq))
            if g._short_type(it) == "DeepSkyObjectContainer"]
    first_setup = g._items_of(g._items_of(dsos[0])[0])
    second_setup = g._items_of(g._items_of(dsos[1])[0])
    assert not [i for i in first_setup if g._short_type(i) == "ExternalScript"]
    scripts = [i["Script"] for i in second_setup if g._short_type(i) == "ExternalScript"]
    assert scripts[0].endswith("DONE_MAIN") and scripts[-1].endswith("IN_MAIN")
    assert g._short_type(second_setup[0]) == "ExternalScript"
    assert g._short_type(second_setup[-1]) == "ExternalScript"
    # the injected items point at their own container as parent
    pid = g._items_of(dsos[1])[0]["$id"]
    assert all(i["Parent"]["$ref"] == pid for i in second_setup if g._short_type(i) == "ExternalScript")


def test_one_slot_is_the_plain_template_shape(tmp_path):
    seq, plans = _gen(tmp_path, SLOTS[:1])
    dsos = [it for it in g._items_of(g._find_target_area(seq))
            if g._short_type(it) == "DeepSkyObjectContainer"]
    assert len(dsos) == 1 and dsos[0]["Name"] == "squid" and len(plans) == 1
    assert not [i for i in g._items_of(g._items_of(dsos[0])[0]) if g._short_type(i) == "ExternalScript"]


def test_singleton_providers_are_referenced_not_duplicated(tmp_path):
    """N.I.N.A hands back ONE instance of each date-time provider; a second
    $id for it fails the load ("A different Id has already been assigned",
    2026-09-08). The clone must point back at the original."""
    seq, _ = _gen(tmp_path, SLOTS)
    providers, refs_to_60 = [], 0
    def walk(n):
        nonlocal refs_to_60
        if isinstance(n, dict):
            if "$id" in n and "DateTimeProvider" in n.get("$type", ""):
                providers.append(n["$id"])
            if n.get("$ref") == "60":
                refs_to_60 += 1
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    walk(seq)
    # one NauticalDuskProvider definition (the template's), the clone refers to it;
    # plus exactly one TimeProvider definition shared by both slots' hard ends
    # and one DuskProvider shared by both slots' astronomical-dusk waits
    assert providers.count("60") == 1 and len(providers) == 3
    assert refs_to_60 == 1


def test_no_reference_points_forward(tmp_path):
    """Newtonsoft resolves $ref against objects already read."""
    seq, _ = _gen(tmp_path, SLOTS)
    seen = set()
    def walk(n):
        if isinstance(n, dict):
            if "$id" in n:
                seen.add(n["$id"])
            if "$ref" in n:
                assert n["$ref"] in seen, "forward reference " + n["$ref"]
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    walk(seq)


def test_explicit_autofocus_only_in_the_first_slot(tmp_path):
    seq, _ = _gen(tmp_path, SLOTS)
    dsos = [it for it in g._items_of(g._find_target_area(seq))
            if g._short_type(it) == "DeepSkyObjectContainer"]
    def types(d):
        return [g._short_type(i) for i in g._items_of(g._items_of(d)[0])]
    assert "RunAutofocus" in types(dsos[0])
    assert "RunAutofocus" not in types(dsos[1])
    # the hand-over scripts still bracket the second slot's setup
    assert types(dsos[1])[0] == "ExternalScript" and types(dsos[1])[-1] == "ExternalScript"


def test_rotation_turns_center_into_center_and_rotate_for_that_slot_only(tmp_path):
    slots = [dict(SLOTS[0]), dict(SLOTS[1], rotation=90)]
    seq, _ = _gen(tmp_path, slots)
    dsos = [it for it in g._items_of(g._find_target_area(seq))
            if g._short_type(it) == "DeepSkyObjectContainer"]
    first, second = dsos
    assert g._find_first(first, "Center") is not None
    assert g._find_first(first, "CenterAndRotate") is None
    assert first["Target"]["PositionAngle"] == 0
    car = g._find_first(second, "CenterAndRotate")
    assert car is not None and car["PositionAngle"] == 90 and car["Inherited"] is True
    assert g._find_first(second, "Center") is None
    assert second["Target"]["PositionAngle"] == 90

def _setup_types(container):
    setup = next(it for it in container["Items"]["$values"]
                 if g._short_type(it) == "SequentialContainer")
    return setup, [g._short_type(it) for it in setup["Items"]["$values"]]


def test_every_slot_switches_to_l_before_centering(tmp_path):
    """2026-09-15 03:00: the second slot centred through the H-alpha filter the
    previous block left in the wheel and ASTAP failed every solve. Every
    slot's Center now follows a SwitchFilter L, parented to its setup
    container, with ids of its own."""
    seq, _ = _gen(tmp_path, SLOTS)
    targets = [it for it in seq["Items"]["$values"][0]["Items"]["$values"]
               if g._short_type(it) == "DeepSkyObjectContainer"]
    assert len(targets) == 2
    for t in targets:
        setup, types = _setup_types(t)
        i = next(i for i, ty in enumerate(types) if ty in ("Center", "CenterAndRotate"))
        assert types[i - 1] == "SwitchFilter"
        sw = setup["Items"]["$values"][i - 1]
        assert sw["Filter"]["_name"] == "L"
        assert sw["Parent"] == {"$ref": setup["$id"]}
    ids, refs = [], []
    _ids_refs(seq, ids, refs)
    assert len(ids) == len(set(ids))
    assert set(refs) <= set(ids)


def test_center_filter_copies_the_templates_own_l_and_is_idempotent(tmp_path):
    tpl = _template()
    # a prelude-style SwitchFilter L with the wheel's real settings
    tpl["Items"]["$values"].insert(0, {
        "$id": "90", "$type": f"{NS}.Container.StartAreaContainer, {NS}",
        "Items": {"$id": "91", "$type": "x", "$values": [
            {"$id": "92", "$type": f"{NS}.SequenceItem.FilterWheel.SwitchFilter, {NS}",
             "Filter": {"$id": "93", "$type": "NINA.Core.Model.Equipment.FilterInfo, NINA.Core",
                        "_name": "L", "_position": 0, "_autoFocusExposureTime": 12.0,
                        "_autoFocusBinning": {"$id": "94", "$type": "NINA.Core.Model.Equipment.BinningMode, NINA.Core",
                                              "X": 2, "Y": 2}},
             "Parent": {"$ref": "90"}}]},
        "Parent": {"$ref": "1"}})
    next_id = [g._max_id(tpl) + 1]
    assert g.ensure_center_filter(tpl, tpl, next_id) == 1
    assert g.ensure_center_filter(tpl, tpl, next_id) == 0          # already there
    dso = next(it for it in tpl["Items"]["$values"][1]["Items"]["$values"]
               if g._short_type(it) == "DeepSkyObjectContainer")
    setup, types = _setup_types(dso)
    sw = setup["Items"]["$values"][types.index("Center") - 1]
    f = sw["Filter"]
    assert f["_name"] == "L" and f["_position"] == 0
    assert f["_autoFocusExposureTime"] == 12.0                       # the wheel's own settings
    assert f["$id"] != "93" and f["_autoFocusBinning"]["$id"] != "94"   # fresh ids
    ids, refs = [], []
    _ids_refs(tpl, ids, refs)
    assert len(ids) == len(set(ids))


def test_single_target_generate_sequence_switches_to_l_before_centering(tmp_path):
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(_template()))
    out = tmp_path / "out.json"
    g.generate_sequence(tpl, "ngc7380", 22.79, 58.1, out, lint_scripts=False)
    seq = json.loads(out.read_text())
    dso = next(it for it in seq["Items"]["$values"][0]["Items"]["$values"]
               if g._short_type(it) == "DeepSkyObjectContainer")
    _, types = _setup_types(dso)
    i = next(i for i, ty in enumerate(types) if ty in ("Center", "CenterAndRotate"))
    assert types[i - 1] == "SwitchFilter"


THIRD = {"name": "m31", "ra_hours": 0.712, "dec_degrees": 41.27, "seconds": None,
         "start": datetime(2026, 9, 8, 4, 40), "end": datetime(2026, 9, 8, 5, 30)}


def test_three_slots_give_three_containers_each_later_one_bracketed(tmp_path):
    """2026-10-08: a third slot for Cepheid monitoring. Same shape as two."""
    seq, plans = _gen(tmp_path, SLOTS + [THIRD])
    dsos = [it for it in g._items_of(g._find_target_area(seq))
            if g._short_type(it) == "DeepSkyObjectContainer"]
    assert [d["Name"] for d in dsos] == ["squid", "ngc7380", "m31"] and len(plans) == 3
    ids, refs = [], []
    _ids_refs(seq, ids, refs)
    assert len(ids) == len(set(ids)) and set(refs) <= set(ids)
    for k, d in enumerate(dsos):
        setup = g._items_of(g._items_of(d)[0])
        scripts = [i["Script"] for i in setup if g._short_type(i) == "ExternalScript"]
        if k == 0:
            assert scripts == []
        else:
            assert scripts[0].endswith("DONE_MAIN") and scripts[-1].endswith("IN_MAIN")

# ------------------------------------------------------- parking across a gap
#
# horizon_rise is stubbed: it needs astroplan, the site config and the horizon
# file, none of which belong in a generator unit test (and astroplan is not on
# the CI runner). What is under test is the DECISION and the placement, given a
# rise time -- not the astronomy, which is the planner's own function.

def _slots(gap_minutes, monkeypatch):
    """Two slots; the second's target clears the horizon *gap_minutes* after
    the first slot's hard end."""
    from datetime import timedelta
    a_end = datetime(2026, 10, 9, 22, 0)
    monkeypatch.setattr(g, "horizon_rise",
                        lambda name, ra, dec, after: (a_end + timedelta(minutes=gap_minutes)
                                                      if name == "slot two" else after))
    return [
        {"name": "slot one", "ra_hours": 22.79, "dec_degrees": 58.13, "seconds": 7200,
         "start": datetime(2026, 10, 9, 20, 0), "end": a_end},
        {"name": "slot two", "ra_hours": 1.56, "dec_degrees": 30.66, "seconds": 7200,
         "start": a_end, "end": a_end + timedelta(hours=3)},
    ]


def _setup_items(path, slot_index):
    seq = json.loads(Path(path).read_text())
    area = g._find_target_area(seq)
    dso = [i for i in g._items_of(area) if g._short_type(i) == "DeepSkyObjectContainer"][slot_index]
    setup = next(i for i in g._items_of(dso) if g._short_type(i) == "SequentialContainer")
    return [g._short_type(i) for i in g._items_of(setup)]


def _generate(tmp_path, slots):
    tpl = tmp_path / "t.json"; tpl.write_text(json.dumps(_template()))
    out = tmp_path / "out.json"
    g.generate_slots_sequence(tpl, slots, out, lint_scripts=False)
    return out


def test_a_target_still_below_the_trees_parks_the_scope(tmp_path, monkeypatch):
    out = _generate(tmp_path, _slots(120, monkeypatch))
    kinds = _setup_items(out, 1)
    assert "ParkScope" in kinds and "UnparkScope" in kinds, kinds
    assert kinds.index("ParkScope") == 0, kinds
    moves = ("Tracking", "Center", "CenterAndRotate", "SwitchFilter", "RunAutofocus")
    first_move = min(i for i, k in enumerate(kinds) if k in moves)
    assert kinds.index("WaitForTime") < kinds.index("UnparkScope") < first_move, kinds
    assert "ParkScope" not in _setup_items(out, 0)      # slot 1 follows the prelude


def test_a_target_already_up_is_left_alone(tmp_path, monkeypatch):
    """The normal hand-over: 2026-10-07 read as a two-hour gap on paper and
    took 14 minutes, because the next target was already above the trees."""
    out = _generate(tmp_path, _slots(0, monkeypatch))
    assert "ParkScope" not in _setup_items(out, 1)


def test_a_short_wait_is_not_worth_two_slews(tmp_path, monkeypatch):
    out = _generate(tmp_path, _slots(10, monkeypatch))
    assert "ParkScope" not in _setup_items(out, 1)


def test_an_unanswerable_sky_does_not_park(tmp_path, monkeypatch):
    """horizon_rise returns None when the sky cannot be computed; a missing
    answer must not decide to park."""
    monkeypatch.setattr(g, "horizon_rise", lambda *a, **k: None)
    from datetime import timedelta
    a_end = datetime(2026, 10, 9, 22, 0)
    slots = [
        {"name": "slot one", "ra_hours": 22.79, "dec_degrees": 58.13, "seconds": 7200,
         "start": datetime(2026, 10, 9, 20, 0), "end": a_end},
        {"name": "slot two", "ra_hours": 1.56, "dec_degrees": 30.66, "seconds": 7200,
         "start": a_end, "end": a_end + timedelta(hours=3)},
    ]
    assert "ParkScope" not in _setup_items(_generate(tmp_path, slots), 1)


def test_the_gap_park_keeps_ids_unique_and_refs_resolvable(tmp_path, monkeypatch):
    out = _generate(tmp_path, _slots(120, monkeypatch))
    seq = json.loads(out.read_text())
    ids, refs = [], []
    def walk(n):
        if isinstance(n, dict):
            if "$id" in n: ids.append(n["$id"])
            if "$ref" in n: refs.append(n["$ref"])
            for v in n.values(): walk(v)
        elif isinstance(n, list):
            for v in n: walk(v)
    walk(seq)
    assert len(ids) == len(set(ids)), "duplicate $id"
    assert not set(refs) - set(ids), "dangling $ref"


def test_horizon_rise_works_after_midnight():
    """2026-10-09: the rise used to be None for any time past ~23:00 (wrong dark
    window), so no post-midnight slot was ever parked across its gap."""
    pytest.importorskip("astropy")
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    pytest.importorskip("configs.config")
    tz = ZoneInfo("America/New_York")
    # NGC 2146 (RA 6.31 h, Dec +78.4): behind the north-east limb at midnight,
    # clears it in the small hours.
    after = datetime(2026, 10, 10, 0, 0, tzinfo=tz)
    rise = g.horizon_rise("ngc2146", 6.3105, 78.357, after)
    assert rise is not None and timedelta(hours=1) < (rise - after) < timedelta(hours=5), rise
    # already up: the first sample
    up = g.horizon_rise("ngc7320", 22.601, 33.948, datetime(2026, 10, 9, 22, 0, tzinfo=tz))
    assert up is not None and (up - datetime(2026, 10, 9, 22, 0, tzinfo=tz)) < timedelta(minutes=6)


# ------------------------------------------------------------ read back (2026-10-14)

def _template4():
    """The synthetic template with FOUR exposure blocks, named as the real
    2026-08-31 template names them (Ha, O-III x3), so the default split applies."""
    t = _template()
    imaging = t["Items"]["$values"][0]["Items"]["$values"][0]["Items"]["$values"][1]
    assert imaging["Name"] == "IMAGING"
    imaging["Items"]["$values"] = [_se(31, "Ha", 20), _se(40, "O-III", 30),
                                   _se(70, "O-III", 30), _se(80, "O-III", 30)]
    return t


@pytest.fixture
def _galaxy_default(monkeypatch):
    monkeypatch.setattr(g, "_classify_object_type", lambda name: "galaxy")
    monkeypatch.setattr(g, "_need_plan", lambda *a, **k: None)
    monkeypatch.setattr(g, "_frame_overhead", lambda: 12.4)
    monkeypatch.setattr(g, "_max_seconds_for", lambda d: None)


def test_the_written_file_reads_back_as_the_returned_plans(tmp_path, _galaxy_default):
    """Operator's rule after the Ha night: after generating, read the file back."""
    slots = [{"name": "testgal1", "ra_hours": 22.6, "dec_degrees": 33.9, "seconds": 4 * 3600.0,
              "start": None, "end": None},
             {"name": "testgal2", "ra_hours": 6.3, "dec_degrees": 78.4, "seconds": 3 * 3600.0,
              "start": None, "end": None}]
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(_template4()))
    out = tmp_path / "out.json"
    plans = g.generate_slots_sequence(tpl, slots, out, state_script="C:\\\\x\\\\s.bat", lint_scripts=False)
    back = g.read_back(out)
    assert [b[0] for b in back] == ["testgal1", "testgal2"]
    # 4 h x 0.75 = 10800 s, half to L: 5400 / (300 + 12.4 s overhead) = 17; colour 1800 / 312.4 = 5
    assert plans[0] == {"L": 17, "R": 5, "G": 5, "B": 5}
    assert [b[1] for b in back] == [{f: n for f, n in p.items() if n > 0} for p in plans]
    assert all(set(b[2]) == set(b[1]) for b in back)       # an exposure length per written filter
    assert not list(tmp_path.glob("*.unverified*"))


def test_a_slots_filters_from_the_noon_plan_are_what_its_blocks_say(tmp_path, _galaxy_default):
    """C1: the plan record's ratio rides the spec as "filters" and the written
    blocks are that ratio over the slot's hours, read back (the proof)."""
    slots = [{"name": "testgal1", "ra_hours": 22.6, "dec_degrees": 33.9, "seconds": 4 * 3600.0,
              "start": None, "end": None, "filters": {"L": 4, "R": 1, "G": 1, "B": 1}},
             {"name": "testgal2", "ra_hours": 6.3, "dec_degrees": 78.4, "seconds": 3 * 3600.0,
              "start": None, "end": None}]
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(_template4()))
    out = tmp_path / "out.json"
    plans = g.generate_slots_sequence(tpl, slots, out, state_script="C:\\\\x\\\\s.bat", lint_scripts=False)
    # 4 h x 0.75 = 10800 s over 7 shares at 312.4 s a frame: 4/7 -> 19, 1/7 -> 4
    assert plans[0] == {"L": 19, "R": 4, "G": 4, "B": 4}
    assert plans[1] == {"L": 12, "R": 4, "G": 4, "B": 4}          # no preset: the type split
    back = g.read_back(out)
    assert [b[1] for b in back] == [{f: n for f, n in p.items() if n > 0} for p in plans]


def test_a_file_that_disagrees_with_the_plan_is_refused_and_not_left_on_disk(tmp_path, monkeypatch,
                                                                             _galaxy_default):
    from nina_gen.sequence_lint import SequenceLintError
    slots = [{"name": "testgal1", "ra_hours": 22.6, "dec_degrees": 33.9, "seconds": 4 * 3600.0,
              "start": None, "end": None}]
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(_template4()))
    out = tmp_path / "out.json"
    real = g.read_back
    monkeypatch.setattr(g, "read_back", lambda p: [(n, {"Ha": 99}, e) for n, _c, e in real(p)])
    with pytest.raises(SequenceLintError, match="file will shoot"):
        g.generate_slots_sequence(tpl, slots, out, state_script="C:\\\\x\\\\s.bat", lint_scripts=False)
    assert not out.exists() and not list(tmp_path.glob("*.unverified*"))


# --------------------------------------------------------------------------- exposure_s

_CAPS = {}     # {dso: max_hours} for the fake queue


@pytest.fixture
def _queue(monkeypatch):
    """A fake control.instructions holding {dso: (filter_plan, exposure_s)}."""
    import types
    import control
    table = {}
    _CAPS.clear()
    fake = types.SimpleNamespace(
        get_filter_plan=lambda d: (table.get(d) or (None, None))[0],
        get_exposure_plan=lambda d: (table.get(d) or (None, None))[1],
        get_rotation=lambda d: None,
        get_instruction_by_dso=lambda d: {"max_hours": _CAPS.get(d)})
    monkeypatch.setattr(g, "_frame_overhead", lambda: 12.4)
    monkeypatch.setitem(sys.modules, "control.instructions", fake)
    monkeypatch.setattr(control, "instructions", fake, raising=False)
    monkeypatch.setattr(g, "_need_plan", lambda *a, **k: None)
    return table


def _one_slot(name, hours=0.5):
    return [{"name": name, "ra_hours": 23.99, "dec_degrees": 61.09, "seconds": hours * 3600.0,
             "start": None, "end": None}]


def test_exposure_override_sets_the_frames_and_sizes_the_counts(tmp_path, _queue):
    _queue["ngc7790"] = ({"L": 2, "G": 1}, {"L": 10, "G": 20})
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(_template4()))
    out = tmp_path / "out.json"
    plans = g.generate_slots_sequence(tpl, _one_slot("ngc7790"), out, lint_scripts=False)
    # 0.5 h x 0.75 = 1350 s: L 2/3 = 900 s / 10 s, G 1/3 = 450 s / 20 s
    # With the 12.4 s per-frame overhead (2026-10-20): L 900 / 22.4 = 40,
    # G 450 / 32.4 = 13. Before it this was 90 + 22: ~50 minutes of work in 30.
    assert plans[0] == {"L": 40, "G": 13}
    (name, plan, exposures), = g.read_back(out)
    assert plan == {"L": 40, "G": 13} and exposures == {"L": 10.0, "G": 20.0}
    seq = json.loads(out.read_text())
    dithers = {g._filter_node(se)["_name"]: se["Triggers"]["$values"][0]["AfterExposures"]
               for se in g._collect_smart_exposures(seq) if g._iterations(se) > 0}
    assert dithers == {"L": 30, "G": 15}          # still one dither per 300 s


def test_no_override_keeps_the_templates_exposure(tmp_path, _queue):
    _queue["hubblev1"] = ({"L": 3, "G": 1}, None)
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(_template4()))
    out = tmp_path / "out.json"
    g.generate_slots_sequence(tpl, _one_slot("hubblev1", 1.0), out, lint_scripts=False)
    (_n, plan, exposures), = g.read_back(out)
    assert set(exposures.values()) == {300.0} and plan == {"L": 6, "G": 2}


def test_override_without_an_explicit_plan_is_ignored(tmp_path, _queue, monkeypatch):
    monkeypatch.setattr(g, "_classify_object_type", lambda name: "galaxy")
    _queue["testgal1"] = (None, {"L": 10})
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(_template4()))
    out = tmp_path / "out.json"
    g.generate_slots_sequence(tpl, _one_slot("testgal1", 4.0), out, lint_scripts=False)
    (_n, _plan, exposures), = g.read_back(out)
    assert set(exposures.values()) == {300.0}


def test_a_file_whose_exposures_disagree_is_refused(tmp_path, _queue, monkeypatch):
    from nina_gen.sequence_lint import SequenceLintError
    _queue["ngc7790"] = ({"L": 2, "G": 1}, {"L": 10, "G": 20})
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(_template4()))
    out = tmp_path / "out.json"
    real = g.read_back
    monkeypatch.setattr(g, "read_back",
                        lambda p: [(n, c, {f: 300.0 for f in e}) for n, c, e in real(p)])
    with pytest.raises(SequenceLintError, match="should expose"):
        g.generate_slots_sequence(tpl, _one_slot("ngc7790"), out, lint_scripts=False)
    assert not out.exists() and not list(tmp_path.glob("*.unverified*"))


def test_verify_written_catches_a_block_at_the_wrong_exposure():
    from nina_gen.sequence_lint import SequenceLintError
    se = _se(31, "R", 5)                          # the synthetic block sits at position 1 = R
    with pytest.raises(SequenceLintError, match="exposes 300 s"):
        g._verify_written({"x": [se]}, {"R": 5}, "ngc7790", {"R": 10})
    g._set_exposure_time(se, 10)
    g._verify_written({"x": [se]}, {"R": 5}, "ngc7790", {"R": 10})


def test_a_capped_target_is_sized_to_its_cap_not_its_whole_slot(tmp_path, _queue):
    """2026-10-20: slots are whole hours, so max_hours 0.5 got a full hour's
    frames. The block is now sized to the cap and ends early."""
    _queue["ngc7790"] = ({"L": 2, "G": 1}, {"L": 10, "G": 20})
    _CAPS["ngc7790"] = 0.5
    tpl = tmp_path / "tpl.json"
    tpl.write_text(json.dumps(_template4()))
    out = tmp_path / "out.json"
    plans = g.generate_slots_sequence(tpl, _one_slot("ngc7790", 1.0), out, lint_scripts=False)
    assert plans[0] == {"L": 40, "G": 13}        # the same as a 30-minute slot
    _CAPS["ngc7790"] = None
    plans = g.generate_slots_sequence(tpl, _one_slot("ngc7790", 1.0), out, lint_scripts=False)
    assert plans[0] == {"L": 80, "G": 27}        # uncapped: the whole hour


FOURTH = {"name": "ngc7790", "ra_hours": 23.99, "dec_degrees": 61.09, "seconds": None,
          "start": datetime(2026, 9, 8, 5, 30), "end": datetime(2026, 9, 8, 6, 0)}


def test_four_slots_give_four_containers_each_later_one_bracketed(tmp_path):
    """2026-10-20: max_slots 4, for two monitoring blocks in one gap."""
    seq, plans = _gen(tmp_path, SLOTS + [THIRD, FOURTH])
    dsos = [it for it in g._items_of(g._find_target_area(seq))
            if g._short_type(it) == "DeepSkyObjectContainer"]
    assert [d["Name"] for d in dsos] == ["squid", "ngc7380", "m31", "ngc7790"] and len(plans) == 4
    ids, refs = [], []
    _ids_refs(seq, ids, refs)
    assert len(ids) == len(set(ids)) and set(refs) <= set(ids)
    for k, d in enumerate(dsos[1:], 1):
        setup = g._items_of(g._items_of(d)[0])
        scripts = [i["Script"] for i in setup if g._short_type(i) == "ExternalScript"]
        assert scripts[0].endswith("DONE_MAIN") and scripts[-1].endswith("IN_MAIN")


def test_a_capped_slot_ends_at_its_start_plus_the_cap(tmp_path, monkeypatch):
    """2026-10-20: the counts size ONE pass and the container repeats passes to
    its hard end, so ngc7790's 30-minute pass ran 3.8 times in its 60-minute
    slot (191 frames). A capped target's hard end is now start + max_hours,
    and the next slot's parking decision measures from that earlier end."""
    monkeypatch.setattr(g, "_max_seconds_for", lambda d: 1800.0 if d == "squid" else None)
    seq, _ = _gen(tmp_path, SLOTS)
    dsos = [it for it in g._items_of(g._find_target_area(seq))
            if g._short_type(it) == "DeepSkyObjectContainer"]
    first = g._find_first(dsos[0], "TimeCondition")
    second = g._find_first(dsos[1], "TimeCondition")
    assert (first["Hours"], first["Minutes"]) == (21, 30)        # 21:00 + 30 min, not 02:15
    assert (second["Hours"], second["Minutes"]) == (4, 40)       # uncapped: its own end


def test_a_cap_longer_than_the_slot_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "_max_seconds_for", lambda d: 99 * 3600.0)
    seq, _ = _gen(tmp_path, SLOTS)
    dsos = [it for it in g._items_of(g._find_target_area(seq))
            if g._short_type(it) == "DeepSkyObjectContainer"]
    tc = g._find_first(dsos[0], "TimeCondition")
    assert (tc["Hours"], tc["Minutes"]) == (2, 15)


def test_a_capped_slot_also_stops_its_cap_after_it_really_starts(tmp_path, monkeypatch):
    """2026-10-25: the first slot does not wait for its planned start, so
    ngc7790 (planned 21:00, 30-min cap) imaged 19:43-21:28 -- five passes,
    nine autofocus runs. A TimeSpanCondition of the cap now sits beside the
    clock end on the slot's own loop container; uncapped slots get none."""
    monkeypatch.setattr(g, "_max_seconds_for", lambda d: 1800.0 if d == "squid" else None)
    seq, _ = _gen(tmp_path, SLOTS)
    dsos = [it for it in g._items_of(g._find_target_area(seq))
            if g._short_type(it) == "DeepSkyObjectContainer"]
    span = g._find_first(dsos[0], "TimeSpanCondition")
    assert span is not None and span["$type"] == g.TIME_SPAN_TYPE
    assert (span["Hours"], span["Minutes"], span["Seconds"]) == (0, 30, 0)
    loops = []

    def find(o):
        if isinstance(o, dict):
            vals = (o.get("Conditions") or {}).get("$values", []) if isinstance(o.get("Conditions"), dict) else []
            if any(g._short_type(x) == "TimeCondition" for x in vals):
                loops.append([g._short_type(x) for x in vals])
            for v in o.values():
                find(v)
        elif isinstance(o, list):
            for v in o:
                find(v)
    find(dsos[0])
    assert loops and all("TimeSpanCondition" in types for types in loops)   # beside the clock end
    assert span["Parent"]["$ref"] is not None
    assert g._find_first(dsos[1], "TimeSpanCondition") is None      # uncapped
    ids, refs = [], []
    _ids_refs(seq, ids, refs)
    assert len(ids) == len(set(ids)) and set(refs) <= set(ids)


def test_a_hard_end_after_the_clocks_fall_back_is_written_in_the_new_wall_clock(tmp_path):
    """The planner's grid keeps the evening's -04:00 through the night; N.I.N.A
    reads its own clock, which is EST after 02:00 EDT on 2026-11-01. The
    slot end 06:00-04:00 is 05:00 EST and must be written as 5."""
    from datetime import timedelta, timezone
    edt = timezone(timedelta(hours=-4))
    slots = [
        {"name": "melotte15", "ra_hours": 2.55, "dec_degrees": 61.45, "seconds": None,
         "start": datetime(2026, 10, 31, 22, 0, tzinfo=edt), "end": datetime(2026, 11, 1, 2, 0, tzinfo=edt)},
        {"name": "ic410", "ra_hours": 5.37, "dec_degrees": 33.5, "seconds": None,
         "start": datetime(2026, 11, 1, 2, 0, tzinfo=edt), "end": datetime(2026, 11, 1, 6, 0, tzinfo=edt)},
    ]
    seq, _ = _gen(tmp_path, slots)
    dsos = [it for it in g._items_of(g._find_target_area(seq))
            if g._short_type(it) == "DeepSkyObjectContainer"]
    ends = [(g._find_first(d, "TimeCondition")["Hours"], g._find_first(d, "TimeCondition")["Minutes"]) for d in dsos]
    assert ends[1] == (5, 0)                      # 10:00 UTC is 05:00 EST on the PC's clock
    assert ends[0] == (1, 0)                      # 06:00 UTC is 01:00 EST: the repeated hour reads early, never late
    # A summer instant is unchanged, and a naive one is wall-clock already.
    summer = datetime(2026, 7, 10, 3, 30, tzinfo=edt)
    assert (g.wall_clock(summer).hour, g.wall_clock(summer).minute) == (3, 30)
    naive = datetime(2026, 11, 1, 6, 0)
    assert g.wall_clock(naive) is naive and g.wall_clock(None) is None


# ------------------------------- the real timeline and astronomical dusk (11-16)

def test_the_first_exposure_waits_for_astronomical_dusk_after_the_autofocus(tmp_path):
    seq, _ = _gen(tmp_path, SLOTS)
    area = g._find_target_area(seq)
    dsos = [i for i in g._items_of(area) if g._short_type(i) == "DeepSkyObjectContainer"]
    for dso in dsos:
        setup = g._setup_of(dso)
        items = g._items_of(setup)
        waits = [i for i in items if g._short_type(i) == "WaitForTime"]
        dusk = waits[-1]
        prov = dusk["SelectedProvider"]
        # the first slot defines the provider, the second refers to it
        assert "DuskProvider" in prov.get("$type", "") or "$ref" in prov
        assert dusk["MinutesOffset"] == 0
        kinds = [g._short_type(i) for i in items]
        if "RunAutofocus" in kinds:
            assert kinds.index("RunAutofocus") + 1 == items.index(dusk)


def test_a_capped_slot_ending_early_parks_across_the_real_gap(tmp_path, monkeypatch):
    """2026-11-15: hubblev1 capped at 1 h ended at 19:25 on its TimeSpan, not
    its planned 22:00, and ngc1055 rose at 20:45: 80 minutes tracking a dead
    field, roof open, because the gap was judged from 22:00."""
    from datetime import timedelta
    monkeypatch.setattr(g, "astro_dusk", lambda near: datetime(2026, 11, 15, 18, 13))
    monkeypatch.setattr(g, "_max_seconds_for", lambda name: 3600 if name == "capped" else None)
    rise2 = datetime(2026, 11, 15, 20, 45)
    monkeypatch.setattr(g, "horizon_rise",
                        lambda name, ra, dec, after: max(after, rise2) if name == "late riser" else after)
    slots = [
        {"name": "capped", "ra_hours": 0.71, "dec_degrees": 41.3, "seconds": 3600,
         "start": datetime(2026, 11, 15, 21, 0), "end": datetime(2026, 11, 15, 22, 0)},
        {"name": "late riser", "ra_hours": 2.7, "dec_degrees": 0.4, "seconds": 7200,
         "start": datetime(2026, 11, 15, 22, 0), "end": datetime(2026, 11, 16, 0, 0)},
    ]
    out = _generate(tmp_path, slots)
    assert "ParkScope" in _setup_items(out, 1)


def test_simulated_timeline_starts_at_dusk_and_caps_from_the_real_start():
    from datetime import timedelta
    dusk = datetime(2026, 11, 15, 18, 13)
    slots = [{"name": "a", "start": datetime(2026, 11, 15, 19)},
             {"name": "b", "start": datetime(2026, 11, 15, 21)},
             {"name": "c", "start": datetime(2026, 11, 15, 22)}]
    ends = [datetime(2026, 11, 15, 19, 30), datetime(2026, 11, 15, 22), datetime(2026, 11, 16)]
    caps = [1800, 3600, None]
    rises = {"a": None, "b": None, "c": datetime(2026, 11, 15, 20, 45)}
    tl = g.simulate_timeline(slots, ends, caps, dusk,
                             lambda sl, after: max(after, rises[sl["name"]]) if rises[sl["name"]] else None)
    assert tl[0] == (dusk, dusk + timedelta(minutes=30), 0.0)
    assert tl[1][0] == dusk + timedelta(minutes=30) and tl[1][1] == dusk + timedelta(minutes=90)
    assert tl[2][0] == rises["c"] and tl[2][2] == (rises["c"] - tl[1][1]).total_seconds()


def test_simulated_timeline_ends_a_slot_when_its_target_sets_behind_the_trees():
    """2026-11-16: NGC 1055's AboveHorizonCondition ended it at 23:15, behind
    the south-south-west trees, against a 00:00 clock end; the next slot
    starts there, and a set after the clock end changes nothing."""
    slots = [{"name": "ngc1055", "start": datetime(2026, 11, 16, 21)},
             {"name": "ic405", "start": datetime(2026, 11, 17, 0)}]
    ends = [datetime(2026, 11, 17, 0), datetime(2026, 11, 17, 4)]
    sets = {"ngc1055": datetime(2026, 11, 16, 23, 15), "ic405": datetime(2026, 11, 17, 5)}
    tl = g.simulate_timeline(slots, ends, [None, None], datetime(2026, 11, 16, 20, 41),
                             lambda sl, after: after, lambda sl, after: sets[sl["name"]])
    assert tl[0][1] == sets["ngc1055"]
    assert tl[1][0] == sets["ngc1055"] and tl[1][1] == ends[1]
    # No set_fn: the clock ends, as before.
    tl = g.simulate_timeline(slots, ends, [None, None], datetime(2026, 11, 16, 20, 41), lambda sl, after: after)
    assert tl[0][1] == ends[0]


def test_a_gap_park_gets_a_roof_check_before_its_unpark(tmp_path, monkeypatch):
    """2026-12-12: the unpark after a gap park is N.I.N.A's own instruction and
    asked nobody about the roof. The check sits immediately before it and
    aborts the sequence when it fails."""
    tpl = tmp_path / "t.json"; tpl.write_text(json.dumps(_template()))
    out = tmp_path / "out.json"
    g.generate_slots_sequence(tpl, _slots(120, monkeypatch), out, lint_scripts=False,
                              roof_check_script="C:\\x\\handover_roof_check.bat")
    seq = json.loads(out.read_text())
    area = g._find_target_area(seq)
    dso = [i for i in g._items_of(area) if g._short_type(i) == "DeepSkyObjectContainer"][1]
    setup = next(i for i in g._items_of(dso) if g._short_type(i) == "SequentialContainer")
    items = g._items_of(setup)
    kinds = [g._short_type(i) for i in items]
    at = kinds.index("UnparkScope")
    check = items[at - 1]
    assert g._short_type(check) == "ExternalScript", kinds
    assert check["Script"] == '"C:\\x\\handover_roof_check.bat" 2'
    assert check["ErrorBehavior"] == g.ABORT_ON_ERROR == 2
    assert check["Parent"] == {"$ref": setup["$id"]}
    assert kinds.index("ParkScope") == 0
    # no script given, no check: the sequence is what it was
    assert "ExternalScript" not in _setup_items(_generate(tmp_path, _slots(120, monkeypatch)), 1)


def test_no_gap_park_no_roof_check(tmp_path, monkeypatch):
    tpl = tmp_path / "t.json"; tpl.write_text(json.dumps(_template()))
    out = tmp_path / "out.json"
    g.generate_slots_sequence(tpl, _slots(5, monkeypatch), out, lint_scripts=False,
                              roof_check_script="C:\\x\\handover_roof_check.bat")
    kinds = _setup_items(out, 1)
    assert "UnparkScope" not in kinds and "ExternalScript" not in kinds, kinds


# ---------------------------------------------------------------- a start the forecast delayed (2026-12-31)

def _held_slots(monkeypatch, hold_first=None, hold_second=None):
    monkeypatch.setattr(g, "horizon_rise", lambda name, ra, dec, after: after)
    monkeypatch.setattr(g, "horizon_set", lambda *a, **k: None)
    monkeypatch.setattr(g, "astro_dusk", lambda near: datetime(2026, 12, 31, 18, 10))
    monkeypatch.setattr(g, "_max_seconds_for", lambda name: None)
    s = [{"name": "menkalinanfiber", "ra_hours": 5.94, "dec_degrees": 44.84, "seconds": None,
          "start": datetime(2026, 12, 31, 23), "end": datetime(2027, 1, 1, 0)},
         {"name": "capellafiber", "ra_hours": 5.23, "dec_degrees": 45.89, "seconds": None,
          "start": datetime(2027, 1, 1, 0), "end": datetime(2027, 1, 1, 1)}]
    if hold_first:
        s[0]["hold_until"] = hold_first
    if hold_second:
        s[1]["hold_until"] = hold_second
    return s


def _setup_nodes(path, slot_index):
    seq = json.loads(Path(path).read_text())
    area = g._find_target_area(seq)
    dso = [i for i in g._items_of(area) if g._short_type(i) == "DeepSkyObjectContainer"][slot_index]
    return g._items_of(next(i for i in g._items_of(dso) if g._short_type(i) == "SequentialContainer"))


def test_a_held_first_slot_waits_at_its_planned_start_before_it_touches_the_mount(tmp_path, monkeypatch):
    """2026-12-31: the plan put the first target at 23:00 behind cloud forecast
    for 20:00-22:00; the sequence would have started it at 20:20, when it
    cleared the trees."""
    out = _generate(tmp_path, _held_slots(monkeypatch, hold_first=datetime(2026, 12, 31, 23)))
    nodes = _setup_nodes(out, 0)
    kinds = [g._short_type(n) for n in nodes]
    held = [n for n in nodes if g._short_type(n) == "WaitForTime"
            and (n["Hours"], n["Minutes"], n["MinutesOffset"]) == (23, 0, 0)]
    assert len(held) == 1, kinds
    seq = json.loads(Path(out).read_text())
    prov = held[0]["SelectedProvider"]
    prov_type = prov.get("$type") or g._index_ids(seq)[prov["$ref"]]["$type"]
    assert prov_type == g.TIME_PROVIDER_TYPE
    moves = ("Tracking", "Center", "CenterAndRotate", "SwitchFilter", "RunAutofocus", "WaitUntilAboveHorizon")
    assert nodes.index(held[0]) < min(i for i, k in enumerate(kinds) if k in moves), kinds
    assert "ParkScope" not in kinds                      # it waits where the start sequence left it
    # ...and the timeline says so: 23:00, not dusk; the second follows the first's end.
    assert g.LAST_TIMELINE[0]["start"] == datetime(2026, 12, 31, 23)
    assert g.LAST_TIMELINE[1]["start"] == datetime(2027, 1, 1, 0)


def test_no_hold_writes_the_sequence_it_always_wrote(tmp_path, monkeypatch):
    out = _generate(tmp_path, _held_slots(monkeypatch))
    for k in (0, 1):
        assert not [n for n in _setup_nodes(out, k) if g._short_type(n) == "WaitForTime"
                    and (n.get("SelectedProvider") or {}).get("$type") == g.TIME_PROVIDER_TYPE]
    assert g.LAST_TIMELINE[0]["start"] == datetime(2026, 12, 31, 18, 10)


def test_a_held_later_slot_is_parked_across_its_hold(tmp_path, monkeypatch):
    """A later slot's hold is a gap like any other: the scope parks when the
    slot before it ends and unparks after the wait."""
    s = _held_slots(monkeypatch, hold_second=datetime(2027, 1, 1, 0))
    s[0]["start"], s[0]["end"] = datetime(2026, 12, 31, 19), datetime(2026, 12, 31, 20)
    out = _generate(tmp_path, s)
    kinds = [g._short_type(n) for n in _setup_nodes(out, 1)]
    assert kinds.index("ParkScope") == 0 and "UnparkScope" in kinds, kinds
    waits = [i for i, n in enumerate(_setup_nodes(out, 1)) if g._short_type(n) == "WaitForTime"
             and (n["Hours"], n["Minutes"]) == (0, 0)]
    assert waits and waits[0] < kinds.index("UnparkScope"), kinds
    assert g.LAST_TIMELINE[1]["start"] == datetime(2027, 1, 1, 0)


def test_simulated_timeline_holds_a_slot_and_asks_the_rise_from_the_hold():
    hold = datetime(2026, 12, 31, 23)
    slots = [{"name": "a", "hold_until": hold}, {"name": "b"}]
    ends = [datetime(2027, 1, 1, 0), datetime(2027, 1, 1, 1)]
    asked = []

    def rise(sl, after):
        asked.append((sl["name"], after))
        return after
    tl = g.simulate_timeline(slots, ends, [3600, None], datetime(2026, 12, 31, 18, 10), rise)
    assert tl[0][:2] == (hold, datetime(2027, 1, 1, 0)) and asked[0] == ("a", hold)
    assert tl[1][0] == datetime(2027, 1, 1, 0) and tl[1][2] == 0.0
    # A hold already passed changes nothing.
    tl = g.simulate_timeline([{"name": "a", "hold_until": datetime(2026, 12, 31, 17)}], [ends[0]], [None],
                             datetime(2026, 12, 31, 18, 10), lambda sl, after: after)
    assert tl[0][0] == datetime(2026, 12, 31, 18, 10)


def test_the_one_target_path_holds_too(tmp_path):
    tpl = tmp_path / "t.json"; tpl.write_text(json.dumps(_template()))
    out = tmp_path / "out.json"
    g.generate_sequence(tpl, "M 94", 12.8, 41.0, out, end=datetime(2027, 1, 1, 2), lint_scripts=False,
                        hold=datetime(2026, 12, 31, 23))
    assert [(n["Hours"], n["Minutes"]) for n in _setup_nodes(out, 0) if g._short_type(n) == "WaitForTime"
            and n["MinutesOffset"] == 0 and n["Hours"] == 23] == [(23, 0)]
