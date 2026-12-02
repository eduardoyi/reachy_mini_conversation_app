"""Hand spoken requests to change Reachy himself to Claude, in T3 Code on this computer, and follow them.

Each request becomes a T3 thread in CLAUDE_CODE_PROJECT (a work copy of this repository, never the live one),
on its own git worktree and branch from origin/main. Claude commits and pushes that branch; nothing goes live
until someone asks Reachy to deploy it, when the same thread merges it to main and runs scripts/deploy_mini.sh.
The thread then shows on the household's phones and laptop in T3, where the diff can be read.

Threads are followed by asking ``t3 thread show`` every POLL_S. Claude ends each run with a line
``REACHY {"status": ..., "speak": ...}``; Reachy says ``speak`` once he is free. Jobs are kept in a small
JSON file, so a restart (a deploy restarts him) picks them up again.

Logs keep thread ids and states; never the request or Claude's words.
"""

import re
import json
import time
import asyncio
import logging
import threading
import subprocess
from typing import Any, Final, Callable, Awaitable
from pathlib import Path
from datetime import datetime
from dataclasses import asdict, dataclass

from reachy_mini_conversation_app.quick_commands import (
    CALLER_CHECK_S,
    CALLER_CHECK_INTERVAL_S,
    QuickReply,
    normalize,
    guess_language,
)


logger = logging.getLogger(__name__)

POLL_S: Final[float] = 20.0
COMMAND_TIMEOUT_S: Final[float] = 30.0
# Finished jobs are forgotten after this long.
KEEP_S: Final[float] = 7 * 24 * 3600.0
PROVIDER: Final[str] = "claudeAgent"
_FINAL_LINE = re.compile(r"^\s*REACHY\s+(\{.*\})\s*$", re.MULTILINE)
_RUN_ORDINAL = re.compile(r":ordinal:(\d+)$")
# States a job can be in. Claude is busy in WORKING; in NEEDS_PHONE he waits in T3 for an answer there; QUESTION
# and READY wait for someone to answer or deploy by voice; DONE, DEPLOYED and FAILED are over.
WORKING, NEEDS_PHONE, QUESTION, READY, DONE, DEPLOYED, FAILED = (
    "working",
    "needs_phone",
    "question",
    "ready",
    "done",
    "deployed",
    "failed",
)
# Thread titles in T3, by kind of request.
TITLE: Final[str] = "Reachy: "
STORY_TITLE: Final[str] = "Reachy story: "
FINISHED: Final[frozenset[str]] = frozenset({DONE, DEPLOYED, FAILED})

# Said when Claude gave no line of his own.
_NEEDS_PHONE = {
    "en": "Claude needs you for my change: have a look in T3 on your phone.",
    "es": "Claude te necesita para mi cambio: míralo en T3 en el móvil.",
    "it": "Claude ha bisogno di te per la mia modifica: guarda T3 sul telefono.",
    "pt": "O Claude precisa de ti para a minha alteração: vê no T3 no telemóvel.",
}
_DONE_SILENTLY = {
    "en": "Claude finished working on my change; the details are in T3 on your phone.",
    "es": "Claude ha terminado con mi cambio; los detalles están en T3 en el móvil.",
    "it": "Claude ha finito la mia modifica; i dettagli sono in T3 sul telefono.",
    "pt": "O Claude acabou a minha alteração; os detalhes estão no T3 no telemóvel.",
}
_PASSED_ON = {
    "en": "I'll pass that on to Claude.",
    "es": "Se lo paso a Claude.",
    "it": "Lo passo a Claude.",
    "pt": "Passo isso ao Claude.",
}
_NOT_PASSED_ON = {
    "en": "I couldn't pass that on to Claude.",
    "es": "No he podido pasárselo a Claude.",
    "it": "Non sono riuscito a passarlo a Claude.",
    "pt": "Não consegui passar isso ao Claude.",
}
_PARENTS_ONLY = {
    "en": "Only Mom or Dad can answer Claude. If that's you, look at me and say it again.",
    "es": "Solo mamá o papá pueden contestar a Claude. Si eres tú, mírame y dímelo otra vez.",
    "it": "Solo mamma o papà possono rispondere a Claude. Se sei tu, guardami e ridimmelo.",
    "pt": "Só a mãe ou o pai podem responder ao Claude. Se és tu, olha para mim e diz outra vez.",
}
_FAILED = {
    "en": "Claude couldn't finish my change; the details are in T3 on your phone.",
    "es": "Claude no ha podido terminar mi cambio; los detalles están en T3 en el móvil.",
    "it": "Claude non è riuscito a finire la mia modifica; i dettagli sono in T3 sul telefono.",
    "pt": "O Claude não conseguiu acabar a minha alteração; os detalhes estão no T3 no telemóvel.",
}

_RULES = """You are in a fresh git worktree of Reachy's app (Reachy Mini conversation app), on branch {branch}, \
made from origin/main, on the Mac mini that runs Reachy. Read AGENTS.md first and follow it.
- Set up: `~/.local/bin/uv sync --frozen --group dev --group sim --group wake-runtime --group wake-benchmark`.
- Test with `nice .venv/bin/python -m pytest <the tests you touched>`; run the full suite once at the end (about \
9 minutes). One test process at a time: this computer also runs Reachy, and his audio starves under load.
- Never edit ~/Coding/johnny (the live copy), never start the app, never restart Reachy, never push to main. \
Commit on {branch} and push it: `git push -u origin {branch}`.
- Nobody is at a keyboard: don't use your question tool. If you need an answer, stop and ask it in your last line.
- Your very last line must be exactly `REACHY {{"status": "...", "speak": "..."}}` (one line of JSON), with \
status "ready" (committed and pushed), "question" (speak is your question) or "failed" (speak says why). \
speak is what Reachy says aloud: one or two short sentences in the language of the request, no code, file names \
or links. For "ready", say in plain words what will change."""

_STORY = """This is a request for a new story for Richie's story mode, not a code change. Follow the new-story skill \
(.claude/skills/new-story/SKILL.md) from start to end. First check the stories Richie already has \
(`scripts/story_build.py --list`, by tale, not by title), so you never make one he has. Then ask what you need, one \
short spoken question per turn, as it says; when you have it, write, record, draw and check the story, and push your branch.
Recording and drawing write into ~/.local/share/reachy/game-data/stories/, which is allowed; nothing else outside \
this worktree."""

_DEPLOY = """{name} asked Reachy, by voice, to deploy this change, and confirmed it. Deploy it now:
1. `git fetch origin && git rebase origin/main`; if the rebase brought in other changes, rerun the tests you \
touched. Then `git push origin HEAD:main` (if it is refused, fetch, rebase and push again).
2. Run `scripts/deploy_mini.sh` from this worktree. It pulls main into ~/Coding/johnny, syncs packages if the \
lockfile changed, restarts Reachy and checks that he comes back; if he doesn't, it rolls the live copy back to \
what ran before and restarts that.
3. If it failed, `git revert` your commits on main and push, so the next deploy does not bring them back.
Your very last line must be exactly `REACHY {{"status": "...", "speak": "..."}}` with status "deployed" or \
"failed" and a short spoken line in the language of the original request."""


@dataclass
class Job:
    """One request to Claude, from the first words to its deploy."""

    thread_id: str
    title: str
    branch: str
    person: str
    language: str
    state: str
    created_at: float
    speak: str = ""
    link: str = ""
    announced: bool = True
    # The thread's run Reachy last started (start, answer, deploy) and the last finished run read back: a run
    # older than ``run`` is still the previous one, so its reply is not this request's.
    run: int = 1
    read_run: int = 0
    deploying: bool = False


class ClaudeCode:
    """Start Claude threads in T3 for spoken requests and follow them; thread-safe."""

    # Told each job whose news Reachy should say (``job.speak``, in ``job.language``), once.
    on_announce: Callable[[Job], None] | None = None

    def __init__(
        self,
        project: str,
        model: str,
        jobs_file: Path,
        *,
        t3: str = "t3",
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Run threads in ``project`` with ``model``; keep jobs in ``jobs_file``."""
        self._project = str(Path(project).expanduser())
        self._model = model
        self._jobs_file = jobs_file
        self._t3 = str(Path(t3).expanduser())
        self._run = run
        self._clock = clock
        self._lock = threading.Lock()
        self._jobs: list[Job] = self._load()
        self._stop = threading.Event()

    # Requests from the tool

    def request(self, text: str, context: str, person: str, language: str = "", *, story: bool = False) -> Job | None:
        """Start a thread for ``text`` (in ``language``, else guessed); return its job, or None if T3 failed.

        A ``story`` request asks for a new story for story mode, made by the new-story skill.
        """
        stamp = datetime.fromtimestamp(self._clock()).strftime("%Y%m%d-%H%M")
        slug = "-".join(normalize(text).split()[:5])[:40].strip("-") or "change"
        branch = f"reachy/{'story-' if story else ''}{stamp}-{slug}"
        title = (STORY_TITLE if story else TITLE) + " ".join(text.split())[:60]
        name = person.title()
        asked = "for a new story" if story else "for a change to Reachy himself"
        message = (
            f"{name} asked Reachy, by voice, {asked}. Their words, verbatim:\n"
            f'"""{text}"""\n'
            + (f"What was going on, as Reachy tells it: {context}\n" if context else "")
            + "\n"
            + (_STORY + "\n\n" if story else "")
            + _RULES.format(branch=branch)
        )
        output = self._t3_json(
            "thread",
            "start",
            self._project,
            "-",
            "--title",
            title,
            "--provider",
            PROVIDER,
            "--model",
            self._model,
            "--worktree",
            "origin/main",
            "--branch",
            branch,
            stdin=message,
        )
        thread_id = str(output.get("threadId") or "") if output else ""
        if not thread_id:
            return None
        job = Job(thread_id, title, branch, person, language or guess_language(text), WORKING, self._clock())
        job.run = _ordinal(output.get("runId") if output else None) or 1
        with self._lock:
            self._jobs.append(job)
            self._save()
        logger.info("Claude Code request started thread=%s", thread_id)
        return job

    def answer(self, text: str, person: str, which: str = "", thread_id: str = "") -> Job | None:
        """Pass ``text`` to the job waiting on a question (``thread_id``'s, else by ``which``); None when none is."""
        if thread_id:
            job = next((job for job in self.jobs() if job.thread_id == thread_id and job.state == QUESTION), None)
        else:
            job = self.find(QUESTION, which)
        if job is None:
            return None
        if not self._send(job, f'{person.title()} answered by voice, through Reachy:\n"""{text}"""'):
            return None
        return job

    def deploy(self, person: str, thread_id: str) -> Job | None:
        """Ask the ready job's thread to deploy it; None when it is not ready or T3 did not take it."""
        job = next((job for job in self.jobs() if job.thread_id == thread_id and job.state == READY), None)
        if job is None:
            return None
        with self._lock:
            job.deploying = True
        if not self._send(job, _DEPLOY.format(name=person.title())):
            with self._lock:
                job.deploying = False
            return None
        return job

    def jobs(self) -> list[Job]:
        """Return the jobs not yet forgotten, oldest first."""
        with self._lock:
            return list(self._jobs)

    def find(self, state: str, which: str = "") -> Job | None:
        """Return the job in ``state`` whose title best matches ``which``, else the latest one in it."""
        candidates = [job for job in self.jobs() if job.state == state]
        if not candidates:
            return None
        words = _naming_words(which)
        if words:
            scored = [(len(words & _naming_words(job.title)), job) for job in candidates]
            best = max(score for score, _ in scored)
            if best:
                return [job for score, job in scored if score == best][-1]
        return candidates[-1]

    # Following threads

    def start(self) -> None:
        """Follow busy threads in a background thread until ``stop``."""
        threading.Thread(target=self._follow, name="claude-code", daemon=True).start()

    def stop(self) -> None:
        """Stop following threads."""
        self._stop.set()

    def _follow(self) -> None:
        while not self._stop.wait(POLL_S):
            try:
                self.poll()
            except Exception:  # keep following; one bad answer from T3 must not end it
                logger.exception("Claude Code poll failed")

    def poll(self) -> None:
        """Look at every open thread once and announce the ones that need people."""
        for job in self.jobs():
            if job.state not in FINISHED:
                self._check(job)
        self._announce_pending()
        self._forget_old()

    def _check(self, job: Job) -> None:
        shown = self._t3_json("thread", "show", job.thread_id, "--json", "--messages", "1")
        thread = shown.get("thread") if shown else None
        if not isinstance(thread, dict):
            return
        job.link = str(thread.get("link") or job.link)
        run = _ordinal(thread.get("latestRunId"))
        if run < job.run:
            return  # the run Reachy just started has not shown up yet
        status = str(thread.get("status") or "")
        if status in ("running", "waiting", "starting", "queued"):
            if int(thread.get("pendingRequestCount") or 0) > 0:
                self._set(job, NEEDS_PHONE, _NEEDS_PHONE.get(job.language, _NEEDS_PHONE["en"]))
            else:
                self._set(job, WORKING)  # also after an answer, a deploy, or a message from the phone
            return
        if run <= job.read_run:
            return
        messages = shown.get("messages") if shown else None
        last = messages[-1] if isinstance(messages, list) and messages else {}
        final = _final_line(str(last.get("text") or "") if isinstance(last, dict) else "")
        state = final.get("status", "")
        if status != "completed":
            state = FAILED
        elif job.deploying:
            state = DEPLOYED if state == "deployed" else FAILED
        elif state not in (READY, QUESTION, FAILED):
            state = DONE
        with self._lock:
            job.read_run = job.run = run
            job.deploying = False
        fallback = _FAILED if state == FAILED else _DONE_SILENTLY
        self._set(job, state, final.get("speak") or fallback.get(job.language, fallback["en"]), fresh=True)

    def _set(self, job: Job, state: str, speak: str = "", *, fresh: bool = False) -> None:
        """Move ``job`` to ``state``; a new state other than WORKING, or a ``fresh`` reply, is announced."""
        with self._lock:
            changed = job.state != state
            job.state = state
            if speak:
                job.speak = speak
            if (changed or fresh) and state != WORKING:
                job.announced = False
            self._save()
        if changed:
            logger.info("Claude Code thread=%s is %s", job.thread_id, state)

    def _announce_pending(self) -> None:
        announce = self.on_announce
        if announce is None:
            return
        for job in self.jobs():
            if not job.announced and job.speak:
                with self._lock:
                    job.announced = True
                    self._save()
                announce(job)

    def _forget_old(self) -> None:
        now = self._clock()
        with self._lock:
            kept = [j for j in self._jobs if not (j.state in FINISHED and now - j.created_at > KEEP_S)]
            if len(kept) != len(self._jobs):
                self._jobs = kept
                self._save()

    # T3 and the jobs file

    def _send(self, job: Job, message: str) -> bool:
        """Send ``message`` to the job's thread; its run is the one to wait for from now on."""
        output = self._t3_json("thread", "send", job.thread_id, "-", stdin=message)
        if output is None:
            return False
        logger.info("Claude Code message sent thread=%s", job.thread_id)
        self._set(job, WORKING)
        with self._lock:
            job.run = max(job.run, _ordinal(output.get("runId")) or job.read_run + 1)
            self._save()
        return True

    def _t3_json(self, *args: str, stdin: str | None = None) -> dict[str, Any] | None:
        command = [self._t3, *args]
        if "--json" not in command:
            command.append("--json")
        try:
            result = self._run(
                command, input=stdin, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S, check=False
            )
        except (OSError, subprocess.SubprocessError) as error:
            logger.warning("t3 %s failed: %s", args[1] if len(args) > 1 else args[0], type(error).__name__)
            return None
        try:
            parsed = json.loads(result.stdout)
        except ValueError:
            parsed = None
        if result.returncode != 0 or not isinstance(parsed, dict):
            logger.warning("t3 %s answered exit=%d", args[1] if len(args) > 1 else args[0], result.returncode)
            return None
        return parsed

    def _load(self) -> list[Job]:
        try:
            data = json.loads(self._jobs_file.read_text())
            return [Job(**item) for item in data]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, TypeError) as error:
            logger.warning("Claude Code jobs file unreadable (%s); starting empty", type(error).__name__)
            return []

    def _save(self) -> None:
        try:
            self._jobs_file.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._jobs_file.with_suffix(".tmp")
            temporary.write_text(json.dumps([asdict(job) for job in self._jobs], indent=1))
            temporary.replace(self._jobs_file)
        except OSError as error:
            logger.warning("Claude Code jobs file not saved: %s", type(error).__name__)


def _naming_words(text: str) -> set[str]:
    """Return the words of ``text`` that can name a change: "the song" -> {"song"}."""
    return {word for word in normalize(text).split() if len(word) >= 4}


def _ordinal(run_id: object) -> int:
    """Return N from a T3 run id ending in ``:ordinal:N``; 0 when there is none."""
    match = _RUN_ORDINAL.search(str(run_id or ""))
    return int(match.group(1)) if match else 0


def _final_line(text: str) -> dict[str, str]:
    """Return status and speak from the last ``REACHY {...}`` line of ``text``; empty when there is none."""
    matches = _FINAL_LINE.findall(text)
    if not matches:
        return {}
    try:
        data = json.loads(matches[-1])
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: str(data[key]).strip() for key in ("status", "speak") if data.get(key)}


def answer_handler(
    link: ClaudeCode, job: Job, faces: Any, people: frozenset[str], voice: Any = None
) -> Callable[[str], Awaitable[QuickReply]]:
    """Return what takes the words heard right after Claude's question for ``job`` and passes them on.

    Like a spoken request, only one of ``people``, heard or in front of the camera, may answer.
    """
    from reachy_mini_conversation_app.whatsapp_calls import allowed_person_in_front

    language = job.language if job.language in _PASSED_ON else "en"

    async def answer(text: str) -> QuickReply:
        person = await allowed_person_in_front(faces, people, CALLER_CHECK_S, CALLER_CHECK_INTERVAL_S, voice=voice)
        if person is None:
            logger.info("Claude Code answer refused: no allowed person heard or in front of the camera")
            return QuickReply(_PARENTS_ONLY[language], language, "claude_code")
        passed = await asyncio.to_thread(link.answer, " ".join(text.split()), person, "", job.thread_id)
        said = _PASSED_ON if passed is not None else _NOT_PASSED_ON
        return QuickReply(said[language], language, "claude_code", whole_request=True)

    return answer
