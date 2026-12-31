"""slot_plan.py -- fit up to max_slots targets into one night's dark hours.

    slots = plan_slots(rows, dark_hours, weather_by_hour)

Pure: hours in, slots out. No astronomy here; ``rows`` are exactly what
iris_astronomy.astro_dso_visibility.rank_targets_tonight returns, one per
waiting target, best first:

    (dso_name, good_count, max_alt, dso_type, start_time, symbols, priority)

where ``symbols[i]`` is "+" if the target is above the treeline in
``dark_hours[i]`` and ``weather_by_hour[dark_hours[i].hour]`` says whether
that hour's forecast is acceptable. A GOOD hour is both.

WHY. A one-target night leaves the tail of the dark window unused. Measured
2026-09-06/07: the squid sequence ended 02:16, astronomical dawn 04:46 -- 2.5
of 7.9 dark hours idle, and the window grows to 9 h by October. A second slot
in that tail is a free extra night every three on a target that is counted in
nights.

RULES (the small version of the architecture plan's Phase 7 slot-fitting;
one roof open, one prelude, one set of flats -- only the main section gets a
second target):

  * Slot 1 is the first row: rank_targets_tonight already sorts operator pins
    (priority > 5) first, then good hours, then altitude.
  * Slot 2 is the row with the most good hours OUTSIDE slot 1's window, pins
    first, needing at least ``min_slot_hours`` of them. For a PINNED
    candidate both orders are tried -- a pinned target that sets early may
    deserve to go first -- and the order with more total good hours wins.
  * A slot's window is its first good hour to the hour after its last good
    hour, clipped by the other slot. The end is a hard TimeCondition in the
    sequence, so a slot that runs long cannot eat the next one.
  * Two PINS that overlap all night split it: slot 2 starts at the later of
    its own first good hour and the point where slot 1 has had at least half
    its hours, and both halves must clear ``min_slot_hours``. An unpinned
    candidate never takes hours slot 1 could use.
  * If no second target clears the bar the plan is one slot, exactly as
    before. A second slot is a bonus, never a reason to lower the bar.
  * A THIRD slot (2026-10-08, ``max_slots`` 3; the winter nights are long
    enough, and it is where a short Cepheid-monitoring block will go) fills
    whatever the first two leave: the gap before slot 1, between them, or
    after slot 2. It is the candidate with the most good hours in one gap,
    pins first, needing ``min_slot_hours`` there, and it never takes an hour
    the first two slots could use. The same rule would give a fourth.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional


# An hour of the grid is dark when at least this much of it is before
# astronomical dawn (dark_hour_grid, 2026-11-11). The grid used to admit any
# hour that STARTED before dawn: with dawn at 05:00:30 the 05:00 hour was in,
# the last slot ended 06:00, and NGC 2276's final hour on 11-10/11 was shot
# with the sky rising from 460 to 4600 ADU a frame. Now the hour is in when
# half of it is dark, and the slot's end is clipped to the dawn minute
# (plan_slots dark_end), so nothing is planned past astronomical dawn.
MIN_DARK_MINUTES = 30


def dark_hour_grid(start_of_dark: datetime, end_of_dark: datetime,
                   min_dark_minutes: int = MIN_DARK_MINUTES) -> list:
    """The night's planning hours: whole clock hours from the first one that
    begins after astronomical dusk to the last with *min_dark_minutes* of dark
    left before astronomical dawn. Pure."""
    t = start_of_dark.replace(minute=0, second=0, microsecond=0)
    if t < start_of_dark:
        t += timedelta(hours=1)
    out = []
    while t + timedelta(minutes=min_dark_minutes) <= end_of_dark:
        out.append(t)
        t += timedelta(hours=1)
    return out


def _clip_end(slot: "Slot", dark_end) -> "Slot":
    """The slot ended at astronomical dawn when its hour runs past it."""
    if dark_end is None or slot.end <= dark_end or slot.start >= dark_end:
        return slot
    return Slot(slot.name, slot.start, dark_end, slot.good_hours, slot.priority,
                getattr(slot, "filters", None))


@dataclass(frozen=True)
class Slot:
    name: str
    start: datetime          # first good hour (inclusive)
    end: datetime            # hard end (exclusive)
    good_hours: int          # good hours inside [start, end)
    priority: int = 5
    # The filter ratio the noon plan decided for this slot (control/night_plan
    # apply_filters, C1 2026-10-30), or None when the generator decides.
    # Carried, never computed here: the slot planner knows nothing of filters.
    filters: Optional[dict] = None
    # The sequence must not begin this slot before this instant (cloud_holds,
    # 2026-12-31): the planner chose `start` because the hour before it is
    # forecast cloudy, and N.I.N.A, left alone, starts a slot the moment the
    # one before it ends and its target is up.
    hold_until: Optional[datetime] = None

    @property
    def seconds(self) -> float:
        return self.good_hours * 3600.0


def _good_flags(row, dark_hours, weather_by_hour):
    symbols = row[5]
    return [symbols[i] == "+" and bool(weather_by_hour.get(dt.hour, False))
            for i, dt in enumerate(dark_hours)]


def _window(flags, dark_hours, lo=None, hi=None):
    """(start, end, count) of the good hours in [lo, hi), or None."""
    idx = [i for i, ok in enumerate(flags) if ok
           and (lo is None or dark_hours[i] >= lo)
           and (hi is None or dark_hours[i] < hi)]
    if not idx:
        return None
    start = dark_hours[idx[0]]
    end = dark_hours[idx[-1]] + timedelta(hours=1)
    if hi is not None and end > hi:
        end = hi
    return start, end, len(idx)


def window_for(row, dark_hours, weather_by_hour, dark_end=None) -> Optional[Slot]:
    """One target's whole usable window tonight as a Slot, or None.

    The end is the hour after the last GOOD hour -- above the treeline, inside
    the dark hours and forecast clear -- so it is the earliest of horizon,
    dawn and weather. This is the hard end a sequence gets for that target
    whether it runs alone or last in a two-slot night. *dark_end* is
    astronomical dawn: a window whose last hour straddles it ends there.
    """
    if not dark_hours:
        return None
    w = _window(_good_flags(row, dark_hours, weather_by_hour), dark_hours)
    if w is None:
        return None
    return _clip_end(Slot(row[0], w[0], w[1], w[2], int(row[6])), dark_end)


def plan_slots(rows, dark_hours, weather_by_hour, min_slot_hours: float = 2.0,
               max_slots: int = 2, max_hours: Optional[dict] = None,
               dark_end: Optional[datetime] = None) -> list:
    """The night's slots, in the order they run. Empty if nothing is usable.

    *dark_end* is astronomical dawn (2026-11-11): the slot whose last planning
    hour straddles it ends at that minute, not at the top of the next hour.

    *max_hours* is {dso_name: hours} for targets that want only a short
    block a night (the instruction's ``max_hours``; 2026-10-08, for the M31
    Cepheid monitor). A capped target is never a main slot: it fills a gap
    the main slots leave, trimmed to its cap and centred in the gap's good
    hours, and its own cap stands in for ``min_slot_hours`` when smaller.
    If it is PINNED and the main slots leave it no gap, its block is reserved
    at an edge of the night instead -- dusk or dawn, whichever side its good
    run is longer (the proxy for where it is higher) -- and the main slots
    are planned around that; several pinned ones stack inward from the edge
    in rank order. An unpinned capped target is simply skipped on such a
    night.
    """
    if not rows or not dark_hours:
        return []
    caps = {k: float(v) for k, v in (max_hours or {}).items() if v}
    plan = _plan_main_and_gaps(rows, dark_hours, weather_by_hour, min_slot_hours, max_slots, caps)
    placed = {s.name for s in plan}
    missing = [r for r in rows if r[0] in caps and int(r[6]) > 5 and r[0] not in placed]
    if missing and plan:
        # Every pinned one gets its block, in rank order, each at an edge of
        # what the earlier ones left, so they stack inward from dusk or dawn
        # (2026-11-02: only the first was reserved, and with one main target
        # filling the night ngc7790 lost to V1 every night).
        wx = dict(weather_by_hour)
        reserved = []
        head, tail = 0, len(dark_hours) - 1

        def clouded(i):
            return not wx.get(dark_hours[i].hour, False)

        for r in missing:
            # An hour the forecast clouds is lost to every target, so the edge
            # is the first and last CLEAR hour of what is left (2026-11-03: a
            # cloudy 19:00 put the edge there and both Cepheids lost the night
            # though 20:00 was clear for them).
            while head <= tail and clouded(head):
                head += 1
            while tail >= head and clouded(tail):
                tail -= 1
            if len(reserved) >= max_slots - 1 or head > tail:
                break
            n = max(1, int(caps[r[0]]))
            f = _good_flags(r, dark_hours, wx)[head:tail + 1]
            head_ok = len(f) >= n and all(f[:n])
            tail_ok = len(f) >= n and all(f[-n:])
            head_run = next((i for i, ok in enumerate(f) if not ok), len(f))
            tail_run = next((i for i, ok in enumerate(reversed(f)) if not ok), len(f))
            edge = None
            if head_ok and (not tail_ok or head_run >= tail_run):
                edge = list(range(head, head + n))
                head += n
            elif tail_ok:
                edge = list(range(tail + 1 - n, tail + 1))
                tail -= n
            if not edge:
                continue
            reserved.append(Slot(r[0], dark_hours[edge[0]], dark_hours[edge[-1]] + timedelta(hours=1),
                                 n, int(r[6])))
            # Those hours read as bad weather to everyone else, so the main
            # plan is laid out in what is left (an edge leaves no hole).
            for i in edge:
                wx[dark_hours[i].hour] = False
        if reserved:
            names = {x.name for x in reserved}
            others = [x for x in rows if x[0] not in names]
            rest = _plan_main_and_gaps(others, dark_hours, wx, min_slot_hours, max_slots - len(reserved), caps)
            plan = sorted(rest + reserved, key=lambda x: x.start)
    return [_clip_end(s, dark_end) for s in plan]


def _plan_main_and_gaps(rows, dark_hours, weather_by_hour, min_slot_hours, max_slots, caps) -> list:
    """Main slots by the two-slot rules, then gaps filled (capped targets only here)."""
    flags = {r[0]: _good_flags(r, dark_hours, weather_by_hour) for r in rows}
    main_rows = [r for r in rows if r[0] not in caps]
    plan = _plan_two(main_rows, flags, dark_hours, weather_by_hour, min_slot_hours, max_slots) \
        if main_rows else []
    while len(plan) < max_slots:
        extra = _fill_a_gap(rows, flags, plan, dark_hours, min_slot_hours, caps)
        if extra is None:
            break
        plan = sorted(plan + [extra], key=lambda s: s.start)
    return plan


def _trim(flags, dark_hours, w, cap: int):
    """Shrink window *w* to *cap* good hours, centred in its longest good run."""
    start, end, count = w
    if count <= cap:
        return w
    idx = [i for i, ok in enumerate(flags) if ok and start <= dark_hours[i] < end]
    runs, run = [], [idx[0]]
    for a, b in zip(idx, idx[1:]):
        if b == a + 1:
            run.append(b)
        else:
            runs.append(run); run = [b]
    runs.append(run)
    longest = max(runs, key=len)
    if len(longest) >= cap:
        off = (len(longest) - cap) // 2
        chosen = longest[off:off + cap]
    else:
        chosen = idx[:cap]
    return dark_hours[chosen[0]], dark_hours[chosen[-1]] + timedelta(hours=1), len(chosen)


def _fill_a_gap(rows, flags, plan, dark_hours, min_slot_hours, caps=None) -> Optional[Slot]:
    """The best further slot in the hours *plan* leaves free, or None.

    Gaps are the dark hours before the first slot, between slots, and after
    the last (the whole night when *plan* is empty). Each unused target is
    tried in each gap; the most good hours wins, a pinned target first, and
    an earlier row (better ranked) on a tie. A capped target (*caps*) is
    trimmed to its cap and needs only min(min_slot_hours, cap).
    """
    caps = caps or {}
    taken = {s.name for s in plan}
    ordered = sorted(plan, key=lambda s: s.start)
    edges = [None] + [s.end for s in ordered]
    limits = [s.start for s in ordered] + [None]
    best = None
    for cand in rows:
        if cand[0] in taken:
            continue
        pinned = int(cand[6]) > 5
        cap = caps.get(cand[0])
        need = min(min_slot_hours, cap) if cap else min_slot_hours
        for lo, hi in zip(edges, limits):
            w = _window(flags[cand[0]], dark_hours, lo=lo, hi=hi)
            if w is None or w[2] < need:
                continue
            if cap:
                w = _trim(flags[cand[0]], dark_hours, w, max(1, int(cap)))
            key = (pinned, w[2])
            if best is None or key > best[0]:
                best = (key, Slot(cand[0], w[0], w[1], w[2], int(cand[6])))
    return best[1] if best else None


def _plan_two(rows, flags, dark_hours, weather_by_hour, min_slot_hours, max_slots) -> list:
    """The original one-or-two-slot plan (rules in the module docstring)."""
    first = rows[0]
    slot1 = window_for(first, dark_hours, weather_by_hour)
    if slot1 is None:
        return []
    if max_slots < 2 or len(rows) < 2:
        return [slot1]

    best = None
    for cand in rows[1:]:
        f = flags[cand[0]]
        pinned = int(cand[6]) > 5
        # order A: slot1 first, candidate in what is left after it
        after = _window(f, dark_hours, lo=slot1.end)
        if after and after[2] >= min_slot_hours:
            total = slot1.good_hours + after[2]
            plan = [slot1, Slot(cand[0], after[0], after[1], after[2], int(cand[6]))]
            key = (pinned, total, after[2])
            if best is None or key > best[0]:
                best = (key, plan)
        # order B: candidate first (its full window), slot1 in what is left.
        # Only for a PINNED candidate: this order takes hours from the pick,
        # and an unpinned target is never allowed to do that.
        wc = _window(f, dark_hours) if pinned else None
        if wc and wc[2] >= min_slot_hours:
            rest = _window(flags[first[0]], dark_hours, lo=wc[1])
            if rest and rest[2] >= min_slot_hours:
                total = wc[2] + rest[2]
                plan = [Slot(cand[0], wc[0], wc[1], wc[2], int(cand[6])),
                        Slot(first[0], rest[0], rest[1], rest[2], slot1.priority)]
                key = (pinned, total, min(wc[2], rest[2]))
                if best is None or key > best[0]:
                    best = (key, plan)
    if best:
        return best[1]
    # Two pins, no free tail: split the night between them. Either may lead;
    # the leader keeps at least half its hours and the order with more total
    # good hours wins (tie: the pick leads).
    if slot1.priority > 5:
        best = None
        for cand in rows[1:]:
            if int(cand[6]) <= 5:
                continue
            for lead, follow in ((first, cand), (cand, first)):
                fl, ff = flags[lead[0]], flags[follow[0]]
                wl = _window(fl, dark_hours)
                wf = _window(ff, dark_hours)
                if wl is None or wf is None:
                    continue
                half = wl[0] + timedelta(hours=(wl[2] + 1) // 2)
                cut = max(wf[0], half)
                head = _window(fl, dark_hours, hi=cut)
                tail = _window(ff, dark_hours, lo=cut)
                if not (head and tail) or head[2] < min_slot_hours or tail[2] < min_slot_hours:
                    continue
                total = head[2] + tail[2]
                key = (total, lead is first)
                if best is None or key > best[0]:
                    best = (key, [Slot(lead[0], head[0], head[1], head[2], int(lead[6])),
                                  Slot(follow[0], tail[0], tail[1], tail[2], int(follow[6]))])
        if best:
            return best[1]
    return [slot1]


def cloud_holds(slots, dark_hours, weather_by_hour) -> list:
    """*slots* again, with ``hold_until`` = its planned start on every slot
    whose start the FORECAST decided: the dark hour just before it is one the
    forecast refuses. Pure.

    Why (2026-12-31): the plan put two targets at 23:00 and 00:00 behind
    45-52 % cloud from 20:00 to 22:00, and the sequence, which waits only for
    dusk and for the target to clear the trees, would have started the first
    at 20:20 under that cloud, its one-hour cap spent before the sky cleared.
    The forecast shaped which hours the plan counted and never when the
    sequence began. A start decided by the trees needs no hold (N.I.N.A's
    own wait covers the rise), nor does a slot at the first dark hour (the
    dusk wait) or one that follows its neighbour's good hours."""
    from dataclasses import replace
    idx = {h: i for i, h in enumerate(dark_hours or [])}
    out = []
    for s in slots or []:
        i = idx.get(s.start)
        held = bool(i) and not (weather_by_hour or {}).get(dark_hours[i - 1].hour, False)
        out.append(replace(s, hold_until=s.start) if held else s)
    return out


def signature(slots, filter_plans: Optional[dict] = None) -> tuple:
    """What a sequence generated from *slots* depends on: names, windows,
    hours and each target's filter plan, in order. Two plans with equal
    signatures produce the same sequence; a different signature means the
    file on disk is stale.

    Why this exists: on 2026-09-13 the noon plan had two slots (ngc7380 +
    m33). A restart at 15:46 re-planned under a worse forecast and wrote a
    one-slot sequence; the pre-sunset check then found the better forecast
    again, with m33 back, but only regenerated when the BEST TARGET'S NAME
    changed -- it had not -- so the one-slot file ran and m33 never imaged.

    *filter_plans* ({name: {filter: count}}) joined 2026-10-09: a `filters`
    change made after noon (the SNR numbers suggest a different split) used to
    need the slot plan to change too before the sunset check regenerated.
    """
    plans = filter_plans or {}
    return tuple((s.name, s.start.isoformat() if s.start else None,
                  s.end.isoformat() if s.end else None, int(s.good_hours),
                  tuple(sorted((plans.get(s.name) or {}).items())))
                 + ((("hold", s.hold_until.isoformat()),) if getattr(s, "hold_until", None) else ())
                 for s in (slots or []))


def describe(slots, tz=None) -> str:
    """One line per slot for the chat: 'squid 21:00-02:00 (5h)'."""
    out = []
    for s in slots:
        a = s.start.astimezone(tz) if tz else s.start
        b = s.end.astimezone(tz) if tz else s.end
        out.append("%s %s-%s (%dh)" % (s.name, a.strftime("%H:%M"), b.strftime("%H:%M"), s.good_hours))
    return "\n".join(out)
