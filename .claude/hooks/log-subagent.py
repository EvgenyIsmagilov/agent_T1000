#!/usr/bin/env python3
"""SubagentStop hook: one JSONL line per finished subagent run.

Answers what the orchestration skill currently cannot answer after the fact:
which agents ran, how they ended, and what they cost in turns and tokens.

Logs metadata only — never the report text — so nothing sensitive lands in the
log. Fails open on any error: observability must never break a run.
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict

# Row format generation, stamped on every entry so analysis never has to
# infer it from which fields happen to be missing.
#   1 — before the agent-transcript fix: no `model`, no contract validation,
#       and turns/tokens that may describe the parent session, not the run.
#   2 — contract validation and `model`, but unstamped.
#   3 — stamped, `hook_event`, `verdict_status`, non-subagent events skipped.
#   4 — brief identity: `slice_id`, `tier`, `previous_failure_class`.
#   5 — turns/tokens deduplicated by `message.id` (a transcript writes one
#       model message as several records — thinking/text/tool_use — each
#       carrying the same id and usage); rows below 5 double-count both by
#       roughly the number of content blocks per turn.
#   6 — report read from the SubagentHandback tool call in the transcript
#       (`report_source`); the pre-handback stop event is skipped.
#   7 — brief metrics: `divisible`, `volume_files`, `volume_lines`.
SCHEMA = 7

DEFAULT_LOG = Path.home() / ".claude" / "logs" / "subagent-runs.jsonl"
DEFAULT_SKIPPED_LOG = Path.home() / ".claude" / "logs" / "subagent-runs-skipped.jsonl"

HEADING_RE = re.compile(r"^ {0,3}###\s+(.+?)\s*$")

# Shared with require-orchestration.py — see brief_fields.py for why this
# lives in its own module rather than being duplicated or imported directly
# from this hyphenated filename. A missing module (e.g. a copy of this hook
# without it) must not lose the run's log row — it only loses the brief
# fields, which brief_identity() below already treats as optional.
sys.path.insert(0, str(Path(__file__).parent))
try:
    from brief_fields import BRIEF_RE, METRIC_RE, strip_fences  # noqa: E402
except ImportError:
    BRIEF_RE = dict.fromkeys(("slice_id", "tier", "previous_failure_class"))
    METRIC_RE = dict.fromkeys(("divisible", "volume"))
    strip_fences = None


class RoleContract(TypedDict, total=False):
    heading: str
    statuses: tuple[str, ...]
    required: tuple[str, ...]
    conditional: dict[str, tuple[str, ...]]
    style: str


# Small, explicit mirror of the role contracts in ~/.claude/agents/*.md.
# Unknown and built-in agents are deliberately exempt: their reports have no
# custom schema to validate.
ROLE_CONTRACTS: dict[str, RoleContract] = {
    "web-researcher": {
        "heading": "result",
        "statuses": ("DONE", "PARTIAL", "BLOCKED"),
        "required": ("result", "answer", "sources"),
    },
    "bulk-reader": {
        "heading": "result",
        "statuses": ("DONE", "PARTIAL", "BLOCKED"),
        "required": ("result", "answer", "read"),
    },
    "docs-researcher": {
        "heading": "result",
        "statuses": ("DONE", "PARTIAL", "BLOCKED"),
        "required": ("result", "answer", "findings", "recommended action", "sources"),
    },
    "code-writer-t1": {
        "heading": "result",
        "statuses": ("DONE", "PARTIAL", "BLOCKED"),
        "required": ("result", "changes", "verification"),
    },
    "code-writer-t2": {
        "heading": "result",
        "statuses": ("DONE", "PARTIAL", "BLOCKED"),
        "required": ("result", "changes", "verification"),
    },
    "code-writer-t3": {
        "heading": "result",
        "statuses": ("DONE", "PARTIAL", "BLOCKED"),
        "required": ("result", "changes", "verification"),
    },
    "bug-investigator": {
        "heading": "result",
        "statuses": ("CONFIRMED", "PROBABLE", "INCONCLUSIVE", "BLOCKED"),
        "required": ("result", "root cause", "evidence", "fix direction", "verification"),
    },
    "test-runner": {
        "heading": "result",
        "statuses": ("PASS", "FAIL", "PARTIAL", "BLOCKED"),
        "required": ("result", "checks", "next action"),
        "conditional": {"FAIL": ("failures",), "PARTIAL": ("failures",)},
    },
    "reviewer": {
        "heading": "verdict",
        "statuses": ("APPROVE", "REQUEST_CHANGES", "BLOCKED"),
        "required": ("verdict", "findings", "final assessment"),
    },
    "planner": {
        "heading": "result",
        "statuses": ("DONE", "PARTIAL", "BLOCKED"),
        "required": ("result", "approach", "slices", "risks", "acceptance criteria"),
    },
    # Not a `### heading` contract: the reply is three labeled lines, the
    # first of which is `Verdict: <status> - one sentence.` with nothing
    # before it. See ~/.claude/agents/finding-verifier.md.
    "finding-verifier": {
        "style": "line",
        "statuses": ("HOLDS", "REFUTED", "UNDETERMINED"),
        "required": ("checked", "result"),
    },
}

LINE_LABEL_RE = re.compile(r"^(verdict|checked|result):\s*(.*)$", re.IGNORECASE)


def log_path():
    return Path(os.environ.get("CLAUDE_SUBAGENT_LOG", DEFAULT_LOG))


def skipped_log_path():
    return Path(os.environ.get("CLAUDE_SUBAGENT_SKIPPED_LOG", DEFAULT_SKIPPED_LOG))


def skip_reason(data):
    """Why this event is not a subagent run, or None when it is one.

    The hook is registered for `SubagentStop` only, yet it also receives
    events fired at the end of a main-agent turn: no agent type, no agent
    transcript, no model, no turns, no tokens. Logged as runs they are
    indistinguishable from a subagent that cost nothing, and they poison
    every denominator built on the file. Identity is the test, not the
    event name, which these payloads do not reliably carry.
    """
    if not (data.get("agent_type") or "").strip():
        return "no_agent_type"
    path = data.get("agent_transcript_path")
    if not path or not Path(path).is_file():
        return "no_agent_transcript"
    return None


def log_skipped(data, reason):
    """Keep skipped events visible, so a payload change cannot silently
    drop real runs. Metadata only, same as the main log."""
    report = data.get("last_assistant_message")
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "session_id": data.get("session_id"),
        "hook_event": data.get("hook_event_name"),
        "schema": SCHEMA,
        "agent_type": data.get("agent_type"),
        "reason": reason,
        "agent_id": agent_id(data),
        "slice_id": brief_identity(data.get("agent_transcript_path"))["slice_id"],
        "report_chars": len(report) if isinstance(report, str) else 0,
        "cwd": data.get("cwd"),
    }
    path = skipped_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def effort_level(effort):
    """`effort` arrives as {"level": "max"} — keep the column scalar."""
    if isinstance(effort, dict):
        return effort.get("level")
    return effort


def first_user_text(path) -> str:
    """The delegation prompt, which the subagent transcript opens with."""
    with Path(path).open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            message = rec.get("message")
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(
                    block.get("text", "")
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            return ""
    return ""


def brief_identity(path) -> dict:
    """Which slice this run belongs to, read from the brief it was given.

    Rows are otherwise anonymous: nothing ties an implementer run to the
    test run and the review of the same slice, so no metric can ask whether
    a slice passed on the first attempt. The orchestration skill has the
    orchestrator name the slice in the brief; the prompt is preserved in
    the transcript, so reading it here costs the orchestrator nothing and
    cannot be skewed by what an agent says about itself afterwards.

    `tier` is the tier the brief asked for. Compared against `model` it
    shows whether the call actually used the tier that was routed.
    """
    identity = dict.fromkeys(BRIEF_RE)
    identity.update(divisible=None, volume_files=None, volume_lines=None)
    if not path or not Path(path).is_file():
        return identity
    prompt = first_user_text(path)
    for name, pattern in BRIEF_RE.items():
        if pattern is None:  # brief_fields.py missing — see the import above
            continue
        match = pattern.search(prompt)
        if match:
            identity[name] = match.group(1)
    unfenced = strip_fences(prompt) if strip_fences else ""
    if METRIC_RE["divisible"]:
        match = METRIC_RE["divisible"].search(unfenced)
        if match:
            identity["divisible"] = match.group(1).lower()
    if METRIC_RE["volume"]:
        match = METRIC_RE["volume"].search(unfenced)
        if match:
            identity["volume_files"], identity["volume_lines"] = (
                int(re.sub(r"\D", "", g)) for g in match.groups()
            )
    return identity


def agent_id(data):
    """Stable id of this run, and the way back to its transcript.

    The transcript is named `agent-<id>.jsonl`, so the path carries the id
    the payload does not reliably provide. Without it rows are anonymous:
    they cannot be deduplicated, and nothing can be re-checked against the
    transcript afterwards. Schema 1 logged it; schema 2 dropped it.
    """
    path = data.get("agent_transcript_path")
    if path:
        stem = Path(path).stem
        return stem[len("agent-"):] if stem.startswith("agent-") else stem
    return data.get("agent_id")


def verdict_status(contract_status: str, verdict: str | None) -> str:
    """Whether the run's outcome is known, as one self-describing column.

    `verdict: null` alone is ambiguous: a built-in agent has no report
    contract and never yields one, while a contract-bearing agent yielding
    none means the outcome was lost. Any metric built on outcomes has to
    tell those apart, and should not have to rederive the rule.
    """
    if verdict is not None:
        return "captured"
    if contract_status == "exempt":
        return "not_applicable"
    return "lost"


def report_metadata_status(report_present: bool, report: object) -> str:
    """Classify payload availability without treating falsey values alike."""
    if not report_present or report is None or not isinstance(report, str):
        return "unavailable"
    if not report.strip():
        return "empty"
    return "present"


def structural_text(line: str) -> str | None:
    """Strip only Markdown's permitted 0-3 leading spaces."""
    prefix = line[:len(line) - len(line.lstrip(" \t"))]
    if "\t" in prefix or len(prefix) > 3:
        return None
    return line[len(prefix):]


def fence_marker(line: str) -> tuple[str, int] | None:
    """Opening fence marker, preserving its delimiter character and length."""
    stripped = structural_text(line)
    if not stripped or stripped[0] not in "`~":
        return None
    marker = stripped[0]
    length = len(stripped) - len(stripped.lstrip(marker))
    return (marker, length) if length >= 3 else None


def next_fence(
    line: str, fence: tuple[str, int] | None
) -> tuple[tuple[str, int] | None, bool]:
    """Advance a fenced block; closing must match its marker and length."""
    if fence is None:
        opener = fence_marker(line)
        return opener, opener is not None
    marker, length = fence
    stripped = structural_text(line)
    if stripped is None:
        return fence, False
    run = len(stripped) - len(stripped.lstrip(marker))
    if run >= length and not stripped[run:].strip():
        return None, True
    return fence, False


def visible_lines(report: str) -> list[tuple[int, str]]:
    """Lines outside Markdown fences and block quotes, with their positions."""
    fence = None
    lines = []
    for index, line in enumerate(report.splitlines()):
        stripped = line.lstrip()
        fence, boundary = next_fence(line, fence)
        if boundary or fence is not None:
            continue
        if stripped.startswith(">"):
            continue
        lines.append((index, line))
    return lines


def sections(report: str) -> dict[str, bool]:
    """Return headings outside fences/quotes and whether each has content."""
    found = {}
    current = None
    fence = None
    for line in report.splitlines():
        stripped = line.lstrip()
        fence, boundary = next_fence(line, fence)
        if boundary:
            continue
        if fence is not None:
            if current and stripped:
                found[current] = True
            continue
        if stripped.startswith(">"):
            if current and stripped:
                found[current] = True
            continue
        match = HEADING_RE.match(line)
        if match:
            current = match.group(1).strip().lower().rstrip(":")
            found[current] = False
            continue
        if current and stripped:
            found[current] = True
    return found


def validate_line_report(contract: RoleContract, report: str) -> tuple[str | None, list[str]]:
    """Validate a labeled-line contract (no `### heading`), e.g. finding-verifier.

    The first visible line must be `Verdict: <status> ...` with nothing
    before it; the remaining required labels must each appear with content.
    """
    lines = visible_lines(report)
    reasons: list[str] = []
    meaningful = [(index, line) for index, line in lines if line.strip()]
    if not meaningful:
        return None, ["no_visible_report"]

    statuses = "|".join(contract["statuses"])
    verdict = None
    start = None
    found_labels: dict[str, bool] = {}
    for position, (_, line) in enumerate(meaningful):
        text = structural_text(line) or ""
        match = LINE_LABEL_RE.match(text)
        if not match:
            continue
        label = match.group(1).lower()
        found_labels[label] = bool(match.group(2).strip())
        if label == "verdict" and start is None:
            status_match = re.match(r"^(" + statuses + r")\b", match.group(2), re.IGNORECASE)
            if status_match:
                start = position
                verdict = status_match.group(1).upper()

    if start is None:
        reasons.append("missing_verdict")
    elif start > 0:
        reasons.append("preamble_before_verdict")

    for label in contract["required"]:
        if label not in found_labels:
            reasons.append("missing_section:" + label)
        elif not found_labels[label]:
            reasons.append("empty_section:" + label)

    return verdict, reasons[:8]


def validate_report(
    agent_type: str | None, report_present: bool, report: object
) -> tuple[str | None, str, str, list[str]]:
    """Pure, structural validation; report content is never retained or logged."""
    metadata = report_metadata_status(report_present, report)
    contract = ROLE_CONTRACTS.get(agent_type)
    if contract is None:
        return None, metadata, "exempt", []
    if metadata == "unavailable":
        if not report_present:
            reason = "report_missing"
        elif report is None:
            reason = "report_null"
        else:
            reason = "report_nonstring"
        return None, metadata, "unavailable", [reason]
    if metadata == "empty":
        return None, metadata, "invalid", ["report_empty"]
    assert isinstance(report, str)

    if contract.get("style") == "line":
        verdict, reasons = validate_line_report(contract, report)
        return verdict, metadata, "valid" if not reasons else "invalid", reasons

    lines = visible_lines(report)
    reasons = []
    if not lines:
        return None, metadata, "invalid", ["no_visible_report"]
    meaningful = [(index, line) for index, line in lines if line.strip()]

    # Extracting the verdict and judging the contract are separate questions.
    # Agents routinely open with a line of preamble before the required
    # heading; that is a contract violation, but the verdict sitting right
    # under the heading is still good data and must not be discarded with it.
    # So locate the heading anywhere in the report and record where it was
    # found as its own reason.
    heading = contract["heading"]
    start = None
    for position, (_, line) in enumerate(meaningful):
        match = HEADING_RE.match(line)
        if match and match.group(1).strip().lower().rstrip(":") == heading:
            start = position
            break

    verdict = None
    if start is None:
        reasons.append("missing_" + heading)
    else:
        if start > 0:
            reasons.append("preamble_before_" + heading)
        if len(meaningful) > start + 1:
            status_line = structural_text(meaningful[start + 1][1]) or ""
            statuses = "|".join(contract["statuses"])
            match = re.match(r"^`?(" + statuses + r")`?(?=\s|—|-|$)", status_line)
            if match:
                verdict = match.group(1)
            else:
                # Реальные отчёты пишут `DONE`: / DONE: / **DONE** —. Вердикт
                # берём, но отступление от контракта остаётся в причинах.
                relaxed = re.match(
                    r"^(?:\*\*)?`?(" + statuses + r")`?(?:\*\*)?(?=[\s—\-:.,;]|$)",
                    status_line,
                )
                if relaxed:
                    verdict = relaxed.group(1)
                    reasons.append("nonstandard_status_line")
        if verdict is None:
            reasons.append("missing_or_invalid_status")

    found = sections(report)
    required = list(contract["required"])
    if verdict:
        required.extend(contract.get("conditional", {}).get(verdict, ()))
    for heading in required:
        if heading not in found:
            reasons.append("missing_section:" + heading.replace(" ", "_"))
        elif not found[heading]:
            reasons.append("empty_section:" + heading.replace(" ", "_"))
    reasons = reasons[:8]
    return verdict, metadata, "valid" if not reasons else "invalid", reasons


def transcript_stats_with_retry(path: str | None, attempts: int = 6, delay: float = 0.1) -> dict:
    """Read the transcript, waiting for its final turn to be flushed.

    The hook fires before the subagent's last turn reaches the file, so a
    first read typically ends on `tool_use` and misses the closing message.
    Retry only while that tell-tale is there: normally one extra read, at
    most ~0.5s, well inside the hook's 10s timeout. The same goes for the
    handback record: while the protocol is active and no handback is found
    yet, it may simply not be flushed.
    """
    stats = transcript_stats(path)
    for _ in range(attempts - 1):
        if stats.get("handback") is not None:
            break
        if stats.get("stop_reason") != "tool_use" and not stats.get("handback_protocol"):
            break
        time.sleep(delay)
        stats = transcript_stats(path)
    return stats


def note_handback(rec: dict, message: dict, stats: dict) -> None:
    """Record the handback reminder and the last SubagentHandback message."""
    if rec.get("type") not in ("user", "assistant"):
        return  # api-request-blob and similar replay earlier messages
    content = message.get("content")
    if message.get("role") == "user" and not (
        isinstance(content, list)
        and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    ):
        # A new instruction: the handback belongs to an earlier run.
        stats["handback"] = None
    if message.get("role") == "user" and rec.get("isMeta"):
        blocks = content if isinstance(content, list) else []
        text = content if isinstance(content, str) else "".join(
            b.get("text", "") for b in blocks
            if isinstance(b, dict) and isinstance(b.get("text"), str)
        )
        if "SubagentHandback" in text:
            stats["handback_protocol"] = True
    elif message.get("role") == "assistant" and isinstance(content, list):
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") == "SubagentHandback"
                and isinstance(block.get("input"), dict)
                and isinstance(block["input"].get("message"), str)
            ):
                stats["handback"] = block["input"]["message"]


def transcript_stats(path):
    """Turns, token totals, and wall time from the subagent's own transcript.

    Must be fed `agent_transcript_path`, not `transcript_path`: the latter is
    the parent session's transcript, and using it reports the whole session's
    cost as if the subagent had spent it. When the path is missing, report
    nulls rather than zeros — "not measured" is not "cost nothing".
    """
    stats = {
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_tokens": 0,
        "cache_read_tokens": 0,
        "duration_s": None,
        # From the transcript, not the payload: the event carries no model and
        # no stop_reason. `max_tokens` here means the agent was cut off.
        "model": None,
        "stop_reason": None,
        # Report delivered via the SubagentHandback tool (Claude Code 2.1.310+):
        # last such tool_use message, and whether the harness reminder about it
        # is in the transcript (a meta user record, not the delegation brief).
        "handback": None,
        "handback_protocol": False,
    }
    if not path or not Path(path).is_file():
        return dict.fromkeys(stats, None)

    first = last = None
    # A transcript writes one model turn as several records — thinking,
    # text, tool_use — each carrying the same `message.id` and the same
    # `usage` (the running total at that point in the turn). Summing every
    # record inflates turns and tokens by roughly the number of blocks per
    # turn, so usage is kept per id and only the last record for that id is
    # counted. Records without an id (older transcripts) count individually,
    # same as before.
    # A handback belongs to this run until a new instruction (a user record
    # without tool_result) arrives: a continued agent (SendMessage) appends to
    # the same file. Text after the handback's tool_result (CLI 2.1.284) is fine.
    usage_by_id: dict[str, dict] = {}
    unnamed_usages: list[dict] = []
    with Path(path).open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            ts = rec.get("timestamp")
            if ts:
                first = first or ts
                last = ts
            message = rec.get("message")
            if isinstance(message, dict):
                note_handback(rec, message, stats)
            usage = message.get("usage") if isinstance(message, dict) else None
            if not usage:
                continue
            # Last record overall wins: that is the model that produced the
            # report and the reason the agent actually stopped. Except
            # "<synthetic>", which the transcript uses for API-error records
            # (with zero usage) — that is never a real model, so it must not
            # overwrite the actual one from an earlier turn.
            model = message.get("model")
            if model and model != "<synthetic>":
                stats["model"] = model
            stats["stop_reason"] = message.get("stop_reason") or stats["stop_reason"]
            msg_id = message.get("id")
            if msg_id:
                usage_by_id[msg_id] = usage  # later record for the same id wins
            else:
                unnamed_usages.append(usage)

    stats["turns"] = len(usage_by_id) + len(unnamed_usages)
    for usage in (*usage_by_id.values(), *unnamed_usages):
        stats["input_tokens"] += usage.get("input_tokens", 0)
        stats["output_tokens"] += usage.get("output_tokens", 0)
        stats["cache_creation_tokens"] += usage.get("cache_creation_input_tokens", 0)
        stats["cache_read_tokens"] += usage.get("cache_read_input_tokens", 0)

    if first and last:
        try:
            t0 = datetime.fromisoformat(first.replace("Z", "+00:00"))
            t1 = datetime.fromisoformat(last.replace("Z", "+00:00"))
            stats["duration_s"] = round((t1 - t0).total_seconds(), 1)
        except ValueError:
            pass
    return stats


def main():
    data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if data.get("hook_event_name") not in (None, "SubagentStop"):
        return

    reason = skip_reason(data)
    if reason:
        log_skipped(data, reason)
        return

    stats = transcript_stats_with_retry(data.get("agent_transcript_path"))
    handback = stats.pop("handback")
    protocol = stats.pop("handback_protocol")
    if handback is not None:
        report_source, report = "handback", handback
    elif "last_assistant_message" in data:
        if protocol:
            # Pre-handback stop: the run row is written by the later event.
            log_skipped(data, "awaiting_handback")
            return
        report_source, report = "last_assistant_message", data["last_assistant_message"]
    else:
        report_source, report = "none", None
    verdict, metadata, contract_status, contract_reasons = validate_report(
        data.get("agent_type"), report_source != "none", report
    )

    identity = brief_identity(data.get("agent_transcript_path"))
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "session_id": data.get("session_id"),
        "hook_event": data.get("hook_event_name"),
        "schema": SCHEMA,
        "agent_id": agent_id(data),
        "agent_type": data.get("agent_type"),
        "model": stats.pop("model"),
        "effort": effort_level(data.get("effort")),
        "verdict": verdict,
        "verdict_status": verdict_status(contract_status, verdict),
        "slice_id": identity["slice_id"],
        "tier": identity["tier"],
        "previous_failure_class": identity["previous_failure_class"],
        "divisible": identity["divisible"],
        "volume_files": identity["volume_files"],
        "volume_lines": identity["volume_lines"],
        "report_source": report_source,
        "report_metadata_status": metadata,
        "contract_status": contract_status,
        "contract_reasons": contract_reasons,
        "stop_reason": stats.pop("stop_reason"),
        "report_chars": len(report) if isinstance(report, str) else 0,
        "cwd": data.get("cwd"),
    }
    entry.update(stats)

    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # never let logging affect the subagent's result
    sys.exit(0)
