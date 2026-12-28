"""What is flying over the observatory, from the public ADS-B feed (2026-11-18).

Every airliner and most light aircraft broadcast ADS-B (position, altitude,
speed, track, identity) in the clear, and adsb.lol serves the aggregate as
JSON with no key: `GET /v2/lat/<lat>/lon/<lon>/dist/<nm>` returns every
aircraft its receivers hear within that radius, each with its distance
(`dst`, nautical miles) and bearing (`dir`) from the point. The owner asked
for the passes over the roof to be logged in the web chat, around the clock
("Around the clock", 2026-11-18); matching a pass to a streak in a frame
is a later step and needs nothing more than the same geometry against the
frame's DATE-OBS.

This module is the pure part, shared by the Spark's poller
(`scripts/overhead_watch.py`, cron every minute) and the chat's `overhead`
command on the PC:

- `closest_approach` projects the aircraft's straight-line track and gives
  the closest it will come to the site in km and when (seconds, negative
  when that point is behind it).
- `passes` picks the aircraft that are airborne and either inside
  `radius_km` now or will be, or just were, within `horizon_s`: at a
  one-minute poll a jet covers 8 km, so a 5 km circle alone would miss
  half the passes.
- `due` dedupes by the aircraft's hex code with a cooldown, so a circling
  plane or a slow one is one line, not thirty.
- `describe` is the one line the chat gets: carrier from the callsign's
  ICAO prefix (CARRIERS), the type spelled out (TYPES), altitude, direction
  of travel, how high up it stands from the roof, and where.

Nothing here moves anything or gates anything; a failed fetch is an empty
list, and the callers keep silent on it.
"""
from __future__ import annotations

import math
import time
from typing import Callable, Optional

RADIUS_KM = 5.0          # a pass is inside this horizontal circle: ~45 deg up at airliner height
QUERY_NM = 15.0          # ask the feed for this radius: three polls of warning for a jet
HORIZON_S = 90.0         # a closest approach this near in time, either side, counts now
COOLDOWN_S = 1800.0      # one line per aircraft per half hour
# adsb.fi since 2026-12-28 (owner): adsb.lol allows 500 requests a day and the
# display alone asks up to 2,880. Same records; the list is `aircraft` there
# and `ac` at adsb.lol, and fetch reads either. adsb.fi asks for no more than
# one request a second.
SOURCE = "https://opendata.adsb.fi/api/v2"
# The route behind an airline callsign (owner, 2026-11-18 02:25). ADS-B carries
# no route; adsbdb keeps the crowd-maintained table of what a flight number
# normally flies (origin, destination, airline), free and keyless. SCHEDULED,
# not flown: a diversion or a reused number comes back wrong with no warning,
# so the line says "to" and nothing stronger. Airline callsigns only (three
# letters and a number); a registration has no route. Cached per callsign a
# day, a miss an hour, so a pass costs one lookup.
ROUTE_SOURCE = "https://api.adsbdb.com/v0/callsign"
ROUTE_TTL_S = 24 * 3600.0
ROUTE_MISS_TTL_S = 3600.0
# A callsign's route in the table is one leg of a flight number an airline
# reuses all day (2026-12-27: "Atlanta to New Orleans" over a roof in the
# north-east, "Philadelphia to Norfolk" 250 km north of Philadelphia). A
# route is believed only when the roof is this near its great-circle leg:
# 150 km, or 15 % of the leg's length for a long one (ocean tracks wander).
ROUTE_MAX_OFF_KM = 150.0
ROUTE_MAX_OFF_SHARE = 0.15
EARTH_KM = 6371.0
KM_PER_NM = 1.852
FT_PER_M = 3.28084

CARRIERS = {
    "AAL": "American", "DAL": "Delta", "UAL": "United", "JBU": "JetBlue", "SWA": "Southwest",
    "ASA": "Alaska", "FFT": "Frontier", "NKS": "Spirit", "AAY": "Allegiant", "SCX": "Sun Country",
    "MXY": "Breeze", "HAL": "Hawaiian", "RPA": "Republic", "ENY": "Envoy", "PDT": "Piedmont",
    "JIA": "PSA", "SKW": "SkyWest", "EDV": "Endeavor", "ASH": "Mesa", "GJS": "GoJet",
    "ACA": "Air Canada", "JZA": "Air Canada Express", "WJA": "WestJet", "POE": "Porter",
    "BAW": "British Airways", "VIR": "Virgin Atlantic", "AFR": "Air France", "DLH": "Lufthansa",
    "KLM": "KLM", "EIN": "Aer Lingus", "ICE": "Icelandair", "SAS": "SAS", "FIN": "Finnair",
    "SWR": "Swiss", "AUA": "Austrian", "IBE": "Iberia", "TAP": "TAP Portugal", "ITY": "ITA",
    "LOT": "LOT Polish", "THY": "Turkish", "UAE": "Emirates", "QTR": "Qatar", "ETD": "Etihad",
    "ELY": "El Al", "NAX": "Norwegian", "NOZ": "Norse", "EJU": "easyJet", "RYR": "Ryanair",
    "CPA": "Cathay Pacific", "ANA": "ANA", "JAL": "Japan Airlines", "KAL": "Korean Air",
    "AAR": "Asiana", "CAL": "China Airlines", "EVA": "EVA Air", "SIA": "Singapore",
    "QFA": "Qantas", "ANZ": "Air New Zealand", "AMX": "Aeromexico", "VOI": "Volaris",
    "CMP": "Copa", "AVA": "Avianca", "LAN": "LATAM", "TAM": "LATAM Brasil",
    "FDX": "FedEx", "UPS": "UPS", "GTI": "Atlas Air", "ABX": "ABX Air", "ATN": "Air Transport",
    "CKS": "Kalitta", "GEC": "Lufthansa Cargo", "CLX": "Cargolux", "BOX": "AeroLogic",
    "EJA": "NetJets", "LXJ": "Flexjet", "XOJ": "XOJet", "VJA": "VistaJet", "JTL": "Jet Linx",
    "DCM": "Wheels Up", "GAJ": "Gama", "TWY": "Sunwing", "CJT": "Cargojet",
    "RCH": "US Air Force (AMC)", "CNV": "US Navy", "PAT": "US Army", "CFC": "Canadian Forces",
    "N": "private",
}

TYPES = {
    "A319": "Airbus A319", "A320": "Airbus A320", "A321": "Airbus A321", "A20N": "Airbus A320neo",
    "A21N": "Airbus A321neo", "A306": "Airbus A300", "A310": "Airbus A310", "A332": "Airbus A330-200",
    "A333": "Airbus A330-300", "A339": "Airbus A330neo", "A343": "Airbus A340-300",
    "A346": "Airbus A340-600", "A359": "Airbus A350-900", "A35K": "Airbus A350-1000",
    "A388": "Airbus A380", "BCS1": "Airbus A220-100", "BCS3": "Airbus A220-300",
    "B712": "Boeing 717", "B733": "Boeing 737-300", "B737": "Boeing 737-700", "B738": "Boeing 737-800",
    "B739": "Boeing 737-900", "B38M": "Boeing 737 MAX 8", "B39M": "Boeing 737 MAX 9",
    "B3XM": "Boeing 737 MAX 10", "B744": "Boeing 747-400", "B748": "Boeing 747-8",
    "B752": "Boeing 757-200", "B753": "Boeing 757-300", "B762": "Boeing 767-200",
    "B763": "Boeing 767-300", "B764": "Boeing 767-400", "B772": "Boeing 777-200",
    "B77L": "Boeing 777-200LR", "B773": "Boeing 777-300", "B77W": "Boeing 777-300ER",
    "B788": "Boeing 787-8", "B789": "Boeing 787-9", "B78X": "Boeing 787-10", "MD11": "MD-11",
    "MD82": "MD-82", "MD83": "MD-83", "MD88": "MD-88", "MD90": "MD-90",
    "E135": "Embraer ERJ-135", "E145": "Embraer ERJ-145", "E170": "Embraer E170",
    "E175": "Embraer E175", "E75L": "Embraer E175", "E75S": "Embraer E175", "E190": "Embraer E190",
    "E195": "Embraer E195", "E290": "Embraer E190-E2", "E295": "Embraer E195-E2",
    "CRJ2": "CRJ-200", "CRJ7": "CRJ-700", "CRJ9": "CRJ-900", "CRJX": "CRJ-1000",
    "DH8A": "Dash 8-100", "DH8B": "Dash 8-200", "DH8C": "Dash 8-300", "DH8D": "Dash 8-400",
    "AT43": "ATR 42", "AT72": "ATR 72", "AT75": "ATR 72-500", "AT76": "ATR 72-600",
    "SF34": "Saab 340", "SB20": "Saab 2000", "B190": "Beech 1900", "BE20": "King Air 200",
    "BE9L": "King Air 90", "B350": "King Air 350", "PC12": "Pilatus PC-12", "PC24": "Pilatus PC-24",
    "TBM7": "TBM 700", "TBM8": "TBM 850", "TBM9": "TBM 900", "C208": "Cessna Caravan",
    "C172": "Cessna 172", "C182": "Cessna 182", "C206": "Cessna 206", "C210": "Cessna 210",
    "P28A": "Piper Cherokee", "P28R": "Piper Arrow", "PA31": "Piper Navajo", "PA34": "Piper Seneca",
    "PA46": "Piper Malibu", "M20P": "Mooney M20", "SR20": "Cirrus SR20", "SR22": "Cirrus SR22",
    "SF50": "Cirrus Vision Jet", "DA40": "Diamond DA40", "DA42": "Diamond DA42", "DA62": "Diamond DA62",
    "C25A": "Citation CJ2", "C25B": "Citation CJ3", "C25C": "Citation CJ4", "C510": "Citation Mustang",
    "C525": "Citation CJ1", "C550": "Citation II", "C560": "Citation V", "C56X": "Citation Excel",
    "C650": "Citation III", "C680": "Citation Sovereign", "C68A": "Citation Latitude",
    "C700": "Citation Longitude", "C750": "Citation X", "LJ35": "Learjet 35", "LJ45": "Learjet 45",
    "LJ60": "Learjet 60", "LJ75": "Learjet 75", "E50P": "Phenom 100", "E55P": "Phenom 300",
    "E545": "Praetor 500", "E550": "Praetor 600", "CL30": "Challenger 300", "CL35": "Challenger 350",
    "CL60": "Challenger 600", "GL5T": "Global 5000", "GL7T": "Global 7500", "GLEX": "Global Express",
    "GLF4": "Gulfstream IV", "GLF5": "Gulfstream V", "GLF6": "Gulfstream G650", "G280": "Gulfstream G280",
    "GA5C": "Gulfstream G500", "GA6C": "Gulfstream G600", "GA7C": "Gulfstream G700",
    "F2TH": "Falcon 2000", "F900": "Falcon 900", "FA7X": "Falcon 7X", "FA8X": "Falcon 8X",
    "FA50": "Falcon 50", "H25B": "Hawker 800", "HA4T": "Hawker 4000", "PRM1": "Premier 1",
    "EC35": "Eurocopter EC135", "EC45": "Eurocopter EC145", "H60": "Black Hawk", "UH1": "Huey",
    "A139": "AgustaWestland AW139", "B06": "Bell 206", "B407": "Bell 407", "B429": "Bell 429",
    "R44": "Robinson R44", "R66": "Robinson R66", "S76": "Sikorsky S-76", "S92": "Sikorsky S-92",
    "C130": "C-130 Hercules", "C30J": "C-130J Hercules", "C17": "C-17 Globemaster",
    "K35R": "KC-135 Stratotanker", "KC46": "KC-46 Pegasus", "P8": "P-8 Poseidon", "E3TF": "E-3 Sentry",
}

_COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def compass(deg: float) -> str:
    """A 16-point compass name for a bearing in degrees."""
    return _COMPASS[int((float(deg) % 360.0) / 22.5 + 0.5) % 16]


def carrier(flight: Optional[str], reg: Optional[str] = None) -> tuple[str, Optional[str]]:
    """(callsign as shown, carrier name or None) from the ADS-B `flight` field.

    A callsign of three letters and digits is an airline flight (CARRIERS by
    the ICAO prefix); a bare registration (N12345) is a private or corporate
    aircraft; nothing at all shows the registration when there is one.
    """
    cs = (flight or "").strip()
    if not cs:
        return ((reg or "").strip() or "?", None)
    pre = cs[:3].upper()
    if pre.isalpha() and len(cs) > 3 and any(ch.isdigit() for ch in cs[3:]):
        return cs, CARRIERS.get(pre)
    if cs[0].upper() == "N" and cs[1:2].isdigit():
        return cs, CARRIERS["N"]
    return cs, None


def is_airline_callsign(cs: Optional[str]) -> bool:
    """AAL1062, JBU1: three letters then something with a digit."""
    cs = (cs or "").strip().upper()
    return len(cs) > 3 and cs[:3].isalpha() and any(ch.isdigit() for ch in cs[3:])


def route_for(callsign: Optional[str], routes: Optional[dict] = None, now: Optional[float] = None,
              get: Optional[Callable] = None, source: str = ROUTE_SOURCE, timeout: float = 8.0) -> Optional[dict]:
    """{origin, origin_city, destination, destination_city, airline} for an
    airline callsign from the route table, or None. *routes* is the cache
    ({callsign: {"at": epoch, "route": dict | None}}), updated in place; a
    miss is cached too (ROUTE_MISS_TTL_S) so a plane is not looked up every
    minute of its pass. Never raises."""
    cs = (callsign or "").strip().upper()
    if not is_airline_callsign(cs):
        return None
    now = time.time() if now is None else float(now)
    if routes is not None:
        hit = routes.get(cs)
        if hit is not None:
            ttl = ROUTE_TTL_S if hit.get("route") else ROUTE_MISS_TTL_S
            if now - float(hit.get("at", 0)) < ttl:
                return hit.get("route")
    route = None
    try:
        url = f"{source.rstrip('/')}/{cs}"
        if get is None:
            import requests
            resp = requests.get(url, timeout=timeout, headers={"User-Agent": "iris-observatory overhead_watch"})
            data = resp.json() if resp.status_code == 200 else None
        else:
            data = get(url)
        fr = ((data or {}).get("response") or {}) if isinstance(data, dict) else {}
        fr = fr.get("flightroute") if isinstance(fr, dict) else None
        if fr:
            o, d = fr.get("origin") or {}, fr.get("destination") or {}
            route = {"origin": o.get("iata_code") or o.get("icao_code"), "origin_city": o.get("municipality") or o.get("name"),
                     "destination": d.get("iata_code") or d.get("icao_code"),
                     "destination_city": d.get("municipality") or d.get("name"),
                     "airline": (fr.get("airline") or {}).get("name")}
            for key, ap in (("origin_ll", o), ("destination_ll", d)):
                la, lo = _num(ap.get("latitude")), _num(ap.get("longitude"))
                if la is not None and lo is not None:
                    route[key] = [la, lo]
            if not (route["origin"] and route["destination"]):
                route = None
    except Exception:  # noqa: BLE001
        route = None
    if routes is not None:
        routes[cs] = {"at": now, "route": route}
    return route


def _unit(lat: float, lon: float) -> tuple[float, float, float]:
    la, lo = math.radians(lat), math.radians(lon)
    return (math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la))


def off_route_km(route: Optional[dict], lat: float, lon: float) -> Optional[tuple[float, float]]:
    """(distance of the point from the route's great-circle LEG in km, the
    leg's length in km), or None when the route carries no airport positions."""
    a_ll, b_ll = (route or {}).get("origin_ll"), (route or {}).get("destination_ll")
    if not a_ll or not b_ll:
        return None
    a, b, p = _unit(*a_ll), _unit(*b_ll), _unit(lat, lon)
    dot = lambda u, v: max(-1.0, min(1.0, sum(x * y for x, y in zip(u, v))))        # noqa: E731
    ang = lambda u, v: math.acos(dot(u, v))                                           # noqa: E731
    leg = ang(a, b)
    n = (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])
    norm = math.sqrt(sum(x * x for x in n))
    ends = min(ang(p, a), ang(p, b))
    if norm < 1e-9:                                   # the same airport twice
        return ends * EARTH_KM, leg * EARTH_KM
    cross = abs(math.asin(dot(p, tuple(x / norm for x in n))))
    # beside the leg only when the point's foot falls between the two airports
    between = ang(p, a) <= leg + cross and ang(p, b) <= leg + cross and \
        math.cos(ang(p, a)) >= math.cos(leg) * math.cos(ang(p, b)) - 1e-12 and \
        math.cos(ang(p, b)) >= math.cos(leg) * math.cos(ang(p, a)) - 1e-12
    return (cross if between else ends) * EARTH_KM, leg * EARTH_KM


def believable(route: Optional[dict], lat: float, lon: float) -> Optional[dict]:
    """The route, or None when an aircraft at (lat, lon) cannot be flying it:
    the table holds one leg per callsign and airlines reuse the number. A
    route with no airport positions (an old cache entry) is kept."""
    off = off_route_km(route, lat, lon)
    if off is None:
        return route
    d, leg = off
    return route if d <= max(ROUTE_MAX_OFF_KM, ROUTE_MAX_OFF_SHARE * leg) else None


def prune_routes(routes: dict, now: Optional[float] = None) -> dict:
    now = time.time() if now is None else float(now)
    return {k: v for k, v in routes.items() if now - float(v.get("at", 0)) <= ROUTE_TTL_S}


def route_text(route: Optional[dict]) -> str:
    """'Boston to Fort Lauderdale' (codes when a city is missing), or ''."""
    if not route:
        return ""
    a = route.get("origin_city") or route.get("origin")
    b = route.get("destination_city") or route.get("destination")
    return f"{a} to {b}" if a and b else ""


def type_name(code: Optional[str]) -> str:
    c = (code or "").strip().upper()
    return TYPES.get(c, c or "aircraft")


def _local_xy(lat: float, lon: float, site_lat: float, site_lon: float) -> tuple[float, float]:
    """East, north offsets in km of (lat, lon) from the site, flat-earth
    (fine over the 30 km the feed is asked for)."""
    x = math.radians(lon - site_lon) * math.cos(math.radians(site_lat)) * 6371.0
    y = math.radians(lat - site_lat) * 6371.0
    return x, y


def closest_approach(lat: float, lon: float, gs_kt: Optional[float], track_deg: Optional[float],
                     site_lat: float, site_lon: float) -> tuple[float, float, Optional[float]]:
    """(distance now km, closest distance km, seconds until closest or None).

    The aircraft is projected along its track at its ground speed; the
    closest point is where that line passes the site. Seconds are negative
    when the closest point is already behind it. With no speed or track the
    closest distance is the distance now and the time None.
    """
    x, y = _local_xy(lat, lon, site_lat, site_lon)
    d_now = math.hypot(x, y)
    if gs_kt is None or track_deg is None or float(gs_kt) <= 1.0:
        return d_now, d_now, None
    v = float(gs_kt) * KM_PER_NM / 3600.0                      # km/s
    tr = math.radians(float(track_deg))
    vx, vy = v * math.sin(tr), v * math.cos(tr)                 # track is from north, clockwise
    # position p + v t; closest where (p + v t) . v = 0
    t = -(x * vx + y * vy) / (vx * vx + vy * vy)
    d_min = math.hypot(x + vx * t, y + vy * t)
    return d_now, d_min, t


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def passes(aircraft: list, site_lat: float, site_lon: float, radius_km: float = RADIUS_KM,
           horizon_s: float = HORIZON_S) -> list[dict]:
    """The aircraft from an adsb.lol `ac` list that are passing over now.

    Airborne (a barometric altitude that is a number, not "ground"), with a
    position, and either inside *radius_km* now or with a closest approach
    inside it within *horizon_s* seconds either way. Each returned record
    carries the geometry: d_now, d_min, t_min (s), bearing_from_site (deg),
    elevation_deg (how far up it stands now), and the raw fields it was
    judged on.
    """
    out = []
    for a in aircraft or []:
        lat, lon = _num(a.get("lat")), _num(a.get("lon"))
        alt_ft = _num(a.get("alt_baro"))
        if alt_ft is None:
            alt_ft = _num(a.get("alt_geom"))
        if lat is None or lon is None or alt_ft is None or alt_ft <= 0:
            continue                                            # on the ground, or no fix
        d_now, d_min, t_min = closest_approach(lat, lon, _num(a.get("gs")), _num(a.get("track")),
                                               site_lat, site_lon)
        inside_now = d_now <= radius_km
        coming = t_min is not None and d_min <= radius_km and abs(t_min) <= horizon_s
        if not (inside_now or coming):
            continue
        x, y = _local_xy(lat, lon, site_lat, site_lon)
        bearing = (math.degrees(math.atan2(x, y)) + 360.0) % 360.0
        elev = math.degrees(math.atan2(alt_ft / FT_PER_M / 1000.0, max(d_now, 1e-3)))
        out.append({"hex": str(a.get("hex") or "").lower(), "flight": (a.get("flight") or "").strip(),
                    "reg": a.get("r"), "type": a.get("t"), "alt_ft": alt_ft, "gs_kt": _num(a.get("gs")),
                    "track": _num(a.get("track")), "d_now_km": d_now, "d_min_km": d_min,
                    "t_min_s": t_min, "bearing_from_site": bearing, "elevation_deg": elev,
                    "squawk": a.get("squawk"), "emergency": a.get("emergency")})
    out.sort(key=lambda r: r["d_min_km"])
    return out


def due(state: dict, hex_code: str, now: Optional[float] = None, cooldown_s: float = COOLDOWN_S) -> bool:
    """True, and the state marked, when this aircraft has not been logged
    within *cooldown_s*; *state* is {hex: epoch of the last line}."""
    now = time.time() if now is None else float(now)
    last = state.get(hex_code)
    if last is not None and now - float(last) < cooldown_s:
        return False
    state[hex_code] = now
    return True


def prune(state: dict, now: Optional[float] = None, keep_s: float = 6 * 3600.0) -> dict:
    """The state without entries older than *keep_s*."""
    now = time.time() if now is None else float(now)
    return {k: v for k, v in state.items() if now - float(v) <= keep_s}


def describe(rec: dict, when: Optional[str] = None, route: Optional[dict] = None) -> str:
    """One chat line for a pass, e.g.
    'Overhead: JBU1234 JetBlue, Airbus A320, Boston to Fort Lauderdale, at
    31,000 ft heading SW at 450 kt, 68 deg up, closest 1.2 km to the E'."""
    cs, who = carrier(rec.get("flight"), rec.get("reg"))
    if route and route.get("airline"):
        who = route["airline"]
    name = f"{cs} {who}" if who else cs
    leg = route_text(route)
    alt = f"{int(round(rec['alt_ft'], -2)):,} ft"
    heading = f" heading {compass(rec['track'])}" if rec.get("track") is not None else ""
    speed = f" at {int(round(rec['gs_kt']))} kt" if rec.get("gs_kt") else ""
    where = f"{rec['d_min_km']:.1f} km"
    t = rec.get("t_min_s")
    if t is None or abs(t) < 15:
        where_word = "closest"
    elif t > 0:
        where_word = f"closest in {int(round(t))} s,"
    else:
        where_word = f"closest {int(round(-t))} s ago,"
    side = compass(rec["bearing_from_site"])
    line = (f"Overhead: {name}, {type_name(rec.get('type'))}" + (f", {leg}," if leg else "")
            + f" at {alt}{heading}{speed}, "
            f"{int(round(rec['elevation_deg']))} deg up to the {side}, {where_word} {where}")
    if rec.get("emergency") not in (None, "", "none"):
        line += f" -- squawking {rec.get('squawk')} ({rec.get('emergency')})"
    if when:
        line = f"{when} {line}"
    return line


def fetch(site_lat: float, site_lon: float, dist_nm: float = QUERY_NM, timeout: float = 10.0,
          source: str = SOURCE, get: Optional[Callable] = None, strict: bool = False) -> list:
    """The feed's `ac` list within *dist_nm* of the site, or [] on any failure.

    *strict* raises instead, for a caller that must tell an empty sky from a
    feed that did not answer (2026-12-28: adsb.lol allows 500 requests a day
    and answered 429 from before dawn; the display's tally read the silence
    as "0 flights in the last hour")."""
    url = f"{source.rstrip('/')}/lat/{site_lat:.4f}/lon/{site_lon:.4f}/dist/{int(dist_nm)}"
    try:
        if get is None:
            import requests
            resp = requests.get(url, timeout=timeout, headers={"User-Agent": "iris-observatory overhead_watch"})
            resp.raise_for_status()
            data = resp.json()
        else:
            data = get(url)
        ac = None
        if isinstance(data, dict):
            ac = data.get("ac") if isinstance(data.get("ac"), list) else data.get("aircraft")
        if strict and not isinstance(ac, list):
            raise ValueError("the feed's answer has no aircraft list")
        return list(ac or [])
    except Exception:  # noqa: BLE001 -- a feed outage is silence, never an error card
        if strict:
            raise
        return []


def settings(cfg: dict) -> dict:
    """The overhead block of the config with its defaults filled in."""
    c = dict(cfg.get("overhead") or {})
    loc = cfg.get("location") or {}
    return {"enabled": bool(c.get("enabled", True)),
            "radius_km": float(c.get("radius_km", RADIUS_KM)),
            "query_nm": float(c.get("query_nm", QUERY_NM)),
            "horizon_s": float(c.get("horizon_s", HORIZON_S)),
            "cooldown_s": 60.0 * float(c.get("cooldown_min", COOLDOWN_S / 60.0)),
            "source": str(c.get("source", SOURCE)),
            "routes": bool(c.get("routes", True)),
            "route_source": str(c.get("route_source", ROUTE_SOURCE)),
            "display": bool(c.get("display", True)),
            "display_poll_s": float(c.get("display_poll_s", 30.0)),
            "lat": float(loc.get("latitude")), "lon": float(loc.get("longitude"))}


def poll_once(cfg: dict, state: dict, post: Callable[[str], object], now: Optional[float] = None,
              get: Optional[Callable] = None, when: Optional[str] = None,
              routes: Optional[dict] = None, route_get: Optional[Callable] = None) -> list[str]:
    """One poll: fetch, pick the passes, post each one that is due (its route
    looked up, *routes* the cache); returns the lines posted. *state* and
    *routes* are updated in place (the caller persists them)."""
    s = settings(cfg)
    if not s["enabled"]:
        return []
    ac = fetch(s["lat"], s["lon"], s["query_nm"], source=s["source"], get=get)
    lines = []
    for rec in passes(ac, s["lat"], s["lon"], s["radius_km"], s["horizon_s"]):
        key = rec["hex"] or rec["flight"] or rec.get("reg") or "?"
        if not due(state, key, now, s["cooldown_s"]):
            continue
        route = (believable(route_for(rec["flight"], routes, now, get=route_get, source=s["route_source"]),
                            s["lat"], s["lon"])
                 if s["routes"] else None)
        line = describe(rec, when, route)
        post(line)
        lines.append(line)
    return lines


def nearby_report(cfg: dict, get: Optional[Callable] = None, limit: int = 10,
                  routes: Optional[dict] = None, route_get: Optional[Callable] = None) -> str:
    """The `overhead` chat command's answer: every airborne aircraft the
    feed hears within the query radius, nearest first, the passes marked,
    the airline flights with their route."""
    s = settings(cfg)
    ac = fetch(s["lat"], s["lon"], s["query_nm"], source=s["source"], get=get)
    if not ac:
        return (f"Overhead: nothing airborne within {s['query_nm']:.0f} nm, or the feed "
                f"({s['source']}) did not answer.")
    rows = []
    for a in ac:
        lat, lon, alt = _num(a.get("lat")), _num(a.get("lon")), _num(a.get("alt_baro"))
        if lat is None or lon is None or alt is None or alt <= 0:
            continue
        d_now, d_min, t_min = closest_approach(lat, lon, _num(a.get("gs")), _num(a.get("track")), s["lat"], s["lon"])
        x, y = _local_xy(lat, lon, s["lat"], s["lon"])
        cs, who = carrier(a.get("flight"), a.get("r"))
        name = f"{cs} {who}" if who else cs
        over = " <- passing over" if d_min <= s["radius_km"] and (t_min is None or abs(t_min) <= s["horizon_s"]) else ""
        rows.append((d_now, a.get("flight"), f"{name}, {type_name(a.get('t'))}, {int(round(alt, -2)):,} ft"
                     + (f" heading {compass(a['track'])}" if _num(a.get("track")) is not None else "")
                     + f", {d_now:.1f} km {compass((math.degrees(math.atan2(x, y)) + 360) % 360)}{over}"))
    rows.sort(key=lambda r: r[0])
    if not rows:
        return f"Overhead: {len(ac)} aircraft heard within {s['query_nm']:.0f} nm, none airborne."
    head = f"Overhead now ({len(rows)} airborne within {s['query_nm']:.0f} nm, nearest first):"
    out = []
    for d_now, flight, text in rows[:limit]:
        route = (believable(route_for(flight, routes, get=route_get, source=s["route_source"]), s["lat"], s["lon"])
                 if s["routes"] else None)
        leg = route_text(route)
        if route and route.get("airline"):
            cs, _ = carrier(flight)
            text = text.replace(f"{cs} {CARRIERS.get(cs[:3].upper(), '')}".rstrip(), f"{cs} {route['airline']}", 1)
        out.append("  " + text + (f", {leg}" if leg else ""))
    return "\n".join([head] + out + ([f"  ... and {len(rows) - limit} more"] if len(rows) > limit else []))
