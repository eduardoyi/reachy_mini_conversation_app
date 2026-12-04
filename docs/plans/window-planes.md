# Plan: Planes out the window on the e-ink screen

- Status: `in-progress` (deployed 2026-12-01; rooftop check pending)
- Created: 2026-12-01
- Feature doc: [eink-display.md](../features/eink-display.md#planes-out-the-window)

## Goal

While a plane is in view of the living-room window, the TRMNL shows its portrait: an exact side view
of that aircraft type in its airline's livery, the airline, the type and the route, in the
spirit of side-view airline-livery prints (inspired by flightportrait.com, but with our own drawings and
layout and no copying of their artwork or name). When no plane is in view, the screen goes back to the
normal resting card.

## Decisions (agreed with the household, 2026-12-01)

| Question | Choice |
|----------|--------|
| When the card shows | Only while a plane is in view (plus a short lead and tail); otherwise the normal resting card. Busy north-wind daytime traffic means planes most of the time (69% in a 30-minute sample), and the household accepted that (option 1); the morning page gets no exception |
| What the screen may replace | Only the resting card and an earlier plane card. Screens someone asked for, games, writing practice, calls and the music card are left alone; privacy keeps its own card |
| Art | A library of side-view drawings, one per aircraft type and airline, each drawn once by the image model (`gpt-image-2.5-flare`, medium quality, 1536x1024: 343 output tokens, ~15 s) and cached; no registration marks. A combination not drawn yet is drawn in the background the first time it is seen, and the card shows without a picture until then |
| Look | White background (black until 2026-12-02, too hard to read on the device), the plane shaded with dots in four greys (chosen over flat posterized greys), Libre Baskerville text: "DESDE LA VENTANA" header with date and time, the airline large, the type, the route with an arrow, height and distance in grey, and a footer with the registration, the day's count and the place |
| Text | Spanish, metres, private and military planes included. No "where to look" line (the household did not like it) |
| Data | adsb.lol (free; optional key) asked as often as its daily allowance lets, 7:00–23:00, for aircraft within 20 nm of the window rounded to 0.01° (~1 km), so the exact flat is never sent; adsbdb.com for each callsign's route, cached for the day |
| "In view" | The aircraft's bearing is inside the window's view, its elevation is at least 0.5° above the rooftop line there, and it is within 30 km. Altitude is GNSS (geometric) minus the local geoid height |
| Lead and tail | Each aircraft's position is projected 30 s ahead from its ground speed, track and climb rate, so the card goes up before the plane clears the rooftops; the card stays 60 s after it leaves, unless another plane is coming |
| Several planes | The plane on the screen keeps it while in view, unless another in view is at under half its distance; each plane gets one card per pass (not again for 15 minutes unless another screen interrupted it) |
| Window geometry | A local JSON file (`FLIGHT_WINDOW_FILE`) with the window's position, eye height, geoid height, place name and rooftop line. The household's file was made from map pins and three window photos (see validation log); it is not in the repository |

## Design

- `window_planes.py`:
  - `Window` and `load_window(path)`: position, heights, place, the rooftop line as `(bearing, elevation)` pairs
    from left to right (bearings may wrap past north); `Window.horizon(bearing)` interpolates, `None` outside.
  - `Aircraft` and `parse_aircraft(body)` from the adsb.lol `ac` list; `look_angles(window, lat, lon, alt)`
    (bearing, elevation with Earth curvature and standard refraction, distance); `seconds_until_seen` steps the
    dead-reckoned position 0–30 s ahead.
  - `WindowPlanes` watcher (an asyncio task on the app loop, like `NowPlaying` and `MorningPage`): picks the
    plane to show, keeps it while it stays in view, holds 60 s after, switches to the next one, and returns
    to the resting card. It renders each plane's card once (no redraw every poll), and once more when its
    drawing arrives.
  - `adsb_fetcher(window)` and `route_fetcher()`: `httpx` calls; failures are logged by type and treated as
    no data.
- `eink_display.py`: `render_window_plane(...)` (the card), `EInkDisplay.drawing(subject, folder, prompt, size)`
  gains the prompt and size so the plane library reuses the cache, cost ledger and both image providers
  (`PLANE_PROMPT`, `planes/` folder, ledger feature `display_plane`); the bundled `Bask-Regular.ttf`
  (Libre Baskerville, OFL, cut to Latin-1 at weight 400, 35 KB).
- `main.py`: `_build_window_planes(display)` adds the watcher to the background tasks when the window file
  exists and `DISPLAY_WINDOW_PLANES` is on.
- Screen owner `plane`.

## Privacy

Sent out: the window's position rounded to ~1 km (adsb.lol) and public flight callsigns (adsbdb). Nothing from
the household (audio, video, people) is involved. Logs carry callsigns and types only at debug level; info
logs say a plane card was shown and whether it had a drawing.

## Implementation order

1. Window geometry, angles, dead reckoning, feed parsing (pure, unit-tested).
2. The card and the drawing library.
3. The watcher with screen ownership, lead and tail.
4. Wiring, config, `.env.example`, README, feature doc.
5. Deploy to the Mac mini with the household's window file; watch a few hours of logs; check sightings
   against the rooftop line and adjust it.

## Acceptance criteria

- A plane crossing the window shows its card before or as it clears the rooftops, and the card leaves about
  a minute after the plane is gone.
- No card for planes behind the buildings or outside the view (checked by the household for a few days).
- The card never replaces a screen someone asked for, a game, writing practice, a call or the music card.
- A first sighting of a new type and airline gets its drawing within ~20 s; after that it is instant.

## Risks

- The rooftop line is accurate to about 1°, and departures skim the rooftops by 1–2°: some will be wrong
  until the line is adjusted from real sightings.
- adsb.lol or adsbdb may rate-limit, change their API or go away; the card then simply stops, with a
  warning in the logs. An RTL-SDR receiver on the mini is the fallback (deferred).
- adsbdb routes can be stale for reused callsigns.
- Image-model drawings can get small details wrong (engine count, doors); each new combination should be
  glanced at, and a bad one deleted from `display/planes/` to be redrawn.

## Test strategy

Unit: window file loading and rooftop interpolation across north; look angles against known geometry;
dead reckoning and lead time; feed parsing (ground, missing fields); the watcher with fakes: shows a plane
in view, shows an approaching one early, keeps the current plane while another appears, holds then returns
home, never replaces a requested screen or the music card, leaves privacy alone, counts the day's planes,
re-renders once when the drawing arrives, survives a failed feed; card rendering (four levels, under the
size limit, with and without a drawing or route); the drawing library (prompt, folder, size, cache).

## Validation log

- 2026-12-01: geometry from the household's pins and photos. The window faces 335°; the view runs ~281°–45°;
  the three photos were stitched by vanishing points and feature matching (f ≈ 1440 px at 1500x2000), and
  the rooftop line traced automatically: 2–6° above level across most of the view, 10–16° over the
  building's own wing at 300°–315°.
- 2026-12-01: 30 minutes of adsb.lol around 11:00 (north wind): 11 planes in view, mostly departures
  400–700 m up and ~4 km away, each in view 30 s–3 min; 69% of the time a plane was in view.
- 2026-12-01: sample card shown to the household; dots chosen over flat greys; the "where to look" line
  dropped.
- 2026-12-01: built (steps 1–4). `pytest tests/test_window_planes.py tests/test_eink_display.py -q` and the full
  gate (`ruff check .`, `ruff format --check .`, `mypy --pretty --show-error-codes`, `pytest tests/ -q`): clean,
  3,558 passed, 4 skipped. Not yet deployed (step 5).
- 2026-12-01: replayed the 30-minute recording through `WindowPlanes` with the household's window file. First
  version: 13 cards, but an Air France A220 26 km away kept the screen while a TAP A321neo crossed 4 km away, and
  cards showed the position before the plane was in view ("a 34 km"). With height and distance taken once in view
  and "much closer takes over": 19 cards, going back and forth between pairs of planes. With one card per pass:
  11 cards for 11 planes, the low departures shown at ~4 km, planes on screen 69% of the time.
- 2026-12-01 12:00: deployed to the Mac mini (8211ec2) with the household's window file; the watcher started and the
  first card (Air France A350-900, Paris → Rio) went up within a second, its drawing 15 s later.
- 2026-12-01: coverage. Of 53 aircraft in the 30-minute recording, every airliner was named; the two unnamed
  airborne ones were NetJets business jets (Phenom 300, Challenger 650), unknown to adsbdb too. Added 89 types (136 in all)
  to `TYPE_NAMES` (business jets, turboprops, light aircraft, helicopters, military) and adsbdb's aircraft record
  for any other code; city particles put in lower case ("Río de Janeiro").
- 2026-12-01 12:20: adsb.lol limits anonymous use to 500 requests a day per IP (`x-ratelimit-limit: 500;w=86400`,
  reset 00:00 UTC; https://www.adsb.lol/docs/open-data/api/), and polling every 5 s needs ~17,000, so the feed
  runs dry within the first hour each day and then answers 429. Higher tiers: a free requested key gives 1,000 a
  day, feeding the network with a receiver gives 7,200 a day; airplanes.live asks projects to email them first.
  Options put to the household: an RTL-SDR receiver on the mini (local, unlimited), or polling every ~2 min with
  dead reckoning in between.
- 2026-12-01: the household chose slower polling now and a requested adsb.lol key (1,000 a day) soon; a receiver is
  deferred. Requests are spread over the rest of 7:00–23:00 by `x-ratelimit-remaining`, with every aircraft moved
  along its track every 5 s in between. Replayed the 30-minute recording at one answer every 5 s, 60 s and 120 s:
  180, 28 and 15 requests, 11 cards each time; at 120 s most cards came within 30 s of the 5 s ones, two about a
  minute late (a 767 and an A330 at 9–11 km instead of 4 km).
- 2026-12-01 13:19: a TAP E195 card showed its whole drawing as a grey box. 4 of the first 15 drawings had come back
  with a transparent background (unasked); converting to grey dropped the alpha, leaving black with a glow, which
  the cut-out (white touching the edges) could not remove. Drawings are now laid on white first (regression test);
  the 4 bad ones were deleted from the mini to be redrawn.
- 2026-12-01 13:22–13:33: Reachy froze for 10 minutes after a woken story request: one task on the asyncio loop
  spun through already-finished futures without yielding (seen in a `sample`; the Python stack was not available).
  No earlier freeze in the logs since 2026-11-22; the plane watcher always sleeps 5–60 s between looks, but the
  cause is not known and the planes cannot be ruled out. Restarted; the same story started normally afterwards. An
  event-loop watchdog ([loop-watchdog.md](../features/loop-watchdog.md)) now logs the blocking stack after 30 s.
- 2026-12-01 13:55: after the story ended at 13:43 the screen kept one of its pictures. The frozen story had left
  it on the screen; the next story saved it on start and restored it as a "requested" screen, which planes leave
  alone for 30 minutes (a plane card would have come back the same way). Games now restore only someone's screen
  or the music card; anything else gives the resting card (`EInkDisplay.saved`, tested).
- 2026-12-02: "where to look". The household asked for a hint of where to look; a sentence had been rejected, so the
  card gained a window strip: the skyline seen from the window with the plane's path over it, dotted, with an arrow,
  and no mark for where the plane is now (the card is drawn once). Mockups from the recording showed that a straight
  line from the first sighting gets the start and direction right but not the far end, since departures turn after
  takeoff (TAP231P banked left while the line went on right), so only the first 60 s are drawn. High planes (a TUI
  737 at 23–46°) stretch the strip's scale (at least 0–14°), flattening the skyline. After the household compared
  three layouts, the drawing went to the left with the label beside it: no border, short airline names ("TAP"), the
  route as "Lisboa" over "a Barcelona", and "610 m · 3,6 km". A white streak on the Ryanair 737 MAX came from the
  cut-out leaking through a fuselage edge with no outline; growing the subject by 4 px (was 2) fixed the Azul A330,
  and a stricter white threshold broke 78 of the 102 drawings, so the two drawings that still leaked (Vueling A321,
  Ryanair 737 MAX) and one with a dark mark (Air France A318) were deleted from the mini to be redrawn.
- 2026-12-02: a Eurowings A320 at 11,980 m and 24 km (Tenerife–Hamburg, 18:00, after dusk) was on the card but
  impossible to find. The household wants to keep such planes, so cards past 10 km say "Pasando a lo lejos" and
  give a hint (a dot or a contrail by day, only lights at night).
- 2026-12-02: a Wizz Air A321neo (9H-WNH, WZZ5GT) departing Lisbon at 20:18 showed "Barcelona a Larnaca": adsbdb
  keeps one route per callsign and Wizz Air reuses its codes. Routes whose airports are far off the plane's
  position (detour over 200 km + 10%) are now left off the card.
- 2026-12-02: Lisbon end inferred (climbing or descending below 2,500 m within 25 km of the airport) and a routes
  log started on the mini, to count missing and wrong routes for a few days before deciding on AirLabs. AirLabs'
  Flights API can be filtered by `hex` and returns `dep_iata`/`arr_iata` (marked free in its docs); its plan
  limits are only shown after signing up (third-party listings say 1,000 queries a month, personal use).
- 2026-12-03: routes log, 07:00-12:47: 109 cards (~19 an hour); 91 trusted, 11 off route (all departures or
  arrivals whose callsign route could not pass here), 7 missing. "desde Lisboa" filled 11 of the 18; of the 7 left,
  two were arrivals descending above the 2,500 m limit (now 5,000 m within 40 km for landings), two cruising
  overflights, two level near the airport. AirLabs for every missing or wrong route would be ~1,600 a month (over
  the free tier); for the ones still blank, ~300-600. Decision deferred until more days are logged.
- 2026-12-04: adsb.lol key added on the mini. Asked with a key, the feed leaves out the rate-limit headers, so
  without an allowance the card now asks once every ~58 s (1,000 a day spread over 7:00-23:00) instead of every 5 s.
