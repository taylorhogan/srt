"""The roof is confirmed open before N.I.N.A unparks after a gap park (2026-12-12).

A sequence with a long wait between two slots parks the scope across it
(nina_sequence_gen.park_across_gap) and unparks when the next target has
cleared the trees. That unpark, and the slew behind it, are N.I.N.A's own
instructions: they asked nobody, and the roof was last confirmed open before
the sequence launched, hours earlier. This script is the ExternalScript step
the generator puts immediately before the unpark:

  exit 0   a fresh vision read saw the roof open AND the conductor allowed
           the move (MOUNT_MOVE_REQUESTED, guard roof_open): the unpark runs.
  exit 3   no try confirmed it. The step aborts the sequence (its
           ErrorBehavior), so the unpark cannot run, and by then this script
           has rung at priority 2 and, with on_fail "stop", run the emergency
           stop: the one path that leaves the observatory closed up without
           N.I.N.A's end sequence.

A read that cannot answer is not a closed roof, so the read is tried
cfg["nina"]["handover_roof_check"]["tries"] times, retry_s apart, before the
night is given up. A crash of this script counts as a refusal: it rings and
runs the same on_fail, because a silent non-zero exit would leave an aborted
sequence under an open roof with nobody told.

Usage: handover_roof_check.py [slot number]
"""
import os
import sys
import time

if __package__ is None or __package__ == "":
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

EXIT_OPEN = 0
EXIT_REFUSED = 3
DEFAULTS = {"enabled": True, "tries": 3, "retry_s": 180, "on_fail": "stop"}


def settings(cfg: dict) -> dict:
    out = dict(DEFAULTS)
    out.update((cfg.get("nina") or {}).get("handover_roof_check") or {})
    out["tries"] = max(1, int(out["tries"]))
    return out


def check(read, ask, tries: int, retry_s: float, sleep=time.sleep, say=lambda _m: None):
    """(confirmed, why). *read* -> (parked, closed, is_open); *ask*(parked,
    closed, is_open) -> (allowed, reason). Both must say yes in the same try.
    A roof read SHUT is believed at once: retrying is for a read that could
    not answer."""
    why = "no read"
    for n in range(1, tries + 1):
        try:
            parked, closed, is_open = read()
        except Exception as exc:  # noqa: BLE001 -- a failed read is "unknown"
            parked = closed = is_open = False
            why = "vision read failed (%s: %s)" % (type(exc).__name__, exc)
        else:
            if is_open:
                allowed, reason = ask(parked, closed, is_open)
                if allowed:
                    return True, "roof open (try %d of %d)" % (n, tries)
                why = "conductor refused: %s" % (reason or "no reason given")
            elif closed:
                return False, "vision reads the roof SHUT"
            else:
                why = "vision could not confirm the roof open"
        say("try %d of %d: %s" % (n, tries, why))
        if n < tries:
            sleep(retry_s)
    return False, why


def _read():
    from sentry import vision_safety
    parked, closed, is_open, _when = vision_safety.visual_status()
    return parked, closed, is_open


def _ask(parked, closed, is_open):
    from iris import client as conductor
    allowed, reason, _reply = conductor.request_mount(
        "MOUNT_MOVE_REQUESTED", "nina handover",
        conductor.evidence_from_vision(parked, closed, is_open),
        {"direction": "unpark after gap park"})
    return allowed, reason


def _refuse(why: str, slot: str, on_fail: str) -> None:
    """Ring, say it in the chat, then act. Every step fenced: the stop must
    run even when the push or the chat cannot."""
    msg = ("Iris: roof NOT confirmed open before the slot %s unpark (%s). The scope stays "
           "parked; the sequence is aborted%s." % (
               slot, why, " and the emergency stop is running" if on_fail == "stop" else
               "; the roof is where it was, look"))
    try:
        from configs import config
        from utils import pushover
        pushover.push_message(msg, config.data()["camera safety"]["scope_view"], priority=2)
    except Exception:  # noqa: BLE001
        try:
            from utils import pushover
            pushover.push_message(msg, priority=2)
        except Exception:  # noqa: BLE001
            pass
    try:
        from cmd_processing import social_server
        social_server.post_social_message(msg)
    except Exception:  # noqa: BLE001
        pass
    try:
        from iris import client as conductor
        conductor.post_event("HANDOVER_ROOF_REFUSED", "nina handover",
                             {"why": why, "slot": slot, "on_fail": on_fail}, kind="note")
    except Exception:  # noqa: BLE001
        pass
    if on_fail == "stop":
        from cmd_processing import super_user_commands
        super_user_commands._emergency_stop_sequence()


def main(argv) -> int:
    slot = argv[1] if len(argv) > 1 else "?"
    on_fail = DEFAULTS["on_fail"]
    try:
        from configs import config
        s = settings(config.data())
        on_fail = s["on_fail"]
        if not s["enabled"]:
            return EXIT_OPEN
        from cmd_processing import jobs, social_server
        jobs.adopt_imaging_job()
        ok, why = check(_read, _ask, s["tries"], float(s["retry_s"]),
                        say=lambda m: print("handover roof check, slot %s, %s" % (slot, m)))
        if ok:
            social_server.post_social_message(
                "Roof confirmed open before the slot %s unpark." % slot)
            return EXIT_OPEN
    except Exception as exc:  # noqa: BLE001 -- a crash is a refusal, never silence
        why = "the check itself failed (%s: %s)" % (type(exc).__name__, exc)
    _refuse(why, slot, on_fail)
    return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main(sys.argv))
