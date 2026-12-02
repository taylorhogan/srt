import functools
import json
import logging
import os.path
from datetime import datetime

from astropy.utils.iers import conf
conf.auto_max_age = None
from astropy.utils import iers
iers.conf.auto_download = False
from astropy.time import Time

from iris_astronomy import astro_dso_visibility
from cmd_processing import social_server
from configs import config
from control import filter_plan as _fp

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_INSTRUCTIONS_PATH = os.path.join(_PROJECT_ROOT, config.data()["location"]["instructions"])

# "held" (2026-10-15: a queued target the scheduler must not take yet, e.g.
# ngc7790) sorts below waiting and above completed. Unknown, it ranked 0 and
# landed under every completed row, where nobody could find it.
# "converged" (2026-10-29, control/auto_stop): the machine's verdict that a
# target is finished, kept apart from "completed", which is the owner's word
# (`dbc`). The ranking takes only "waiting", so both are out of the night;
# `reopen <dso>` puts a converged one back.
status_dict = {"in process": 3, "waiting": 2, "held": 1.5, "converged": 1.2, "completed": 1}


def delete_instruction_db(hash_value):
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    # .get: rows added without a hash (most of the queue, 2026-10) made this a
    # KeyError. Rebuilt rather than removed while iterating, which skips rows.
    instructions = [i for i in instructions if i.get("hash") != hash_value]
    with open(_INSTRUCTIONS_PATH, 'w') as f:
        f.writelines(json.dumps(instructions, indent=4))


def set_completed_instruction_db(hash_value):
    logger = logging.getLogger(__name__)
    logger.info("completing %s", hash_value)

    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    for instruction in instructions:
        # .get: rows without a hash raised KeyError before anything was written
        # (2026-10-04, completing m33/ngc7380 -- and `dbc` with them).
        if instruction.get("hash") == hash_value:
            instruction["status"] = "completed"
    with open(_INSTRUCTIONS_PATH, 'w') as f:
        f.writelines(json.dumps(instructions, indent=4))


def row_for_hash(hash_value):
    """The queue row whose `hash` (the id the `db` table shows) is *hash_value*,
    or None. `dbc` needs the row's name to replan tonight (2026-12-02)."""
    try:
        with open(_INSTRUCTIONS_PATH, 'r') as f:
            rows = json.load(f)
    except (OSError, ValueError):
        return None
    for row in rows:
        if str(row.get("hash")) == str(hash_value):
            return row
    return None


def remove_hash():
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    for instruction in instructions:
        if 'hash' in instruction.keys():
            del instruction["hash"]

    with open(_INSTRUCTIONS_PATH, 'w') as f:
        f.writelines(json.dumps(instructions, indent=4))


def _normalize_dso(name: str) -> str:
    return name.lower().replace(" ", "")


def normalize_and_deduplicate_db() -> int:
    """Normalize all DSO names (lowercase, no spaces) and remove duplicates.

    For each set of entries that share a normalized name, the highest-priority
    entry (first in sort order) is kept and the rest are removed.
    Returns the number of entries removed.
    """
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)

    for instruction in instructions:
        instruction["dso"] = _normalize_dso(instruction["dso"])

    sorted_instructions = sorted(instructions, key=functools.cmp_to_key(compare))
    seen: set[str] = set()
    deduped = []
    for instruction in sorted_instructions:
        key = instruction["dso"]
        if key not in seen:
            seen.add(key)
            deduped.append(instruction)

    removed = len(instructions) - len(deduped)
    with open(_INSTRUCTIONS_PATH, 'w') as f:
        f.writelines(json.dumps(deduped, indent=4))
    return removed


def rehash_db():
    remove_hash()
    next_hash = 0
    hash_set = {-1}
    # Persist on-disk status verbatim: the convergence-driven "done" flip is
    # display-only and must not rewrite a user-set "waiting" to "completed".
    instructions = get_sorted_instructions(apply_convergence=False)

    for instruction in instructions:
        instruction["hash"] = str(next_hash)
        next_hash = next_hash + 1

    with open(_INSTRUCTIONS_PATH, 'w') as f:
        f.writelines(json.dumps(instructions, indent=4))


def calc_and_store_hours_above_horizon(force=False):
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    for instruction in instructions:
        dso = text = instruction["dso"]
        # Completed entries are never planned, so their horizon hours are not
        # needed -- and on 2026-10-27 resolving the names of 36 of them, with
        # CDS's Sesame resolver hanging, ran the noon replan past its 600 s
        # limit three times. Skipped; their old values stay as they were.
        if instruction.get("status") == "completed" and not force:
            continue
        # Stored RA/Dec wins over a name lookup (positional targets have no
        # resolvable name); falls back to Simbad for named DSOs.
        obj = astro_dso_visibility.resolve_target(instruction)
        if obj is not None:
            above, max_altitude  = astro_dso_visibility.get_above_horizon_time(obj, Time.now())
            instruction["above_horizon"] = str(above)
            instruction["air_mass"] = "{:.2f}".format(astro_dso_visibility.air_mass (max_altitude))
        else:
            instruction["above_horizon"] = '0'
            instruction["air_mass"] = '0'

        value = instruction.get("best",None)

        if obj is None:
            instruction['best'] = 'None'
        elif value is None or force is True:
            best_date, best_time, max_altitude = astro_dso_visibility.best_day_for_dso(obj)
            if best_date is None:
                instruction['best'] = 'None'
            else:
                formatted_date = best_date.strftime("%Y-%m-%d")
                instruction['best']=formatted_date + "\n"+str(best_time)


    with open(_INSTRUCTIONS_PATH, 'w') as f:
        f.writelines(json.dumps(instructions, indent=4))


def time_to_seconds(time_str):
    """Converts a time string (HH:MM:SS or MM:SS or SS) to seconds."""
    if time_str is None:
        return 0
    if time_str == "None":
        return 0

    parts = time_str.split(":")
    parts.reverse()
    seconds = 0
    multiplier = 1
    for part in parts:
        seconds += int(part) * multiplier
        multiplier *= 60
    return seconds


def compare(r1, r2):
    s1 = r1["status"]
    s2 = r2["status"]
    s1p = status_dict.get(s1, 0)
    s2p = status_dict.get(s2, 0)

    if s1p < s2p:
        return 1
    if s1p > s2p:
        return -1

    p1 = r1.get("priority", 5)
    p2 = r2.get("priority", 5)

    if p1 < p2:
        return 1
    if p1 > p2:
        return -1

    oh1 = time_to_seconds(r1.get("above_horizon","0"))
    oh2 = time_to_seconds(r2.get("above_horizon","0"))

    if oh1 < oh2:
        return 1
    if oh1 > oh2:
        return -1

    n1 = r1["dso"]
    n2 = r2["dso"]

    if n1 < n2:
        return 1
    if n1 > n2:
        return -1

    return 0


def create_instructions_table(force = False):
    rehash_db()
    calc_and_store_hours_above_horizon(force)
    sorted_l = get_sorted_instructions()
    logger = logging.getLogger(__name__)
    logger.info("in create")


    social_server.post_html_message(_instructions_table_html(sorted_l))


# GitHub-dark palette, matching the "Active targets" table in super_user_commands.
_TBL_BORDER, _TBL_ROW, _TBL_DIM, _TBL_TEXT, _TBL_ACCENT, _TBL_BRIGHT = (
    "#30363d", "#21262d", "#8b949e", "#c9d1d9", "#3fb950", "#e6edf3")
_TBL_BG, _TBL_TILE_BORDER = "#0d1117", "#30363d"

# (text colour, pill background) per status — preserves the old
# green/blue/pink colour coding in the dark theme.
_STATUS_STYLE = {
    "in process": ("#3fb950", "rgba(63,185,80,0.15)"),
    "waiting":    ("#58a6ff", "rgba(88,166,255,0.15)"),
    "held":       ("#d29922", "rgba(210,153,34,0.15)"),
    "converged":  ("#a371f7", "rgba(163,113,247,0.15)"),
    "completed":  ("#f778ba", "rgba(247,120,182,0.14)"),
}


def _instructions_table_html(sorted_l, per_page=None):
    """Render the imaging queue as a styled HTML table for the web chat.

    Matches the look of the other chat tables (dark card, dim header row,
    tabular-nums, status pills) instead of the old matplotlib PNG.

    `per_page` caps the number of rows shown; None (default) shows all.
    """
    from html import escape

    th = (f'padding:4px 9px;border-bottom:1px solid {_TBL_BORDER};color:{_TBL_DIM};'
          f'font-size:10.5px;font-weight:600;white-space:nowrap;')
    td = (f'padding:5px 9px;border-bottom:1px solid {_TBL_ROW};color:{_TBL_TEXT};'
          f'font-variant-numeric:tabular-nums;vertical-align:top;')

    rows = sorted_l if per_page is None else sorted_l[:per_page]
    headers = [('DSO', 'left'), ('Requestor', 'left'), ('State', 'left'),
               ('Best Date', 'left'), ('Tonight', 'right'),
               ('Air Mass', 'right'), ('ID', 'right')]

    def _two_line(main, sub):
        h = f'<span style="color:{_TBL_TEXT};">{escape(str(main))}</span>'
        if sub:
            h += (f'<br><span style="color:{_TBL_DIM};font-size:10px;">'
                  f'{escape(str(sub))}</span>')
        return h

    out = [
        f'<div style="font-size:13px;font-weight:600;color:{_TBL_ACCENT};'
        f'margin-bottom:10px;">Imaging queue — {len(rows)} object{"s" if len(rows) != 1 else ""}</div>',
        f'<div style="background:{_TBL_BG};border:1px solid {_TBL_TILE_BORDER};'
        f'border-radius:8px;padding:10px 12px;display:inline-block;'
        f'max-width:100%;overflow-x:auto;">',
        '<table style="border-collapse:collapse;font-size:11px;"><thead><tr>',
    ]
    for label, align in headers:
        out.append(f'<th style="{th}text-align:{align};">{escape(label)}</th>')
    out.append('</tr></thead><tbody>')

    for instr in rows:
        status = instr.get("status", "")
        s_fg, s_bg = _STATUS_STYLE.get(status, (_TBL_DIM, "rgba(139,148,158,0.12)"))
        pill = (f'<span style="display:inline-block;padding:1px 8px;border-radius:9px;'
                f'background:{s_bg};color:{s_fg};font-size:10px;font-weight:600;'
                f'white-space:nowrap;">{escape(status)}</span>')

        # best = "YYYY-MM-DD\nHH:MM:SS(.ffffff)" — show date, time dimmed (no microsec)
        best = (instr.get("best") or "").split("\n")
        best_date = best[0].strip()
        best_time = best[1].strip().split(".")[0] if len(best) > 1 else ""

        cells = [
            f'<td style="{td}text-align:left;font-weight:600;color:{_TBL_BRIGHT};'
            f'white-space:nowrap;">{escape(str(instr.get("dso", "")))}</td>',
            f'<td style="{td}text-align:left;white-space:nowrap;">'
            f'{_two_line(instr.get("requestor", ""), instr.get("request_time", ""))}</td>',
            f'<td style="{td}text-align:left;">{pill}</td>',
            f'<td style="{td}text-align:left;white-space:nowrap;">'
            f'{_two_line(best_date, best_time)}</td>',
            f'<td style="{td}text-align:right;white-space:nowrap;">'
            f'{escape(str(instr.get("above_horizon", "")))}</td>',
            f'<td style="{td}text-align:right;">{escape(str(instr.get("air_mass", "")))}</td>',
            f'<td style="{td}text-align:right;color:{_TBL_DIM};">'
            f'{escape(str(instr.get("hash", "")))}</td>',
        ]
        out.append('<tr>' + "".join(cells) + '</tr>')

    out.append('</tbody></table></div>')
    return "".join(out)


def reset_all_priorities_db() -> int:
    """Reset every waiting instruction's priority to 5 (the natural default).
    Returns the number of instructions updated."""
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    count = 0
    for instruction in instructions:
        if instruction.get("status") == "waiting":
            instruction["priority"] = 5
            count += 1
    with open(_INSTRUCTIONS_PATH, 'w') as f:
        f.writelines(json.dumps(instructions, indent=4))
    return count


def set_priority_instruction_db(dso_name: str, priority: int) -> bool:
    """Set the priority of the first waiting instruction matching dso_name.
    Returns True if a match was found and updated, False otherwise."""
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    matched = False
    for instruction in instructions:
        if instruction["dso"].lower().replace(" ", "") == dso_name.lower().replace(" ", "") and instruction["status"] == "waiting":
            instruction["priority"] = priority
            matched = True
            break
    if matched:
        with open(_INSTRUCTIONS_PATH, 'w') as f:
            f.writelines(json.dumps(instructions, indent=4))
    return matched


def set_status_db(dso_name: str, status: str, why: str = None, who: str = None) -> bool:
    """Set the status of the first non-completed row matching dso_name and
    append to its status_history. Returns True when a row changed.

    The one writer for machine-made status changes (auto-stop -> "converged",
    `reopen` -> "waiting", `hold` -> "held"); `dbc` keeps its own path to
    "completed", which stays the owner's word.
    """
    if status not in status_dict:
        raise ValueError("unknown status %r" % status)
    key = dso_name.lower().replace(" ", "")
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    matched = False
    for instruction in instructions:
        if (instruction["dso"].lower().replace(" ", "") == key
                and instruction.get("status") != "completed"):
            if instruction.get("status") == status:
                return False
            hist = instruction.setdefault("status_history", [])
            hist.append({"from": instruction.get("status"), "to": status,
                         "at": datetime.now().isoformat(timespec="minutes"),
                         "by": who or "", "why": why or ""})
            instruction["status"] = status
            matched = True
            break
    if matched:
        with open(_INSTRUCTIONS_PATH, 'w') as f:
            f.writelines(json.dumps(instructions, indent=4))
    return matched


def set_field_db(dso_name: str, field: str, value) -> bool:
    """Set one field on the first non-completed row matching dso_name; None
    removes it. True when a row was found. The one writer for the row's
    machine-read flags (`reopen`'s auto-stop hold; E3's hold/moon/maxhours/type)."""
    key = _normalize_dso(dso_name)
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    for instruction in instructions:
        if (_normalize_dso(instruction["dso"]) == key
                and instruction.get("status") != "completed"):
            if value is None:
                instruction.pop(field, None)
            else:
                instruction[field] = value
            with open(_INSTRUCTIONS_PATH, 'w') as f:
                f.writelines(json.dumps(instructions, indent=4))
            return True
    return False


def add_dso_object_instruction(dso_name, recipe, requestor, priority=5,
                               ra_deg=None, dec_deg=None, obj_type=None):
    normalized = dso_name.lower().replace(" ", "")
    now = datetime.now()
    formatted_date = now.strftime("%Y-%m-%d")
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    for instruction in instructions:
        if (instruction["dso"].lower().replace(" ", "") == normalized
                and instruction["status"] != "completed"):
            return False
    new_instruction = {
        "dso": normalized,
        "uuid": "1",
        "recipe": recipe,
        "requestor": requestor,
        "request_time": formatted_date,
        "status": "waiting",
        "priority": priority
    }
    # Persist an explicit position so this target resolves without a name lookup.
    if ra_deg is not None and dec_deg is not None:
        new_instruction["ra_deg"] = ra_deg
        new_instruction["dec_deg"] = dec_deg
    # ...and an explicit type, because a requestor-chosen name has no catalogue
    # entry to classify. Without this the sequence generator sees "unknown" and
    # plans broadband LRGB, which on a narrowband target wastes the night.
    if obj_type is not None:
        new_instruction["obj_type"] = obj_type
    instructions.append(new_instruction)
    with open(_INSTRUCTIONS_PATH, 'w') as f:
        f.writelines(json.dumps(instructions, indent=4))
    return True


def _set_limit(instruction: dict, until, count) -> None:
    """Write (or drop) the plan's cap date and imaged-night count on one row."""
    if until:
        instruction[_fp.UNTIL_KEY] = str(until)[:10]
    else:
        instruction.pop(_fp.UNTIL_KEY, None)
    if count:
        instruction[_fp.COUNT_KEY] = dict(count)
    else:
        instruction.pop(_fp.COUNT_KEY, None)


def set_filter_plan_db(dso_name: str, plan, until=None, count=None) -> bool:
    """Store (or with a falsy plan, remove) an explicit filter plan on a DSO.

    plan is {filter_name: exposure_count}, e.g. {"O-III": 40, "Ha": 10}. The
    sequence generator prefers it over its own split. Matches the first
    non-completed instruction for the name.

    *until* (C2, 2026-10-30) is the last night the plan applies, an ISO date
    (control/filter_plan.until_for); None = no limit. *count* (2026-11-11)
    is the imaged-night record from filter_plan.limit_for, with *until* as
    its cap. Clearing the plan clears both.
    """
    normalized = _normalize_dso(dso_name)
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    for instruction in instructions:
        if (_normalize_dso(instruction["dso"]) == normalized
                and instruction["status"] != "completed"):
            if plan:
                instruction["filter_plan"] = dict(plan)
                _set_limit(instruction, until, count)
            else:
                instruction.pop("filter_plan", None)
                _set_limit(instruction, None, None)
            with open(_INSTRUCTIONS_PATH, 'w') as f:
                f.writelines(json.dumps(instructions, indent=4))
            return True
    return False


def set_filter_plan_until_db(dso_name: str, until, count=None) -> bool:
    """Put a limit on a DSO's EXISTING plan (`filters <dso> for N`); None lifts it.
    False when the DSO has no plan to limit."""
    normalized = _normalize_dso(dso_name)
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    for instruction in instructions:
        if (_normalize_dso(instruction["dso"]) == normalized
                and instruction["status"] != "completed"):
            if not instruction.get("filter_plan"):
                return False
            _set_limit(instruction, until, count)
            with open(_INSTRUCTIONS_PATH, 'w') as f:
                f.writelines(json.dumps(instructions, indent=4))
            return True
    return False


def _target_dir(dso: str):
    """The target's frame folder under the N.I.N.A image dir, matched without case or spaces; None if absent."""
    try:
        root = config.data()["nina"]["image_dir"]
        key = _normalize_dso(dso)
        for e in os.scandir(root):
            if e.is_dir() and _normalize_dso(e.name) == key:
                return e.path
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("could not look for %s's frame folder", dso)
    return None


def expire_filter_plans(night=None, frame_nights=None) -> list:
    """Drop every explicit plan that has run out before *night* (default:
    the night a sequence written now is for). -> [{dso, plan, until}] removed.
    The noon queue refresh calls this before the ranking (control/night_plan).

    An imaged-night plan is recounted first from the frames on disk
    (filter_plan.count_imaged), so it runs out after its Nth imaged night.
    *frame_nights* is {dso: set of nights} for tests; else each target's
    folder is read (filter_plan.nights_with_frames)."""
    night = night or _fp.night_for(datetime.now())
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    changed = False
    for row in instructions:
        if not row.get("filter_plan") or row.get("status") == "completed" \
                or not isinstance(row.get(_fp.COUNT_KEY), dict):
            continue
        if frame_nights is not None:
            have = frame_nights.get(row.get("dso"), set())
        else:
            folder = _target_dir(str(row.get("dso", "")))
            have = _fp.nights_with_frames(folder) if folder else set()
        imaged = _fp.count_imaged(row, have, night)
        if imaged is not None and imaged != row[_fp.COUNT_KEY].get("imaged"):
            row[_fp.COUNT_KEY]["imaged"] = imaged
            changed = True
    gone = []
    for row, plan, until in _fp.expired_rows(
            [r for r in instructions if r.get("status") != "completed"], night):
        gone.append({"dso": row.get("dso"), "plan": plan, "until": until})
        row.pop("filter_plan", None)
        row.pop(_fp.UNTIL_KEY, None)
        row.pop(_fp.COUNT_KEY, None)
        hist = row.setdefault("status_history", []) if isinstance(row.get("status_history"), list) \
            else row.setdefault("status_history", [])
        hist.append({"filter_plan_expired": plan, "until": until,
                     "at": datetime.now().isoformat(timespec="minutes"), "by": "noon refresh"})
    if gone or changed:
        with open(_INSTRUCTIONS_PATH, 'w') as f:
            f.writelines(json.dumps(instructions, indent=4))
    return gone


def set_rotation_db(dso_name: str, degrees) -> bool:
    """Store (or with None, remove) a camera position angle for a DSO.

    Degrees, sky position angle of the frame's long side (0 = east-west, 90 =
    north-south). The sequence generator sets the target's PositionAngle and
    swaps Center for Center And Rotate so the rotator goes there before the
    slot images. M33 (major axis PA 23) at 90 gets ~60% of its length in the
    frame against ~40% at 0. Matches the first non-completed instruction.
    """
    normalized = _normalize_dso(dso_name)
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    for instruction in instructions:
        if (_normalize_dso(instruction["dso"]) == normalized
                and instruction["status"] != "completed"):
            if degrees is None:
                instruction.pop("rotation", None)
            else:
                instruction["rotation"] = float(degrees) % 360.0
            with open(_INSTRUCTIONS_PATH, 'w') as f:
                f.writelines(json.dumps(instructions, indent=4))
            return True
    return False


def get_rotation(dso_name: str):
    """The stored position angle (degrees) for a DSO, or None."""
    record = get_instruction_by_dso(dso_name)
    if not record or record.get("rotation") is None:
        return None
    try:
        return float(record["rotation"])
    except (TypeError, ValueError):
        return None


def get_filter_plan(dso_name: str, night=None):
    """The stored {filter: exposures} plan for a DSO, or None.

    None too once the plan's last night (`filter_plan_until`) is behind
    *night* -- by default the night a sequence written now is for
    (control/filter_plan.night_for) -- so an expired plan is no plan to the
    generator, the sunset signature and the `filters` display alike."""
    record = get_instruction_by_dso(dso_name)
    if not record:
        return None
    return _fp.active_plan(record, night or _fp.night_for(datetime.now()))


def get_exposure_plan(dso_name: str):
    """The stored {filter: exposure seconds} override for a DSO, or None.

    Only positive numbers survive; an entry with none left is None, so a
    malformed field falls back to the template's exposure rather than
    writing a zero-second block. Used with an explicit filter_plan (2026-10-15,
    for V ~ 11 Cepheids that saturate at the template's 300 s).
    """
    record = get_instruction_by_dso(dso_name)
    raw = record.get("exposure_s") if record else None
    if not isinstance(raw, dict):
        return None
    out = {}
    for f, v in raw.items():
        try:
            s = float(v)
        except (TypeError, ValueError):
            continue
        if s > 0:
            out[str(f)] = s
    return out or None


def get_instruction_by_dso(dso_name):
    """Return the instruction record matching dso_name (normalized), or None."""
    normalized = _normalize_dso(dso_name)
    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)
    for instruction in instructions:
        if _normalize_dso(instruction["dso"]) == normalized:
            return instruction
    return None


def resolve_target_by_name(dso_name):
    """Resolve a name to a FixedTarget, preferring a queued record's stored
    RA/Dec so positional targets resolve without a Simbad lookup. Falls back to
    a plain name lookup when the name isn't queued."""
    instruction = get_instruction_by_dso(dso_name)
    if instruction is not None:
        return astro_dso_visibility.resolve_target(instruction)
    return astro_dso_visibility.is_a_dso_object(dso_name)


def get_sorted_instructions(apply_convergence=True):
    """Return instructions sorted for display/selection.

    When *apply_convergence* is True, a ``waiting`` target the convergence
    model considers done is shown as ``completed`` (so it drops out of nightly
    selection). This flip is advisory and must never be written back to disk —
    only ``set_completed_instruction_db`` (the explicit ``dbc`` command) may
    persist a completion. Callers that write the queue back (e.g.
    ``rehash_db``) must pass ``apply_convergence=False`` so a user-set
    ``waiting`` status is preserved on disk.
    """
    from fits_processing.convergence import is_dso_done

    with open(_INSTRUCTIONS_PATH, 'r') as f:
        instructions = json.load(f)

    scored = []
    for instr in instructions:
        d = dict(instr)
        if apply_convergence and d.get("status") == "waiting":
            try:
                if is_dso_done(d["dso"]):
                    d["status"] = "completed"
            except Exception:
                pass
        scored.append(d)

    return sorted(scored, key=functools.cmp_to_key(compare))


def get_dso_object_tonight():
    sorted_l = get_sorted_instructions()

    best = sorted_l[0]

    return best


if __name__ == "__main__":
    rehash_db()
    create_instructions_table()
    #set_completed_instruction_db(0)
    # delete_instruction_db(4)
