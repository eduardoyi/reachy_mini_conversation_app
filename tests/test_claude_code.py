"""Tests for claude_code.py (Reachy's link to Claude in T3 Code) and the claude_code voice tool."""

import json
import subprocess
from typing import Any
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from reachy_mini_conversation_app.config import config
from reachy_mini_conversation_app.claude_code import (
    DONE,
    READY,
    FAILED,
    WORKING,
    DEPLOYED,
    QUESTION,
    NEEDS_PHONE,
    ClaudeCode,
    answer_handler,
)
from reachy_mini_conversation_app.tools.core_tools import ToolDependencies
from reachy_mini_conversation_app.tools.claude_code import ClaudeCode as ClaudeCodeTool


class FakeT3:
    """The few `t3 thread` commands ClaudeCode uses, over threads held in memory."""

    def __init__(self) -> None:
        """Start with no threads."""
        self.threads: dict[str, dict[str, Any]] = {}
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []
        self.fail = False

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """Answer one command as T3 would, in JSON."""
        self.calls.append(command)
        self.inputs.append(kwargs.get("input"))
        if self.fail:
            return subprocess.CompletedProcess(command, 1, "", "server not running")
        verb = command[2]
        if verb == "start":
            thread_id = f"mcp:{len(self.threads) + 1}"
            self.threads[thread_id] = {"run": 1, "status": "running", "pending": 0, "text": ""}
            out: dict[str, Any] = {"threadId": thread_id, "runId": f"run:thread:{thread_id}:ordinal:1"}
        elif verb == "send":
            thread = self.threads[command[3]]
            thread["run"] += 1  # the new run is registered, but shows only once the fake says so
            out = {"threadId": command[3], "runId": f"run:thread:{command[3]}:ordinal:{thread['run']}"}
        else:  # show
            thread = self.threads[command[3]]
            shown_run = thread.get("shown_run", thread["run"])
            out = {
                "thread": {
                    "status": thread["status"],
                    "pendingRequestCount": thread["pending"],
                    "latestRunId": f"run:thread:{command[3]}:ordinal:{shown_run}",
                    "link": f"https://app.t3.codes/threads/env/{command[3]}",
                },
                "messages": [{"role": "assistant", "text": thread["text"]}],
            }
        return subprocess.CompletedProcess(command, 0, json.dumps(out), "")

    def finish(self, thread_id: str, status: str, speak: str, *, run_status: str = "completed") -> None:
        """End the thread's latest run with Claude's final line."""
        final = json.dumps({"status": status, "speak": speak})
        self.threads[thread_id].update(status=run_status, text=f"Done.\n\nREACHY {final}")


@pytest.fixture
def t3() -> FakeT3:
    """Return a fresh fake T3."""
    return FakeT3()


def _link(t3: FakeT3, tmp_path: Path) -> tuple[ClaudeCode, list[tuple[str, str]]]:
    said: list[tuple[str, str]] = []
    link = ClaudeCode("~/Coding/johnny-dev", "claude-opus-5-5", tmp_path / "jobs.json", t3="/bin/t3", run=t3)
    link.on_announce = lambda job: said.append((job.speak, job.language))
    return link, said


def test_a_request_starts_a_thread_on_its_own_branch_with_the_words_and_rules(t3: FakeT3, tmp_path: Path) -> None:
    """The thread runs Claude in a worktree from origin/main; the message carries the words and the rules."""
    link, _ = _link(t3, tmp_path)

    job = link.request("haz que digas buenas noches a los niños", "acabamos de jugar", "adriana")

    assert job is not None and job.state == WORKING and job.language == "es"
    command = t3.calls[0]
    assert command[:5] == ["/bin/t3", "thread", "start", str(Path("~/Coding/johnny-dev").expanduser()), "-"]
    assert command[command.index("--worktree") + 1] == "origin/main"
    assert command[command.index("--model") + 1] == "claude-opus-5-5"
    assert job.branch.startswith("reachy/") and command[command.index("--branch") + 1] == job.branch
    message = t3.inputs[0] or ""
    assert '"""haz que digas buenas noches a los niños"""' in message
    assert "Adriana asked" in message and "acabamos de jugar" in message
    assert "never push to main" in message and "REACHY" in message
    assert "new-story" not in message and command[command.index("--title") + 1].startswith("Reachy: ")


def test_a_ready_change_is_announced_once_in_claudes_words(t3: FakeT3, tmp_path: Path) -> None:
    """Claude's spoken line is said once, in its language; nothing is said while he works."""
    link, said = _link(t3, tmp_path)
    job = link.request("add a goodnight song", "", "eduardo", "en")
    assert job is not None

    link.poll()
    assert said == []

    t3.finish(job.thread_id, "ready", "I'll sing a goodnight song at bedtime.")
    link.poll()
    link.poll()

    assert said == [("I'll sing a goodnight song at bedtime.", "en")]
    assert link.jobs()[0].state == READY and link.jobs()[0].link.endswith(job.thread_id)


def test_a_question_is_answered_by_voice_and_the_old_reply_is_not_read_again(t3: FakeT3, tmp_path: Path) -> None:
    """After an answer, the thread's previous run (the question) must not count as the new result."""
    link, said = _link(t3, tmp_path)
    job = link.request("make the quiz shorter", "", "eduardo", "en")
    assert job is not None
    t3.finish(job.thread_id, "question", "How many rounds?")
    link.poll()
    assert link.jobs()[0].state == QUESTION and said == [("How many rounds?", "en")]

    assert link.answer("five rounds", "eduardo") is not None
    assert "five rounds" in (t3.inputs[-1] or "")
    t3.threads[job.thread_id]["shown_run"] = 1  # T3 still shows the finished question run
    link.poll()
    assert link.jobs()[0].state == WORKING and len(said) == 1

    del t3.threads[job.thread_id]["shown_run"]
    t3.finish(job.thread_id, "ready", "Five rounds it is.")
    link.poll()
    assert link.jobs()[0].state == READY and said[-1] == ("Five rounds it is.", "en")


def test_a_deploy_goes_to_the_same_thread_and_its_result_is_announced(t3: FakeT3, tmp_path: Path) -> None:
    """Deploying sends the deploy steps to the change's thread; its reply decides deployed or failed."""
    link, said = _link(t3, tmp_path)
    job = link.request("add a goodnight song", "", "eduardo", "en")
    assert job is not None
    t3.finish(job.thread_id, "ready", "Ready.")
    link.poll()

    assert link.deploy("adriana", job.thread_id) is not None
    assert "scripts/deploy_mini.sh" in (t3.inputs[-1] or "") and "Adriana asked" in (t3.inputs[-1] or "")
    t3.threads[job.thread_id]["shown_run"] = 1
    link.poll()
    assert link.jobs()[0].state == WORKING

    del t3.threads[job.thread_id]["shown_run"]
    t3.finish(job.thread_id, "deployed", "I'm back with the new song.")
    link.poll()
    assert link.jobs()[0].state == DEPLOYED and said[-1] == ("I'm back with the new song.", "en")


def test_a_failed_deploy_is_failed_whatever_the_line_says(t3: FakeT3, tmp_path: Path) -> None:
    """During a deploy only "deployed" counts as success."""
    link, _ = _link(t3, tmp_path)
    job = link.request("add a song", "", "eduardo", "en")
    assert job is not None
    t3.finish(job.thread_id, "ready", "Ready.")
    link.poll()
    link.deploy("eduardo", job.thread_id)
    t3.finish(job.thread_id, "ready", "Rolled back.")
    link.poll()
    assert link.jobs()[0].state == FAILED


def test_claude_waiting_in_t3_sends_people_to_their_phone(t3: FakeT3, tmp_path: Path) -> None:
    """A pending request in the thread (a question box) can only be answered in T3."""
    link, said = _link(t3, tmp_path)
    job = link.request("cambia la voz", "", "eduardo")
    assert job is not None
    t3.threads[job.thread_id]["pending"] = 1

    link.poll()
    link.poll()

    assert link.jobs()[0].state == NEEDS_PHONE and len(said) == 1 and "móvil" in said[0][0]


def test_no_final_line_or_a_broken_run_still_reports(t3: FakeT3, tmp_path: Path) -> None:
    """Without Claude's line Reachy says it is done; a run that did not complete is a failure."""
    link, said = _link(t3, tmp_path)
    first = link.request("add a song", "", "eduardo", "en")
    second = link.request("add a dance", "", "eduardo", "en")
    assert first is not None and second is not None
    t3.threads[first.thread_id].update(status="completed", text="All done, see the diff.")
    t3.finish(second.thread_id, "ready", "", run_status="failed")

    link.poll()

    states = {job.thread_id: job.state for job in link.jobs()}
    assert states == {first.thread_id: DONE, second.thread_id: FAILED}
    assert len(said) == 2 and all("phone" in text for text, _ in said)


def test_jobs_survive_a_restart(t3: FakeT3, tmp_path: Path) -> None:
    """A deploy restarts Reachy: the jobs file brings the threads back."""
    link, _ = _link(t3, tmp_path)
    job = link.request("add a song", "", "eduardo", "en")
    assert job is not None

    again, said = _link(t3, tmp_path)
    t3.finish(job.thread_id, "ready", "Ready.")
    again.poll()

    assert [j.thread_id for j in again.jobs()] == [job.thread_id] and said == [("Ready.", "en")]


def test_t3_unreachable_starts_nothing(t3: FakeT3, tmp_path: Path) -> None:
    """When T3 fails, the request returns None and nothing is kept."""
    link, _ = _link(t3, tmp_path)
    t3.fail = True
    assert link.request("add a song", "", "eduardo", "en") is None
    assert link.jobs() == []


def test_which_picks_the_change_by_its_words(t3: FakeT3, tmp_path: Path) -> None:
    """With several ready changes, the words choose one; without them, the latest."""
    link, _ = _link(t3, tmp_path)
    song = link.request("add a goodnight song", "", "eduardo", "en")
    dance = link.request("make the robot dance faster", "", "eduardo", "en")
    assert song is not None and dance is not None
    t3.finish(song.thread_id, "ready", "Ready.")
    t3.finish(dance.thread_id, "ready", "Ready.")
    link.poll()

    found = link.find(READY, "the song")
    latest = link.find(READY)
    assert found is not None and found.thread_id == song.thread_id
    assert latest is not None and latest.thread_id == dance.thread_id


# The voice tool


class _Faces:
    def __init__(self, *person_ids: str) -> None:
        self.person_ids = person_ids

    def identify_now(self) -> list[Any]:
        return [MagicMock(person_id=person_id) for person_id in self.person_ids]


@pytest.fixture
def _parents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "CLAUDE_CODE_PEOPLE", frozenset({"eduardo", "adriana"}))
    monkeypatch.setattr("reachy_mini_conversation_app.tools.claude_code.CALLER_CHECK_S", 0.05)
    monkeypatch.setattr("reachy_mini_conversation_app.tools.claude_code.CALLER_CHECK_INTERVAL_S", 0.01)


def _tool_deps(tmp_path: Path, t3: FakeT3, *faces: str) -> ToolDependencies:
    deps = ToolDependencies(reachy_mini=MagicMock(), movement_manager=MagicMock())
    deps.face_recognition = _Faces(*faces)
    deps.claude_code = ClaudeCode("/work", "claude-opus-5-5", tmp_path / "jobs.json", t3="t3", run=t3)
    return deps


@pytest.mark.asyncio
async def test_a_parent_request_reaches_claude_with_their_name(tmp_path: Path, _parents: None) -> None:
    """Adriana in front of the camera: a thread starts with her words."""
    t3 = FakeT3()
    result = await ClaudeCodeTool()(_tool_deps(tmp_path, t3, "enzo", "adriana"), action="request", text="add a song")
    assert result["status"] == "started"
    assert "Adriana asked" in (t3.inputs[0] or "")


@pytest.mark.asyncio
async def test_a_kid_cannot_change_reachy(tmp_path: Path, _parents: None) -> None:
    """Only kids in view: refused, and T3 is never called."""
    t3 = FakeT3()
    result = await ClaudeCodeTool()(_tool_deps(tmp_path, t3, "enzo"), action="request", text="no bedtime ever")
    assert "Only Eduardo or Adriana" in result["error"] and t3.calls == []


@pytest.mark.asyncio
async def test_deploy_needs_a_confirmation_of_the_same_change(tmp_path: Path, _parents: None) -> None:
    """The first call only names the change; the confirmed second call deploys it."""
    t3 = FakeT3()
    deps = _tool_deps(tmp_path, t3, "eduardo")
    job = deps.claude_code.request("add a song", "", "eduardo", "en")
    t3.finish(job.thread_id, "ready", "I'll sing at bedtime.")
    deps.claude_code.poll()
    tool = ClaudeCodeTool()

    skipped = await tool(deps, action="deploy", confirmed=True)
    assert skipped["status"] == "needs_confirmation" and skipped["change"] == "I'll sing at bedtime."
    assert deps.claude_code.find(READY) is not None

    other = deps.claude_code.request("add a dance", "", "eduardo", "en")
    t3.finish(other.thread_id, "ready", "I'll dance.")
    deps.claude_code.poll()  # a second change became ready while Reachy waited for the yes

    result = await tool(deps, action="deploy", confirmed=True)
    assert result["status"] == "deploying" and "scripts/deploy_mini.sh" in (t3.inputs[-1] or "")
    assert t3.calls[-1][3] == job.thread_id  # the change that was named and confirmed, not the newest


@pytest.mark.asyncio
async def test_deploy_with_nothing_ready_says_so(tmp_path: Path, _parents: None) -> None:
    """No ready change: an error, nothing sent."""
    t3 = FakeT3()
    result = await ClaudeCodeTool()(_tool_deps(tmp_path, t3, "eduardo"), action="deploy")
    assert "No change is ready" in result["error"]


@pytest.mark.asyncio
async def test_status_lists_open_changes_without_the_camera(tmp_path: Path, _parents: None) -> None:
    """Anyone may hear how it is going; no face check, no T3 call."""
    t3 = FakeT3()
    deps = _tool_deps(tmp_path, t3, "eduardo")
    deps.claude_code.request("add a song", "", "eduardo", "en")
    deps.face_recognition = _Faces("enzo")
    calls = len(t3.calls)

    result = await ClaudeCodeTool()(deps, action="status")

    assert result["changes"][0]["title"] == "add a song" and result["changes"][0]["state"] == "working"
    assert len(t3.calls) == calls


@pytest.mark.asyncio
async def test_a_story_request_follows_the_new_story_skill(tmp_path: Path, _parents: None) -> None:
    """'story': a thread on a story branch whose message points Claude at the skill; status names it a story."""
    t3 = FakeT3()
    deps = _tool_deps(tmp_path, t3, "eduardo")
    tool = ClaudeCodeTool()

    result = await tool(deps, action="story", text="quiero un cuento nuevo de dinosaurios", language="es")

    assert result["status"] == "started" and "question" in result["note"]
    command, message = t3.calls[0], t3.inputs[0] or ""
    assert command[command.index("--branch") + 1].startswith("reachy/story-")
    assert command[command.index("--title") + 1] == "Reachy story: quiero un cuento nuevo de dinosaurios"
    assert "for a new story" in message and ".claude/skills/new-story/SKILL.md" in message
    assert "game-data/stories" in message and "REACHY" in message
    assert "story_build.py --list" in message  # what he already has is checked before anything is made
    status = await tool(deps, action="status")
    assert status["changes"][0] == {
        "title": "quiero un cuento nuevo de dinosaurios",
        "kind": "story",
        "state": "working",
        "last_news": "",
    }


@pytest.mark.asyncio
async def test_a_kid_cannot_order_a_story(tmp_path: Path, _parents: None) -> None:
    """Stories go through the same face check as changes."""
    t3 = FakeT3()
    result = await ClaudeCodeTool()(_tool_deps(tmp_path, t3, "enzo"), action="story", text="un cuento de piratas")
    assert "Only Eduardo or Adriana" in result["error"] and t3.calls == []


@pytest.mark.asyncio
async def test_without_the_link_the_tool_says_it_is_not_set_up(tmp_path: Path, _parents: None) -> None:
    """CLAUDE_CODE_PROJECT unset: an error."""
    deps = ToolDependencies(reachy_mini=MagicMock(), movement_manager=MagicMock())
    assert "not set up" in (await ClaudeCodeTool()(deps, action="status"))["error"]


# Answers heard right after Claude's question


def _asking(t3: FakeT3, tmp_path: Path) -> tuple[ClaudeCode, Any]:
    link, _ = _link(t3, tmp_path)
    job = link.request("haz el juego más corto", "", "eduardo")
    assert job is not None
    t3.finish(job.thread_id, "question", "¿Cuántas rondas?")
    link.poll()
    return link, link.jobs()[0]


@pytest.mark.asyncio
async def test_an_answer_heard_after_the_question_goes_to_that_thread(
    t3: FakeT3, tmp_path: Path, _parents: None
) -> None:
    """Adriana answers without the name: her words reach the thread that asked, and Reachy says so."""
    link, job = _asking(t3, tmp_path)
    other = link.request("add a dance", "", "eduardo", "en")
    assert other is not None
    t3.finish(other.thread_id, "question", "Which dance?")
    link.poll()  # a later question must not take this answer

    reply = await answer_handler(link, job, _Faces("adriana"), config.CLAUDE_CODE_PEOPLE)("cinco rondas")

    assert reply.text == "Se lo paso a Claude." and reply.language == "es"
    assert t3.calls[-1][3] == job.thread_id and "cinco rondas" in (t3.inputs[-1] or "")
    assert "Adriana answered" in (t3.inputs[-1] or "")


@pytest.mark.asyncio
async def test_a_kid_cannot_answer_claude(t3: FakeT3, tmp_path: Path, _parents: None) -> None:
    """Only kids in view: refused, and nothing is sent."""
    link, job = _asking(t3, tmp_path)
    calls = len(t3.calls)

    reply = await answer_handler(link, job, _Faces("enzo"), config.CLAUDE_CODE_PEOPLE)("cien rondas")

    assert (
        reply.text.startswith("Solo mamá o papá pueden contestar a Claude. Si eres tú, mírame")
        and len(t3.calls) == calls
    )


@pytest.mark.asyncio
async def test_an_answer_to_a_question_already_answered_is_not_passed_on(
    t3: FakeT3, tmp_path: Path, _parents: None
) -> None:
    """The question was answered meanwhile (by voice or on the phone): Reachy says he could not pass it on."""
    link, job = _asking(t3, tmp_path)
    link.answer("cinco", "eduardo")

    reply = await answer_handler(link, job, _Faces("eduardo"), config.CLAUDE_CODE_PEOPLE)("seis")

    assert reply.text == "No he podido pasárselo a Claude."
