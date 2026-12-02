"""Calm e-ink screens for a TRMNL display: drawings, web pictures, word cards, short text and drawing lessons.

The TRMNL polls a small HTTP server here (its "bring your own server" API: ``/api/setup``,
``/api/display``, ``/api/log``) and draws whatever PNG the reply points to. Screens are 800x480
2-bit grayscale, the four grays the TRMNL OG draws. Text is typed by the renderer, never drawn by
the image model, so accents and spelling are always right. With nothing new for 30 minutes the
display returns to a resting "¡Hola! Soy Reachy" card.
"""

import io
import os
import re
import sys
import json
import math
import time
import zlib
import base64
import struct
import asyncio
import hashlib
import logging
import functools
import threading
import subprocess
import unicodedata
from typing import Any, Literal, Callable, Sequence
from pathlib import Path
from dataclasses import dataclass

import numpy as np
import openai
from PIL import Image, ImageOps, ImageDraw, ImageFont, ImageFilter
from google import genai
from openai import AsyncOpenAI
from google.genai import types
from google.genai import errors as genai_errors
from PIL.PngImagePlugin import PngInfo

from reachy_mini_conversation_app.eink_server import (
    DEVICE,
    SERVER,
    CURRENT,
    RECENT_S,
    is_awake,
    read_json,
    write_json,
    fingerprint,
    running_pid,
    recent_screens,
    current_filename,
)
from reachy_mini_conversation_app.usage_costs import get_ledger
from reachy_mini_conversation_app.web_pictures import WebPicture, WebPictures, PictureError


logger = logging.getLogger(__name__)

WIDTH, HEIGHT = 800, 480
MAX_PNG_BYTES = 90_000  # the TRMNL OG does not draw larger images
DRAWING_TIMEOUT_S = 20.0
# Models named gpt-image-* are OpenAI's; any other DISPLAY_IMAGE_MODEL is a Gemini image model. Medium
# quality at 4:3 took 10-12 s and 301 image tokens for a drawing or an edit with gpt-image-2.5-flare; low
# left blotchy fills (checked 2026-10-27).
OPENAI_IMAGE_PREFIX = "gpt-image"
# Typed Any: openai 2.28 lists only the older fixed sizes, though the API takes any multiple-of-16 size.
OPENAI_IMAGE_SIZE: Any = "1024x768"
OPENAI_IMAGE_QUALITY: Literal["medium"] = "medium"
# Leaves time to draw the subject instead within the conversation's 30 s tool deadline.
PICTURE_TIMEOUT_S = 12.0
SERVER_START_TIMEOUT_S = 5.0
MAX_TEXT_LINES = 6
MAX_STEPS = 4
# Accurate shapes but bold lines and big flat areas: thin lines break into dashes in four grays, and busy
# scenes turn into dark noisy blobs on the TRMNL (seen 2026-10-25 with a detailed encyclopedia style).
DRAWING_PROMPT = (
    "A clean, simple illustration of {subject}, like a modern flat illustration in a children's science book: "
    "accurate shapes and proportions with only the main details, bold thick black outlines, large flat areas of "
    "light grey and medium grey on a plain white background. No small details, thin lines, hatching, texture, "
    "gradients or shading. No text, letters, numbers or labels. No cartoon faces or eyes on objects. One subject, "
    "centered, filling most of the frame. Calm and suitable for a family home, nothing gory."
)
# Camera photo edits ("make me a pirate"): clearly them (their real features, a costume for creatures), on white,
# with bold outlines and flat greys. Naming features like glasses made the model add them, so it keeps them "as in
# the photo, adding nothing" (checked 2026-10-25 on synthetic photos).
PHOTO_EDIT_PROMPT = (
    "Make a new picture from this camera photo: {edit}. Make that change clear and obvious, but keep each person's "
    "likeness so the family recognises them at once: their real face shape, eyes, eyebrows, nose, mouth, hairstyle, "
    "facial hair, age and expression exactly as in the photo, adding nothing they do not have. When the change turns "
    "them into an animal, creature or character, show it as a full costume with their own face showing, so it is "
    "clearly them. Draw faces with a little more detail than the rest. Leave out the room and clutter: a plain white "
    "background. Draw it as a clean illustration with bold black outlines and flat areas of light grey and medium "
    "grey; no hatching, texture, gradients or shading. No text, letters, numbers or labels. Calm and suitable for a "
    "family home, nothing gory."
)
# Drawings are cached per style, so a new style never shows old drawings: drawings/ holds the 2026-10-24
# cartoons and drawings-v2/ the too-detailed encyclopedia style; neither is used any more.
DRAWINGS_DIR = "drawings-v3"
# Drawings a game shows (the treasure hunt's ball, shoe, Lego): kept apart so the gallery does not list them.
GAME_PICTURES_DIR = "game-pictures"
# Planes out the window: one side view per aircraft type and livery, drawn once and kept. Medium quality at 3:2 drew
# an exact TAP A321neo (doors, sharklets, livery) in 15 s and 343 image tokens, as good as high quality at 8x the
# tokens; without "no registration marks" the model invents one (2026-12-01).
PLANES_DIR = "planes"
WINDOW_STRIP_MIN_DEG = 14.0  # the strip shows at least this much sky; higher paths squash the skyline to fit
PLANE_PROMPT = (
    "Exact side-view profile illustration (orthographic elevation, no perspective) of {plane}, nose pointing right, "
    "landing gear retracted, flying. Aviation-poster technical illustration: accurate proportions, door layout, "
    "engines and wingtips of this exact aircraft type, flat clean colour areas, crisp fine outlines, cabin windows as "
    "a neat row, subtle panel lines. The whole aircraft fits in the frame with generous margin. Plain pure white "
    "background, no ground, no shadow, no clouds, no frame, no registration marks, no caption or text other than "
    "the livery's own titles."
)
PLANE_IMAGE_SIZE: Any = "1536x1024"
# Planes are drawn in the background, so they may take longer than a drawing someone waits for.
PLANE_TIMEOUT_S = 60.0
# Drawing lessons are one 2x2 "how to draw" sheet cut into its panels: separate drawings per step never showed the
# same drawing growing (six subjects, 2026-10-30). Without "including the last one" the last panel came back all
# black; asked for faces only on animals, houses and rockets still got them.
LESSON_PROMPT = (
    "A 'how to draw' tutorial sheet for young children (ages 3 to 5): how to draw a very simple, cute {subject} "
    "in 4 steps, as a 2x2 grid of four equal panels separated by thin light grey lines (step 1 top-left, step 2 "
    "top-right, step 3 bottom-left, step 4 bottom-right). All four panels show the same drawing at exactly the "
    "same size and position, growing step by step. In every panel, including the last one, the lines drawn in "
    "earlier steps are light grey and only the lines added in that step are thick black. Each step adds about "
    "the same small amount, one to three simple shapes: step 1 is the one biggest shape, steps 2 and 3 add the "
    "main parts, and step 4 adds the small details, which completes the drawing. Only simple shapes a small child "
    "can copy (circles, ovals, straight lines, simple curves, triangles, rectangles), as few lines as possible. "
    "Only people, animals, aliens, monsters and other characters get a simple friendly face; never draw a face on "
    "objects, buildings, vehicles or food. Bold clean outlines on a plain white background, no shading, no colour, "
    "no fills except small black pupils. No text, letters or numbers anywhere."
)
# Captions come from reading the finished sheet, so they name what each panel really adds: right on 12 of 12 test
# sheets in 2-5 s. gpt-6-luna was under a second faster but wordier and once wrong (2026-10-30).
LESSON_CAPTION_MODEL = "gemini-3.8-flash"
LESSON_CAPTION_PROMPT = (
    "This is a 2x2 'how to draw {subject}' sheet for children aged 3 to 5: panel 1 top-left, 2 top-right, 3 "
    "bottom-left, 4 bottom-right. In each panel the thick black lines are what that step adds; light grey lines "
    "were drawn in earlier steps. For each panel write a caption of at most 8 short words a small child "
    "understands, naming the shapes that step adds and what they are for (like 'Un óvalo grande para el cuerpo' "
    "or 'Two triangles for the ears'). Describe only what is black in that panel. Write the captions in the "
    "language of this title: {title}. "
    'Answer JSON: {{"captions": ["...", "...", "...", "..."]}}'
)
# The sheet (up to DRAWING_TIMEOUT_S) and its captions fit the conversation's 30 s tool deadline.
CAPTION_TIMEOUT_S = 10.0
CAPTION_HEDGE_S = 4.0
LESSONS_DIR = "lessons"
_ASSETS = Path(__file__).parent / "static" / "eink"
_GREY, _LIGHT_GREY = 85, 170
_LEVEL_EDGES = (64, 128, 230)


class DrawingError(RuntimeError):
    """A drawing could not be made."""


@functools.lru_cache(maxsize=64)
def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "Atkinson-Bold.ttf" if bold else "Atkinson-Regular.ttf"
    return ImageFont.truetype(str(_ASSETS / name), size)


def _fitted(text: str, width: int, largest: int, smallest: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    """Return the largest font, down to ``smallest``, that fits ``text`` on one line of ``width``."""
    for size in range(largest, smallest, -2):
        if _font(size, bold).getlength(text) <= width:
            return _font(size, bold)
    return _font(smallest, bold)


def _wrapped(text: str, font: ImageFont.FreeTypeFont, width: int, max_lines: int) -> list[str]:
    """Break ``text`` into at most ``max_lines`` lines of ``width``, ending with "…" when cut."""
    lines: list[str] = []
    for word in text.split():
        if lines and font.getlength(f"{lines[-1]} {word}") <= width:
            lines[-1] = f"{lines[-1]} {word}"
        else:
            lines.append(word)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(" ,.;:") + "…"
    return lines


def _draw_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: ImageFont.FreeTypeFont,
    *,
    left: int,
    width: int,
    top: int,
    fill: int = 0,
    centered: bool = False,
) -> int:
    """Draw ``lines`` from ``top`` and return the y just below them."""
    line_height = int(font.size * 1.2)
    for line in lines:
        x = left + (width - font.getlength(line)) / 2 if centered else left
        draw.text((x, top), line, font=font, fill=fill)
        top += line_height
    return top


def encode_png(image: Image.Image) -> bytes:
    """Encode an 800x480 image as the 2-bit grayscale PNG the TRMNL OG draws (levels 0, 85, 170, 255)."""
    gray = np.asarray(image.convert("L").resize((WIDTH, HEIGHT)))
    # Only near-white stays white, so a drawing's light-grey fill becomes one even grey, not speckles.
    levels = np.digitize(gray, _LEVEL_EDGES).astype(np.uint8)
    packed = (levels[:, 0::4] << 6) | (levels[:, 1::4] << 4) | (levels[:, 2::4] << 2) | levels[:, 3::4]
    scanlines = b"".join(b"\x00" + row.tobytes() for row in packed)

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    header = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 2, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(scanlines, 9))
        + chunk(b"IEND", b"")
    )


def render_home() -> bytes:
    """Render the resting card: the cartoon Reachy and a greeting."""
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    robot = Image.open(_ASSETS / "reachy.png")
    canvas.paste(robot, (60, (HEIGHT - robot.height) // 2))
    draw = ImageDraw.Draw(canvas)
    draw.text((440, 150), "¡Hola!", font=_font(84, bold=True), fill=0)
    draw.text((444, 262), "Soy Reachy", font=_font(40, bold=True), fill=0)
    draw.text((444, 318), "Hi, I'm Reachy", font=_font(30), fill=_GREY)
    return encode_png(canvas)


def render_drawing(picture: Image.Image, caption: str = "") -> bytes:
    """Render a drawing filling the screen, with an optional caption below it."""
    return _picture_screen(picture.convert("L"), caption)


def render_photo(picture: Image.Image, caption: str = "", source: str = "") -> bytes:
    """Render a photo dithered to the four grays, with an optional caption and its source site."""
    gray = ImageOps.autocontrast(picture.convert("L"), cutoff=1)
    palette = Image.new("P", (1, 1))
    palette.putpalette([level for level in (0, 85, 170, 255) for _ in range(3)])
    return _picture_screen(gray, caption, source, palette)


def _picture_screen(picture: Image.Image, caption: str, source: str = "", palette: Image.Image | None = None) -> bytes:
    """Lay out a picture over an optional caption; with ``palette``, dither it to those grays."""
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    picture_height = HEIGHT - 80 if caption else HEIGHT - 20
    fitted = ImageOps.contain(picture, (WIDTH - 20, picture_height))
    if palette is not None:
        fitted = fitted.convert("RGB").quantize(palette=palette, dither=Image.Dither.FLOYDSTEINBERG).convert("L")
    canvas.paste(fitted, ((WIDTH - fitted.width) // 2, 10 + (picture_height - fitted.height) // 2))
    draw = ImageDraw.Draw(canvas)
    if caption:
        font = _fitted(caption, WIDTH - 40, 48, 26)
        _draw_lines(
            draw,
            _wrapped(caption, font, WIDTH - 40, 1),
            font,
            left=20,
            width=WIDTH - 40,
            top=HEIGHT - 66,
            centered=True,
        )
    if source:
        font = _font(16)
        draw.text((WIDTH - 12 - font.getlength(source), HEIGHT - 22), source, font=font, fill=_GREY)
    return encode_png(canvas)


_TYPOGRAPHY = str.maketrans({"\u201c": "«", "\u201d": "»", "\u2018": "'", "\u2019": "'", "\u2014": "-", "\u2013": "-"})


def _latin(text: str) -> str:
    """Keep what the bundled fonts draw (Latin-1): curly quotes become « » and ', anything else (emoji) goes."""
    return "".join(char for char in text.translate(_TYPOGRAPHY) if ord(char) < 256).strip()


def render_magazine(photo: Image.Image, headline: str, lines: list[str], issue: str) -> bytes:
    """Render a magazine cover: the masthead, issue line, headline and cover lines left, the photo right."""
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    column = 330
    gray = ImageOps.autocontrast(photo.convert("L"), cutoff=1)
    cropped = ImageOps.fit(gray, (WIDTH - column, HEIGHT), centering=(0.5, 0.4))
    palette = Image.new("P", (1, 1))
    palette.putpalette([level for level in (0, 85, 170, 255) for _ in range(3)])
    dithered = cropped.convert("RGB").quantize(palette=palette, dither=Image.Dither.FLOYDSTEINBERG).convert("L")
    canvas.paste(dithered, (column, 0))
    draw = ImageDraw.Draw(canvas)
    width = column - 36
    masthead = _fitted_display("RICHIE", width, 120, 60)
    draw.text((18, 6), "RICHIE", font=masthead, fill=0)
    top = 14 + int(masthead.size * 1.2)
    issue_font = _fitted(_latin(issue), width, 15, 10)
    draw.text((20, top), _latin(issue), font=issue_font, fill=0)
    top += 26
    draw.rectangle((18, top, 18 + width, top + 4), fill=0)
    top += 16
    headline_text = _latin(headline).upper()
    for size in range(44, 22, -2):
        font = _display_font(size)
        wrapped = _wrapped(headline_text, font, width, 4)
        if not wrapped[-1].endswith("…"):
            break
    top = _draw_lines(draw, wrapped, font, left=18, width=width, top=top) + 8
    cover_font = _font(18, bold=True)
    for line in lines[:2]:
        if top > HEIGHT - 50:
            break
        top = (
            _draw_lines(
                draw, _wrapped(f"+ {_latin(line)}", cover_font, width, 2), cover_font, left=18, width=width, top=top
            )
            + 6
        )
    return encode_png(canvas)


def render_word(
    word: str, pronunciation: str = "", meaning: str = "", header: str = "", picture: Image.Image | None = None
) -> bytes:
    """Render a word card: optional header, the word, how to say it, its meaning and an optional picture."""
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(canvas)
    if picture is not None:
        fitted = ImageOps.contain(picture.convert("L"), (320, HEIGHT - 40))
        canvas.paste(fitted, (20 + (320 - fitted.width) // 2, (HEIGHT - fitted.height) // 2))
        left, width, centered = 370, WIDTH - 400, False
    else:
        left, width, centered = 40, WIDTH - 80, True
    top = 40
    if header:
        font = _font(30)
        lines = _wrapped(header, font, width, 2)
        top = _draw_lines(draw, lines, font, left=left, width=width, top=top, fill=_GREY, centered=centered) + 10
    word_font = _fitted(word, width, 120, 44)
    top = _draw_lines(
        draw, _wrapped(word, word_font, width, 2), word_font, left=left, width=width, top=top, centered=centered
    )
    if pronunciation:
        font = _font(38)
        top = _draw_lines(
            draw,
            _wrapped(pronunciation, font, width, 1),
            font,
            left=left,
            width=width,
            top=top,
            fill=_GREY,
            centered=centered,
        )
    if meaning:
        top += 16
        rule_left = left + width // 4 if centered else left
        draw.line((rule_left, top, rule_left + (width // 2 if centered else width), top), fill=_LIGHT_GREY, width=3)
        font = _font(44, bold=True)
        _draw_lines(
            draw, _wrapped(meaning, font, width, 2), font, left=left, width=width, top=top + 22, centered=centered
        )
    return encode_png(canvas)


def _draw_sky(draw: ImageDraw.ImageDraw, sky: str, left: int, top: int, size: int) -> None:
    """Draw a weather picture for a ``weather.condition_key`` group in a ``size`` square: sun, cloud, rain..."""
    unit = size / 10
    line = max(3, round(unit * 0.5))

    def cloud(x: float, y: float, fill: int) -> None:
        # Black shapes, then the fill inset by the line width, so only the outer silhouette is outlined.
        for grow, colour in ((line, 0), (0, fill)):
            for cx, cy, r in ((3.2, 5.6, 1.9), (5.3, 4.6, 2.5), (7.3, 5.8, 1.7)):
                draw.ellipse(
                    (
                        x + (cx - r) * unit - grow,
                        y + (cy - r) * unit - grow,
                        x + (cx + r) * unit + grow,
                        y + (cy + r) * unit + grow,
                    ),
                    fill=colour,
                )
            draw.rectangle((x + 3.2 * unit, y + 5.4 * unit, x + 7.3 * unit, y + 7.5 * unit + grow), fill=colour)

    def sun(cx: float, cy: float, r: float) -> None:
        for step in range(8):
            angle = step * math.pi / 4
            inner, outer = r * 1.35, r * 1.85
            draw.line(
                (
                    cx + inner * math.cos(angle),
                    cy + inner * math.sin(angle),
                    cx + outer * math.cos(angle),
                    cy + outer * math.sin(angle),
                ),
                fill=0,
                width=line,
            )
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=_LIGHT_GREY, outline=0, width=line)

    if sky in ("clear", "mostly_clear"):
        sun(left + 5 * unit, top + 5 * unit, 2.3 * unit)
        return
    if sky == "partly_cloudy":
        sun(left + 6.8 * unit, top + 3.0 * unit, 2.0 * unit)
        cloud(left, top + unit, 255)
        return
    cloud(left, top - unit, _LIGHT_GREY if sky in ("rain", "heavy_rain", "showers", "storm") else 255)
    bottom = top + 7.2 * unit
    if sky in ("drizzle", "rain", "heavy_rain", "showers"):
        drops = 5 if sky == "heavy_rain" else 3
        for i in range(drops):
            x = left + (3.0 + i * 4.4 / max(1, drops - 1)) * unit
            draw.line((x, bottom, x - 0.6 * unit, bottom + 1.8 * unit), fill=0, width=line)
    elif sky == "snow":
        for i in range(3):
            x, y = left + (3.4 + i * 1.6) * unit, bottom + (0.8 + (i % 2) * 0.9) * unit
            draw.ellipse((x - 0.4 * unit, y - 0.4 * unit, x + 0.4 * unit, y + 0.4 * unit), fill=0)
    elif sky == "storm":
        x, y = left + 5 * unit, bottom
        draw.line(
            [(x, y), (x - unit, y + 1.3 * unit), (x + 0.3 * unit, y + 1.3 * unit), (x - 0.7 * unit, y + 2.6 * unit)],
            fill=0,
            width=line,
        )
    elif sky == "fog":
        for i in range(2):
            y = bottom + (0.6 + i * 1.1) * unit
            draw.line((left + 2.4 * unit, y, left + 7.8 * unit, y), fill=_GREY, width=line)


def render_morning_page(
    weekday: str,
    date_line: str,
    phrase: str,
    translation: str,
    *,
    sky: str | None = None,
    temperature: str = "",
    temperatures: str = "",
    conditions: str = "",
    picture: Image.Image | None = None,
) -> bytes:
    """Render the morning page: the day and the weather (now and today's) on the left, a phrase of the day on the right."""
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(canvas)
    column = 360
    day_font = _fitted_display(weekday.upper(), column - 40, 96, 48)
    draw.text((32, 18), weekday.upper(), font=day_font, fill=0)
    top = 30 + int(day_font.size * 1.25)
    draw.text((34, top), date_line, font=_fitted(date_line, column - 40, 34, 20, bold=False), fill=_GREY)
    if sky is not None:
        _draw_sky(draw, sky, 30, 230, 170)
        top = 236
        if temperature:
            draw.text((224, top), "ahora", font=_font(22), fill=_GREY)
            draw.text((222, top + 26), temperature, font=_fitted(temperature, 130, 64, 30), fill=0)
            top += 106
        range_size = 30 if temperature else 52
        draw.text((210, top), temperatures, font=_fitted(temperatures, 150, range_size, 20), fill=0)
        if conditions:
            font = _fitted(conditions, 150, 24 if temperature else 28, 16, bold=False)
            top += int(range_size * 1.3)
            _draw_lines(draw, _wrapped(conditions, font, 150, 2), font, left=212, width=150, top=top, fill=_GREY)
    draw.line((column, 36, column, HEIGHT - 36), fill=_LIGHT_GREY, width=3)
    right, width = column + 30, WIDTH - column - 60
    top = 40
    if picture is not None:
        fitted = ImageOps.contain(picture.convert("L"), (width, 210))
        canvas.paste(fitted, (right + (width - fitted.width) // 2, 20 + (210 - fitted.height) // 2))
        top = 246
    for text, largest, smallest, bold, fill in ((phrase, 44, 28, True, 0), (translation, 30, 20, False, _GREY)):
        for size in range(largest, smallest - 1, -2):
            font = _font(size, bold)
            lines = _wrapped(text, font, width, 2)
            if not lines[-1].endswith("…"):
                break
        top = _draw_lines(draw, lines, font, left=right, width=width, top=top, fill=fill, centered=True) + 6
    return encode_png(canvas)


def _draw_note(draw: ImageDraw.ImageDraw, left: int, top: int, size: int, fill: int) -> None:
    """Draw a music note in a ``size`` square (the bundled font has no note glyph)."""
    head = size * 0.42
    stem = max(2, size // 12)
    head_top = top + size - head
    draw.ellipse((left, head_top, left + head * 1.3, top + size), fill=fill)
    x = left + head * 1.3 - stem
    draw.rectangle((x, top, x + stem, head_top + head / 2), fill=fill)
    draw.polygon(
        [(x, top), (x + size * 0.45, top + size * 0.22), (x + size * 0.45, top + size * 0.4), (x, top + size * 0.18)],
        fill=fill,
    )


def render_now_playing(art: Image.Image | None, title: str, artist: str = "", album: str = "") -> bytes:
    """Render the music card: album art on the left, a small note, the title, the artist and the album."""
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(canvas)
    side = HEIGHT - 40
    if art is not None:
        gray = ImageOps.autocontrast(ImageOps.fit(art.convert("L"), (side, side)), cutoff=1)
        palette = Image.new("P", (1, 1))
        palette.putpalette([level for level in (0, 85, 170, 255) for _ in range(3)])
        dithered = gray.convert("RGB").quantize(palette=palette, dither=Image.Dither.FLOYDSTEINBERG).convert("L")
        canvas.paste(dithered, (20, 20))
    else:
        draw.rounded_rectangle((20, 20, 20 + side, 20 + side), radius=16, fill=_LIGHT_GREY)
        _draw_note(draw, 20 + side // 2 - 70, 20 + side // 2 - 80, 160, _GREY)
    left = 20 + side + 30
    width = WIDTH - left - 24
    blocks: list[tuple[list[str], ImageFont.FreeTypeFont, int]] = []
    font = _fitted(title, width, 46, 30)
    blocks.append((_wrapped(title, font, width, 4), font, 0))
    if artist:
        font = _font(30)
        blocks.append((_wrapped(artist, font, width, 2), font, 0))
    if album:
        font = _font(24)
        blocks.append((_wrapped(album, font, width, 2), font, _GREY))
    gaps = 14
    height = 44 + sum(int(f.size * 1.2) * len(lines) + gaps for lines, f, _ in blocks)
    top = max(24, (HEIGHT - height) // 2)
    _draw_note(draw, left, top, 30, _GREY)
    top += 44
    for lines, font, fill in blocks:
        top = _draw_lines(draw, lines, font, left=left, width=width, top=top, fill=fill) + gaps
    return encode_png(canvas)


@functools.lru_cache(maxsize=16)
def _serif(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(_ASSETS / "Bask-Regular.ttf"), size)


def _cut_out(picture: Image.Image) -> tuple[Image.Image, Image.Image]:
    """Return ``picture`` cropped to its subject and a mask of the subject: the white touching the edges is left out."""
    gray = picture.convert("L")
    # The subject is grown by 4 px before the fill and shrunk back after, so the fill cannot leak into a white
    # fuselage through gaps in its faint outline (2 px let it into 2 of 102 drawings, 2026-12-02).
    regions = gray.point(lambda value: 255 if value > 246 else 0).filter(ImageFilter.MinFilter(9))
    for corner in ((0, 0), (gray.width - 1, 0), (0, gray.height - 1), (gray.width - 1, gray.height - 1)):
        if regions.getpixel(corner) == 255:
            ImageDraw.floodfill(regions, corner, 128)
    mask = regions.point(lambda value: 0 if value == 128 else 255).filter(ImageFilter.MinFilter(9))
    box = mask.getbbox() or (0, 0, gray.width, gray.height)
    return gray.crop(box), mask.crop(box)


def render_window_plane(
    picture: Image.Image | None,
    *,
    airline: str,
    aircraft: str = "",
    origin: str = "",
    destination: str = "",
    facts: str = "",
    stamp: str = "",
    footer: str = "",
    skyline: Sequence[tuple[float, float]] = (),
    path: Sequence[tuple[float, float]] = (),
    heading: str = "Desde la ventana",
    note: str = "",
) -> bytes:
    """Render a plane seen from the window, like a print with its label, over the window's skyline and its path.

    ``skyline`` is the rooftop line as (bearing, elevation) pairs from left to right, bearings increasing past 360;
    ``path`` is where the plane will cross the view, in the same bearings, drawn dotted with an arrow at its end.
    ``note`` is a hint under the facts of what there is to see ("un puntito o su estela").
    """
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(canvas)
    _spaced(draw, 40, 30, _latin(heading).upper(), _serif(14), 4, _GREY)
    if stamp:
        stamp = _latin(stamp).upper()
        _spaced(draw, WIDTH - 40 - _spaced_width(stamp, _serif(14), 3), 30, stamp, _serif(14), 3, _GREY)
    left = 40
    if picture is not None:
        _plane_print(canvas, picture, (30, 64, 510, 264))
        left = 540
    _plane_label(draw, left, 88, WIDTH - 40 - left, airline, aircraft, origin, destination, facts, note)
    if len(skyline) >= 2:
        _window_strip(draw, (40, 300, WIDTH - 40, 424), skyline, path)
    draw.line([(40, HEIGHT - 44), (WIDTH - 40, HEIGHT - 44)], fill=_LIGHT_GREY, width=1)
    if footer:
        _spaced(draw, 40, HEIGHT - 26, _latin(footer).upper(), _serif(13), 3, _GREY)
    return encode_png(canvas)


def _plane_print(canvas: Image.Image, picture: Image.Image, box: tuple[int, int, int, int]) -> None:
    """Paste the plane cut out of its white background, shaded with dots in four greys, centred in ``box``."""
    plane, mask = _cut_out(picture)
    width, height = box[2] - box[0], box[3] - box[1]
    scale = min(width / plane.width, height / plane.height)
    size = (round(plane.width * scale), round(plane.height * scale))
    plane, mask = plane.resize(size, Image.Resampling.LANCZOS), mask.resize(size, Image.Resampling.LANCZOS)
    palette = Image.new("P", (1, 1))
    palette.putpalette([level for level in (0, 85, 170, 255) for _ in range(3)])
    dots = plane.convert("RGB").quantize(palette=palette, dither=Image.Dither.FLOYDSTEINBERG).convert("L")
    position = (box[0] + (width - size[0]) // 2, box[1] + (height - size[1]) // 2)
    canvas.paste(dots, position, mask.point(lambda v: 255 * (v > 110)))


def _plane_label(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    width: int,
    airline: str,
    aircraft: str,
    origin: str,
    destination: str,
    facts: str,
    note: str = "",
) -> None:
    """Draw the airline, the type, "origin / a destination", the facts and the note, each shrunk to fit ``width``."""

    def fitted(text: str, size: int, smallest: int) -> ImageFont.FreeTypeFont:
        font = _serif(size)
        while font.size > smallest and font.getlength(text) > width:
            font = _serif(font.size - 1)
        return font

    title = _latin(airline or aircraft)
    font = fitted(title, 30, 18)
    draw.text((x, y), title, font=font, fill=0)
    y += 40
    if airline and aircraft:
        kind = _latin(aircraft)
        draw.text((x, y), kind, font=fitted(kind, 17, 13), fill=_GREY)
        y += 28
    y += 14
    if origin and destination:
        origin, destination = _latin(origin), _latin(destination)
        font = fitted(max(origin, f"a {destination}", key=_serif(20).getlength), 20, 14)
        draw.text((x, y), origin, font=font, fill=0)
        y += 28
        draw.text((x, y), "a", font=font, fill=_GREY)
        draw.text((x + font.getlength("a "), y), destination, font=font, fill=0)
        y += 40
    elif origin or destination:  # one end only: "desde Lisboa" or "a Lisboa"
        word, place = ("desde", origin) if origin else ("a", destination)
        place = _latin(place)
        font = fitted(f"{word} {place}", 20, 14)
        draw.text((x, y), word, font=font, fill=_GREY)
        draw.text((x + font.getlength(f"{word} "), y), place, font=font, fill=0)
        y += 40
    if facts:
        draw.text((x, y), _latin(facts), font=fitted(_latin(facts), 15, 12), fill=_GREY)
        y += 24
    if note:
        draw.text((x, y), _latin(note), font=fitted(_latin(note), 15, 12), fill=_GREY)


def _window_strip(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    skyline: Sequence[tuple[float, float]],
    path: Sequence[tuple[float, float]],
) -> None:
    """Draw the window's skyline across ``box`` and the plane's path over it, scaled so the path always fits."""
    left, top, right, bottom = box
    first, span = skyline[0][0], skyline[-1][0] - skyline[0][0]
    highest = max((elevation for _, elevation in path), default=0.0)
    ceiling = max(WINDOW_STRIP_MIN_DEG, highest * 1.1)

    def point(bearing: float, elevation: float) -> tuple[float, float]:
        x = left + (bearing - first) / span * (right - left)
        return x, bottom - min(max(elevation, 0.0), ceiling) / ceiling * (bottom - top)

    roofs = [point(*pair) for pair in skyline]
    draw.polygon([(left, bottom), *roofs, (right, bottom)], fill=_LIGHT_GREY)
    draw.line(roofs, fill=_GREY, width=1)
    dots: list[tuple[float, float]] = []
    line = [point(*pair) for pair in path]
    for (x1, y1), (x2, y2) in zip(line, line[1:]):
        steps = max(1, int(math.hypot(x2 - x1, y2 - y1) / 2))
        dots += [(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps) for i in range(steps)]
    for index, (x, y) in enumerate(dots):
        if index % 5 < 3:  # dashes of three dots
            draw.ellipse((x - 1.5, y - 1.5, x + 1.5, y + 1.5), fill=0)
    if len(dots) >= 5:
        (xa, ya), (xb, yb) = dots[-5], dots[-1]
        angle = math.atan2(yb - ya, xb - xa)
        ahead, side = (math.cos(angle), math.sin(angle)), (-math.sin(angle), math.cos(angle))
        draw.polygon(
            [
                (xb + 7 * ahead[0], yb + 7 * ahead[1]),
                (xb - 6 * ahead[0] + 6 * side[0], yb - 6 * ahead[1] + 6 * side[1]),
                (xb - 6 * ahead[0] - 6 * side[0], yb - 6 * ahead[1] - 6 * side[1]),
            ],
            fill=0,
        )


def render_steps(steps: list[tuple[str, Image.Image | None]], title: str = "") -> bytes:
    """Render a visual explanation: up to four numbered panels (a row, or two rows of two) under a title."""
    steps = steps[:MAX_STEPS]
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(canvas)
    top = 10
    if title:
        font = _fitted(title, WIDTH - 40, 40, 26)
        top = _draw_lines(
            draw, _wrapped(title, font, WIDTH - 40, 1), font, left=20, width=WIDTH - 40, top=8, centered=True
        )
    rows = 2 if len(steps) == 4 else 1
    columns = (len(steps) + rows - 1) // rows
    gap = 12
    panel_width = (WIDTH - 20 - gap * (columns - 1)) // columns
    panel_height = (HEIGHT - top - 10 - gap * (rows - 1)) // rows
    caption_size = 26 if rows == 1 else 22
    for index, (caption, picture) in enumerate(steps):
        left = 10 + (index % columns) * (panel_width + gap)
        panel_top = top + (index // columns) * (panel_height + gap)
        draw.rounded_rectangle(
            (left, panel_top, left + panel_width, panel_top + panel_height), radius=12, outline=_LIGHT_GREY, width=2
        )
        font = _fitted(caption, panel_width - 20, caption_size, 16, bold=False)
        lines = _wrapped(caption, font, panel_width - 20, 2 if picture is not None else 5)
        line_height = int(font.size * 1.2)
        if picture is not None:
            caption_top = panel_top + panel_height - 8 - line_height * len(lines)
            box = (panel_width - 16, caption_top - panel_top - 14)
            fitted = ImageOps.contain(picture.convert("L"), box)
            canvas.paste(
                fitted, (left + (panel_width - fitted.width) // 2, panel_top + 8 + (box[1] - fitted.height) // 2)
            )
        else:
            caption_top = panel_top + (panel_height - line_height * len(lines)) // 2
        _draw_lines(draw, lines, font, left=left + 10, width=panel_width - 20, top=caption_top, centered=True)
        _draw_number(draw, index + 1, left + 6, panel_top + 6, 34 if rows == 1 else 28)
    return encode_png(canvas)


def render_lesson(title: str, panels: list[tuple[str, Image.Image]]) -> bytes:
    """Render a drawing lesson: a title over four numbered panels, each a drawing beside its caption."""
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(canvas)
    font = _fitted(title, WIDTH - 40, 34, 24)
    top = _draw_lines(
        draw, _wrapped(title, font, WIDTH - 40, 1), font, left=20, width=WIDTH - 40, top=6, centered=True
    )
    gap = 10
    panel_width, panel_height = (WIDTH - 20 - gap) // 2, (HEIGHT - top - 8 - gap) // 2
    caption_font = _font(24)
    line_height = int(caption_font.size * 1.2)
    for index, (caption, picture) in enumerate(panels[:MAX_STEPS]):
        left = 10 + (index % 2) * (panel_width + gap)
        panel_top = top + (index // 2) * (panel_height + gap)
        draw.rounded_rectangle(
            (left, panel_top, left + panel_width, panel_top + panel_height), radius=12, outline=_LIGHT_GREY, width=2
        )
        side = panel_height - 12
        box = (side, side) if caption else (panel_width - 12, side)
        fitted = ImageOps.contain(picture.convert("L"), box)
        canvas.paste(fitted, (left + 6 + (box[0] - fitted.width) // 2, panel_top + 6 + (side - fitted.height) // 2))
        if caption:
            width = panel_width - side - 24
            lines = _wrapped(caption, caption_font, width, 4)
            caption_top = panel_top + (panel_height - line_height * len(lines)) // 2
            _draw_lines(draw, lines, caption_font, left=left + side + 14, width=width, top=caption_top)
        _draw_number(draw, index + 1, left + 6, panel_top + 6, 30)
    return encode_png(canvas)


def render_writing(letters: list[str], step: int) -> bytes:
    """Render writing practice: the word so far above the letter to copy now, or the whole word once done.

    ``letters`` are capitals, with " " for a space; ``step`` is the one to write now (``len(letters)`` when done).
    """
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(canvas)
    if step >= len(letters):
        _draw_lines(draw, ["¡Muy bien!"], _font(44, bold=True), left=20, width=WIDTH - 40, top=50, centered=True)
        word = "".join(letters)
        _draw_glyphs_centered(draw, word, _fitted(word, WIDTH - 60, 220, 40), WIDTH / 2, 290)
        return encode_png(canvas)
    slot = min(56, (WIDTH - 40) // len(letters))
    row_left = (WIDTH - slot * len(letters)) // 2
    written_font = _font(int(slot * 0.75), bold=True)
    for index, letter in enumerate(letters):
        left = row_left + index * slot
        if index < step and letter != " ":
            draw.text((left + slot / 2, 62), letter, font=written_font, fill=0, anchor="ms")
        if index == step:
            draw.line((left + 5, 74, left + slot - 5, 74), fill=0, width=6)
        elif letter != " ":
            draw.line((left + 6, 74, left + slot - 6, 74), fill=_LIGHT_GREY, width=3)
    if letters[step] == " ":
        _draw_glyphs_centered(draw, "espacio", _font(72, bold=True), WIDTH / 2, 280, fill=_GREY)
    else:
        _draw_glyphs_centered(draw, letters[step], _font(330, bold=True), WIDTH / 2, 280)
        count = sum(1 for letter in letters if letter != " ")
        done = sum(1 for letter in letters[: step + 1] if letter != " ")
        label = f"{done} de {count}"
        font = _font(26)
        draw.text((WIDTH - 20 - font.getlength(label), HEIGHT - 44), label, font=font, fill=_GREY)
    return encode_png(canvas)


# Games share one look: a black header band with the game's icon and name in Anton, a strip of the game's motif
# under it, flat greys or bold patterns (never gradients, which band into four steps) and outlines of 3 px or more.
# A fill is a grey level or a pattern name from _pattern.
Fill = int | str
_MOTIF_HEIGHT = 14


@functools.lru_cache(maxsize=32)
def _display_font(size: int) -> ImageFont.FreeTypeFont:
    """Return Anton, the condensed poster face for game names, numbers and big titles."""
    return ImageFont.truetype(str(_ASSETS / "Anton.ttf"), size)


def _fitted_display(text: str, width: int, largest: int, smallest: int) -> ImageFont.FreeTypeFont:
    """Return the largest Anton, down to ``smallest``, that fits ``text`` on one line of ``width``."""
    for size in range(largest, smallest, -2):
        if _display_font(size).getlength(text) <= width:
            return _display_font(size)
    return _display_font(smallest)


def _pattern(kind: str, box: tuple[int, int, int, int]) -> Image.Image:
    """Return ``box`` (screen coordinates) filled with a pattern that lines up wherever it is drawn."""
    left, top, right, bottom = box
    y, x = np.mgrid[top:bottom, left:right]
    if kind == "stripes":  # bold diagonal stripes, black on white
        pixels = np.where((x + y) % 16 < 7, 0, 255)
    elif kind == "tape":  # crime-scene tape: black and light grey bands the other way
        pixels = np.where((x - y) % 28 < 14, 0, _LIGHT_GREY)
    elif kind == "checker":
        pixels = np.where((x // 10 + y // 10) % 2 == 0, 0, 255)
    elif kind == "dots":  # black dots on light grey
        pixels = np.where((x % 12 - 6) ** 2 + (y % 12 - 6) ** 2 <= 8, 0, _LIGHT_GREY)
    elif kind == "hatch":  # faint light-grey diagonals on white, for spent squares
        pixels = np.where((x + y) % 14 < 4, _LIGHT_GREY, 255)
    else:
        raise ValueError(f"unknown pattern {kind}")
    return Image.fromarray(pixels.astype(np.uint8), "L")


def _paint(canvas: Image.Image, box: tuple[int, int, int, int], fill: Fill, mask: Image.Image | None = None) -> None:
    """Fill ``box`` with a grey or a pattern, only where ``mask`` is set when one is given."""
    left, top, right, bottom = box
    if mask is not None and mask.size != (right - left, bottom - top):
        mask = mask.resize((right - left, bottom - top))
    if isinstance(fill, int):
        canvas.paste(fill, box, mask)
    else:
        canvas.paste(_pattern(fill, box), box, mask)


def _shape_mask(shape: str, size: int) -> Image.Image:
    """Return a smooth ``size`` square mask of a circle, rounded square, triangle, diamond or star."""
    scale = 4
    side = size * scale
    mask = Image.new("L", (side, side), 0)
    draw = ImageDraw.Draw(mask)
    if shape == "circle":
        draw.ellipse((0, 0, side - 1, side - 1), fill=255)
    elif shape == "square":
        inset = side * 0.06
        draw.rounded_rectangle((inset, inset, side - inset, side - inset), radius=side * 0.16, fill=255)
    elif shape == "triangle":
        draw.polygon([(side / 2, 0), (side, side * 0.92), (0, side * 0.92)], fill=255)
    elif shape == "diamond":
        draw.polygon([(side / 2, 0), (side, side / 2), (side / 2, side), (0, side / 2)], fill=255)
    elif shape == "star":
        draw.polygon(_star_points(side / 2, side / 2 + side * 0.04, side / 2, 0.48), fill=255)
    else:
        raise ValueError(f"unknown shape {shape}")
    return mask.resize((size, size), Image.Resampling.LANCZOS)


def _badge(
    canvas: Image.Image, x: float, y: float, size: int, shape: str, fill: Fill, *, halo: int = 0, border: int = 0
) -> None:
    """Draw ``shape`` centered on ``(x, y)``: a black outline around ``fill``, ringed in white by ``halo``."""
    border = border or max(3, size // 9)
    for outer, paint in ((size + 2 * halo, 255), (size, 0)) if halo else ((size, 0),):
        left, top = round(x - outer / 2), round(y - outer / 2)
        _paint(canvas, (left, top, left + outer, top + outer), paint, _shape_mask(shape, outer))
    inner = size - 2 * border - (border if shape == "triangle" else 0)
    shift = border * 0.6 if shape == "triangle" else 0  # a triangle's middle sits low
    left, top = round(x - inner / 2), round(y + shift - inner / 2)
    _paint(canvas, (left, top, left + inner, top + inner), fill, _shape_mask(shape, inner))


def _pill(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font: ImageFont.FreeTypeFont,
    *,
    fill: int = 0,
    text_fill: int = 255,
    align: str = "center",
    height: int = 0,
    outline: int | None = None,
) -> tuple[float, float, float, float]:
    """Draw ``text`` in a rounded pill whose middle is at height ``y``; ``x`` is its left, center or right."""
    height = height or round(font.size * 1.5)
    width = font.getlength(text) + height * 0.9
    left = x if align == "left" else x - width if align == "right" else x - width / 2
    box = (left, y - height / 2, left + width, y + height / 2)
    draw.rounded_rectangle(box, radius=height / 2, fill=fill, outline=outline, width=3 if outline is not None else 0)
    draw.text((left + width / 2, _baseline(font, y)), text, font=font, fill=text_fill, anchor="ms")
    return box


def _baseline(font: ImageFont.FreeTypeFont, middle: float) -> float:
    """Return the baseline that centers capital letters on ``middle`` (descenders hang below, as in print)."""
    _, top, _, bottom = font.getbbox("H")
    return middle + (bottom - top) / 2


def _spaced(
    draw: ImageDraw.ImageDraw, x: float, y: float, text: str, font: ImageFont.FreeTypeFont, tracking: float, fill: int
) -> float:
    """Draw ``text`` letter-spaced by ``tracking`` with its left at ``x`` and middle at ``y``; return its right."""
    for letter in text:
        draw.text((x, _baseline(font, y)), letter, font=font, fill=fill, anchor="ls")
        x += font.getlength(letter) + tracking
    return x - tracking


def _spaced_width(text: str, font: ImageFont.FreeTypeFont, tracking: float) -> float:
    return sum(font.getlength(letter) for letter in text) + tracking * (len(text) - 1)


def _motif(canvas: Image.Image, top: int, motif: str) -> None:
    """Draw a game's motif in a strip under its header: marquee bulbs, wool, a checkered flag or crime tape."""
    draw = ImageDraw.Draw(canvas)
    bottom = top + _MOTIF_HEIGHT
    if motif == "marquee":
        draw.rectangle((0, top, WIDTH, bottom), fill=0)
        for index, x in enumerate(range(10, WIDTH, 22)):
            draw.ellipse((x - 5, top + 2, x + 5, top + 12), fill=255 if index % 2 == 0 else _LIGHT_GREY)
    elif motif == "wool":
        for x in range(-6, WIDTH + 30, 28):
            draw.chord((x, top - 12, x + 28, top + 12), 0, 180, fill=0)
    elif motif == "checker":
        _paint(canvas, (0, top, WIDTH, bottom + 6), "checker")
    elif motif == "tape":
        _paint(canvas, (0, top, WIDTH, bottom), "tape")
        draw.line((0, bottom, WIDTH, bottom), fill=0, width=3)
    elif motif == "ruler":  # a measuring tape: a tick every 10 px, longer every 50
        draw.line((0, top, WIDTH, top), fill=0, width=3)
        for x in range(0, WIDTH + 1, 10):
            draw.line((x, top, x, top + (12 if x % 50 == 0 else 6)), fill=0, width=3 if x % 50 == 0 else 2)
    else:
        raise ValueError(f"unknown motif {motif}")


Icon = Callable[[ImageDraw.ImageDraw, float, float, float, int], None]


def _game_header(
    canvas: Image.Image, title: str, icon: Icon, motif: str, *, status: str = "", height: int = 60
) -> int:
    """Draw a game's header (black band, icon, name, an optional status pill, its motif); return the y below."""
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 0, WIDTH, height), fill=0)
    icon(draw, 14 + (height - 16) / 2, height / 2, height - 16, 255)
    status = status.upper()
    status_font = _display_font(round(height * 0.5))
    status_width = status_font.getlength(status) + height * 0.9 if status else 0
    left = height + 6
    room = WIDTH - left - 16 - status_width - (16 if status else 0)
    tracking = height * 0.05
    font = _display_font(round(height * 0.66))
    while _spaced_width(title, font, tracking) > room and font.size > 20:
        font = _display_font(font.size - 2)
    _spaced(draw, left, height / 2, title, font, tracking, 255)
    if status:
        _pill(draw, WIDTH - 14, height / 2, status, status_font, fill=255, text_fill=0, align="right", height=height - 16)  # fmt: skip
    _motif(canvas, height, motif)
    return height + _MOTIF_HEIGHT


def _star_points(x: float, y: float, radius: float, inner: float) -> list[tuple[float, float]]:
    points = []
    for index in range(10):
        angle = math.pi / 2 + index * math.pi / 5
        reach = radius if index % 2 == 0 else radius * inner
        points.append((x + reach * math.cos(angle), y - reach * math.sin(angle)))
    return points


def _draw_star(draw: ImageDraw.ImageDraw, x: float, y: float, radius: float, *, filled: bool) -> None:
    """Draw a five-pointed star centered on ``(x, y)``: solid black when won, else white in a dark grey outline."""
    points = _star_points(x, y + radius * 0.06, radius, 0.5)
    if filled:
        draw.polygon(points, fill=0)
    else:
        draw.polygon(points, fill=255, outline=_GREY, width=max(3, round(radius / 8)))


def _star_rows(draw: ImageDraw.ImageDraw, stars: int, total: int, box: tuple[int, int, int, int]) -> None:
    """Lay ``total`` stars (the first ``stars`` won) on a light-grey tray filling ``box``, in one or two rows.

    With no stars to give (la gallina loca), there is no tray.
    """
    if total <= 0:
        return
    left, top, right, bottom = box
    draw.rounded_rectangle(box, radius=min(28, (bottom - top) // 2), fill=_LIGHT_GREY)
    width, height = right - left - 24, bottom - top - 16
    rows = 1 if total <= 5 or width / total >= height * 0.85 else 2
    per_row = math.ceil(total / rows)
    size = min(height / rows, width / per_row) * 0.92
    for index in range(total):
        row, column = divmod(index, per_row)
        in_row = min(per_row, total - row * per_row)
        x = left + (right - left) / 2 + (column - (in_row - 1) / 2) * (width / per_row)
        y = top + 8 + height / rows * (row + 0.5)
        _draw_star(draw, x, y, size / 2, filled=index < stars)


def _kids_frame(draw: ImageDraw.ImageDraw, caption: str, middle: float) -> None:
    """Draw the kids' games frame: a thick rounded border with ``caption`` on a black tab over its top edge."""
    draw.rounded_rectangle((8, 34, WIDTH - 8, HEIGHT - 8), radius=34, outline=0, width=8)
    if caption:
        _pill(draw, middle, 36, caption, _font(34, bold=True), height=60)


def _big_words(
    draw: ImageDraw.ImageDraw, word: str, x: float, width: int, middle: float, height: float, *, largest: int = 190
) -> None:
    """Draw ``word`` centered on ``(x, middle)`` as large as it fits in ``width`` by ``height``, on up to 3 lines."""
    for size in range(largest, 26, -4):
        font = _font(size, bold=True)
        lines = _wrapped(word, font, width, 3)
        fits = all(font.getlength(line) <= width for line in lines) and not lines[-1].endswith("…")
        if fits and len(lines) * size * 1.1 <= height:
            break
    line_height = font.size * 1.1
    for index, line in enumerate(lines):
        _draw_glyphs_centered(draw, line, font, x, middle + (index - (len(lines) - 1) / 2) * line_height)


def render_game_prompt(word: str, stars: int, total: int, caption: str = "") -> bytes:
    """Render a game's prompt: ``word`` very large, ``caption`` on a tab above it, and a tray of stars.

    ``total`` stars, the first ``stars`` filled: the color hunt's "ROJO" and the finds so far.
    """
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(canvas)
    _kids_frame(draw, caption, WIDTH / 2)
    _big_words(draw, word, WIDTH / 2, WIDTH - 90, 206, 250)
    tray = min(WIDTH - 120, total * 96 + 40)
    _star_rows(draw, stars, total, (round((WIDTH - tray) / 2), HEIGHT - 124, round((WIDTH + tray) / 2), HEIGHT - 30))
    return encode_png(canvas)


def render_game_picture(picture: Image.Image, word: str, stars: int, total: int, caption: str = "") -> bytes:
    """Render a game's prompt with a drawing, for children who cannot read yet.

    The picture is on the left; ``caption``, ``word`` and a tray of ``total`` stars (the first ``stars`` filled)
    are on the right.
    """
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    fitted = ImageOps.contain(picture.convert("L"), (420, HEIGHT - 80))
    canvas.paste(fitted, (26 + (420 - fitted.width) // 2, 56 + (HEIGHT - 80 - fitted.height) // 2))
    draw = ImageDraw.Draw(canvas)
    left, width = 476, WIDTH - 504
    draw.line((left - 16, 80, left - 16, HEIGHT - 50), fill=_LIGHT_GREY, width=4)
    _kids_frame(draw, caption, left + width / 2)
    _big_words(draw, word, left + width / 2, width, 190, 230)
    _star_rows(draw, stars, total, (left - 4, HEIGHT - 150, left + width + 4, HEIGHT - 30))
    return encode_png(canvas)


def _draw_egg(draw: ImageDraw.ImageDraw, x: float, y: float, width: float, height: float) -> None:
    """Draw a grey egg centered on ``(x, y)``, narrower at the top, with a white shine."""
    points = []
    for step in range(48):
        angle = 2 * math.pi * step / 48
        up = math.sin(angle)  # 1 at the top
        points.append((x + width / 2 * math.cos(angle) * (1 - 0.16 * up), y - height / 2 * up))
    draw.polygon(points, fill=_LIGHT_GREY, outline=0, width=4)
    draw.ellipse((x - width * 0.24, y - height * 0.3, x - width * 0.06, y - height * 0.08), fill=255)


def render_egg_count(rows: list[tuple[str, int]], caption: str = "") -> bytes:
    """Render la gallina loca's players in turn order, each name with the eggs they have laid (up to 6 rows).

    With no eggs yet, it is the order the turns go in.
    """
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(canvas)
    _kids_frame(draw, caption, WIDTH / 2)
    rows = rows[:6]
    top, bottom = 90, HEIGHT - 34
    step = (bottom - top) / max(len(rows), 1)
    size = min(64, int(step * 0.8))
    font = _font(size, bold=True)
    for index, (name, eggs) in enumerate(rows):
        middle = top + step * (index + 0.5)
        name_font = _fitted(name, 300, size, 26)
        left, ink_top, _, ink_bottom = draw.textbbox((0, 0), name, font=name_font)
        draw.text((60 - left, middle - (ink_top + ink_bottom) / 2), name, font=name_font, fill=0)
        height = size * 0.95
        width = height * 0.76
        shown = min(eggs, 8)
        for egg in range(shown):
            _draw_egg(draw, 400 + egg * (width + 10) + width / 2, middle, width, height)
        if eggs > shown:
            _draw_glyphs_centered(draw, f"+{eggs - shown}", font, 400 + shown * (width + 10) + 40, middle)
    return encode_png(canvas)


def render_game_paused(title: str, language: str) -> bytes:
    """Render a paused game: a pause sign, PAUSA in large letters, the game's name and how to go on."""
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(canvas)
    big, hint = (
        ("PAUSA", "Di «seguimos» o tócame la cabeza")
        if language == "es"
        else ("PAUSED", "Say “keep playing” or pat my head")
    )
    _paint(canvas, (0, 0, WIDTH, 22), "stripes")
    _paint(canvas, (0, HEIGHT - 22, WIDTH, HEIGHT), "stripes")
    font = _display_font(150)
    word_width = font.getlength(big)
    disc = 170
    left = (WIDTH - disc - 40 - word_width) / 2
    draw.ellipse((left, 190 - disc / 2, left + disc, 190 + disc / 2), fill=0)
    bar_width, bar_height = disc * 0.16, disc * 0.48
    for offset in (-0.14, 0.14):
        x = left + disc / 2 + offset * disc
        draw.rounded_rectangle((x - bar_width / 2, 190 - bar_height / 2, x + bar_width / 2, 190 + bar_height / 2), radius=6, fill=255)  # fmt: skip
    _draw_glyphs_centered(draw, big, font, left + disc + 40 + word_width / 2, 190)
    playing = f"Jugando {title}" if language == "es" else f"Playing {title}"
    playing_font = _fitted(playing, WIDTH - 120, 36, 24)
    _pill(draw, WIDTH / 2, 340, playing, playing_font, fill=_LIGHT_GREY, text_fill=0, height=60)
    _draw_lines(draw, [hint], _font(30), left=20, width=WIDTH - 40, top=392, centered=True)
    return encode_png(canvas)


def _draw_glyphs_centered(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, x: float, y: float, fill: int = 0
) -> None:
    """Draw ``text`` with its inked area (accents included) centered on ``(x, y)``."""
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    draw.text((x - (left + right) / 2, y - (top + bottom) / 2), text, font=font, fill=fill)


def _draw_number(draw: ImageDraw.ImageDraw, number: int, left: int, top: int, size: int) -> None:
    """Draw a step number in white on a black disc."""
    draw.ellipse((left, top, left + size, top + size), fill=0)
    font = _font(size - 10, bold=True)
    label = str(number)
    draw.text((left + (size - font.getlength(label)) / 2, top + size * 0.12), label, font=font, fill=255)


def render_text(lines: list[str], title: str = "") -> bytes:
    """Render one big centered line, or a title over a short list."""
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(canvas)
    if not title and len(lines) == 1:
        font = _fitted(lines[0], WIDTH - 80, 160, 56)
        shown = _wrapped(lines[0], font, WIDTH - 80, 4)
        top = (HEIGHT - int(font.size * 1.2) * len(shown)) // 2
        _draw_lines(draw, shown, font, left=40, width=WIDTH - 80, top=top, centered=True)
        return encode_png(canvas)
    top = 30
    if title:
        font = _font(52, bold=True)
        top = _draw_lines(draw, _wrapped(title, font, WIDTH - 80, 1), font, left=40, width=WIDTH - 80, top=top)
        draw.line((40, top + 4, WIDTH - 40, top + 4), fill=_LIGHT_GREY, width=3)
        top += 24
    font = _font(40)
    bullet = "• " if len(lines) > 1 else ""
    for line in lines[:MAX_TEXT_LINES]:
        top = _draw_lines(draw, _wrapped(bullet + line, font, WIDTH - 80, 1), font, left=40, width=WIDTH - 80, top=top)
    return encode_png(canvas)


def _cache_key(subject: str) -> str:
    """Return a file name for a drawing subject, so "A Cat" and "a cat" share one drawing."""
    folded = unicodedata.normalize("NFKD", subject.casefold()).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")[:60]
    return slug or hashlib.sha1(subject.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class Screen:
    """One screen as the TRMNL fetches it: a unique file name and its PNG."""

    filename: str
    png: bytes


class EInkDisplay:
    """Screens for the TRMNL, drawings and web pictures; the device server runs in its own process."""

    def __init__(
        self,
        *,
        port: int,
        refresh_s: int,
        cache_dir: Path,
        image_model: str,
        client: genai.Client | None = None,
        openai_client: AsyncOpenAI | None = None,
        pictures: WebPictures | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Write the resting screen to the spool folder the device server reads; ``start()`` starts the server.

        ``client`` draws with a Gemini image model and ``openai_client`` with a gpt-image model, whichever
        matches ``image_model``; ``client`` also writes drawing lessons' captions.
        """
        self.port = port
        self.refresh_s = refresh_s
        self.spool = cache_dir / "screen"
        self._cache_dir = cache_dir
        self._image_model = image_model
        self._client = client
        self._openai_client = openai_client
        self._pictures = pictures
        self._clock = clock
        self._lock = threading.Lock()
        self.spool.mkdir(parents=True, exist_ok=True)
        # The TRMNL keeps images by file name, <name>-<id>-<unix time>, and deletes a saved image when a
        # newer one shares its <name>-<id>. Shown screens therefore share one id and differ by time, so
        # each replaces the last in the device's small flash instead of piling up for a day. The resting
        # card keeps its name while it is unchanged, so a restart does not redraw it.
        self.set_resting_card(None)

    def show(self, png: bytes, owner: str = "requested", *, expires_after_s: float | None = None) -> None:
        """Make ``png`` the screen the TRMNL fetches at its next check-in.

        ``owner`` says who put it up: "requested" (someone asked), "writing" (writing practice) or "game" (a game
        in progress), both of which the music card leaves alone, or "music" (the now-playing card).
        With ``expires_after_s`` (camera photos) the screen leaves after that long and its file is deleted.
        """
        if len(png) > MAX_PNG_BYTES:
            raise ValueError(f"Screen is {len(png)} bytes; the TRMNL draws at most {MAX_PNG_BYTES}.")
        with self._lock:
            last = read_json(self.spool / CURRENT).get("screen")
            last_stamp = int(last.rsplit("-", 1)[1]) if isinstance(last, str) and last[-1:].isdigit() else 0
            stamp = max(int(self._clock()), last_stamp + 1)  # unique even for two screens in a second
            filename = f"reachy-000001-{stamp}"
            (self.spool / f"{filename}.png").write_bytes(png)
            now = self._clock()
            expires_at = None if expires_after_s is None else now + expires_after_s
            self._update(
                screen=filename, shown_at=now, owner=owner, expires_at=expires_at, private=expires_after_s is not None
            )

    def set_resting_card(self, png: bytes | None) -> None:
        """Make ``png`` the resting card every screen idles back to (None: Reachy's own card)."""
        resting = render_home() if png is None else png
        with self._lock:
            previous = read_json(self.spool / CURRENT).get("home")
            if not isinstance(previous, str) or self._read(previous) != resting:
                home = f"reachy-000000-{int(self._clock())}"
                (self.spool / f"{home}.png").write_bytes(resting)
                self._update(home=home)
                if isinstance(previous, str) and previous != home:
                    (self.spool / f"{previous}.png").unlink(missing_ok=True)

    def show_home(self) -> None:
        """Go back to the resting card."""
        with self._lock:
            self._update(screen=None, owner=None)

    def owner(self) -> str:
        """Who the screen showing now belongs to: "home", "requested", "writing", "game" or "music"."""
        current = read_json(self.spool / CURRENT)
        if current_filename(self.spool, self._clock()) in (None, current.get("home")):
            return "home"
        owner = current.get("owner")
        return owner if isinstance(owner, str) else "requested"

    def saved(self) -> Callable[[], None]:
        """Return a restore for what shows now, for a game to call when it ends.

        Someone's screen and the music card come back. A game's own screen (left by a game that ended badly) or a
        plane card gives the resting card instead: brought back as "requested", it held for 30 minutes after a
        story (2026-12-01), and the plane watcher puts the plane in view back by itself.
        """
        owner, screen = self.owner(), self.current().png

        def restore() -> None:
            if owner in ("home", "game", "plane") or not screen:
                self.show_home()
            else:
                self.show(screen, owner="music" if owner == "music" else "requested")

        return restore

    def keep_alive(self) -> None:
        """Keep the music card from idling back to the resting card while music plays."""
        with self._lock:
            if self.owner() == "music":
                self._update(shown_at=self._clock())

    def current(self) -> Screen:
        """Return the screen to show now: the last one shown, or the resting card once it is old."""
        filename = current_filename(self.spool, self._clock()) or ""
        return Screen(filename, self._read(filename) or b"")

    def awake(self) -> bool:
        """Whether the TRMNL is checking in, so a new screen reaches it within seconds."""
        return is_awake(self.spool, self._clock(), self.refresh_s)

    def asleep_s(self) -> float:
        """How long the TRMNL has gone without checking in: 0 while awake, infinity when it never has."""
        now = self._clock()
        if is_awake(self.spool, now, self.refresh_s):
            return 0.0
        ended = read_json(self.spool / DEVICE).get("ended")
        return now - ended if isinstance(ended, (int, float)) else float("inf")

    def _read(self, filename: str) -> bytes | None:
        try:
            return (self.spool / f"{filename}.png").read_bytes()
        except OSError:
            return None

    def _update(self, **changes: object) -> None:
        """Change ``current.json`` and delete screens it no longer names.

        A screen being replaced stays fetchable for RECENT_S (``recent``), unless it is a camera photo.
        """
        before = read_json(self.spool / CURRENT)
        current = {**before, **changes}
        now = self._clock()
        still = recent_screens(before, now)
        recent = [
            entry for entry in before.get("recent") or [] if isinstance(entry, dict) and entry.get("screen") in still
        ]
        old = before.get("screen")
        if isinstance(old, str) and old != current.get("screen") and not before.get("private"):
            recent.append({"screen": old, "until": now + RECENT_S})
        current["recent"] = recent
        write_json(self.spool / CURRENT, current)
        keep = {f"{current.get('screen')}.png", f"{current.get('home')}.png"}
        keep |= {f"{name}.png" for name in recent_screens(current, now)}
        for old in self.spool.glob("reachy-*.png"):
            if old.name not in keep:
                old.unlink(missing_ok=True)

    async def drawing(self, subject: str, folder: str = DRAWINGS_DIR) -> Image.Image:
        """Return a drawing of ``subject``: from the cache in ``folder``, else a new one kept there."""
        kept = self.kept_drawing(subject, folder)
        if kept is not None:
            return kept
        if folder == PLANES_DIR:
            picture = await self._generate(
                PLANE_PROMPT.format(plane=subject),
                None,
                "display_plane",
                "the plane",
                size=PLANE_IMAGE_SIZE,
                timeout_s=PLANE_TIMEOUT_S,
            )
        else:
            picture = await self._generate(
                DRAWING_PROMPT.format(subject=subject), None, "display_drawing", "the drawing"
            )
        info = PngInfo()
        info.add_text("subject", subject[:300])  # the file name is cut short; the admin app's gallery shows this
        path = self._cache_dir / folder / f"{_cache_key(subject)}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        picture.save(path, pnginfo=info)
        return picture

    def kept_drawing(self, subject: str, folder: str) -> Image.Image | None:
        """Return the kept drawing of ``subject`` in ``folder``, or None when it has not been made (never waits)."""
        path = self._cache_dir / folder / f"{_cache_key(subject)}.png"
        if not path.is_file():
            return None
        with Image.open(path) as cached:
            return cached.convert("L")

    def game_picture(self, subject: str) -> Image.Image | None:
        """Return the kept game drawing of ``subject``, or None when it has not been made (never waits for one)."""
        return self.kept_drawing(subject, GAME_PICTURES_DIR)

    async def draw_game_pictures(self, subjects: list[str]) -> None:
        """Make the game drawings of ``subjects`` not made yet, one at a time; a failure leaves that one out."""
        for subject in subjects:
            if self.game_picture(subject) is not None:
                continue
            try:
                await self.drawing(subject, GAME_PICTURES_DIR)
                logger.info("Game picture drawn: %s", subject)
            except Exception as error:
                logger.warning("Game picture not drawn (%s): %s", subject, type(error).__name__)

    async def lesson(self, subject: str, title: str) -> list[tuple[str, Image.Image]]:
        """Return a drawing lesson's four panels with their captions: from the cache, else drawn and captioned."""
        folder = self._cache_dir / LESSONS_DIR
        sheet_path = folder / f"{_cache_key(subject)}.png"
        captions_path = sheet_path.with_suffix(".json")
        new_sheet = not sheet_path.is_file()
        if new_sheet:
            sheet = await self._generate(LESSON_PROMPT.format(subject=subject), None, "display_lesson", "the lesson")
        else:
            with Image.open(sheet_path) as cached:
                sheet = cached.convert("L")
        half_width, half_height = sheet.width // 2, sheet.height // 2
        border = sheet.width // 64  # inside the grid lines between the panels
        quarters = [
            sheet.crop((x + border, y + border, x + half_width - border, y + half_height - border))
            for y in (0, half_height)
            for x in (0, half_width)
        ]
        # Every panel is cut to the same box around the drawing, so it fills the panel and stays in place.
        ink_y, ink_x = np.nonzero(np.logical_or.reduce([np.asarray(quarter) < 200 for quarter in quarters]))
        if len(ink_x):
            box = (
                max(int(ink_x.min()) - border, 0),
                max(int(ink_y.min()) - border, 0),
                min(int(ink_x.max()) + border + 1, quarters[0].width),
                min(int(ink_y.max()) + border + 1, quarters[0].height),
            )
            quarters = [quarter.crop(box) for quarter in quarters]
        keep = True
        if new_sheet:
            # Grey away from black lines in step 1 means later steps leaked into it: 0 on 17 test sheets, 1.5x the
            # black on the one broken sheet. It is still shown, but not kept, so asking again draws a new one.
            first = np.asarray(quarters[0])
            near_black = np.asarray(quarters[0].filter(ImageFilter.MinFilter(5))) < 100
            stray_grey = int(((first >= 110) & (first <= 215) & ~near_black).sum())
            keep = stray_grey <= 0.2 * int((first < 100).sum())
            if keep:
                folder.mkdir(parents=True, exist_ok=True)
                sheet.save(sheet_path)
            else:
                logger.info("Lesson sheet has later lines in its first step; shown but not kept")
        captions_by_title = read_json(captions_path)
        captions = captions_by_title.get(title)
        if not isinstance(captions, list):
            captions = await self._lesson_captions(sheet, subject, title)
            if captions and keep:
                write_json(captions_path, {**captions_by_title, title: captions})
        return list(zip(captions or [""] * len(quarters), quarters))

    async def _lesson_captions(self, sheet: Image.Image, subject: str, title: str) -> list[str]:
        """Return a caption per panel read from the sheet, or [] when the caption model cannot give them."""
        if self._client is None:
            logger.warning("Lesson shown without captions: they need GEMINI_API_KEY")
            return []
        buffer = io.BytesIO()
        sheet.save(buffer, format="PNG")
        contents: list[types.PartUnionDict] = [
            LESSON_CAPTION_PROMPT.format(subject=subject, title=title),
            types.Part.from_bytes(data=buffer.getvalue(), mime_type="image/png"),
        ]
        request = functools.partial(
            self._client.aio.models.generate_content,
            model=LESSON_CAPTION_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
            ),
        )
        # Most answers take 2-4 s but 2 of 12 live calls took over 8 s (2026-10-30), so a second request starts
        # after CAPTION_HEDGE_S and the first answer wins.
        attempts = {asyncio.ensure_future(request())}
        try:
            done, _ = await asyncio.wait(attempts, timeout=CAPTION_HEDGE_S)
            if not done:
                attempts.add(asyncio.ensure_future(request()))
                done, _ = await asyncio.wait(
                    attempts, timeout=CAPTION_TIMEOUT_S - CAPTION_HEDGE_S, return_when=asyncio.FIRST_COMPLETED
                )
        finally:
            for attempt in attempts:
                attempt.cancel()
        if not done:
            logger.warning("Lesson shown without captions: the caption model took too long")
            return []
        try:
            response = done.pop().result()
            answer = json.loads(response.text or "")
        except (genai_errors.APIError, ValueError) as error:
            logger.warning("Lesson shown without captions: %s", type(error).__name__)
            return []
        usage = response.usage_metadata
        if usage is not None:
            tokens = {
                "input_text": int(usage.prompt_token_count or 0),
                "output_text": int(usage.candidates_token_count or 0),
                "thinking": int(usage.thoughts_token_count or 0),
            }
            get_ledger().record("display_lesson_captions", LESSON_CAPTION_MODEL, tokens)
        captions = answer.get("captions") if isinstance(answer, dict) else None
        if (
            not isinstance(captions, list)
            or len(captions) != MAX_STEPS
            or not all(isinstance(c, str) for c in captions)
        ):
            logger.warning("Lesson shown without captions: the caption model gave none to use")
            return []
        return [caption.strip().rstrip(".") for caption in captions]

    async def edit_photo(self, jpeg: bytes, edit: str) -> Image.Image:
        """Redraw a camera photo with ``edit`` in the drawing style; nothing is cached."""
        return await self._generate(PHOTO_EDIT_PROMPT.format(edit=edit), jpeg, "display_photo_edit", "the edit")

    async def _generate(
        self,
        prompt: str,
        photo: bytes | None,
        feature: str,
        what: str,
        *,
        size: Any = OPENAI_IMAGE_SIZE,  # Any for the reason OPENAI_IMAGE_SIZE is
        timeout_s: float | None = None,  # DRAWING_TIMEOUT_S
    ) -> Image.Image:
        """Ask the image model for one picture, record its cost, and return it cleaned for four grays."""
        timeout_s = DRAWING_TIMEOUT_S if timeout_s is None else timeout_s
        try:
            if self._image_model.startswith(OPENAI_IMAGE_PREFIX):
                data, tokens = await asyncio.wait_for(self._openai_image(prompt, photo, size), timeout_s)
            else:
                data, tokens = await asyncio.wait_for(self._gemini_image(prompt, photo), timeout_s)
        except asyncio.TimeoutError as error:
            raise DrawingError(f"{what} took too long") from error
        if tokens:
            get_ledger().record(feature, self._image_model, tokens)
        if data is None:
            raise DrawingError("no picture came back (it may have been blocked)")
        with Image.open(io.BytesIO(data)) as made:
            # gpt-image sometimes answers with a transparent background even when asked for white; dropping the
            # alpha left black with a glow around a plane (2026-12-01), so it is laid on white instead.
            rgba = made.convert("RGBA")
            picture = Image.alpha_composite(Image.new("RGBA", rgba.size, (255, 255, 255, 255)), rgba).convert("L")
        picture.thumbnail((WIDTH, HEIGHT))
        return picture.filter(ImageFilter.MedianFilter(3))  # JPEG noise would speckle flat fills

    async def _gemini_image(self, prompt: str, photo: bytes | None) -> tuple[bytes | None, dict[str, int]]:
        """Return a Gemini image model's picture (None when it sent none) and its token counts."""
        if self._client is None:
            raise DrawingError("drawings need GEMINI_API_KEY")
        contents: Any = (
            prompt if photo is None else [prompt, types.Part.from_bytes(data=photo, mime_type="image/jpeg")]
        )
        try:
            response = await self._client.aio.models.generate_content(
                model=self._image_model,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE"], image_config=types.ImageConfig(aspect_ratio="4:3")
                ),
            )
        except genai_errors.APIError as error:
            logger.warning("Image model refused the request: HTTP %s", error.code)
            if error.code in (402, 429):
                raise DrawingError("Google's drawing service is out of credits or busy right now") from error
            raise DrawingError("Google's drawing service did not answer") from error
        usage = response.usage_metadata
        tokens = (
            {
                "input_text": int(usage.prompt_token_count or 0),
                "output_image": int(usage.candidates_token_count or 0),
            }
            if usage is not None
            else {}
        )
        parts = response.candidates[0].content.parts if response.candidates and response.candidates[0].content else []
        data = next(
            (part.inline_data.data for part in parts or [] if part.inline_data and part.inline_data.data), None
        )
        return data, tokens

    async def _openai_image(
        self, prompt: str, photo: bytes | None, size: Any = OPENAI_IMAGE_SIZE
    ) -> tuple[bytes | None, dict[str, int]]:
        """Return a gpt-image model's picture (None when it sent none) and its token counts."""
        if self._openai_client is None:
            raise DrawingError("drawings need OPENAI_API_KEY")
        try:
            if photo is None:
                response = await self._openai_client.images.generate(
                    model=self._image_model, prompt=prompt, size=size, quality=OPENAI_IMAGE_QUALITY
                )
            else:
                response = await self._openai_client.images.edit(
                    model=self._image_model,
                    image=("photo.jpg", photo, "image/jpeg"),
                    prompt=prompt,
                    size=size,
                    quality=OPENAI_IMAGE_QUALITY,
                )
        except openai.APIStatusError as error:
            logger.warning("Image model refused the request: HTTP %s", error.status_code)
            if error.status_code in (402, 429):
                raise DrawingError("OpenAI's drawing service is out of credits or busy right now") from error
            if error.status_code == 400:  # moderation_blocked comes back as a 400
                raise DrawingError("the drawing service refused it (it may have been blocked)") from error
            raise DrawingError("OpenAI's drawing service did not answer") from error
        except openai.APIConnectionError as error:
            raise DrawingError("OpenAI's drawing service did not answer") from error
        usage = response.usage
        tokens = {}
        if usage is not None:
            details = usage.input_tokens_details
            tokens = {
                "input_text": details.text_tokens if details else usage.input_tokens,
                "input_image": details.image_tokens if details else 0,
                "output_image": usage.output_tokens,
            }
        encoded = response.data[0].b64_json if response.data else None
        return (base64.b64decode(encoded) if encoded else None), tokens

    async def picture(self, subject: str) -> WebPicture:
        """Return a checked web picture of ``subject``: from the cache, else a new search counted against today's."""
        path = self._cache_dir / "pictures" / f"{_cache_key(subject)}.png"
        if path.is_file():
            with Image.open(path) as cached:
                return WebPicture(cached.convert("L"), str(cached.info.get("source", "")))
        if self._pictures is None:
            raise PictureError("picture search is not set up (it needs BRAVE_API_KEY and TYPESAFE_API_KEY)")
        try:
            found = await asyncio.wait_for(self._pictures.find(subject), PICTURE_TIMEOUT_S)
        except asyncio.TimeoutError as error:
            raise PictureError("the picture search took too long") from error
        picture = found.image.convert("L")
        picture.thumbnail((WIDTH, HEIGHT))
        path.parent.mkdir(parents=True, exist_ok=True)
        info = PngInfo()
        info.add_text("source", found.source)
        picture.save(path, pnginfo=info)
        return WebPicture(picture, found.source)

    def start(self) -> None:
        """Start the device server unless one with this code and settings is already running.

        The server keeps running after Reachy stops: the TRMNL sleeps 5 minutes after a check-in fails,
        so it must find the server there across restarts.
        """
        expected = fingerprint(self.port, self.refresh_s)
        pid = running_pid(self.spool)
        if pid is not None and read_json(self.spool / SERVER).get("fingerprint") == expected:
            logger.info("E-ink display server already running on port %d (pid %d)", self.port, pid)
            return
        log_path = self.spool / "server.log"
        with log_path.open("a") as log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "reachy_mini_conversation_app.eink_server",
                    "--spool",
                    str(self.spool),
                    "--port",
                    str(self.port),
                    "--refresh",
                    str(self.refresh_s),
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,  # not stopped with the app, nor by its Ctrl-C
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
            )
        deadline = time.monotonic() + SERVER_START_TIMEOUT_S
        while time.monotonic() < deadline and process.poll() is None:
            if read_json(self.spool / SERVER).get("pid") == process.pid:
                logger.info(
                    "E-ink display server started on port %d (pid %d); log: %s", self.port, process.pid, log_path
                )
                return
            time.sleep(0.05)
        logger.error("E-ink display server did not start on port %d; see %s", self.port, log_path)

    def stop(self) -> None:
        """Leave the device server running, so the TRMNL keeps checking in while Reachy restarts."""
