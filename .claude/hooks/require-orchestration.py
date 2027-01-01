#!/usr/bin/env python3
"""PreToolUse gate for the Agent tool: no delegation before the doctrine loads.

CLAUDE.md requires loading the `task-orchestration` skill before delegating to
subagents, but nothing enforced it — a prompt-level rule holds only while the
model happens to remember it. This blocks delegation until the skill is actually
loaded in the session — as a `Skill` tool call, a user slash command, or an
`invoked_skills` attachment written after a context compaction — so the first
denial costs one turn and every later call passes untouched.

Read-only lookup agents are exempt: a search or a documentation question needs
a well-posed question, not the orchestration doctrine.

Fails open on every uncertainty — unreadable transcript, missing path, any
exception. This is a discipline guardrail, not a security boundary: it must
never be the reason delegation becomes impossible.

Disable with CLAUDE_ORCHESTRATION_GATE=0.
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SKILL_NAME = "task-orchestration"
LOG_PATH = Path.home() / ".claude" / "logs" / "orchestration-gate.jsonl"

# A skill the user invokes as a slash command writes no `Skill` tool_use at
# all — only this marker, inside the string content of a `user` record.
COMMAND_NAME_RE = re.compile(
    r"<command-name>/?(?:[A-Za-z0-9_.-]+:)?" + re.escape(SKILL_NAME) + r"</command-name>"
)

# Agents whose work is a lookup, not a delegation of work: gating them only
# taxes the cheapest and most-encouraged calls. Everything else is gated,
# including agent types added later — a guardrail should fail closed on
# names it does not recognize. `Plan` and `planner` stay gated on purpose:
# reaching for them means the work is already being orchestrated.
# `reviewer` is exempt too (2026-09-23): it is read-only, and `/code-review`
# delegates to it alone — loading the whole orchestration doctrine for one
# review is pure context cost. Inside the loop the skill is loaded anyway.
# MAGI agents are read-only debate teammates invoked only via the /magi skill (2026-10-03).
# bulk-reader only reads files that check-file-size refuses to the main agent: a lookup like Explore.
# web-fetch only fetches one web page for the caller: a lookup like web-researcher (2026-12-31).
EXEMPT_AGENTS = {
    "Explore",
    "web-researcher",
    "docs-researcher",
    "reviewer",
    "claude-code-guide",
    "bulk-reader",
    "web-fetch",
    "statusline-setup",
    "magi-melchior",
    "magi-balthasar",
    "magi-casper",
}


def log_event(agent_type, decision, reason):
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "agent_type": agent_type,
                "decision": decision,
                "reason": reason,
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass  # logging must never be the reason a delegation fails


def deny(reason):
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))
    sys.exit(0)


def allow():
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
        }
    }))
    sys.exit(0)


# Imported here, after log_event/allow exist, so a missing brief_fields.py
# (e.g. a copy of this hook without it) fails open exactly like any other
# exception in main(): logged as allow-on-error, never a silent crash.
sys.path.insert(0, str(Path(__file__).parent))
try:
    from brief_fields import BRIEF_RE, CHECKLIST_FIELDS, CHECKLIST_RE  # noqa: E402
except Exception as e:
    # Log the type only: exception text can quote input bytes, as UnicodeDecodeError does.
    detail = f", errno={e.errno}" if isinstance(e, OSError) else ""
    log_event(None, "allow-on-error", f"{type(e).__name__}{detail}")
    allow()

# Agent types whose per-slice metrics matter (~/.claude/tools/first-pass.py):
# 66 of 82 logged runs carried no slice_id, leaving those metrics empty.
# Gated separately from EXEMPT_AGENTS/the doctrine gate above — this only
# requires the brief to name a slice, not that the skill was loaded.
SLICE_GATE_AGENTS = {"code-writer-t1", "code-writer-t2", "code-writer-t3", "test-runner"}

# Agent types whose brief must carry the checklist lines. Presence only; `divisible` also needs yes/no.
CHECKLIST_GATE_AGENTS = {"code-writer-t2", "code-writer-t3"}


def attachment_loads_skill(rec):
    """True when an `invoked_skills` attachment lists the skill.

    A malformed part does not count. An exception here would fail open in
    main(), so each level is checked before it is used.
    """
    attachment = rec.get("attachment")
    if rec.get("type") != "attachment" or not isinstance(attachment, dict):
        return False
    skills = attachment.get("skills")
    if attachment.get("type") != "invoked_skills" or not isinstance(skills, list):
        return False
    return any(
        isinstance(skill, dict)
        and isinstance(skill.get("name"), str)
        and skill["name"].split(":")[-1] == SKILL_NAME
        for skill in skills
    )


def skill_loaded(path):
    """True when this session already loaded the skill, by any real path.

    Three forms count, and nothing else:

    * a `Skill` tool_use block whose `input.skill` names it — a plugin-qualified
      name (`plugin:task-orchestration`) is the same skill;
    * a `user` record whose string content carries the `<command-name>` marker,
      which is all a slash-command invocation leaves behind;
    * an `attachment` record of type `invoked_skills`, which Claude Code writes
      after a context compaction with the skills the session loaded.

    All three are matched structurally rather than by the bare name: the words
    "task-orchestration" appear in plenty of ordinary prose, and a mention is
    not a load. The marker counts only on a `user` record, so an assistant
    writing that same marker into an explanation cannot open the gate.
    """
    with Path(path).open(encoding="utf-8", errors="replace") as f:
        for line in f:
            # Cheap prefilter: transcripts run to megabytes and almost no line
            # carries any of these forms.
            if '"Skill"' not in line and SKILL_NAME not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if attachment_loads_skill(rec):
                return True
            message = rec.get("message")
            content = message.get("content") if isinstance(message, dict) else None

            if isinstance(content, str):
                if rec.get("type") == "user" and COMMAND_NAME_RE.search(content):
                    return True
                continue

            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("name") != "Skill":
                    continue
                skill = (block.get("input") or {}).get("skill") or ""
                if skill.split(":")[-1] == SKILL_NAME:
                    return True
    return False


def slice_gate_reason(agent_type, tool_input):
    """None when the slice check passes or does not apply to this agent type.

    Independent of the doctrine gate above: it reads the prompt handed to
    this very call, not the transcript, so it applies whether or not a
    transcript exists.
    """
    if agent_type not in SLICE_GATE_AGENTS:
        return None
    if os.environ.get("CLAUDE_SLICE_GATE") == "0":
        return None
    prompt = str(tool_input.get("prompt") or tool_input.get("description") or "")
    if BRIEF_RE["slice_id"].search(prompt):
        return None
    return (
        f"Делегирование в subagent_type={agent_type} без строки slice_id в промпте. "
        "Добавь в промпт строку `slice_id: <name>` (для внепланового прогона подойдёт "
        "`slice_id: adhoc`) и повтори этот вызов Agent."
    )


def checklist_gate_reason(agent_type, tool_input):
    """None when the brief has all checklist lines or the gate does not apply."""
    if agent_type not in CHECKLIST_GATE_AGENTS:
        return None
    if os.environ.get("CLAUDE_BRIEF_CHECKLIST_GATE") == "0":
        return None
    prompt = str(tool_input.get("prompt") or tool_input.get("description") or "")
    missing = [n for n in CHECKLIST_FIELDS if not CHECKLIST_RE[n].search(prompt)]
    if not missing:
        return None
    return (
        f"Делегирование в subagent_type={agent_type} без обязательных строк брифа: "
        f"{', '.join(missing)}. Добавь в промпт каждую строку вида `<поле>: <значение>`, "
        "значение на той же строке. Если поле неприменимо, допустимы `none — <причина>` "
        "или `n/a` (с причиной). Для `divisible` значение: `yes` или `no` и причина на той же строке, "
        "например `divisible: no — один парсер`. Для `fails_when` значение: наблюдаемый признак провала проверки, например `fails_when: non-zero exit, or \"0 passed\"`; без запускаемой команды: `fails_when: n/a — <причина>`. Затем повтори этот вызов Agent."
    )


def enforce_slice_gate(agent_type, tool_input):
    """Deny (and exit) if the slice gate or the checklist gate fails; otherwise return.

    The checklist gate runs after the slice gate and has its own kill switch.

    Called on every path that would otherwise `allow()` — the two kill
    switches are independent, so disabling the doctrine gate must not also
    switch this one off.
    """
    slice_reason = slice_gate_reason(agent_type, tool_input)
    if slice_reason:
        log_event(agent_type, "deny-slice", slice_reason)
        deny(slice_reason)
    checklist_reason = checklist_gate_reason(agent_type, tool_input)
    if checklist_reason:
        log_event(agent_type, "deny-checklist", checklist_reason)
        deny(checklist_reason)


def main():
    data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if data.get("tool_name") != "Agent":
        allow()
        return

    tool_input = data.get("tool_input", {}) or {}
    agent_type = tool_input.get("subagent_type") or "general-purpose"

    if os.environ.get("CLAUDE_ORCHESTRATION_GATE") == "0":
        enforce_slice_gate(agent_type, tool_input)
        allow()
        return

    if agent_type in EXEMPT_AGENTS:
        allow()
        return

    transcript = data.get("transcript_path")
    # No transcript, no proof either way. Never block on what cannot be checked
    # — but leave a trace: a renamed payload field would otherwise switch the
    # gate off permanently and invisibly.
    if not transcript or not Path(transcript).is_file():
        enforce_slice_gate(agent_type, tool_input)
        log_event(agent_type, "allow-no-transcript", f"transcript_path={transcript!r}")
        allow()
        return

    if skill_loaded(transcript):
        enforce_slice_gate(agent_type, tool_input)
        allow()
        return

    reason = (
        f"Делегирование в subagent_type={agent_type} без загруженной доктрины. "
        f"CLAUDE.md требует сначала загрузить навык {SKILL_NAME}: вызови "
        f'Skill(skill="{SKILL_NAME}"), прочитай его и повтори этот вызов Agent — '
        "бриф, нарезка слайсов, гейт завершения и лимиты циклов описаны там. "
        "Гейт не распространяется на поиск и справки: "
        f"{', '.join(sorted(EXEMPT_AGENTS))} проходят без навыка."
    )
    log_event(agent_type, "deny", reason)
    deny(reason)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Log the type only: exception text can quote input bytes, as UnicodeDecodeError does.
        detail = f", errno={e.errno}" if isinstance(e, OSError) else ""
        log_event(None, "allow-on-error", f"{type(e).__name__}{detail}")
        allow()
