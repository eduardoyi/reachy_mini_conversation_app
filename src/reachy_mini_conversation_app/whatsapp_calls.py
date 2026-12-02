"""WhatsApp calls through Reachy: the app's side of the local call service (``tools/whatsapp-calls``).

The service (``reachy-calls serve``) is a second linked device on the spare number. One WebSocket is one
call: the app asks for an approved person by name, then sends Reachy's mic and receives the other side,
both as 16 kHz mono 16-bit PCM. The service refuses anyone not on its approved list. See
``docs/plans/whatsapp-calls.md``.
"""

from __future__ import annotations
import json
import time
import asyncio
import logging
import threading
from typing import Any, Final, Callable, AsyncIterator
from pathlib import Path
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from reachy_mini_conversation_app import activity_log
from reachy_mini_conversation_app.streaming import resample_audio, audio_to_mono_int16
from reachy_mini_conversation_app.whatsapp_contacts import Contact


logger = logging.getLogger(__name__)

CALL_SAMPLE_RATE = 16_000
# Mic audio waiting to be sent is capped (about 1 s at Reachy's frame size); older audio is dropped.
_SEND_QUEUE_FRAMES = 50
_RECEIVE_QUEUE_FRAMES = 50
# Why a call ended, as the service reports it.
ENDED_NO_ANSWER = "no_answer"
ENDED_DECLINED = "declined"
ENDED_FAILED = "failed"
ENDED_HUNG_UP = "hung_up"
# Outgoing: while the room is quiet, Reachy's mic carries a faint hiss (his motors, or the mic's own noise) that
# the other phone heard as rustling (2026-10-30, about 0.01 RMS). Below GATE_OPEN_RMS it is turned down to
# GATE_FLOOR; it opens at once for anything louder and stays open GATE_HOLD_S after.
GATE_OPEN_RMS = 0.02
GATE_FLOOR = 0.1
GATE_HOLD_S = 0.4
# Incoming: shouting on the phone cut Reachy's speaker out (2026-10-30) though the audio arrived whole, so the
# other side plays at most LIMIT_PEAK; the level comes back up by LIMIT_RELEASE per chunk.
LIMIT_PEAK = 0.35
LIMIT_RELEASE = 0.05
# Played audio quieter than this (RMS, of full scale; -50 dBFS) leaves the daemon's speech wobble at rest, so
# the head stays still enough to feel a pat.
CALL_VOICE_RMS = 0.003
# While it rings, Reachy plays a ringback tone (Portugal's: 425 Hz, 1 s on, 4 s off) so the room knows it is
# ringing and hears when it is answered (the tone stops). Made in RINGBACK_CHUNK_S pieces, played in real time.
RINGBACK_HZ = 425.0
RINGBACK_ON_S = 1.0
RINGBACK_PERIOD_S = 5.0
RINGBACK_LEVEL = 0.12
RINGBACK_CHUNK_S = 0.2
_RINGBACK_LEAD_CHUNKS = 2
_RINGBACK_EDGE_S = 0.01
# The request a call becomes when it is handed to the call command, in the conversation's language.
_CALL_REQUEST = {"en": "call {name}", "es": "llama a {name}", "it": "chiama {name}", "pt": "liga para {name}"}


def load_callees(path: str | Path, fold: Callable[[str], str]) -> list[Contact]:
    """Return the people Reachy may call, from the service's approved list (names and spoken names only).

    Each is a ``Contact`` keyed by its name, so ``find_contact`` can match what was said; the phone
    numbers in the file are left to the service.
    """
    file = Path(path)
    if not file.is_file():
        return []
    try:
        raw = json.loads(file.read_text())
    except (OSError, ValueError) as error:
        logger.warning("Approved callees unreadable: %s", type(error).__name__)
        return []
    entries = raw.get("approved") if isinstance(raw, dict) else None
    callees = []
    for entry in entries if isinstance(entries, list) else []:
        name = str(entry.get("name") or "").strip() if isinstance(entry, dict) else ""
        if not name:
            continue
        names = [fold(str(said)) for said in entry.get("say") or [] if str(said).strip()]
        callees.append(Contact(name, "call:" + name, tuple(dict.fromkeys([*names, fold(name)]))))
    return callees


def call_request(language: str, name: str) -> str:
    """Return the "call x" request (after his name) that the call command handles, in ``language``."""
    return "Reachy, " + _CALL_REQUEST.get(language, _CALL_REQUEST["en"]).format(name=name)


# A parent confidently recognized this recently may start a call or ask Claude without looking again.
RECENTLY_SEEN_S: Final[float] = 30.0


async def parent_in_front(
    service: Any, allowed: frozenset[str], look_s: float, interval_s: float, *, voice: Any = None
) -> bool:
    """Return whether one of ``allowed`` (household person ids) was just heard or is seen within ``look_s``."""
    return await allowed_person_in_front(service, allowed, look_s, interval_s, voice=voice) is not None


async def allowed_person_in_front(
    service: Any, allowed: frozenset[str], look_s: float, interval_s: float, *, voice: Any = None
) -> str | None:
    """Return who of ``allowed`` (household person ids) just spoke or face recognition sees within ``look_s``.

    The voice (``VoiceIdentity``) is checked first, on the last thing said, so a parent across the room passes
    without coming to the camera; the camera is the fallback.

    One frame is not enough: just after waking his head is still rising, and a first look can be unsure
    (2026-10-30: 0.41, below the bar, then 0.51 a few seconds later; 2026-12-02: nothing for the 3 s look,
    then 0.46 and 0.57 just after it). Someone confidently recognized in the last ``RECENTLY_SEEN_S`` also
    counts, so a parent who was in view a moment ago need not be in this exact frame.
    """
    if not allowed:
        return None
    if voice is not None:
        heard = await asyncio.to_thread(voice.who_spoke, allowed)
        if heard is not None:
            return str(heard.person_id)
    if service is None:
        return None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + look_s
    while True:
        recent = _recently_seen(service, allowed)
        if recent is not None:
            return recent
        try:
            matches = await asyncio.to_thread(service.identify_now)
        except RuntimeError:
            matches = []
        for match in matches:
            if match is not None and match.person_id in allowed:
                return str(match.person_id)
        if loop.time() >= deadline:
            return _recently_seen(service, allowed)
        await asyncio.sleep(interval_s)


def _recently_seen(service: Any, allowed: frozenset[str]) -> str | None:
    """Return who of ``allowed`` face recognition confidently saw in front within ``RECENTLY_SEEN_S``, else None."""
    person_in_front = getattr(service, "person_in_front", None)
    if not callable(person_in_front):
        return None
    seen = person_in_front(RECENTLY_SEEN_S)
    person_id = getattr(getattr(seen, "match", None), "person_id", None)
    return person_id if isinstance(person_id, str) and person_id in allowed else None


def ringback(index: int) -> NDArray[np.int16]:
    """Return the ``index``-th RINGBACK_CHUNK_S piece of the ringback tone (16 kHz), soft at its edges."""
    size = round(RINGBACK_CHUNK_S * CALL_SAMPLE_RATE)
    t = (index * size + np.arange(size)) / CALL_SAMPLE_RATE
    phase = t % RINGBACK_PERIOD_S
    envelope = np.clip(np.minimum(phase, RINGBACK_ON_S - phase) / _RINGBACK_EDGE_S, 0.0, 1.0)
    tone = np.sin(2 * np.pi * RINGBACK_HZ * t) * envelope * RINGBACK_LEVEL
    chunk: NDArray[np.int16] = (tone * 32767).astype(np.int16)
    return chunk


class NoiseGate:
    """Turn the mic down while the room is quiet, so the hiss of an idle room is not sent."""

    def __init__(self) -> None:
        """Start closed."""
        self._gain = GATE_FLOOR
        self._open_for_s = 0.0

    def process(self, samples: NDArray[np.float32]) -> NDArray[np.float32]:
        """Return ``samples`` (16 kHz) with the gate applied, ramping the level across the chunk."""
        if samples.size == 0:
            return samples
        rms = float(np.sqrt(np.mean(samples**2)))
        if rms >= GATE_OPEN_RMS:
            self._open_for_s = GATE_HOLD_S
        else:
            self._open_for_s = max(0.0, self._open_for_s - samples.size / CALL_SAMPLE_RATE)
        target = 1.0 if self._open_for_s > 0 else GATE_FLOOR
        ramp = np.linspace(self._gain, target, samples.size, dtype=np.float32)
        self._gain = target
        return samples * ramp


class Limiter:
    """Keep the other side below ``peak`` (of full scale), easing back up after a loud moment.

    By default a loud chunk is ramped down across itself, so its start can still be loud; with ``instant`` the
    whole chunk stays below ``peak`` (the intercom, where the phone's auto-gain makes every talk start loud).
    """

    def __init__(self, peak: float = LIMIT_PEAK, *, instant: bool = False) -> None:
        """Start at full level."""
        self._peak = peak
        self._instant = instant
        self._gain = 1.0

    def process(self, chunk: NDArray[np.int16]) -> NDArray[np.int16]:
        """Return ``chunk`` turned down as needed."""
        if chunk.size == 0:
            return chunk
        peak = float(np.abs(chunk.astype(np.float32)).max()) / 32768.0
        wanted = min(1.0, self._peak / peak) if peak > 0 else 1.0
        gain = min(wanted, self._gain + LIMIT_RELEASE)
        start = min(self._gain, wanted) if self._instant else self._gain
        ramp = np.linspace(start, gain, chunk.size, dtype=np.float32)
        self._gain = gain
        if gain >= 1.0 and float(ramp.min()) >= 1.0:
            return chunk
        limited: NDArray[np.int16] = np.clip(chunk.astype(np.float32) * ramp, -32768, 32767).astype(np.int16)
        return limited


def call_pcm(frame: tuple[int, Any], gate: NoiseGate | None = None) -> bytes:
    """Return one captured mic frame as 16 kHz mono 16-bit PCM bytes (through ``gate`` when given)."""
    sample_rate, audio = frame
    audio = np.asarray(audio)
    if audio.ndim == 2 and audio.shape[0] >= audio.shape[1] > 1:
        audio = audio[:, 0]  # the first channel, as Gemini Live hears the room while Reachy talks
    mono = audio_to_mono_int16(audio).astype(np.float32) / 32768.0
    resampled = resample_audio(mono, int(sample_rate), CALL_SAMPLE_RATE)
    if gate is not None:
        resampled = gate.process(resampled)
    return (np.clip(resampled, -1.0, 1.0) * 32767).astype("<i2").tobytes()


async def _connect(url: str, token: str) -> Any:
    """Open a WebSocket to the call service; raises OSError when it cannot be reached."""
    import websockets

    try:
        return await websockets.connect(
            url, additional_headers={"Authorization": "Bearer " + token}, max_size=1 << 20, open_timeout=5
        )
    except (OSError, websockets.exceptions.WebSocketException, asyncio.TimeoutError) as error:
        raise OSError(f"call service unreachable: {type(error).__name__}") from error


class CallLink:
    """One call through the service: Reachy's mic out, the other side in, and how it ended."""

    def __init__(self, socket: Any, *, ringback: bool = True) -> None:
        """Wrap an open WebSocket on which the call request has been sent; ``ringback`` while it rings."""
        self._socket = socket
        self._ringback = ringback
        self._outgoing: asyncio.Queue[bytes] = asyncio.Queue(maxsize=_SEND_QUEUE_FRAMES)
        self._incoming: asyncio.Queue[NDArray[np.int16] | None] = asyncio.Queue(maxsize=_RECEIVE_QUEUE_FRAMES)
        self.connected = False
        self.reason: str | None = None
        self._connected_at: float | None = None
        self._ended_at: float | None = None
        self._gate = NoiseGate()
        self._answered = asyncio.Event()  # answered, or ended before that: the ringback stops
        self._limiter = Limiter()
        self._sound_at = time.monotonic()  # when the last audible chunk went to the speaker
        self._tasks = [
            asyncio.ensure_future(self._receive_loop()),
            asyncio.ensure_future(self._send_loop()),
        ]

    @classmethod
    async def open(cls, url: str, token: str, name: str) -> CallLink:
        """Ask the service to call ``name``; raises OSError when the service cannot be reached."""
        socket = await _connect(url, token)
        await socket.send(json.dumps({"op": "call", "name": name}))
        return cls(socket)

    @classmethod
    async def answer(cls, url: str, token: str, call_id: str) -> CallLink:
        """Ask the service to answer the incoming call ``call_id``; raises OSError when it cannot be reached."""
        socket = await _connect(url, token)
        await socket.send(json.dumps({"op": "answer", "call_id": call_id}))
        return cls(socket, ringback=False)

    def send_frame(self, frame: tuple[int, Any]) -> None:
        """Queue one captured mic frame for the call (nothing is sent before the other side answers)."""
        if not self.connected or self.reason is not None:
            return
        try:
            data = call_pcm(frame, self._gate)
        except (TypeError, ValueError):
            return
        if self._outgoing.full():
            self._outgoing.get_nowait()  # the network fell behind: drop the oldest
        self._outgoing.put_nowait(data)

    @property
    def connected_s(self) -> float | None:
        """Seconds the call has been connected (until it ended); None when it never connected."""
        if self._connected_at is None:
            return None
        ended_at = self._ended_at if self._ended_at is not None else time.monotonic()
        return ended_at - self._connected_at

    def quiet_for(self) -> float:
        """Return the seconds since the last audible chunk of the other side (or the ringback) was yielded."""
        return time.monotonic() - self._sound_at

    def _played(self, chunk: NDArray[np.int16]) -> NDArray[np.int16]:
        if chunk.size and float(np.sqrt(np.mean(np.square(chunk / 32768.0)))) >= CALL_VOICE_RMS:
            self._sound_at = time.monotonic()
        return chunk

    async def received(self) -> AsyncIterator[NDArray[np.int16]]:
        """Yield a ringback tone until the other side answers, then their audio until the call ends."""
        index = 0
        while self._ringback and not self.connected and self.reason is None:
            yield self._played(ringback(index))
            index += 1
            if index < _RINGBACK_LEAD_CHUNKS:
                continue  # a little queued ahead, so the tone has no gaps
            try:
                await asyncio.wait_for(self._answered.wait(), RINGBACK_CHUNK_S)
            except asyncio.TimeoutError:
                pass
        while True:
            chunk = await self._incoming.get()
            if chunk is None:
                return
            yield self._played(chunk)

    async def hang_up(self) -> None:
        """End the call from Reachy's side (ringing or on) and close the socket."""
        self._finish(ENDED_HUNG_UP)
        try:
            await self._socket.send(json.dumps({"op": "hangup"}))
        except Exception:
            pass
        await self.close()

    async def close(self) -> None:
        """Close the socket (which hangs up) and stop the link's tasks."""
        try:
            await self._socket.close()
        except Exception:
            pass
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._finish(self.reason or ENDED_FAILED)

    def _finish(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason
            self._ended_at = time.monotonic()
        self._answered.set()
        while True:
            try:
                self._incoming.put_nowait(None)
                return
            except asyncio.QueueFull:
                self._incoming.get_nowait()

    async def _receive_loop(self) -> None:
        try:
            async for message in self._socket:
                if isinstance(message, bytes):
                    if not self.connected:
                        continue
                    chunk = self._limiter.process(np.frombuffer(message, dtype="<i2").astype(np.int16))
                    if self._incoming.full():
                        self._incoming.get_nowait()  # playback fell behind: drop the oldest
                    self._incoming.put_nowait(chunk)
                    continue
                try:
                    event = json.loads(message)
                except ValueError:
                    continue
                kind = event.get("event") if isinstance(event, dict) else None
                if kind == "connected":
                    self.connected = True
                    self._connected_at = time.monotonic()
                    self._answered.set()
                elif kind == "ended":
                    self._finish(str(event.get("reason") or ENDED_FAILED))
                    return
        except Exception as error:
            logger.info("Call link closed: %s", type(error).__name__)
        self._finish(ENDED_FAILED)

    async def _send_loop(self) -> None:
        try:
            while True:
                await self._socket.send(await self._outgoing.get())
        except Exception:
            return


@dataclass(frozen=True)
class Incoming:
    """An approved person calling Reachy, held ringing by the service."""

    call_id: str
    name: str


class CallManager:
    """The call service as the app sees it: placing and answering calls, who is calling, and the call on now.

    The service's /events socket is kept open on a thread of its own (reconnecting every ``RECONNECT_S``);
    calls themselves run on the loop of whoever places or answers them. ``on_incoming`` and
    ``on_ringing_ended`` are called from that thread.
    """

    RECONNECT_S = 5.0

    def __init__(self, url: str, token: str) -> None:
        """Talk to the service at ``url`` (its /call socket) with ``token``."""
        self._url = url
        self._events_url = url.rsplit("/", 1)[0] + "/events"
        self._token = token
        self._lock = threading.Lock()
        self._ringing: Incoming | None = None
        # The call on now, its loop, and its activity log kind and person.
        self._active: tuple[CallLink, asyncio.AbstractEventLoop, str, str] | None = None
        self._events_loop: asyncio.AbstractEventLoop | None = None
        self._events_socket: Any = None
        self.on_incoming: Callable[[Incoming], None] | None = None
        self.on_ringing_ended: Callable[[Incoming], None] | None = None

    @property
    def ringing(self) -> Incoming | None:
        """The incoming call ringing now, if any."""
        with self._lock:
            return self._ringing

    @property
    def on_a_call(self) -> bool:
        """Whether a call (placed or answered) is on now."""
        with self._lock:
            return self._active is not None

    @property
    def linked(self) -> bool:
        """Whether the event socket to the call service is connected now."""
        with self._lock:
            return self._events_socket is not None

    def start(self) -> None:
        """Keep the event socket open from a daemon thread."""
        threading.Thread(target=lambda: asyncio.run(self._events()), daemon=True, name="call-events").start()

    async def place(self, name: str) -> CallLink:
        """Call ``name`` (approved by the service); raises OSError when the service cannot be reached."""
        try:
            link = await CallLink.open(self._url, self._token, name)
        except OSError:
            activity_log.record("call_out", name, ENDED_FAILED)
            raise
        self._track(link, "call_out", name)
        return link

    async def answer(self) -> CallLink | None:
        """Answer the call ringing now; None when nothing rings. Raises OSError when the service is down."""
        with self._lock:
            incoming, self._ringing = self._ringing, None
        if incoming is None:
            return None
        self._notify(self.on_ringing_ended, incoming)
        try:
            link = await CallLink.answer(self._url, self._token, incoming.call_id)
        except OSError:
            activity_log.record("call_in", incoming.name, ENDED_FAILED)
            raise
        self._track(link, "call_in", incoming.name)
        return link

    def decline(self, outcome: str = ENDED_DECLINED) -> Incoming | None:
        """Decline the call ringing now (thread-safe), logged as ``outcome``; return it, or None when nothing rings."""
        with self._lock:
            incoming, self._ringing = self._ringing, None
            loop, socket = self._events_loop, self._events_socket
        if incoming is None:
            return None
        activity_log.record("call_in", incoming.name, outcome)
        self._notify(self.on_ringing_ended, incoming)
        if loop is not None and socket is not None:
            message = json.dumps({"op": "decline", "call_id": incoming.call_id})
            asyncio.run_coroutine_threadsafe(socket.send(message), loop)
        return incoming

    def finished(self, link: CallLink) -> None:
        """Forget ``link`` once its call is over, noting it in the activity log."""
        with self._lock:
            if self._active is None or self._active[0] is not link:
                return
            _, _, kind, who = self._active
            self._active = None
        activity_log.record(kind, who, link.reason or ENDED_FAILED, link.connected_s)

    @property
    def busy(self) -> bool:
        """Whether a call rings or is on now (thread-safe); antenna touches do nothing meanwhile."""
        with self._lock:
            return self._ringing is not None or self._active is not None

    def _track(self, link: CallLink, kind: str, who: str) -> None:
        with self._lock:
            self._active = (link, asyncio.get_running_loop(), kind, who)

    @staticmethod
    def _notify(callback: Callable[[Incoming], None] | None, incoming: Incoming) -> None:
        if callback is None:
            return
        try:
            callback(incoming)
        except Exception as error:
            logger.warning("Incoming call callback failed: %s", type(error).__name__)

    def _on_event(self, message: Any) -> None:
        try:
            event = json.loads(message)
        except (TypeError, ValueError):
            return
        if not isinstance(event, dict):
            return
        kind, call_id = event.get("event"), str(event.get("call_id") or "")
        if kind == "incoming" and call_id:
            incoming = Incoming(call_id, str(event.get("name") or ""))
            with self._lock:
                self._ringing = incoming
            logger.info("Incoming call ringing")
            self._notify(self.on_incoming, incoming)
        elif kind == "incoming_ended":
            with self._lock:
                ended = self._ringing if self._ringing is not None and self._ringing.call_id == call_id else None
                if ended is not None:
                    self._ringing = None
            if ended is not None:
                logger.info("Incoming call stopped ringing reason=%s", event.get("reason"))
                activity_log.record("call_in", ended.name, "missed")
                self._notify(self.on_ringing_ended, ended)

    async def _events(self) -> None:
        self._events_loop = asyncio.get_running_loop()
        while True:
            try:
                socket = await _connect(self._events_url, self._token)
            except OSError:
                await asyncio.sleep(self.RECONNECT_S)
                continue
            with self._lock:
                self._events_socket = socket
            try:
                async for message in socket:
                    self._on_event(message)
            except Exception as error:
                logger.info("Call events closed: %s", type(error).__name__)
            with self._lock:
                self._events_socket = None
                ringing, self._ringing = self._ringing, None
            if ringing is not None:
                activity_log.record("call_in", ringing.name, "missed")
                self._notify(self.on_ringing_ended, ringing)
            await asyncio.sleep(self.RECONNECT_S)
