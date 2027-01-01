# OpenCode

OpenCode-specific pieces of the same agent setup as `../../../.claude` and `../../../.codex`.

This is the Windows set for OpenCode V2. The files that both systems share are in `../../../.config/opencode`.

## What's here

- `agents/` — native V2 subagent definitions (`~/.config/opencode/agents/*.md`).
  OpenCode's `mode: subagent` frontmatter, invoked through the `subagent` tool.
- `skills/` — **overrides only**. OpenCode reads skills directly from
  `~/.claude/skills/*/SKILL.md` (a Claude-compatible discovery path — see
  [OpenCode's skills docs](https://opencode.ai/docs/skills/)), so most of
  `../../../.claude/skills` needs no copy here at all. The two files under this
  `skills/` directory exist because their *content* differs from the Claude
  Code version — model names, the delegation tool, turn-budget mechanics —
  and a local `~/.config/opencode/skills/<name>/SKILL.md` shadows the shared
  Claude one for OpenCode sessions.
- `plugins/claude-hooks.js` — OpenCode's plugin-hook equivalent of five
  Claude Code hooks under `../../../.claude/hooks`: the
  orchestration gate, subagent-run logging, config-protection,
  docs-drift-reminder, and mcp-health-check, all in one file (OpenCode plugins
  are `tool.execute.before`/`tool.execute.after` handlers, not separate
  per-event scripts). Drop it into `~/.config/opencode/plugins/` — files there
  load automatically at startup, no config entry needed.
  **V2 caveat:** this file still returns the V1 hook-map shape; OpenCode V2 does
  not register those hooks until it is ported to `Plugin.define` + `ctx.tool.hook`.
  The native V2 `agents/` migration does not port the plugin.
- `tools/` — read-only reporting scripts (`agent-stats.py`, `context-budget.py`),
  mirroring `../../../.claude/tools`, and `pr-review.py` with its tests (see
  [PR review](#pr-review) below). `pr-review.py` is not read-only: with `--post` it
  writes comments and reviews to GitHub, and with `--merge` it can merge the PR.
- `review/` — the review instructions (`pr-review-instructions.md`) and the system
  prompt of the `pr-reviewer` agent (`pr-reviewer.md`) that `pr-review.py` uses.

## What's *not* here, on purpose

`opencode.jsonc` (provider wiring, model routing, permissions) is not copied —
it holds provider wiring and model choices, which differ between setups and don't
transfer as-is. The pieces that matter for orchestration are these two
`opencode.jsonc` blocks; adapt the model names to your own provider setup:

```jsonc
{
  // Curated skill visibility and V1-compatible external-directory confirmation.
  "permissions": [
    { "action": "skill", "resource": "*", "effect": "deny" },
    { "action": "skill", "resource": "airflow", "effect": "allow" },
    { "action": "skill", "resource": "appsec-review", "effect": "allow" },
    { "action": "skill", "resource": "code-review", "effect": "allow" },
    { "action": "skill", "resource": "code-style", "effect": "allow" },
    { "action": "skill", "resource": "code-tier-assessment", "effect": "allow" },
    { "action": "skill", "resource": "coding-task-planner", "effect": "allow" },
    { "action": "skill", "resource": "debugging", "effect": "allow" },
    { "action": "skill", "resource": "docker", "effect": "allow" },
    { "action": "skill", "resource": "git", "effect": "allow" },
    { "action": "skill", "resource": "godot", "effect": "allow" },
    { "action": "skill", "resource": "grilling", "effect": "allow" },
    { "action": "skill", "resource": "infra", "effect": "allow" },
    { "action": "skill", "resource": "python", "effect": "allow" },
    { "action": "skill", "resource": "seo", "effect": "allow" },
    { "action": "skill", "resource": "sql", "effect": "allow" },
    { "action": "skill", "resource": "sql-review", "effect": "allow" },
    { "action": "skill", "resource": "stop-slop", "effect": "allow" },
    { "action": "skill", "resource": "task-orchestration", "effect": "allow" },
    { "action": "external_directory", "resource": "*", "effect": "ask" }
  ],
  "command": {
    "agent-stats": { "template": "Запусти `python3 ~/.config/opencode/tools/agent-stats.py $ARGUMENTS` и покажи вывод как есть. ..." },
    "context-budget": { "template": "Запусти `python3 ~/.config/opencode/tools/context-budget.py $ARGUMENTS` и покажи вывод как есть. ..." }
  }
}
```

`plugins/claude-hooks.js` reads `OPENCODE_TRINO_GUARDRAIL_PROJECT_ROOT` from
the environment (same convention as `../../../macos/.claude/hooks/trino-guardrail.py`'s
`TRINO_GUARDRAIL_PROJECT_ROOT`) — set it to your own project checkout, or
leave it unset to deny Trino MCP calls everywhere.

## PR review

`tools/pr-review.py` reviews a GitHub pull request with a model run through
`opencode` and, on request, posts the result. Settings come from the environment:

- `PR_REVIEW_BOT_LOGIN` (required) — the `gh` account the script writes as. The
  script stops with exit code 2 if that account differs from the identity `gh` reports.
- `PR_REVIEW_GH_CONFIG_DIR` (optional) — the `gh` config directory the script uses
  (default `~/.config/gh-codex-bot`; `~` is expanded, a relative path stops the script
  with exit code 2). The script ignores the ambient `GH_CONFIG_DIR`
  and drops `GH_TOKEN`, `GITHUB_TOKEN` and the enterprise token variables.
- `OPENROUTER_API_KEY` (required) — passed to the model process.
- `PR_REVIEW_PERSONA_MARKERS` (optional) — path to a private file with one regular
  expression per line, UTF-8; each line is compiled on its own, matches ignore case and
  white space around a line is stripped. A model answer that matches one is rejected. If the
  variable is unset, the check is skipped, a note goes to stderr and a warning goes to
  `warnings` in the JSON summary. If the variable is set but empty, or the file is
  missing, is a directory, is empty, is not UTF-8 or has a line that is not a valid
  regular expression, the script stops with exit code 2 before any `gh` call. A user
  with a persona must set this variable. Keep the file out of the repository.

The script builds the run config from your `opencode.jsonc` (default
`opencode.jsonc` in the parent directory of `tools/`, so `.config/opencode/opencode.jsonc`
in this layout; override with `--opencode-config`), which must define a `pr-reviewer`
agent. The script does not check the OpenRouter routing block; add it so requests keep the
no-training, zero-retention routing. Add blocks like these to your own file; the
`prompt` path must be absolute. This standalone pipeline still reads and generates the
legacy V1 `agent`/`permission` shape; native V2 `agents` are separate from it:

```jsonc
"pr-reviewer": {
  "mode": "primary",
  "model": "openrouter/deepseek/deepseek-v4.1-flash-1017",
  "steps": 50, // keep in sync with the step count named in review/pr-reviewer.md
  "prompt": "{file:/absolute/path/to/review/pr-reviewer.md}",
  "permission": {
    "*": "deny",
    "read": "allow",
    "grep": "allow",
    "glob": "allow",
    "external_directory": {"*": "deny"}
  }
}
```

```jsonc
"provider": {
  "openrouter": {
    "options": {
      "extraBody": {"provider": {"zdr": true, "data_collection": "deny"}}
    }
  }
}
```

Without `--post` the script only prints the verdict. Tests: `python3 tools/test_pr_review.py`
(seven tests that read the real `opencode.jsonc` are skipped when it is absent; they pin
the model slug above and the `zdr` and `data_collection` routing values, so change
them together with the config).

## Known gaps

`skills/task-orchestration/SKILL.md`'s own **OpenCode-specific notes** section
lists what's unverified in this setup: whether the `subagent` tool accepts a
per-call model override, whether a finished subagent session can be resumed,
and whether the local `skills/` override actually takes precedence over the
shared `~/.claude/skills` copy when names collide (OpenCode's docs describe
the scan order but not collision handling explicitly).
