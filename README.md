# agent_T1000

This repository holds the agent configuration for four coding-agent harnesses. It has instructions, subagents, skills, and orchestration hooks. The owner keeps the four sets in sync by hand.

The setup runs on two systems, macOS and Windows. Most files are the same on both. The files that differ are in `macos/` and `windows/`.

Each harness directory has the same name as the directory that its harness reads. A file here maps to one path under `$HOME`. The directories inside `macos/` and `windows/` follow the same rule.

| Directory here | Harness | Real location | Contents |
|---|---|---|---|
| [`.claude/`](.claude/) | Claude Code | `~/.claude` | `CLAUDE.md`, `agents/`, `skills/`, `commands/`, `hooks/`, `tools/`, `docs/` |
| [`.codex/`](.codex/) | Codex | `~/.codex` | `AGENTS.md`, `agents/*.toml`, `skills/`, `hooks/`, `tests/` |
| [`.config/opencode/`](.config/opencode/) | OpenCode | `~/.config/opencode` | `lib/`, `review/`, `tools/`. The agents, the plugins, and the skill overrides are in `macos/` and `windows/` |
| [`.dsh/`](.dsh/) | DeepSeek Harness (DSH) | `~/.dsh` | `AGENTS.md`, `skills-local/` |

Read the OpenCode README for [macOS](macos/.config/opencode/README.md) or [Windows](windows/.config/opencode/README.md), and [`.dsh/README.md`](.dsh/README.md). They list what each harness does not get, and why.

## Files for macOS and Windows

A file is either shared or separate. A shared file has one copy in a harness directory. A separate file is in `macos/`, in `windows/`, or in both, and never in a harness directory.

| Files | macOS | Windows |
|---|---|---|
| `.claude/settings.json` | Has the Trino hook | No Trino hook. The graphify hook also runs for `PowerShell` |
| `.claude/hooks/dsh-hooks.json` | `sh` commands | PowerShell commands |
| `.claude/hooks/trino-guardrail.py`, the `trino-execution` skill | Yes | No |
| The `reviewer` agent and the `sql`, `sql-review`, `code-review` skills (Claude Code and Codex) | For Trino and Iceberg | For any SQL database |
| `.codex/hooks.json` | Paths from `$HOME`. Not tested | Absolute paths with the placeholder `USER` |
| `.config/opencode/` agents, plugins, skills, `tools/context-budget.py` | OpenCode V1, directory `agent/`. Also `lib/posix-realpath.mjs` and `tests/` | OpenCode V2, directory `agents/`. Also `AGENTS.md`, which OpenCode reads instead of `.claude/CLAUDE.md` |

When you change a separate file, check whether the other system needs the same change.

## Installation

WARNING: These commands overwrite files with the same names, `settings.json` included. Make a backup of `~/.claude`, `~/.codex`, `~/.config/opencode`, and `~/.dsh` first.

Run the commands in the root of this repository. The shared files go first. The files for your system go second.

macOS:

```sh
for d in .claude .codex .config .dsh; do mkdir -p ~/"$d" && cp -R "$d/." ~/"$d/"; done
cp -R macos/. ~/
```

Windows (PowerShell):

```powershell
foreach ($d in '.claude', '.codex', '.config', '.dsh') { New-Item -ItemType Directory -Force "$HOME\$d" | Out-Null; Copy-Item "$d\*" "$HOME\$d" -Recurse -Force }
Copy-Item windows\* "$HOME" -Recurse -Force
```

Then do these steps:

1. Replace `USER` in `~/.claude/hooks/dsh-hooks.json`. On Windows, also replace it in `~/.codex/hooks.json` and `~/.config/opencode/AGENTS.md`.
2. Create `~/.claude/persona.md` from `~/.claude/persona.example.md`.
3. If you use DSH, restore the personal text in `~/.dsh/AGENTS.md`, because the copy replaced this file. On macOS, close the DSH app and run `uv run ~/.claude/tools/gen_dsh.py --write`. On Windows the generator does not work. Take the file from your backup.
4. In Codex, approve the hooks. Codex does not run a hook before you trust it.

## Why there are separate copies

The harnesses use different file formats. Each tool has its own rules for agents, skills, and hooks. For this reason the repository keeps separate copies of the orchestration rules. These rules are the `task-orchestration` skill, the executor tiers, and the completion gate.

When one copy changes, update the other copies by hand. The copies can differ. Do not assume that they are identical. The script `.claude/tools/harness-check.py` reports some of the differences.

## What is not in this repository

- Persona and tone. The persona file is personal. Copy [`.claude/persona.example.md`](.claude/persona.example.md) to `~/.claude/persona.md` and edit the copy.
- Provider and model settings. These are `opencode.jsonc`, the Codex `config.toml`, and the DSH `cordis.patch.yml`.
- Credentials, session history, and memory.
- Values that belong to one machine. A placeholder or an environment variable replaces each of them. Search for `USER` in `macos/` and `windows/`. Search for `TRINO_GUARDRAIL_PROJECT_ROOT` in `macos/.claude/hooks/trino-guardrail.py`.
- Skills from other authors or from a harness bundle. The repository has only the skills that the owner wrote for this setup.

## Personal files in each harness

Personal instructions stay in a local file. Each tool loads that file in a different way, because the tools have no shared include method.

| Tool | Method | Notes |
|---|---|---|
| Claude Code | Put a line `@path/to/file` in `CLAUDE.md`. The tool expands it at launch. | Relative paths, absolute paths, and `~` are allowed. The limit is four nested imports. A path in backticks is not imported. |
| OpenCode | Add the path to the `instructions` array in `opencode.jsonc`. | The tool does not expand `@file` in `AGENTS.md` or `CLAUDE.md`. Use an absolute path. The docs do not confirm `~` in `instructions`. |
| Codex | None. | The Codex docs describe no include syntax. Codex does not get the personal file. |
| DSH | None. | DSH does not expand `@path`. The script `.claude/tools/gen_dsh.py` writes `~/.dsh/AGENTS.md` with the imported text inside. |

Sources: the memory docs of Claude Code, the rules page of OpenCode, and the `AGENTS.md` guide of Codex. The author read them on 2026-10-02. The author did not verify one point by running the tools. The point is whether the OpenCode permission `external_directory` affects an `instructions` path outside the project.

## Guard against personal text

The script `.claude/tools/persona-guard.py` refuses a push that contains the personal text. The hook `.claude/tools/githooks/pre-push` runs it. The guard needs the files `~/.claude/persona.md` and `~/.claude/persona-markers.txt`. Both files are in `.gitignore`.
