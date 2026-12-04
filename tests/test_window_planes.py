"""Tests for showing the planes seen from the window on the e-ink screen."""

import io
import json
import math
import base64
import asyncio
from types import SimpleNamespace
from typing import Any
from pathlib import Path
from datetime import UTC, datetime

import httpx
import pytest
from PIL import Image, ImageDraw

from reachy_mini_conversation_app.eink_display import PLANES_DIR, EInkDisplay, render_text
from reachy_mini_conversation_app.window_planes import (
    POLL_S,
    TAIL_S,
    FAILED_POLL_S,
    SHOWN_AGAIN_AFTER_S,
    Route,
    Window,
    Aircraft,
    FeedAnswer,
    WindowPlanes,
    sighting,
    card_text,
    lisbon_end,
    path_ahead,
    route_fits,
    load_window,
    look_angles,
    parse_route,
    adsb_fetcher,
    plane_subject,
    route_fetcher,
    short_airline,
    sun_elevation,
    parse_aircraft,
    seconds_until_seen,
    parse_aircraft_type,
    aircraft_type_fetcher,
)


WINDOW = Window(
    latitude=38.7798,
    longitude=-9.0969,
    eye_altitude_m=30.0,
    geoid_height_m=55.0,
    place="Parque das Nações, Lisboa",
    rooftops=((300.0, 5.0), (360.0, 3.0), (390.0, 5.0)),  # WNW across north to NNE
)


def _offset(bearing: float, distance_m: float) -> tuple[float, float]:
    """Return the position ``distance_m`` from the window toward ``bearing``."""
    north = distance_m * math.cos(math.radians(bearing))
    east = distance_m * math.sin(math.radians(bearing))
    latitude = WINDOW.latitude + math.degrees(north / 6_371_000)
    longitude = WINDOW.longitude + math.degrees(east / (6_371_000 * math.cos(math.radians(WINDOW.latitude))))
    return latitude, longitude


def _entry(
    hex_code: str = "4951d2",
    *,
    bearing: float = 0.0,
    distance_m: float = 5000.0,
    altitude_ft: float = 3000.0,
    track: float = 90.0,
    speed_kt: float = 0.0,
    callsign: str = "TAP231P ",
    type_code: str = "A21N",
    **extra: Any,
) -> dict[str, Any]:
    latitude, longitude = _offset(bearing, distance_m)
    return {
        "hex": hex_code,
        "flight": callsign,
        "r": "CS-TXI",
        "t": type_code,
        "lat": latitude,
        "lon": longitude,
        "alt_baro": altitude_ft,
        "alt_geom": altitude_ft + 55 / 0.3048,  # GNSS height: the geoid sits 55 m above the ellipsoid here
        "gs": speed_kt,
        "track": track,
        **extra,
    }


def _aircraft(**kwargs: Any) -> Aircraft:
    return parse_aircraft({"ac": [_entry(**kwargs)]}, WINDOW.geoid_height_m)[0]


def test_the_window_file_reads_a_rooftop_line_across_north(tmp_path: Path) -> None:
    """Bearings run left to right and wrap past north; the rooftops are interpolated, nothing outside the view."""
    path = tmp_path / "window.json"
    path.write_text(
        json.dumps(
            {
                "latitude": 38.7798,
                "longitude": -9.0969,
                "eye_altitude_m": 30,
                "geoid_height_m": 55,
                "place": "Parque das Nações, Lisboa",
                "rooftops": [[300, 5], [0, 3], [30, 5]],
            }
        ),
        encoding="utf-8",
    )

    window = load_window(path)

    assert window.rooftops == ((300.0, 5.0), (360.0, 3.0), (390.0, 5.0))
    assert window.horizon(330) == pytest.approx(4.0)
    assert window.horizon(15) == pytest.approx(4.0)
    assert window.horizon(180) is None and window.horizon(299) is None


@pytest.mark.parametrize("body", ['{"latitude": 1, "longitude": 2, "rooftops": [[0, 1]]}', "[]", '{"rooftops": []}'])
def test_a_malformed_window_file_is_refused(tmp_path: Path, body: str) -> None:
    """Too few rooftop points or a missing position is an error, never a window that sees everything."""
    path = tmp_path / "window.json"
    path.write_text(body, encoding="utf-8")
    with pytest.raises((ValueError, KeyError)):
        load_window(path)


def test_look_angles_measure_from_the_window() -> None:
    """A point 5 km north and 1,000 m up is due north, about 11° above level."""
    bearing, elevation, distance = look_angles(WINDOW, *_offset(0, 5000), 1000)

    assert bearing == pytest.approx(0, abs=0.1) or bearing == pytest.approx(360, abs=0.1)
    assert distance == pytest.approx(5000, rel=0.001)
    assert elevation == pytest.approx(math.degrees(math.atan2(970 - 5000**2 / (2 * 6_371_000 / 0.87), 5000)), abs=0.01)


def test_the_feed_gives_airborne_aircraft_with_their_height_above_sea_level() -> None:
    """GNSS height loses the geoid; pressure altitude is the fallback; ground and position-less entries are dropped."""
    body = {
        "ac": [
            _entry("a", altitude_ft=1000, geom_rate=1200),
            {**_entry("b", altitude_ft=2000), "alt_geom": None},
            _entry("c", alt_baro="ground"),
            {"hex": "d", "alt_baro": 5000},
            "garbage",
        ]
    }

    found = parse_aircraft(body, 55.0)

    assert [plane.hex for plane in found] == ["a", "b"]
    assert found[0].altitude_m == pytest.approx(304.8)
    assert found[0].climb_mps == pytest.approx(1200 * 0.3048 / 60)
    assert found[1].altitude_m == pytest.approx(609.6)
    assert found[0].callsign == "TAP231P" and found[0].type_code == "A21N"


def test_a_plane_in_view_is_seen_now_and_one_heading_in_soon() -> None:
    """In view now is 0 s; one flying into the view within 30 s is seen early; one flying away never."""
    assert seconds_until_seen(WINDOW, _aircraft(bearing=0)) == 0
    # 5 km out at 285°, 15° left of the view, flying east at 250 kt: in view within half a minute.
    approaching = _aircraft(bearing=285, track=20, speed_kt=250)
    eta = seconds_until_seen(WINDOW, approaching)
    assert eta is not None and 0 < eta <= 30
    assert seconds_until_seen(WINDOW, _aircraft(bearing=285, track=250, speed_kt=250)) is None


def test_planes_behind_the_rooftops_or_far_away_are_not_in_view() -> None:
    """Low and far planes are hidden by the buildings; south is outside the window; 40 km is too far."""
    assert seconds_until_seen(WINDOW, _aircraft(bearing=0, distance_m=20_000, altitude_ft=1500)) is None
    assert seconds_until_seen(WINDOW, _aircraft(bearing=180)) is None
    assert seconds_until_seen(WINDOW, _aircraft(bearing=0, distance_m=40_000, altitude_ft=38_000)) is None


def test_routes_name_the_cities_in_spanish() -> None:
    """Adsbdb's English city names become the Spanish ones; an unknown callsign has no route."""
    body = {
        "response": {
            "flightroute": {
                "airline": {"name": "TAP Portugal"},
                "origin": {"municipality": "Lisbon"},
                "destination": {"municipality": "Washington"},
            }
        }
    }
    assert parse_route(body) == Route("TAP Portugal", "Lisboa", "Washington")
    assert parse_route({"response": "unknown callsign"}) is None


def test_adsbdb_city_names_lose_their_districts_and_islands() -> None:
    """The airport's district, "Island" and a wrongly lower-cased first word are cleaned up before translating."""

    def city(name: str) -> str:
        route = parse_route({"response": {"flightroute": {"origin": {"municipality": name}, "destination": {}}}})
        assert route is not None
        return route.origin

    assert city("Arnavutköy, Istanbul") == "Estambul"
    assert city("Toulouse/Blagnac") == "Toulouse"
    assert city("Agadir (Temsia)") == "Agadir"
    assert city("Lanzarote Island") == "Lanzarote"
    assert city("Los Angeles") == "Los Ángeles"
    assert city("Santa Cruz De La Sierra") == "Santa Cruz de la Sierra"
    assert (city("Kraków"), city("Montréal"), city("Dublin"), city("São Pedro")) == (
        "Cracovia",
        "Montreal",
        "Dublín",
        "Mindelo",
    )


def test_a_route_that_does_not_pass_here_is_another_flight() -> None:
    """A reused callsign's route (Barcelona to Larnaca on a Lisbon departure) is caught by its airports' positions."""
    body = {
        "response": {
            "flightroute": {
                "airline": {"name": "Wizz Air"},
                "origin": {"municipality": "Barcelona", "latitude": 41.2971, "longitude": 2.07846},
                "destination": {"municipality": "Larnaca", "latitude": 34.875099, "longitude": 33.624901},
            }
        }
    }
    wrong = parse_route(body)
    assert wrong is not None and wrong.ends == ((41.2971, 2.07846), (34.875099, 33.624901))
    departing = _aircraft(distance_m=4800, altitude_ft=2200, callsign="WZZ5GT")
    assert not route_fits(wrong, departing)
    lisbon, funchal, london = (38.7813, -9.1359), (32.6979, -16.7745), (51.47, -0.4543)
    assert route_fits(Route("TAP Portugal", "Lisboa", "Funchal", (lisbon, funchal)), departing)
    assert route_fits(Route("easyJet", "Londres", "Funchal", (london, funchal)), departing)  # an overflight
    assert route_fits(Route("TAP Portugal", "Lisboa", "Funchal"), departing)  # no positions: trusted


def test_a_plane_low_near_the_airport_has_just_left_or_is_about_to_land() -> None:
    """Climbing below 2,500 m near Lisbon airport is a departure, descending an arrival; level or high says nothing."""
    assert lisbon_end(_aircraft(distance_m=4800, altitude_ft=2200, geom_rate=2500)) == "origin"
    assert lisbon_end(_aircraft(distance_m=4800, altitude_ft=2200, geom_rate=-800)) == "destination"
    assert lisbon_end(_aircraft(distance_m=4800, altitude_ft=2200)) == ""
    assert lisbon_end(_aircraft(distance_m=4800, altitude_ft=20_000, geom_rate=2500)) == ""
    assert lisbon_end(_aircraft(distance_m=40_000, altitude_ft=2200, geom_rate=2500)) == ""
    assert lisbon_end(_aircraft(distance_m=20_000, altitude_ft=15_000, geom_rate=-1000)) == "destination"
    assert lisbon_end(_aircraft(distance_m=20_000, altitude_ft=15_000, geom_rate=1000)) == ""  # climbing that high
    assert lisbon_end(_aircraft(distance_m=60_000, altitude_ft=12_000, geom_rate=-1000)) == ""


def test_the_card_words_are_spanish_with_metres() -> None:
    """The airline's own name, the type's full name, the route, and height and distance in metres."""
    text = card_text(_aircraft(altitude_ft=1935, distance_m=4380), Route("TAP Portugal", "Lisboa", "Funchal"), WINDOW)

    assert text == {
        "airline": "TAP Air Portugal",
        "aircraft": "Airbus A321neo",
        "origin": "Lisboa",
        "destination": "Funchal",
        "facts": "590 m  ·  4,4 km",
    }
    high = card_text(_aircraft(altitude_ft=38_000, distance_m=800, callsign="", type_code="ZZZZ"), None, WINDOW)
    assert high["facts"] == "11.580 m  ·  0,8 km"
    far = card_text(_aircraft(altitude_ft=38_000, distance_m=23_600), None, WINDOW)
    assert far["facts"].endswith("  ·  24 km")
    assert (high["airline"], high["aircraft"]) == ("", "ZZZZ")


def test_the_card_uses_the_short_airline_name_people_use() -> None:
    """The card says TAP and easyJet; an airline not on the list keeps its own name."""
    assert short_airline("TAP Air Portugal") == short_airline("TAP Portugal") == "TAP"
    assert short_airline("easyJet Europe") == "easyJet"
    assert short_airline("Air France") == "Air France"
    assert short_airline("") == ""


def test_the_path_ahead_runs_across_the_view_and_stops_where_the_plane_leaves() -> None:
    """A plane crossing left to right gives rising bearings (past 360 across north), ending at the view's edge."""
    crossing = _aircraft(bearing=345, distance_m=4000, altitude_ft=2000, track=90, speed_kt=250)

    path = path_ahead(WINDOW, crossing)

    bearings = [bearing for bearing, _ in path]
    assert len(path) > 5 and bearings == sorted(bearings)
    assert bearings[0] == pytest.approx(345, abs=0.5) and bearings[-1] > 360
    assert all(300 <= bearing <= 390 for bearing in bearings)
    leaving = path_ahead(WINDOW, _aircraft(bearing=385, distance_m=4000, altitude_ft=2000, track=90, speed_kt=250))
    assert leaving and max(bearing for bearing, _ in leaving) <= 390
    assert path_ahead(WINDOW, _aircraft(bearing=180, distance_m=4000, track=180, speed_kt=250)) == []


def test_the_sun_sets_over_lisbon_at_a_quarter_past_five_in_december() -> None:
    """Sunset on 2 December is about 17:15 there, civil dusk (-6°) about 17:44; noon is ~29° up."""
    assert sun_elevation(38.78, -9.1, datetime(2026, 12, 2, 12, 30, tzinfo=UTC)) == pytest.approx(29.4, abs=0.5)
    assert sun_elevation(38.78, -9.1, datetime(2026, 12, 2, 17, 15, tzinfo=UTC)) == pytest.approx(-0.6, abs=0.5)
    assert -6 < sun_elevation(38.78, -9.1, datetime(2026, 12, 2, 17, 40, tzinfo=UTC)) < -4.5
    assert sun_elevation(38.78, -9.1, datetime(2026, 12, 2, 18, 0, tzinfo=UTC)) < -8


def test_a_far_or_night_plane_says_what_there_is_to_see() -> None:
    """Beyond 10 km a plane is a dot or a contrail, after dusk only its lights; a near one by day needs no hint."""
    noon, night = datetime(2026, 12, 2, 12, 0, tzinfo=UTC), datetime(2026, 12, 2, 18, 0, tzinfo=UTC)
    near = _aircraft(distance_m=4000, altitude_ft=2000)
    cruising = _aircraft(distance_m=24_000, altitude_ft=38_000)
    assert sighting(WINDOW, near, noon) == ("Desde la ventana", "")
    assert sighting(WINDOW, near, night) == ("Desde la ventana", "de noche: busca sus luces")
    assert sighting(WINDOW, cruising, noon) == ("Pasando a lo lejos", "un puntito o su estela")
    assert sighting(WINDOW, cruising, night) == ("Pasando a lo lejos", "solo sus luces, muy lejos")
    overhead = _aircraft(distance_m=2000, altitude_ft=38_000)  # close on the map, 11 km up
    assert sighting(WINDOW, overhead, noon)[0] == "Pasando a lo lejos"


def test_the_drawing_names_the_type_and_livery() -> None:
    """A type is drawn in its airline's livery, or plain white without one."""
    tap = card_text(_aircraft(), Route("TAP Portugal", "Lisboa", "Funchal"), WINDOW)
    assert plane_subject(tap) == "Airbus A321neo in TAP Air Portugal livery"
    private = card_text(_aircraft(callsign="CSPJE", type_code="E55P"), None, WINDOW)
    assert plane_subject(private) == "Embraer Phenom 300 in a plain white livery with no airline markings"


def test_an_aircraft_record_names_its_maker_and_model() -> None:
    """Adsbdb's aircraft record gives the maker and model, without repeating the maker or shouting."""

    def record(model: str, maker: str) -> dict[str, Any]:
        return {"response": {"aircraft": {"type": model, "manufacturer": maker, "icao_type": "X"}}}

    assert parse_aircraft_type(record("A320 214SL", "Airbus")) == "Airbus A320 214SL"
    assert parse_aircraft_type(record("PHENOM 300", "EMBRAER")) == "Embraer Phenom 300"
    assert parse_aircraft_type(record("Learjet 45", "Learjet")) == "Learjet 45"
    assert parse_aircraft_type({"response": "unknown aircraft"}) is None


def test_city_particles_are_lower_case() -> None:
    """Adsbdb's "Rio De Janeiro" is "Río de Janeiro"; any "De", "Da" or "La" inside a name is lower case."""
    body = {
        "response": {
            "flightroute": {
                "airline": {"name": "Azul"},
                "origin": {"municipality": "Rio De Janeiro"},
                "destination": {"municipality": "Santa Cruz De La Sierra"},
            }
        }
    }
    assert parse_route(body) == Route("Azul", "Río de Janeiro", "Santa Cruz de la Sierra")


@pytest.mark.asyncio
async def test_the_feed_is_asked_at_the_window_rounded_to_a_kilometre() -> None:
    """The flat's exact position never leaves the house: the feed gets it rounded to two decimals."""
    asked: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, json={"ac": [_entry()]})

    found = await adsb_fetcher(WINDOW, transport=httpx.MockTransport(serve))()

    assert asked == ["https://api.adsb.lol/v2/point/38.78/-9.10/20"]
    assert [plane.hex for plane in found.aircraft] == ["4951d2"]
    assert (found.remaining, found.reset_s) == (None, None)


@pytest.mark.asyncio
async def test_the_feed_reads_the_allowance_and_sends_the_key() -> None:
    """The key goes in x-api-key; what is left of the day's allowance and when it resets come back."""
    keys: list[str | None] = []

    def serve(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("x-api-key"))
        headers = {
            "x-ratelimit-remaining": "334",
            "x-ratelimit-reset": "41958",
            "x-ratelimit-limit": "500, 500;w=86400",
        }
        return httpx.Response(200, json={"ac": []}, headers=headers)

    found = await adsb_fetcher(WINDOW, "secret", httpx.MockTransport(serve))()

    assert keys == ["secret"]
    assert (found.remaining, found.reset_s) == (334, 41958.0)


@pytest.mark.asyncio
async def test_an_unknown_aircraft_has_no_type_name() -> None:
    """Adsbdb answers 404, or "unknown aircraft", for aircraft it does not know."""
    asked: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, json={"response": "unknown aircraft"})

    assert await aircraft_type_fetcher(httpx.MockTransport(serve))("494145") is None
    assert asked == ["https://api.adsbdb.com/v0/aircraft/494145"]


@pytest.mark.asyncio
async def test_a_callsign_without_a_route_is_none() -> None:
    """Adsbdb answers 404 for callsigns it does not know."""
    transport = httpx.MockTransport(lambda request: httpx.Response(404, json={"response": "unknown callsign"}))
    assert await route_fetcher(transport)("CSDXY") is None


def _drawing_png() -> bytes:
    """Return a dark plane shape on white, like the image model's side views."""
    image = Image.new("RGB", (1536, 1024), (255, 255, 255))
    ImageDraw.Draw(image).rectangle((200, 450, 1300, 560), fill=(200, 30, 40))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class _FakeImages:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def generate(self, **kwargs: Any) -> Any:
        self.prompts.append(kwargs["prompt"])
        usage = SimpleNamespace(
            input_tokens=160, input_tokens_details=SimpleNamespace(text_tokens=160, image_tokens=0), output_tokens=343
        )
        return SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(_drawing_png()).decode())], usage=usage)


class _Clock:
    def __init__(self) -> None:
        self.now = 1_796_123_503.0

    def __call__(self) -> float:
        return self.now


class _Sky:
    """A fake feed, route service and screen for one watcher."""

    def __init__(self, tmp_path: Path) -> None:
        self.clock = _Clock()
        self.entries: list[dict[str, Any]] = []
        self.feed_error: Exception | None = None
        self.feed_calls = 0
        self.remaining: int | None = 10**9  # plenty left, so the feed is asked every look
        self.reset_s: float | None = None
        self.route_calls: list[str] = []
        self.type_calls: list[str] = []
        self.types: dict[str, str] = {}
        self.privacy = False
        self.today = datetime(2026, 12, 1, 11, 11)
        self.images = _FakeImages()
        openai_client: Any = SimpleNamespace(images=self.images)
        self.display = EInkDisplay(
            port=8090,
            refresh_s=1,
            cache_dir=tmp_path,
            image_model="gpt-image-2.5-flare",
            openai_client=openai_client,
            clock=self.clock,
        )
        self.watcher = WindowPlanes(
            self.display,
            WINDOW,
            self.fetch,
            self.route,
            self.aircraft_type,
            privacy_on=lambda: self.privacy,
            now=lambda: self.today,
            clock=self.clock,
        )

    async def fetch(self) -> FeedAnswer:
        self.feed_calls += 1
        if self.feed_error is not None:
            raise self.feed_error
        return FeedAnswer(parse_aircraft({"ac": self.entries}, WINDOW.geoid_height_m), self.remaining, self.reset_s)

    async def route(self, callsign: str) -> Route | None:
        self.route_calls.append(callsign)
        return Route("TAP Portugal", "Lisboa", "Washington") if callsign.startswith("TAP") else None

    async def aircraft_type(self, hex_code: str) -> str | None:
        self.type_calls.append(hex_code)
        return self.types.get(hex_code)

    async def check(self, seconds: float = POLL_S) -> float:
        delay = await self.watcher.check()
        self.clock.now += seconds
        return delay

    def screen(self) -> tuple[str, str]:
        return self.display.owner(), self.display.current().filename


@pytest.mark.asyncio
async def test_a_plane_in_view_gets_its_card(tmp_path: Path) -> None:
    """The card goes up as the plane's own screen; the route is asked once per callsign."""
    sky = _Sky(tmp_path)
    sky.entries = [_entry()]

    assert await sky.check() == POLL_S
    owner, first = sky.screen()
    await sky.check()

    assert owner == "plane"
    assert sky.screen() == ("plane", first)  # not redrawn while the same plane is in view
    assert sky.route_calls == ["TAP231P"]


@pytest.mark.asyncio
async def test_a_route_that_does_not_pass_here_is_left_off_the_card(tmp_path: Path) -> None:
    """A reused callsign's route keeps the airline but not the cities."""
    sky = _Sky(tmp_path)
    sky.entries = [_entry(callsign="WZZ5GT")]

    async def stale(callsign: str) -> Route | None:
        return Route("Wizz Air", "Barcelona", "Larnaca", ((41.2971, 2.07846), (34.875099, 33.624901)))

    sky.watcher._fetch_route = stale
    await sky.check()

    card = sky.watcher._card
    assert (card["airline"], card["origin"], card["destination"]) == ("Wizz Air", "", "")


@pytest.mark.asyncio
async def test_a_departure_with_a_wrong_route_says_desde_lisboa_and_is_logged(tmp_path: Path) -> None:
    """A plane climbing out of Lisbon keeps Lisbon as its origin when its route is wrong; every card is logged."""
    sky = _Sky(tmp_path)
    log = tmp_path / "routes.jsonl"
    sky.watcher._routes_log = log
    sky.entries = [_entry(callsign="WZZ5GT", altitude_ft=2200, geom_rate=2500)]

    async def stale(callsign: str) -> Route | None:
        return Route("Wizz Air", "Barcelona", "Larnaca", ((41.2971, 2.07846), (34.875099, 33.624901)))

    sky.watcher._fetch_route = stale
    await sky.check()

    card = sky.watcher._card
    assert (card["origin"], card["destination"]) == ("Lisboa", "")
    [line] = [json.loads(text) for text in log.read_text().splitlines()]
    assert line["status"] == "off_route" and line["route"] == ["Barcelona", "Larnaca"]
    assert (line["callsign"], line["lisbon_end"]) == ("WZZ5GT", "origin")


@pytest.mark.asyncio
async def test_the_card_stays_a_minute_after_the_plane_leaves_then_the_resting_card(tmp_path: Path) -> None:
    """A plane gone from view keeps its card for TAIL_S, then the resting card returns."""
    sky = _Sky(tmp_path)
    sky.entries = [_entry()]
    await sky.check()
    sky.entries = []

    await sky.check(TAIL_S - 1)
    assert sky.screen()[0] == "plane"
    await sky.check()
    await sky.check()

    assert sky.screen()[0] == "home"


@pytest.mark.asyncio
async def test_the_current_plane_keeps_the_screen_until_it_leaves_then_the_next(tmp_path: Path) -> None:
    """A second plane waits while the first is in view, and gets the screen as soon as the first leaves."""
    sky = _Sky(tmp_path)
    sky.entries = [_entry("first")]
    await sky.check()
    shown = sky.screen()[1]
    sky.entries = [_entry("first"), _entry("second", bearing=20, callsign="RYR45KM", type_code="B38M")]
    await sky.check()
    assert sky.screen()[1] == shown

    sky.entries = [_entry("second", bearing=20, callsign="RYR45KM", type_code="B38M")]
    await sky.check()

    assert sky.screen()[0] == "plane" and sky.screen()[1] != shown
    assert sky.route_calls == ["TAP231P", "RYR45KM"]


@pytest.mark.asyncio
async def test_a_much_closer_plane_takes_the_screen_from_a_far_one(tmp_path: Path) -> None:
    """A far plane high up yields to one crossing right in front; a plane only a little closer does not."""
    sky = _Sky(tmp_path)
    far = _entry("far", distance_m=25_000, altitude_ft=15_000)
    sky.entries = [far]
    await sky.check()
    first = sky.screen()[1]
    sky.entries = [far, _entry("near-ish", bearing=10, distance_m=15_000, altitude_ft=15_000)]
    await sky.check()
    assert sky.screen()[1] == first

    sky.entries = [far, _entry("close", bearing=10, distance_m=4_000, callsign="RYR45KM", type_code="B38M")]
    await sky.check()
    taken = sky.screen()[1]
    await sky.check()

    assert taken != first and sky.screen()[1] == taken
    assert sky.route_calls[-1] == "RYR45KM"


@pytest.mark.asyncio
async def test_a_plane_gets_one_card_per_pass(tmp_path: Path) -> None:
    """A plane that gave the screen to a closer one, or dips behind a building, gets no second card for a while."""
    sky = _Sky(tmp_path)
    far = _entry("far", distance_m=25_000, altitude_ft=15_000)
    close = _entry("close", bearing=10, distance_m=4_000, callsign="RYR45KM", type_code="B38M")
    sky.entries = [far]
    await sky.check()
    sky.entries = [far, close]
    await sky.check()
    taken = sky.screen()[1]

    sky.entries = [far]  # the close one has gone behind the rooftops
    await sky.check(TAIL_S + 1)
    await sky.check()
    assert sky.screen()[0] == "home"

    sky.clock.now += SHOWN_AGAIN_AFTER_S
    await sky.check()
    assert sky.screen()[0] == "plane" and sky.screen()[1] != taken


@pytest.mark.asyncio
async def test_an_approaching_plane_gets_its_card_before_it_clears_the_rooftops(tmp_path: Path) -> None:
    """A plane due in view within 30 s gets its card already, with its height and distance once in view."""
    sky = _Sky(tmp_path)
    sky.entries = [_entry(bearing=285, track=20, speed_kt=250, geom_rate=3000)]

    await sky.check()

    assert sky.screen()[0] == "plane"
    now = card_text(_aircraft(bearing=285, track=20, speed_kt=250, geom_rate=3000), None, WINDOW)["facts"]
    assert sky.watcher._card["facts"] != now
    assert sky.watcher._path and sky.watcher._path[0][0] >= 300  # the path starts where it comes into view


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["requested", "music", "game", "writing", "call"])
async def test_planes_never_replace_another_screen(tmp_path: Path, owner: str) -> None:
    """A screen someone asked for, music, a game, writing or a call keeps the screen; the feed is not even asked."""
    sky = _Sky(tmp_path)
    sky.display.show(render_text(["hola"]), owner=owner)
    sky.entries = [_entry()]

    await sky.check()

    assert sky.screen()[0] == owner and sky.feed_calls == 0


@pytest.mark.asyncio
async def test_a_plane_shows_again_once_a_requested_screen_is_gone(tmp_path: Path) -> None:
    """After someone's screen replaced the card and then went home, the plane in view comes back."""
    sky = _Sky(tmp_path)
    sky.entries = [_entry()]
    await sky.check()
    sky.display.show(render_text(["hola"]))
    await sky.check()
    sky.display.show_home()

    await sky.check()

    assert sky.screen()[0] == "plane"


@pytest.mark.asyncio
async def test_privacy_takes_the_card_down_and_stops_the_feed(tmp_path: Path) -> None:
    """While privacy is on no plane shows and the feed is not asked."""
    sky = _Sky(tmp_path)
    sky.entries = [_entry()]
    await sky.check()
    sky.privacy = True
    calls = sky.feed_calls

    await sky.check()

    assert sky.screen()[0] == "home" and sky.feed_calls == calls


@pytest.mark.asyncio
async def test_a_failed_feed_leaves_the_screen_and_waits(tmp_path: Path) -> None:
    """No answer from adsb.lol: nothing changes on the screen and the next look is later."""
    sky = _Sky(tmp_path)
    sky.feed_error = httpx.ConnectError("down")

    assert await sky.check(FAILED_POLL_S - 1) == POLL_S
    assert sky.screen()[0] == "home"
    await sky.check()
    assert sky.feed_calls == 1
    await sky.check()
    assert sky.feed_calls == 2


@pytest.mark.asyncio
async def test_a_new_type_and_livery_is_drawn_once_and_the_card_redrawn_with_it(tmp_path: Path) -> None:
    """The first sighting shows the card without a picture and draws it; then the card is redrawn once with it."""
    sky = _Sky(tmp_path)
    sky.entries = [_entry()]
    await sky.check()
    without = sky.screen()[1]
    while sky.watcher._drawing is not None and not sky.watcher._drawing.done():
        await asyncio.sleep(0)

    await sky.check()
    with_drawing = sky.screen()[1]
    await sky.check()

    assert with_drawing != without and sky.screen()[1] == with_drawing
    assert len(sky.images.prompts) == 1 and "Airbus A321neo in TAP Air Portugal livery" in sky.images.prompts[0]
    assert sky.display.kept_drawing("Airbus A321neo in TAP Air Portugal livery", PLANES_DIR) is not None


@pytest.mark.asyncio
async def test_a_type_not_on_the_list_is_named_from_its_record_and_drawn(tmp_path: Path) -> None:
    """A code missing from TYPE_NAMES is looked up once by hex; with a name it is drawn, without one it is not."""
    sky = _Sky(tmp_path)
    sky.types = {"rare": "Antonov An-124"}
    sky.entries = [_entry("rare", type_code="A124", callsign="")]
    await sky.check()
    while sky.watcher._drawing is not None and not sky.watcher._drawing.done():
        await asyncio.sleep(0)
    sky.entries = [_entry("unknown", type_code="ZZZZ", callsign="")]
    await sky.check()
    await sky.check()

    assert sky.type_calls == ["rare", "unknown"]
    assert len(sky.images.prompts) == 1 and "Antonov An-124 in a plain white livery" in sky.images.prompts[0]
    assert sky.watcher._card["aircraft"] == "ZZZZ"


@pytest.mark.asyncio
async def test_a_listed_type_is_never_looked_up(tmp_path: Path) -> None:
    """A type on the list needs no aircraft lookup."""
    sky = _Sky(tmp_path)
    sky.entries = [_entry()]
    await sky.check()
    assert sky.type_calls == []


@pytest.mark.asyncio
async def test_requests_are_spread_over_the_rest_of_the_watch(tmp_path: Path) -> None:
    """With 490 requests left at 7:00, the feed is asked about every two minutes until 23:00."""
    sky = _Sky(tmp_path)
    sky.today = datetime(2026, 12, 1, 7, 0)
    sky.remaining, sky.reset_s = 490 + 10, 17 * 3600
    for _ in range(int(120 / POLL_S)):
        await sky.check()
    assert sky.feed_calls == 1
    await sky.check()
    assert sky.feed_calls == 2


@pytest.mark.asyncio
async def test_a_feed_without_an_allowance_is_asked_within_a_keys_daily_requests(tmp_path: Path) -> None:
    """Asked with a key, adsb.lol gives no allowance; 1,000 a day over 7:00-23:00 is one request every ~58 s."""
    sky = _Sky(tmp_path)
    sky.remaining = None
    for _ in range(int(60 / POLL_S)):
        await sky.check()
    assert sky.feed_calls == 1
    await sky.check()
    assert sky.feed_calls == 2


@pytest.mark.asyncio
async def test_planes_move_between_answers(tmp_path: Path) -> None:
    """Between two answers the plane is projected along its track, so its card goes up when it comes into view."""
    sky = _Sky(tmp_path)
    sky.today = datetime(2026, 12, 1, 7, 0)
    sky.remaining, sky.reset_s = 110, 17 * 3600  # one request every ~10 minutes
    # 15 km out at 270°, outside the view, flying north-east at 250 kt: in view a minute or so later.
    sky.entries = [_entry(bearing=270, distance_m=15_000, altitude_ft=6000, track=30, speed_kt=250)]
    await sky.check()
    assert sky.screen()[0] == "home"

    for _ in range(int(120 / POLL_S)):
        await sky.check()

    assert sky.feed_calls == 1 and sky.screen()[0] == "plane"


@pytest.mark.asyncio
async def test_nothing_is_asked_at_night(tmp_path: Path) -> None:
    """From 23:00 to 7:00 the feed is not asked and a plane card goes back to the resting card."""
    sky = _Sky(tmp_path)
    sky.entries = [_entry()]
    await sky.check()
    sky.today = datetime(2026, 12, 1, 23, 0)

    assert await sky.check() == 60.0
    assert sky.feed_calls == 1 and sky.screen()[0] == "home"


@pytest.mark.asyncio
async def test_over_quota_waits_as_long_as_the_feed_asks(tmp_path: Path) -> None:
    """A 429 with Retry-After is not asked again before then."""
    sky = _Sky(tmp_path)
    response = httpx.Response(429, headers={"retry-after": "600"}, request=httpx.Request("GET", "https://x"))
    sky.feed_error = httpx.HTTPStatusError("over quota", request=response.request, response=response)
    await sky.check(599)
    await sky.check()
    assert sky.feed_calls == 1
    await sky.check()
    assert sky.feed_calls == 2


@pytest.mark.asyncio
async def test_the_footer_counts_the_days_planes(tmp_path: Path) -> None:
    """Each new plane counts once a day; the count starts again the next day."""
    sky = _Sky(tmp_path)
    numbers = []
    for name in ("one", "two", "one"):
        sky.entries = [_entry(name, type_code="ZZZZ")]
        await sky.check()
        numbers.append(sky.watcher._card["footer"])
    sky.today = datetime(2026, 12, 2, 8, 0)
    sky.entries = [_entry("three", type_code="ZZZZ")]
    await sky.check()

    assert [footer.split("  ·  ")[1] for footer in numbers] == ["Nº 1 de hoy", "Nº 2 de hoy", "Nº 2 de hoy"]
    assert "Nº 1 de hoy" in sky.watcher._card["footer"]
    assert sky.watcher._card["stamp"] == "2 dic 2026  ·  08:00"
