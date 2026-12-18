import itertools
import json
import asyncio
from datetime import datetime, timedelta
import logging
import os, re, sys
import subprocess
import threading
import time
from collections.abc import Callable
from enum import Enum
from pathlib import Path
from typing import Any, Optional, Callable

if __package__ is None or __package__ == "":
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__),  '..'))
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

from configs import config
from control import filter_plan, instructions
from hardware_control import kasa_cloud
from hardware_control import kasa_utils as ku
from hardware_control import sonos_utils
from hardware_control import utl_shelly
from hardware_control import pwi4_utils
from hardware_control import pegasus
from hardware_control import flat_panel
from cmd_processing import social_server
from cmd_processing import jobs
from utils import utils, pushover
from sentry import vision_safety
from sentry import roof_current_signature as rcs
from sentry import kasa_audio
from sentry import roof_evidence
from end_points import end
from iris_astronomy import astro_dso_visibility
from nina_gen import nina_sequence_gen


_logger = utils.set_logger()

# Single-flight guard for SNR/convergence. Each run loads and registers
# full-frame subs across every filter; overlapping runs (a manual `snr` on top
# of the automatic end-of-night run) can exhaust memory and crash the in-process
# web server, so only one is allowed at a time.
_snr_lock = threading.Lock()

def is_inside_light_on(dev_map: dict) -> bool:
    """Check whether the observatory inside light is currently on via Kasa."""
    inst = {"Iris inside light": "ison"}
    inside_light_on = asyncio.run(ku.kasa_check(dev_map, inst))
    return inside_light_on


def turn_inside_light_on(dev_map: dict) -> None:
    """Turn on the observatory inside light and wait for the relay to settle."""
    inst = {"Iris inside light": 'on'}
    asyncio.run(ku.kasa_do(dev_map, inst, ku.RETRY_SHORT))
    time.sleep(2)


def turn_inside_light_off(dev_map: dict) -> None:
    """Turn off the observatory inside light and wait for the relay to settle."""
    inst = {"Iris inside light": 'off'}
    asyncio.run(ku.kasa_do(dev_map, inst, ku.RETRY_SHORT))
    time.sleep(2)


ROOF_TRAVEL_WAIT_S = 45   # window waited after firing the roof relay
ROOF_STALL_AFTER_S = 30   # motor still drawing power after this ⇒ gear not engaged
ROOF_STALL_MIN_W = 20.0   # act_power above this = motor running (idle ~2.7 W, moving ~300 W)


class RoofStallError(RuntimeError):
    """Roof motor still drawing power ROOF_STALL_AFTER_S after the relay fired."""


class RoofFireError(RuntimeError):
    """The relay command never reached the relay: the roof did not move."""


def _roof_stall_abort(dev_map: dict, direction: Optional[str],
                      capture, audio_capture, watts: float, elapsed: float) -> None:
    """Emergency path for a roof-motor stall: cut power, alert, bank evidence, abort.

    The drive gear can fail to engage the thread — the motor then spins without
    moving the roof until the end-of-window power-off. Order matters here: the
    Kasa power cut is the safety action and comes before any notification.
    Always raises RoofStallError.
    """
    power_cut = True
    try:
        asyncio.run(ku.kasa_do(dev_map, {"Roof motor": 'off'}, ku.RETRY_URGENT))
    except Exception:  # noqa: BLE001
        power_cut = False
        _logger.exception("roof stall: FAILED to cut roof motor power")
    msg = (f"🚨 EMERGENCY: roof motor still drawing {watts:.0f} W {elapsed:.0f}s after the "
           f"{direction or 'move'} trigger — drive gear may not have engaged. "
           + ("Motor power cut." if power_cut
              else "POWER CUT FAILED — motor may still be running!")
           + " Roof state UNKNOWN — inspect before any further roof or scope moves.")
    _logger.error(msg)
    # push_message verifies delivery and returns False rather than raising, so a
    # silently-rejected emergency (bad token, quota, malformed priority-2) is
    # visible here instead of looking exactly like success.
    notified = False
    try:
        notified = pushover.push_message(msg, priority=2)
    except Exception:  # noqa: BLE001
        _logger.exception("roof stall: pushover emergency raised")
    if not notified:
        _logger.error("roof stall: EMERGENCY PUSH NOT DELIVERED — the observatory has "
                      "cut roof motor power but could not reach anyone. %s", msg)
    try:
        social_server.post_social_message(msg)
    except Exception:  # noqa: BLE001
        _logger.exception("roof stall: social post failed")
    # Bank the evidence: the current trace of the stalled move is exactly what
    # post-mortem needs (the Kasa audio capture files itself regardless).
    if capture is not None:
        rcs.finish_background_capture(capture, status="unlabeled")
    raise RoofStallError(msg)


def _wait_for_roof_travel(dev_map: dict, capture_direction: Optional[str],
                          capture, audio_capture) -> None:
    """Wait out the roof travel window, aborting on a motor stall.

    A normal move runs the motor for only ~11 s (banked signatures: ~300 W
    running vs ~2.7 W idle), so sustained draw past ROOF_STALL_AFTER_S means
    the roof is not travelling. Two consecutive over-threshold readings are
    required so a single bad sample can't cut power spuriously; failed monitor
    reads never trigger — without data this degrades to the plain timed wait.
    """
    if not config.data()["hardware"].get("current_monitor_url"):
        time.sleep(ROOF_TRAVEL_WAIT_S)
        return
    start = time.monotonic()
    time.sleep(ROOF_STALL_AFTER_S)
    consecutive = 0
    while True:
        elapsed = time.monotonic() - start
        if elapsed >= ROOF_TRAVEL_WAIT_S:
            return
        status = utl_shelly.read_current_monitor()
        power = status.get("act_power") if status is not None else None
        if power is None:
            _logger.warning("roof stall watchdog: current read failed at t=%.0fs", elapsed)
            consecutive = 0
        elif power > ROOF_STALL_MIN_W:
            consecutive += 1
            _logger.warning("roof stall watchdog: %.0f W at t=%.0fs (%d/2)",
                            power, elapsed, consecutive)
            if consecutive >= 2:
                _roof_stall_abort(dev_map, capture_direction, capture,
                                  audio_capture, power, elapsed)
        else:
            consecutive = 0
        time.sleep(1)


# The latest move per direction, for the one-line summary: toggle_roof fills
# in the motor-current half when the motor stops; the audio callback, which
# finishes last, adds the audio verdict and the post-move north read.
_last_move: dict = {}


def _move_summary(direction, verdict=None, wait_s: float = 60.0) -> Optional[str]:
    """The move's one line (sentry/roof_move_report), or None if no move is on
    record. Waits up to *wait_s* for a vision read taken after the motor
    stopped, so the line quotes where the roof ended up, not where it started.
    Never raises."""
    try:
        from sentry import roof_move_report
        info = _last_move.get(direction or "")
        if not info:
            return None
        north = None
        deadline = time.monotonic() + wait_s
        while True:
            lm = vision_safety.last_match or {}
            if lm.get("at", 0) > info["t_end"]:
                north = lm.get("north")
                break
            if time.monotonic() > deadline:
                break
            time.sleep(2)
        return roof_move_report.line(direction, info.get("feats"), info.get("cur"),
                                     verdict, north)
    except Exception:  # noqa: BLE001 -- a report must never touch the roof flow
        _logger.exception("roof move summary failed")
        return None


def _post_move_summary_async(direction) -> None:
    """For a move whose audio capture never started: post the line anyway."""
    def run():
        text = _move_summary(direction, None)
        if text:
            try:
                social_server.post_social_message(text)
            except Exception:  # noqa: BLE001
                _logger.exception("roof move summary post failed")
    threading.Thread(target=run, name="roof-move-summary", daemon=True).start()


def _post_kasa_roof_audio(direction, base, detail, verdict) -> None:
    """Surface a roof move's audio (spectrogram + WAV) with its verdict.

    Runs on the capture thread ~50 s after the relay fired, so it arrives
    after the vision confirmation posts rather than before. A "bad" verdict
    also goes to the phone: an unattended observatory with a chattering roof
    gear must not bury that in the chat.
    """
    try:
        caption = f"Roof {direction or 'move'} audio (Kasa mic)"
        v = verdict.get("verdict")
        # The move's one-line report (current + audio + where it ended up)
        # leads the post; the audio detail follows it. Owner, 2026-10-04.
        summary = _move_summary(direction, verdict)
        if v == "good":
            caption += (f": sounds normal (score {verdict['best_score']:.3f} ≥ "
                        f"{verdict['threshold']:.3f}, best match {verdict['best_match']})"
                        " — filed to known-good library")
            png = os.path.join(kasa_audio.KASA_AUDIO_ROOT, "good", direction or "unknown",
                               os.path.basename(base) + ".png")
            wav = png[:-4] + ".wav"
        elif v == "bad":
            caption = (f"⚠️ {caption}: does NOT match known-good "
                       f"(score {verdict['best_score']:.3f} < {verdict['threshold']:.3f})")
            png, wav = base + ".png", base + ".wav"
            try:
                pushover.push_message(caption)
            except Exception as e:  # noqa: BLE001
                _logger.error("Failed to push roof audio anomaly: %s", e)
        else:
            caption += f" — {verdict.get('note') or 'not classified'}"
            png, wav = base + ".png", base + ".wav"
        social_server.post_social_message(
            (summary + "\n" + caption) if summary else caption,
            image=png if os.path.exists(png) else None,
            audio=wav if os.path.exists(wav) else None,
        )
    except Exception as e:  # noqa: BLE001
        _logger.error("Failed to post roof audio: %s", e)


ROOF_RELAY_BOOT_MAX_S = 90   # give up waiting for the relay Shelly after this


def _wait_for_roof_relay(max_s: float = ROOF_RELAY_BOOT_MAX_S) -> bool:
    """Poll the relay Shelly's read-only status until it answers. Returns
    True when it did, False after max_s; either way the caller proceeds to
    the fire, which reports its own failure."""
    t0 = time.monotonic()
    while True:
        if utl_shelly.roof_relay_status() is not None:
            _logger.info("roof relay reachable %.0f s after the motor plug went on",
                         time.monotonic() - t0)
            return True
        if time.monotonic() - t0 > max_s:
            _logger.error("roof relay still unreachable %.0f s after the motor plug "
                          "went on; firing anyway", max_s)
            return False
        time.sleep(1.0)


def toggle_roof(dev_map: dict, capture_direction: Optional[str] = None) -> None:
    """Power the roof motor, trigger the Shelly relay to move the roof, then power off.

    The roof direction (open/close) depends on its current position — the relay
    simply toggles. Waits 45 seconds for the roof to complete its travel, with a
    stall watchdog: if the motor is still drawing power after ROOF_STALL_AFTER_S
    (gear not engaged), power is cut and RoofStallError aborts the caller.

    `capture_direction` ("open"/"close") only labels the banked current
    signature; it does not change which way the roof moves.
    """
    # Before the plug: from here on the roof may move, whatever happens next.
    # A stop! that cannot see the roof trusts an earlier OPEN only if nothing
    # like this came after it (sentry/roof_evidence.py).
    roof_evidence.record_motion_possible("toggle_roof direction=%s" % capture_direction)
    # The motor plug and the relay are reached only through iris/hardware/roof
    # (Phase 2b, 2026-10-10; CI: tests/test_roof_single_path.py).
    from iris.hardware import roof as roof_hw
    roof_hw.switch_motor(dev_map, True)
    # The relay Shelly is powered THROUGH that plug: it boots when the plug
    # goes on and needs Wi-Fi before it can take the fire. A blind ten-second
    # sleep was enough for 26 moves and not for the 27th (2026-09-16 11:11:
    # connect timeout, the run died, the plug stayed on). So poll it from
    # the moment the plug is on until it answers a read-only status query,
    # and log how long that took: the boot time is measured on every move
    # (the first two measurements after the fix read "10 s" because they
    # polled only after the old sleep -- a floor, not a number).
    _wait_for_roof_relay()

    # Best-effort: bank the motor's current signature for anomaly detection.
    # Never let a capture problem disrupt the roof sequence (the helpers swallow
    # their own errors); only start it if a current monitor is configured.
    capture = None
    if config.data()["hardware"].get("current_monitor_url"):
        capture = rcs.start_background_capture(direction=capture_direction, seconds=48)
    # Bank the roof-move audio through the inside Kasa camera's microphone
    # (sentry/kasa_audio; library sentry/roof_audio_kasa). The mic hears fast
    # mechanical chatter (a bent wheel) that the 1 Hz current signature cannot
    # resolve. The webcam's USB mic that used to do this was retired with the
    # webcam on 2026-09-07; the Kasa library had self-labelled 24 good opens
    # and 18 good closes beside it by then.
    #
    # Fire-and-forget: the camera hands over a fixed-length stream that cannot
    # be ended early, so nothing here waits on it. It files and classifies
    # itself and posts through _post_kasa_roof_audio when done. The post-move
    # vision read on this same one-stream camera waits for the capture to
    # release the stream (kasa_state._grab -> kasa_audio.wait_stream_free).
    audio_capture = None
    try:
        kasa_audio.start_capture_async(
            direction=capture_direction,
            on_done=lambda base, det, ver: _post_kasa_roof_audio(
                capture_direction, base, det, ver))
    except Exception:  # noqa: BLE001 — observer must never touch the roof flow
        _logger.exception("kasa roof audio: failed to start (ignored)")
        audio_capture = "failed"

    # Log-only anchor for the shadow conductor's decision-diff: every roof
    # relay fire, from every path (roof!! commands, gated open/close, end.py),
    # passes through here. The shadow matches this exact line and journals
    # what the Phase 2 guards WOULD have said at this moment. Change the
    # wording only together with _ROOF_FIRE_RE in iris/conductor/shadow.py.
    _logger.info("roof relay fire: direction=%s", capture_direction or "unknown")
    if roof_hw.fire_relay() is None:
        _logger.error("Failed to trigger relay in toggle_roof")
        if capture is not None:
            rcs.finish_background_capture(capture, save=False)
        # The motor plug went on above and the normal off is after the
        # travel wait. 2026-09-16 11:11: the relay Shelly did not answer,
        # this raised, and the plug stayed on until it was found by hand.
        try:
            roof_hw.switch_motor(dev_map, False)
        except Exception:  # noqa: BLE001
            _logger.exception("toggle_roof: could not switch the roof motor off after the relay failure")
        raise RoofFireError("toggle_roof: roof relay trigger failed")
    _wait_for_roof_travel(dev_map, capture_direction, capture, audio_capture)
    roof_hw.switch_motor(dev_map, False)
    _last_move[capture_direction or ""] = {"t_end": time.time(), "feats": None, "cur": None}

    if capture is not None:
        sig = rcs.finish_background_capture(capture, status="unlabeled")
        if sig is not None:
            # judge_and_record = compare() plus the golden-reference distance
            # and a drift record; identical anomaly behaviour otherwise.
            res = rcs.judge_and_record(sig)
            _last_move[capture_direction or ""].update(
                feats=sig.get("features"), cur=res)
            if res.get("is_anomaly"):
                reasons = "; ".join(res["reasons"])
                _logger.warning("Roof current signature anomaly: %s", reasons)
                # Surface to chat + phone so a stress/jam isn't buried in the log
                # during unattended operation. Best-effort: a notification failure
                # must not break the roof sequence.
                alert = f"⚠️ Roof motor current anomaly ({capture_direction or 'unknown'}): {reasons}"
                try:
                    social_server.post_social_message(alert)
                except Exception as e:  # noqa: BLE001
                    _logger.error("Failed to post roof anomaly to chat: %s", e)
                try:
                    pushover.push_message(alert)
                except Exception as e:  # noqa: BLE001
                    _logger.error("Failed to push roof anomaly: %s", e)
            else:
                # Within the good envelope → auto-file this move's current
                # signature into the good library so it keeps maturing
                # alongside the audio. compare() is O(n) so this library isn't
                # cost-capped. Best-effort; a filing failure must not break the
                # roof sequence.
                try:
                    near = sig.get("timestamp", "").replace(":", "-") or None
                    rcs.label_latest(capture_direction, "good", near_timestamp=near)
                except Exception as e:  # noqa: BLE001
                    _logger.error("Failed to auto-file good current signature: %s", e)

    # The audio callback posts this move's one-line summary; if the audio
    # capture never started there is no callback, so post it from here.
    if audio_capture == "failed":
        _post_move_summary_async(capture_direction)



def announce_roof_movement(text: str, speaker_name: str = "Observatory", volume: int = 40) -> None:
    """Announce upcoming roof movement via Sonos."""
    try:
        sonos_utils.sonos_say(text, speaker_name, volume)
    except Exception as e:
        _logger.error("Sonos announcement failed: %s", e)


def get_status_with_lights() -> tuple[bool, bool, bool, Any]:
    """Read (parked, closed, open, mod_date) via vision safety and push the picture.

    Since 2026-09-07 vision_safety answers from the inside Kasa camera
    (AprilTags, pose-verified, several frames per read); the name is kept
    because the read still switches the inside light on, as it always did.
    """
    parked, closed, open, mod_date = vision_safety.visual_status()
    _post_vision_decision_image(parked, closed, open)
    return parked, closed, open, mod_date


def _post_vision_decision_image(parked: bool, closed: bool, is_open: bool) -> None:
    """Push the annotated snapshot vision just used to decide scope/roof state.

    Lets a wrong read (e.g. the closed/open templates both matching) be eyeballed
    and the templates/thresholds recalibrated from real images. Best-effort: a
    notification failure must never disrupt a safety check or roof movement.
    """
    try:
        cfg = config.data()
        img = cfg["camera safety"]["scope_view"]
        lm = vision_safety.last_match or {}
        roof = "closed" if closed else ("open" if is_open else "unknown")
        # North camera ONLY in what the operator reads (operator decision
        # 2026-10-02); Iris cam's offsets, votes and template verdicts stay in
        # iris.log, where the vision line above already records them.
        from sentry import north_roof
        unconfirmed = lm.get("roof_source") not in ("north", "north+cam")
        caption = (
            f"Vision: roof={roof} scope={'parked' if parked else 'unparked'} | "
            + north_roof.user_line(lm.get("north"))
            + (" | roof not confirmed by the north camera" if unconfirmed else "")
        )
        pushover.push_message(caption, img)
    except Exception:
        _logger.exception("failed to push vision decision image")


def _vision_fail_reason(state: str) -> str:
    """Why the last vision snapshot didn't confirm *state* ('parked'/'closed'/'open'):
    which gate failed — template found in the wrong place ('position') or match
    confidence under the threshold ('confidence') — with the measured values.
    Empty string when the state passed or no verdict is available."""
    lm = vision_safety.last_match or {}
    if state in ("closed", "open") and lm.get("north") is not None:
        # The roof is reported from the north camera only (operator decision
        # 2026-10-02). 'parked' keeps Iris cam's scope tag: the north camera
        # cannot see the scope at all.
        from sentry import north_roof
        return " — " + north_roof.user_line(lm.get("north"))
    info = lm.get(state) or {}
    verdict = info.get("verdict")
    if not verdict or verdict == "ok":
        return ""
    return (
        f" — {state} template: {verdict}"
        f" (conf {info.get('conf', 0):.2f}, off by {info.get('error', 0):.0f}px)"
    )


def _mount_power_blocked_reason(dev_map: dict | None = None) -> str | None:
    """Return why the telescope mount's power state forbids touching the roof,
    or None when the mount is confirmed off.

    A powered mount may be tracking, putting the scope in the roof's travel
    path. Either way this fails safe: an unreadable mount refuses just as a
    powered one does.

    The LAN answers this in 0.0s and needs no credentials, so it goes FIRST. The
    cloud is only consulted when the local lookup cannot resolve the plug: an
    internet round trip has no business in the path of a decision about whether
    the roof may move.

    A missing key is NOT "powered on". On 2026-08-14 every plug vanished from
    ``make_discovery_map()`` — TP-Link's "allow third-party apps to control"
    toggle had been turned off by a firmware update, disabling the legacy
    protocol whose discovery reply is the only one carrying an alias — and
    ``kasa_check`` returned falsy for a key it never found. That falsy was
    reported as "the telescope mount is powered on", sending a night's debugging
    at the mount when the fault was in the lookup. So the two outcomes are
    reported differently now: "powered on" means the relay was actually read as
    on; anything else says it could not be confirmed. Both still refuse.
    """
    try:
        if dev_map is None:
            dev_map = asyncio.run(ku.make_discovery_map())
        if "Telescope mount" in dev_map:
            mount_off = asyncio.run(
                ku.kasa_check(dev_map, {"Telescope mount": "isoff"}))
            return None if mount_off else "the telescope mount is powered on"
    except Exception as exc:
        _logger.warning("roof gate: LAN mount check failed: %s", exc)

    # Local lookup could not resolve the plug. Fall back to the cloud rather than
    # refusing outright, but say so if that fails too.
    try:
        state = kasa_cloud.is_on("Telescope mount")
    except Exception as exc:                     # never let a read crash the gate
        _logger.warning("roof gate: cloud mount read failed: %s", exc)
        state = None
    if state is True:
        return "the telescope mount is powered on"
    if state is False:
        _logger.warning("roof gate: mount read fell back to the cloud — check the "
                        "'allow third-party apps to control' setting on the plug")
        return None
    return ("could not confirm the telescope mount is powered off "
            "(not on the LAN, and the cloud could not be read)")


def _imaging_blocked_reason() -> str | None:
    """Why imaging activity blocks a roof operation, naming which check tripped.

    These are two independent conditions and they fail for different reasons, so
    reporting them with one message sends you looking in the wrong place: a
    `roof!! open` refused because NINA happens to be OPEN used to claim "imaging
    state is not none" while imaging.txt read NONE.

    Both are kept. imaging.txt can be cleared by a process restart while NINA
    keeps capturing, so the process check is the hardware-truth backstop — see
    is_nina_running.
    """
    state = get_imaging_state()
    if state != ImagingState.NONE:
        return f"an imaging run is in progress (imaging state is {state.name})"
    if is_nina_running():
        return ("NINA.exe is running — close NINA first, or it may be mid-capture. "
                "(imaging state is NONE, so this is the process check, not a run.)")
    return None


# Kasa devices this run will command, split by what a missing one costs.
#
# REQUIRED are the ones whose silent absence changes what the hardware does:
# the mount cannot be powered for the run or cut at the end of it, the roof
# motor cannot be energised, and the inside light cannot be turned off before
# flats. ADVISORY are lights -- a missing one is a nuisance, not a hazard, and
# some (Iris landscape lights) are routinely unplugged or offline, so
# requiring them would block every run. Deck lights: removed 2026-09-14, the
# plug is gone.
KASA_REQUIRED = ("Telescope mount", "Roof motor", "Iris inside light")
KASA_ADVISORY = ("Driveway lights", "Iris door light", "Grill Lights",
                 "Main landscape lights", "Iris landscape lights",
                 "SWAN", "Stairs")                      # added 2026-10-09, lights only


def _kasa_preflight_reason(dev_map: dict | None = None) -> str | None:
    """Why the Kasa devices are not ready for a run, or None if they are.

    Every plug command in this system goes through ``kasa_do``, which resolves a
    NAME to an IP through ``make_discovery_map()``. That lookup catches only
    ``KeyError`` and prints; callers then log success on the next line
    regardless. So a device missing from the map is not an error anyone sees --
    it is a command that silently does nothing.

    On 2026-08-14 every plug went missing at once (TP-Link's "allow third-party
    apps to control" toggle turned off by a firmware update, which disables the
    legacy protocol whose discovery reply carries the alias). The run proceeded,
    the NINA prelude "powered the mount on" in the log without doing so, and the
    operator had to switch it on by hand. The end-of-night sequence would have
    failed the same way, leaving the roof open.

    Checking here converts that into a refusal before the roof moves, naming the
    devices, which is the difference between a five-second fix and a lost night.
    """
    try:
        if dev_map is None:
            dev_map = asyncio.run(ku.make_discovery_map())
    except Exception as exc:
        _logger.warning("kasa preflight: discovery failed: %s", exc)
        return "Kasa discovery failed (%s)" % exc

    missing = [n for n in KASA_REQUIRED if n not in dev_map]
    absent = [n for n in KASA_ADVISORY if n not in dev_map]
    if absent:
        # Said once, not raised: these do not endanger anything.
        social_server.post_social_message(
            "Kasa: %d light(s) not answering discovery (%s) — imaging continues"
            % (len(absent), ", ".join(absent)))
    if not missing:
        _logger.info("kasa preflight: %d devices resolved, all required present",
                     len([k for k in dev_map if k]))
        return None
    return ("Kasa devices missing from discovery: %s. Every command to them "
            "would silently do nothing. Check 'allow third-party apps to "
            "control' is ON for these plugs in the Kasa app."
            % ", ".join(missing))


# --------------------------------------------------------------------------- #
# Phase 2: the conductor decides the roof (iris/client.py). Every relay fire
# below asks first and reports after. With conductor.roof_authority OFF the
# verdict is advisory and posted as such; ON, a refusal stops the move.
# --------------------------------------------------------------------------- #

def _ask_conductor(event: str, direction: str, evidence: dict,
                   source: str = "operator", data: dict | None = None) -> bool:
    """Post a roof request; True when the move may proceed. Refusals and
    advisories go to the chat, so the verdict is visible where the command
    was typed and not only in the journal."""
    from iris import client as conductor
    allowed, reason, reply = conductor.request_roof_move(event, source, evidence, data)
    if not allowed:
        msg = f"Roof will not {direction}: conductor refused — {reason}"
        _logger.warning(msg)
        social_server.post_social_message(msg)
        return False
    if reason:
        social_server.post_social_message(
            f"ℹ️ {reason} (roof {direction} proceeding: conductor not yet authoritative)")
    return True


def _report_roof_outcome(direction: str, confirmed: bool, source: str = "operator",
                         evidence: dict | None = None) -> None:
    """Tell the conductor how the move ended. A confirmed move completes the
    machine's roof step; an unconfirmed one is ROOF_TIMEOUT, which is
    FAULT_ROOF_UNKNOWN until an operator has looked and issued resolve!."""
    from iris import client as conductor
    if confirmed:
        event = "ROOF_OPEN_CONFIRMED" if direction == "open" else "ROOF_CLOSE_CONFIRMED"
    else:
        event = "ROOF_TIMEOUT"
    conductor.report(event, source, {"direction": direction, "confirmed": bool(confirmed)},
                     evidence)


def _report_roof_fire_failure(direction: str, source: str = "operator") -> None:
    """The relay command did not go out. Re-sense: if the roof still reads at
    its start position, ROOF_FIRE_FAILED (the machine returns to where it
    was); otherwise ROOF_TIMEOUT (position untrusted -> FAULT, resolve!).
    A STALL is not reported here: the shadow posts ROOF_STALL from the
    watchdog's log line, and the roof may have part-moved."""
    from iris import client as conductor
    try:
        parked, closed, is_open = get_status_with_lights()[:3]
    except Exception:  # noqa: BLE001
        parked, closed, is_open = False, False, False
    unchanged = closed if direction == "open" else is_open
    ev = _roof_evidence(parked, closed, is_open)
    conductor.report("ROOF_FIRE_FAILED" if unchanged else "ROOF_TIMEOUT", source,
                     {"direction": direction, "why": "relay command failed",
                      "roof_unchanged": bool(unchanged)}, ev)
    social_server.post_social_message(
        "Roof relay command failed; roof reads %s — %s"
        % ("closed" if closed else ("open" if is_open else "unknown"),
           "unchanged, run aborted" if unchanged else
           "position untrusted: check the roof, then resolve!"))


def _roof_evidence(parked: bool, closed: bool, is_open: bool) -> dict:
    from iris import client as conductor
    return conductor.evidence_from_vision(parked, closed, is_open)


def _asserted_evidence(direction: str) -> dict:
    from iris import client as conductor
    return conductor.asserted_evidence(direction)


# Phase 2b (2026-09-25): the mount asks too. Every slew / home / park launch
# and every mount power-on posts its request and evidence; the conductor
# answers Invariant B from iris/core. With conductor.mount_authority OFF the
# verdict is advisory and posted; ON, a refusal stops the action.
def _ask_mount(event: str, what: str, evidence: dict | None = None,
               data: dict | None = None, source: str = "operator",
               emergency: bool = False) -> bool:
    """True when the mount may do *what*. Refusals and advisories go to the
    chat, so the verdict is visible where the command was typed.

    *emergency* is stop!'s park: with mount authority on it still asks and is
    still refused by a conductor that answers no, but an UNREACHABLE conductor
    does not stop it (iris.client.decide)."""
    from iris import client as conductor
    allowed, reason, reply = conductor.request_mount(event, source, evidence, data,
                                                     unreachable_proceeds=emergency)
    if not allowed:
        msg = f"Mount will not {what}: conductor refused — {reason}"
        _logger.warning(msg)
        social_server.post_social_message(msg)
        return False
    if reason:
        tail = ("stop! does not wait on the conductor" if reply is None and conductor.mount_authority()
                else "conductor not yet authoritative for the mount")
        social_server.post_social_message(f"ℹ️ {reason} (mount {what} proceeding: {tail})")
    return True


def _tell_conductor_estop() -> None:
    """stop! -> ESTOP_REQUESTED. The conductor reaches ESTOP from any state
    and leaves it only on resolve!, so nothing that asks it -- a roof open,
    a mount move, mount power -- restarts until an operator has looked.
    Best effort: the physical stop never waits on the brain."""
    try:
        from iris import client as conductor
        reply = conductor.post_event("ESTOP_REQUESTED", "operator", {"pid": os.getpid()})
        if reply is None:
            _logger.warning("emergency: conductor unreachable -- ESTOP not journaled")
        else:
            _logger.info("emergency: conductor %s -> %s", reply.get("was"), reply.get("state"))
    except Exception:  # noqa: BLE001
        _logger.exception("emergency: could not post ESTOP_REQUESTED")


def _note_conductor(event: str, data: dict | None = None) -> None:
    """A journal note (never a transition), best effort."""
    try:
        from iris import client as conductor
        conductor.post_event(event, "operator", data or {}, kind="note")
    except Exception:  # noqa: BLE001
        _logger.exception("could not post %s to the conductor", event)


def _roof_move_blocked_reason(imaging_run: bool = False, dev_map: dict | None = None) -> str | None:
    """Return why the roof must not MOVE right now, or None if movement may proceed.

    Combined gate for every movement path (``roof!! open/close/toggle`` and the
    imaging run), checked in order:

    1. no imaging run in progress — waived when *imaging_run* is True, i.e. the
       caller IS the imaging run and already claimed the imaging state at entry;
    2. the observatory is marked safe (``safe!``);
    3. the telescope mount is powered off (:func:`_mount_power_blocked_reason`).
    """
    if not imaging_run:
        blocked = _imaging_blocked_reason()
        if blocked:
            return blocked
    if not is_safe():
        return "observatory is not marked safe — issue safe! first"
    return _mount_power_blocked_reason(dev_map)


def _roof_status_blocked_reason() -> str | None:
    """Return why ``roof!! status`` must be ignored, or None if it may run.

    Status is read-only, so unlike movement it does NOT require ``safe!`` —
    you want to see the roof/scope state *before* deciding to arm the
    observatory. It is still skipped while imaging is in progress and while
    the mount is powered on (fail-safe if power can't be confirmed).
    """
    blocked = _imaging_blocked_reason()
    if blocked:
        return blocked
    return _mount_power_blocked_reason()


# Posted when a cancel lands after the relay has fired: the roof cannot be
# stopped mid-travel, so cancelling then only abandons the confirmation wait.
_ROOF_CANCEL_AFTER_FIRE_MSG = (
    "Cancel received after the roof relay fired — the move itself already "
    "completed; use roof!! status to verify the roof position"
)


def _roof_cancel_point(msg: str, imaging_run: bool = False) -> None:
    """Honour a pending job cancel at a point where the roof is NOT moving.

    Only for roof!!-initiated moves: the imaging run is excluded because it has
    its own abort machinery (safe!/unsafe!, is_aborting) and must not unwind via
    Cancelled while the imaging state is claimed. Posts *msg* so the user knows
    whether the roof moved, then raises jobs.Cancelled (the job worker turns
    that into the terminal CANCELLED state).
    """
    if imaging_run:
        return
    if jobs.is_cancelled(jobs.get_current_job()):
        social_server.post_social_message(msg)
        raise jobs.Cancelled()


# Bumped under _roof_lock immediately before every relay fire. A confirm loop
# captures it on entry and stands down if it changes, because a verdict about
# the roof position from before somebody else moved the roof is worse than no
# verdict — it would post a stale state and keep retrying against it.
_roof_move_seq = 0


class _RoofMoveSuperseded(Exception):
    """Another roof move started while this confirm loop was running."""


def _bump_move_seq() -> int:
    """Claim a move number. Call under _roof_lock, just before the relay."""
    global _roof_move_seq
    _roof_move_seq += 1
    return _roof_move_seq


def _check_not_superseded(move_seq: int | None) -> None:
    if move_seq is not None and _roof_move_seq != move_seq:
        raise _RoofMoveSuperseded()


def _roof_confirm_wait(seconds: float, imaging_run: bool,
                       move_seq: int | None = None) -> None:
    """Post-move confirm-loop sleep that wakes ~1×/s to honour a roof!! cancel.

    Also wakes to notice a newer roof move. Waiting the full five minutes
    before discovering the roof moved under us would leave the confirm loop
    reporting on a position that no longer exists.

    Never used while the roof is travelling — toggle_roof owns that window
    (stall watchdog + motor power-off must always run to completion).
    """
    if imaging_run:
        time.sleep(seconds)
        return
    deadline = time.monotonic() + seconds
    while True:
        _roof_cancel_point(_ROOF_CANCEL_AFTER_FIRE_MSG)
        _check_not_superseded(move_seq)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(1.0, remaining))


_MAX_ROOF_CHECKS = 5


def confirm_roof_state(target: str, imaging_run: bool = False,
                       move_seq: int | None = None) -> bool:
    """Wait for vision to confirm the roof reached *target* ("open"/"closed").

    Shared by :func:`open_roof`, :func:`close_roof` and the end-of-night
    shutdown, so every path that moves the roof judges the outcome the same
    way. One look is never a verdict: on 2026-08-04 the end sequence took a
    single frame 30s after the close, read it as "roof is NOT closed", and
    posted that to the imaging card — while the roof was in fact closed (the
    move's audio and motor-current signatures both filed as good, and the next
    snapshot 72s later read closed at 0.89 confidence). The end sequence was
    the one roof path that did not retry.

    Call once the relay has fired: waits 30s for the travel, then re-checks up
    to ``_MAX_ROOF_CHECKS`` times, 5 minutes apart, returning True as soon as
    vision confirms *target*. Opening additionally requires the scope to still
    read parked. Refusal/progress messages go to the web chat.
    """
    closing = target == "closed"
    word = "close" if closing else "open"
    try:
        _roof_confirm_wait(30, imaging_run, move_seq)
        for attempt in range(_MAX_ROOF_CHECKS):
            _roof_cancel_point(_ROOF_CANCEL_AFTER_FIRE_MSG, imaging_run)
            _check_not_superseded(move_seq)
            parked, closed, is_open, mod_date = get_status_with_lights()
            reached = closed if closing else (is_open and parked)
            if reached:
                return True
            if attempt < _MAX_ROOF_CHECKS - 1:
                msg = (
                    f"Roof {word} not confirmed (attempt {attempt + 1}/{_MAX_ROOF_CHECKS})"
                    f"{_vision_fail_reason(target)}, waiting 5 min"
                )
                social_server.post_social_message(msg)
                _logger.warning(msg)
                _roof_confirm_wait(5 * 60, imaging_run, move_seq)
    except _RoofMoveSuperseded:
        msg = (f"Roof {word} confirmation abandoned — another roof command "
               f"moved the roof; use roof!! status for the current position")
        social_server.post_social_message(msg)
        _logger.warning(msg)
        return False
    social_server.post_social_message(
        f"Roof could not be confirmed {target} after {_MAX_ROOF_CHECKS} attempts, stopping"
    )
    _logger.warning("Roof %s check failed after %d attempts", word, _MAX_ROOF_CHECKS)
    return False


def open_roof(force: bool = False, imaging_run: bool = False,
              source: str = "operator") -> bool:
    """Open the observatory roof with full gating — the single open path for
    both ``roof!! open`` and the imaging run.

    Since 2026-09-16 (Phase 2) the conductor is asked between the vision
    check and the relay: the imaging run posts CHECKS_PASSED (the night's
    own roof open), a roof!! open posts ROOF_OPEN_REQUESTED, each with the
    evidence just read. *source* names who is asking ("operator" or
    "scheduler"); an operator's run is its own weather verdict.

    ABSOLUTE RULE: the roof must never move unless the scope is confirmed
    parked — a tracking/slewing scope can intersect the roof's travel path.

    Gate order (any failure posts a refusal to the web chat and returns False):
    1. Kasa device discovery (needed to drive the roof motor).
    2. :func:`_roof_move_blocked_reason` — no imaging run (waived only by
       *imaging_run*, passed by the imaging run itself which claimed the
       imaging state at entry), observatory marked safe via ``safe!``, and
       mount powered off.
    3. ``_roof_lock``, non-blocking — refuses if another roof command is
       running. Held across the gates and the relay fire, then RELEASED before
       the confirm loop: movements still cannot overlap, but a later close is
       no longer blocked by this move's verification. The confirm loop stands
       down on its own if another move starts (see ``_roof_move_seq``).
    4. Vision precondition: scope parked AND roof closed. *force* waives ONLY
       this step, never gates 1–3.

    Then announces via Sonos (always — forced moves included; anyone inside
    should hear it), fires the relay, and — unless forced — confirms via
    vision. Returns True when the roof is confirmed open with the scope still
    parked, or when a forced relay fire went out (gates passed, movement
    unverified); False on any refusal or failed confirmation.
    """
    try:
        dev_map = asyncio.run(ku.make_discovery_map())
    except Exception as exc:
        _logger.warning("open_roof: Kasa discovery failed: %s", exc)
        social_server.post_social_message(f"Roof will not open: Kasa device discovery failed ({exc})")
        return False
    blocked = _roof_move_blocked_reason(imaging_run=imaging_run, dev_map=dev_map)
    if blocked is not None:
        _logger.warning("open_roof refused: %s", blocked)
        social_server.post_social_message(f"Roof will not open: {blocked}")
        return False
    if not _roof_lock.acquire(blocking=False):
        social_server.post_social_message("Roof will not open: another roof command is already running")
        return False
    holding = True
    try:
        _roof_cancel_point("Roof open cancelled — the roof was not moved", imaging_run)
        if not force:
            parked, closed, is_open, mod_date = get_status_with_lights()
            if not parked:
                social_server.post_social_message(
                    f"Vision Safety says Scope is NOT parked, therefore will not open{_vision_fail_reason('parked')}"
                )
                return False
            if not closed:
                social_server.post_social_message(
                    f"Vision Safety says roof is NOT closed, therefore will not open{_vision_fail_reason('closed')}"
                )
                return False
            social_server.post_social_message("Vision Safety says roof is closed, opening roof")
            evidence = _roof_evidence(parked, closed, is_open)
            data = None
        else:
            # force: the operator asserts the scope is parked and the roof
            # shut. Journaled as an assertion, never as a sensor read.
            evidence = _asserted_evidence("open")
            data = {"operator_override": True}
        if not _ask_conductor("CHECKS_PASSED" if imaging_run else "ROOF_OPEN_REQUESTED",
                              "open", evidence, source, data):
            return False
        # Last safe abort point: past here the relay fires and the move cannot
        # be stopped (toggle_roof owns the travel window uninterrupted).
        _roof_cancel_point("Roof open cancelled — the roof was not moved", imaging_run)
        announce_roof_movement("The roof will be opening in one minute")
        my_seq = _bump_move_seq()
        try:
            toggle_roof(dev_map, capture_direction="open")
        except RoofFireError:
            _roof_lock.release()
            holding = False
            _report_roof_fire_failure("open", source)
            raise
        if force:
            social_server.post_social_message("Roof open relay fired (forced, unverified)")
            # One look after a forced move: the conductor still needs to know
            # whether the roof is where the operator said it would be, and an
            # unconfirmed forced move is FAULT_ROOF_UNKNOWN until resolve!.
            _roof_lock.release()
            holding = False
            time.sleep(30)
            p2, c2, o2, _ = get_status_with_lights()
            _report_roof_outcome("open", bool(o2), source, _roof_evidence(p2, c2, o2))
            return True
        # The roof has stopped moving; confirmation is advisory from here, so
        # the lock goes back NOW. Holding it across the confirm loop meant an
        # unconfirmable roof blocked every later roof command for up to 25
        # minutes (5 attempts x 5 min) -- measured 2026-08-16, when `roof!!
        # close` was refused outright and only ran after the stuck job was
        # cancelled. A roof that cannot be VERIFIED must still be CLOSEABLE.
        _roof_lock.release()
        holding = False
        ok = confirm_roof_state("open", imaging_run, my_seq)
        _report_roof_outcome("open", ok, source,
                             {"roof": "CONFIRMED", "ts": time.time()} if ok else None)
        return ok
    finally:
        if holding:
            _roof_lock.release()


def close_roof(force: bool = False, imaging_run: bool = False,
               source: str = "operator") -> bool:
    """Close the observatory roof with full gating — the single close path for
    ``roof!! close`` (the end-of-night close in ``end.py`` is separate).

    Since 2026-09-16 (Phase 2) the conductor is asked (ROOF_CLOSE_REQUESTED
    with the evidence just read) between the vision check and the relay.

    ABSOLUTE RULE: the roof must never move unless the scope is confirmed
    parked — a tracking/slewing scope can intersect the roof's travel path.

    Same gate order as :func:`open_roof` (discovery → imaging/safe!/mount gate
    → ``_roof_lock`` → vision), with the same *force* / *imaging_run* semantics:
    *force* waives only the vision check, *imaging_run* waives only the
    imaging-in-progress gate. Vision precondition here is scope parked; an
    already-closed roof posts a note and returns True without moving anything.

    Announces via Sonos (always — forced moves included), fires the relay, and
    — unless forced — confirms via vision. Returns True when the roof is
    confirmed closed (or was already closed), or when a forced relay fire went
    out (gates passed, movement unverified); False on any refusal or failed
    confirmation. Refusals are posted to the web chat.
    """
    try:
        dev_map = asyncio.run(ku.make_discovery_map())
    except Exception as exc:
        _logger.warning("close_roof: Kasa discovery failed: %s", exc)
        social_server.post_social_message(f"Roof will not close: Kasa device discovery failed ({exc})")
        return False
    blocked = _roof_move_blocked_reason(imaging_run=imaging_run, dev_map=dev_map)
    if blocked is not None:
        _logger.warning("close_roof refused: %s", blocked)
        social_server.post_social_message(f"Roof will not close: {blocked}")
        return False
    if not _roof_lock.acquire(blocking=False):
        social_server.post_social_message("Roof will not close: another roof command is already running")
        return False
    holding = True
    try:
        _roof_cancel_point("Roof close cancelled — the roof was not moved", imaging_run)
        if not force:
            parked, closed, is_open, mod_date = get_status_with_lights()
            if not parked:
                social_server.post_social_message(
                    f"Vision Safety says Scope is NOT parked, therefore will not close{_vision_fail_reason('parked')}"
                )
                return False
            if closed:
                social_server.post_social_message("Vision Safety says roof is already closed")
                return True
            social_server.post_social_message("Vision Safety says scope is parked, closing roof")
            evidence = _roof_evidence(parked, closed, is_open)
            data = None
        else:
            evidence = _asserted_evidence("close")
            data = {"operator_override": True}
        if not _ask_conductor("ROOF_CLOSE_REQUESTED", "close", evidence, source, data):
            return False
        # Last safe abort point: past here the relay fires and the move cannot
        # be stopped (toggle_roof owns the travel window uninterrupted).
        _roof_cancel_point("Roof close cancelled — the roof was not moved", imaging_run)
        announce_roof_movement("The roof will be closing in one minute")
        my_seq = _bump_move_seq()
        try:
            toggle_roof(dev_map, capture_direction="close")
        except RoofFireError:
            _roof_lock.release()
            holding = False
            _report_roof_fire_failure("close", source)
            raise
        if force:
            social_server.post_social_message("Roof close relay fired (forced, unverified)")
            _roof_lock.release()
            holding = False
            time.sleep(30)
            p2, c2, o2, _ = get_status_with_lights()
            _report_roof_outcome("close", bool(c2), source, _roof_evidence(p2, c2, o2))
            return True
        # The roof has stopped moving; confirmation is advisory from here, so
        # the lock goes back NOW. Holding it across the confirm loop meant an
        # unconfirmable roof blocked every later roof command for up to 25
        # minutes (5 attempts x 5 min) -- measured 2026-08-16, when `roof!!
        # close` was refused outright and only ran after the stuck job was
        # cancelled. A roof that cannot be VERIFIED must still be CLOSEABLE.
        _roof_lock.release()
        holding = False
        ok = confirm_roof_state("closed", imaging_run, my_seq)
        _report_roof_outcome("close", ok, source,
                             {"roof": "DENIED", "ts": time.time()} if ok else None)
        return ok
    finally:
        if holding:
            _roof_lock.release()


def roof_cmd(words: list[str], account: str) -> None:
    """Move or report the observatory roof. Command: ``roof!! open|close|toggle|status [force]``

    The ``!!`` flags that this command can move hardware (the roof, and indirectly
    the scope's collision envelope), mirroring ``image!!``.

    Subcommands:
        ``roof!! status``  — report scope/roof position via vision safety (no
                             movement; requires no imaging + mount off, but NOT
                             ``safe!`` — it's read-only).
        ``roof!! open``    — fully gated open via :func:`open_roof`.
        ``roof!! close``   — fully gated close via :func:`close_roof`.
        ``roof!! toggle``  — single relay toggle (the hardware just toggles;
                             direction depends on current position). Same
                             movement gate; parked-checked; when the current
                             position is known the travel direction is announced.
        append ``force`` to ``open``/``close``/``toggle`` to skip the vision
        (scope-parked) check (DANGEROUS — collision risk; use only when you can
        physically see the scope is parked). ``force`` never skips the
        imaging/safe!/mount-power gates.

    SAFETY: every movement variant requires the observatory to be marked safe
    (``safe!``), no imaging run in progress, and the mount powered off, then
    verifies the scope is parked via vision (unless ``force``). Movement runs
    on a background thread so the chat stays responsive; for open/close the
    gating lives in open_roof/close_roof, so refusal messages arrive from that
    thread (after device discovery) rather than synchronously.
    """
    sub = words[2] if len(words) >= 3 else ""
    force = len(words) >= 4 and words[3] == "force"

    if sub not in ("status", "open", "close", "toggle"):
        social_server.post_social_message("Usage: roof!! open|close|toggle|status [force]")
        return

    if sub == "status":
        blocked = _roof_status_blocked_reason()
        if blocked is not None:
            social_server.post_social_message(f"Ignoring roof!! status: {blocked}")
            return
        # Read-only snapshot. The process-wide camera lock in
        # inside_camera_server serializes it against any in-flight job.
        parked, closed, is_open, mod_date = get_status_with_lights()
        roof_state = "closed" if closed else ("open" if is_open else "ambiguous")
        social_server.post_social_message(
            f"Roof: {roof_state}; scope: {'parked' if parked else 'NOT parked'} "
            f"(vision @ {mod_date})"
        )
        return

    if force:
        social_server.post_social_message(
            f"⚠️ roof!! {sub} FORCE — skipping the scope-parked safety check"
        )

    if sub == "toggle":
        # toggle keeps its gate + lock here in the dispatch thread —
        # _toggle_roof_cmd itself does neither. Never let a roof movement
        # overlap an imaging run or another roof command: the original
        # incident was a `close` issued while an `open` was still in its
        # confirm loop; both jobs raced the single USB camera and the close
        # crashed.
        blocked = _roof_move_blocked_reason()
        if blocked is not None:
            social_server.post_social_message(f"Ignoring roof!! toggle: {blocked}")
            return
        if not _roof_lock.acquire(blocking=False):
            social_server.post_social_message("Cannot move the roof: another roof command is already running")
            return

        def _run_toggle() -> None:
            try:
                _toggle_roof_cmd(force)
            finally:
                _roof_lock.release()

        try:
            jobs.spawn(_run_toggle)
        except Exception:
            # spawn failed before the worker took ownership of the lock — release
            # it here so a roof command can never be permanently wedged.
            _roof_lock.release()
            raise
        return

    # open/close: gating, locking, and refusal messages all live inside
    # open_roof/close_roof — the worker just reports the outcome.
    def _run() -> None:
        if sub == "open":
            ok = open_roof(force=force)
            if not ok:
                social_server.post_social_message("❌ Roof failed to open")
            elif not force:
                # forced success already posted "relay fired (forced, unverified)"
                social_server.post_social_message("✅ Roof successfully opened")
        else:  # close
            ok = close_roof(force=force)
            if not ok:
                social_server.post_social_message("❌ Roof failed to close")
            elif not force:
                social_server.post_social_message("✅ Roof successfully closed")

    jobs.spawn(_run)


def _toggle_roof_cmd(force: bool) -> None:
    """Body of ``roof toggle``: a single parked-checked relay toggle.

    The caller (roof_cmd) enforces the movement gate (imaging/safe!/mount
    power) and holds ``_roof_lock`` for the duration — this function does
    neither itself. The roof relay only toggles, so the travel direction
    depends on the current position. When that position is known (vision), the
    direction is inferred, announced, and used to label the banked motor
    current signature.
    """
    dev_map = asyncio.run(ku.make_discovery_map())
    direction = None
    if not force:
        parked, closed, is_open, _ = get_status_with_lights()
        if not parked:
            social_server.post_social_message("Vision Safety says Scope is NOT parked, refusing to toggle roof")
            return
        if closed:
            direction = "open"
        elif is_open:
            direction = "close"
        cur = "closed" if closed else ("open" if is_open else "ambiguous")
        going = f"{direction}ing" if direction else "moving (direction unknown)"
        social_server.post_social_message(f"Scope parked; roof currently {cur} — {going}")
        evidence = _roof_evidence(parked, closed, is_open)
        data = None
    else:
        # A forced toggle asserts nothing about the roof's position, so the
        # conductor sees roof UNKNOWN: with authority that is a refusal (a
        # toggle from an unknown position is a coin flip -- use roof!! open
        # or close force, which assert a direction).
        evidence = {"parked_vision": "CONFIRMED", "parked_kasa": "UNKNOWN",
                    "roof": "UNKNOWN", "ts": time.time(), "asserted": True}
        data = {"operator_override": True}
    event = "ROOF_CLOSE_REQUESTED" if direction == "close" else "ROOF_OPEN_REQUESTED"
    if not _ask_conductor(event, direction or "toggle", evidence, "operator",
                          {**(data or {}), "direction": direction or "unknown"}):
        return
    # Last safe abort point: past here the relay fires and the move cannot be
    # stopped (toggle_roof owns the travel window uninterrupted).
    _roof_cancel_point("Roof toggle cancelled — the roof was not moved")
    announce_roof_movement("The roof will be moving in one minute")
    try:
        toggle_roof(dev_map, capture_direction=direction)
    except RoofFireError:
        if direction:
            _report_roof_fire_failure(direction, "operator")
        raise
    parked, closed, is_open, _ = get_status_with_lights()
    new_state = "closed" if closed else ("open" if is_open else "ambiguous")
    if direction == "open":
        _report_roof_outcome("open", bool(is_open), "operator", _roof_evidence(parked, closed, is_open))
    elif direction == "close":
        _report_roof_outcome("close", bool(closed), "operator", _roof_evidence(parked, closed, is_open))
    # Simple success/failure line: did the roof reach the intended direction?
    # When direction is unknown (forced toggle, or an ambiguous pre-state), we
    # can't claim success against an intent, so just report the resulting state.
    if direction == "open":
        msg = "✅ Roof successfully opened" if is_open else f"❌ Roof failed to open — now {new_state}"
    elif direction == "close":
        msg = "✅ Roof successfully closed" if closed else f"❌ Roof failed to close — now {new_state}"
    else:
        msg = f"Roof toggled — now {new_state}"
    social_server.post_social_message(msg)


def unsafe_cmd(words: list[str], account: str) -> None:
    """Emergency stop: kill NINA, park the scope, close the roof, and shut down.

    Replaces the old soft "mark unsafe" behavior. Brings the observatory to a
    safe state from any point in a run while honoring the absolute hardware
    rules — the scope is parked only with the roof confirmed open, and the roof
    is closed only with the scope confirmed parked. If the scope cannot be
    confirmed parked, the roof is LEFT OPEN and an alert is sent rather than
    risking a collision. Runs on a background thread so the chat stays
    responsive and shows a progress card.
    Command: ``stop!``
    """
    social_server.post_social_message(
        "⛔ EMERGENCY STOP — killing NINA, parking scope, closing roof, shutting down"
    )
    pushover.push_message("EMERGENCY STOP initiated")
    jobs.spawn(_emergency_stop_sequence)


def pwi4_reach_state() -> str:
    """'unreachable' | 'reachable, mount connected' | 'reachable, mount NOT connected'.

    A read-only probe: never connects the mount (get_is_parked would). PWI4
    unreachable is what the 2026-09-10 stop! ran into, so `status` shows it.
    """
    try:
        from hardware_control.pwi4_client import PWI4
        s = PWI4().status()
        return ("reachable, mount connected" if s.mount.is_connected
                else "reachable, mount NOT connected")
    except Exception:  # noqa: BLE001
        return "unreachable"


def format_hardware_status(pwi4_state: str, ports) -> str:
    """The `status` card's hardware lines from a PWI4 reach state and the
    Pegasus port details ({port: (name, level)} or None). Pure."""
    lines = ["━━ Hardware ━━", f"PWI4      : {pwi4_state}"]
    if ports is None:
        lines.append("Pegasus   : unreachable")
        return "\n".join(lines)
    for port in pegasus.IMAGING_TRAIN_PORTS:
        name, level = ports.get(port, ("?", None))
        state = "?" if level is None else ("OFF" if level == 0 else
                                           "ON" if level >= 100 else f"ON {level}%")
        lines.append(f"Pegasus {port} : {name} {state}")
    return "\n".join(lines)


def hardware_status_lines() -> str:
    """Live hardware block for `status`: PWI4 reachability and the three
    Pegasus imaging-train ports. Never raises."""
    try:
        ports = pegasus.read_power_port_details()
    except Exception:  # noqa: BLE001
        _logger.exception("status: Pegasus read failed")
        ports = None
    return format_hardware_status(pwi4_reach_state(), ports)


def _power_off_pegasus_train() -> bool:
    """Power off the three Pegasus imaging-train ports (camera, gemini, fan).

    Last step of a shutdown: nothing after it needs the train. The result is
    READ BACK from the box, not inferred from the command echo, and posted
    to the chat either way. Never raises. True iff all three verified off.
    """
    try:
        ok, levels = pegasus.power_off_imaging_train()
    except Exception:
        _logger.exception("emergency: Pegasus power-off failed")
        social_server.post_social_message("Pegasus power-off FAILED (see log)")
        return False
    if ok:
        _logger.info("emergency: Pegasus imaging-train ports verified off: %s", levels)
        social_server.post_social_message("Pegasus camera/gemini/fan ports powered off (verified)")
        return True
    _logger.warning("emergency: Pegasus power-off NOT verified: %s", levels)
    social_server.post_social_message(
        "Pegasus power-off NOT verified: %s" % ("box unreachable" if levels is None else
                                                 ", ".join("port %d=%s" % kv for kv in levels.items())))
    return False


def _dehumidifier_on() -> bool:
    """Switch the dehumidifier relay on; post the result. Never raises."""
    try:
        utl_shelly.set_dehumidifier(True)
        _logger.info("emergency: dehumidifier on")
        social_server.post_social_message("Dehumidifier on")
        return True
    except Exception:
        _logger.exception("emergency: dehumidifier could not be switched on")
        social_server.post_social_message("Dehumidifier could NOT be switched on (see log)")
        return False


def _power_down_after_close(pegasus: bool = True) -> None:
    """What every stop! ends with once the roof is CONFIRMED closed (and so the
    scope confirmed parked): dehumidifier back on, PWI4 closed, then the three
    Pegasus ports off (last). *pegasus* False when they went off before the
    close, as on the roof-open branch (owner, 2026-11-03).

    All idempotent, so it does not matter that end.do_main() may already
    have switched the dehumidifier: the user's requirement is that a stop!
    ends in this state, and the 2026-09-10 stop! died before reaching it.
    PWI4 joined 2026-10-09 (operator): a normal night closes it as the flats
    sequence's last step, which a stop! skips."""
    _dehumidifier_on()
    _close_pwi4()
    if pegasus:
        _power_off_pegasus_train()


def _close_pwi4() -> str:
    """Close PWI4 and say so. Never raises; a failure is posted, not fatal."""
    try:
        result = pwi4_utils.close_pwi4()
    except Exception:  # noqa: BLE001
        _logger.exception("emergency: close_pwi4 raised")
        result = "failed"
    msg = {"closed": "PWI4 closed",
           "not_running": "PWI4 was not running",
           }.get(result, "PWI4 could NOT be closed -- close it by hand before the next night")
    if result == "failed":
        _logger.warning("emergency: %s", msg)
    else:
        _logger.info("emergency: %s", msg)
    social_server.post_social_message(msg)
    return result


def _scope_confirmed_parked(mount_state: str, vision_parked: bool) -> bool:
    """The park rule for a roof close: vision CONFIRMED plus PWI4 not-DENIED.

    PWI4 'not_parked' is a denial (the mount is off park or moving) and wins
    over vision. PWI4 'unknown' (unreachable: not running, or the mount was
    power-cycled and has no home reference) is no information, and the
    AprilTag on the scope is then the only park sensor -- exactly the
    situation at every roof open, where the mount is unpowered. Pure.
    """
    if mount_state == "not_parked":
        return False
    return bool(vision_parked)


# A real pointing never reads far below the horizon: the park pose is at +1 deg.
# A mount powered on and never homed reports whatever its counters woke up with
# (2026-12-17: altitude -48.7 with the scope sitting at park).
MOUNT_ALT_PLAUSIBLE = (-5.0, 90.5)


def mount_position_plausible(alt) -> bool:
    """False when PWI4's altitude is one the scope cannot be at: not homed. Pure."""
    try:
        return MOUNT_ALT_PLAUSIBLE[0] <= float(alt) <= MOUNT_ALT_PLAUSIBLE[1]
    except (TypeError, ValueError):
        return False


def stop_park_decision(vision_parked: bool, mount_state: str, alt) -> str:
    """What stop! does about the mount once the roof reads OPEN. Pure.

    'none'    the mount is parked or unreachable: nothing to move.
    'camera'  PWI4 says off park but the camera sees the scope AT its park
              pose: do NOT park. On 2026-12-17 N.I.N.A aborted at its connect
              step, before FindHome; the mount, powered and never homed, read
              altitude -48.7; stop! believed it over the camera, sent a park,
              and an unhomed mount drove the parked scope 844 px off its pose
              under an open roof. The tag at its recorded pose is the physical
              fact; a park from there is a no-op at best.
    'refuse'  the camera does not see park and the mount's own position is
              impossible (not homed): a park would go somewhere unknown.
    'park'    the ordinary case: off park by both, coordinates believable.
    """
    if mount_state != "not_parked":
        return "none"
    if vision_parked:
        return "camera"
    if not mount_position_plausible(alt):
        return "refuse"
    return "park"


def capture_lost_verdict(nina_running: bool, misses: int, limit: int = 2):
    """(misses, lost) for the main wait: N.I.N.A gone on *limit* checks running. Pure.

    The sequence's own last step writes NONE before N.I.N.A quits, so N.I.N.A
    absent while the state still says IN_MAIN means it died or aborted, and
    nothing downstream will ever close the roof (2026-12-17: 'Failed to
    connect to Filter Wheel', AbortOnError, the roof left open with the run
    waiting on a state nobody would write).
    """
    misses = 0 if nina_running else misses + 1
    return misses, misses >= limit


# How old the last confirmed OPEN may be for a blind park: one night, not last week.
BLIND_PARK_OPEN_MAX_AGE_H = 16.0


def blind_park_refusal(*, mount_state, mount_motion, mount_powered, camera_ok, frame_roof_verdicts,
                       open_confirmed, motion_possible, roof_plug, roof_lock_held,
                       now) -> str | None:
    """Why a stop! must NOT park a scope whose roof it cannot see, or None to park. Pure.

    The hardware rule is "never move the scope unless the roof is confirmed
    open". On 2026-09-17 00:33 the unparked scope itself hid the scope tag, the
    roof tag and the gold star, so the stop! read the roof as ambiguous, did not
    park, and left the mount TRACKING -- still moving, roof unconfirmed -- until
    the operator arrived. The roof was open.

    Operator decision 2026-09-17: in that case, park when the roof is provably
    where it was last SEEN open. "Confirmed open now" is replaced by "confirmed
    open earlier, and nothing that could move the roof since":

      1. the mount is powered and PWI4 answers and says NOT parked, AND it
         was already connected and TRACKING when stop! read it, with a
         plausible altitude. Tracking means it was homed this session: every
         NINA main sequence (full_for_tonight.json, and no_imaging.json for
         image!! 3) opens with cdk17_start_sequence = ConnectEquipment ->
         FindHome -> ParkScope -> UnparkScope, and nothing tracks before that
         (the prelude only starts PWI4 and powers the switch; PWI4 does not
         home on connect). Slewing alone is NOT enough: the FindHome itself
         slews an unhomed mount. An unhomed mount also
         reads "not parked" -- after a power cycle PWI4 reported alt -48.7
         for a parked scope (2026-08-19) -- and a park from there slews to a
         meaningless position. Nothing here connects or homes the mount.
      2. the camera returned frames, and no frame decoded the roof tag at its
         shut position (positive evidence of shut refuses outright)
      3. a gating read confirmed OPEN within BLIND_PARK_OPEN_MAX_AGE_H, the
         roof has not been powered/fired since, the roof motor plug reads OFF
         now, and no roof move holds the lock

    The failure this guards is a roof that moved after it was seen open (relay
    misfire, physical control, stall part way) -- a half-closed roof over a
    tracking scope looks exactly like 00:33. Condition 3 is what catches it,
    except a move by hand with the motor plug off, which nothing here can see;
    the open limit switch will.
    """
    if mount_state != "not_parked":
        return "PWI4 does not report the mount unparked (%s)" % mount_state
    motion = mount_motion or {}
    if motion.get("connected") is not True:
        return "mount not connected in PWI4 (a park would need a connect)"
    if motion.get("tracking") is not True:
        return ("mount was not tracking, so it may not be homed (a stop! during "
                "FindHome, or before it); a park could slew to a meaningless position")
    alt = motion.get("alt")
    if alt is None or not (0.0 <= alt <= 90.0):
        return "mount altitude %s is not plausible; position unknown" % alt
    if mount_powered is not True:
        return "telescope mount plug not confirmed ON"
    if not camera_ok:
        return "the camera returned no frames"
    if "shut" in (frame_roof_verdicts or ()):
        return "a frame read the roof tag at its SHUT position"
    if open_confirmed is None:
        return "no record of the roof being confirmed open"
    age_h = (now - open_confirmed).total_seconds() / 3600.0
    if age_h > BLIND_PARK_OPEN_MAX_AGE_H or age_h < 0:
        return "roof last confirmed open %.1f h ago" % age_h
    if motion_possible is not None and motion_possible >= open_confirmed:
        return ("the roof was powered/fired at %s, after it was last confirmed open at %s"
                % (motion_possible.strftime("%H:%M:%S"), open_confirmed.strftime("%H:%M:%S")))
    if roof_plug != 0:
        return "roof motor plug not confirmed OFF (%s)" % roof_plug
    if roof_lock_held:
        return "a roof move is in progress"
    return None


def _read_mount_motion() -> dict:
    """{connected, tracking, slewing, alt} from PWI4, read BEFORE anything is stopped. Never connects."""
    try:
        from hardware_control.pwi4_client import PWI4
        st = PWI4().status()
        return {"connected": bool(st.mount.is_connected),
                "tracking": bool(st.mount.is_tracking),
                "slewing": bool(st.mount.is_slewing),
                "alt": st.mount.altitude_degs}
    except Exception:  # noqa: BLE001
        _logger.exception("emergency: PWI4 status read failed")
        return {}


def _park_connected_mount() -> bool:
    """mount_park on an already-connected mount. Unlike park_scope it never
    connects (so never risks a connect-time home) and never homes."""
    from hardware_control.pwi4_client import PWI4
    pwi4 = PWI4()
    if not pwi4.status().mount.is_connected:
        _logger.warning("emergency: blind park skipped -- mount no longer connected")
        return False
    pwi4.mount_park()
    time.sleep(30)
    return True


def _stop_mount_motion() -> str:
    """Stop any slew and turn tracking off. Not a move: it ends one. Returns a word for the log."""
    try:
        from hardware_control.pwi4_client import PWI4
        pwi4 = PWI4()
        pwi4.mount_stop()
        pwi4.mount_tracking_off()
        return "stopped"
    except Exception as exc:  # noqa: BLE001
        _logger.exception("emergency: could not stop the mount")
        return "NOT stopped (%s)" % type(exc).__name__


def _blind_park(dev_map, inside_view, parked, closed, is_open, mount_state):
    """stop! with the roof ambiguous and the mount unparked: stop it, then park if the evidence allows.

    Returns the (parked, closed, is_open, mount_state) the caller should branch
    on: a fresh read after a park, or the inputs unchanged after a refusal.
    """
    motion = _read_mount_motion()          # before the stop: was it tracking?
    stopped = _stop_mount_motion()
    _logger.info("emergency: roof ambiguous, mount unparked (%s) -- tracking %s", motion, stopped)

    from sentry import kasa_state
    det = dict(kasa_state.last_detail or {})
    frames = det.get("per_frame") or []
    ev = roof_evidence.read()
    mount_powered = roof_plug = None
    try:
        if dev_map is None:
            dev_map = asyncio.run(ku.make_discovery_map(expect=("Telescope mount", "Roof motor")))
        if "Telescope mount" in dev_map:
            mount_powered = ku.legacy_relay(dev_map["Telescope mount"]) == 1
        if "Roof motor" in dev_map:
            roof_plug = ku.legacy_relay(dev_map["Roof motor"])
    except Exception:  # noqa: BLE001
        _logger.exception("emergency: plug reads for the blind park failed")
    why = blind_park_refusal(
        mount_state=mount_state, mount_motion=motion, mount_powered=mount_powered,
        camera_ok=bool(det.get("camera")) and bool(frames),
        frame_roof_verdicts=[f.get("roof") for f in frames],
        open_confirmed=ev["open_confirmed"], motion_possible=ev["motion_possible"],
        roof_plug=roof_plug, roof_lock_held=_roof_lock.locked(),
        now=datetime.now().astimezone())
    _logger.info("emergency: blind park evidence: open_confirmed=%s motion_possible=%s "
                 "roof_plug=%s mount_powered=%s frames=%s -> %s",
                 ev["open_confirmed"], ev["motion_possible"], roof_plug, mount_powered,
                 [f.get("roof") for f in frames], why or "PARK")
    if why:
        msg = ("EMERGENCY: roof not visible and scope NOT parked; tracking %s. Not parking: %s. "
               "Park in PWI4, check the roof, then roof!! close" % (stopped, why))
        social_server.post_social_message(msg)
        pushover.push_message(msg, inside_view)
        return parked, closed, is_open, mount_state

    social_server.post_social_message(
        "Roof not visible (scope in the way) but last confirmed open at %s with no roof "
        "movement since — tracking %s, parking scope" % (ev["open_confirmed"].strftime("%H:%M"), stopped))
    try:
        if _ask_mount("MOUNT_MOVE_REQUESTED", "blind park",
                      _roof_evidence(parked, closed, is_open),
                      {"direction": "park", "blind_park": True,
                       "why": "stop!: roof hidden by the scope",
                       "open_confirmed": ev["open_confirmed"].isoformat()},
                      emergency=True):
            _park_connected_mount()
    except Exception:
        _logger.exception("emergency: blind park failed")
        social_server.post_social_message("Park command FAILED (see log)")
    mount_state = pwi4_utils.mount_park_state()
    parked, closed, is_open, _ = get_status_with_lights()
    _logger.info("emergency: after blind park: vision parked=%s closed=%s open=%s; mount=%s",
                 parked, closed, is_open, mount_state)
    return parked, closed, is_open, mount_state


def _keep_camera_park(dev_map, motion, parked, mount_state):
    """stop!, roof open: the camera sees the scope at park, PWI4 says off park.

    Nothing is moved. Any motion is ended (not a move), the camera looks again,
    and if the scope is still at its pose the mount's power is cut: an
    unpowered mount cannot move, and the tag is then the only park sensor,
    which is the situation at every roof open. Returns (parked, mount_state):
    'unknown' when the power is confirmed off, so the roof may close on
    vision; 'not_parked' otherwise, which leaves the roof open and says so.
    """
    stopped = _stop_mount_motion()
    _logger.info("emergency: camera sees park, mount says off park (%s) -- motion %s, not parking",
                 motion, stopped)
    social_server.post_social_message(
        "Camera sees the scope AT park; the mount says it is not (altitude %s). "
        "Not parking: the camera is believed, the mount is powered down" % motion.get("alt"))
    time.sleep(5)
    parked, _closed, _open, _ = get_status_with_lights()
    if not parked:
        _logger.warning("emergency: scope left its park pose after the stop -- back to the park path")
        return parked, mount_state
    try:
        if dev_map is None:
            dev_map = asyncio.run(ku.make_discovery_map())
        off = asyncio.run(ku.kasa_do(dev_map, {"Telescope mount": 'off'},
                                     ku.RETRY_URGENT)).get("Telescope mount")
    except Exception:
        _logger.exception("emergency: mount power-off failed")
        off = False
    if off:
        _logger.info("emergency: mount power confirmed off; park rests on the camera")
        return parked, "unknown"
    _logger.error("emergency: mount power-off NOT CONFIRMED; the roof stays open")
    return parked, mount_state


def _emergency_stop_sequence() -> None:
    """Body of the emergency stop (see :func:`unsafe_cmd`).

    Never closes the roof unless the scope is confirmed parked
    (:func:`_scope_confirmed_parked`). Every hardware step is fenced so one
    failure cannot end the sequence half-done: on 2026-09-10 PWI4 was not
    running, park_scope() raised, and the job died before the roof close --
    the roof was closed by hand and neither the dehumidifier nor the Pegasus
    ports were touched. A failure now is posted and pushed, and the sequence
    still ends in :func:`_power_down_after_close` whenever the roof is
    confirmed closed.
    """
    try:
        _emergency_stop_body()
        _note_conductor("ESTOP_DONE")
    except Exception as exc:  # noqa: BLE001 -- the job runner would only log it
        _logger.exception("emergency: stop sequence FAILED")
        msg = "EMERGENCY STOP FAILED (%s: %s) -- check the observatory" % (type(exc).__name__, exc)
        social_server.post_social_message(msg)
        _note_conductor("ESTOP_FAILED", {"error": "%s: %s" % (type(exc).__name__, exc)})
        try:
            pushover.push_message(msg, priority=2)
        except Exception:
            _logger.exception("emergency: pushover failed")


def _emergency_stop_body() -> None:
    utils.set_install_dir()
    inside_view = config.data()["camera safety"]["scope_view"]

    # 1. Signal the running imaging worker to unwind (skips the flats sequence),
    #    and set the safety flag so any safety-gated code also bails.
    request_abort()
    try:
        with open("safety.txt", "w") as file:
            file.write("USER UNSAFE")
    except Exception:
        _logger.exception("emergency: failed to write safety.txt")

    # 1b. The conductor holds the night (ESTOP). Until 2026-09-25 stop! never
    #     told it: on 09-17 it sat in SAFE_HOLD, learned from safety.txt,
    #     while legacy code powered the mount and launched flats.
    _tell_conductor_estop()

    # 2. Kill NINA only — PWI4 must stay alive so we can park the mount.
    _kill_nina()
    try:
        from fits_processing import frame_watcher
        frame_watcher.stop()
    except Exception:
        _logger.exception("emergency: frame_watcher.stop failed")

    # 3. Read observatory state. Turn the inside light on first so vision is
    #    reliable (during imaging the room is dark); the mount reading is
    #    three-way: parked / not_parked / unknown (PWI4 unreachable).
    dev_map = None
    try:
        dev_map = asyncio.run(ku.make_discovery_map())
        turn_inside_light_on(dev_map)
        time.sleep(30)  # let the camera adjust to the lit room before vision
    except Exception:
        _logger.exception("emergency: could not turn on inside light")

    parked, closed, is_open, _ = get_status_with_lights()
    mount_state = pwi4_utils.mount_park_state()
    _logger.info(
        "emergency: vision parked=%s closed=%s open=%s; mount=%s",
        parked, closed, is_open, mount_state,
    )

    # 3b. Roof unreadable with the mount unparked: the scope may be what hides
    #     the tags (2026-09-17). Stop it, and park if the roof provably has not
    #     moved since it was last seen open; then branch on a fresh read.
    blind_park_tried = not is_open and not closed and mount_state == "not_parked"
    if blind_park_tried:
        parked, closed, is_open, mount_state = _blind_park(
            dev_map, inside_view, parked, closed, is_open, mount_state)

    # 4. Branch on roof position (safety-critical).
    if is_open:
        # Roof confirmed open → safe to slew/park the scope. But first: does
        # the scope need moving at all, and can the mount be believed?
        motion = _read_mount_motion() if mount_state == "not_parked" else {}
        decision = stop_park_decision(parked, mount_state, motion.get("alt"))
        if decision == "camera":
            parked, mount_state = _keep_camera_park(dev_map, motion, parked, mount_state)
        elif decision == "refuse":
            stopped = _stop_mount_motion()
            msg = ("EMERGENCY: scope NOT at park by the camera, and the mount reports altitude "
                   "%s, which it cannot be at (not homed); tracking %s. Not parking: an unhomed "
                   "park goes somewhere unknown. Home and park in PWI4, then roof!! close"
                   % (motion.get("alt"), stopped))
            _logger.warning(msg)
            social_server.post_social_message(msg)
            pushover.push_message(msg, inside_view, priority=2)
            set_imaging_state(ImagingState.NONE)
            return
        if mount_state == "not_parked":
            social_server.post_social_message("Roof open — parking scope")
            try:
                if _ask_mount("MOUNT_MOVE_REQUESTED", "park",
                              _roof_evidence(parked, closed, is_open),
                              {"direction": "park", "why": "stop!"}, emergency=True):
                    pwi4_utils.park_scope()
            except Exception:
                _logger.exception("emergency: park_scope failed")
                social_server.post_social_message("Park command FAILED (see log)")
            mount_state = pwi4_utils.mount_park_state()
            parked, closed, is_open, _ = get_status_with_lights()
            _logger.info("emergency: after park: vision parked=%s; mount=%s", parked, mount_state)

        if _scope_confirmed_parked(mount_state, parked):
            # Parked + roof open → end.do_main() closes the roof + full shutdown
            # (it re-confirms parked via vision before toggling the roof, and
            # cuts mount power first). It returns whether the roof was
            # CONFIRMED closed; a crash inside it counts as not confirmed.
            social_server.post_social_message("Scope parked — closing roof and shutting down")
            # The imaging train goes off BEFORE the roof moves, as on a normal
            # night (the N.I.N.A end sequence switches the ports off, then
            # end.bat closes). Owner, 2026-11-03: the same close either way;
            # with the fan running the roof audio read 23-24x its floor
            # against 150-347x and judged both stop! closes "bad".
            _power_off_pegasus_train()
            roof_closed = False
            try:
                roof_closed = bool(end.do_main())
            except Exception:
                _logger.exception("emergency: end.do_main failed")
                social_server.post_social_message("End sequence FAILED (see log)")
            # Backstop: if do_main failed before its power-off step (its blanket
            # except only logs), the mount would stay powered all night. Parked
            # is confirmed here, so force the Kasa switch off.
            try:
                if dev_map is None:
                    dev_map = asyncio.run(ku.make_discovery_map())
                if asyncio.run(ku.kasa_do(dev_map, {"Telescope mount": 'off'},
                                          ku.RETRY_URGENT)).get("Telescope mount"):
                    _logger.info("emergency: mount power confirmed off")
                else:
                    # "confirmed" was previously logged whether or not anything
                    # happened. On an emergency path that is the worst possible
                    # place for a reassuring log line that is not evidence.
                    _logger.error("emergency: mount power-off NOT CONFIRMED -- "
                                  "the mount may still be live")
                    pushover.push_message(
                        "EMERGENCY: could not confirm mount power off", priority=2)
            except Exception:
                _logger.exception("emergency: mount power-off backstop failed")
            if roof_closed:
                _power_down_after_close(pegasus=False)
            else:
                # The roof close is what the rest of the power-down waits on;
                # do not dehumidify an open building.
                msg = ("EMERGENCY: roof NOT confirmed closed -- dehumidifier left off; "
                       "check the observatory")
                social_server.post_social_message(msg)
                pushover.push_message(msg, inside_view)
        else:
            # Never close the roof over a scope we can't confirm is parked.
            msg = ("EMERGENCY: scope NOT confirmed parked (vision parked=%s, mount %s) "
                   "— roof LEFT OPEN, manual help needed" % (parked, mount_state))
            social_server.post_social_message(msg)
            pushover.push_message(msg, inside_view)
            set_imaging_state(ImagingState.NONE)

    elif closed:
        # Roof already closed. Nothing moves on this branch, so either park
        # sensor reading parked is enough (a denial from PWI4 still refuses).
        if mount_state == "parked" or _scope_confirmed_parked(mount_state, parked):
            # Already a safe geometry → power down only. Do NOT call end.do_main()
            # here: it unconditionally toggles the roof when parked, which would
            # re-open a closed roof.
            social_server.post_social_message("Roof already closed, scope parked — powering down")
            try:
                if dev_map is not None:
                    asyncio.run(ku.kasa_do(dev_map, {
                        "Telescope mount": 'off',
                        "Roof motor": 'off',
                        "Iris inside light": 'off',
                    }, ku.RETRY_URGENT))
            except Exception:
                _logger.exception("emergency: lightweight shutdown failed")
            _power_down_after_close()
            set_imaging_state(ImagingState.NONE)
        else:
            # Unparked scope under a closed roof — no safe automatic action.
            msg = ("EMERGENCY: roof closed but scope NOT confirmed parked (vision "
                   "parked=%s, mount %s) — manual help needed" % (parked, mount_state))
            social_server.post_social_message(msg)
            pushover.push_message(msg, inside_view)
            set_imaging_state(ImagingState.NONE)

    else:
        # Roof position ambiguous (neither confidently open nor closed). A blind
        # park that refused has already said why; do not push twice.
        msg = "EMERGENCY: roof position ambiguous — no safe automatic action, manual help needed"
        social_server.post_social_message(msg)
        if not blind_park_tried or mount_state == "parked":
            pushover.push_message(msg, inside_view)
        set_imaging_state(ImagingState.NONE)


def resolve_cmd(words: list[str], account: str) -> None:
    """Release the conductor from FAULT_ROOF_UNKNOWN or ESTOP. Command: ``resolve!``

    The holds are left ONLY by this operator event (iris/core/machine.py):
    a roof stall, a move that never confirmed, a restart mid-move or a
    contradiction between roof sensors parks the machine in a hold, and
    nothing automatic can re-arm it. Issue this after LOOKING at the roof --
    it is a statement that the roof is where the sensors now say it is.
    """
    from iris import client as conductor
    before = conductor.state()
    if before is None:
        social_server.post_social_message("resolve!: conductor unreachable — nothing to resolve")
        return
    reply = conductor.post_event("OPERATOR_RESOLVE", "operator", {"account": account})
    if reply is None:
        social_server.post_social_message("resolve!: conductor unreachable — nothing to resolve")
        return
    if reply.get("accepted"):
        social_server.post_social_message(
            f"resolve!: conductor {reply.get('was')} -> {reply.get('state')} (by {account})")
    else:
        social_server.post_social_message(
            f"resolve!: nothing to resolve — conductor is in {before.get('state')}")


def safe_cmd(words: list[str], account: str) -> None:
    """Mark conditions as safe for imaging — writes USER SAFE to safety.txt.

    Must be issued before starting an imaging run; ``doit_cmd`` checks this
    at multiple safety gates throughout the night.
    Command: ``safe!``
    """
    social_server.post_social_message("User has said imaging is safe")
    utils.set_install_dir()
    with open("safety.txt", "w") as file:
        file.write("USER SAFE")

class ImagingState(Enum):
    NONE         = "NONE"
    ACTIVE       = "ACTIVE"
    IN_PRELUDE   = "IN_PRELUDE"
    DONE_PRELUDE = "DONE_PRELUDE"
    IN_MAIN      = "IN_MAIN"
    DONE_MAIN    = "DONE_MAIN"
    IN_FLATS     = "IN_FLATS"
    DONE_FLATS   = "DONE_FLATS"


# ── Emergency abort signal ─────────────────────────────────────────
# Cooperative stop flag observed by doit_cmd's poll loops so an emergency
# stop (stop!) can unwind a running imaging job cleanly — in particular,
# WITHOUT falling through into the flats sequence, which would power the
# mount back on and relaunch NINA. Cleared by image_cmd/doflats_cmd at the
# start of every fresh run so a stale abort can never kill a new run.
_abort_event = threading.Event()

# Serializes roof movement (open/close/toggle). Always acquired non-blocking so
# a second roof command is refused rather than queued. For open/close it is
# taken inside open_roof/close_roof (before the vision check, so state can't
# change between check and toggle — this also serializes roof!! against the
# imaging run's open). For toggle, roof_cmd acquires it in the dispatch thread
# and the worker releases it; a threading.Lock has no owner thread, so
# cross-thread release is legal.
_roof_lock = threading.Lock()


# The Event alone only reaches runs in THIS process. The auto night runs in the
# scheduler process (scheduler_server -> image_cmd) while stop! runs in the web
# chat's, so on 2026-09-17 00:32 the run never saw the abort: stop! set imaging
# state NONE, the run read that as "main phase complete", powered the mount back
# on and launched flats with the roof open. The file carries the signal across.
ABORT_FLAG_PATH = os.path.join(
    os.path.abspath(os.path.join(os.path.dirname(__file__), '..')), "local", "emergency_abort.flag")


def request_abort() -> None:
    """Signal any in-progress imaging run, in any process, to abort at its next checkpoint."""
    _abort_event.set()
    try:
        os.makedirs(os.path.dirname(ABORT_FLAG_PATH), exist_ok=True)
        with open(ABORT_FLAG_PATH, "w") as fh:
            fh.write("%s pid=%d\n" % (datetime.now().isoformat(timespec="seconds"), os.getpid()))
    except OSError:
        _logger.exception("emergency: could not write %s -- runs in other processes "
                          "will NOT see this abort", ABORT_FLAG_PATH)


def clear_abort() -> None:
    """Clear the abort flag. Called when starting a fresh imaging/flats run."""
    _abort_event.clear()
    try:
        os.remove(ABORT_FLAG_PATH)
    except FileNotFoundError:
        pass
    except OSError:
        _logger.exception("could not remove %s", ABORT_FLAG_PATH)


def is_aborting() -> bool:
    """Return True if an emergency abort has been requested, by this process or another."""
    return _abort_event.is_set() or os.path.exists(ABORT_FLAG_PATH)


def set_imaging_state(state: ImagingState) -> None:
    """Persist the current imaging phase to imaging.txt and announce it on the web chat.

    External processes (NINA bat scripts) also call this via set_imaging_state.bat
    to signal phase transitions like DONE_PRELUDE or DONE_FLATS.
    """
    print (f"IMAGING_STATE {state.value}")
    utils.set_install_dir()
    with open("imaging.txt", "w") as file:
        file.write(f"IMAGING_STATE {state.value}")
    social_server.post_social_message(f"Imaging state: {state.value}")
    # The site's live panel follows the state change now, not at the next
    # 5-minute tick (scripts/live_trigger; detached, never raises).
    try:
        from scripts import live_trigger
        live_trigger.trigger("state " + state.value)
    except Exception:
        _logger.exception("live panel trigger failed")


def set_mode(mode: str) -> None:
    """Write the scheduler mode (auto or manual) to mode.txt and announce on the web chat."""
    utils.set_install_dir()
    with open("mode.txt", "w") as file:
        file.write(f"MODE {mode.upper()}")
    social_server.post_social_message(f"Mode: {mode}")


def mode_cmd(words: list[str], account: str) -> None:
    """Set the scheduler to auto or manual mode. Command: ``mode auto|manual``"""
    if len(words) < 3 or words[2] not in ("auto", "manual"):
        social_server.post_social_message("Usage: mode auto|manual")
        return
    set_mode(words[2])


def get_mode() -> str:
    """Read the current scheduler mode from mode.txt. Returns 'auto' or 'manual'."""
    utils.set_install_dir()
    try:
        with open("mode.txt", "r") as file:
            line = file.readline().strip()
        if line == "MODE AUTO":
            return "auto"
    except FileNotFoundError:
        pass
    return "manual"

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_SCRIPTS_DIR = os.path.join(_PROJECT_ROOT, "scripts")


def _kill_nina() -> None:
    """Forcefully terminate any running NINA.exe process.

    Uses taskkill /F so the kill is unconditional — no prompt, no grace period.
    Safe to call when NINA is not running (taskkill exits silently).
    """
    result = subprocess.run(
        ["taskkill", "/F", "/IM", "NINA.exe"],
        capture_output=True, text=True, shell=True,
    )
    if "SUCCESS" in result.stdout or "success" in result.stdout.lower():
        _logger.info("NINA.exe forcefully terminated")
        social_server.post_social_message("NINA process terminated")
    else:
        _logger.info("NINA.exe was not running (nothing to kill)")


def is_nina_running() -> bool:
    """Return True if a NINA.exe process is currently running.

    Used as a hardware-truth check independent of ``imaging.txt`` (the state
    file can be cleared by a process restart while NINA keeps imaging), so we
    never launch a second imaging run on top of a live one.
    """
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq NINA.exe"],
            capture_output=True, text=True, shell=True,
        )
        return "NINA.exe" in (result.stdout or "")
    except Exception:
        _logger.exception("is_nina_running check failed")
        return False


def on_nina(words: Optional[list[str]], account: Optional[str]) -> None:
    """Launch the NINA prelude script (blocking).

    Runs on_nina.bat which connects the mount, performs a meridian flip if
    needed, runs autofocus, and slews to the target. Blocks until the bat
    file exits.
    """
    print("Starting Nina")
    subprocess.run([os.path.join(_SCRIPTS_DIR, "on_nina.bat")], shell=True)
    print("Done with Nina")


def image_nina1(words: Optional[list[str]], account: Optional[str]) -> None:
    """Launch the primary NINA imaging sequence (non-blocking Popen)."""
    print("Starting Nina")
    subprocess.Popen([os.path.join(_SCRIPTS_DIR, "image_nina1.bat")], shell=True)
    print("Done with Nina")

def image_nina2(words: Optional[list[str]], account: Optional[str]) -> None:
    """Launch the secondary NINA imaging sequence (non-blocking Popen)."""
    print("Starting Nina")
    subprocess.Popen([os.path.join(_SCRIPTS_DIR, "image_nina2.bat")], shell=True)
    print("Done with Nina")


def home_and_park(words: Optional[list[str]], account: Optional[str]) -> None:
    """Slew the scope home and park it via NINA (non-blocking Popen). No imaging."""
    print("Starting Nina home and park")
    subprocess.Popen([os.path.join(_SCRIPTS_DIR, "home_and_park.bat")], shell=True)
    print("Done with Nina home and park")


def shutdown(words: list[str], account: str) -> None:
    """Placeholder for a future shutdown command. Currently a no-op."""
    return


def dbb_cmd(words: list[str], account: str) -> None:
    """Rehash and fully rebuild the imaging queue from scratch. Command: ``dbb``"""
    instructions.rehash_db()
    instructions.create_instructions_table(True)


def dbr_cmd(words: list[str], account: str) -> None:
    """Rehash the imaging queue and regenerate the instructions table. Command: ``dbr``"""
    removed = instructions.normalize_and_deduplicate_db()
    if removed:
        social_server.post_social_message(f"Normalized DSO names, removed {removed} duplicate(s)")
    instructions.rehash_db()
    instructions.create_instructions_table()


def dbd_cmd(words: list[str], account: str) -> None:
    """Delete an entry from the imaging queue by ID. Command: ``dbd <id>``"""
    instructions.delete_instruction_db(words[2])

    instructions.create_instructions_table()


def dbc_cmd(words: list[str], account: str) -> None:
    """Mark an imaging queue entry as completed by ID. Command: ``dbc <id>``

    Since 2026-12-02 the completion is journaled like the other queue
    commands and replans tonight when the target is in the noon plan
    (`_replan_after_change`): NGC 1055 was published on 12-01 and the next
    noon still gave it two hours, and a `dbc` alone would have left the plan
    record and the sequence pointing at it until the sunset check."""
    logger = logging.getLogger(__name__)
    logger.info("db_cmd %s", words)
    if len(words) < 3:
        social_server.post_social_message("Usage: dbc <id>  (the id column of `db`)")
        return
    row = instructions.row_for_hash(words[2])
    instructions.set_completed_instruction_db(words[2])
    instructions.create_instructions_table()
    if not row or not row.get("dso"):
        social_server.post_social_message(f"dbc {words[2]}: no queue row carries that id")
        return
    dso = row["dso"]
    try:
        from iris import client as conductor
        conductor.post_event("QUEUE_FIELD", "operator",
                             {"dso": dso, "field": "status", "value": "completed", "by": account}, kind="note")
    except Exception:
        _logger.exception("dbc: journal note failed")
    social_server.post_social_message(f"{dso}: completed (`reopen {dso}` would put it back to waiting)")
    _replan_after_change(dso, "dbc")


def reopen_cmd(words: list[str], account: str) -> None:
    """Undo auto-stop's verdict: put a `converged` target back to `waiting`
    and keep auto-stop off it for N nights (default 7). ADR 0016, A4.

    Usage: reopen <dso> [for N]

    A reopened target's convergence record still says done, so the row
    gets `auto_stop_hold_until` (control/auto_stop.HOLD_KEY) and the noon
    evaluation leaves it alone until that night has passed. On a target
    that is already waiting the command only sets the hold. `completed`
    (`dbc`) is the owner's word and is not undone here.
    """
    from control import auto_stop
    args = words[2:]
    toks, nights, err = filter_plan.split_for_nights(args)
    if err:
        social_server.post_social_message(err)
        return
    dso_name = " ".join(toks).strip()
    if not dso_name:
        social_server.post_social_message("Usage: reopen <dso> [for N]  e.g. reopen ngc1961 for 3")
        return
    nights = nights or auto_stop.DEFAULT_REOPEN_NIGHTS
    row = instructions.get_instruction_by_dso(dso_name)
    if not row:
        social_server.post_social_message(f"{dso_name} is not in the queue")
        return
    status = str(row.get("status") or "")
    if status == "completed":
        social_server.post_social_message(
            f"{dso_name} is completed (your `dbc`), not converged; `image {dso_name}` queues it again")
        return
    now = datetime.now()
    until = filter_plan.until_for(now, nights)
    changed = False
    if status == auto_stop.CONVERGED:
        changed = instructions.set_status_db(dso_name, "waiting", why="reopened by %s" % account,
                                             who=account)
    instructions.set_field_db(dso_name, auto_stop.HOLD_KEY, until)
    try:
        from iris import client as conductor
        conductor.post_event("REOPENED", "operator",
                             {"dso": dso_name, "from": status, "by": account, "hold_until": until},
                             kind="note")
    except Exception:
        _logger.exception("reopen: journal note failed")
    try:
        instructions.create_instructions_table()
    except Exception:
        _logger.exception("reopen: table refresh failed")
    span = "tonight only" if nights == 1 else "%d nights, through %s" % (nights, until)
    if changed:
        social_server.post_social_message(
            f"{dso_name} reopened: back in the queue as waiting; auto-stop leaves it alone for {span}.")
    else:
        social_server.post_social_message(
            f"{dso_name} is {status or 'waiting'}; auto-stop leaves it alone for {span}.")


def _publish_decide(words: list[str], account: str, decision: str) -> None:
    """approve <dso> / reject <dso> [why] (D3): record the owner's decision on
    the draft the Spark journaled (DRAFT_READY), by its hash, and journal it."""
    from control import publish_gate
    args = words[2:]
    if not args:
        social_server.post_social_message(f"Usage: {decision} <dso>" + (" [why]" if decision == "reject" else ""))
        return
    root = _PROJECT_ROOT
    drafts = publish_gate.read_journal_drafts(root)
    # the name is the leading tokens that match a known draft, the rest is the why
    key, why = None, ""
    for n in range(len(args), 0, -1):
        cand = "".join(args[:n]).lower()
        if cand in drafts:
            key, why = cand, " ".join(args[n:])
            break
    if key is None:
        key = "".join(args[:1]).lower()
        why = " ".join(args[1:])
    d = drafts.get(key)
    if d is None:
        social_server.post_social_message(
            f"{key}: no draft awaiting a decision (the Spark journals DRAFT_READY when one is ready; `drafts` lists them)")
        return
    gate = publish_gate.gate_mode(config.data())
    entry = publish_gate.record_decision(os.path.join(root, publish_gate.DECISIONS_FILE), key, decision,
                                         d.get("draft_hash"), account, why)
    try:
        from iris import client as conductor
        conductor.post_event(publish_gate.APPROVED_EVENT if decision == "approve" else publish_gate.REJECTED_EVENT,
                             "operator", {"dso": key, "draft_hash": d.get("draft_hash"), "by": account, "why": why},
                             kind="note")
    except Exception:
        _logger.exception("%s: journal note failed", decision)
    if decision == "approve":
        social_server.post_social_message(
            f"{key} approved (draft {str(d.get('draft_hash') or '')[:12]}, {d.get('recipe')} {d.get('product')}). "
            + ("The Spark publishes it on its next poll." if gate == "live"
               else f"Gate is {gate}: recorded, nothing publishes until publish.gate = live."))
    else:
        social_server.post_social_message(
            f"{key} rejected (draft {str(d.get('draft_hash') or '')[:12]})" + (f": {why}" if why else "")
            + ". A re-render with new frames makes a fresh draft and a fresh card.")


def approve_cmd(words: list[str], account: str) -> None:
    """Approve a draft for publishing. Usage: approve <dso>"""
    _publish_decide(words, account, "approve")


def reject_cmd(words: list[str], account: str) -> None:
    """Reject a draft. Usage: reject <dso> [why]"""
    _publish_decide(words, account, "reject")


def drafts_cmd(words: list[str], account: str) -> None:
    """The drafts awaiting a decision, with what would happen to each. Usage: drafts"""
    from control import publish_gate
    root = _PROJECT_ROOT
    gate = publish_gate.gate_mode(config.data())
    lines = publish_gate.drafts_lines(publish_gate.read_journal_drafts(root),
                                      publish_gate.load_decisions(os.path.join(root, publish_gate.DECISIONS_FILE)),
                                      datetime.now().date(), gate)
    social_server.post_social_message(f"Drafts (gate: {gate}):\n" + "\n".join("  " + ln for ln in lines))


def suggest_cmd(words: list[str], account: str) -> None:
    """What is worth adding to the queue this month (E2). Usage: suggest [N]

    Scores configs/candidates.json for the next month (control/suggest; the
    planner's horizon, the moon, what is queued, imaged or on the site) and
    posts the top N with reasons. Takes about a minute; nothing is queued --
    `image <name>` is yours.
    """
    n = None
    if len(words) > 2:
        if not words[2].isdigit() or int(words[2]) < 1:
            social_server.post_social_message("Usage: suggest [N]  e.g. suggest 5")
            return
        n = int(words[2])
    social_server.post_social_message("Scoring the candidates for the next month (about a minute)...")

    def _run():
        try:
            from control import suggest
            from scripts import suggest_targets
            s = suggest_targets.settings()
            ranked = suggest_targets.compute(config.data(), s)
            social_server.post_social_message(suggest.describe(ranked, n or int(s["top"])))
        except Exception as exc:  # noqa: BLE001
            _logger.exception("suggest failed")
            social_server.post_social_message(f"suggest failed: {exc!r}")
    jobs.spawn(_run)


def overhead_cmd(words: list[str], account: str) -> None:
    """What is flying over the observatory right now. Usage: overhead

    Asks the public ADS-B feed (control/overhead, adsb.lol, no key) for every
    airborne aircraft within the query radius and lists them nearest first,
    the ones passing over the roof marked. The Spark's overhead_watch logs
    the passes by itself; this is the on-demand look.
    """
    def _run():
        try:
            from control import overhead
            social_server.post_social_message(overhead.nearby_report(config.data()))
        except Exception as exc:  # noqa: BLE001
            _logger.exception("overhead failed")
            social_server.post_social_message(f"overhead failed: {exc!r}")
    jobs.spawn(_run)


def panel_words(words: list[str]):
    """("status" | "off", None) or (None, error) from the words after `panel`. Pure."""
    rest = [w.lower() for w in words[1:]]
    if not rest:
        return "status", None
    if rest == ["off"]:
        return "off", None
    return None, "Usage: panel  (the light's state)  |  panel off"


def panel_cmd(words: list[str], account: str) -> None:
    """The flat panel's light. Usage: panel | panel off

    Reads the Alnitak panel through its ASCOM driver (hardware_control.
    flat_panel), or switches it off. The port is N.I.N.A's while N.I.N.A is
    open, so during a run the answer is the driver's refusal, not a reading.
    Built 2026-11-26, the day after a failed flats run left the panel lit.
    """
    what, err = panel_words(words)
    if err:
        social_server.post_social_message(err)
        return

    def _run():
        try:
            st = flat_panel.ensure_off() if what == "off" else flat_panel.status()
            social_server.post_social_message(flat_panel.describe(st))
        except Exception as exc:  # noqa: BLE001
            _logger.exception("panel failed")
            social_server.post_social_message(f"panel failed: {exc!r}")
    jobs.spawn(_run)


def _queue_field(words: list[str], account: str, cmd: str) -> None:
    """hold / moon / maxhours / type (E3): the queue's hand-set fields as commands."""
    from control import queue_fields
    p = queue_fields.parse(cmd, words[2:])
    if p["error"]:
        social_server.post_social_message(p["error"])
        return
    dso = p["dso"]
    row = instructions.get_instruction_by_dso(dso)
    if not row or row.get("status") == "completed":
        social_server.post_social_message(f"{dso} is not in the queue" + (" (completed)" if row else ""))
        return
    if cmd == "hold":
        status = str(row.get("status") or "")
        if p["value"] == "held" and status not in ("waiting", "in process"):
            social_server.post_social_message(f"{dso} is {status}, not waiting; nothing to hold")
            return
        if p["value"] == "waiting" and status != "held":
            social_server.post_social_message(f"{dso} is {status}, not held")
            return
        ok = instructions.set_status_db(dso, p["value"], why=f"{cmd} by {account}", who=account)
    else:
        ok = instructions.set_field_db(dso, p["field"], p["value"])
    if not ok:
        social_server.post_social_message(f"{dso}: nothing changed")
        return
    try:
        instructions.create_instructions_table()
    except Exception:
        _logger.exception("%s: table refresh failed", cmd)
    try:
        from iris import client as conductor
        conductor.post_event("QUEUE_FIELD", "operator",
                             {"dso": dso, "field": p["field"], "value": p["value"], "by": account}, kind="note")
    except Exception:
        _logger.exception("%s: journal note failed", cmd)
    social_server.post_social_message(queue_fields.describe(cmd, dso, p["value"], row))
    _replan_after_change(dso, cmd)


def _replan_after_change(dso: str, what: str) -> None:
    """A row change on a target in tonight's plan re-runs the noon decision
    (control/queue_fields.replan_verdict, 2026-11-21): the conductor plans
    again, the scheduler rewrites the sequence and posts the filter line,
    and the site's board reads the new record. Silent when the change is not
    tonight's business; after the sunset check it says the change is
    tomorrow's. Never raises: the row is already written."""
    try:
        from iris import client as conductor
        from control import queue_fields
        if not conductor.drives_checks():
            return
        replan, text = queue_fields.replan_verdict(conductor.get_plan(), dso)
        if text:
            social_server.post_social_message(text)
        if replan:
            social_server.post_social_message(replan_reply_text(conductor.request_replan("chat:" + what)))
    except Exception:
        _logger.exception("replan after %s %s failed", what, dso)


def hold_cmd(words: list[str], account: str) -> None:
    """Hold a target out of the planning, or release it. Usage: hold <dso> [off]"""
    _queue_field(words, account, "hold")


def moon_cmd(words: list[str], account: str) -> None:
    """The target's moon rule. Usage: moon <dso> any|avoid|dark|clear"""
    _queue_field(words, account, "moon")


def maxhours_cmd(words: list[str], account: str) -> None:
    """Cap a target to a short block a night. Usage: maxhours <dso> N|clear"""
    _queue_field(words, account, "maxhours")


def type_cmd(words: list[str], account: str) -> None:
    """Set the object type the filter plan reads. Usage: type <dso> galaxy|nebula|clear"""
    _queue_field(words, account, "type")


def announce_cmd(words: list[str], account: str) -> None:
    """Say text on a Sonos speaker. Usage: announce <speaker_name> <text...>"""
    if len(words) < 4:
        social_server.post_social_message("Usage: announce <speaker_name> <text>")
        return
    speaker_name = words[2]
    text = " ".join(words[3:])
    try:
        sonos_utils.sonos_say(text, speaker_name)
    except Exception as e:
        social_server.post_social_message(f"Announce failed: {e}")


def prioritize_cmd(words: list[str], account: str) -> None:
    """
    Give a DSO top scheduling priority, or reset all priorities.
    Usage: prioritize <dso>  e.g. prioritize m 31
           prioritize        (no args — resets all waiting objects to equal priority)
    """
    if len(words) < 3:
        count = instructions.reset_all_priorities_db()
        social_server.post_social_message(f"All priorities reset ({count} objects)")
        return
    dso_name = words[2]
    if len(words) > 3:
        dso_name = dso_name + " " + words[3]
    matched = instructions.set_priority_instruction_db(dso_name, priority=100)
    if matched:
        social_server.post_social_message(f"{dso_name} set to top priority")
    else:
        social_server.post_social_message(f"{dso_name} not found in waiting instructions")


def rotate_cmd(words: list[str], account: str) -> None:
    """
    Set the camera position angle for a DSO, used when its sequence is generated.

    Usage: rotate <dso> <degrees>   (0 = long side east-west, 90 = north-south)
           rotate <dso> clear       (image at the rotator's park angle, 0)
           rotate <dso>             (show the current setting)

    e.g.   rotate m33 90
    The sequence then uses Center And Rotate for that target, so the rotator
    goes to the angle before the slot images. Flats are shot at the end of the
    night at whatever angle the rotator is left at.
    """
    args = words[2:]
    if not args:
        social_server.post_social_message("Usage: rotate <dso> <degrees> | rotate <dso> clear | rotate <dso>")
        return
    last = args[-1].lower()
    if last in ("clear", "none", "off"):
        dso_name = " ".join(args[:-1])
        ok = instructions.set_rotation_db(dso_name, None) if dso_name else False
        social_server.post_social_message(
            f"{dso_name}: rotation cleared, images at the park angle" if ok
            else f"{dso_name or '?'} not found in waiting instructions")
        return
    try:
        degrees = float(last)
        dso_name = " ".join(args[:-1])
    except ValueError:
        degrees = None
        dso_name = " ".join(args)
    if not dso_name:
        social_server.post_social_message("Usage: rotate <dso> <degrees>")
        return
    if degrees is None:
        cur = instructions.get_rotation(dso_name)
        social_server.post_social_message(
            f"{dso_name} rotation: " + (f"{cur:g}°" if cur is not None else "none (park angle, 0°)"))
        return
    ok = instructions.set_rotation_db(dso_name, degrees)
    social_server.post_social_message(
        f"{dso_name}: rotation set to {degrees % 360:g}° — applies when the sequence is next generated"
        if ok else f"{dso_name} not found in waiting instructions")


def filters_cmd(words: list[str], account: str) -> None:
    """
    Set an explicit filter plan for a DSO, used when its sequence is generated.

    Usage: filters <dso> <FILTER>=<count> [<FILTER>=<count> ...] [for N]
           filters <dso> for N      (put a last night on the existing plan)
           filters <dso> clear      (fall back to the automatic split)
           filters <dso>            (show the current plan)

    e.g.   filters bubble O-III=40 Ha=10
           filters ngc1961 L=2 R=1 G=1 B=1 for 2

    The counts are a RATIO (since 2026-09-10): the generator splits the
    target's good hours times cfg["nina"]["efficiency"] between the filters
    in that proportion, so one pass fits the night's window. They are only
    literal when the hours are unknown (a hand-made sequence for a target
    that is not in tonight's ranking).

    `for N` (C2, 2026-10-30): the plan applies for N nights and then the
    advisor decides again (control/filter_plan; the noon queue refresh drops
    it and says so). Since 2026-11-11 N counts nights the target was IMAGED,
    so a cloudy night is free, with a cap of max(30, 2 N) calendar nights.
    Without it the plan stands until cleared.
    """
    cfg = config.data()
    wheel = cfg.get("nina", {}).get("filter_wheel", {}) or {}
    args = words[2:]
    if not args:
        social_server.post_social_message(
            "Usage: filters <dso> <FILTER>=<count> ... [for N]  e.g. filters bubble O-III=40 Ha=10 for 2\n"
            "Filters: " + ", ".join(wheel))
        return

    # A filter token is the one with "=", so everything before the first one is
    # the name. That keeps two-word names like "m 31" working.
    name_parts = list(itertools.takewhile(lambda w: "=" not in w, args))
    rest = args[len(name_parts):]
    now = datetime.now()

    # `filters <dso> for N` with no filter tokens: a last night for the plan it has.
    if not rest and len(name_parts) >= 3 and name_parts[-2].lower() == "for":
        _toks, nights, err = filter_plan.split_for_nights(name_parts)
        dso_name = " ".join(name_parts[:-2])
        if err or not dso_name:
            social_server.post_social_message(err or "Usage: filters <dso> for N")
            return
        until, count = filter_plan.limit_for(now, nights)
        row = instructions.get_instruction_by_dso(dso_name) or {}
        if not instructions.set_filter_plan_until_db(dso_name, until, count=count):
            social_server.post_social_message(
                f"{dso_name} has no filter plan to limit (set one: filters {dso_name} <FILTER>=<count> ... for {nights})")
            return
        row[filter_plan.UNTIL_KEY] = until
        row[filter_plan.COUNT_KEY] = count
        social_server.post_social_message(
            f"{dso_name} filter plan {_ratio_text(row.get('filter_plan'))}"
            f"{filter_plan.describe_until(row, now)}; then the advisor decides.")
        return

    if name_parts and name_parts[-1].lower() in ("clear", "none", "off"):
        dso_name = " ".join(name_parts[:-1])
        if not dso_name:
            social_server.post_social_message("Usage: filters <dso> clear")
            return
        ok = instructions.set_filter_plan_db(dso_name, None)
        social_server.post_social_message(
            f"{dso_name}: filter plan cleared, back to the automatic split" if ok
            else f"{dso_name} not found in waiting instructions")
        if ok:
            _replan_after_change(dso_name, "filters")
        return

    dso_name = " ".join(name_parts)
    if not dso_name:
        social_server.post_social_message("Usage: filters <dso> <FILTER>=<count> ...")
        return

    if not rest:
        row = instructions.get_instruction_by_dso(dso_name) or {}
        plan = instructions.get_filter_plan(dso_name)
        if plan:
            text = _ratio_text(plan) + filter_plan.describe_until(row, now)
        elif row.get("filter_plan"):
            text = _ratio_text(row["filter_plan"]) + filter_plan.describe_until(row, now) \
                + " -- no longer applies; the advisor decides"
        else:
            text = "none (the advisor decides, else the split by object type)"
        social_server.post_social_message(f"{dso_name} filter plan: {text}")
        return

    rest, nights, err = filter_plan.split_for_nights(rest)
    if err:
        social_server.post_social_message(err)
        return
    if not rest:
        social_server.post_social_message("Usage: filters <dso> <FILTER>=<count> ... [for N]")
        return

    # How many filters this template can actually name. Block 0 of the sequence
    # is a $ref whose filter cannot be overridden, so it is not simply 4.
    limit = 3
    try:
        with open(cfg["nina"]["sequence_input"], encoding="utf-8-sig") as fh:
            limit = nina_sequence_gen.max_explicit_filters(json.load(fh))
    except Exception:
        _logger.exception("Could not read the sequence template; assuming %d filters", limit)

    plan: dict[str, int] = {}
    for token in rest:
        name, _, count = token.partition("=")
        name = name.strip()
        match = next((w for w in wheel if w.lower() == name.lower()), None)
        if match is None:
            social_server.post_social_message(
                f"Unknown filter '{name}'. Known: " + ", ".join(wheel))
            return
        if not count.strip().isdigit() or int(count) <= 0:
            social_server.post_social_message(
                f"'{token}' needs a positive exposure count, e.g. {match}=40")
            return
        if match in plan:
            social_server.post_social_message(f"{match} given twice")
            return
        plan[match] = int(count)

    if len(plan) > limit:
        social_server.post_social_message(
            f"At most {limit} filters per night — the sequence template has "
            f"{limit} blocks whose filter can be set. Got {len(plan)}.")
        return

    until, count = filter_plan.limit_for(now, nights) if nights else (None, None)
    if not instructions.set_filter_plan_db(dso_name, plan, until=until, count=count):
        social_server.post_social_message(f"{dso_name} not found in waiting instructions")
        return

    tail = (filter_plan.describe_until({filter_plan.UNTIL_KEY: until, filter_plan.COUNT_KEY: count}, now)
            + "; cloudy nights do not count; then the advisor decides."
            if until else ". Stands until `filters %s clear`." % dso_name)
    social_server.post_social_message(
        f"{dso_name} filter plan set: {_ratio_text(plan)} -- a ratio over each night's hours"
        + tail)
    _replan_after_change(dso_name, "filters")


def _ratio_text(plan) -> str:
    return ", ".join(f"{k}={v}" for k, v in (plan or {}).items()) or "none"


def sequence_cmd(words: list[str], account: str) -> None:
    """
    Generate a NINA sequence for a DSO. Usage: sequence <dso>  e.g. sequence m 31
    """
    cfg = config.data()

    # Accept one- or two-word DSO names: "sequence m 31" or "sequence ngc6888"
    if len(words) < 3:
        social_server.post_social_message("Usage: sequence <dso name>  e.g. sequence m 31")
        return

    dso_name = words[2]
    if len(words) > 3:
        dso_name = dso_name + " " + words[3]

    dso = instructions.resolve_target_by_name(dso_name)
    if dso is None:
        social_server.post_social_message(f"{dso_name} is not a known object")
        return

    ra_hours = dso.coord.ra.hour
    dec_degrees = dso.coord.dec.deg

    from astropy.time import Time
    above_horizon, _ = astro_dso_visibility.get_above_horizon_time(dso, Time.now())
    above_horizon_seconds = above_horizon.total_seconds() if above_horizon is not None else None

    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    template_path = Path(os.path.join(_project_root, cfg["nina"]["sequence_input"]))
    output_path = Path(cfg["nina"]["sequence_output"])

    # The hard end the scheduler would give this target tonight: the hour
    # after its last good hour (horizon, dawn, weather -- whichever first).
    # Without it the container loops until dawn whatever the forecast says.
    end = None
    try:
        window = astro_dso_visibility.window_tonight(
            os.path.join(_project_root, cfg["location"]["instructions"]), dso_name)
        end = window.end if window is not None else None
    except Exception:
        _logger.exception("sequence_cmd: no window for %s; ending at dawn", dso_name)

    try:
        filter_plan = nina_sequence_gen.generate_sequence(
            template_path=template_path,
            dso_name=dso_name,
            ra_hours=ra_hours,
            dec_degrees=dec_degrees,
            output_path=output_path,
            above_horizon_seconds=above_horizon_seconds,
            end=end,
        )
        # Report what the FILE says, read back from disk (2026-10-14).
        back = nina_sequence_gen.read_back(output_path)
        written = {}
        for _name, counts, _exp in back:
            for f, n in counts.items():
                written[f] = written.get(f, 0) + n
        plan_str = ("  ".join(f"{f}×{n}" for f, n in written.items()) + " (read back from the file)"
                    if written else "no exposure blocks in the file")
        end_str = ("ends %s" % end.strftime("%H:%M")) if end is not None \
            else "ends at dawn (not in tonight's ranking)"
        social_server.post_social_message(
            f"Sequence generated for {dso_name} "
            f"(RA {ra_hours:.4f}h  Dec {dec_degrees:+.4f}°) → {output_path.name}\n"
            f"{plan_str}  {end_str}"
        )
        _logger.info("sequence_cmd: generated sequence for %s  plan=%s  end=%s",
                     dso_name, filter_plan, end)
    except Exception as e:
        _logger.exception("sequence_cmd: failed for %s", dso_name)
        social_server.post_social_message(f"Failed to generate sequence for {dso_name}: {e}")


_TODO_FILE = os.path.join(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")), "todo.txt")


def todo_cmd(words: list[str], account: str) -> None:
    """Add an idea to the todo list, or display all current items.

    Usage:
        todo                    — show all items
        todo <text...>          — append a new item
    """
    if len(words) > 2:
        item = " ".join(words[2:])
        with open(_TODO_FILE, "a") as f:
            f.write(f"- {item}\n")
        social_server.post_social_message(f"Added: {item}")
    else:
        try:
            with open(_TODO_FILE, "r") as f:
                content = f.read().strip()
            if content:
                social_server.post_social_message(f"Todo list:\n{content}")
            else:
                social_server.post_social_message("Todo list is empty")
        except FileNotFoundError:
            social_server.post_social_message("Todo list is empty")


def log_cmd(words: list[str], account: str) -> None:
    """Show last N lines of iris.log. example: log 50"""
    n = 20
    if len(words) > 2:
        try:
            n = int(words[2])
        except ValueError:
            pass
    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    log_path = os.path.join(_project_root, "iris.log")
    try:
        with open(log_path, "r") as f:
            lines = f.readlines()
        tail = lines[-n:] if len(lines) >= n else lines
        social_server.post_social_message("".join(tail))
    except FileNotFoundError:
        social_server.post_social_message("iris.log not found")


_NINALOG_MAX_LINES = 200


def _tail_lines(path, n, block=65536):
    """Last *n* lines of a file, read from the END.

    N.I.N.A's log is tens of megabytes by the end of a night -- 12.6 MB after
    one session, and it only grows -- so the readlines() approach used for
    iris.log would pull the whole thing into memory to show five lines. This
    seeks backwards a block at a time instead and stops as soon as it has
    enough newlines.
    """
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = pos = fh.tell()
        buf = b""
        while pos > 0 and buf.count(b"\n") <= n:
            step = min(block, pos)
            pos -= step
            fh.seek(pos)
            buf = fh.read(step) + buf
    text = buf.decode("utf-8", errors="replace")
    return text.splitlines()[-n:], end


_NINALOG_SEQ_SCAN_BYTES = 8 * 1024 * 1024


def _tail_matching(path, n, pred, max_bytes=_NINALOG_SEQ_SCAN_BYTES, block=262144):
    """Last *n* lines satisfying *pred*, scanning backwards from the end.

    Sequence events are a thin slice of the log -- one exposure produces dozens
    of equipment lines around a single 'Starting ... Item: TakeExposure' -- so
    a fixed tail would return almost none of them. This keeps reading backwards
    until it has enough matches or hits *max_bytes*, which bounds the work on a
    log whose last sequence event may be hours back.
    """
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = pos = fh.tell()
        buf, hits, scanned = b"", [], 0
        while pos > 0 and scanned < max_bytes:
            step = min(block, pos)
            pos -= step
            scanned += step
            fh.seek(pos)
            buf = fh.read(step) + buf
            # Drop the first line: it may be truncated mid-way by the block
            # boundary, and would parse into a mangled event.
            body = buf.split(b"\n", 1)[1] if pos > 0 and b"\n" in buf else buf
            hits = [l for l in body.decode("utf-8", errors="replace").splitlines()
                    if pred(l)]
            if len(hits) >= n:
                break
    return hits[-n:], end, scanned


# 2026-08-26T04:38:04.3065|INFO|SequenceItem.cs|Run|208|Starting Category: ...
_LOGLINE_RE = re.compile(r"^(\d{4}-\d\d-\d\dT[\d:.]+)\|[^|]*\|[^|]*\|[^|]*\|[^|]*\|(.*)$")
_SEQ_RE = re.compile(r"^(Starting|Finishing) (Category|Trigger): (.*)$")


def _seq_events(lines):
    """Parse log lines into (when, verb, kind, label) sequence events."""
    out = []
    for ln in lines:
        m = _LOGLINE_RE.match(ln)
        if not m:
            continue
        s = _SEQ_RE.match(m.group(2).strip())
        if not s:
            continue
        out.append((m.group(1), s.group(1), s.group(2), s.group(3).strip()))
    return out


def _format_seq(events):
    """Render events newest-last, pairing each start with its finish.

    An unmatched start is the instruction still running, which is the whole
    point of looking -- it is marked rather than left to be inferred from the
    absence of a following line.
    """
    finishes = {}
    for when, verb, kind, label in events:
        if verb == "Finishing":
            finishes.setdefault(label, []).append(when)

    def _secs(a, b):
        try:
            return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()
        except Exception:
            return None

    rows = []
    for when, verb, kind, label in events:
        if verb != "Starting":
            continue
        if kind == "Trigger":
            # Triggers log a Starting and never a Finishing, so pairing them
            # would mark every trigger that ever fired as still running. They
            # are point events; say so and move on.
            rows.append("%s  %s  [trigger]" % (when[11:19], label))
            continue
        done = next((f for f in finishes.get(label, []) if f > when), None)
        if done is None:
            tail = "  <-- RUNNING"
        else:
            d = _secs(when, done)
            tail = "  (%.1fs)" % d if d is not None and d < 90 else (
                "  (%.1f min)" % (d / 60.0) if d is not None else "")
        rows.append("%s  %s%s" % (when[11:19], label, tail))
    return rows


def ninalog_cmd(words: list[str], account: str) -> None:
    """Show the last N lines of N.I.N.A's own log. example: ninalog 20

    Separate from `log`, which is iris.log -- this is N.I.N.A's, and it is the
    only place that says which sequence instruction is running right now
    ("Starting Category: Camera, Item: TakeExposure"), without adding script
    calls to the sequence to report it.

    The newest log file is chosen by mtime: N.I.N.A opens a new one per
    process, so the highest-numbered name is not reliably the current one after
    a restart.
    """
    args = [w for w in words[2:] if w]
    seq_only = bool(args) and args[0].lower() in ("seq", "sequence")
    if seq_only:
        args = args[1:]
    n = 5
    if args:
        try:
            n = int(args[0])
        except ValueError:
            social_server.post_social_message(
                f"ninalog: '{args[0]}' is not a number. "
                "Usage: ninalog [seq] [lines]")
            return
    if n < 1:
        social_server.post_social_message("ninalog: line count must be at least 1")
        return
    capped = min(n, _NINALOG_MAX_LINES)

    log_dir = Path(os.path.expanduser(r"~\AppData\Local\NINA\Logs"))
    try:
        candidates = [p for p in log_dir.glob("*.log") if p.is_file()]
    except OSError as exc:
        social_server.post_social_message(f"ninalog: cannot read {log_dir} ({exc})")
        return
    if not candidates:
        social_server.post_social_message(f"ninalog: no log files in {log_dir}")
        return
    newest = max(candidates, key=lambda p: p.stat().st_mtime)

    try:
        if seq_only:
            # Ask for more raw lines than rows wanted: each instruction emits a
            # Starting AND a Finishing, only the Starting becomes a row, and the
            # Finishing has to be inside the window or the duration cannot be
            # paired. 3x covers both plus the container and trigger lines that
            # are interleaved.
            raw, size, scanned = _tail_matching(
                newest, capped * 3,
                lambda l: "Starting Category:" in l or "Finishing Category:" in l
                or "Starting Trigger:" in l)
            lines = _format_seq(_seq_events(raw))[-capped:]
        else:
            lines, size = _tail_lines(newest, capped)
            scanned = None
    except OSError as exc:
        social_server.post_social_message(f"ninalog: could not read {newest.name} ({exc})")
        return

    age = time.time() - newest.stat().st_mtime
    header = "%s — %.1f MB, last written %s ago" % (
        newest.name, size / 1048576.0,
        "%.0fs" % age if age < 90 else "%.0f min" % (age / 60.0))
    if capped != n:
        header += "  (capped at %d lines)" % _NINALOG_MAX_LINES
    if seq_only:
        header += "  [sequence instructions]"
        if not lines:
            # Distinguish "none found" from "gave up looking": on a log whose
            # last sequence event is older than the scan window, silence would
            # otherwise read as an idle sequencer.
            hit_limit = scanned is not None and scanned >= _NINALOG_SEQ_SCAN_BYTES
            social_server.post_social_message(
                header + "\nNo sequence instructions in the last %.0f MB%s."
                % ((scanned or 0) / 1048576.0,
                   " (scan limit reached — the sequencer may have run earlier)"
                   if hit_limit else ""))
            return
    social_server.post_social_message(header + "\n" + "\n".join(lines))


def update_cmd(words: list[str], account: str) -> None:
    """Pull latest code from git and restart the server. example: update"""
    imaging_state = get_imaging_state()
    if imaging_state != ImagingState.NONE:
        social_server.post_social_message(
            f"Cannot update while imaging is active (state: {imaging_state.value}). "
            f"Issue stop! first, then retry."
        )
        return

    social_server.post_social_message("Update requested — pulling latest code…")

    def _do_update() -> None:
        _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        result = subprocess.run(
            ["git", "-C", _project_root, "pull"],
            capture_output=True, text=True,
        )
        output = (result.stdout + result.stderr).strip()
        if len(output) > 500:
            output = "…" + output[-500:]
        if result.returncode != 0:
            social_server.post_social_message(f"git pull failed — aborting restart:\n{output}")
            return
        social_server.post_social_message(f"git pull succeeded:\n{output}")
        social_server.post_social_message("Restarting in 2 seconds…")
        time.sleep(2)
        # os._exit skips atexit, so tear the job children down by hand —
        # otherwise they outlive the restart and post to a registry that no
        # longer holds their card.
        try:
            jobs.terminate_child_procs()
        except Exception:
            logger.exception("failed to terminate job children before restart")
        os._exit(social_server.RESTART_EXIT_CODE)

    jobs.spawn(_do_update)


def live_cmd(words: list[str], account: str) -> None:
    """Post a live view of the sky from the Kasa sky camera.

    Used to take dark-sky passes on the scope-top webcam; that camera was
    retired on 2026-09-07. The sky camera is the plate-solved one the sky
    monitor already reads (sentry/sky_camera), so this is one fresh frame from
    it plus the current live sky map render when one is recent. Read-only:
    never moves hardware or touches the lights. Safe while imaging.
    """
    def _run() -> None:
        from sentry import sky_camera
        cfg = config.data()
        out_path = cfg["camera safety"]["sky_view"]
        social_server.post_social_message("Capturing sky view from the sky camera…")
        try:
            got = sky_camera.capture(out_path=out_path)
        except Exception as e:  # noqa: BLE001
            _logger.exception("live capture failed")
            social_server.post_social_message(f"Sky view capture failed: {e}")
            return
        if not got or not os.path.exists(out_path):
            social_server.post_social_message("Sky view capture failed (no frame from the sky camera).")
            return
        social_server.post_social_message("Live sky — sky camera", image=out_path)
        skymap = os.path.join(os.path.dirname(_SCRIPTS_DIR), "local", "live_skymap.jpg")
        try:
            if os.path.exists(skymap) and time.time() - os.path.getmtime(skymap) < 15 * 60:
                social_server.post_social_message("Live sky map (last render)", image=skymap)
        except Exception:  # noqa: BLE001
            pass

    jobs.spawn(_run)


def optics_cmd(words: list[str], account: str) -> None:
    """Post optical quality diagnostic plots for a FITS frame.

    Usage:
        optics              — the last-imaged DSO's RICHEST frame tonight
        optics <dso>        — latest frame of the named DSO
        optics * <n>        — frame n of the last-imaged DSO
        optics <dso> <n>    — frame n of the named DSO

    With no arguments the frame is chosen by star count within the current
    session, not by being last. The last frame of a night is whatever the
    sequence stopped on -- often as the target sinks into the trees, or through
    cloud -- and optical metrics from a frame with a handful of stars describe
    those few stars more than they describe the telescope. Falls back to the
    latest frame when no cached star counts are available.

    Process-isolated (jobs.spawn_process) so the analysis runs on its own core,
    in true parallel with a concurrent command.
    """
    jobs.spawn_process(_optics_run, args=(words,))


def _optics_run(words: list[str]) -> None:
    from fits_processing import fitsfwhm, sky_brightness as sb

    _job_id = jobs.get_current_job()

    cfg = config.data()
    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    image_dir = Path(cfg["nina"]["image_dir"])
    arcsec_per_pixel = cfg["nina"]["arc_sec_per_pixel"]
    scratch_dir = os.path.join(_project_root, cfg["scratch"]["directory"])

    # Parse optional args: [dso_name] [frame_number]
    args = words[2:]
    frame_num: Optional[int] = None
    dso_arg: Optional[str] = None
    if args:
        if args[-1].isdigit():
            frame_num = int(args[-1])
            dso_arg = " ".join(args[:-1]).strip() or None
        else:
            dso_arg = " ".join(args).strip()
    if dso_arg == "*":
        dso_arg = None

    def _is_light(f: Path) -> bool:
        return f.parent.name.upper() == "LIGHT"

    def _find_dso_dir(fits_path: Path) -> Optional[Path]:
        d = fits_path.parent
        while d.parent != image_dir and d.parent != d:
            d = d.parent
        return d if d.parent == image_dir else None

    def _find_dso_dir_by_name(name: str) -> Optional[Path]:
        target = name.lower().replace(" ", "").replace("_", "")
        candidates = [
            d for d in image_dir.iterdir()
            if d.is_dir() and target in d.name.lower().replace(" ", "").replace("_", "")
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        def _latest(d: Path) -> float:
            try:
                return max(f.stat().st_mtime for f in d.rglob("*.fits") if _is_light(f))
            except ValueError:
                return 0.0
        return max(candidates, key=_latest)

    dso_dir: Optional[Path] = None

    if dso_arg:
        dso_dir = _find_dso_dir_by_name(dso_arg)
        if dso_dir is None:
            social_server.post_social_message(f"No image directory found for '{dso_arg}'")
            return
    else:
        all_fits = sorted(
            (f for f in image_dir.rglob("*.fits") if _is_light(f)),
            key=lambda f: f.stat().st_mtime,
        )
        if not all_fits:
            social_server.post_social_message("No FITS frames found")
            return
        dso_dir = _find_dso_dir(all_fits[-1])

    fits_files = sorted(
        (f for f in dso_dir.rglob("*.fits") if _is_light(f)),
        key=lambda f: f.stat().st_mtime,
    ) if dso_dir else []

    if not fits_files:
        social_server.post_social_message("No LIGHT frames found")
        return

    total_frames = len(fits_files)

    def _richest_frame_tonight():
        """(path, index, note) for tonight's frame with the most stars.

        None if it cannot be determined, in which case the caller falls back to
        the newest frame.

        The last frame of a night is a poor default for an OPTICS measurement.
        It is whatever the sequence happened to stop on -- often as the target
        sinks into the trees, or through cloud, or right before the run was
        cancelled -- and optical metrics measured on a frame with a handful of
        stars are dominated by the few stars that survived, not by the optics.
        The richest frame of the same night is the same telescope on the same
        night with the most evidence in it.

        Restricted to the CURRENT session rather than all history, because the
        point is to describe the optics as they are now: a frame from three
        weeks ago might be the richest ever and says nothing about tonight.
        """
        try:
            from fits_processing import imaging_artifacts as _ia
            cached = _ia.gather_dso_frames(dso_dir, latest_session_only=True)
        except Exception:
            return None
        by_path = {}
        for row in cached:
            p, n = row.get("path"), row.get("star_count")
            if p and isinstance(n, (int, float)) and n > 0:
                by_path[os.path.normcase(os.path.abspath(str(p)))] = (
                    int(n), str(row.get("filter") or "").strip())
        if not by_path:
            return None
        best_i, best_n, best_filt = None, -1, ""
        for i, f in enumerate(fits_files):
            hit = by_path.get(os.path.normcase(os.path.abspath(str(f))))
            if hit is not None and hit[0] > best_n:
                best_i, best_n, best_filt = i, hit[0], hit[1]
        if best_i is None:
            return None
        # The filter is named because star count is not filter-independent --
        # a wider passband simply reaches more stars, so the richest frame of a
        # multi-filter night tends to come from the same filter every time.
        # That is fine for measuring the optics, which want the best-sampled
        # field available, but it does mean two nights' optics numbers are only
        # strictly comparable when this says the same filter both times.
        note = " — richest of %d tonight, %d stars" % (len(by_path), best_n)
        if best_filt:
            note += " (%s)" % best_filt
        return fits_files[best_i], best_i + 1, note

    pick_note = ""
    if frame_num is None:
        pick = _richest_frame_tonight() if not dso_arg else None
        if pick is not None:
            fits_path, frame_idx, pick_note = pick
        else:
            fits_path = fits_files[-1]
            frame_idx = total_frames
    else:
        if frame_num < 1 or frame_num > total_frames:
            social_server.post_social_message(
                f"Frame {frame_num} out of range — {dso_dir.name} has {total_frames} frames"
            )
            return
        fits_path = fits_files[frame_num - 1]
        frame_idx = frame_num

    social_server.post_social_message(
        f"Optics for {dso_dir.name} frame {frame_idx}/{total_frames}{pick_note}"
    )

    jobs.raise_if_cancelled(_job_id)
    metrics = fitsfwhm.compute_optical_metrics(fits_path, arcsec_per_pixel=arcsec_per_pixel)
    if metrics:
        metrics_table_path = Path(os.path.join(scratch_dir, "optical_metrics_table.jpg"))
        fitsfwhm.save_optical_metrics_table(metrics, metrics_table_path)
        social_server.post_social_message("Optical quality metrics", str(metrics_table_path))

    jobs.raise_if_cancelled(_job_id)
    fwhm_heatmap_path = Path(os.path.join(scratch_dir, "fwhm_heatmap.jpg"))
    ecc_heatmap_path  = Path(os.path.join(scratch_dir, "ecc_heatmap.jpg"))
    fwhm_out, ecc_out = fitsfwhm.save_fwhm_heatmaps(
        fits_path, fwhm_heatmap_path, ecc_heatmap_path,
        arcsec_per_pixel=arcsec_per_pixel,
    )
    social_server.post_social_message("FWHM heatmap", str(fwhm_out))
    social_server.post_social_message("Eccentricity heatmap", str(ecc_out))

    jobs.raise_if_cancelled(_job_id)
    dist_plot_path = Path(os.path.join(scratch_dir, "fwhm_vs_distance.jpg"))
    dist_out = fitsfwhm.save_fwhm_vs_distance(
        fits_path, dist_plot_path, arcsec_per_pixel=arcsec_per_pixel,
    )
    social_server.post_social_message("FWHM vs distance from centre", str(dist_out))

    jobs.raise_if_cancelled(_job_id)
    angle_map_path = Path(os.path.join(scratch_dir, "ecc_angle_map.jpg"))
    angle_out = fitsfwhm.save_eccentricity_angle_map(
        fits_path, angle_map_path, arcsec_per_pixel=arcsec_per_pixel,
    )
    social_server.post_social_message("Elongation angle map", str(angle_out))

    jobs.raise_if_cancelled(_job_id)
    sky_heatmap_path = Path(os.path.join(scratch_dir, "sky_heatmap.jpg"))
    sky_heatmap_out, sky_data = sb.save_sky_heatmap(
        fits_path, sky_heatmap_path, arcsec_per_pixel=arcsec_per_pixel,
    )
    if sky_data:
        social_server.post_social_message(sb.sky_summary_text(sky_data), str(sky_heatmap_out))


def active_cmd(words: list[str], account: str) -> None:
    """Show, per DSO, a date×filter grid of how many LIGHT subs were taken."""
    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])

    if not image_dir.exists():
        social_server.post_social_message("Image directory not found")
        return

    try:
        dso_dirs = sorted(d for d in image_dir.iterdir() if d.is_dir())
    except Exception as exc:
        social_server.post_social_message(f"active: scan failed — {exc}")
        return

    # results[dso][observing_night][filter] = sub count
    results: dict[str, dict[str, dict[str, int]]] = {}
    for dso_dir in dso_dirs:
        grid: dict[str, dict[str, int]] = {}
        for f in dso_dir.rglob("*.fits"):
            if f.parent.name.upper() != "LIGHT":
                continue
            night, filter_name = _frame_night_filter(f)
            row = grid.setdefault(night, {})
            row[filter_name] = row.get(filter_name, 0) + 1
        if grid:
            results[dso_dir.name] = grid

    if not results:
        social_server.post_social_message("No LIGHT frames found in image directory")
        return

    social_server.post_html_message(_active_tiles_html(results))


# Canonical filter order for the active/live displays; anything else falls in
# afterwards alphabetically. Mirrors FILTER_ORDER in static/chat.html.
_FILTER_ORDER = ["L", "R", "G", "B", "Ha", "OIII", "SII"]

# NINA layout: <DSO>/<scope>/<night>/LIGHT/<date>_<time>_<FILTER>_<...>.fits
# (e.g. 2026-05-17_22-44-45_L_158_300.00s_0073.fits). The night folder already
# follows the noon-rollover convention, so it doubles as the observing night.
_DATE_RE  = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FNAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_([^_]+)_")


def _frame_night_filter(f: Path) -> tuple[str, str]:
    """Return (observing_night, filter) for a LIGHT frame.

    Fast path parses both from the NINA path/filename. Frames with a
    non-standard name (e.g. transit captures) fall back to reading the FITS
    header, then to file mtime, so they still land in a sensible date column.
    """
    night_dir = f.parent.parent.name           # folder above LIGHT
    m = _FNAME_RE.match(f.name)
    if m and _DATE_RE.match(night_dir):
        return night_dir, m.group(1)

    filt = "Unknown"
    try:
        from astropy.io import fits
        hdr = fits.getheader(f)
        filt = str(hdr.get("FILTER", "Unknown")).strip() or "Unknown"
        date_obs = hdr.get("DATE-OBS")
        if date_obs:
            dt = datetime.fromisoformat(str(date_obs).rstrip("Z"))
            return (dt - timedelta(hours=12)).date().isoformat(), filt
    except Exception:
        pass

    night = night_dir if _DATE_RE.match(night_dir) else None
    if night is None:
        try:
            night = (datetime.fromtimestamp(f.stat().st_mtime)
                     - timedelta(hours=12)).date().isoformat()
        except OSError:
            night = "unknown"
    return night, filt


def _filter_sort_key(name: str):
    try:
        return (0, _FILTER_ORDER.index(name))
    except ValueError:
        return (1, name.lower())


def _active_tiles_html(results: dict[str, dict[str, dict[str, int]]]) -> str:
    """Render one tile per DSO: a date×filter grid of sub counts.

    Each tile is a self-contained card — columns are filters, rows are
    observing nights (newest first), the cell is the number of subs, with a
    per-night Σ column and a per-filter totals footer. Tiles wrap to fill the
    available width.
    """
    from html import escape

    BORDER, ROW, DIM, TEXT, ACCENT, BRIGHT = (
        "#30363d", "#21262d", "#8b949e", "#c9d1d9", "#3fb950", "#e6edf3")
    TILE_BG, TILE_BORDER, DOT = "#0d1117", "#30363d", "#475061"

    th = (f'padding:3px 7px;border-bottom:1px solid {BORDER};color:{DIM};'
          f'font-size:10.5px;font-weight:600;white-space:nowrap;')
    td = f'padding:3px 7px;border-bottom:1px solid {ROW};color:{TEXT};font-variant-numeric:tabular-nums;'

    out = [
        f'<div style="font-size:13px;font-weight:600;color:{ACCENT};margin-bottom:10px;">'
        f'Active targets — {len(results)} object{"s" if len(results) != 1 else ""}</div>',
        '<div style="display:flex;flex-wrap:wrap;gap:12px;align-items:flex-start;">',
    ]

    for dso, grid in sorted(results.items()):
        filters = sorted({f for row in grid.values() for f in row}, key=_filter_sort_key)
        dso_total = sum(sum(row.values()) for row in grid.values())

        t = [
            f'<div style="background:{TILE_BG};border:1px solid {TILE_BORDER};'
            f'border-radius:8px;padding:10px 12px;min-width:240px;">',
            f'<div style="display:flex;justify-content:space-between;align-items:baseline;'
            f'gap:14px;margin-bottom:7px;">'
            f'<span style="font-size:12.5px;font-weight:600;color:{BRIGHT};white-space:nowrap;">{escape(dso)}</span>'
            f'<span style="font-size:11px;color:{DIM};">{dso_total} subs</span></div>',
            '<table style="border-collapse:collapse;width:100%;font-size:11px;">',
            f'<thead><tr><th style="{th}text-align:left;">Date</th>',
        ]
        for f in filters:
            t.append(f'<th style="{th}text-align:right;">{escape(f)}</th>')
        t.append(f'<th style="{th}text-align:right;">Σ</th></tr></thead><tbody>')

        for night in sorted(grid.keys(), reverse=True):
            row = grid[night]
            night_total = sum(row.values())
            t.append(f'<tr><td style="{td}white-space:nowrap;color:{DIM};">{escape(night)}</td>')
            for f in filters:
                n = row.get(f)
                cell = str(n) if n else f'<span style="color:{DOT};">·</span>'
                t.append(f'<td style="{td}text-align:right;">{cell}</td>')
            t.append(f'<td style="{td}text-align:right;color:{BRIGHT};font-weight:600;">{night_total}</td></tr>')

        grand = {f: sum(row.get(f, 0) for row in grid.values()) for f in filters}
        foot = f'padding:4px 7px;border-top:2px solid {BORDER};font-weight:600;'
        t.append(f'<tr><td style="{foot}color:{DIM};">All</td>')
        for f in filters:
            t.append(f'<td style="{foot}text-align:right;color:{DIM};">{grand[f]}</td>')
        t.append(f'<td style="{foot}text-align:right;color:{ACCENT};font-weight:700;">{dso_total}</td></tr>')

        t.append('</tbody></table></div>')
        out.append("".join(t))

    out.append('</div>')
    return "".join(out)


def drift_cmd(words: list[str], account: str) -> None:
    """Post ZScale-stretched difference images: first-k-frames stack vs golden (L filter only).

    Usage:
        drift           — L frames of the last-imaged DSO
        drift <dso>     — L frames of the named DSO
        drift *         — same as bare drift (last DSO)
    """
    jobs.spawn(_drift_run, args=(words,))


def _drift_run(words: list[str]) -> None:
    import numpy as np
    import matplotlib.pyplot as plt
    from astropy.visualization import ZScaleInterval
    from stacking import stacker

    _job_id = jobs.get_current_job()
    _cancel = jobs.cancel_cb_for(_job_id)

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])
    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    scratch_dir = Path(os.path.join(_project_root, cfg["scratch"]["directory"]))

    dso_arg = " ".join(words[2:]).strip() if len(words) > 2 else None
    if dso_arg == "*":
        dso_arg = None

    def _is_light(f: Path) -> bool:
        return f.parent.name.upper() == "LIGHT"

    def _find_dso_dir(fits_path: Path) -> Optional[Path]:
        d = fits_path.parent
        while d.parent != image_dir and d.parent != d:
            d = d.parent
        return d if d.parent == image_dir else None

    def _find_dso_dir_by_name(name: str) -> Optional[Path]:
        target = name.lower().replace(" ", "").replace("_", "")
        candidates = [
            d for d in image_dir.iterdir()
            if d.is_dir() and target in d.name.lower().replace(" ", "").replace("_", "")
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        def _latest(d: Path) -> float:
            try:
                return max(f.stat().st_mtime for f in d.rglob("*.fits") if _is_light(f))
            except ValueError:
                return 0.0
        return max(candidates, key=_latest)

    dso_dir: Optional[Path] = None

    if dso_arg:
        dso_dir = _find_dso_dir_by_name(dso_arg)
        if dso_dir is None:
            social_server.post_social_message(f"No image directory found for '{dso_arg}'")
            return
    else:
        all_fits = sorted(
            (f for f in image_dir.rglob("*.fits") if _is_light(f)),
            key=lambda f: f.stat().st_mtime,
        )
        if not all_fits:
            social_server.post_social_message("No LIGHT frames found")
            return
        dso_dir = _find_dso_dir(all_fits[-1])

    fits_files = sorted(
        (f for f in dso_dir.rglob("*.fits") if _is_light(f)),
        key=lambda f: f.stat().st_mtime,
    ) if dso_dir else []

    if not fits_files:
        social_server.post_social_message("No LIGHT frames found")
        return

    by_filter = stacker.group_by_filter(fits_files)
    l_files = next(
        (v for k, v in by_filter.items() if k.upper() in ("L", "LUMINANCE", "LUMA")),
        [],
    )
    if not l_files:
        social_server.post_social_message(f"{dso_dir.name}: no L filter frames found")
        return

    social_server.post_social_message(
        f"Drift for {dso_dir.name}: {len(l_files)} L frames — preparing…"
    )

    def _progress(msg: str) -> None:
        social_server.post_social_message(f"Drift [L]: {msg}")

    frames, accepted, fwhm_values = stacker._prepare_for_convergence(
        l_files, progress_cb=_progress, cancel_cb=_cancel,
    )
    n = len(frames)
    arr = np.stack(frames, axis=0)
    weights = stacker._fwhm_weights(fwhm_values, accepted)

    # Re-sort into acquisition (mtime) order so arr[:k] = first k frames acquired.
    sort_order = sorted(range(n), key=lambda i: accepted[i].stat().st_mtime)
    arr = arr[sort_order]
    weights = weights[sort_order]

    golden = stacker._combine_tile(arr, stacker.StackMethod.SIGMA_CLIP_FWHM, weights, sigma=3.0)
    nan_px = np.isnan(golden)
    if nan_px.any():
        golden[nan_px] = float(np.nanmedian(golden))

    from concurrent.futures import ThreadPoolExecutor

    counts = stacker._fib_counts(n)

    def _compute_diff_k(k: int) -> tuple[int, np.ndarray]:
        if k == n:
            return k, np.zeros_like(golden)
        sub_w = weights[:k].copy()
        sub_w /= sub_w.sum()
        nan_mask = np.isnan(arr[:k])
        safe = np.where(nan_mask, 0.0, arr[:k])
        contrib = (~nan_mask).astype(np.float32) * sub_w[:, None, None]
        numer = np.sum(safe * sub_w[:, None, None], axis=0)
        denom = contrib.sum(axis=0)
        subset_mean = np.where(denom > 0, numer / np.where(denom > 0, denom, 1.0), golden)
        return k, np.abs(subset_mean - golden)

    jobs.raise_if_cancelled(_job_id)
    with ThreadPoolExecutor() as pool:
        diffs = dict(pool.map(_compute_diff_k, counts))

    first_diff = diffs[counts[0]]
    try:
        _, vmax = ZScaleInterval().get_limits(first_diff)
    except Exception:
        vmax = float(np.nanpercentile(first_diff, 99))
    vmin = 0.0

    def _render_k(k: int) -> tuple[int, Path]:
        diff = diffs[k]
        fig, ax = plt.subplots(figsize=(8, 8))
        ax.imshow(diff, origin="lower", cmap="gray", vmin=vmin, vmax=vmax,
                  interpolation="nearest")
        ax.axis("off")
        ax.set_title(f"{dso_dir.name}  L  {k}/{n} frames vs golden", fontsize=10)
        fig.tight_layout(pad=0.5)
        out_path = scratch_dir / f"drift_L_{k:04d}of{n:04d}.jpg"
        fig.savefig(out_path, format="jpeg", dpi=120, bbox_inches="tight")
        plt.close(fig)
        return k, out_path

    jobs.raise_if_cancelled(_job_id)
    with ThreadPoolExecutor() as pool:
        results = dict(pool.map(_render_k, counts))

    for k in counts:
        social_server.post_social_message(f"L  {k}/{n} frames vs golden", str(results[k]))


def stack_cmd(words: list[str], account: str) -> None:
    """Stack all LIGHT frames of a DSO (per filter) and post each as a JPEG.

    Usage:
        stack                 — all filters of the last-imaged DSO
        stack <dso>           — all filters of the named DSO
        stack <dso> <filter>  — only the named filter (e.g. stack m31 ha)

    Process-isolated (jobs.spawn_process) so the heavy stacking runs on its own
    core, in true parallel with a concurrent command.
    """
    jobs.spawn_process(_stack_run, args=(words,))


def _stack_run(words: list[str]) -> None:
    from stacking import stacker
    from fits_processing import fitsfwhm
    from astropy.io import fits as _fits

    _job_id = jobs.get_current_job()
    _cancel = jobs.cancel_cb_for(_job_id)

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])
    arcsec_per_pixel = cfg["nina"]["arc_sec_per_pixel"]
    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    scratch_dir = Path(os.path.join(_project_root, cfg["scratch"]["directory"]))

    cal = cfg.get("calibration", {})
    _bias_paths = stacker._collect_fits(Path(cal["bias_dir"])) if cal.get("bias_dir") else []
    _dark_paths = stacker._collect_fits(Path(cal["dark_dir"])) if cal.get("dark_dir") else []
    _flat_dir = Path(cal["flat_dir"]) if cal.get("flat_dir") else None
    _flat_dirs = {k: Path(v) for k, v in cal.get("flat_dirs", {}).items()} or None
    # flat_root (the key shipped in the config template): a single root whose
    # per-filter subdirs (Ha/, OIII/, …) hold the flats. Explicit
    # flat_dir/flat_dirs keys win if both are configured.
    if cal.get("flat_root") and not (_flat_dir or _flat_dirs):
        _flat_dir, _flat_dirs = stacker.flat_dirs_from_root(Path(cal["flat_root"]))
    # N.I.N.A writes one FLAT dir per session with every filter mixed in, which
    # the root/<FILTER>/ convention above cannot see. Group by FITS header too.
    _flats_by_header = stacker.flats_by_filter(
        Path(cal["flat_root"]) if cal.get("flat_root") else None)

    # words[0] is the bot mention, words[1] is "stack"; remainder is dso (+ optional filter)
    extra = words[2:] if len(words) > 2 else []

    # Filter aliases: last token is treated as a filter if it matches a known short name.
    _FILTER_ALIASES = {
        "L": {"L", "LUMINANCE", "LUMA"},
        "R": {"R", "RED"},
        "G": {"G", "GREEN"},
        "B": {"B", "BLUE"},
        "HA": {"HA", "H-ALPHA", "HALPHA"},
        "OIII": {"OIII", "O3"},
        "SII": {"SII", "S2"},
    }

    def _canonical_filter(token: str) -> Optional[str]:
        t = token.upper().replace("-", "").replace("_", "")
        for canon, aliases in _FILTER_ALIASES.items():
            if t in {a.replace("-", "").replace("_", "") for a in aliases}:
                return canon
        return None

    filter_arg: Optional[str] = None
    if extra and _canonical_filter(extra[-1]) is not None:
        filter_arg = _canonical_filter(extra[-1])
        dso_arg = " ".join(extra[:-1]).strip() or None
    else:
        dso_arg = " ".join(extra).strip() or None

    if dso_arg == "*":
        dso_arg = None

    def _is_light(f: Path) -> bool:
        return f.parent.name.upper() == "LIGHT"

    def _find_dso_dir(fits_path: Path) -> Optional[Path]:
        d = fits_path.parent
        while d.parent != image_dir and d.parent != d:
            d = d.parent
        return d if d.parent == image_dir else None

    def _find_dso_dir_by_name(name: str) -> Optional[Path]:
        target = name.lower().replace(" ", "").replace("_", "")
        candidates = [
            d for d in image_dir.iterdir()
            if d.is_dir() and target in d.name.lower().replace(" ", "").replace("_", "")
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        def _latest(d: Path) -> float:
            try:
                return max(f.stat().st_mtime for f in d.rglob("*.fits") if _is_light(f))
            except ValueError:
                return 0.0
        return max(candidates, key=_latest)

    dso_dir: Optional[Path] = None
    if dso_arg:
        dso_dir = _find_dso_dir_by_name(dso_arg)
        if dso_dir is None:
            social_server.post_social_message(f"No image directory found for '{dso_arg}'")
            return
    else:
        all_fits = sorted(
            (f for f in image_dir.rglob("*.fits") if _is_light(f)),
            key=lambda f: f.stat().st_mtime,
        )
        if not all_fits:
            social_server.post_social_message("No LIGHT frames found")
            return
        dso_dir = _find_dso_dir(all_fits[-1])

    fits_files = sorted(f for f in dso_dir.rglob("*.fits") if _is_light(f)) if dso_dir else []
    if not fits_files:
        social_server.post_social_message("No LIGHT frames found")
        return

    groups = stacker.group_by_filter(fits_files)

    if filter_arg is not None:
        matching = {
            name: paths for name, paths in groups.items()
            if _canonical_filter(name) == filter_arg
        }
        if not matching:
            social_server.post_social_message(
                f"{dso_dir.name}: no {filter_arg} frames found"
            )
            return
        groups = matching

    social_server.post_social_message(
        f"Stacking {dso_dir.name}: "
        + ", ".join(f"{name}={len(paths)}" for name, paths in sorted(groups.items()))
    )

    for filter_name, paths in sorted(groups.items()):
        jobs.raise_if_cancelled(_job_id)
        def _progress(msg: str, _fn: str = filter_name, _dso: str = dso_dir.name) -> None:
            social_server.post_social_message(f"{_dso} {_fn}: {msg}")

        try:
            flat_paths = stacker._resolve_flat_paths(
                filter_name, _flat_dir, _flat_dirs, _flats_by_header)
            # Reuse the FWHM/star measurements stats/bad/snr already wrote to
            # frame_stats.json instead of redoing detection on every frame — that
            # was several minutes of duplicated work per stack.
            precomputed = _load_precomputed_fwhm_stars(dso_dir, paths, arcsec_per_pixel)
            if flat_paths:
                _progress(f"using {len(flat_paths)} flats")
            result, info = stacker.stack(
                paths,
                method=stacker.StackMethod.SIGMA_CLIP_FWHM,
                bias_paths=_bias_paths,
                dark_paths=_dark_paths,
                flat_paths=flat_paths,
                progress_cb=_progress,
                cancel_cb=_cancel,
                precomputed_fwhm_stars=precomputed,
            )
        except jobs.Cancelled:
            raise
        except Exception as exc:
            social_server.post_social_message(
                f"{dso_dir.name} {filter_name}: stack failed — {exc}"
            )
            continue

        safe_filter = filter_name.replace(" ", "_")
        # Results live with the data, not in scratch — see stacker.results_dir.
        out_dir = stacker.results_dir(dso_dir.name)
        fits_path = out_dir / f"stack_{dso_dir.name}_{safe_filter}.fits"
        _fits.PrimaryHDU(result.astype("float32")).writeto(fits_path, overwrite=True)

        try:
            _, fwhm_arcsec, star_count, ecc = fitsfwhm.calculate_fwhm(
                fits_path, arcsec_per_pixel=arcsec_per_pixel,
            )
        except Exception as exc:
            _logger.warning("stack: FWHM measurement failed for %s: %s", fits_path.name, exc)
            fwhm_arcsec, star_count, ecc = 0.0, 0, 0.0

        if star_count > 0:
            metrics = f"FWHM {fwhm_arcsec:.2f}″   ecc {ecc:.2f}   stars {star_count}"
        else:
            metrics = "no stars detected"

        out_path = out_dir / f"stack_{dso_dir.name}_{safe_filter}.jpg"
        jpg = stacker._save_jpg(
            result, out_path,
            title=(
                f"{dso_dir.name}  {filter_name}  {info['n_frames']} frames "
                f"({info['method']})\n{metrics}"
            ),
        )
        # Plain full-resolution copy with no title/axes, for actually using.
        plain_path = out_dir / f"stack_{dso_dir.name}_{safe_filter}_plain.jpg"
        try:
            stacker.save_plain_jpg(result, plain_path)
            saved = (f"\nSaved:\n  {fits_path}\n  {plain_path}"
                     f"  ({result.shape[1]}x{result.shape[0]}, no text)")
        except Exception as exc:
            _logger.warning("stack: plain JPEG failed for %s: %s", plain_path.name, exc)
            saved = f"\nSaved:\n  {fits_path}"
        social_server.post_social_message(
            f"{dso_dir.name} {filter_name}: {info['n_frames']} frames stacked — {metrics}"
            + saved,
            str(jpg),
        )


# Frame quality is judged relative to the per-filter median rather than against
# absolute thresholds, so the cuts adapt to the night's seeing and each filter's
# intrinsic star yield. A frame fails if it has no stars, fewer than half the
# median star count, more than 1.5x the median FWHM, or more than 1.5x the median
# eccentricity (all medians taken within the frame's own filter).
_BAD_STAR_FRACTION = 0.5   # reject frames below this fraction of the median star count
_BAD_FWHM_FACTOR = 1.5     # reject frames above this multiple of the median FWHM
_BAD_ECC_FACTOR = 1.5      # reject frames above this multiple of the median eccentricity


def bad_cmd(words: list[str], account: str) -> None:
    """Rename LIGHT frames that fail quality thresholds to .bad.

    Quality is judged per-filter, relative to that filter's median. A frame
    fails if it has no stars, fewer than 50% of the median star count, more
    than 1.5x the median FWHM, or more than 1.5x the median eccentricity.
    Renames `<frame>.fits` to `<frame>.fits.bad` so they're skipped by
    the stacker (which only globs *.fits). Reverse with `dab`.

    Reuses the frame_stats.json cache populated by the `stats` command;
    any uncached frames are measured on the spot and written back to the
    cache.

    Usage:
        bad                 — dry-run on last-imaged DSO
        bad <dso>           — dry-run on named DSO
        bad <dso> go        — actually rename (default is dry-run)
        bad go              — dry-run on last DSO (use `bad * go` to rename)
    """
    jobs.spawn(_bad_run, args=(words,))


def _bad_run(words: list[str]) -> None:
    import json as _json
    import warnings as _warnings
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from fits_processing import fitsfwhm

    _job_id = jobs.get_current_job()

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])
    arcsec_per_pixel = cfg["nina"]["arc_sec_per_pixel"]

    # Parse args: optional <dso> and optional trailing "go"
    extra = list(words[2:]) if len(words) > 2 else []
    do_rename = False
    if extra and extra[-1].lower() == "go":
        do_rename = True
        extra = extra[:-1]
    dso_arg = " ".join(extra).strip() or None
    if dso_arg == "*":
        dso_arg = None

    def _is_light(f: Path) -> bool:
        return f.parent.name.upper() == "LIGHT"

    def _find_dso_dir(fits_path: Path) -> Optional[Path]:
        d = fits_path.parent
        while d.parent != image_dir and d.parent != d:
            d = d.parent
        return d if d.parent == image_dir else None

    def _find_dso_dir_by_name(name: str) -> Optional[Path]:
        target = name.lower().replace(" ", "").replace("_", "")
        candidates = [
            d for d in image_dir.iterdir()
            if d.is_dir() and target in d.name.lower().replace(" ", "").replace("_", "")
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        def _latest(d: Path) -> float:
            try:
                return max(f.stat().st_mtime for f in d.rglob("*.fits") if _is_light(f))
            except ValueError:
                return 0.0
        return max(candidates, key=_latest)

    if dso_arg:
        dso_dir = _find_dso_dir_by_name(dso_arg)
        if dso_dir is None:
            social_server.post_social_message(f"No image directory found for '{dso_arg}'")
            return
    else:
        all_fits = sorted(
            (f for f in image_dir.rglob("*.fits") if _is_light(f)),
            key=lambda f: f.stat().st_mtime,
        )
        if not all_fits:
            social_server.post_social_message("No LIGHT frames found")
            return
        dso_dir = _find_dso_dir(all_fits[-1])

    fits_files = sorted(f for f in dso_dir.rglob("*.fits") if _is_light(f)) if dso_dir else []
    if not fits_files:
        social_server.post_social_message(f"{dso_dir.name}: no LIGHT frames found")
        return

    # Load existing stats cache (path → entry)
    cache_path = dso_dir / "frame_stats.json"
    cached_by_path: dict[str, dict] = {}
    if cache_path.exists():
        try:
            with open(cache_path) as f:
                existing = _json.load(f)
            if isinstance(existing, list):
                for entry in existing:
                    if "path" in entry:
                        cached_by_path[str(Path(entry["path"]))] = entry
        except Exception:
            pass

    def _analyse(fits_path: Path) -> dict:
        from astropy.io import fits as _fits
        filter_name = "Unknown"
        try:
            with _fits.open(fits_path) as hdul:
                filter_name = str(hdul[0].header.get("FILTER", "Unknown")).strip()
        except Exception:
            pass
        try:
            with _warnings.catch_warnings():
                _warnings.simplefilter("ignore")
                _, fwhm_arcsec, star_count, ecc = fitsfwhm.calculate_fwhm(
                    fits_path, arcsec_per_pixel=arcsec_per_pixel
                )
            return {
                "path": str(fits_path),
                "filter": filter_name,
                "fwhm_arcsec": round(float(fwhm_arcsec), 3) if star_count else None,
                "eccentricity": round(float(ecc), 3) if star_count else None,
                "star_count": int(star_count),
            }
        except Exception as exc:
            _logger.warning("bad: could not analyse %s: %s", fits_path.name, exc)
            return {"path": str(fits_path), "filter": filter_name,
                    "fwhm_arcsec": None, "eccentricity": None, "star_count": 0}

    need_analysis = [f for f in fits_files if str(f) not in cached_by_path]
    cached_count = len(fits_files) - len(need_analysis)
    social_server.post_social_message(
        f"bad {dso_dir.name}: {len(fits_files)} frames "
        f"({cached_count} cached, {len(need_analysis)} to analyse)"
    )

    if need_analysis:
        new_entries: list[dict] = [None] * len(need_analysis)
        max_workers = min(8, len(need_analysis))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            jobs.register_resource(_job_id, pool)
            try:
                future_map = {pool.submit(_analyse, f): i for i, f in enumerate(need_analysis)}
                for fut in as_completed(future_map):
                    jobs.raise_if_cancelled(_job_id)
                    new_entries[future_map[fut]] = fut.result()
            finally:
                jobs.unregister_resource(_job_id, pool)
        for entry in new_entries:
            cached_by_path[str(Path(entry["path"]))] = entry
        tmp = cache_path.with_suffix(".tmp")
        try:
            with open(tmp, "w") as f:
                _json.dump(list(cached_by_path.values()), f, default=str, indent=2)
            tmp.replace(cache_path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    from stacking import stacker as _stacker

    def _filter_for(f: Path) -> str:
        entry = cached_by_path.get(str(f), {})
        name = entry.get("filter")
        if name:
            return str(name).strip()
        return _stacker.read_filter(f)

    # Pull each frame's cached measurements. Legacy `stats` cache entries don't
    # carry `star_count`; in those rows, `eccentricity is None` is the project's
    # marker for "no stars detected" (see _image_stats_run).
    def _measures(f: Path) -> tuple[Optional[int], Optional[float], Optional[float]]:
        entry = cached_by_path.get(str(f), {})
        fwhm = entry.get("fwhm_arcsec")
        ecc = entry.get("eccentricity")
        if "star_count" in entry:
            star_count = entry["star_count"]
        else:
            star_count = 0 if ecc is None else None
        return star_count, fwhm, ecc

    filt_by_frame: dict[Path, str] = {f: (_filter_for(f) or "Unknown") for f in fits_files}

    # Quality is judged relative to the per-filter median, so blue frames are
    # compared against blue and red against red (star counts and FWHM differ a
    # lot between filters). Medians are taken over frames that actually carry a
    # measurement (star_count > 0; FWHM/ecc not None).
    from statistics import median as _median

    star_samples: dict[str, list[int]] = {}
    fwhm_samples: dict[str, list[float]] = {}
    ecc_samples: dict[str, list[float]] = {}
    for f in fits_files:
        fn = filt_by_frame[f]
        sc, fwhm, ecc = _measures(f)
        if sc:                       # > 0
            star_samples.setdefault(fn, []).append(sc)
        if fwhm is not None:
            fwhm_samples.setdefault(fn, []).append(fwhm)
        if ecc is not None:
            ecc_samples.setdefault(fn, []).append(ecc)

    med_stars = {fn: _median(v) for fn, v in star_samples.items() if v}
    med_fwhm = {fn: _median(v) for fn, v in fwhm_samples.items() if v}
    med_ecc = {fn: _median(v) for fn, v in ecc_samples.items() if v}

    # Decide which frames are bad against their filter's median thresholds.
    bad: list[tuple[Path, str]] = []  # (path, reason)
    for f in fits_files:
        fn = filt_by_frame[f]
        star_count, fwhm, ecc = _measures(f)
        m_stars = med_stars.get(fn)
        m_fwhm = med_fwhm.get(fn)
        m_ecc = med_ecc.get(fn)

        if star_count == 0:
            bad.append((f, "no stars detected"))
        elif (star_count is not None and m_stars is not None
              and star_count < _BAD_STAR_FRACTION * m_stars):
            bad.append((f, f"{star_count} stars < {_BAD_STAR_FRACTION:.0%} of "
                           f"{fn} median {m_stars:.0f}"))
        elif (fwhm is not None and m_fwhm is not None
              and fwhm > _BAD_FWHM_FACTOR * m_fwhm):
            bad.append((f, f"FWHM {fwhm:.2f}\" > {_BAD_FWHM_FACTOR}x "
                           f"{fn} median {m_fwhm:.2f}\""))
        elif (ecc is not None and m_ecc is not None
              and ecc > _BAD_ECC_FACTOR * m_ecc):
            bad.append((f, f"ecc {ecc:.2f} > {_BAD_ECC_FACTOR}x "
                           f"{fn} median {m_ecc:.2f}"))

    # Per-filter totals before/after the would-be rename
    total_by_filter: dict[str, int] = {}
    bad_by_filter: dict[str, int] = {}
    bad_set = {p for p, _ in bad}
    for f in fits_files:
        fn = filt_by_frame[f]
        total_by_filter[fn] = total_by_filter.get(fn, 0) + 1
        if f in bad_set:
            bad_by_filter[fn] = bad_by_filter.get(fn, 0) + 1

    def _remaining_summary() -> str:
        parts = []
        for fn in sorted(total_by_filter):
            remaining = total_by_filter[fn] - bad_by_filter.get(fn, 0)
            parts.append(f"{fn}: {remaining}/{total_by_filter[fn]}")
        return "Remaining frames per filter — " + "  ".join(parts)

    if not bad:
        social_server.post_social_message(
            f"{dso_dir.name}: all {len(fits_files)} frames pass per-filter "
            f"thresholds (stars≥{_BAD_STAR_FRACTION:.0%} median, "
            f"FWHM≤{_BAD_FWHM_FACTOR}x median, ecc≤{_BAD_ECC_FACTOR}x median)\n"
            f"{_remaining_summary()}"
        )
        return

    verb = "Renamed" if do_rename else "Would rename"
    lines = [f"{verb} {len(bad)}/{len(fits_files)} frame(s) in {dso_dir.name}:"]
    for f, reason in bad[:40]:
        lines.append(f"  {f.name}  — {reason}")
    if len(bad) > 40:
        lines.append(f"  …and {len(bad) - 40} more")
    lines.append(_remaining_summary())
    if not do_rename:
        lines.append(f"Re-run as `bad {dso_arg or '*'} go` to actually rename.")
    social_server.post_social_message("\n".join(lines))

    if not do_rename:
        return

    failed: list[tuple[Path, str]] = []
    renamed_paths: list[str] = []
    for f, _reason in bad:
        target = f.with_suffix(f.suffix + ".bad")
        try:
            f.rename(target)
            renamed_paths.append(str(f))
            # Stamp the time it was marked: `purge bad` deletes rejected frames
            # by how long ago they were marked, not when they were shot.
            try:
                os.utime(target)
            except OSError:
                pass
        except Exception as exc:
            failed.append((f, str(exc)))

    # Drop the renamed entries from the cache so stats / bad / anything else
    # that reads frame_stats.json doesn't carry orphan rows pointing at
    # paths that no longer exist.
    if renamed_paths:
        for p in renamed_paths:
            cached_by_path.pop(p, None)
        tmp = cache_path.with_suffix(".tmp")
        try:
            with open(tmp, "w") as f:
                _json.dump(list(cached_by_path.values()), f, default=str, indent=2)
            tmp.replace(cache_path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    if failed:
        social_server.post_social_message(
            f"Rename failed for {len(failed)} frame(s); first error: "
            f"{failed[0][0].name} — {failed[0][1]}"
        )


def dab_cmd(words: list[str], account: str) -> None:
    """Restore frames previously flagged by `bad` back to active (reverse of `bad`).

    Renames `<frame>.fits.bad` back to `<frame>.fits` so the stacker picks them
    up again. `dab` is `bad` backwards, and so is what it does.

    Usage:
        dab                 — dry-run on last-imaged DSO
        dab <dso>           — dry-run on named DSO
        dab <dso> go        — actually restore (default is dry-run)
        dab go              — dry-run on last DSO (use `dab * go` to restore)
    """
    jobs.spawn(_dab_run, args=(words,))


def _dab_run(words: list[str]) -> None:
    _job_id = jobs.get_current_job()

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])

    # Parse args: optional <dso> and optional trailing "go"
    extra = list(words[2:]) if len(words) > 2 else []
    do_rename = False
    if extra and extra[-1].lower() == "go":
        do_rename = True
        extra = extra[:-1]
    dso_arg = " ".join(extra).strip() or None
    if dso_arg == "*":
        dso_arg = None

    def _is_light_bad(f: Path) -> bool:
        # <frame>.fits.bad living directly under a LIGHT directory
        return f.parent.name.upper() == "LIGHT"

    def _find_dso_dir(path: Path) -> Optional[Path]:
        d = path.parent
        while d.parent != image_dir and d.parent != d:
            d = d.parent
        return d if d.parent == image_dir else None

    def _find_dso_dir_by_name(name: str) -> Optional[Path]:
        target = name.lower().replace(" ", "").replace("_", "")
        candidates = [
            d for d in image_dir.iterdir()
            if d.is_dir() and target in d.name.lower().replace(" ", "").replace("_", "")
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        def _latest(d: Path) -> float:
            try:
                return max(f.stat().st_mtime for f in d.rglob("*.fits.bad") if _is_light_bad(f))
            except ValueError:
                return 0.0
        return max(candidates, key=_latest)

    if dso_arg:
        dso_dir = _find_dso_dir_by_name(dso_arg)
        if dso_dir is None:
            social_server.post_social_message(f"No image directory found for '{dso_arg}'")
            return
    else:
        all_bad = sorted(
            (f for f in image_dir.rglob("*.fits.bad") if _is_light_bad(f)),
            key=lambda f: f.stat().st_mtime,
        )
        if not all_bad:
            social_server.post_social_message("No .bad frames found")
            return
        dso_dir = _find_dso_dir(all_bad[-1])

    bad_files = sorted(
        f for f in dso_dir.rglob("*.fits.bad") if _is_light_bad(f)
    ) if dso_dir else []
    if not bad_files:
        social_server.post_social_message(f"{dso_dir.name}: no .bad frames to restore")
        return

    verb = "Restored" if do_rename else "Would restore"
    lines = [f"{verb} {len(bad_files)} flagged frame(s) in {dso_dir.name}:"]
    for f in bad_files[:40]:
        lines.append(f"  {f.name} → {f.with_suffix('').name}")
    if len(bad_files) > 40:
        lines.append(f"  …and {len(bad_files) - 40} more")
    if not do_rename:
        lines.append(f"Re-run as `dab {dso_arg or '*'} go` to actually restore.")
    social_server.post_social_message("\n".join(lines))

    if not do_rename:
        return

    failed: list[tuple[Path, str]] = []
    restored = 0
    for f in bad_files:
        jobs.raise_if_cancelled(_job_id)
        target = f.with_suffix("")  # strip the trailing .bad → <frame>.fits
        try:
            if target.exists():
                failed.append((f, "active frame already exists"))
                continue
            f.rename(target)
            restored += 1
        except Exception as exc:
            failed.append((f, str(exc)))

    social_server.post_social_message(
        f"{dso_dir.name}: restored {restored}/{len(bad_files)} frame(s)."
    )
    if failed:
        social_server.post_social_message(
            f"Restore skipped/failed for {len(failed)} frame(s); first: "
            f"{failed[0][0].name} — {failed[0][1]}"
        )


_AUDIO_USAGE = ("Usage: `audio` (list unlabeled + library counts) or "
                "`audio <open|close> <good|bad> [name]` (file the latest — or "
                "named — unlabeled capture of that direction)")


def audio_cmd(words: list[str], account: str) -> None:
    """List or label roof-move audio captures (and the matching current signature).

    Moves that classify cleanly are auto-filed to good/ by the roof flow, so this
    command is now mainly for the leftovers — captures that came back "bad" or
    "unknown" and were parked in unlabeled/ for a human call. Labeling moves the
    capture's spectrogram + WAV from roof_audio_kasa/unlabeled/ to the good/bad library
    that classify() judges future moves against, and files the motor-current
    signature from the same move (same direction, within ±10 minutes) under the
    same verdict — one verdict per roof move.

    Command syntax:
        audio                       — list unlabeled captures + library counts
        audio <open|close> <good|bad> [name] — label latest (or named) capture
    """
    args = words[2:]

    if not args:
        entries = kasa_audio.list_unlabeled()
        lines = [f"{len(entries)} unlabeled roof audio capture(s):"]
        lines += [f"  {e['base']}" for e in entries[:20]]
        if len(entries) > 20:
            lines.append(f"  …and {len(entries) - 20} more")
        counts = kasa_audio.counts()
        lines.append("Library:")
        lines += [f"  {status}/{d}: {n}"
                  for status, dirs in counts.items() for d, n in dirs.items()] or ["  (empty)"]
        lines.append("Label with `audio <open|close> <good|bad>`.")
        social_server.post_social_message("\n".join(lines))
        return

    if len(args) < 2 or args[0] not in ("open", "close") or args[1] not in ("good", "bad"):
        social_server.post_social_message(_AUDIO_USAGE)
        return
    direction, verdict = args[0], args[1]
    name = args[2] if len(args) > 2 else None

    res = kasa_audio.label(direction, verdict, name=name)
    if res is None:
        social_server.post_social_message(
            f"No unlabeled {direction} audio capture"
            + (f" matching '{name}'" if name else "") + " found.")
        return
    lines = [f"Filed {res['base']} as {verdict}:"]
    lines += [f"  {os.path.basename(p)}" for p in res["moved"]]

    # File the motor-current signature from the same move under the same verdict.
    try:
        sig_path = rcs.label_latest(direction, verdict, near_timestamp=res["base"])
    except Exception as e:  # noqa: BLE001 — audio labeling succeeded; report and move on
        sig_path = None
        _logger.error("Failed to label current signature: %s", e)
    if sig_path:
        lines.append(f"  {os.path.basename(sig_path)} (current signature)")
    else:
        lines.append("  (no matching current signature within ±10 min)")
    social_server.post_social_message("\n".join(lines))


def get_super_user_commands() -> dict[str, Callable]:
    """Return the command-name → handler mapping for all super-user commands."""
    return {
        "dbr": dbr_cmd,
        "dbd": dbd_cmd,
        "dbc": dbc_cmd,
        "reopen": reopen_cmd,
        "approve": approve_cmd,
        "reject": reject_cmd,
        "drafts": drafts_cmd,
        "suggest": suggest_cmd,
        "overhead": overhead_cmd,
        "panel": panel_cmd,
        "hold": hold_cmd,
        "moon": moon_cmd,
        "maxhours": maxhours_cmd,
        "type": type_cmd,
        "dbb": dbb_cmd,
        "image!!": image_cmd,
        "roof!!": roof_cmd,
        "stop!": unsafe_cmd,
        "safe!": safe_cmd,
        "resolve!": resolve_cmd,
        "announce": announce_cmd,
        "sequence": sequence_cmd,
        "mode": mode_cmd,
        "prioritize": prioritize_cmd,
        "filters": filters_cmd,
        "rotate": rotate_cmd,
        "doflats": doflats_cmd,
        "todo": todo_cmd,
        "active": active_cmd,
        "stats": image_stats_cmd,
        "seen": seen_cmd,
        "snr": snr_cmd,
        "night": night_cmd,
        "lightcurve": lightcurve_cmd,
        "aavso": aavso_cmd,
        "parallax": parallax_cmd,
        "replan": replan_cmd,
        "core2": core2_cmd,
        "rehome": rehome_cmd,
        "transit": transit_cmd,
        "transient": transient_cmd,
        "diff": transient_cmd,
        "hr": hr_cmd,
        "log": log_cmd,
        "ninalog": ninalog_cmd,
        "update": update_cmd,
        "live": live_cmd,
        "optics": optics_cmd,
        "drift": drift_cmd,
        "stack": stack_cmd,
        "process": process_cmd,
        "movie": movie_cmd,
        "publish": publish_cmd,
        "keep": keep_cmd,
        "purge": purge_cmd,
        "bad": bad_cmd,
        "dab": dab_cmd,
        "audio": audio_cmd,
        "skysolve": skysolve_cmd,
    }


def is_super_user(account: str) -> bool:
    """Return True if *account* is in the configured Super Users list."""
    cfg = config.data()

    super_users = cfg["Super Users"]
    if account in super_users:
        return True
    else:
        return False


def do_super_user_command(words: list[str], account: str) -> bool:
    """Dispatch a super-user command. Returns True if a handler ran, False otherwise."""
    if not is_super_user(account):
        print("no auth")
        return False

    su_commands = get_super_user_commands()
    action = su_commands.get(words[1], "no_key")
    print("action is " + str(action) + " word " + str(words[1]) + ".")
    if action != "no_key":
        action(words, account)
        return True
    else:
        return False


def is_safe() -> bool:
    """Return True if the observatory has been marked safe via ``safe!`` command."""
    utils.set_install_dir()
    try:
        with open("safety.txt", "r") as file:
            first_line = file.readline()
    except FileNotFoundError:
        return False
    return first_line.strip() == "USER SAFE"

def get_scheduler_state() -> dict:
    """The night as the conductor sees it, in the shape the scheduler file had.

    {"state": the night machine's state, "dso": the plan's best target,
    "will image tonight": True/False from the latest check}. Phase 3
    (2026-10-18): this read scheduler_state.json until the conductor took the
    decisions over; the keys are kept so the chat and the ticker are unchanged.
    The night's date is yesterday before local noon, so after midnight this
    still describes the plan that started the night. Unknown values when the
    conductor does not answer.
    """
    out = {"state": "unknown", "dso": "unknown", "will image tonight": "unknown"}
    try:
        from datetime import timedelta
        from iris import client as conductor
        st = conductor.state(2.0) or {}
        if st.get("state"):
            out["state"] = st["state"]
        now = datetime.now()
        night = (now - timedelta(days=1)).date() if now.hour < 12 else now.date()
        p = conductor.get_plan(night.isoformat(), timeout=2.0) or {}
        rec = p.get("sunset") or p.get("noon")
        if rec:
            out["dso"] = (rec.get("plan") or {}).get("best") or "unknown"
            out["will image tonight"] = rec.get("outcome") == "good"
    except Exception:
        _logger.exception("could not read the night from the conductor")
    return out


def get_imaging_state() -> ImagingState:
    """Read the current imaging state from ``imaging.txt``. Returns NONE if missing."""
    utils.set_install_dir()
    try:
        with open("imaging.txt", "r") as file:
            line = file.readline().strip()
        parts = line.split()
        if len(parts) == 2 and parts[0] == "IMAGING_STATE":
            try:
                return ImagingState(parts[1])
            except ValueError:
                pass
    except FileNotFoundError:
        pass
    return ImagingState.NONE


def is_imaging() -> bool:
    """Return True if any imaging activity is currently in progress."""
    return get_imaging_state() != ImagingState.NONE

def image_cmd(words: list[str], account: str) -> bool:
    """Start a full imaging run in a background thread (non-blocking).

    Returns True when the run was claimed and launched, False when it was
    refused. A refusal is LOUD: log + feed + push. On 2026-09-13 the first
    auto-mode night was refused because N.I.N.A had been left open after the
    previous night, and the only trace was a Pushover message -- the log and
    the feed said nothing, and the scheduler read the untouched imaging state
    as "run complete".

    Also refused below the free-space floor (utils/disk_space, 2026-10-11):
    a disk that fills mid-night fails N.I.N.A partway through a sequence.
    """
    busy = is_imaging() or is_nina_running()
    disk_why = None
    if not busy:
        try:
            from utils import disk_space
            disk_why = disk_space.check_image_run(config.data())
        except Exception:
            _logger.exception("free-space check failed (not refusing on it)")
    if busy or disk_why:
        # is_nina_running() catches the case where a process restart cleared
        # imaging.txt but NINA is still capturing — starting again would run two
        # imaging sequences against the same mount/camera.
        if not busy:
            why = disk_why
        else:
            why = ("an imaging run is already in progress" if is_imaging()
                   else "N.I.N.A is still open (close it and run image!! again)")
        msg = "Imaging run REFUSED: " + why
        _logger.warning(msg)
        try:
            social_server.post_social_message(msg)
        except Exception:
            _logger.exception("could not post the refusal to the feed")
        # A full disk refuses every night until someone frees space, so it
        # rings until acknowledged (docs/AUTOMATION_PLAN.md B5, 2026-10-29).
        pushover.push_message(msg, priority=2 if disk_why and not busy else 0)
        return False
    else:
        from fits_processing import frame_watcher
        cfg = config.data()
        # Clear any stale emergency-abort flag so it can't kill this fresh run.
        clear_abort()
        # Claim the run synchronously, before returning, so callers that poll
        # get_imaging_state() (e.g. the scheduler's imaging_task) never observe
        # NONE and conclude the run finished before the worker thread has even
        # set ACTIVE.
        set_imaging_state(ImagingState.ACTIVE)
        frame_watcher.start(
            Path(cfg["nina"]["image_dir"]),
            cfg["nina"]["arc_sec_per_pixel"],
        )
        # Outside lights off again at sunset + 15 min, after the plugs' own
        # sunset schedules have turned four of them back on (2026-10-09).
        try:
            from end_points import lights_warden
            lights_warden.start(post_cb=social_server.post_social_message,
                                still_imaging=lambda: get_imaging_state() != ImagingState.NONE)
        except Exception:
            _logger.exception("lights warden did not start")
        def _run():
            try:
                doit_cmd(words, account)
            finally:
                frame_watcher.stop()
                set_imaging_state(ImagingState.NONE)
        jobs.spawn(_run)
        return True



def doit_cmd(words: list[str], account: str) -> None:
    """
    Full observatory imaging run. Always launched via image_cmd, which runs it
    in a background thread (manual trigger or the scheduler in auto mode).
    Manages the entire night: safety checks → roof open → NINA prelude →
    NINA main imaging.

    image_cmd claims the run by setting imaging state to ACTIVE synchronously
    before this thread starts (guarding against concurrent callers), so this
    function does not re-check or re-claim the state.

    operand meanings:
        1 = full run (prelude + image_nina1)
        2 = full run (prelude + image_nina2)
        3 = full run (prelude + home_and_park, no imaging)

    State machine transitions written to imaging.txt during this function:
        ACTIVE → IN_PRELUDE   (just before on_nina.bat launches)
        IN_PRELUDE → DONE_PRELUDE   (written externally by NINA/bat when prelude ends)
        DONE_PRELUDE → IN_MAIN   (just before image_nina bat launches)
        IN_MAIN → NONE   (written by the NINA main sequence via an External Script step calling set_imaging_state.bat NONE)

    Safety checks ("safe!" / "unsafe!") are read from safety.txt and must be
    explicitly set by a super-user before and during the run. Any failed check
    aborts immediately without closing the roof (that is handled by end.py).

    The roof open goes through the unified open_roof(imaging_run=True), which
    additionally enforces mount power off (expected at run start — the mount
    is powered on later by the NINA prelude via start.bat) and the roof lock
    (so a concurrent roof!! command can never overlap this open).
    """

    # The run has already been claimed (state set to ACTIVE) synchronously by
    # image_cmd before this thread started, which also guarantees no concurrent
    # caller slipped through. Nothing to re-check here.
    _logger.info("doit_cmd")

    # Kill any stale NINA or PWI4 processes before starting a fresh run.
    subprocess.run(
        [os.path.join(_SCRIPTS_DIR, "kill_nina_pwi4.bat")],
        shell=True
    )

    # Persist imaging start time so end.py can compute the post-imaging summary.
    try:
        _root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        with open(os.path.join(_root, "imaging_start.txt"), "w") as _f:
            _f.write(datetime.now().isoformat())
    except Exception:
        pass
    # Persist this run's job id so the end-of-night scripts NINA launches
    # (end.py, smessage.py — separate processes) post onto this job's card.
    jobs.persist_imaging_job()
    cfg = config.data()

    # Path used for camera snapshots shown in Pushover notifications.
    inside_view = cfg["camera safety"]["scope_view"]

    # operand selects which NINA script to run for the main imaging session.
    operand = 1
    if len(words) > 2:
        operand = int(words[2])

    pushover.push_message(f"imaging! in mode {operand}")

    # Wait time reused in several places: 1 minute between state transitions.
    wait_time = 1 * 60
    utils.set_install_dir()

    # ------------------------------------------------------------------ #
    # Safety gate 1: check before the initial wait.                        #
    # The user must have previously issued "safe!" via the web chat.       #
    # ------------------------------------------------------------------ #
    pushover.push_message("Starting run in 1 min", inside_view)
    if not is_safe():
        pushover.push_message("not safe 1, stopping")
        return

    # One-minute pause gives the operator a last chance to abort via "unsafe!".
    time.sleep(wait_time)

    # ------------------------------------------------------------------ #
    # Safety gate 2: re-check after the wait in case conditions changed.   #
    # ------------------------------------------------------------------ #
    if not is_safe():
        pushover.push_message("not safe 2, stopping")
        return

    # ------------------------------------------------------------------ #
    # Safety gate 3: every plug this run commands must resolve by NAME.    #
    # A device missing from discovery is not an error any caller sees --   #
    # kasa_do swallows the KeyError and the caller logs success anyway --  #
    # so without this the run proceeds and simply fails to power the       #
    # mount, energise the roof motor, or shut itself down at dawn.         #
    # Deliberately BEFORE open_roof: refusing costs a night, discovering   #
    # it at the end costs a night AND leaves the roof open.                #
    # ------------------------------------------------------------------ #
    kasa_problem = _kasa_preflight_reason()
    if kasa_problem:
        _logger.warning("imaging refused: %s", kasa_problem)
        social_server.post_social_message("Not imaging — " + kasa_problem)
        pushover.push_message("Not imaging: " + kasa_problem)
        return

    # Fully gated open: open_roof re-checks safe!, requires the mount off
    # (expected at run start — power comes on later in the NINA prelude),
    # takes the roof lock, verifies parked+closed via vision, announces via
    # Sonos, then opens and confirms. imaging_run=True waives only its
    # imaging-in-progress gate, since image_cmd already claimed the run.
    # "iris" is the scheduler's account (scheduler_server -> image_cmd); any
    # other account is a person at the web chat, whose run is its own
    # weather verdict at the conductor.
    ok = open_roof(imaging_run=True,
                   source="scheduler" if account == "iris" else "operator")
    print("ok=", str(ok))
    if not ok:
        # Vision safety confirmed the roof did not open successfully.
        pushover.push_message("problem opening roof, stopping", inside_view)
        return

    # ------------------------------------------------------------------ #
    # Safety gate 3: check after roof is open, before starting NINA.      #
    # ------------------------------------------------------------------ #
    pushover.push_message("roof is open, starting imaging in 1 min", inside_view)
    time.sleep(wait_time)

    if not is_safe():
        pushover.push_message("not safe 3, stopping", inside_view)
        return

    if operand in (1, 2, 3):
        print("starting Nina")

        # ------------------------------------------------------------------ #
        # Prelude phase: on_nina.bat connects the mount, runs a meridian       #
        # flip if needed, performs an autofocus run, and slews to the target.  #
        # State is set to IN_PRELUDE so external observers / the bat file      #
        # know what phase we are in. The bat file signals completion by        #
        # calling: set_imaging_state.bat DONE_PRELUDE                          #
        # ------------------------------------------------------------------ #
        if not _ask_mount("MOUNT_MOVE_REQUESTED", "run the prelude (connect, home, slew)",
                          None, {"direction": "nina prelude", "operand": operand},
                          source="scheduler" if account == "iris" else "operator"):
            set_imaging_state(ImagingState.NONE)
            return
        set_imaging_state(ImagingState.IN_PRELUDE)
        on_nina(None, None)

        # Poll until NINA signals that the prelude is done (via bat file).
        # on_nina uses subprocess.run so it blocks until the bat exits, but
        # the bat may exit before NINA finishes its internal sequence. Polling
        # here decouples us from that timing with a generous 10 minute timeout.
        _logger.info("Waiting for prelude to complete (state = DONE_PRELUDE)")
        prelude_timeout = 10 * 60  # 10 minutes max
        prelude_start = time.time()
        while get_imaging_state() != ImagingState.DONE_PRELUDE:
            if is_aborting():
                # Emergency stop fired — the emergency handler owns the safe
                # shutdown from here, so just unwind without touching hardware.
                _logger.info("Prelude wait aborted by emergency stop")
                set_imaging_state(ImagingState.NONE)
                return
            if time.time() - prelude_start > prelude_timeout:
                pushover.push_message("Prelude timed out, stopping", inside_view)
                set_imaging_state(ImagingState.NONE)
                return
            time.sleep(30)

        pushover.push_message("prelude has finished", inside_view)

        # ------------------------------------------------------------------ #
        # Safety gate 4: check after prelude — conditions may have changed     #
        # during the (potentially long) prelude sequence.                      #
        # ------------------------------------------------------------------ #
        if not is_safe():
            pushover.push_message("not safe 4, stopping")
            return

        # Vision safety confirms scope is in the correct physical state before
        # we commit to launching the main imaging session.
        parked, closed, open, mod_date = get_status_with_lights()
        if not parked:
            # Mount did not park during prelude — something is wrong.
            pushover.push_message("scope is not parked, stopping", inside_view)
            return
        if closed:
            # Roof closed unexpectedly during prelude (wind? end sequence ran?).
            pushover.push_message("roof is closed, stopping", inside_view)
            return
        if not open:
            # Roof is neither fully closed nor fully open — ambiguous state.
            pushover.push_message("roof is not open, stopping", inside_view)
            return

        # ------------------------------------------------------------------ #
        # Main imaging phase: launch the NINA main sequence (non-blocking      #
        # Popen). image_cmd will reset state to NONE when doit_cmd returns.    #
        # For finer tracking, image_nina*.bat can call                         #
        # set_imaging_state.bat DONE_MAIN when the NINA sequence finishes.     #
        # ------------------------------------------------------------------ #
        if not _ask_mount("MOUNT_MOVE_REQUESTED", "run the main sequence",
                          _roof_evidence(parked, closed, open),
                          {"direction": "nina main", "operand": operand},
                          source="scheduler" if account == "iris" else "operator"):
            set_imaging_state(ImagingState.NONE)
            return
        set_imaging_state(ImagingState.IN_MAIN)
        if operand == 1:
            image_nina1(None, None)
        elif operand == 2:
            image_nina2(None, None)
        elif operand == 3:
            # No imaging — just home the scope and park via NINA.
            home_and_park(None, None)

        _logger.info("Waiting for imaging state to return to NONE")
        misses, lost = 0, False
        while get_imaging_state() != ImagingState.NONE and not is_aborting():
            time.sleep(60)
            if get_imaging_state() == ImagingState.NONE or is_aborting():
                break
            misses, lost = capture_lost_verdict(is_nina_running(), misses)
            if lost:
                break
        if lost and not is_aborting():
            # N.I.N.A is gone and never wrote NONE: its end sequence will not
            # run, so nothing else closes the roof (2026-12-17).
            on_lost = str((cfg.get("nina") or {}).get("on_capture_lost", "stop"))
            msg = ("N.I.N.A ended without finishing its sequence (see its log). "
                   + ("Running the emergency stop to park and close."
                      if on_lost == "stop" else "Nothing is closing the roof: stop! does."))
            _logger.error(msg)
            social_server.post_social_message(msg)
            # The conductor's CAPTURE_LOST has already rung at priority 2, and
            # the stop rings its own hold: this one is the explanation.
            pushover.push_message(msg, inside_view)
            if on_lost == "stop":
                _emergency_stop_sequence()
            return
        if is_aborting():
            # Emergency stop fired — do NOT fall through into flats (which would
            # power the mount back on and relaunch NINA). The emergency handler
            # owns the safe shutdown from here.
            _logger.info("Main imaging wait aborted by emergency stop — skipping flats")
            return
        _logger.info("Imaging state is NONE — main phase complete")
        if operand == 3:
            # A rehearsal (home and park, no imaging) has nothing to
            # calibrate or measure: no flats, no end-of-night SNR. It is the
            # mechanical dry run of a night -- roof, prelude, park, close --
            # and ends there (2026-09-16, the operator's call).
            _logger.info("operand 3: rehearsal run, skipping flats and SNR")
            social_server.post_social_message(
                "Rehearsal run (image!! 3) complete — no flats, no SNR")
            _kill_nina()
            return

        # Kill NINA before starting flats so there is no leftover process
        # from the main sequence holding a lock or confusing the new instance.
        _logger.info("Terminating NINA before starting flats")
        social_server.post_social_message("Terminating NINA before flats")
        _kill_nina()
        do_flats()

        # Capture is over: stop the frame watcher NOW, before the analysis. The
        # web chat shows its Observatory feed as the "Live" card for as long
        # as the watcher is active, and the Live view hides the feed -- which
        # is exactly where the end-of-night posts below go. Stopped only by
        # _run's finally, it stayed live through the whole analysis, so on
        # 2026-10-04 the operator saw no SNR at all. stop() is idempotent;
        # the finally still covers every early exit.
        try:
            from fits_processing import frame_watcher
            frame_watcher.stop()
        except Exception:  # noqa: BLE001 -- a UI nicety must not cost the analysis
            _logger.exception("could not stop the frame watcher before the end-of-night analysis")

        # Report on what was actually imaged: every DSO that received LIGHT
        # frames since the run started, in the order they were shot
        # (control/tonight_dsos), so a two-slot night gets a curve per target.
        # Falls back to the grid's published pick, then the live queue, if the
        # frame scan finds nothing.
        from control import tonight_dsos, tonight_target
        eon_dsos = tonight_dsos.imaged(cfg["nina"]["image_dir"],
                                       since=tonight_dsos.imaging_start(_root))
        if not eon_dsos:
            one = tonight_target.read()
            if not one:
                instr = instructions.get_dso_object_tonight()
                one = instr.get("dso") if instr else None
            eon_dsos = [one] if one else [None]
        # A monitored star (queue entry "lightcurve": true) is measured by its
        # light curve below; a convergence curve and a per-filter contribution
        # say nothing about a Cepheid's brightness (owner, 2026-10-28).
        eon_monitors = (set(eon_lightcurve_targets([d for d in eon_dsos if d]))
                        | set(eon_parallax_targets([d for d in eon_dsos if d])))
        for eon_dso in eon_dsos:
            if eon_dso in eon_monitors:
                _logger.info("End of night: %s is a light-curve monitor, no SNR", eon_dso)
                continue
            eon_words = eon_snr_words(eon_dso)
            social_server.post_social_message(
                f"End of night: SNR analysis for {eon_dso or 'most recent DSO'}…"
            )
            try:
                _snr_run(eon_words)
            except Exception:
                _logger.exception("End-of-night SNR failed for %s", eon_dso)
        # How much tonight helped or hurt each filter (owner, 2026-10-02). After
        # the SNR loop, not inside it: it re-registers every frame of each
        # filter, and a second heavy pass alongside the convergence run is what
        # the single-flight SNR lock exists to prevent.
        eon_named = [d for d in eon_dsos if d]
        eon_contrib = [d for d in eon_named if d not in eon_monitors]
        if eon_contrib:
            try:
                _night_run(["", "night"] + eon_contrib)
            except Exception:
                _logger.exception("End-of-night night contribution failed")
        # Monitored stars (2026-10-09): a brightness for tonight, appended to
        # the target's light curve. Only targets that asked for it.
        for lc_dso in eon_lightcurve_targets(eon_named):
            try:
                _lightcurve_run(["", "lightcurve", lc_dso])
            except Exception:
                _logger.exception("End-of-night light curve failed for %s", lc_dso)
        # A parallax star (2026-11-20): tonight's position against Gaia's frame.
        for px_dso in eon_parallax_targets(eon_named):
            try:
                _parallax_run(["", "parallax", px_dso], "system")
            except Exception:
                _logger.exception("End-of-night parallax failed for %s", px_dso)


def _newest_fits_mtime(image_dir: Path) -> float:
    """Return the newest *.fits modification time under image_dir, or 0.0 if none.

    Used as a liveness signal for the flats run: while NINA keeps writing frames
    this climbs; if it stops advancing the sequence has stalled.
    """
    newest = 0.0
    try:
        for f in image_dir.rglob("*.fits"):
            try:
                mt = f.stat().st_mtime
            except OSError:
                continue
            if mt > newest:
                newest = mt
    except OSError:
        _logger.exception("Failed to scan %s for newest flat frame", image_dir)
    return newest


def do_flats() -> bool:
    """Run a flats sequence via NINA. Returns False if it refused to start.

    Sequence:
        1. Refuse if an emergency stop is in effect (any process).
        2. Vision: REFUSE unless the scope is parked and the roof closed.
        3. Power on the telescope mount.
        4. Set imaging state to IN_FLATS.
        5. Launch nina_flats.bat (non-blocking Popen).
        6. Poll imaging state every 30 seconds until DONE_FLATS.
        7. Power off the mount and return.
    """
    if is_aborting():
        _logger.info("Flats not started: emergency stop in effect")
        social_server.post_social_message("Flats not started — emergency stop in effect")
        return False

    _logger.info("Begin flats sequence")
    social_server.post_social_message("Starting flats sequence")

    dev_map = asyncio.run(ku.make_discovery_map())

    # Flats must be dark — force the inside light off before capturing, regardless
    # of what the End Sequence left it at (a failed shutdown step can leave it on
    # and contaminate the flats).
    try:
        if asyncio.run(ku.kasa_do(dev_map, {"Iris inside light": 'off'},
                                  ku.RETRY_ROUTINE)).get("Iris inside light"):
            _logger.info("Inside light forced off before flats")
        else:
            _logger.error("Inside light NOT confirmed off -- flats may be contaminated")
    except Exception:
        _logger.exception("Failed to force inside light off before flats")

    # Parked and closed are REQUIRED, and checked BEFORE the mount is powered, so
    # a refusal leaves it off. These were warnings until 2026-09-17, when a run
    # that missed a stop! powered the mount and launched flats under an open roof.
    _logger.info("Visual safety check before flats")
    parked, closed, is_open, mod_date = get_status_with_lights()
    if not (parked and closed):
        why = " and ".join(w for w, ok in (("roof not confirmed closed", closed),
                                           ("scope not confirmed parked", parked)) if not ok)
        msg = "Flats REFUSED: %s — mount left off" % why
        _logger.warning(msg)
        social_server.post_social_message(msg)
        pushover.push_message(msg, config.data()["camera safety"]["scope_view"])
        return False
    _logger.info("Visual check: mount parked, roof closed")

    # The result is CHECKED. This line used to log "Mount powered on"
    # unconditionally, so on 2026-08-16 it recorded success while the switch had
    # not moved, and the operator had to power the mount by hand. A log that
    # cannot fail is not evidence.
    if not _ask_mount("MOUNT_POWER_REQUESTED", "power on for flats",
                      _roof_evidence(parked, closed, is_open), {"why": "flats"}):
        return False
    if asyncio.run(ku.kasa_do(dev_map, {"Telescope mount": 'on'},
                              ku.RETRY_ROUTINE)).get("Telescope mount"):
        _logger.info("Mount powered on (verified)")
    else:
        _logger.error("Mount power-on FAILED -- flats will run with no mount power")
        social_server.post_social_message(
            "Flats: could not power the mount on — switch it on in the Kasa app")

    set_imaging_state(ImagingState.IN_FLATS)

    bat_path = os.path.join(_SCRIPTS_DIR, "nina_flats.bat")
    subprocess.Popen([bat_path], shell=True)
    _logger.info("nina_flats.bat launched")

    # Stall out on inactivity, not wall-clock: a long-but-healthy flats run
    # (many filters/exposures) can exceed 30 min while still writing frames.
    # Terminate only if no new FITS frame has landed under image_dir for 10 min.
    idle_limit = 600  # seconds without a new frame ⇒ flats are stuck
    image_dir = Path(config.data()["nina"]["image_dir"])
    last_mtime = _newest_fits_mtime(image_dir)
    last_activity = time.time()
    _logger.info("Waiting for flats to complete (state = DONE_FLATS, idle timeout 10 min)")
    while get_imaging_state() != ImagingState.DONE_FLATS:
        time.sleep(30)
        if is_aborting():
            # stop! has killed NINA; do not sit out the 10 min stall timer.
            _logger.info("Flats wait aborted by emergency stop")
            break
        mtime = _newest_fits_mtime(image_dir)
        if mtime > last_mtime:
            last_mtime = mtime
            last_activity = time.time()
        elif time.time() - last_activity > idle_limit:
            _logger.warning("Flats stalled — no new frame in 10 min, terminating NINA + PWI4")
            social_server.post_social_message(
                "WARNING: Flats stalled (no new frame in 10 min), terminating NINA + PWI4"
            )
            # Killing flats early skips the sequence's own final step, which
            # shuts down PWI4 — so PWI4 would be left orphaned (as happened
            # last night). Kill both here to mirror a normal flats finish.
            subprocess.run(
                [os.path.join(_SCRIPTS_DIR, "kill_nina_pwi4.bat")],
                shell=True,
            )
            break

    _logger.info("Flats complete")
    _flat_panel_off()
    # This is the call that threw at 03:14 on 2026-08-16, after logging nothing
    # useful: the mount stayed powered for the rest of the night. Now it is
    # checked and said out loud, because a mount left on is the thing that then
    # blocks close_roof.
    if asyncio.run(ku.kasa_do(dev_map, {"Telescope mount": 'off'},
                              ku.RETRY_ROUTINE)).get("Telescope mount"):
        _logger.info("Mount powered off (verified)")
    else:
        _logger.error("Mount power-off FAILED after flats -- mount is still powered")
        social_server.post_social_message(
            "Flats done, but the mount could NOT be powered off — switch it off "
            "in the Kasa app, or the roof cannot be closed")
    social_server.post_social_message("Flats sequence complete")
    return True


def _flat_panel_off() -> dict:
    """The panel's light off, whichever way the flats ended.

    The sequence turns the light off inside each filter's own block, and
    N.I.N.A skips the rest of a block that fails: on 2026-11-25 the filter
    wheel never connected, every narrowband Auto Exposure Flat saturated and
    failed, and the last block left the panel lit at 255. The sequence's
    closing steps and the stall kill above touch PWI4 and the Pegasus ports,
    not the panel, which holds its state; it was found lit a day and a half
    later. So the routine switches it off itself through the driver
    (hardware_control.flat_panel) once N.I.N.A has let go of the port, and
    says so when it cannot.
    """
    st = flat_panel.ensure_off()
    line = flat_panel.describe(st)
    if st.get("ok") and st.get("light") == "off":
        _logger.info("After flats: %s (verified)", line)
    else:
        _logger.error("After flats: %s", line)
        social_server.post_social_message(
            "Flats done, but the flat panel light is NOT confirmed off: %s "
            "-- switch it off by hand" % line)
    return st


def doflats_cmd(words: list[str], account: str) -> None:
    """Start a flat-frame capture sequence in a background thread (non-blocking)."""
    if is_imaging():
        pushover.push_message("Already imaging, cannot start flats")
        return
    # Clear any stale emergency-abort flag so it can't kill this fresh run.
    clear_abort()
    def _run():
        set_imaging_state(ImagingState.ACTIVE)
        try:
            do_flats()
        finally:
            set_imaging_state(ImagingState.NONE)
    jobs.spawn(_run)


def snr_cmd(words: list[str], account: str) -> None:
    """Post stack-convergence curve in a separate process (non-blocking).

    Process-isolated (jobs.spawn_process) so a heavy snr stack runs on its own
    core without GIL contention with a concurrent hr/other command.
    """
    jobs.spawn_process(_snr_run, args=(words,))


def rehome_cmd(words: list[str], account: str) -> None:
    """Power-cycle Iris North to re-home its pan/tilt, then re-read the roof tag.

    Usage: rehome north
    Refused unless the observatory is at rest (daytime, NINA closed, no imaging,
    scheduler not imaging, roof not moving). Background job: ~1-2 min.
    """
    args = [w.lower() for w in words[2:]]
    if args[:1] != ["north"]:
        social_server.post_social_message("Usage: rehome north")
        return

    def _run():
        from sentry import north_rehome, north_roof
        import json as _json
        try:
            from iris_astronomy import sun as _sun
            night = bool(_sun.is_night()[0])
        except Exception:  # noqa: BLE001
            night = None
        try:
            from iris import client as _conductor
            machine = (_conductor.state(5.0) or {}).get("state")
        except Exception:  # noqa: BLE001 -- unreachable refuses
            machine = None
        why = north_rehome.rehome_refusal(
            night, bool(is_nina_running()), get_imaging_state().name, machine,
            roof_moving=_roof_lock.locked())
        if why:
            social_server.post_social_message(f"Not re-homing Iris North: {why}")
            return
        state, det = north_roof.read(frames=3)
        before = north_rehome.drift_verdict(det.get("per_frame"), north_roof.reference() or {})
        social_server.post_social_message(
            f"Re-homing Iris North (tag {before.get('offset_px')} px off {before.get('end')}) -- "
            "power-cycling its plug, ~1-2 min…")
        result = north_rehome.rehome()
        social_server.post_social_message(north_rehome.describe(before, result))
    jobs.spawn(_run)


def night_cmd(words: list[str], account: str) -> None:
    """How much one night helped or hurt each filter's stack. Background job.

    Usage: night <dso> [<dso> ...] [YYYY-MM-DD]   (default: each target's newest night)
    """
    jobs.spawn_process(_night_run, args=(words,))


def _night_run(words: list[str]) -> None:
    """Worker for night_cmd and the end-of-night report (fits_processing/night_contribution)."""
    from fits_processing import night_contribution as nc
    args = [w for w in words[2:] if w.strip()]
    night = next((a for a in args if len(a) == 10 and a[4] == "-" and a[7] == "-"), None)
    dsos = [a.lower() for a in args if a != night]
    if not dsos:
        social_server.post_social_message("Usage: night <dso> [<dso> ...] [YYYY-MM-DD]")
        return
    _cancel = jobs.cancel_cb_for(jobs.get_current_job())
    for dso in dsos:
        try:
            n, results = nc.analyse(dso, night, progress_cb=social_server.post_social_message,
                                    cancel_cb=_cancel)
            social_server.post_social_message(nc.report(dso, n, results))
        except Exception:
            _logger.exception("night contribution failed for %s", dso)
            social_server.post_social_message(f"Night contribution failed for {dso} -- see iris.log")


def lightcurve_cmd(words: list[str], account: str) -> None:
    """One calibrated brightness per night for a monitored star (photometry/lightcurve).

    Usage: lightcurve <dso> [filter] [redo]      (default: every night not yet measured)
    Runs by itself at the end of a night for each imaged target whose queue
    entry has "lightcurve": true. Background process.
    """
    jobs.spawn_process(_lightcurve_run, args=(words,))


def _lightcurve_run(words: list[str]) -> None:
    from photometry import lightcurve as lc
    args = [w for w in words[2:] if w.strip()]
    redo = "redo" in [a.lower() for a in args]
    args = [a for a in args if a.lower() != "redo"]
    if not args:
        social_server.post_social_message("Usage: lightcurve <dso> [filter] [redo]")
        return
    dso, filt = args[0].lower(), (args[1] if len(args) > 1 else None)
    try:
        result = lc.run(dso, filt, redo=redo, progress_cb=social_server.post_social_message,
                        cancel_cb=jobs.cancel_cb_for(jobs.get_current_job()))
        for star in result["stars"]:        # one post (and plot) per star in the field
            social_server.post_social_message(lc.report_star(dso, star),
                                              str(star["plot"]) if star.get("plot") else None)
    except Exception as exc:
        _logger.exception("lightcurve failed for %s", dso)
        social_server.post_social_message(f"Light curve failed for {dso}: {exc}")


def aavso_cmd(words: list[str], account: str) -> None:
    """Write the AAVSO Extended Format file for a monitored star (photometry/aavso).

    Usage: aavso <dso> [filter]      (default L -> CV; G -> TG)
    Re-measures every night of the entry's frames against the AAVSO sequence
    (calibrated, saturated frames dropped, airmass filled in) and writes
    local/lightcurves/aavso/<key>_<FILT>.txt on this PC, one line per night,
    under cfg["aavso"]["obscode"]. Upload the file through WebObs by hand;
    nothing is sent from here. Background process.
    """
    jobs.spawn_process(_aavso_run, args=(words,))


def _aavso_run(words: list[str]) -> None:
    from photometry import aavso
    args = [w for w in words[2:] if w.strip()]
    if not args:
        social_server.post_social_message("Usage: aavso <dso> [filter]")
        return
    dso, filt = args[0].lower(), (args[1] if len(args) > 1 else "L")
    try:
        res = aavso.export(dso, filt, progress_cb=social_server.post_social_message)
        lines = ["AAVSO export %s %s" % (dso, filt)]
        for name, why in res["skipped"].items():
            lines.append("  skipped %s: %s" % (name, why))
        for f in res["files"]:
            key = os.path.basename(f).rsplit("_", 1)[0]
            n = len(res["lines"].get(key, []))
            lines.append("  %s: %d night%s -> %s" % (key, n, "" if n == 1 else "s", f))
        if not res["files"]:
            lines.append("  nothing written")
        else:
            lines.append("Upload each file at https://app.aavso.org/webobs/ (Upload a file).")
        social_server.post_social_message("\n".join(lines))
    except Exception as exc:
        _logger.exception("aavso export failed for %s", dso)
        social_server.post_social_message(f"AAVSO export failed for {dso}: {exc}")


def parallax_cmd(words: list[str], account: str) -> None:
    """A nearby star's parallax from this telescope (photometry/parallax).

    Usage: parallax <dso> [redo]     measure every night not yet on file, refit the year
           parallax add <star>       queue a star from configs/parallax_stars.json
           parallax list             the catalogue and each star's season
    Runs by itself at the end of a night for each imaged target whose queue
    entry has "parallax": true. Measuring is a background process.
    """
    sub = words[2].lower() if len(words) > 2 else ""
    if sub in ("add", "list", ""):
        _parallax_run(words, account)
        return
    jobs.spawn_process(_parallax_run, args=(words, account))


def _parallax_run(words: list[str], account: str = "") -> None:
    from photometry import parallax as plx
    args = [w for w in words[2:] if w.strip()]
    if not args:
        social_server.post_social_message("Usage: parallax <dso> [redo] | parallax add <star> | parallax list")
        return
    sub = args[0].lower()
    if sub == "list":
        queued = set()
        try:
            queued = {str(r.get("parallax_star") or r.get("dso")) for r in instructions.get_sorted_instructions()
                      if r.get("parallax") and r.get("status") != "completed"}
        except Exception:  # noqa: BLE001
            pass
        social_server.post_social_message(plx.list_text(queued=queued))
        return
    if sub == "add":
        entries, unknown = plx.parse_add_names(args[1:])
        if not entries:
            social_server.post_social_message("parallax add: no star '%s' in configs/parallax_stars.json.\n%s"
                                              % (" ".join(args[1:]), plx.list_text()))
            return
        if unknown:
            social_server.post_social_message("parallax add: ignored '%s' (not a star in the catalogue)." % " ".join(unknown))
        for entry in entries:
            fields = plx.queue_fields(entry)
            ok = instructions.add_dso_object_instruction(entry["key"], "", account or "owner", priority=fields["priority"],
                                                         ra_deg=fields["ra_deg"], dec_deg=fields["dec_deg"], obj_type="star")
            if not ok:
                social_server.post_social_message("%s is already in the queue (`parallax %s` measures it)." % (entry["name"], entry["key"]))
                continue
            for k, v in fields.items():
                if k not in ("ra_deg", "dec_deg", "obj_type", "priority"):
                    instructions.set_field_db(entry["key"], k, v)
            social_server.post_social_message(
                "Queued %s as `%s`: a parallax monitor, %s %s s, %.0f min a night at priority %d, pointed at %.5f %+.5f (Gaia's 2016 "
                "position moved to today). Gaia DR3 parallax %.1f mas. %s\nIt takes a short block every clear night; "
                "`parallax %s` measures the nights, auto-stop retires it when the ellipse is measured to 5 %%."
                % (entry["name"], entry["key"], "/".join(fields["filter_plan"]), "/".join(str(v) for v in fields["exposure_s"].values()),
                   fields["max_hours"] * 60, fields["priority"], fields["ra_deg"], fields["dec_deg"],
                   float(entry["gaia"]["parallax"]), entry.get("season") or "", entry["key"]))
        return
    dso = sub
    redo = any(a.lower() == "redo" for a in args[1:])
    try:
        result = plx.run(dso, redo=redo, progress_cb=social_server.post_social_message,
                         cancel_cb=jobs.cancel_cb_for(jobs.get_current_job()))
        social_server.post_social_message(plx.report(result), str(result["plot"]) if result.get("plot") else None)
    except Exception as exc:
        _logger.exception("parallax failed for %s", dso)
        social_server.post_social_message(f"Parallax failed for {dso}: {exc}")


def replan_reply_text(reply, state: str = "") -> str:
    """The chat's answer to `replan` from the conductor's reply. Pure."""
    if reply is None:
        return "Replan: the conductor is not answering; nothing changed."
    if reply.get("accepted"):
        return ("Replanning: the conductor is ranking the queue again. When the new plan "
                "lands (about a minute) the scheduler rewrites tonight's sequence and posts it.")
    return ("Replan refused: the conductor is in %s (%s)."
            % (reply.get("state") or state or "?", reply.get("guard") or "no replan from there"))


def core2_cmd(words: list[str], account: str) -> None:
    """core2 publish -- build the desk display's firmware and publish it over the air.

    Compiles devices/core2_dash on this PC (scripts/core2_publish.py) and
    publishes the signed image; the Core2 sees the new version in /api/dash
    and updates itself within a few minutes, keeping its current firmware if
    the signature does not match. core2 status shows what is published."""
    sub = words[2].lower() if len(words) > 2 else "status"
    if sub == "status":
        from datetime import datetime
        from cmd_processing import dash
        social_server.post_social_message(
            dash.firmware_status(dash.firmware_info(), dash.RUNNING, datetime.now()))
        return
    if sub != "publish":
        social_server.post_social_message("Usage: core2 publish | core2 status")
        return

    def _run():
        from scripts import core2_publish
        try:
            core2_publish.publish(log=social_server.post_social_message)
        except Exception as e:  # noqa: BLE001
            _logger.exception("core2 publish failed")
            social_server.post_social_message("core2 publish FAILED: %s" % e)
    jobs.spawn(_run)


def replan_cmd(words: list[str], account: str) -> None:
    """Make the noon decision again (ADR 0015): after a priority, filter or
    queue change between noon and the sunset check. The conductor re-plans in
    its own process; the scheduler carries out whatever it decides."""
    from iris import client as conductor_client
    if not conductor_client.drives_checks():
        social_server.post_social_message(
            "Replan needs conductor.drives_checks on; until then the scheduler plans "
            "at noon and sunset, and `sequence <dso>` rewrites the file by hand.")
        return
    plan = conductor_client.get_plan()
    if plan and plan.get("sunset"):
        social_server.post_social_message(
            "Replan refused: the sunset check has already decided tonight (%s)."
            % plan["sunset"].get("outcome"))
        return
    social_server.post_social_message(replan_reply_text(conductor_client.request_replan("chat")))


def eon_parallax_targets(dsos: list) -> list:
    """Which of tonight's targets are parallax monitors (queue entry "parallax": true)."""
    out = []
    for d in dsos:
        try:
            rec = instructions.get_instruction_by_dso(d) or {}
        except Exception:
            rec = {}
        if rec.get("parallax"):
            out.append(d)
    return out


def eon_lightcurve_targets(dsos: list) -> list:
    """Which of tonight's targets keep a light curve (queue entry "lightcurve": true). Pure-ish."""
    out = []
    for d in dsos:
        try:
            rec = instructions.get_instruction_by_dso(d) or {}
        except Exception:
            rec = {}
        if rec.get("lightcurve"):
            out.append(d)
    return out


def eon_snr_words(dso) -> list:
    """The words the end-of-night loop hands _snr_run for one target. Pure.

    Chat commands arrive as ["@iris", "snr", "<dso>"] and _snr_run_locked
    reads the target from words[2:], like every other command here (and like
    the scheduler's own image_cmd(["", "image!!", "1"])). Until 2026-09-24 the
    loop passed ["snr", dso] -- two words -- so the target landed at index 1,
    was never read, and the run fell through to "the DSO last imaged". On a
    two-target night that is the SECOND target both times: m33 was analysed
    twice and ngc7380 not at all. It looked right on 09-17 only because that
    night had one target.
    """
    return ["", "snr", dso] if dso else ["", "snr"]


def _snr_run(words: list[str]) -> None:
    """Run SNR convergence under a single-flight lock.

    Only one convergence run may execute at a time (see :data:`_snr_lock`). If a
    run is already in progress this call is skipped rather than piling a second
    memory-heavy run on top — that overlap can crash the in-process web server.
    """
    if not _snr_lock.acquire(blocking=False):
        social_server.post_social_message("SNR already running — skipping this request")
        _logger.info("SNR skipped: another convergence run is already in progress")
        return
    try:
        _snr_run_locked(words)
    finally:
        _snr_lock.release()


def _snr_run_locked(words: list[str]) -> None:
    """Worker for snr_cmd.

    Usage:
        snr           — convergence curve for the DSO currently being / last imaged
        snr <dso>     — convergence curve for the named DSO

    Loads all LIGHT frames, groups by filter, and posts one convergence plot per
    filter showing normalised RMSE vs Fibonacci-spaced frame counts.
    """
    from stacking import stacker

    _job_id = jobs.get_current_job()
    _cancel = jobs.cancel_cb_for(_job_id)

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])

    dso_arg = " ".join(words[2:]).strip() if len(words) > 2 else None

    social_server.post_social_message("Convergence: scanning for FITS files…")

    def _is_light(f: Path) -> bool:
        return f.parent.name.upper() == "LIGHT"

    def _find_dso_dir(fits_path: Path) -> Optional[Path]:
        d = fits_path.parent
        while d.parent != image_dir and d.parent != d:
            d = d.parent
        return d if d.parent == image_dir else None

    def _find_dso_dir_by_name(name: str) -> Optional[Path]:
        target = name.lower().replace(" ", "").replace("_", "")
        candidates = [
            d for d in image_dir.iterdir()
            if d.is_dir() and target in d.name.lower().replace(" ", "").replace("_", "")
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        def _latest(d: Path) -> float:
            try:
                return max(f.stat().st_mtime for f in d.rglob("*.fits") if _is_light(f))
            except ValueError:
                return 0.0
        return max(candidates, key=_latest)

    dso_dir: Optional[Path] = None

    if dso_arg:
        dso_dir = _find_dso_dir_by_name(dso_arg)
        if dso_dir is None:
            social_server.post_social_message(f"No image directory found for '{dso_arg}'")
            return
    else:
        all_fits = sorted(
            (f for f in image_dir.rglob("*.fits") if _is_light(f)),
            key=lambda f: f.stat().st_mtime,
        )
        if not all_fits:
            social_server.post_social_message("No LIGHT frames found")
            return
        dso_dir = _find_dso_dir(all_fits[-1])

    fits_files = sorted(
        (f for f in dso_dir.rglob("*.fits") if _is_light(f)),
        key=lambda f: f.stat().st_mtime,
    ) if dso_dir else []

    if not fits_files:
        social_server.post_social_message("No LIGHT frames found for the requested target")
        return

    from control import tonight_dsos as _tn
    social_server.post_social_message(
        f"Convergence for {dso_dir.name}: {len(fits_files)} light frames — computing…"
        + ("" if dso_arg else _tn.others_hint(image_dir, dso_dir.name, os.path.join(os.path.dirname(__file__), ".."), "snr"))
    )

    by_filter = stacker.group_by_filter(fits_files)

    # Reuse the FWHM/star measurements frame_watcher already cached in
    # frame_stats.json during the night. Without this the run re-measures every
    # sub from scratch: on sh2-92 (2026-08-01) that was ~41 min of the 79 min
    # Ha convergence, redoing a detection pass whose answers were already on
    # disk for all 294 frames. Cached FWHM comes from header HFR when present,
    # so it is close to but not identical with _measure_fwhm_and_stars — the
    # quality-gate cut and reference pick can shift slightly. Same tradeoff the
    # hr/stack path already takes.
    precomputed = _load_precomputed_fwhm_stars(
        dso_dir, fits_files, float(cfg["nina"]["arc_sec_per_pixel"]))
    if precomputed:
        social_server.post_social_message(
            f"Convergence: reusing {len(precomputed)}/{len(fits_files)} cached "
            "FWHM/star measurements")

    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    scratch_dir = os.path.join(_project_root, cfg["scratch"]["directory"])

    from fits_processing import convergence as _conv

    from datetime import date as _date

    # Each filter's convergence is fully independent — different frames, its own
    # uniquely-named output JPGs, no shared cache writes — so run them in
    # parallel. The dominant cost (per-frame astroalign registration) is
    # single-core per filter, so on this multi-core box N filters finish in
    # roughly 1/N the wall-clock of the old sequential loop. Cap the pool so peak
    # RAM (~one downscaled frame cube per active filter) stays bounded and the
    # brief inner 4-thread bursts (FWHM measure / Fibonacci sampling) aren't
    # badly oversubscribed.
    from concurrent.futures import ThreadPoolExecutor, as_completed

    saved: dict[str, dict] = {}
    _saved_lock = threading.Lock()

    # Built once (a master is ~1 s/frame) and cached to scratch against the
    # calibration frames' mtimes; the workers mmap it rather than each holding a
    # 245 MB copy. Without it the curve's y-axis is a percentage of the bias
    # pedestal rather than of sky.
    _calibration = stacker.calibration_from_config()      # bias+dark, for the probe below
    if _calibration is None:
        social_server.post_social_message(
            "No bias/dark configured — convergence RMSE will be a percentage of "
            "the bias pedestal, not of sky signal."
        )

    def _run_filter(fn: str, paths: list) -> None:
        jobs.raise_if_cancelled(_job_id)
        # The stack's gain rule (the house gain for the filter when any frame
        # is at it, else the majority), so the record counts the curve's frames.
        _g, paths, _aside = stacker.select_gain(paths, house=stacker.house_gain(fn))
        if _aside:
            social_server.post_social_message(
                f"Convergence [{fn}]: {len(_aside)} frame(s) at another gain than "
                f"{stacker.gain_label(_g)} set aside")
        out = Path(scratch_dir) / f"convergence_{fn}.jpg"
        gold = Path(scratch_dir) / f"golden_{fn}.jpg"
        def _progress(msg: str, _fn: str = fn) -> None:
            social_server.post_social_message(f"Convergence [{_fn}]: {msg}")
        _t0 = time.perf_counter()
        _measure: dict = {}          # the golden's sky and nebula level (C3), filled by the curve
        try:
            counts, resid, slope_pct, final_rmse_pct = stacker.convergence_curve(
                paths,
                filter_name=fn,
                output_path=out,
                golden_output_path=gold,
                progress_cb=_progress,
                cancel_cb=_cancel,
                precomputed_fwhm_stars=precomputed,
                # Per filter, so this filter's flat comes along too.
                calibration=stacker.calibration_from_config(fn),
                measure=_measure,
            )
        except jobs.Cancelled:
            raise
        except Exception as exc:
            # Log too: a filter that dies here used to leave nothing in iris.log,
            # so a half-finished `snr` looked like a hang rather than a failure.
            _logger.exception("Convergence [%s] failed after %.1fs",
                              fn, time.perf_counter() - _t0)
            social_server.post_social_message(f"Convergence [{fn}]: failed — {exc}")
            return
        # The curve's last point is the all-frames stack, so counts[-1] is exactly
        # how many frames went into the golden — which is what these numbers
        # describe. len(paths) is every LIGHT frame on disk, before the quality
        # cut and any registration failures; report both so the gap is visible
        # rather than showing a count the plots disagree with.
        stacked = counts[-1]
        n_frames = f"{stacked} of {len(paths)} frames" if stacked != len(paths) \
            else f"{stacked} frames"
        _logger.info("Convergence [%s]: %s in %.1fs", fn, n_frames, time.perf_counter() - _t0)
        # One entry shape for both writers (convergence.filter_entry): the
        # curve's numbers, the whole-curve curvature, and since 2026-10-30
        # the golden's emission level per second (C3).
        entry = _conv.filter_entry(counts, resid, slope_pct, final_rmse_pct, len(paths),
                                   _calibration is not None, _measure, _conv.frame_facts(paths, fn))
        with _saved_lock:
            saved[fn] = entry
        social_server.post_social_message(
            f"Stack convergence vs golden — {fn}  ({n_frames})  slope {slope_pct:+.4f}%/frame  RMSE {final_rmse_pct:.2f}%",
            str(out),
        )
        social_server.post_social_message(
            f"Golden stack — {fn}  ({n_frames})",
            str(gold),
        )
        social_server.post_social_message(
            _conv.progress_summary(fn, counts, resid, slope_pct, final_rmse_pct, len(paths))
        )

    max_workers = min(len(by_filter), 4)
    _t_all = time.perf_counter()
    # Bind the job to each pool thread. jobs holds the current job in a
    # threading.local, so a worker thread starts with no job and every
    # post_social_message it makes — the progress lines and both plots — lands
    # on the system feed instead of this command's card. Only the final summary,
    # posted from the calling thread, was arriving in the right place.
    with ThreadPoolExecutor(max_workers=max_workers,
                            initializer=jobs.set_current_job,
                            initargs=(_job_id,)) as pool:
        futs = [pool.submit(_run_filter, fn, paths) for fn, paths in by_filter.items()]
        for fut in as_completed(futs):
            # Propagate a cancellation from any worker; still-running workers see
            # the same cancel flag at their next checkpoint and wind down too.
            fut.result()
    _logger.info(
        "Convergence: %d filter(s) done in %.1fs wall-clock (%d workers)",
        len(by_filter), time.perf_counter() - _t_all, max_workers,
    )

    if saved and dso_dir is not None:
        try:
            _conv.save_convergence(dso_dir.name, saved)
        except Exception:
            _logger.exception("_snr_run: failed to save convergence for %s", dso_dir.name)

        lines = [
            f"  {fn}: slope {info['tail_slope_pct']:+.4f}%/frame"
            for fn, info in sorted(saved.items())
        ]
        social_server.post_social_message(
            f"{dso_dir.name} — convergence slopes:\n" + "\n".join(lines)
        )


def _load_precomputed_fwhm_stars(
    dso_dir: Path, paths: list[Path], arcsec_per_pixel: float
) -> dict[Path, tuple[float, int]]:
    """Moved to fits_processing.frame_cache.load_precomputed_fwhm_stars.

    This delegating stub keeps the old private name alive for this module's
    own three call sites until they migrate in the chat split (plan Phase 5).
    External packages import the PUBLIC home directly; nothing outside this
    file may import this name.
    """
    from fits_processing.frame_cache import load_precomputed_fwhm_stars
    return load_precomputed_fwhm_stars(dso_dir, paths, arcsec_per_pixel)


def hr_cmd(words: list[str], account: str) -> None:
    """Build a Gaia-calibrated colour–magnitude (H–R) diagram. Background job.

    Usage: hr <dso> [bluefilter redfilter]
        hr m13            — auto-pick the two most-imaged filters
        hr m13 B R        — use B for colour-blue, R for colour-red

    Process-isolated (jobs.spawn_process) so the heavy stack/photometry runs on
    its own core, in true parallel with a concurrent snr/other command.
    """
    jobs.spawn_process(_hr_run, args=(words,))


def _hr_run(words: list[str]) -> None:
    """Worker for hr_cmd: stack two filters, plate-solve, photometer, plot CMD."""
    from stacking import stacker
    from photometry import cmd_diagram

    _job_id = jobs.get_current_job()
    _cancel = jobs.cancel_cb_for(_job_id)

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])
    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    scratch_dir = Path(os.path.join(_project_root, cfg["scratch"]["directory"]))
    astap_exe = cfg.get("hardware", {}).get("astap_exe", "")
    arcsec = float(cfg["nina"]["arc_sec_per_pixel"])

    args = words[2:]
    # `hr <dso> <blue> <red>` — three-or-more tokens means the last two are
    # filters; otherwise the whole tail is the DSO name and filters auto-pick.
    requested_filters: Optional[tuple[str, str]] = None
    if len(args) >= 3:
        requested_filters = (args[-2], args[-1])
        dso_arg = " ".join(args[:-2]).strip()
    else:
        dso_arg = " ".join(args).strip()
    if not dso_arg:
        social_server.post_social_message(
            "Usage: hr <dso> [bluefilter redfilter]  (e.g. `hr m13` or `hr m13 B R`)")
        return

    def _is_light(f: Path) -> bool:
        return f.parent.name.upper() == "LIGHT"

    def _find_dso_dir_by_name(name: str) -> Optional[Path]:
        target = name.lower().replace(" ", "").replace("_", "")
        candidates = [
            d for d in image_dir.iterdir()
            if d.is_dir() and target in d.name.lower().replace(" ", "").replace("_", "")
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        def _latest(d: Path) -> float:
            try:
                return max(f.stat().st_mtime for f in d.rglob("*.fits") if _is_light(f))
            except ValueError:
                return 0.0
        return max(candidates, key=_latest)

    dso_dir = _find_dso_dir_by_name(dso_arg)
    if dso_dir is None:
        social_server.post_social_message(f"hr: no image directory found for '{dso_arg}'")
        return

    fits_files = [f for f in dso_dir.rglob("*.fits") if _is_light(f)]
    if not fits_files:
        social_server.post_social_message(f"hr: no LIGHT frames for {dso_dir.name}")
        return

    by_filter = stacker.group_by_filter(fits_files)

    # Resolve filters: explicit request (case-insensitive) or auto-pick.
    if requested_filters:
        lookup = {k.lower(): k for k in by_filter}
        resolved = [lookup.get(f.lower()) for f in requested_filters]
        if None in resolved:
            social_server.post_social_message(
                f"hr: filter not found. {dso_dir.name} has: "
                f"{', '.join(sorted(by_filter)) or '(none)'}")
            return
        blue, red = resolved
        if blue == red:
            social_server.post_social_message(
                "hr: need two different filters to form a colour")
            return
        # Normalise to wavelength order (blue→red). build_cmd pins the "blue"
        # filter onto Gaia BP and the "red" onto RP, so a reversed pair (e.g.
        # `hr m92 r b`) miscalibrates and flips the colour axis. The auto-pick
        # path already sorts; do the same here so explicit order can't matter.
        if cmd_diagram.filter_rank(blue) > cmd_diagram.filter_rank(red):
            blue, red = red, blue
            social_server.post_social_message(
                f"hr: swapped to wavelength order — blue {blue}, red {red}")
    else:
        pair = cmd_diagram.choose_filters(by_filter, min_frames=2)
        if pair is None:
            social_server.post_social_message(
                f"hr: need two filters for a colour. {dso_dir.name} has: "
                f"{', '.join(f'{k}×{len(v)}' for k, v in sorted(by_filter.items()))}")
            return
        blue, red = pair

    out = scratch_dir / f"cmd_{dso_dir.name}_{blue}_{red}.jpg"

    def _progress(msg: str) -> None:
        social_server.post_social_message(f"HR [{dso_dir.name} {blue}/{red}]: {msg}")

    _progress(f"building CMD from {len(by_filter[blue])} {blue} + "
              f"{len(by_filter[red])} {red} subs…")

    # Reuse FWHM/star measurements cached by `stats`/`bad` so the stacker skips
    # redoing the detection pass on frames it already knows.
    precomputed = _load_precomputed_fwhm_stars(
        dso_dir, by_filter[blue] + by_filter[red], arcsec)
    if precomputed:
        _progress(f"reusing {len(precomputed)} cached FWHM/star measurements")

    try:
        stats = cmd_diagram.build_cmd(
            by_filter[blue], by_filter[red], blue, red, dso_dir.name, out,
            astap_exe, arcsec, progress_cb=_progress, cancel_cb=_cancel,
            precomputed_fwhm_stars=precomputed,
            observatory_name=cfg["location"].get("observatory_name", "this telescope"),
        )
    except jobs.Cancelled:
        raise
    except RuntimeError as exc:
        social_server.post_social_message(f"HR [{dso_dir.name}]: {exc}")
        return
    except Exception as exc:
        _logger.exception("_hr_run failed")
        social_server.post_social_message(f"HR [{dso_dir.name}]: failed — {exc}")
        return

    age_str = (
        f"\nΔ{red}(TO−HB) ≈ {stats['delta_mag']:.2f} mag → age ≈ "
        f"{stats['age_gyr']:.0f} Gyr (rough)"
        if stats.get("age_gyr") else ""
    )
    social_server.post_social_message(
        f"Colour–magnitude diagram — {dso_dir.name}  ({blue}−{red})\n"
        f"{stats['n_stars']} stars · {stats['n_gaia']} Gaia anchors · "
        f"{stats.get('n_members', 0)} cluster members · "
        f"ZP {blue} {stats['zp_blue']:+.2f}, {red} {stats['zp_red']:+.2f}"
        f"{age_str}",
        str(out),
    )


# dip/bump ratios beyond this mean the mirrored (upward) search found nothing:
# transit.py floors the bump score at 1e-6, so "no upward signal" divides into
# the millions. Report that as fully one-sided rather than an absurd number.
_DIP_BUMP_ONE_SIDED_CAP = 1000.0


def _transit_confidence_text(sig: dict) -> str:
    """Plain-language readout of the three transit significance tests.

    One line per test: the number, then what it means for this candidate. The
    tests are computed in transit_search.transit._transit_significance; the
    verdict thresholds here are display-only guidance, not gates.
    """
    lines = []

    # Permutation false-alarm probability: fraction of random time-shuffles of
    # this star's own curve that score as well as the real detection.
    nperm = sig.get("n_permutations") or 0
    fap = sig.get("perm_fap")
    if fap is not None:
        floor = 1.0 / (nperm + 1) if nperm else 0.0
        if nperm and fap <= floor:
            lines.append(
                f"• noise test: none of {nperm} random shuffles of this curve "
                f"scored as high (FAP <{floor:.3f}) — strong"
            )
        else:
            verdict = ("strong" if fap <= 0.01 else
                       "borderline" if fap <= 0.05 else
                       "weak, consistent with random noise")
            pct = f"{fap * 100:.1f}" if fap < 0.095 else f"{fap * 100:.0f}"
            lines.append(
                f"• noise test: {pct}% of random shuffles of this "
                f"curve score as high (FAP {fap:.3f}) — {verdict}"
            )
    elif not nperm:
        lines.append("• noise test: not run")
    else:
        lines.append("• noise test: skipped — fewer than 30 usable epochs")

    # Field outlier: this star's dip score vs every other searched star in the
    # frame. Field stars share the night's systematics (clouds, focus drift),
    # so a real transit should stand out from them.
    fz = sig.get("field_z")
    if fz is not None:
        verdict = ("far outside the field, not a shared systematic" if fz >= 5
                   else "a moderate outlier" if fz >= 3
                   else "within the field's normal spread — could be a "
                        "systematic the whole field shows")
        lines.append(f"• vs other field stars: z={fz:.1f} — {verdict}")
    elif sig.get("field_fap") is not None:
        lines.append("• vs other field stars: n/a — the comparison stars' "
                     "scores are nearly all identical (zero spread)")
    else:
        lines.append("• vs other field stars: n/a — fewer than 5 comparison stars")

    # One-sidedness: a transit only dips; symmetric noise bumps up as often
    # as down, so the dip score should dwarf the best upward score.
    db = sig.get("dip_bump")
    if db is None:
        lines.append("• one-sidedness: n/a")
    elif db > _DIP_BUMP_ONE_SIDED_CAP:
        lines.append("• one-sidedness: no upward counterpart at all — fully "
                     "one-sided, as a transit should be")
    else:
        verdict = ("one-sided, as a transit should be" if db >= 3 else
                   "only weakly one-sided — could be symmetric noise")
        lines.append(f"• one-sidedness: dip outscores the best upward bump "
                     f"{db:.1f}× — {verdict}")

    return ("Confidence (a 2nd transit at the same period is still needed "
            "to confirm):\n" + "\n".join(lines))


def transit_cmd(words: list[str], account: str) -> None:
    """Search saved subs for transit-like dips. Runs in a separate process.

    Usage: transit <dso> [filter]   (filter optional; omit or use * for all subs)

    Process-isolated (jobs.spawn_process) so the heavy search runs on its own
    core, in true parallel with a concurrent command.
    """
    jobs.spawn_process(_transit_run, args=(words,))


def _transit_run(words: list[str]) -> None:
    """Worker for transit_cmd."""
    if len(words) < 3:
        social_server.post_social_message("Usage: transit <dso> [filter]")
        return

    # Filter is optional. A trailing "*" (or no filter at all) means "all subs".
    args = words[2:]
    if args and args[-1].strip() == "*":
        args = args[:-1]            # drop the explicit "all" marker
        filter_name = "*"
    elif len(args) >= 2:
        filter_name = args[-1].strip()
        args = args[:-1]
    else:
        filter_name = "*"           # no filter given → all subs
    dso_arg = " ".join(args).strip()
    if not dso_arg:
        social_server.post_social_message("Usage: transit <dso> [filter]")
        return

    filter_label = "all" if filter_name == "*" else filter_name

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])
    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    scratch_dir = Path(os.path.join(_project_root, cfg["scratch"]["directory"]))
    out_path = scratch_dir / f"transit_{dso_arg.replace(' ', '_')}_{filter_label}.jpg"

    def _progress(msg: str) -> None:
        social_server.post_social_message(f"Transit [{dso_arg}/{filter_label}]: {msg}")

    # Capture the job id now (binding is active here) so the cancel check works
    # regardless of which thread run_transit_search ends up polling it from.
    _job_id = jobs.get_current_job()

    def _is_cancelled() -> bool:
        return jobs.is_cancelled(_job_id)

    social_server.post_social_message(
        f"Transit search for {dso_arg} [{filter_label}]: starting…"
    )

    from transit_search import transit as _ts
    try:
        entry = _ts.run_transit_search(
            dso_name=dso_arg,
            filter_name=filter_name,
            image_dir=image_dir,
            output_plot_path=out_path,
            progress_cb=_progress,
            cancel_cb=_is_cancelled,
        )
    except _ts.TransitCancelled:
        social_server.post_social_message(f"Transit [{dso_arg}/{filter_label}]: cancelled.")
        return
    except Exception as exc:
        _logger.exception("_transit_run: failed")
        social_server.post_social_message(f"Transit [{dso_arg}/{filter_label}]: failed — {exc}")
        return

    cands = entry.get("candidates", [])
    if cands:
        top = cands[0]
        loc = (f"RA {top['ra_deg']:.4f} Dec {top['dec_deg']:+.4f}"
               if top.get("ra_deg") is not None else f"({top['x']:.0f},{top['y']:.0f})")
        gmag = f" G={top['gaia_g_mag']:.1f}" if top.get("gaia_g_mag") is not None else ""
        depth_pct = top.get("transit_depth", 0.0) * 100
        dur_h = top.get("transit_duration_d", 0.0) * 24.0
        period = top.get("bls_period_d")
        period_str = f" P={period:.3f}d" if period else ""
        sig = top.get("significance") or {}
        conf = f"\n{_transit_confidence_text(sig)}" if sig else ""
        summary = (
            f"Transit [{dso_arg}/{filter_label}]: {entry['n_stars']} stars, "
            f"{entry['frame_count']} frames over {entry['baseline_days']:.1f}d. "
            f"Top: {loc}{gmag} depth={depth_pct:.2f}% dur={dur_h:.2f}h "
            f"score={top.get('score', 0):.1f}{period_str}.{conf}"
        )
    else:
        summary = (
            f"Transit [{dso_arg}/{filter_label}]: complete, no candidates above threshold."
        )

    if out_path.exists():
        social_server.post_social_message(summary, str(out_path))
    else:
        social_server.post_social_message(summary)

    # Annotated reference frame showing where the candidate is.
    field_img = entry.get("field_image")
    if field_img and os.path.exists(field_img):
        social_server.post_social_message("Candidate location (circled):", field_img)


def _describe_transient(dso: str, filt: str, entry: dict, top: dict,
                        n_total: int) -> str:
    """Two-sentence plain-language readout of the single best candidate: where it
    is, how strong it is, and what its shape/brightness metrics imply."""
    loc = (f"RA {top['ra_deg']:.4f} Dec {top['dec_deg']:+.4f}"
           if top.get("ra_deg") is not None else f"pixel ({top['x']:.0f}, {top['y']:.0f})")
    off = top.get("offset_from_nucleus_px")
    off_str = f", {off:.0f}px from the nucleus" if off is not None else ""

    # Catalogue identity: a named SIMBAD object or a nearby Gaia star both usually
    # mean the source is *known* (variable star, galaxy nucleus) — not a new SN.
    if top.get("simbad_name"):
        otype = f", {top['simbad_otype']}" if top.get("simbad_otype") else ""
        ident = f" — SIMBAD match: {top['simbad_name']}{otype}"
    elif top.get("gaia_source_id"):
        g = f", G={top['gaia_g_mag']:.1f}" if top.get("gaia_g_mag") is not None else ""
        sep = top.get("gaia_sep_arcsec")
        sep_str = f" {sep:.1f}\" away" if sep is not None else ""
        ident = f" — Gaia DR3 {top['gaia_source_id']}{g}{sep_str} (likely that star, not new)"
    elif top.get("ra_deg") is not None:
        ident = " — no SIMBAD/Gaia catalogue match"
    else:
        ident = ""

    # Clickable SIMBAD cone-search on the resolved position for a human to inspect.
    link = ""
    if top.get("ra_deg") is not None:
        link = (f" SIMBAD: https://simbad.u-strasbg.fr/simbad/sim-coo?"
                f"Coord={top['ra_deg']:.5f}%20{top['dec_deg']:+.5f}"
                f"&Radius=10&Radius.unit=arcsec")

    a, elong = top.get("a"), top.get("elongation")
    point_like = a is not None and elong is not None and a <= 1.3 and elong <= 1.4
    if elong is not None and elong <= 1.2 and a is not None and a <= 1.1:
        shape = "compact and round"
    elif point_like:
        shape = "compact"
    else:
        shape = "extended / irregular"

    tflux, sflux = top.get("template_flux"), top.get("science_flux")
    if tflux is not None and sflux is not None and tflux > 0 and sflux > 0:
        bright = f", ~{sflux / tflux:.0f}× brighter than the template"
    elif sflux is not None and (tflux is None or tflux <= 0):
        bright = ", newly appeared (no measurable template flux)"
    else:
        bright = ""

    known = bool(top.get("simbad_name")) or bool(top.get("gaia_source_id"))
    if known:
        verdict = ("it coincides with a catalogued object, so it is most likely that "
                   "known source rather than a supernova")
    elif point_like:
        verdict = "its profile is consistent with a genuine new point source, worth a review"
    else:
        verdict = ("its profile is extended, so it is more likely a subtraction residual "
                   "than a real source")

    shape_bits = []
    if a is not None:
        shape_bits.append(f"semi-major {a:.1f}px")
    if elong is not None:
        shape_bits.append(f"elongation {elong:.2f}")
    shape_metrics = f" ({', '.join(shape_bits)})" if shape_bits else ""

    others = f" (best of {n_total} candidates)" if n_total and n_total > 1 else ""
    return (
        f"Transient [{dso}/{filt}]: {entry['n_template_frames']} template + "
        f"{entry['n_science_frames']} science frames over {entry['baseline_days']:.1f}d. "
        f"Best candidate: {loc}, SNR {top['snr']:.1f}{off_str}{others}{ident}. "
        f"It looks {shape}{shape_metrics}{bright} — {verdict}.{link}"
    )


def transient_cmd(words: list[str], account: str) -> None:
    """Difference the newest night against prior nights to find new sources.

    Usage: transient <dso> <filter>   (alias: diff)

    Process-isolated (jobs.spawn_process) so the heavy differencing runs on its
    own core, in true parallel with a concurrent command.
    """
    jobs.spawn_process(_transient_run, args=(words,))


def _transient_run(words: list[str]) -> None:
    """Worker for transient_cmd / diff_cmd."""
    if len(words) < 4:
        social_server.post_social_message("Usage: transient <dso> <filter>")
        return

    # Differencing is per-filter, so the filter is required (unlike transit).
    filter_name = words[-1].strip()
    dso_arg = " ".join(words[2:-1]).strip()
    if not dso_arg or not filter_name:
        social_server.post_social_message("Usage: transient <dso> <filter>")
        return

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])
    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    scratch_dir = Path(os.path.join(_project_root, cfg["scratch"]["directory"]))
    out_path = scratch_dir / f"transient_{dso_arg.replace(' ', '_')}_{filter_name}.jpg"

    def _progress(msg: str) -> None:
        social_server.post_social_message(f"Transient [{dso_arg}/{filter_name}]: {msg}")

    # Capture the job id now (binding is active here) so the cancel check works
    # regardless of which thread run_transient_search polls it from.
    _job_id = jobs.get_current_job()

    def _is_cancelled() -> bool:
        return jobs.is_cancelled(_job_id)

    social_server.post_social_message(
        f"Transient search for {dso_arg} [{filter_name}]: starting…"
    )

    from transient_search import difference as _tr
    try:
        entry = _tr.run_transient_search(
            dso_name=dso_arg,
            filter_name=filter_name,
            image_dir=image_dir,
            output_plot_path=out_path,
            progress_cb=_progress,
            cancel_cb=_is_cancelled,
            top_n=1,  # present only the single best candidate
        )
    except _tr.TransientCancelled:
        social_server.post_social_message(f"Transient [{dso_arg}/{filter_name}]: cancelled.")
        return
    except Exception as exc:
        _logger.exception("_transient_run: failed")
        social_server.post_social_message(f"Transient [{dso_arg}/{filter_name}]: failed — {exc}")
        return

    cands = entry.get("candidates", [])
    survivors = [c for c in cands if not c.get("gaia_rejected")]
    n_total = entry.get("n_candidates", len(cands))
    if survivors:
        summary = _describe_transient(dso_arg, filter_name, entry, survivors[0], n_total)
    else:
        rej = len(cands) - len(survivors)
        extra = f" ({rej} matched known Gaia stars)" if rej else ""
        summary = (
            f"Transient [{dso_arg}/{filter_name}]: complete, no new sources above "
            f"threshold.{extra}"
        )

    if out_path.exists():
        social_server.post_social_message(summary, str(out_path))
    else:
        social_server.post_social_message(summary)


def _save_frame_stats_cache(cache_path: Path, cached_by_path: dict[str, dict]) -> None:
    """Write the frame_stats cache atomically, leaving the old file intact on error."""
    import json as _json
    tmp = cache_path.with_suffix(".tmp")
    try:
        with open(tmp, "w") as f:
            _json.dump(list(cached_by_path.values()), f, default=str, indent=2)
        tmp.replace(cache_path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass



def seen_cmd(words: list[str], account: str) -> None:
    """Post the nightly catalogue-stars-seen chart in a background thread."""
    jobs.spawn(_seen_run, args=(words, account))


def _seen_run(words: list[str], account: str) -> None:
    """Worker for seen_cmd.

    Usage:
        seen           -- last 5 nights
        seen <days>    -- that many nights, one row each, newest at the top

    One row per night: percent of catalogue stars (mag <= 5 in the sky
    camera's field) actually detected, through the night. Red shading is the
    rain detector's own signal -- spans where central-sky motion sat above
    its onset threshold -- darker where an alert was actually sent. Both
    series come from logs that already persist (sky_log.jsonl since 08-08,
    rain_log.jsonl since 08-10), so history is available from before this
    command existed.
    """
    days = 5
    extra = [w for w in (words[2:] if len(words) > 2 else []) if w]
    if extra:
        if not extra[0].isdigit() or not 1 <= int(extra[0]) <= 30:
            social_server.post_social_message(
                "Usage: seen [days]   (1..30, default 5)")
            return
        days = int(extra[0])
    try:
        from scripts import sky_transparency_report as tr
        out, note = tr.build_multi(days=days)
    except Exception as e:  # noqa: BLE001
        _logger.exception("seen: chart build failed")
        social_server.post_social_message(f"seen: chart failed - {e}")
        return
    if out is None:
        social_server.post_social_message(f"seen: {note}")
        return
    social_server.post_social_message(
        f"Catalogue stars seen, last {note} (yellow = motion above rain onset, red = alert sent, grey dots = distrusted counts)", out)


def image_stats_cmd(words: list[str], account: str) -> None:
    """Post per-frame FWHM/eccentricity graph in a background thread (non-blocking)."""
    jobs.spawn(_image_stats_run, args=(words, account))


def _image_stats_run(words: list[str], account: str) -> None:
    """Worker for image_stats_cmd.

    Usage:
        stats                — latest session for the DSO currently being imaged
        stats <dso>          — latest session for the named DSO
        stats <dso> all      — full multi-night history for the named DSO
        stats <dso> resky    — recompute only the sky brightness on cached frames
        stats <dso> rebuild  — discard the cache and re-analyse every frame

    By default only the most recent observing session is plotted (see
    imaging_artifacts.gather_dso_frames) so a single big night can't dominate
    the frame-count x-axis. A trailing "all" opts into the full history; the
    option tokens combine in any order (e.g. `stats sh2-92 all resky`).

    For each FITS file in scope the path is looked up in <dso_dir>/frame_stats.json.
    Cached entries are used as-is; only files missing from the cache are opened and
    analysed.  Newly analysed frames are written back to the cache so subsequent
    runs skip them too.

    Because entries are reused verbatim, a cache written before a change to the
    analysis code keeps the old numbers forever. "rebuild" is the blunt fix and
    re-runs star detection on everything, which is slow. "resky" is the cheap one:
    it re-reads just the four corner blocks to refresh the sky fields, which is
    what goes stale when the bias/dark pedestal calibration changes
    (see fits_processing/sky_pedestal.py).
    """
    import json as _json
    import warnings as _warnings
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from fits_processing import fitsfwhm
    from fits_processing import sky_brightness as sb

    _job_id = jobs.get_current_job()

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])
    arcsec_per_pixel = cfg["nina"]["arc_sec_per_pixel"]

    # Trailing option tokens, in any order:
    #   all      — full multi-night history (default: latest session only, so one
    #              big night can't dominate the frame-count x-axis)
    #   rebuild  — ignore the cache and re-analyse every frame from scratch
    #   resky    — keep cached FWHM/ecc/star counts, recompute only the sky fields
    # Anything left over is the DSO name.
    extra = list(words[2:])
    latest_session_only = True
    rebuild = False
    resky = False
    while extra and extra[-1].lower() in ("all", "rebuild", "resky"):
        tok = extra.pop().lower()
        if tok == "all":
            latest_session_only = False
        elif tok == "rebuild":
            rebuild = True
        else:
            resky = True
    dso_arg = " ".join(extra).strip() or None

    social_server.post_social_message("Stats: scanning for FITS files…")

    def _is_light(f: Path) -> bool:
        return f.parent.name.upper() == "LIGHT"

    def _find_dso_dir(fits_path: Path) -> Optional[Path]:
        d = fits_path.parent
        while d.parent != image_dir and d.parent != d:
            d = d.parent
        return d if d.parent == image_dir else None

    def _find_dso_dir_by_name(name: str) -> Optional[Path]:
        target = name.lower().replace(" ", "").replace("_", "")
        candidates = [
            d for d in image_dir.iterdir()
            if d.is_dir() and target in d.name.lower().replace(" ", "").replace("_", "")
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        # Multiple matches — pick the one with the most recent LIGHT frame
        def _latest(d: Path) -> float:
            try:
                return max(f.stat().st_mtime for f in d.rglob("*.fits") if _is_light(f))
            except ValueError:
                return 0.0
        return max(candidates, key=_latest)

    dso_dir: Optional[Path] = None

    if dso_arg:
        dso_dir = _find_dso_dir_by_name(dso_arg)
        if dso_dir is None:
            social_server.post_social_message(f"No image directory found for '{dso_arg}'")
            return
    else:
        all_fits = sorted(
            (f for f in image_dir.rglob("*.fits") if _is_light(f)),
            key=lambda f: f.stat().st_mtime,
        )
        if not all_fits:
            social_server.post_social_message("No LIGHT frames found")
            return
        dso_dir = _find_dso_dir(all_fits[-1])

    fits_files = sorted(
        (f for f in dso_dir.rglob("*.fits") if _is_light(f)),
        key=lambda f: f.stat().st_mtime,
    ) if dso_dir else []
    social_server.post_social_message(
        f"Stats for {dso_dir.name if dso_dir else '?'}: "
        f"{len(fits_files)} light frames found…"
    )

    if not fits_files:
        social_server.post_social_message("No LIGHT frames found for the requested period")
        return

    # ── Load existing cache (keyed by normalised path string) ──────────────
    cache_path: Optional[Path] = (dso_dir / "frame_stats.json") if dso_dir else None
    cached_by_path: dict[str, dict] = {}
    if cache_path and cache_path.exists() and not rebuild:
        try:
            with open(cache_path) as f:
                existing = _json.load(f)
            if isinstance(existing, list):
                for entry in existing:
                    if "path" in entry:
                        cached_by_path[str(Path(entry["path"]))] = entry
        except Exception:
            pass
    elif rebuild:
        social_server.post_social_message(
            "Rebuild: ignoring the cache, re-analysing every frame from scratch…"
        )

    # ── resky: refresh only the sky fields on cached entries ────────────────
    # Cheap compared to a full rebuild — reads the four corner blocks instead of
    # running star detection over the whole frame. Use this after changing the
    # pedestal calibration, which is what makes cached sky values stale.
    if resky and cached_by_path:
        from fits_processing import sky_pedestal as _sp
        from astropy.io import fits as _fits_r

        wanted = {str(f) for f in fits_files}
        targets = [e for p, e in cached_by_path.items() if p in wanted]
        social_server.post_social_message(
            f"Resky: recomputing sky brightness for {len(targets)} cached frames…"
        )

        def _refresh_sky(entry: dict) -> tuple[dict, bool]:
            try:
                lvl = _sp.corner_level(Path(entry["path"]))
                if lvl is None:
                    return entry, False
                h = _fits_r.getheader(entry["path"])
                exp = float(h.get("EXPTIME", h.get("EXPOSURE", 1.0)))
                ped = _sp.lookup(h.get("GAIN"), h.get("OFFSET"), h.get("CCD-TEMP"), exp)
                if ped is None:
                    entry["sky_adu_per_s"] = None
                    entry["pedestal_source"] = "uncalibrated"
                    return entry, False
                entry["sky_adu_per_s"] = round(
                    max(lvl - ped["pedestal_adu"], 0.0) / max(exp, 1e-6), 5
                )
                entry["pedestal_source"] = (
                    "extrapolated" if ped["extrapolated"] else "measured"
                )
                return entry, True
            except Exception:
                return entry, False

        n_ok = 0
        n_extrap = 0
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(targets)))) as pool:
            jobs.register_resource(_job_id, pool)
            try:
                for entry, ok in pool.map(_refresh_sky, targets):
                    jobs.raise_if_cancelled(_job_id)
                    cached_by_path[str(Path(entry["path"]))] = entry
                    n_ok += bool(ok)
                    n_extrap += entry.get("pedestal_source") == "extrapolated"
            finally:
                jobs.unregister_resource(_job_id, pool)

        if cache_path:
            _save_frame_stats_cache(cache_path, cached_by_path)
        msg = f"Resky: {n_ok}/{len(targets)} frames updated"
        if n_extrap:
            msg += (f" — {n_extrap} used an extrapolated pedestal "
                    "(no BIAS/DARK at that sensor temperature)")
        if n_ok < len(targets):
            msg += (f"; {len(targets) - n_ok} had no pedestal calibration — run "
                    "`python fits_processing/sky_pedestal.py --build`")
        social_server.post_social_message(msg)

    # ── Analyse only files not already in the cache ─────────────────────────
    def _analyse_fits(fits_path: Path) -> dict:
        from astropy.io import fits as _fits
        try:
            with _fits.open(fits_path) as hdul:
                hdr = hdul[0].header
            date_obs = hdr.get("DATE-OBS")
            try:
                obs_dt = datetime.fromisoformat(date_obs.rstrip("Z")) if date_obs else None
            except (ValueError, AttributeError):
                obs_dt = None
            if obs_dt is None:
                obs_dt = datetime.fromtimestamp(fits_path.stat().st_mtime)
            filter_name = str(hdr.get("FILTER", "Unknown")).strip()
            with _warnings.catch_warnings():
                _warnings.simplefilter("ignore")
                _, fwhm_arcsec, star_count, ecc = fitsfwhm.calculate_fwhm(
                    fits_path, arcsec_per_pixel=arcsec_per_pixel
                )
            # Need a minimum number of stars before the FWHM/ecc fit is
            # trustworthy; below the floor, fall back to the HFR header value.
            if star_count < 5:
                hfr = hdr.get("HFR")
                fwhm_arcsec = float(hfr) * 2.0 * arcsec_per_pixel if hfr else None
                ecc = None
            else:
                fwhm_arcsec = round(float(fwhm_arcsec), 3)
                ecc = round(float(ecc), 3)
            sky = sb.measure_sky(fits_path, arcsec_per_pixel=arcsec_per_pixel)
            return {
                "path":            str(fits_path),
                "time":            obs_dt.isoformat(),
                "filter":          filter_name,
                "fwhm_arcsec":     fwhm_arcsec,
                "eccentricity":    ecc,
                "star_count":      int(star_count),
                # 5 dp, not 2: pedestal-corrected sky runs ~0.00-0.05 ADU/s.
                "sky_adu_per_s":   round(sky["sky_adu_per_s"], 5)
                                   if sky and sky.get("sky_adu_per_s") is not None else None,
                "sky_mag_arcsec2": round(sky["sky_mag_arcsec2"], 2)
                                   if sky and sky.get("sky_mag_arcsec2") is not None else None,
                "pedestal_source": sky.get("pedestal_source") if sky else None,
            }
        except Exception as exc:
            _logger.warning("stats: could not analyse %s: %s", fits_path.name, exc)
            return {"path": str(fits_path), "time": "", "filter": "Unknown",
                    "fwhm_arcsec": None, "eccentricity": None, "star_count": 0,
                    "sky_adu_per_s": None, "sky_mag_arcsec2": None}

    need_analysis = [f for f in fits_files if str(f) not in cached_by_path]
    cached_count  = len(fits_files) - len(need_analysis)

    if need_analysis:
        social_server.post_social_message(
            f"{cached_count} cached, {len(need_analysis)} new — analysing…"
        )
        new_entries: list[dict] = [None] * len(need_analysis)
        max_workers = min(8, len(need_analysis))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            jobs.register_resource(_job_id, pool)
            try:
                future_map = {pool.submit(_analyse_fits, f): i for i, f in enumerate(need_analysis)}
                for fut in as_completed(future_map):
                    jobs.raise_if_cancelled(_job_id)
                    new_entries[future_map[fut]] = fut.result()
            finally:
                jobs.unregister_resource(_job_id, pool)

        # Merge new entries into the cache and save
        for entry in new_entries:
            cached_by_path[str(Path(entry["path"]))] = entry
        if cache_path:
            _save_frame_stats_cache(cache_path, cached_by_path)
    else:
        social_server.post_social_message(f"All {cached_count} frames served from cache")

    # Build the frame list via the shared helper (reconciled with disk + sorted,
    # latest session by default) so this tile and the eager imaging-card render
    # never diverge. `stats <dso> all` opts into the full multi-night history.
    from fits_processing import imaging_artifacts
    frames = imaging_artifacts.gather_dso_frames(
        dso_dir, latest_session_only=latest_session_only
    )

    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    scratch_dir = os.path.join(_project_root, cfg["scratch"]["directory"])
    output_path = Path(os.path.join(scratch_dir, "stats_plot.jpg"))

    plot_path, frames_with_stars = fitsfwhm.save_stats_plot_from_cache(frames, output_path)

    if frames_with_stars == 0:
        social_server.post_social_message(
            f"No stars detected in any of the {len(fits_files)} frames"
        )
        return

    social_server.post_social_message(
        f"FWHM & eccentricity — {frames_with_stars}/{len(fits_files)} frames",
        str(plot_path)
    )

    # Min / median / max summary, posted after the graph. FWHM/ecc skip frames
    # with no stars (those carry None); star count includes every frame.
    import statistics as _statistics

    def _mmm(values: list) -> Optional[tuple]:
        vals = [v for v in values if v is not None]
        if not vals:
            return None
        return min(vals), _statistics.median(vals), max(vals)

    # Build rows as (label, [min, median, max] formatted strings), then align
    # each numeric column to a common width so the slashes line up.
    rows: list[tuple[str, list[str]]] = []
    stars = _mmm([fr.get("star_count") for fr in frames])
    if stars:
        rows.append(("Stars", [f"{v:.0f}" for v in stars]))
    fwhm = _mmm([fr.get("fwhm_arcsec") for fr in frames])
    if fwhm:
        rows.append(("FWHM", [f"{v:.2f}\"" for v in fwhm]))
    ecc = _mmm([fr.get("eccentricity") for fr in frames])
    if ecc:
        rows.append(("Ecc", [f"{v:.3f}" for v in ecc]))

    if rows:
        label_w = max(len(label) for label, _ in rows)
        col_w = [max(len(row[i]) for _, row in rows) for i in range(3)]
        summary_lines = ["━━ Frame stats (min / median / max) ━━"]
        for label, values in rows:
            cols = " / ".join(v.rjust(col_w[i]) for i, v in enumerate(values))
            summary_lines.append(f"{label.ljust(label_w)} : {cols}")
        social_server.post_social_message("\n".join(summary_lines))


if __name__ == "__main__":
    announce_roof_movement("The roof will be opening in 5 Minutes")

def process_cmd(words: list[str], account: str) -> None:
    """Stack a DSO's filters and combine them into a colour image.

    Usage:
        process <dso> <recipe>                  — recipe is LRGB, HOO or SHO
        process <dso> <recipe> noflat           — bias+dark only, no flats
        process <dso> <recipe> reuse black=50   — re-render from cached channels

    Display options (all optional, any order):
        black=65    percentile of each channel sent to black; lower = brighter
        white=99    percentile taken as full white
        soft=0.025  asinh softening; smaller lifts the faint end harder
        mesh=4      background mesh boxes across the short axis; higher removes
                    gradients harder but eats large nebulosity
        scnr=0      average-neutral green removal, g = min(g, (r+b)/2), 0..1.
        gain=       palettes only (HOO/SHO/HSO). `gain=hubble` scales every
                    filter so its nebula level matches the strongest: the
                    classic Hubble palette, each channel on its own range,
                    which on an HII region tones Ha down 3-5x and turns the
                    true-ratio green into gold and blue. `gain=Ha:0.4` (or
                    Ha:0.4/O-III:1.5) is an explicit factor per filter.
        tone=       palettes only. `tone=hubble` is the finish on top of the
                    gain: green out (SCNR), yellow-greens pulled to gold, the
                    sky lifted to a quiet grey, and the gain's noise knee on,
                    so a filter whose nebula sits at its own noise (IC 405's
                    O-III) stays faint instead of painting the sky.
        deblur=40   deconvolution; 0 turns it off. With the default method
                    the number only switches it on: the luminance goes
                    through the learned deconvolver (nn/deblur_model, a
                    network trained on re-blurred stacks of this telescope,
                    kernel measured from the field's own stars, flux
                    conserved by construction) and the colour planes stay
                    as stacked, so the galaxy sharpens at every scale, the
                    stars tighten from 7.5 to ~4 px with 96-98 % of their
                    flux, and nothing rings. About a minute on the GPU.
        method=learned  the default since 2026-10-21. `starless` is the
                    earlier form (stars taken off every channel, RL for
                    deblur= iterations on what is left, stars put back as
                    imaged; 40 because galaxies need 40); `rl` deconvolves
                    the whole luminance, stars in, sharper stars but on a
                    denoised stack every bright one pays with a halo, moat
                    or ring. Both kept for comparison.
        dering=sky  what stops the rings. `sky` (default) lets a star's halo
                    drain to the local sky and no further; `input` holds
                    every pixel at or above its input, which leaves halos
                    standing under a brighter core.
        stars=none  `rgb` also stacks R, G and B onto the same reference and
                    gives the stars their RGB colour inside a star mask, the
                    palette's brightness kept; the nebula never sees the RGB.
                    For HOO/SHO/HSO, where palette stars have no natural
                    colour. Shoot 10-15 x 60 s per filter: colour lives in
                    unsaturated cores. Cached as STARS_R/G/B, so reuse works.
        wb=none     white balance: `stars` scales R and B so the median star in
                    the field is neutral (aperture photometry, local sky
                    annulus); G and L untouched. For LRGB/HALRGB -- never for
                    HOO/SHO, which are palettes.
                    Off by default. Right on LRGB, taste on SHO, and wrong on
                    HOO — there G and B are the same O-III data, so any amount
                    breaks G==B and shifts the teal toward blue
        nobg        skip background subtraction entirely
        scale=N     bin the output N-fold (quick look)
        reuse       skip stacking and re-render the cached channels — seconds
                    instead of ~20 minutes, which is the only sane way to tune
                    the options above
        auto        sweep the standard grid — black 45/55/65, white 99/99.5/99.9,
                    soft 0.025/0.05/0.1 — without enumerating it. Any axis you
                    give explicitly is left alone, so `auto black=55` sweeps the
                    other two around your black. Needs cached channels.

    Give any option a comma list and it sweeps: several sweeping options take
    the product, and the result is one labelled contact sheet to choose from.
    A stretch has no measurable right answer — it is a choice about what the
    image should say — so seeing the alternatives together beats arguing about
    one at a time.

        process abell2151 lrgb reuse black=45,55,65,75
        process sh2-92 hoo reuse black=55,65 mesh=3,6
        process sh2-92 hoo auto                     (27 variants, ~1 minute)
        process sh2-92 hoo auto black=55            (9, black pinned)

    Then re-run with the winning values (no comma) for the full-resolution
    render.

    Recipes:
        LRGB   R->red, G->green, B->blue, with L substituted as luminance
        HOO    Ha->red, O-III->green and blue
        SHO    S-II->red, Ha->green, O-III->blue   (the "Hubble" palette)

    Every filter is registered to one shared reference so the channels land on
    the same pixels, then combined on a shared brightness scale so the ratio
    between channels — which is the whole point of a palette — survives into
    the picture. Frames are bias/dark/flat calibrated, quality-gated and stacked
    sigma-clipped at full resolution; expect ~20 minutes on a few hundred frames.

    `noflat` is there because a flat from the wrong epoch can be worse than
    none — dust migrates and focus shifts, so flats shot months after the lights
    may stamp in a mote the data never had. Worth trying both ways when the only
    flats available come from a different run.

    Writes to <image_dir>/Iris/<dso>/ and names everything in its reply:
        process_<dso>_<recipe>.jpg           full resolution, no text
        process_<dso>_<recipe>_preview.jpg   2200 px, posted to the card
        process_<dso>_<recipe>_<chan>.fits   per-channel linear float32 ADU,
                                             the reference frame's WCS carried
                                             across (omitted if scale>1)
        process_<dso>_<recipe>_<chan>.jpg    per-channel mono, stretched on the
                                             composite's shared scale so a faint
                                             channel looks faint

    The FITS are the scientific product — calibrated, registered, sigma-clip
    combined, sky level restored — and are what to hand to PixInsight. `reuse`
    re-renders the JPEGs against the new stretch but leaves the FITS alone,
    since the pixels did not change.

    Process-isolated (jobs.spawn_process) like stack, for the same reason.
    """
    jobs.spawn_process(_process_run, args=(words,))


def _process_run(words: list[str]) -> None:
    _job_id = jobs.get_current_job()
    _cancel = jobs.cancel_cb_for(_job_id)

    # This module imports numpy and stacker per-function, not at module scope.
    import numpy as np
    from stacking import color_process, stacker

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])

    extra = [w for w in (words[2:] if len(words) > 2 else []) if w]

    # Display knobs as key=value, plus bare flags. The stretch is a second and
    # the stack is 17 minutes, so `reuse` re-renders from the cached channels.
    _FLAGS = {"noflat": ("use_flats", False), "no-flat": ("use_flats", False),
              "noflats": ("use_flats", False), "no-flats": ("use_flats", False),
              "nobg": ("subtract_background", False),
              "no-bg": ("subtract_background", False),
              "auto": ("auto", True),
              "reuse": ("reuse", True)}
    _KEYS = {"black": ("black_pct", float), "white": ("white_pct", float),
             "soft": ("softening", float), "mesh": ("mesh", int),
             "scnr": ("scnr", float), "scale": ("scale", int),
             "ha": ("ha_gain", float), "wb": ("white_balance", str),
             "stars": ("star_source", str), "deblur": ("deblur", int),
             "dering": ("dering", str), "method": ("method", str),
             "gain": ("palette_gain", str), "tone": ("tone", str)}
    opts = {"use_flats": True, "reuse": False}
    rest = []
    bad = []
    for w in extra:
        lw = w.lower()
        if lw in _FLAGS:
            k, v = _FLAGS[lw]; opts[k] = v; continue
        if "=" in lw:
            k, _, v = lw.partition("=")
            if k in _KEYS:
                name, cast = _KEYS[k]
                # A comma-separated value sweeps that option; several sweeping
                # options take the product. Cheap because the channels are
                # cached — the whole point of picking a stretch by eye is being
                # able to see the alternatives side by side.
                try:
                    vals = [cast(x) for x in v.split(",") if x != ""]
                except ValueError:
                    bad.append(w); continue
                if not vals:
                    bad.append(w); continue
                opts[name] = vals if len(vals) > 1 else vals[0]
                continue
            bad.append(w); continue
        rest.append(w)
    if bad:
        social_server.post_social_message(
            f"Unrecognised option(s): {', '.join(bad)}. "
            f"Known: {', '.join(sorted(_KEYS))}=value, "
            f"{', '.join(sorted(set(k for k in _FLAGS)))}")
        return
    extra = rest
    use_flats = opts.pop("use_flats")
    reuse = opts.pop("reuse")
    scale = opts.pop("scale", 1)

    # `auto` fills in the standard sweep grid for every axis the user did NOT
    # pin down, so `auto black=55` sweeps white and soft around a fixed black
    # rather than ignoring the black they asked for. Explicit always wins.
    if opts.pop("auto", False):
        for key, values in color_process.AUTO_SWEEP.items():
            opts.setdefault(key, list(values))
    recipe = None
    for i, w in enumerate(extra):
        if w.upper() in color_process.RECIPES:
            recipe = w.upper()
            extra = extra[:i] + extra[i + 1:]
            break
    dso_arg = " ".join(extra).strip()
    if not dso_arg or recipe is None:
        social_server.post_social_message(
            "Usage: process <dso> <recipe> [noflat], recipe one of "
            f"{', '.join(sorted(color_process.RECIPES))}  e.g. `process sh2-92 hoo`")
        return

    def _find_dso_dir_by_name(name: str) -> Optional[Path]:
        target = name.lower().replace(" ", "").replace("_", "")
        candidates = [d for d in image_dir.iterdir()
                      if d.is_dir()
                      and target in d.name.lower().replace(" ", "").replace("_", "")]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        def _latest(d: Path) -> float:
            try:
                return max(f.stat().st_mtime for f in d.rglob("*.fits"))
            except ValueError:
                return 0.0
        return max(candidates, key=_latest)

    dso_dir = _find_dso_dir_by_name(dso_arg)
    if dso_dir is None:
        social_server.post_social_message(f"No image directory found for '{dso_arg}'")
        return

    def _progress(msg: str) -> None:
        social_server.post_social_message(f"{dso_dir.name} {recipe}: {msg}")

    # What the user actually typed, so a log entry can be replayed verbatim.
    _cmd_text = " ".join(words[1:]) if len(words) > 1 else "process"
    _display_opts = color_process.effective_options(**opts)

    # Resolve where the output goes BEFORE the half-hour of stacking. A mistake
    # in this block used to surface only after the work was finished — an
    # undefined name here threw away a complete 33-minute abell2151 run — and
    # anything wrong with the destination is knowable up front.
    out_dir = stacker.results_dir(dso_dir.name)
    # Keep the no-flat render under its own name: the whole reason to run one is
    # to compare it against the flat-corrected version, and sharing a filename
    # would overwrite the thing being compared against.
    tag = recipe if use_flats else f"{recipe}_noflat"
    full_path = out_dir / f"process_{dso_dir.name}_{tag}.jpg"
    prev_path = out_dir / f"process_{dso_dir.name}_{tag}_preview.jpg"

    # Sweep mode: any option given a comma list renders the product as one
    # labelled contact sheet instead of a single image.
    grid = {k: v for k, v in opts.items() if isinstance(v, list)}
    if grid:
        cached = color_process.load_cached_channels(out_dir, dso_dir.name, tag)
        if cached is None:
            social_server.post_social_message(
                f"{dso_dir.name} {tag}: no cached channels — run "
                f"`process {dso_dir.name} {recipe}"
                f"{'' if use_flats else ' noflat'}` once first, then sweep. "
                f"Flat and no-flat channels are cached separately.")
            return
        fixed = {k: v for k, v in opts.items() if not isinstance(v, list)}
        n = 1
        for v in grid.values():
            n *= len(v)
        social_server.post_social_message(
            f"{dso_dir.name} {recipe}: rendering {n} variants from cached channels…")
        try:
            sheet, combos = color_process.sweep(
                cached, grid | {k: [v] for k, v in fixed.items()},
                progress_cb=_progress)
        except jobs.Cancelled:
            raise
        except Exception as exc:
            _logger.exception("process sweep failed")
            social_server.post_social_message(f"{dso_dir.name} {recipe}: sweep failed — {exc}")
            return
        # tag, not recipe: every other output distinguishes flat from no-flat,
        # and a sweep sheet that did not would overwrite its counterpart.
        sheet_path = out_dir / f"process_{dso_dir.name}_{tag}_sweep.jpg"
        color_process.save_sheet(sheet, sheet_path)
        lines = [f"{dso_dir.name} — {recipe} sweep, {len(combos)} variants:"]
        for i, c in enumerate(combos, 1):
            args = " ".join(f"{k.replace('_pct','').replace('softening','soft')}={v}"
                            for k, v in c.items())
            lines.append(f"  {i}. {args}")
        color_process.record_render(out_dir, {
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "command": _cmd_text, "kind": "sweep", "recipe": recipe, "tag": tag,
            "flats": use_flats, "file": sheet_path.name, "variants": combos,
        })
        lines.append(f"Pick one and run: process {dso_dir.name} {recipe} reuse <its options>")
        lines.append(f"Saved: {sheet_path}")
        social_server.post_social_message("\n".join(lines), str(sheet_path))
        return

    social_server.post_social_message(
        f"Processing {dso_dir.name} as {recipe} at full resolution"
        f"{'' if use_flats else ' (no flats)'} — "
        f"this takes a while on a few hundred frames.")
    _t0 = time.perf_counter()
    try:
        rgb, info = color_process.process_dso(
            dso_dir, recipe, progress_cb=_progress, cancel_cb=_cancel,
            use_flats=use_flats, scale=scale, cache_dir=out_dir, reuse=reuse,
            products_dir=out_dir, **opts)
    except jobs.Cancelled:
        raise
    except Exception as exc:
        _logger.exception("process %s %s failed", dso_dir.name, recipe)
        social_server.post_social_message(f"{dso_dir.name} {recipe}: failed — {exc}")
        return

    # The channel stacks are cached by process_dso, which is both the salvage
    # path and what makes `reuse` fast — no need for a separate RGB dump.
    color_process.save_rgb(rgb, full_path)
    color_process.save_rgb(rgb, prev_path, max_px=2200)

    # These filenames are keyed on dso+recipe+flats only, so this render just
    # replaced whatever was there. Record what made it.
    color_process.record_render(out_dir, {
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "command": _cmd_text, "kind": "render", "recipe": recipe, "tag": tag,
        "flats": use_flats, "reused": bool(info.get("reused")), "scale": scale,
        "options": _display_opts,
        "files": {"full": full_path.name, "preview": prev_path.name,
                  "fits": [p.name for p in (info.get("fits") or [])],
                  "channels": [p.name for p in (info.get("channel_jpgs") or [])]},
        "frames": info.get("frames") or {},
        "channels": info.get("channels") or {},
        "reference": info.get("reference"),
        "seconds": round(time.perf_counter() - _t0, 1),
        **((reuse and color_process.sweep_link(out_dir, tag, opts)) or {}),
    })

    chans = "  ".join(f"{c}={info['channels'][c]}" for c in ("R", "G", "B", "L")
                      if c in info["channels"])
    frames = "  ".join(f"{f}:{n}" for f, n in sorted(info["frames"].items()))
    h, w = info["shape"]
    social_server.post_social_message(
        f"{dso_dir.name} — {recipe}"
        f"{'' if info.get('flats', True) else '  (no flats)'}   {chans}\n"
        f"frames stacked: {frames}   ({time.perf_counter() - _t0:.0f}s)\n"
        f"shared reference: {info['reference']}\n"
        f"stretch: {color_process.describe_options(_display_opts, scale)}\n"
        f"Saved:\n  {full_path}  ({w}x{h}, no text)\n  {prev_path}  (preview)"
        + _channel_products_note(info),
        str(prev_path),
    )


def _channel_products_note(info: dict) -> str:
    """Name the per-channel exports in the reply, or say why there are none."""
    lines = []
    fits_paths = info.get("fits") or []
    jpgs = info.get("channel_jpgs") or []
    if fits_paths:
        lines.append(f"  {len(fits_paths)} channel FITS (linear ADU, WCS carried): "
                     + ", ".join(p.name for p in fits_paths))
    elif info.get("reused"):
        lines.append("  channel FITS unchanged from the original stack")
    if jpgs:
        lines.append(f"  {len(jpgs)} channel JPEGs on the composite's scale: "
                     + ", ".join(p.name for p in jpgs))
    return ("\n" + "\n".join(lines)) if lines else ""



def movie_cmd(words: list[str], account: str) -> None:
    """A looping movie of a target being stacked deeper.

    Usage:
        movie <dso> <recipe> <n>                — n frames, LRGB / HALRGB / HOO / SHO / HSO
        movie <dso> <recipe> <n> noflat
        movie <dso> <recipe> <n> width=1280 hold=3 black=50 soft=0.01
        movie <dso> <recipe> <n> inset=off | inset=600 | inset=4800,3200,480

    The field is shown reduced, and reducing 9576 px to 1920 averages 16
    pixels into one — a 4x noise cut before any stacking, enough to hide the
    effect entirely. So a 480 px patch rides through registration at native
    resolution and is shown at 2x in the corner, where the noise is plain and
    shrinks frame by frame. By default it lands on faint extended signal (the
    75th-percentile block by median brightness), not the bright centre where
    noise hides. inset=x,y,size places it, in reference-frame pixels;
    inset=off drops it.

    Frame k of n is stacked from the first k/n of each filter's subs in the
    order they were taken, so `movie ngc7380 hso 8` on 80 subs shows 10, 20,
    … 80. Each frame holds about five seconds, crossfades to the next, and the
    footer counts the subs on screen; the last crossfades back to the first so
    it loops cleanly. One registration onto one shared reference, one stretch
    taken from the full stack — so the only thing that changes between frames
    is the noise, which is the point.

    The product is an H.264 MP4 that plays in any browser <video> tag, posted
    to the card as an inline player with a download link, plus a poster JPEG
    of the last frame. Both go to <image_dir>/Iris/<dso>/.

    Process-isolated (jobs.spawn_process) like stack and process.
    """
    jobs.spawn_process(_movie_run, args=(words,))


def _movie_run(words: list[str]) -> None:
    _job_id = jobs.get_current_job()
    _cancel = jobs.cancel_cb_for(_job_id)

    from stacking import color_process, movie, stacker

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])
    extra = [w for w in (words[1:] if len(words) > 1 else []) if w]

    _FLAGS = {"noflat": ("use_flats", False), "no-flat": ("use_flats", False),
              "noflats": ("use_flats", False), "no-flats": ("use_flats", False),
              "nobg": ("subtract_background", False), "no-bg": ("subtract_background", False)}
    _KEYS = {"black": ("black_pct", float), "white": ("white_pct", float),
             "soft": ("softening", float), "mesh": ("mesh", int),
             "scnr": ("scnr", float), "ha": ("ha_gain", float),
             "width": ("width", int), "hold": ("hold_s", float),
             "inset": ("inset", str)}
    opts: dict = {"use_flats": True}
    rest, bad = [], []
    for w in extra:
        lw = w.lower()
        if lw in _FLAGS:
            k, v = _FLAGS[lw]; opts[k] = v; continue
        if "=" in lw:
            k, _, v = lw.partition("=")
            if k in _KEYS:
                name, cast = _KEYS[k]
                try:
                    opts[name] = cast(v)
                except ValueError:
                    bad.append(w)
                continue
            bad.append(w); continue
        rest.append(w)
    if bad:
        social_server.post_social_message(
            f"Unrecognised option(s): {', '.join(bad)}. "
            f"Known: {', '.join(sorted(_KEYS))}=value, {', '.join(sorted(_FLAGS))}")
        return

    recipe, steps = None, None
    for w in list(rest):
        if recipe is None and w.upper() in color_process.RECIPES:
            recipe = w.upper(); rest.remove(w)
        elif steps is None and w.isdigit():
            steps = int(w); rest.remove(w)
    dso_arg = " ".join(rest).strip()
    if not dso_arg or recipe is None or steps is None:
        social_server.post_social_message(
            "Usage: movie <dso> <recipe> <n>  — recipe one of "
            f"{', '.join(sorted(color_process.RECIPES))}, n frames (2 or more). "
            "e.g. `movie ngc7380 hso 8`")
        return
    if steps < 2 or steps > 60:
        social_server.post_social_message("n must be between 2 and 60 frames.")
        return

    dso_dir = movie.find_dso_dir(image_dir, dso_arg)
    if dso_dir is None:
        social_server.post_social_message(f"No image directory found for '{dso_arg}'")
        return

    use_flats = opts.pop("use_flats")
    width = opts.pop("width", movie.WIDTH)
    hold_s = opts.pop("hold_s", movie.HOLD_SECONDS)
    inset_arg = str(opts.pop("inset", "on")).lower()
    inset: object = True
    try:
        if inset_arg in ("off", "no", "none", "0"):
            inset = False
        elif "," in inset_arg:
            inset = tuple(int(v) for v in inset_arg.split(","))
        elif inset_arg != "on":
            inset = int(inset_arg)
    except ValueError:
        social_server.post_social_message("inset must be off, a size in px, or x,y,size")
        return
    out_dir = stacker.results_dir(dso_dir.name)
    tag = recipe if use_flats else f"{recipe}_noflat"
    out_path = out_dir / f"movie_{dso_dir.name}_{tag}_{steps}.mp4"

    def _progress(msg: str) -> None:
        social_server.post_social_message(f"{dso_dir.name} {recipe} movie: {msg}")

    social_server.post_social_message(
        f"Building a {steps}-frame stacking movie of {dso_dir.name} as {recipe}"
        f"{'' if use_flats else ' (no flats)'} — one registration pass, then "
        f"{steps} combines; expect several minutes on a few hundred frames.")
    _t0 = time.perf_counter()
    try:
        path, info = movie.make_stacking_movie(
            dso_dir, recipe, steps, out_path, use_flats=use_flats, width=width,
            hold_s=hold_s, inset=inset, progress_cb=_progress, cancel_cb=_cancel, **opts)
    except jobs.Cancelled:
        raise
    except Exception as exc:
        _logger.exception("movie %s %s failed", dso_dir.name, recipe)
        social_server.post_social_message(f"{dso_dir.name} {recipe} movie: failed — {exc}")
        return

    frames = "  ".join(f"{f}:{n}" for f, n in sorted(info["frames"].items()))
    depths = " → ".join(str(sum(c.values())) for c in info["plan"])
    w_, h_ = info["size"]
    social_server.post_social_message(
        f"{dso_dir.name} — {recipe} stacking movie, {steps} frames"
        f"{'' if use_flats else '  (no flats)'}\n"
        f"subs per frame: {depths}   (per filter at full depth: {frames})\n"
        f"shared reference: {info['reference']}   stretch from the full stack\n"
        f"{w_}x{h_}, {info['seconds']:.0f} s loop, {info['bytes'] / 1e6:.1f} MB, "
        f"{time.perf_counter() - _t0:.0f}s\n"
        f"Saved:\n  {path}\n  {info['poster']}  (poster)",
        video=str(path),
    )


def skysolve_cmd(words: list[str], account: str) -> None:
    """Re-solve the all-sky camera's plate solution after it has been moved.

    Usage:
        skysolve            — capture a frame, blind-solve, save if it verifies
        skysolve check      — verify the stored solution, change nothing

    The camera is normally bolted down and solved once. When it is physically
    disturbed -- taken down to read its memory card, knocked, refocused -- the
    stored geometry stops describing it, and everything built on that geometry
    goes with it: the compass headings drawn on the published frame, which
    region of the frame the star statistics are measured in, and limiting
    magnitude, which needs to know which catalogue stars should have been
    visible.

    Needs real darkness and real stars: a blind solve has nothing to match
    against otherwise. Run it on a clear night.

    Safe by construction. The new solution is only saved if it verifies better
    than the stored one, and the old file is kept alongside it, because a bad
    solve that silently replaced a good one would be worse than no solve at all.
    """
    jobs.spawn_process(_skysolve_run, args=(words,))


def _skysolve_run(words: list[str]) -> None:
    import shutil
    from datetime import datetime, timezone

    from iris_astronomy import sun
    from sentry import plate_solve, sky_annotate, sky_camera, star_count

    post = social_server.post_social_message
    args = [w.lower() for w in words[1:]] if len(words) > 1 else []
    check_only = "check" in args

    post("Capturing a frame from the sky camera...")
    frame = sky_camera.capture()
    if frame is None:
        post("Sky camera did not return a frame. Is it powered and on the network?")
        return

    when = plate_solve.frame_time(frame)
    night, alt = sun.is_night(when)
    if not night:
        post("Sun is at %.1f deg -- too bright to solve. Run this when stars are "
             "out (sun below -10 deg)." % alt)
        return

    res = star_count.count_stars(frame)
    post("%d point sources, purity %.0f%%, sun %.1f deg."
         % (res["stars"], 100 * res["purity"], alt))
    if not res["trustworthy"]:
        post("This frame is not trustworthy -- %d of %d detections are false by "
             "the negative-image control, which is what cloud or rain looks like. "
             "A solve from it would be matching noise. Try again on a clear night."
             % (res["false_positives"], res["stars"]))
        return
    if res["stars"] < 25:
        post("Only %d stars. A blind solve needs a decent field; wait for it to "
             "get properly dark or for the sky to clear." % res["stars"])
        return

    old = plate_solve.load()
    if old is not None:
        v = plate_solve.verify(old, frame, when, res["_stars"])
        share = v["matches"] / max(res["stars"], 1)
        post("Stored solution on this frame: %d matches (%.0f%% of detections), "
             "residual %s px." % (v["matches"], 100 * share, v["residual_px"]))
        if check_only:
            post("Looks like it still fits." if v["matches"] >= 6 and share >= 0.08
                 else "That no longer fits -- run `skysolve` to re-solve.")
            return
    elif check_only:
        post("No stored solution to check.")
        return

    post("Blind-solving. This takes a few minutes -- every pairing of the "
         "brightest detections against the brightest catalogue stars.")
    sol = plate_solve.solve(frame, when, res["_stars"])
    if sol is None:
        post("No solution found. Nothing was changed.")
        return

    named = plate_solve.named_identifications(sol, when, res["_stars"])
    post("Solved: %d matches, residual %s px, axis alt %.1f deg az %.1f deg, "
         "FOV %.0f deg diagonal."
         % (sol["matches"], sol["residual_px"], sol["axis_alt_deg"],
            sol["axis_az_deg"], sol["fov_diag_deg"]))

    # The check that matters more than the residual: a correct solve names one
    # contiguous patch of sky, a coincidence names stars scattered everywhere.
    if named:
        post("Named stars identified (%d): %s"
             % (len(named), ", ".join("%s V=%.1f" % (n[0], n[1]) for n in named[:8])))
    else:
        post("WARNING: the solve named no catalogue stars. Treat it with suspicion.")

    if old is not None:
        oldv = plate_solve.verify(old, frame, when, res["_stars"])
        if sol["matches"] < oldv["matches"]:
            post("The new solve matches FEWER stars than the stored one (%d vs %d). "
                 "Keeping the stored solution and changing nothing."
                 % (sol["matches"], oldv["matches"]))
            return
        moved = abs(sol["axis_alt_deg"] - old.get("axis_alt_deg", sol["axis_alt_deg"]))
        movedz = abs(sol["axis_az_deg"] - old.get("axis_az_deg", sol["axis_az_deg"]))
        post("Axis moved %.2f deg in altitude, %.2f deg in azimuth from the stored "
             "solution." % (moved, (movedz + 180) % 360 - 180 if movedz > 180 else movedz))
        try:
            root = Path(plate_solve._root())
            src = root / plate_solve.SOLUTION
            if src.exists():
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                bak = src.with_name(src.stem + "_" + stamp + ".json")
                shutil.copy2(src, bak)
                post("Previous solution kept as %s" % bak.name)
        except Exception as exc:
            post("Could not back up the old solution (%s) -- not saving."
                 % type(exc).__name__)
            return

    plate_solve.save(sol)
    post("Saved. Compass headings and the measured-region outline will be "
         "correct on the next capture, and limiting magnitude resumes.")

    try:
        out = Path(plate_solve._root()) / "iris_astronomy" / "scratch" / "skysolve.jpg"
        out.parent.mkdir(parents=True, exist_ok=True)
        if sky_annotate.annotate(frame, out, sol) is not None:
            post("Compass headings from the new solve", image=str(out))
    except Exception:
        pass


def keep_cmd(words: list[str], account: str) -> None:
    """Mark a target's latest render (or publish) as the stretch the owner kept.

    Usage:
        keep <dso>              the latest render or publish of any recipe
        keep <dso> <recipe>     the latest of that recipe

    Stamps "kept" on that entry in Iris/<dso>/process_log.json. Those entries
    are the labels the automatic stretch is scored against
    (docs/AUTO_STRETCH_PLAN.md); without them, "the one I liked" can only be
    guessed from timestamps.
    """
    from stacking import color_process, stacker

    tokens = list(words[2:])
    recipe = None
    if tokens and tokens[-1].upper() in color_process.RECIPES:
        recipe = tokens.pop().upper()
    dso_arg = " ".join(tokens).strip()
    if not dso_arg:
        social_server.post_social_message("Usage: keep <dso> [recipe]   e.g. `keep ngc6946 halrgb`")
        return
    image_dir = Path(config.data()["nina"]["image_dir"])
    target = dso_arg.lower().replace(" ", "").replace("_", "")
    candidates = [d for d in image_dir.iterdir() if d.is_dir()
                  and target in d.name.lower().replace(" ", "").replace("_", "")]
    if not candidates:
        social_server.post_social_message(f"No image directory found for '{dso_arg}'")
        return
    dso_dir = max(candidates, key=lambda d: d.stat().st_mtime)
    e = color_process.mark_kept(stacker.results_dir(dso_dir.name), recipe)
    if e is None:
        social_server.post_social_message(
            f"{dso_dir.name}: no render{' of ' + recipe if recipe else ''} on record to keep")
        return
    opts = e.get("options") or e.get("settings") or {}
    shown = color_process.describe_options(color_process.effective_options(**opts)) \
        if e.get("kind") == "render" and opts else \
        "  ".join(f"{k}={v}" for k, v in sorted(opts.items()))
    social_server.post_social_message(
        f"{dso_dir.name}: kept the {e.get('kind')} of {e.get('time')} "
        f"({e.get('tag') or e.get('recipe')}, {shown})")


def publish_cmd(words: list[str], account: str) -> None:
    """Render one sweep variant at full resolution and publish it.

    Usage:
        publish <dso> <id> [crop]

    *id* is the number printed on a sweep panel by `process <dso> <recipe>
    auto` — the whole point of that number is to be typed back here. *crop* is
    how much of the frame to keep, centred: 0.75 or 75 both mean the central
    75% of width and height. Omitted means the full frame.

    Writes two files beside the target's other products:
        publish_<dso>_<tag>_<id>[_crop##].png   full resolution, lossless
        publish_<dso>_<tag>_<id>[_crop##].jpg   downscaled for sharing

    The settings come from the sweep's own record in process_log.json rather
    than being re-derived from AUTO_SWEEP. Re-deriving would silently drift the
    moment that grid changed, and would be wrong for a sweep that pinned an
    axis (`auto black=55`), where the grid is not the standard one. The log is
    what the numbered sheet was actually built from.

    The sweep renders binned 4x for speed, so this is a genuine re-render from
    the cached channels at native resolution, not an upscale of a panel.
    """
    if not is_super_user(account):
        social_server.post_social_message("publish is a super-user command")
        return
    # Imported here, as every other command in this module does: the stacking
    # package pulls in astropy and scipy, and paying that at import time would
    # slow every webchat start for a command that is rarely used.
    from stacking import color_process, stacker

    # words[2:], not words[1:]: the dispatcher hands the handler the whole
    # sentence, so words[0] is the "@iris" mention and words[1] is "publish"
    # itself. Slicing from 1 left the command word in the DSO name and every
    # invocation died on "No image directory found for 'publish ic1396'".
    #
    # This survived its own test because the test called publish_cmd directly
    # with a hand-built ['publish', 'bubble', '19', '.75'] -- which has the
    # mention missing, so words[1:] happened to be right. Every sibling command
    # in this module uses words[2:].
    tokens = list(words[2:])
    if not tokens:
        social_server.post_social_message(
            "Usage: publish <dso> <id> [crop]   e.g. `publish bubble 19 .75`")
        return

    # Parse from the RIGHT: a DSO name can be several words, and some contain
    # digits (ngc7635, sh2-92), so taking numbers off the front would maul them.
    def _num(tok):
        try:
            return float(tok)
        except ValueError:
            return None

    trailing = []
    while tokens and _num(tokens[-1]) is not None and len(trailing) < 2:
        trailing.insert(0, _num(tokens.pop()))
    if not trailing:
        social_server.post_social_message(
            "publish needs the panel number, e.g. `publish bubble 19 .75`")
        return
    panel_id = int(trailing[0])
    crop = trailing[1] if len(trailing) > 1 else 1.0
    # Accept 75 and 0.75 as the same thing; nobody should have to remember which.
    if crop > 1.0:
        crop /= 100.0
    if not 0.0 < crop <= 1.0:
        social_server.post_social_message(f"crop must be between 0 and 1 (got {crop})")
        return
    dso_arg = " ".join(tokens).strip()
    if not dso_arg:
        social_server.post_social_message(
            "publish needs a DSO, e.g. `publish bubble 19 .75`")
        return

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])
    target = dso_arg.lower().replace(" ", "").replace("_", "")
    candidates = [d for d in image_dir.iterdir() if d.is_dir()
                  and target in d.name.lower().replace(" ", "").replace("_", "")]
    if not candidates:
        social_server.post_social_message(f"No image directory found for '{dso_arg}'")
        return
    dso_dir = max(candidates, key=lambda d: d.stat().st_mtime)
    out_dir = stacker.results_dir(dso_dir.name)

    entry = color_process.latest_sweep(out_dir)
    if entry is None:
        social_server.post_social_message(
            f"{dso_dir.name}: no sweep on record — run "
            f"`process {dso_dir.name} <recipe> auto` first, then publish a panel")
        return
    variants = entry.get("variants") or []
    if not 1 <= panel_id <= len(variants):
        social_server.post_social_message(
            f"{dso_dir.name}: panel {panel_id} is not in the last sweep "
            f"(1..{len(variants)}, run {entry.get('time', '?')})")
        return
    combo = variants[panel_id - 1]
    tag = entry.get("tag") or entry.get("recipe")

    cached = color_process.load_cached_channels(out_dir, dso_dir.name, tag)
    if cached is None:
        social_server.post_social_message(
            f"{dso_dir.name} {tag}: cached channels are gone — re-run "
            f"`process {dso_dir.name} {entry.get('recipe')}` to rebuild them")
        return

    shown = "  ".join(f"{k.replace('_pct', '').replace('softening', 'soft')}={v}"
                      for k, v in sorted(combo.items()))
    social_server.post_social_message(
        f"{dso_dir.name} {tag}: publishing panel #{panel_id} ({shown})"
        + (f", cropped to {crop:.0%}" if crop < 1.0 else " at full frame")
        + " — rendering at native resolution…")

    try:
        rgb = color_process.compose(cached, **combo)
    except Exception as exc:
        _logger.exception("publish compose failed")
        social_server.post_social_message(f"{dso_dir.name}: publish failed — {exc}")
        return

    if crop < 1.0:
        h, w = rgb.shape[:2]
        ch, cw = int(round(h * crop)), int(round(w * crop))
        y0, x0 = (h - ch) // 2, (w - cw) // 2
        rgb = rgb[y0:y0 + ch, x0:x0 + cw]

    suffix = f"_crop{int(round(crop * 100))}" if crop < 1.0 else ""
    stem = f"publish_{dso_dir.name}_{tag}_{panel_id}{suffix}"
    png_path = out_dir / f"{stem}.png"
    jpg_path = out_dir / f"{stem}.jpg"
    try:
        color_process.save_rgb(rgb, png_path)
        color_process.save_rgb(rgb, jpg_path, max_px=color_process.CHANNEL_JPG_MAX_PX)
    except Exception as exc:
        _logger.exception("publish save failed")
        social_server.post_social_message(f"{dso_dir.name}: could not save — {exc}")
        return

    color_process.record_render(out_dir, {
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "command": " ".join(words), "kind": "publish", "recipe": entry.get("recipe"),
        "tag": tag, "panel": panel_id, "crop": crop, "settings": combo,
        "from_sweep": {"time": entry.get("time"), "file": entry.get("file")},
        "file": jpg_path.name, "png": png_path.name,
    })

    h, w = rgb.shape[:2]
    social_server.post_social_message(
        f"{dso_dir.name} — {tag} panel #{panel_id} ({shown})\n"
        f"  {w}x{h} px"
        + (f", cropped to {crop:.0%} of the frame" if crop < 1.0 else ", full frame")
        + f"\n  PNG: {png_path}  ({png_path.stat().st_size / 1e6:.1f} MB)"
        + f"\n  JPG: {jpg_path}  ({jpg_path.stat().st_size / 1e6:.1f} MB)",
        str(jpg_path))


def purge_cmd(words: list[str], account: str) -> None:
    """Delete superseded flat frames, keeping the newest sets per filter.

    Usage:
        purge            — dry run: list what would be deleted
        purge go         — actually delete
        purge keep N [go] — keep the newest N sets per filter instead of
                           cfg["disk"]["flat_keep_sets"] (3)
        purge bad        — dry run: rejected frames (`bad`) marked > 30 days ago
        purge bad go     — actually delete them
        purge lights [dso] [go] — raw lights idle 90+ days (14+ for a completed
                           target) whose SHA-256 matches
                           the Spark's copy (utils/light_archive); dry run
                           unless go

    Flats accumulate fast: 20 frames per filter per night at 122 MB each is
    2.45 GB a night for two filters, and this observatory has ~1000 of them.
    They are also highly redundant — masters built from 2026-07-14 and
    2026-07-31 agreed to 0.2-0.3% RMS, so the optical train had not moved and
    every set but the newest was contributing noise reduction at best.
    The stacker combines every flat on disk per filter with no date matching,
    so a bad newest session would have nothing to fall back on if only one
    set were kept: the default keeps the newest three (2026-10-23).

    Dry run by default. This is the only command that deletes data outright
    (`bad` renames), so it will not act without `go`.

    `purge bad` (2026-10-11) is the same for frames `bad` rejected: 164 of
    them held 20 GB that day. Only frames marked more than
    cfg["disk"]["bad_keep_days"] (30) ago, so there is time to look and
    `dab` them back first.
    """
    if len(words) > 2 and words[2].lower() == "bad":
        jobs.spawn(_purge_bad_run, args=(words,))
        return
    if len(words) > 2 and words[2].lower() == "lights":
        jobs.spawn(_purge_lights_run, args=(words,))
        return
    jobs.spawn(_purge_run, args=(words,))


def _purge_lights_run(words: list[str]) -> None:
    """`purge lights [dso] [go]`: raw light frames the Spark provably holds.

    utils/light_archive: a frame goes only when the Spark's manifest has the
    same SHA-256 and its target has been idle disk.light_keep_days (90), or
    disk.light_keep_days_completed (14) once the queue says completed. Dry
    run unless `go`; unverified frames are never touched. First run on a
    target hashes its frames here (cached afterwards), so it can take minutes.
    """
    _job_id = jobs.get_current_job()
    from utils import light_archive

    cfg = config.data()
    rest = [w for w in words[3:] if w]
    go = any(w.lower() == "go" for w in rest)
    names = [w for w in rest if w.lower() != "go"]
    only = names[0] if names else None
    social_server.post_social_message(
        "Checking light frames against the Spark's copy%s (first run hashes them; may take minutes)..."
        % (" for " + only if only else ""))
    p, keep = light_archive.survey(cfg, only=only, progress=social_server.post_social_message)
    done_keep = float((cfg.get("disk") or {}).get(
        "light_keep_days_completed", light_archive.COMPLETED_KEEP_DAYS))
    if go and p["deletable"] and not p["refused"]:
        n, freed, failed = light_archive.delete(p["deletable"], Path(cfg["nina"]["image_dir"]))
        msg = light_archive.describe(p, keep, go=True, completed_keep_days=done_keep)
        msg += "\nRemoved %d frames, %.1f GB; logged to local/%s." % (
            n, freed / 1e9, light_archive.PURGE_LOG_NAME)
        if failed:
            msg += "\n%d could not be removed, e.g. %s: %s" % (len(failed), failed[0][0], failed[0][1])
        social_server.post_social_message(msg)
        return
    social_server.post_social_message(
        light_archive.describe(p, keep, go=False, completed_keep_days=done_keep))


def _purge_bad_run(words: list[str]) -> None:
    _job_id = jobs.get_current_job()
    from utils import disk_space

    cfg = config.data()
    image_dir = Path(cfg["nina"]["image_dir"])
    keep = disk_space.bad_keep_days(cfg)
    do_delete = any(w.lower() == "go" for w in words[3:])
    stale = disk_space.stale_bad_frames(image_dir, keep)
    if not stale:
        social_server.post_social_message(
            f"No rejected frames marked more than {keep:.0f} days ago under {image_dir.name}.")
        return

    per_dso: dict[str, list] = {}
    for p, size in stale:
        try:
            dso = p.relative_to(image_dir).parts[0]
        except ValueError:
            dso = p.parent.parent.name
        per_dso.setdefault(dso, []).append(size)
    freed = sum(size for _p, size in stale) / 1e9
    lines = [f"Rejected frames (renamed .bad) marked more than {keep:.0f} days ago: "
             f"{len(stale)} frames, {freed:.1f} GB"]
    lines += [f"  {dso}: {len(sizes)} frame(s), {sum(sizes) / 1e9:.1f} GB"
              for dso, sizes in sorted(per_dso.items())]
    if not do_delete:
        lines.append("Re-run as `purge bad go` to delete them. Irreversible: "
                     "`dab <dso> go` restores any you want to keep, until then.")
        social_server.post_social_message("\n".join(lines))
        return

    removed, failed = 0, []
    for p, _size in stale:
        jobs.raise_if_cancelled(_job_id)
        try:
            p.unlink()
            removed += 1
        except Exception as exc:
            failed.append((p, str(exc)))
    lines.append(f"Deleted {removed}/{len(stale)}, freed about {freed:.1f} GB")
    if failed:
        lines.append(f"{len(failed)} could not be deleted, e.g. {failed[0][0].name}: {failed[0][1]}")
    _logger.info("purge bad: deleted %d/%d rejected frames (%.1f GB)", removed, len(stale), freed)
    social_server.post_social_message("\n".join(lines))


def plan_flat_purge(by_filter: dict[str, list[Path]], keep_sets: int,
                    gain_of: Optional[Callable[[Path], tuple]] = None
                    ) -> tuple[list[str], list[Path]]:
    """Which flats `purge` would delete, keeping the newest *keep_sets* per filter AND gain.

    A session's flats live in one FLAT directory, and one directory holds
    several filters, so "newest" is decided per filter: the most recent
    sessions (by frame mtime) that actually contain that filter. Since
    2026-11-20 a filter's flats are further split by camera (gain, offset)
    (*gain_of*, the FITS header through ``stacker.camera_gain``): the stacker
    calibrates lights only with flats at their own gain, so when narrowband
    moved to gain 26 the newest three sets per filter would soon all be gain
    26 and the purge would have deleted the last flats that fit the gain-0
    narrowband lights already on disk. A frame is kept if any (filter, gain)
    keeps it. Returns (one description line per filter and gain, the frames
    to delete, sorted).
    """
    if gain_of is None:
        from stacking import stacker
        gain_of = stacker.camera_gain
    keep: set[Path] = set()
    kept_desc: list[str] = []
    doomed: list[Path] = []
    for filt, paths in sorted(by_filter.items()):
        by_gain: dict[tuple, list[Path]] = {}
        for p in paths:
            by_gain.setdefault(tuple(gain_of(p)), []).append(p)
        for gain in sorted(by_gain, key=lambda g: (g[0] is None, g)):
            sessions: dict[Path, list[Path]] = {}
            for p in by_gain[gain]:
                sessions.setdefault(p.parent, []).append(p)
            newest = sorted(sessions, key=lambda d: max(f.stat().st_mtime for f in sessions[d]),
                            reverse=True)[:keep_sets]
            n_kept = sum(len(sessions[d]) for d in newest)
            keep.update(f for d in newest for f in sessions[d])
            names = ", ".join(d.parent.name for d in newest)
            label = filt if len(by_gain) == 1 else f"{filt} at {_gain_text(gain)}"
            kept_desc.append(f"{label}: {n_kept} from {names} ({len(sessions)} sets on disk)")
            for d, fs in sessions.items():
                if d not in newest:
                    doomed.extend(fs)
    return kept_desc, sorted(set(doomed) - keep)


def _gain_text(gain: tuple) -> str:
    g = gain[0] if gain else None
    o = gain[1] if len(gain) > 1 else None
    return "gain ?" if g is None else f"gain {g}" + ("" if o is None else f"/offset {o}")


def _purge_run(words: list[str]) -> None:
    _job_id = jobs.get_current_job()

    from stacking import stacker

    cfg = config.data()
    cal = cfg.get("calibration", {}) or {}
    root = cal.get("flat_root")
    if not root:
        social_server.post_social_message(
            "No calibration.flat_root configured — nothing to purge.")
        return
    root = Path(root)

    args = [w.lower() for w in words[2:]]
    do_delete = "go" in args
    keep_sets = int(cfg.get("disk", {}).get("flat_keep_sets", 3))
    if "keep" in args:
        try:
            keep_sets = int(args[args.index("keep") + 1])
        except (IndexError, ValueError):
            social_server.post_social_message("Usage: purge keep N [go]")
            return
    if keep_sets < 1:
        social_server.post_social_message("purge: keep at least one set per filter.")
        return

    by_filter = stacker.flats_by_filter(root)
    if not by_filter:
        social_server.post_social_message(f"No flats found under {root}")
        return

    kept_desc, doomed = plan_flat_purge(by_filter, keep_sets)
    freed = sum(f.stat().st_size for f in doomed) / 1e9
    total = sum(len(v) for v in by_filter.values())

    lines = [f"Flat purge under {root.name} — {total} flats on disk",
             f"Keeping the newest {keep_sets} set(s) per filter:"]
    lines += [f"  {d}" for d in kept_desc]
    if not doomed:
        lines.append(f"Nothing to purge — no filter has more than {keep_sets} set(s).")
        social_server.post_social_message("\n".join(lines))
        return
    lines.append(f"{'Deleting' if do_delete else 'Would delete'} "
                 f"{len(doomed)} older flats, freeing {freed:.1f} GB")
    if not do_delete:
        lines.append("Re-run as `purge go` to actually delete. "
                     "Note this is irreversible: older flats are the only way to "
                     "calibrate older lights if the optics were ever disturbed.")
        social_server.post_social_message("\n".join(lines))
        return

    removed, failed = 0, []
    for f in doomed:
        jobs.raise_if_cancelled(_job_id)
        try:
            f.unlink()
            removed += 1
        except Exception as exc:
            failed.append((f, str(exc)))
    # Tidy up FLAT directories left empty, and their session dir if it is now bare.
    for d in {f.parent for f in doomed}:
        try:
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
                if d.parent.is_dir() and not any(d.parent.iterdir()):
                    d.parent.rmdir()
        except Exception:
            pass
    # The cached masters were keyed on the deleted files' paths and mtimes, so
    # the next calibration rebuilds from what remains rather than reusing them.
    stacker._FLATS_BY_FILTER_CACHE.clear()

    lines.append(f"Deleted {removed}/{len(doomed)}, freed {freed:.1f} GB")
    if failed:
        lines.append(f"Failed on {len(failed)}; first: {failed[0][0].name} — {failed[0][1]}")
    _logger.info("purge: deleted %d flats, freed %.1f GB", removed, freed)
    social_server.post_social_message("\n".join(lines))
