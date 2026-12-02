# Feature: Changes to Reachy by voice (Claude in T3 Code)

- Status: `in-progress`: built and tested with a fake T3 on 2026-12-02; the `t3 thread` commands it uses were checked on the Mac mini
- Last updated: 2026-12-02

## Overview

Eduardo or Adriana can ask Reachy for changes to himself ("Richie, I want you to say goodnight to the kids by
name", "that game was too long, make the rounds shorter"). Reachy hands the request to Claude, which runs in
T3 Code on the computer he runs on. Claude writes the change on its own branch, tests it and pushes the branch.
Reachy says when it is ready, and puts it live when asked and confirmed. Every request is an ordinary T3
thread, so the household can follow it, read the diff, answer Claude or step in from T3 on a phone or laptop.

Out of scope: changing anything other than this repository, and deploying without a spoken confirmation.

## User-facing behavior

- **Request.** Reachy passes the words verbatim, plus one line about what was going on, says Claude is on it,
  and carries on.
- **New story.** "Richie, hazme un cuento nuevo de piratas" is the `story` action: the thread's message tells
  Claude to follow the new-story skill (`.claude/skills/new-story/SKILL.md`, the documented way to make a story).
  Claude first checks the stories Reachy already has (`story_build.py --list`, matched by tale, not by title) so it never makes one twice, then asks by voice what it needs, one short question at a time (which tale, how to soften a dark part),
  then writes, records, draws and checks the story, which writes its audio and pictures into the live
  `game-data/stories/` (harmless until its `story.yaml` is deployed). Its threads are titled "Reachy story: …" and
  their branches start with `reachy/story-`. Deploying works as for any change.
- **Ready, question, failed.** Once Reachy is free, he says Claude's own one or two sentences: what will change,
  Claude's question, or why it failed. He answers a question by voice ("dile que cinco rondas"). If Claude
  waits in T3 instead (a question box, a permission), Reachy says to look at the phone.
- **Answering Claude.** After Claude's question, Reachy listens for a few seconds without his name, as after
  Maribel's questions. The answer goes to the thread that asked, if the camera sees one of
  `CLAUDE_CODE_PEOPLE`, and he says "Se lo paso a Claude". Later, "Richie, dile a Claude que..." does the same
  through the conversation.
- **Deploy.** "Richie, put the goodnight change live": Reachy names the change and asks for a yes. Only a
  confirmed second call, for the same change, within two minutes, deploys it. Claude rebases the branch,
  pushes it to main and runs `scripts/deploy_mini.sh`, which restarts Reachy. When he is back, he says how it
  went. If he does not come up, the script puts back what ran before, and Claude reverts the change on main.
- **Status.** Anyone may ask how the changes are going. Requests, answers and deploys need one of `CLAUDE_CODE_PEOPLE`
  recognized by voice ([voice-recognition.md](voice-recognition.md)), or the camera to see one within 8 s, or to have recognized one confidently in the last 30 s (the same check
  as calls); kids are refused, told "if that's you, look at me and ask again", and nothing is sent.
- **Off.** Without `CLAUDE_CODE_PROJECT`, the tool is not offered.

## Current architecture

```mermaid
flowchart LR
  Person -->|voice| Gemini -->|claude_code tool| Tool[tools/claude_code.py]
  Tool -->|face check| Faces[face recognition]
  Tool --> Link[claude_code.ClaudeCode]
  Link -->|t3 thread start / send| T3[T3 Code server]
  T3 --> Claude[Claude in a worktree of CLAUDE_CODE_PROJECT]
  Link -->|t3 thread show, every 20 s| T3
  Link -->|on_announce| Runtime[HybridRuntime.request_announcement]
  Claude -->|deploy| Script[scripts/deploy_mini.sh] -->|pull, restart, check, roll back| Live[live copy]
```

- `ClaudeCode.request` runs `t3 thread start <project> - --worktree origin/main --branch reachy/<time>-<words>`
  with the message on stdin. The message gives Claude the rules: read AGENTS.md, set up the worktree's
  environment, run tests one process at a time, never touch the live copy or main, never use the question
  tool, and end with `REACHY {"status": "ready"|"question"|"failed", "speak": "..."}`.
- A background thread runs `t3 thread show <id> --json --messages 1` for every open job. Each job keeps the
  T3 run number Reachy last started (`run`) and the last finished run it read (`read_run`). Right after an
  answer or a deploy, T3 still shows the previous finished run, and its reply must not count as the new one.
- Jobs are kept in `claude-code-jobs.json` next to the household memory, so a restart (every deploy) picks
  them up again. Finished jobs are forgotten after 7 days.

## Canonical files and contracts

| Area | File or interface | Responsibility / contract |
|------|-------------------|---------------------------|
| Link | `src/reachy_mini_conversation_app/claude_code.py` | Starts and follows T3 threads; job states `working`, `needs_phone`, `question`, `ready`, `done`, `deployed`, `failed` |
| Answer | `claude_code.answer_handler` | The awaited-answer handler `main.py` passes to `request_announcement` after a question; checks the face, sends to that job's thread |
| Tool | `src/reachy_mini_conversation_app/tools/claude_code.py` | `claude_code(action, text, context, which, confirmed, language)`, actions `request`, `story`, `answer`, `status`, `deploy`; face check; two-step deploy |
| Stories | `.claude/skills/new-story/SKILL.md`, `scripts/story_build.py --list / --check / --card` | How Claude makes a story end to end; the Whisper check and admin card the skill uses |
| Face check | `whatsapp_calls.allowed_person_in_front` | Shared with WhatsApp calls; returns the allowed person id seen |
| Deploy | `scripts/deploy_mini.sh` | Pull main into `~/Coding/johnny`, sync on a lockfile change, restart, wait for the startup line, roll back on failure (exit 1) |
| Config | `CLAUDE_CODE_PROJECT`, `CLAUDE_CODE_PEOPLE`, `CLAUDE_CODE_MODEL`, `T3_BIN` | Work copy registered as a T3 project; face ids; model slug; `t3` path |

## Constraints, privacy, and failure modes

- Logs keep thread ids, actions and states, never the request or Claude's words. The request and Claude's
  spoken lines are kept in the jobs file and in T3, on this computer.
- T3 unreachable: the request is not kept and Reachy says Claude could not be reached. A poll that fails is
  retried 20 s later.
- The Mac mini shares 16 GB with Reachy's local Whisper; the rules tell Claude to run one test process at a
  time with `nice`.
- `t3` uses the macOS login keychain for its sign-ins, so it works from Reachy's Terminal session and T3's own
  service, not from a plain ssh session.

## Testing

| File | Scenarios |
|------|-----------|
| `tests/test_claude_code.py` | Thread start command and message; one announcement per result; answer and deploy without misreading the previous run; failed deploy; T3 waiting on the phone; missing final line and broken runs; jobs survive a restart; T3 down; choosing a change by its words; answers heard after a question go to the thread that asked, kids refused, an answered question not passed on again; tool: only parents, the confirmed deploy hits the change that was named, status without the camera, not set up; a story request points Claude at the skill on a story branch, kids cannot order one |

```bash
pytest tests/test_claude_code.py -v
```

## Changelog

| Date | Change |
|------|--------|
| 2026-12-02 | Initial implementation. |
| 2026-12-02 | New stories by voice (`story` action, the new-story skill, `story_build.py --check` and `--card`). |
| 2026-12-02 | The duplicate check: `story_build.py --list` and a first skill step that reads what Reachy has. |
