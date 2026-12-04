"""Show the planes seen from the living-room window on the e-ink screen.

From 7:00 to 23:00 adsb.lol says which aircraft are near the window (asked at the window's position rounded to
about 1 km, so the flat itself is never sent), as often as its daily allowance lets; every 5 s in between, positions
are projected from the last answer. Each aircraft is projected up to 30 s ahead from its speed, track
and climb; it is in view when it is inside the window's view, above the rooftop line and within 30 km. The first
plane coming into view gets its card, which stays while the plane is in view and a minute after, unless another
plane is coming; a plane in view at under half the distance takes the screen over. Cards replace only the resting card or an earlier plane card. Each aircraft type and airline is
drawn once by the image model, in the background the first time it is seen; a type code not in TYPE_NAMES is
named from adsbdb's aircraft record.

Logs name flights only at debug level.
"""

import re
import json
import math
import time
import asyncio
import logging
from typing import Any, Callable, Awaitable
from pathlib import Path
from datetime import UTC, date, datetime
from datetime import time as dt_time
from dataclasses import replace, dataclass

import httpx
from PIL import Image

from reachy_mini_conversation_app.privacy import PRIVACY
from reachy_mini_conversation_app.eink_display import PLANES_DIR, EInkDisplay, render_window_plane


logger = logging.getLogger(__name__)

FEED_URL = "https://api.adsb.lol/v2/point/{latitude:.2f}/{longitude:.2f}/{radius}"
FEED_RADIUS_NM = 20
ROUTE_URL = "https://api.adsbdb.com/v0/callsign/{callsign}"
AIRCRAFT_URL = "https://api.adsbdb.com/v0/aircraft/{hex}"
USER_AGENT = "reachy-mini-conversation-app"
FETCH_TIMEOUT_S = 8.0
POLL_S = 5.0
FAILED_POLL_S = 30.0
# adsb.lol allows 500 requests a day per address without a key, 1,000 with a requested one, 7,200 for feeders
# (2026-12-01), and says how many are left in every answer. The feed is asked as often as what is left allows
# until the end of the day's watch, and positions are projected from the last answer in between.
WATCH_FROM, WATCH_UNTIL = dt_time(7, 0), dt_time(23, 0)
MAX_FEED_GAP_S = 300.0
FEED_RESERVE = 10  # requests kept back for restarts
# Asked with a key, adsb.lol leaves out the rate-limit headers (2026-12-04), so the key's daily allowance is spread
# evenly over the watch instead: one request every ~58 s.
KEY_DAILY_REQUESTS = 1_000
# A low departure is in view for 30 s to 3 min and the TRMNL takes ~5 s to change, so the card goes up early.
LEAD_S = 30.0
LEAD_STEP_S = 5.0
TAIL_S = 60.0
PATH_S = 60.0  # the card draws this much of the path ahead: further on, planes often turn
PATH_STEP_S = 2.0
# A plane dipping behind a building and coming out again, or one that gave the screen to a closer plane, gets no
# second card: in a 30-minute replay that went back and forth six times between two planes (2026-12-01).
SHOWN_AGAIN_AFTER_S = 15 * 60.0
MAX_DISTANCE_M = 30_000.0
CLEARANCE_DEG = 0.5  # the rooftop line is accurate to about a degree
ROUTE_DETOUR_M = 200_000.0  # how much longer than the direct line a flight via the plane's position may be,
ROUTE_DETOUR_SHARE = 0.1  # plus this share of the direct line: airways and holds bend routes
LISBON_AIRPORT = (38.7813, -9.1359)
NEAR_AIRPORT_M = 25_000.0  # a plane this close to the airport, low and climbing, has just left it
LOW_M = 2_500.0
CLIMBING_MPS = 2.0  # about 400 ft a minute
# Arrivals start down further out: Lufthansa and easyJet descending at 4,100-4,600 m 8-20 km away and a Star Air
# freighter at 3,700 m 32 km away were left without a route on 2026-12-03
LANDING_LOW_M = 5_000.0
LANDING_NEAR_M = 40_000.0
ROUTES_LOG = "routes.jsonl"  # in the planes folder: each card's route and whether it was trusted
FAR_M = 10_000.0  # beyond this (in a straight line) a plane is a dot or a contrail: 37 m at 10 km is 0.2°
DARK_SUN_DEG = -6.0  # civil dusk: after it only a plane's lights show
NEAR_HEADING = "Desde la ventana"
FAR_HEADING = "Pasando a lo lejos"
EARTH_RADIUS_M = 6_371_000.0
# Light bends over the horizon: the usual surveying radius for refraction (k = 0.13).
SIGHT_RADIUS_M = EARTH_RADIUS_M / (1 - 0.13)
FEET = 0.3048
KNOTS = 0.514444

MONTHS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")
TYPE_NAMES = {
    "A19N": "Airbus A319neo",
    "A20N": "Airbus A320neo",
    "A21N": "Airbus A321neo",
    "A318": "Airbus A318",
    "A319": "Airbus A319",
    "A320": "Airbus A320",
    "A321": "Airbus A321",
    "A332": "Airbus A330-200",
    "A333": "Airbus A330-300",
    "A338": "Airbus A330-800",
    "A339": "Airbus A330-900",
    "A343": "Airbus A340-300",
    "A359": "Airbus A350-900",
    "A35K": "Airbus A350-1000",
    "A388": "Airbus A380",
    "A400": "Airbus A400M",
    "BCS1": "Airbus A220-100",
    "BCS3": "Airbus A220-300",
    "B737": "Boeing 737-700",
    "B738": "Boeing 737-800",
    "B739": "Boeing 737-900",
    "B37M": "Boeing 737 MAX 7",
    "B38M": "Boeing 737 MAX 8",
    "B39M": "Boeing 737 MAX 9",
    "B752": "Boeing 757-200",
    "B763": "Boeing 767-300",
    "B764": "Boeing 767-400",
    "B772": "Boeing 777-200",
    "B77W": "Boeing 777-300ER",
    "B788": "Boeing 787-8",
    "B789": "Boeing 787-9",
    "B78X": "Boeing 787-10",
    "B744": "Boeing 747-400",
    "B748": "Boeing 747-8",
    "E190": "Embraer E190",
    "E195": "Embraer E195",
    "E290": "Embraer E190-E2",
    "E295": "Embraer E195-E2",
    "E145": "Embraer ERJ-145",
    "AT75": "ATR 72-500",
    "AT76": "ATR 72-600",
    "DH8D": "De Havilland Dash 8-400",
    "CRJ9": "Bombardier CRJ900",
    "C130": "Lockheed C-130 Hercules",
    "C30J": "Lockheed C-130J Hercules",
    "PC12": "Pilatus PC-12",
    # Airliners and freighters seen less often
    "A306": "Airbus A300-600",
    "A310": "Airbus A310",
    "A346": "Airbus A340-600",
    "A3ST": "Airbus Beluga",
    "A337": "Airbus BelugaXL",
    "B733": "Boeing 737-300",
    "B734": "Boeing 737-400",
    "B753": "Boeing 757-300",
    "B762": "Boeing 767-200",
    "B773": "Boeing 777-300",
    "B77L": "Boeing 777-200LR",
    "MD11": "McDonnell Douglas MD-11",
    "E170": "Embraer E170",
    "E75L": "Embraer E175",
    "E75S": "Embraer E175",
    "CRJ2": "Bombardier CRJ200",
    "CRJ7": "Bombardier CRJ700",
    "CRJX": "Bombardier CRJ1000",
    "AT72": "ATR 72",
    "AT45": "ATR 42-500",
    "AT46": "ATR 42-600",
    "DH8C": "De Havilland Dash 8-300",
    "SB20": "Saab 2000",
    "SF34": "Saab 340",
    "D328": "Dornier 328",
    "B190": "Beechcraft 1900",
    "C919": "COMAC C919",
    # Business jets (NetJets Europe is based in Lisbon) and turboprops
    "E50P": "Embraer Phenom 100",
    "E55P": "Embraer Phenom 300",
    "E545": "Embraer Praetor 500",
    "E550": "Embraer Praetor 600",
    "E35L": "Embraer Legacy 600",
    "CL30": "Bombardier Challenger 300",
    "CL35": "Bombardier Challenger 350",
    "CL60": "Bombardier Challenger 650",
    "GL5T": "Bombardier Global 5000",
    "GLEX": "Bombardier Global 6000",
    "GL7T": "Bombardier Global 7500",
    "LJ45": "Learjet 45",
    "LJ75": "Learjet 75",
    "C510": "Cessna Citation Mustang",
    "C525": "Cessna CitationJet",
    "C25A": "Cessna Citation CJ2",
    "C25B": "Cessna Citation CJ3",
    "C25C": "Cessna Citation CJ4",
    "C560": "Cessna Citation Encore",
    "C56X": "Cessna Citation Excel",
    "C680": "Cessna Citation Sovereign",
    "C68A": "Cessna Citation Latitude",
    "C700": "Cessna Citation Longitude",
    "C750": "Cessna Citation X",
    "F2TH": "Dassault Falcon 2000",
    "F900": "Dassault Falcon 900",
    "FA50": "Dassault Falcon 50",
    "FA6X": "Dassault Falcon 6X",
    "FA7X": "Dassault Falcon 7X",
    "FA8X": "Dassault Falcon 8X",
    "G280": "Gulfstream G280",
    "GLF4": "Gulfstream IV",
    "GLF5": "Gulfstream G550",
    "GLF6": "Gulfstream G650",
    "H25B": "Hawker 800",
    "HDJT": "HondaJet",
    "PC24": "Pilatus PC-24",
    "SF50": "Cirrus Vision Jet",
    "P180": "Piaggio P.180 Avanti",
    "BE9L": "Beechcraft King Air 90",
    "BE20": "Beechcraft King Air 200",
    "B350": "Beechcraft King Air 350",
    "TBM7": "Daher TBM 700",
    "TBM9": "Daher TBM 900",
    # Light aircraft and helicopters
    "C152": "Cessna 152",
    "C172": "Cessna 172",
    "P28A": "Piper PA-28 Cherokee",
    "SR22": "Cirrus SR22",
    "DA40": "Diamond DA40",
    "DA42": "Diamond DA42",
    "AS50": "Airbus H125",
    "EC30": "Airbus H130",
    "EC35": "Airbus H135",
    "EC45": "Airbus H145",
    "A109": "Leonardo AW109",
    "A139": "Leonardo AW139",
    "EH10": "AgustaWestland AW101 Merlin",
    "R44": "Robinson R44",
    # Military aircraft over Portugal
    "C295": "Airbus C295",
    "C17": "Boeing C-17 Globemaster III",
    "K35R": "Boeing KC-135 Stratotanker",
    "P3": "Lockheed P-3 Orion",
    "F16": "Lockheed Martin F-16",
}
# adsbdb's names where they are not what the airline calls itself.
AIRLINE_NAMES = {"TAP": "TAP Air Portugal"}
# The name people use, for the card; drawings keep the full name. Others show as given.
SHORT_AIRLINE_NAMES = {
    "TAP Air Portugal": "TAP",
    "TAP Portugal": "TAP",
    "Aegean Airlines": "Aegean",
    "Aerolineas Estelar": "Estelar",
    "Avianca Aerovias Nacionales de Colombia S.A.": "Avianca",
    "Azul Brazilian Airlines": "Azul",
    "Condor Flugdienst": "Condor",
    "Delta Air Lines": "Delta",
    "easyJet Europe": "easyJet",
    "easyJet Switzerland": "easyJet",
    "easyJet UK": "easyJet",
    "Edelweiss Air": "Edelweiss",
    "El Al Israel Airlines": "El Al",
    "Etihad Airways": "Etihad",
    "Iberia Airlines": "Iberia",
    "Jet2.com": "Jet2",
    "KLM Royal Dutch Airlines": "KLM",
    "LAN Airlines": "LATAM",
    "Lufthansa City Airlines": "Lufthansa",
    "Lufthansa CityLine": "Lufthansa",
    "NetJets Europe": "NetJets",
    "Norwegian Air Sweden AOC": "Norwegian",
    "Pegasus Airlines": "Pegasus",
    "SATA International": "Azores Airlines",
    "Swiss International Air Lines": "Swiss",
    "TAAG Angola Airlines": "TAAG",
    "TACV Cabo Verde Airlines": "Cabo Verde Airlines",
    "TAM Brazilian Airlines": "LATAM",
    "Transavia France": "Transavia",
    "Transavia Holland": "Transavia",
    "Turkish Airlines": "Turkish",
    "United Airlines": "United",
    "Vueling Airlines": "Vueling",
    "Wizz Air Malta": "Wizz Air",
    "Wizz Air UK": "Wizz Air",
}
# adsbdb gives English city names; these are the ones Spanish says differently.
CITY_NAMES = {
    "Lisbon": "Lisboa",
    "Porto": "Oporto",
    "London": "Londres",
    "Paris": "París",
    "Seville": "Sevilla",
    "Munich": "Múnich",
    "Frankfurt am Main": "Fráncfort",
    "Frankfurt": "Fráncfort",
    "Hamburg": "Hamburgo",
    "Berlin": "Berlín",
    "Cologne": "Colonia",
    "Dusseldorf": "Düsseldorf",
    "Geneva": "Ginebra",
    "Zurich": "Zúrich",
    "Basel": "Basilea",
    "Brussels": "Bruselas",
    "Amsterdam": "Ámsterdam",
    "Copenhagen": "Copenhague",
    "Stockholm": "Estocolmo",
    "Warsaw": "Varsovia",
    "Prague": "Praga",
    "Vienna": "Viena",
    "Rome": "Roma",
    "Milan": "Milán",
    "Naples": "Nápoles",
    "Venice": "Venecia",
    "Florence": "Florencia",
    "Turin": "Turín",
    "Athens": "Atenas",
    "Istanbul": "Estambul",
    "Marseille": "Marsella",
    "Nice": "Niza",
    "Bordeaux": "Burdeos",
    "Luxembourg": "Luxemburgo",
    "Edinburgh": "Edimburgo",
    "Cairo": "El Cairo",
    "New York": "Nueva York",
    "Philadelphia": "Filadelfia",
    "Montreal": "Montreal",
    "Moscow": "Moscú",
    "Sao Paulo": "São Paulo",
    "Rio de Janeiro": "Río de Janeiro",
    "Marrakesh": "Marrakech",
    "Algiers": "Argel",
    "Tunis": "Túnez",
    "Havana": "La Habana",
    "Mexico City": "Ciudad de México",
    "Bogota": "Bogotá",
    "Panama City": "Ciudad de Panamá",
    "Belem": "Belém",
    "Los Angeles": "Los Ángeles",
    "Krakow": "Cracovia",
    "Kraków": "Cracovia",
    "Montréal": "Montreal",
    "Dublin": "Dublín",
    "Alava": "Vitoria",
    "São Pedro": "Mindelo",  # Cesária Évora airport, in São Pedro on São Vicente
}


@dataclass(frozen=True)
class Window:
    """Where the window is and what it sees: the rooftop line as (bearing, elevation) pairs from left to right."""

    latitude: float
    longitude: float
    eye_altitude_m: float  # above mean sea level
    geoid_height_m: float  # GNSS heights are measured from the ellipsoid, this far below mean sea level here
    place: str
    rooftops: tuple[tuple[float, float], ...]  # bearings increase from left to right, past 360 across north

    def horizon(self, bearing: float) -> float | None:
        """Return the rooftop elevation at ``bearing``, or None when the window does not look that way."""
        first, last = self.rooftops[0][0], self.rooftops[-1][0]
        bearing %= 360
        if bearing < first:
            bearing += 360
        if bearing > last:
            return None
        for (left, low), (right, high) in zip(self.rooftops, self.rooftops[1:]):
            if left <= bearing <= right:
                return low if right == left else low + (high - low) * (bearing - left) / (right - left)
        return None

    def sees(self, bearing: float, elevation: float, distance_m: float) -> bool:
        """Whether something at these angles and distance is in view above the rooftops."""
        horizon = self.horizon(bearing)
        return horizon is not None and elevation >= horizon + CLEARANCE_DEG and distance_m <= MAX_DISTANCE_M


def load_window(path: Path) -> Window:
    """Read the window file; raises ValueError (or OSError) when it is missing or malformed."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("the window file must hold a JSON object")
    rooftops: list[tuple[float, float]] = []
    for pair in raw.get("rooftops") or []:
        bearing, elevation = float(pair[0]), float(pair[1])
        while rooftops and bearing < rooftops[-1][0]:
            bearing += 360
        rooftops.append((bearing, elevation))
    if len(rooftops) < 2:
        raise ValueError("the window file needs at least two rooftop points")
    return Window(
        latitude=float(raw["latitude"]),
        longitude=float(raw["longitude"]),
        eye_altitude_m=float(raw.get("eye_altitude_m", 0.0)),
        geoid_height_m=float(raw.get("geoid_height_m", 0.0)),
        place=str(raw.get("place") or ""),
        rooftops=tuple(rooftops),
    )


@dataclass(frozen=True)
class Aircraft:
    """One aircraft from the feed, with its altitude above mean sea level."""

    hex: str
    callsign: str
    registration: str
    type_code: str
    latitude: float
    longitude: float
    altitude_m: float
    speed_mps: float
    track_deg: float
    climb_mps: float


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def parse_aircraft(body: Any, geoid_height_m: float) -> list[Aircraft]:
    """Return the airborne aircraft with a position and altitude in an adsb.lol answer."""
    found = []
    for entry in body.get("ac") or [] if isinstance(body, dict) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("hex"), str):
            continue
        latitude, longitude = _number(entry.get("lat")), _number(entry.get("lon"))
        if latitude is None or longitude is None or entry.get("alt_baro") == "ground":
            continue
        geometric, barometric = _number(entry.get("alt_geom")), _number(entry.get("alt_baro"))
        if geometric is not None:
            altitude_m = geometric * FEET - geoid_height_m
        elif barometric is not None:
            altitude_m = barometric * FEET
        else:
            continue
        climb = _number(entry.get("geom_rate"))
        climb = _number(entry.get("baro_rate")) if climb is None else climb
        found.append(
            Aircraft(
                hex=entry["hex"],
                callsign=str(entry.get("flight") or "").strip(),
                registration=str(entry.get("r") or "").strip(),
                type_code=str(entry.get("t") or "").strip(),
                latitude=latitude,
                longitude=longitude,
                altitude_m=altitude_m,
                speed_mps=(_number(entry.get("gs")) or 0.0) * KNOTS,
                track_deg=_number(entry.get("track")) or 0.0,
                climb_mps=(climb or 0.0) * FEET / 60,
            )
        )
    return found


def look_angles(window: Window, latitude: float, longitude: float, altitude_m: float) -> tuple[float, float, float]:
    """Return the bearing and elevation (degrees) and distance (m) of a point seen from the window."""
    lat1, lon1, lat2, lon2 = map(math.radians, (window.latitude, window.longitude, latitude, longitude))
    dlon = lon2 - lon1
    bearing = math.degrees(
        math.atan2(
            math.sin(dlon) * math.cos(lat2),
            math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon),
        )
    )
    half = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    distance = 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(half)))
    drop = distance**2 / (2 * SIGHT_RADIUS_M)
    elevation = math.degrees(math.atan2(altitude_m - window.eye_altitude_m - drop, distance))
    return bearing % 360, elevation, distance


def projected(aircraft: Aircraft, seconds: float) -> tuple[float, float, float]:
    """Return where ``aircraft`` will be after ``seconds`` at its current speed, track and climb."""
    travelled = aircraft.speed_mps * seconds
    track = math.radians(aircraft.track_deg)
    latitude = aircraft.latitude + math.degrees(travelled * math.cos(track) / EARTH_RADIUS_M)
    longitude = aircraft.longitude + math.degrees(
        travelled * math.sin(track) / (EARTH_RADIUS_M * math.cos(math.radians(aircraft.latitude)))
    )
    return latitude, longitude, aircraft.altitude_m + aircraft.climb_mps * seconds


def moved(aircraft: Aircraft, seconds: float) -> Aircraft:
    """Return ``aircraft`` where it will be after ``seconds``."""
    latitude, longitude, altitude_m = projected(aircraft, seconds)
    return replace(aircraft, latitude=latitude, longitude=longitude, altitude_m=altitude_m)


@dataclass(frozen=True)
class FeedAnswer:
    """The aircraft near the window, and how many requests the feed allows until ``reset_s`` from now."""

    aircraft: list[Aircraft]
    remaining: int | None = None
    reset_s: float | None = None


def seconds_until_seen(window: Window, aircraft: Aircraft) -> float | None:
    """Return 0 when ``aircraft`` is in view, the seconds until it will be (up to LEAD_S), else None."""
    steps = int(LEAD_S / LEAD_STEP_S)
    for step in range(steps + 1):
        seconds = step * LEAD_STEP_S
        if window.sees(*look_angles(window, *projected(aircraft, seconds))):
            return seconds
    return None


@dataclass(frozen=True)
class Route:
    """Who flies a callsign and between which cities (Spanish names)."""

    airline: str
    origin: str
    destination: str
    # (latitude, longitude) of the origin and destination airports, when adsbdb gives them
    ends: tuple[tuple[float, float], tuple[float, float]] | None = None


def parse_route(body: Any) -> Route | None:
    """Return the route in an adsbdb callsign answer, or None when it has none."""
    route = (body.get("response") or {}) if isinstance(body, dict) else {}
    flight = route.get("flightroute") if isinstance(route, dict) else None
    if not isinstance(flight, dict):
        return None

    def city(end: Any) -> str:
        name = str(end.get("municipality") or "") if isinstance(end, dict) else ""
        # adsbdb adds the airport's district ("Agadir (Temsia)", "Toulouse/Blagnac", "Arnavutköy, Istanbul") and
        # "Island" ("Lanzarote Island"); the city is the rest.
        name = re.sub(r"\s*\(.*?\)", "", name).split("/")[0].split(",")[-1].strip()
        name = re.sub(r"\s+Island$", "", name)
        # It capitalises every word ("Belo Horizonte", but also "Santa Cruz De La Sierra"); a first word stays.
        name = " ".join(
            word.lower() if index and word in ("De", "Da", "Do", "Del", "La", "Las", "Los") else word
            for index, word in enumerate(name.split())
        )
        return CITY_NAMES.get(name, name)

    def place(end: Any) -> tuple[float, float] | None:
        if not isinstance(end, dict):
            return None
        latitude, longitude = _number(end.get("latitude")), _number(end.get("longitude"))
        return None if latitude is None or longitude is None else (latitude, longitude)

    airline = flight.get("airline")
    start, end = place(flight.get("origin")), place(flight.get("destination"))
    return Route(
        airline=str(airline.get("name") or "") if isinstance(airline, dict) else "",
        origin=city(flight.get("origin")),
        destination=city(flight.get("destination")),
        ends=(start, end) if start is not None and end is not None else None,
    )


def _ground_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    half = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(half)))


def route_fits(route: Route, aircraft: Aircraft) -> bool:
    """Return whether ``aircraft`` is roughly on its way from the route's origin to its destination.

    Adsbdb looks routes up by callsign, and airlines reuse callsigns (Wizz Air's WZZ5GT, listed as Barcelona to
    Larnaca, took off from Lisbon on 2026-12-02): a plane far off the line between the two airports is on another
    flight. Without the airports' positions the route is trusted.
    """
    if route.ends is None:
        return True
    start, end = route.ends
    here = (aircraft.latitude, aircraft.longitude)
    direct = _ground_m(start, end)
    detour = _ground_m(start, here) + _ground_m(here, end) - direct
    return detour <= ROUTE_DETOUR_M + ROUTE_DETOUR_SHARE * direct


def parse_aircraft_type(body: Any) -> str | None:
    """Return an aircraft's maker and model from an adsbdb aircraft answer ("Embraer Phenom 300"), or None."""
    found = (body.get("response") or {}) if isinstance(body, dict) else {}
    aircraft = found.get("aircraft") if isinstance(found, dict) else None
    if not isinstance(aircraft, dict) or not str(aircraft.get("type") or "").strip():
        return None
    # "PHENOM 300" becomes "Phenom 300", but codes such as "A320 214SL" stay as they are.
    model, maker = (
        " ".join(
            word.title() if word.isalpha() and word.isupper() and len(word) > 3 else word for word in text.split()
        )
        for text in (str(aircraft["type"]), str(aircraft.get("manufacturer") or ""))
    )
    return model if not maker or model.lower().startswith(maker.lower()) else f"{maker} {model}"


def _thousands(value: int) -> str:
    return f"{value:,}".replace(",", ".")


def card_text(aircraft: Aircraft, route: Route | None, window: Window, type_name: str | None = None) -> dict[str, str]:
    """Return the card's words for ``aircraft`` as it is now: airline (full name), type, route, height, distance."""
    airline = AIRLINE_NAMES.get(aircraft.callsign[:3]) if aircraft.callsign[:3].isalpha() else None
    _, _, distance = look_angles(window, aircraft.latitude, aircraft.longitude, aircraft.altitude_m)
    height = max(0, round(aircraft.altitude_m / 10) * 10)
    away = f"{distance / 1000:.1f}".replace(".", ",") if distance < 9950 else str(round(distance / 1000))
    return {
        "airline": airline or (route.airline if route is not None else ""),
        "aircraft": type_name or TYPE_NAMES.get(aircraft.type_code, aircraft.type_code),
        "origin": route.origin if route is not None else "",
        "destination": route.destination if route is not None else "",
        "facts": f"{_thousands(height)} m  ·  {away} km",
    }


def sun_elevation(latitude: float, longitude: float, moment: datetime) -> float:
    """Return the sun's elevation in degrees at a place and moment (to about half a degree; ``moment`` aware)."""
    hours = moment.astimezone(UTC)
    day = hours.timetuple().tm_yday
    year = 2 * math.pi / 365 * (day - 1 + (hours.hour + hours.minute / 60 - 12) / 24)
    declination = (
        0.006918
        - 0.399912 * math.cos(year)
        + 0.070257 * math.sin(year)
        - 0.006758 * math.cos(2 * year)
        + 0.000907 * math.sin(2 * year)
        - 0.002697 * math.cos(3 * year)
        + 0.00148 * math.sin(3 * year)
    )
    equation = 229.18 * (
        0.000075
        + 0.001868 * math.cos(year)
        - 0.032077 * math.sin(year)
        - 0.014615 * math.cos(2 * year)
        - 0.040849 * math.sin(2 * year)
    )
    solar_minutes = hours.hour * 60 + hours.minute + hours.second / 60 + equation + 4 * longitude
    hour_angle = math.radians(solar_minutes / 4 - 180)
    lat = math.radians(latitude)
    sine = math.sin(lat) * math.sin(declination) + math.cos(lat) * math.cos(declination) * math.cos(hour_angle)
    return math.degrees(math.asin(max(-1.0, min(1.0, sine))))


def sighting(window: Window, aircraft: Aircraft, moment: datetime) -> tuple[str, str]:
    """Return the card's heading and a hint of what there is to see: a far plane is a dot, at night only lights."""
    _, _, distance = look_angles(window, aircraft.latitude, aircraft.longitude, aircraft.altitude_m)
    far = math.hypot(distance, aircraft.altitude_m - window.eye_altitude_m) > FAR_M
    dark = sun_elevation(window.latitude, window.longitude, moment) < DARK_SUN_DEG
    if far and dark:
        note = "solo sus luces, muy lejos"
    elif dark:
        note = "de noche: busca sus luces"
    elif far:
        note = "un puntito o su estela"
    else:
        note = ""
    return (FAR_HEADING if far else NEAR_HEADING), note


def lisbon_end(aircraft: Aircraft) -> str:
    """Return "origin" for a plane just off Lisbon's runway, "destination" for one about to land there, else ""."""
    away = _ground_m(LISBON_AIRPORT, (aircraft.latitude, aircraft.longitude))
    if aircraft.climb_mps >= CLIMBING_MPS and aircraft.altitude_m <= LOW_M and away <= NEAR_AIRPORT_M:
        return "origin"
    if aircraft.climb_mps <= -CLIMBING_MPS and aircraft.altitude_m <= LANDING_LOW_M and away <= LANDING_NEAR_M:
        return "destination"
    return ""


def short_airline(name: str) -> str:
    """Return the name people use for an airline ("TAP" for "TAP Portugal"), or ``name`` itself."""
    return SHORT_AIRLINE_NAMES.get(name, name)


def path_ahead(window: Window, aircraft: Aircraft) -> list[tuple[float, float]]:
    """Return where ``aircraft`` will cross the view over the next PATH_S, as (bearing, elevation) pairs.

    Bearings follow the rooftop line's (past 360 across north). The path stops where the plane would leave the view
    or drop behind the rooftops; it is a straight line at the current speed, track and climb.
    """
    first = window.rooftops[0][0]
    path: list[tuple[float, float]] = []
    for step in range(int(PATH_S / PATH_STEP_S) + 1):
        bearing, elevation, _ = look_angles(window, *projected(aircraft, step * PATH_STEP_S))
        horizon = window.horizon(bearing)
        if horizon is None or elevation < horizon:
            if path:
                break
            continue  # not in view yet (the card can go up a little early)
        path.append((bearing + 360 if bearing < first else bearing, elevation))
    return path


def plane_subject(text: dict[str, str]) -> str:
    """Return what to draw for a card: its type in its airline's livery, or plain white without an airline."""
    if text["airline"]:
        return f"{text['aircraft']} in {text['airline']} livery"
    return f"{text['aircraft']} in a plain white livery with no airline markings"


class WindowPlanes:
    """Keeps the e-ink screen on the plane in view of the window, and on the resting card when there is none."""

    def __init__(
        self,
        display: EInkDisplay,
        window: Window,
        fetch_aircraft: Callable[[], Awaitable[FeedAnswer]],
        fetch_route: Callable[[str], Awaitable[Route | None]],
        fetch_type: Callable[[str], Awaitable[str | None]],
        *,
        privacy_on: Callable[[], bool] = lambda: PRIVACY.on,
        now: Callable[[], datetime] = datetime.now,
        clock: Callable[[], float] = time.monotonic,
        routes_log: Path | None = None,
    ) -> None:
        """Watch ``window`` with ``fetch_aircraft``; look up routes by callsign and unknown types by hex code."""
        self._display = display
        self._window = window
        self._fetch_aircraft = fetch_aircraft
        self._fetch_route = fetch_route
        self._fetch_type = fetch_type
        self._privacy_on = privacy_on
        self._now = now
        self._clock = clock
        self._routes_log = routes_log
        self._shown: str | None = None  # the hex code of the plane on the screen
        self._card: dict[str, str] = {}
        self._path: list[tuple[float, float]] = []
        self._subject: str | None = None
        self._has_picture = False
        self._left_at: float | None = None
        self._shown_at: dict[str, float] = {}
        self._day: date | None = None
        self._seen_today: set[str] = set()
        self._routes: dict[str, Route | None] = {}
        self._types: dict[str, str | None] = {}
        self._not_drawn: set[str] = set()
        self._drawing: asyncio.Task[None] | None = None
        self._failing = False
        self._sky: list[Aircraft] = []  # the last answer, as it was then
        self._sky_at = -math.inf
        self._next_feed = -math.inf

    async def run(self) -> None:
        """Watch until cancelled."""
        logger.info("Planes out the window enabled")
        while True:
            try:
                delay = await self.check()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # the watcher must outlive any one bad answer
                logger.warning("Window planes check failed: %s", type(error).__name__)
                delay = FAILED_POLL_S
            await asyncio.sleep(delay)

    async def check(self) -> float:
        """Look at the sky once, update the screen, and return the seconds until the next look."""
        today = self._now().date()
        if today != self._day:
            self._day, self._seen_today, self._routes, self._types = today, set(), {}, {}
            self._not_drawn = set()
        owner = self._display.owner()
        if self._privacy_on():
            if owner == "plane":
                self._display.show_home()
            self._shown = None
            return POLL_S
        if owner != "plane":
            if self._shown is not None:  # something else took the screen; the plane may show again after it
                self._shown_at.pop(self._shown, None)
            self._shown = None
            if owner != "home":
                return POLL_S
        moment = self._now()
        if not WATCH_FROM <= moment.time() < WATCH_UNTIL:
            if owner == "plane":
                self._display.show_home()
            self._shown = None
            return 60.0
        now = self._clock()
        if now >= self._next_feed:
            try:
                answer = await self._fetch_aircraft()
            except (httpx.HTTPError, ValueError) as error:
                log = logger.debug if self._failing else logger.warning
                log("Plane feed unavailable: %s", type(error).__name__)
                self._failing = True
                self._next_feed = now + _retry_after(error)
                return POLL_S
            self._failing = False
            self._sky, self._sky_at = answer.aircraft, now
            self._next_feed = now + self._feed_gap(moment, answer)
        if now - self._sky_at > MAX_FEED_GAP_S + LEAD_S:
            self._sky = []  # too old to project
        aircraft = [moved(plane, now - self._sky_at) for plane in self._sky]
        coming = sorted(
            (
                (eta, plane)
                for plane in aircraft
                if plane.hex == self._shown or now - self._shown_at.get(plane.hex, -math.inf) >= SHOWN_AGAIN_AFTER_S
                if (eta := seconds_until_seen(self._window, plane)) is not None
            ),
            key=lambda pair: pair[0],
        )
        current = next((plane for _, plane in coming if plane.hex == self._shown), None)
        if current is not None:
            self._left_at = None
            closer = self._much_closer(current, [plane for eta, plane in coming if eta == 0])
            if closer is not None:
                await self._show(0.0, closer)
                return POLL_S
            if not self._has_picture and self._subject is not None:
                picture = self._display.kept_drawing(self._subject, PLANES_DIR)
                if picture is not None:  # its drawing has just been made
                    self._has_picture = True
                    self._display.show(self._render(picture), owner="plane")
            return POLL_S
        if coming:
            await self._show(*coming[0])
        elif owner == "plane":
            self._left_at = self._left_at if self._left_at is not None else now
            if self._shown is None or now - self._left_at >= TAIL_S:  # None: a card from before a restart
                logger.info("No plane in view; back to the resting card")
                self._display.show_home()
                self._shown = None
        return POLL_S

    def _feed_gap(self, moment: datetime, answer: FeedAnswer) -> float:
        """Return the seconds until the next request, spreading what the feed allows over the rest of the watch."""
        if answer.remaining is None:
            watch_s = datetime.combine(moment.date(), WATCH_UNTIL) - datetime.combine(moment.date(), WATCH_FROM)
            return min(MAX_FEED_GAP_S, watch_s.total_seconds() / (KEY_DAILY_REQUESTS - FEED_RESERVE))
        watch_left = (datetime.combine(moment.date(), WATCH_UNTIL) - moment).total_seconds()
        if answer.reset_s is not None:
            watch_left = min(watch_left, answer.reset_s)
        usable = answer.remaining - FEED_RESERVE
        if usable <= 0:
            return answer.reset_s if answer.reset_s is not None else MAX_FEED_GAP_S
        return min(MAX_FEED_GAP_S, max(POLL_S, watch_left / usable))

    def _much_closer(self, current: Aircraft, in_view: list[Aircraft]) -> Aircraft | None:
        """Return a plane in view at under half the current one's distance: the one people are looking at."""

        def distance(plane: Aircraft) -> float:
            return look_angles(self._window, plane.latitude, plane.longitude, plane.altitude_m)[2]

        nearest = min(in_view, key=distance, default=None)
        if nearest is None or nearest.hex == current.hex or distance(nearest) * 2 >= distance(current):
            return None
        return nearest

    async def _show(self, eta: float, aircraft: Aircraft) -> None:
        found = route = await self._route(aircraft.callsign)
        status = "none" if route is None or not (route.origin and route.destination) else "trusted"
        if route is not None and status == "trusted" and not route_fits(route, aircraft):
            logger.info("The callsign's route does not pass here; left off the card")
            route = replace(route, origin="", destination="")  # the airline is still the callsign's
            status = "off_route"
        end = lisbon_end(aircraft)
        if status != "trusted" and end:
            base = route or Route("", "", "")
            route = replace(base, origin="Lisboa") if end == "origin" else replace(base, destination="Lisboa")
        self._log_route(aircraft, found, status, end)
        type_name = TYPE_NAMES.get(aircraft.type_code) or await self._type_name(aircraft.hex)
        entering = moved(aircraft, eta)
        text = card_text(entering, route, self._window, type_name)  # once in view
        self._seen_today.add(aircraft.hex)
        moment = self._now()
        heading, note = sighting(self._window, entering, moment.astimezone())
        footer = [aircraft.registration, f"Nº {len(self._seen_today)} de hoy", self._window.place]
        self._card = {
            **text,
            "airline": short_airline(text["airline"]),
            "heading": heading,
            "note": note,
            "stamp": f"{moment.day} {MONTHS[moment.month - 1]} {moment.year}  ·  {moment:%H:%M}",
            "footer": "  ·  ".join(part for part in footer if part),
        }
        self._subject = plane_subject(text) if type_name else None  # a bare type code is not drawn
        picture = None
        if self._subject is not None:
            picture = self._display.kept_drawing(self._subject, PLANES_DIR)
            if picture is None:
                self._draw(self._subject)
        self._has_picture = picture is not None
        self._path = path_ahead(self._window, entering)
        self._display.show(self._render(picture), owner="plane")
        self._shown, self._left_at = aircraft.hex, None
        self._shown_at[aircraft.hex] = self._clock()
        logger.info("Plane card shown (%s)", "with its drawing" if picture is not None else "no drawing")
        logger.debug("Plane card: %s %s", aircraft.callsign, aircraft.type_code)

    def _log_route(self, aircraft: Aircraft, found: Route | None, status: str, end: str) -> None:
        """Add a line to the routes log: how often routes are missing or wrong decides whether to pay for them."""
        if self._routes_log is None:
            return
        line = {
            "at": self._now().astimezone().isoformat(timespec="seconds"),
            "hex": aircraft.hex,
            "callsign": aircraft.callsign,
            "registration": aircraft.registration,
            "status": status,
            "route": [found.origin, found.destination] if found is not None else None,
            "lisbon_end": end or None,
            "position": [round(aircraft.latitude, 4), round(aircraft.longitude, 4)],
            "altitude_m": round(aircraft.altitude_m),
            "climb_mps": round(aircraft.climb_mps, 1),
        }
        try:
            self._routes_log.parent.mkdir(parents=True, exist_ok=True)
            with self._routes_log.open("a", encoding="utf-8") as log:
                log.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError as error:
            logger.info("Routes log not written: %s", type(error).__name__)

    def _render(self, picture: Image.Image | None) -> bytes:
        return render_window_plane(picture, **self._card, skyline=self._window.rooftops, path=self._path)

    async def _route(self, callsign: str) -> Route | None:
        if not callsign:
            return None
        if callsign not in self._routes:
            try:
                self._routes[callsign] = await self._fetch_route(callsign)
            except (httpx.HTTPError, ValueError) as error:
                logger.info("Route lookup failed: %s", type(error).__name__)
                return None
        return self._routes[callsign]

    async def _type_name(self, hex_code: str) -> str | None:
        if hex_code not in self._types:
            try:
                self._types[hex_code] = await self._fetch_type(hex_code)
            except (httpx.HTTPError, ValueError) as error:
                logger.info("Aircraft lookup failed: %s", type(error).__name__)
                return None
        return self._types[hex_code]

    def _draw(self, subject: str) -> None:
        """Start drawing ``subject`` in the background, one at a time, trying each subject once a day."""
        if subject in self._not_drawn or (self._drawing is not None and not self._drawing.done()):
            return
        self._not_drawn.add(subject)

        async def draw() -> None:
            try:
                await self._display.drawing(subject, PLANES_DIR)
                logger.info("Plane drawn for the library")
            except Exception as error:  # a failed drawing leaves the card without one
                logger.warning("Plane drawing failed: %s", type(error).__name__)

        self._drawing = asyncio.create_task(draw())


def _retry_after(error: Exception) -> float:
    """Return how long to wait after a failed request: the feed's Retry-After when it is over quota."""
    if isinstance(error, httpx.HTTPStatusError):
        try:
            return max(FAILED_POLL_S, float(error.response.headers.get("retry-after") or 0))
        except ValueError:
            pass
    return FAILED_POLL_S


def _header_number(headers: httpx.Headers, name: str) -> float | None:
    """Return the first number of a rate-limit header ("500, 500;w=86400" gives 500), or None."""
    try:
        return float((headers.get(name) or "").split(",")[0].split(";")[0])
    except ValueError:
        return None


def adsb_fetcher(
    window: Window, api_key: str | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> Callable[[], Awaitable[FeedAnswer]]:
    """Return a fetch for the aircraft near ``window``, asked at its position rounded to about 1 km."""
    url = FEED_URL.format(latitude=window.latitude, longitude=window.longitude, radius=FEED_RADIUS_NM)
    headers = {"User-Agent": USER_AGENT, **({"x-api-key": api_key} if api_key else {})}

    async def fetch() -> FeedAnswer:
        async with httpx.AsyncClient(timeout=FETCH_TIMEOUT_S, transport=transport, headers=headers) as client:
            response = await client.get(url)
            response.raise_for_status()
            remaining = _header_number(response.headers, "x-ratelimit-remaining")
            return FeedAnswer(
                parse_aircraft(response.json(), window.geoid_height_m),
                remaining=None if remaining is None else int(remaining),
                reset_s=_header_number(response.headers, "x-ratelimit-reset"),
            )

    return fetch


def route_fetcher(transport: httpx.AsyncBaseTransport | None = None) -> Callable[[str], Awaitable[Route | None]]:
    """Return a lookup of a callsign's route on adsbdb."""

    async def fetch(callsign: str) -> Route | None:
        async with httpx.AsyncClient(
            timeout=FETCH_TIMEOUT_S, transport=transport, headers={"User-Agent": USER_AGENT}
        ) as client:
            response = await client.get(ROUTE_URL.format(callsign=callsign))
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return parse_route(response.json())

    return fetch


def aircraft_type_fetcher(transport: httpx.AsyncBaseTransport | None = None) -> Callable[[str], Awaitable[str | None]]:
    """Return a lookup of an aircraft's maker and model on adsbdb, by its hex code."""

    async def fetch(hex_code: str) -> str | None:
        async with httpx.AsyncClient(
            timeout=FETCH_TIMEOUT_S, transport=transport, headers={"User-Agent": USER_AGENT}
        ) as client:
            response = await client.get(AIRCRAFT_URL.format(hex=hex_code))
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return parse_aircraft_type(response.json())

    return fetch
