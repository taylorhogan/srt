"""Where a Kasa camera is on the network right now.

The safety code named the inside camera by a fixed address. On 2026-12-24 a
brownout restarted the router, the camera came back on another address
(.65 -> .57, no DHCP reservation), and every vision read failed for a day
while the Kasa app, which finds the camera through the cloud, still showed it.

resolve(alias, default) answers with the address to use:

  1. the last address this camera was found at (local/camera_hosts.json),
     else the default, when its stream port answers;
  2. otherwise the address of the one camera the LAN discovery reports under
     that name, which is then remembered;
  3. otherwise the address it started with, so the caller fails as before.

A camera found under the right name at a new address is logged as a warning.
A wrong camera cannot pass for the right one downstream: every safety read is
an AprilTag at a recorded position, and a camera that does not see the tags
reads unknown.
"""
import asyncio
import contextlib
import io
import json
import os
import socket
import threading
import time

import logging


class _Log:
    """The project logger, fetched on first use: utils imports the Kasa
    library, which a bare test runner does not have."""
    _real = None

    def __getattr__(self, name):
        if _Log._real is None:
            try:
                from utils import utils
                _Log._real = utils.set_logger()
            except Exception:  # noqa: BLE001
                _Log._real = logging.getLogger(__name__)
        return getattr(_Log._real, name)


_logger = _Log()

CACHE_PATH = "local/camera_hosts.json"
STREAM_PORT = 19443
ANSWER_TIMEOUT_S = 2.0
DISCOVERY_TIMEOUT_S = 5
RETRY_AFTER_S = 300          # a failed lookup is not repeated on every read

_failed_at = {}
_lock = threading.Lock()


def answers(host, port=STREAM_PORT, timeout=ANSWER_TIMEOUT_S):
    """True when the camera's stream port accepts a connection."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def pick(cameras, alias):
    """The address of the ONE discovered camera named *alias*, else None. Pure.

    Two cameras under one name is no answer: guessing between them is how a
    read ends up looking at the wrong room.
    """
    want = (alias or "").strip().lower()
    hits = [c for c in cameras or [] if str(c.get("alias", "")).strip().lower() == want]
    if len(hits) != 1:
        return None
    return hits[0].get("ip") or None


def discover():
    """Every Kasa camera the LAN discovery reports: [{ip, alias, model, ...}]."""
    from scripts.probe_kasa_camera import discover_cameras
    out = {}

    def run():
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                out["cameras"] = asyncio.run(discover_cameras(None, DISCOVERY_TIMEOUT_S))
        except Exception:  # noqa: BLE001 -- a failed discovery is "not found"
            _logger.warning("camera_host: discovery failed", exc_info=True)

    # Its own thread: the caller may already be inside an event loop.
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(DISCOVERY_TIMEOUT_S + 20)
    return out.get("cameras") or []


def _read_cache(path):
    try:
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_cache(path, data):
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(data, fh, indent=1)
        os.replace(tmp, path)
    except OSError:
        _logger.warning("camera_host: could not write %s", path, exc_info=True)


def resolve(alias, default, cache_path=CACHE_PATH, answers=answers, discover=discover,
            now=time.time):
    """The address to use for the camera named *alias* (see the module doc)."""
    cache = _read_cache(cache_path)
    known = (cache.get(alias) or {}).get("ip") or default
    if answers(known):
        return known
    with _lock:
        last = _failed_at.get(alias)
        if last is not None and now() - last < RETRY_AFTER_S:
            return known
        found = pick(discover(), alias)
        if not found or found == known or not answers(found):
            _failed_at[alias] = now()
            _logger.warning("camera_host: %r does not answer at %s and the discovery "
                            "did not find it elsewhere", alias, known)
            return known
        _failed_at.pop(alias, None)
        _logger.warning("camera_host: %r moved from %s to %s (found by name); "
                        "give it a DHCP reservation", alias, known, found)
        cache[alias] = {"ip": found, "was": known,
                        "found": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        _write_cache(cache_path, cache)
        return found
