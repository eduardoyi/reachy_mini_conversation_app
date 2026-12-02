---
name: new-story
description: Make a new story for Richie's story mode, from the idea to a live story: pick and check the tale, ask the household what is unclear, write story.yaml in Spanish and Italian, add cast, sounds and offer lines, record with ElevenLabs, draw sheets and scenes, check every clip, make the admin card, test, commit and deploy. Use when Eduardo or Adriana asks for a new story, by voice through Reachy or in a thread.
---

# Making a new story for Richie

This is how the stories from 2026-11-29 were made (Jack y los frijoles mágicos to Blancanieves). Each one took about
2,000 ElevenLabs credits for both languages and well under a dollar of pictures. Read
`docs/plans/story-mode.md` for the format, the build and the rules on pictures, and read two existing stories
(`stories/gallinita_roja/story.yaml`, `stories/jack_frijoles/story.yaml`) before you write. Paths below are under
`src/reachy_mini_conversation_app/` unless they start with `scripts/` or `docs/`.

## 0. Where you are

- **Through Reachy, by voice** (the request starts with "asked Reachy, by voice, for a new story"): you are in a
  worktree on the Mac mini. Nobody is at a keyboard. Each question goes in your last line as
  `REACHY {"status": "question", "speak": "..."}`, and Reachy reads it out and passes the spoken answer back.
  The mini has ffmpeg, so build here. The keys are in the live copy's `.env`: `ln -s ~/Coding/johnny/.env .env`
  in the worktree (it is gitignored; never edit the live copy). The build writes the audio and pictures straight
  into `~/.local/share/reachy/game-data/stories/`, which Reachy reads. That is fine: a story is only offered once
  its `story.yaml` is live, and clips are named by their text, so nothing that plays today changes.
- **In a thread on the laptop:** the same steps; ask in the thread. The build writes to the laptop's game-data, and
  `<out>` must then be copied to the mini (`rsync -a ~/.local/share/reachy/game-data/stories/ <mini>:...`).

## 1. Check what Richie already has

Before you ask or suggest anything, read the whole collection:

```sh
uv run python scripts/story_build.py --list   # every story, its titles and the tale it retells
```

Also read "Next stories" in `docs/plans/story-mode.md` (what shipped, ideas for later and notes such as "La gran
carrera is our own Tortoise and the Hare"), and look for open story threads or branches (`git branch -r | grep
story`), so two requests don't make the same tale twice.

Match by **tale**, not by title. The same story goes by different names in Spanish, Italian and English (Los tres
chivitos is The Three Billy Goats Gruff), and our own stories retell classics (La gran carrera is the Tortoise
and the Hare; ¿Dónde está Bigotes? is built on an idea from Gato encerrado). A close variant counts too: La
cucarachita Martina and La ratita presumida are the same tale.

- **Asked for one Richie has:** don't make it again. Say so in a question ("Ya tengo Los tres chivitos: ¿te la
  cuento, o hago otra de animales?"). Make a new version only if they then say clearly that they want one, and
  name it so both are told apart.
- **Offering tales to choose from:** offer only ones he doesn't have.
- **Similar but not the same** (a second trickster tale, another troll): fine, but make it different in its
  moments, sounds and choices, not a copy of the one he has.

## 2. Ask only what you need, one question at a time

Spoken questions must be short: one question per turn, with at most three choices named, in the language they spoke.
Two or three rounds at most. Don't ask what has a default.

Ask when it is unclear:
- **Which story.** If they asked for "a new story" or "something about dinosaurs", offer two or three tales by name,
  with half a sentence each ("Los tres chivitos, three goats and a troll on a bridge, or ...").
- **Anything they want kept or changed**, only if the tale has a dark part (an animal eaten, a death, a scary
  witch): say how you'd soften it and ask if that's fine.

Defaults, never asked:
- Spanish (Venezuelan at home: "chévere", "flojo") and standard Italian, both recorded. Enzo refuses Italian, but
  the stories keep it.
- 5 to 7 minutes, 12 or 13 moments where the kids join in, for a 2- and a 4-year-old.
- The soft children's anime style for pictures.
- Voices already on the ElevenLabs account (the account is near its 30-voice cap).

Before writing, check that it is public domain: folk tales, Grimm, Andersen, Perrault, Aesop, Collodi are; a modern book, film
or song version is not. Retell in our own words, with nothing from Disney or DreamWorks (names, songs, looks).
Check the credits (`curl -s -H "xi-api-key: $ELEVENLABS_API_KEY" https://api.elevenlabs.io/v1/user/subscription`,
`character_limit - character_count`) and say so in a question only if fewer than about 5,000 are left.

## 3. Write it

- `stories/<key>/story.yaml`: a short key (card file names have a length limit; see Jack, `jack_frijoles`). Header
  comment: the source and what you changed. `title`, `names`, `keywords`, `pitch`, `rules`, `cover`, then the
  steps. Both languages on every line, audio tags in square brackets on every line (`[warm]`, `[excited]`), never
  in what is shown.
- What makes it fun for these kids: they choose, are surprised and are powerful (a roll-and-move game flopped
  because it had none of that). A repeated chorus they shout, pats for knocking, digging or chopping, a noise to blow or roar, two
  small choices that rejoin. The story never waits on them.
- Soften: nobody is eaten or dies; villains are silly and end up kind or run away.
- `stories/cast.yaml`: every new role, with `description` (voice), `voice` (reuse an existing voice id that fits)
  and `look` (shape and outfit, never colour: the screen is four greys).
- `stories/sounds.yaml`: only sounds no story has yet; reuse knocks, cheers, animals and music beds.
- `stories/common.yaml`: `offer_<key>` and `or_<key>` lines, as for the other stories.
- `tests/tools/test_play_game.py`: add the key to the list of games.
- `static/admin/admin.js`: a `GAME_CARDS` entry on the `stories` shelf (English name, "About N minutes", what the
  kids do).

Then `nice .venv/bin/python -m pytest tests/games/test_story.py tests/games/test_story_timing.py tests/tools/test_play_game.py`
(the timing test checks the pictures' pacing) and read every Spanish line yourself once.

## 4. Record, draw, check

```sh
uv run python scripts/story_build.py <key> --cost       # about 2,000 credits for a story with new sounds
uv run python scripts/story_build.py <key>              # records what is missing
uv run python scripts/story_build.py --sheets <role> …  # new roles' sheets; look at each (no extra limbs, light background)
uv run python scripts/story_build.py <key> --pictures   # the scenes; look at contact.png
uv run python scripts/story_build.py <key> --check      # Whisper; read the worst matches
uv run python scripts/story_build.py <key> --card       # the admin card; look at it
```

- **Sheets and scenes:** look at every one. Typical faults: a dark background, a scene in the wrong place (inside
  vs outside), a reveal spoiled (the duckling's reflection must be a swan). Fix the prompt and `--redo ID`.
- **OpenAI's image filter** sometimes blocks a scene (Blancanieves with all seven miners). Retry once, then reword:
  fewer characters, nothing coming out of a mouth.
- **The check:** sounds the kids make ("bzzz", "muuu"), sneezes and long vowels always score low. A real fault is
  a wrong word or a tag read aloud: fix the line and run the build again (only that clip is re-recorded).

## 5. Docs, tests, commit

- `docs/plans/story-mode.md`: the story in "Next stories" and a line in "Progress" (what it is, what you softened,
  credits used, any picture you had to fix). The story lists in `docs/features/games.md` and `docs/plans/INDEX.md`.
- The full suite once (`nice .venv/bin/python -m pytest -q`, about 9 minutes on the mini), ruff on what you
  touched. `scripts/story_build.py` has 11 known mypy errors.
- Commit `feat(stories): <title>` with the sheets, cast turnarounds, card and yaml (pictures are in Git LFS), and
  push your branch.

## 6. Tell them, then deploy when asked

Your ready line, spoken by Reachy: the story's name, how long it is, two things the kids do in it, and the credits
used, in two short sentences. Nothing goes live until they ask Reachy to deploy it; the deploy then rebases, pushes
to main and runs `scripts/deploy_mini.sh`, which restarts Reachy. After the restart his log lists the stories he
loaded: check yours is there and was not skipped.
