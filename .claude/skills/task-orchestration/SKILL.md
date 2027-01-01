---
name: task-orchestration
description: orchestrate non-trivial tasks with specialized claude code subagents. use when work needs multiple steps, delegation to subagents, implementation plus verification, independent review, root-cause debugging, external research, or SQL optimization.
---

# Task orchestration

Act as the task owner. Keep requirements, decisions, and the final completion decision in the main context. Delegate only focused work that benefits from isolation or specialization.

## Decide whether to orchestrate

`CLAUDE.md` defines what counts as code and who edits it: only a `code-writer` tier, never you, however small the change. A trivial change goes to `code-writer-t1` with a short brief. Answer read-only questions, research, and document-only work directly or through a researcher.

Use the full workflow below when the task has multiple steps, uncertain behavior, meaningful risk, noisy validation, external research, or requires independent review.

## Delegate narrowly

Give every subagent only:

- the exact objective;
- relevant files, commands, versions, and constraints;
- the names of applicable skills to load (never their pasted content);
- required evidence;
- the expected compact output;
- the condition that ends the subtask.

Do not pass the full conversation, unrelated files, or raw historical logs. Ask for conclusions, evidence, and actionable findings.

Use subagents by role:

- `planner`: read-only implementation plan with slices, risks, and acceptance criteria, for a task whose approach is genuinely open — ahead of writing the brief below;
- `web-researcher`: narrow factual or documentation lookup; if unsure which researcher fits, take this cheaper one;
- `docs-researcher`: ambiguous, version-sensitive, or high-impact research;
- `test-runner`: focused tests, linters, type checks, and build checks;
- `bug-investigator`: root-cause analysis after a non-obvious or repeated failure;
- `code-writer`: focused implementation of a single well-scoped feature slice, fix, or refactor; runs at three tiers (`code-writer-t1/t2/t3`), see **Executor tiers** and the `code-tier-assessment` skill;
- `reviewer`: the single adversarial review gate. It always loads `code-review`, adds `sql-review` and `sql` for meaningful analytical SQL, `appsec-review` for a security-sensitive surface, and `airflow`/`python` where the change needs them — one run, one verdict;
- `finding-verifier`: verify one specific claim (a review finding, a suspected diagnosis) before spending a `code-writer` run on it — read-only, refutation-first, never hunts for other defects;
- `bulk-reader`: read named large files in full on `haiku` and answer one question about them, with line numbers.

The built-in agents cover what these roles do not:

- `Explore`: broad read-only search across the repository when you need the answer, not the files — reach for it before pulling many files into the main context;
- `general-purpose`: only when no specialized role fits.

Do not send a role-specific agent after something `Explore` answers more cheaply, and do not re-read in the main context what a subagent already summarized. Exception: read the exact lines yourself before you edit them or rely on an exact value from a `bulk-reader` report.

Run subagents in parallel only when their work is independent and read-only. Never let parallel workers edit the same files.

## Budgets

Every delegation costs tokens and wall-clock, and every report lands back in your context. Spend deliberately.

### Model and effort

Agents without their own `model` (`general-purpose`, `Explore`, `Plan`) run on `sonnet` at the session's effort. Always pass `model` and `effort` for them, from this table. Take the cheapest row that fits; move up only after a weak result.

| Task | model | effort |
|---|---|---|
| Find files, grep, summarize known files | haiku | low |
| Summarize one area, narrow lookup | haiku | medium |
| Analysis across modules, research synthesis | sonnet | medium |
| Unclear root cause, design choice, security | sonnet | high |

- Agents with their own `model` keep it. Lower it freely; raise it only with a reason. For `code-writer`, pick a tier file instead — see **Executor tiers**.
- `opus` or `fable` is for `reviewer`, `planner`, and `magi-*` only — or when the user asks for it, or approves it after you ask. Ask with the cost: count × model × effort. `reviewer` is pinned to `claude-opus-5-6` and `planner` to `claude-fable-5-2` in their agent files.
- Mapping a codebase is one `Explore` on `haiku` with a precise question, not a crowd of agents.
- Know what the heavy roles cost before reaching for one. `reviewer` runs `claude-opus-5-6` at `xhigh` effort with 120 turns: an adversarial review of a ~150-line change once took 15 minutes (measured on an earlier `opus`). Every slice that changed code still gets one `reviewer` run (Work loop step 10), so on a small diff keep its brief and target narrow instead of skipping it.
- At most 10 subagents in flight at once, and only when each answers a different question. Parallel work multiplies spend immediately and drops several reports into your context at the same moment.
- More than 3 agents at once: first write count × model × effort. Over ~1M tokens in total, ask the user.
- Never pay twice for the same evidence. A check `code-writer` ran and reported does not get rerun by `test-runner`, except the slice's closing check (Work loop step 6), and a file a subagent summarized does not get re-read in the main context, with the `bulk-reader` exception from **Delegate narrowly**.
- Cost and report state are measured, not guessed: `python3 ~/.claude/tools/agent-stats.py` (or `/agent-stats`) distinguishes a valid report, malformed format, and empty or unavailable metadata. A `max_tokens` stop is actual truncation evidence; `maxTurns` is a budget warning only.

### Sessions

<!-- Claude-only: Codex and OpenCode have no start_session tool. Do not mirror this subsection. -->

A session that `mcp__ccd_session__start_session` starts follows the same table as a subagent. The tool can only lower the model: a session without `model` gets the parent's model, and a higher `model` has no effect.

- With `context: "fresh"`, always pass `model` (for example `claude-sonnet-5-5`) and `effort` from the table.
- A `context: "fork"` session always gets the parent's model. Use `fork` only when the task needs that model. Otherwise use `fresh` with a full `background`.
- When an `offer` card gets the answer "New session", the call with `proposal_id` and `prompt` must also carry `model`, because the offer had none.
- `opus` or `fable` for a session needs the same approval as for a subagent: the user's latest message names the family.
- `target: "cloud"` and `preset` ignore `model` or set their own. Name the model you expect in the brief.

`~/.claude/hooks/agent-model-gate.py` denies a `start_session` call that would run on `opus` or `fable` without that approval, whether the model is named or inherited. The hook does not check `effort` or a missing `model` on a cheaper parent.

## Executor tiers

`code-writer` ships as three separate agent files, one per tier — `code-writer-t1`, `code-writer-t2`, `code-writer-t3` — because model, effort, turn budget, and working rules differ between them. Pick the tier file; do not override `model` or `effort` on a `code-writer` call.

Model, effort, target share per tier, and the criteria for each tier live in `code-tier-assessment`; the agent files are the source of truth for the settings.

T2 and T3 work test-first: a failing test, then the smallest code that passes it, one piece of behavior at a time. T1 does not — a red-green cycle on a one-line fix doubles the cost of the cheapest tier for nothing. The rules live in those two agent files; what they must cover comes from the brief's `test_scope`, because an isolated executor cannot ask you mid-run and will stop rather than invent the scope.

Load `code-tier-assessment` before writing the brief and classify the slice against its closed-list criteria; do not eyeball it. Name the tier and, for T1 or T3, the specific box or trigger that put it there, in the brief. A slice with no named trigger for T1 or T3 goes to T2.

## Reading large files

A `PreToolUse` hook denies a `Read` of a whole file over 350 lines (threshold: `CLAUDE_READ_LINE_LIMIT`) in the main context. It allows each `Read` with `offset` or `limit`, and it does not apply to subagents. Do not wait for the refusal:

- if you need an answer from a large file, give `bulk-reader` the paths and one precise question. Its report is a summary by a cheap model: before you edit code or rely on an exact value, read those lines yourself with `offset`/`limit`;
- if you need the exact text, call `Read` with `offset`/`limit` on that region;
- when a brief points at a large file, name the region that matters (`file:line` range, symbol, or function) — subagents have no `Agent` tool and cannot delegate the reading.

## Task brief

Before delegating non-trivial work, compose one structured brief and reuse it for every subagent that needs full context — `code-writer` to implement it, `reviewer` to judge the diff against it instead of guessing intent from the code alone. Act like a lead scoping work for an implementer, not writing the code yourself. Include:

- `goal`: the one-sentence outcome.
- `slice_id`: a short stable name for this slice, reused verbatim in every brief about it — retries, escalations, and the fix brief after review. A hook refuses to spawn `code-writer-t1/t2/t3` or `test-runner` without a `slice_id:` line in the prompt. It is what ties the implementer run, its validation and its review together in the run log; without it a slice's outcome cannot be measured afterwards.
- `tier`: `T1`, `T2`, or `T3`; for `T1` or `T3`, the box or trigger from `code-tier-assessment` that put it there.
- `context`: why, plus constraints that shape the approach.
- `files_to_inspect`: the specific files to read before changing anything. For `T2` and `T3`, add an anchor for each place you already read while you scoped the slice: `file:start-end — symbol — what changes or matters there`. Write only ranges you actually saw; never guess line numbers. If a file changed after you read it (an earlier slice, a fix round), read the range again or give the symbol without line numbers. Anchors are a starting point, not a boundary: the implementer still reads callers, tests, and anything else the change needs.
- `changes`: per file, a `file` and a one-line `action` — what must change, not how.
- `risks`: concrete ways the change could break something else.
- `invariant_paths`: for `T2` and `T3`, every code path and twin implementation (for example a C# copy and a GDScript copy) that holds the invariant this slice touches. Find them by search, not from memory. If there is only one, write `none` and the reason. A hook refuses to spawn `code-writer-t2` or `code-writer-t3` without this line, `data_sample`, `spec_check`, `divisible`, and at least one `fails_when` line.
- `data_sample`: for `T2` and `T3`, the real sample (a file, a record, a query result) that your assumptions about an external data format were checked against. Write `n/a` if the slice reads no external format.
- `spec_check`: for `T2` and `T3`, the ticket or requirement you compared the brief with, and a statement that the brief contradicts neither it nor itself. If there is no ticket, write `none` and the reason.
- `divisible`: for `T2` and `T3`, `yes` or `no`, then the reason. Example: `divisible: no — one parser, every change goes through the same function`. Apply the test in **Slicing multi-file work**. The tier records how difficult the slice is; this field records only whether you can cut it. A hook checks this line for `code-writer-t2/t3`. It refuses the call if the value does not start with `yes` or `no` or has no reason on the same line.
- `volume`: for `T2` and `T3`, the number of files in `changes` and the total line count of the files in `files_to_inspect`. Count the lines with `wc -l`. Example: `volume: 9 files, 4200 lines`. **Slicing multi-file work** tells you what to do with these numbers.
- `test_scope`: for `T2` and `T3`, the public surface the tests must go through, and which of the `risks` above must be covered as failure modes. Both tiers work test-first and will stop rather than guess when the code offers more than one plausible surface, so name it. Breadth is your call, not theirs: happy path plus the named failure modes, not an exhaustive sweep of edge cases. When the project has no test setup, say so here — the implementer will not build one on its own initiative. Omit for `T1`.
- `acceptance_criteria`: how to verify done (build, specific test, observed behavior). A criterion checks behavior on a fixture or a controlled input, not a snapshot of live data. Put each runnable command on its own line. Under it, put a `fails_when:` line with the observable failure signal, for example `fails_when: non-zero exit, or "0 passed", or "no tests ran"`. A criterion with no runnable command gets `fails_when: n/a — <reason>`. For `T2` and `T3`, the hook checks only that at least one `fails_when` line is present, not one per command. If the spec does not decide a criterion and a reasonable reader could pick either answer (for example, whether the ranges `[1,2]` and `[2,3]` merge), do not choose the answer yourself. Put `backstop:` before that criterion and name the open question. Ask the user before you delegate, then replace the tag with the answer and a test that checks it. If the user has not answered, keep the tag: the reviewer marks it `needs decision`, and the final report lists it.

Before handing it off:
- If something needed for the brief is missing (unclear goal, unknown files, no acceptance criteria), ask the user directly instead of guessing.
- If you filled gaps by inference, do not proceed silently. Summarize the assumptions against the structure above, inferred `acceptance_criteria` included, and get the user to confirm before delegating.

When the work comes from a subagent report — a reviewer finding or a `bug-investigator` diagnosis — do not author a fresh brief and do not summarize. For a `T2` or `T3` slice, still copy the slice's `invariant_paths`, `data_sample`, `spec_check`, and `divisible` lines and its `acceptance_criteria` with their `fails_when` lines into it. Forward the report's own section verbatim as the brief, adding only the objective and the files in scope. Carry the reporter's qualifiers with it: severity, confidence, and a diagnosis status of `PROBABLE` or `INCONCLUSIVE`. Never present a hedged diagnosis as established, and do not delegate a fix from an `INCONCLUSIVE` or `BLOCKED` report.

### Isolated slices (optional)

Omit these three fields for an ordinary sequential slice. Add them only when a slice runs in its own worktree:

- `worktree`: the directory the implementer works in. The worktree path — and note that a subagent worktree branches from the **default branch**, not from `HEAD`, so uncommitted work in the main checkout and a previous slice's result are both invisible inside it. Commit the main checkout before launching anything isolated, or the slice starts from a state that does not exist.
- `branch`: the branch that will hold this slice's commits. A branch of its own named from the `slice_id`, because git refuses to check the same branch out in two worktrees at once.
- `merge_gate`: the exact condition that allows this slice to be integrated, when that is more than `acceptance_criteria`. For an isolated slice: its own criteria met, the branch merges without conflict, and the suite passes **after** the merge. A conflict here is not git doing its job — it is proof the slicing was wrong, two slices claimed the same file, and it is classified `slicing`, not `executor`.

Naming `branch` does not by itself let anyone write to it: `code-writer-t1/t2/t3` are all forbidden to commit. Until that changes, fill these three as a record of where the work ran, not as an instruction to an implementer.

## Slicing multi-file work

`code-writer` takes one area at a time. When the change spans several, cut it into slices yourself before delegating:

- one slice = one coherent change with its own acceptance criteria and no file shared with another in-flight slice. If two slices cannot avoid the same file, they are one slice.
- a slice is divisible only if each part of the cut meets three conditions. Each part has its own acceptance criteria. No part shares a file with another part. All paths from `invariant_paths` are in the same part. Never cut across an invariant. Two slices that each change half of one invariant leave the tree broken between them. A small slice with difficult logic is `divisible: no` and stays whole. Its difficulty goes into the tier, not into a cut.
- measure the volume of each `T2` or `T3` slice before you delegate it, and write it in the `volume` line. If a `divisible: yes` slice crosses a threshold, cut it before you delegate it. The thresholds are more than 8 files in `changes` or more than 3000 lines to read. These thresholds are starting values and are not calibrated yet. If the slice is `divisible: no`, do not cut it. Do these steps instead:
  1. Give an anchor in `files_to_inspect` for each place that the slice changes.
  2. If the files to read are over the threshold, send one `Explore` on `haiku` to summarize them first. Put the summary in `context`.
  3. If the approach is open, run `planner` before you write the brief.
- after a `T2` or `T3` run, look for two signs that the slice was too large for one run:
  - the run used more than 80% of its tier's turn budget. Read the turns from `agent-stats.py`. The limits are 64 of 80 at T2 and 88 of 110 at T3.
  - the run returned `PARTIAL` because its budget ran out.
  If the slice needs another attempt after such a run, check `divisible` again before you write the next brief. If it is `yes`, classify the failure as `slicing`. Then recut the slice and reset the attempt counter. Do this at the first failure; do not wait for step 8. If it is `no`, classify the failure by step 8 as usual.
- order slices by dependency: schemas, contracts, and interfaces first; callers after; tests and docs last.
- run at most one `code-writer` at a time — slices are sequential by default. Only read-only work parallelizes: `Explore`, the researchers, `finding-verifier`, and the reviewer judging a diff that has stopped moving.
- validate a slice that changes behavior before starting the next one. Never stack unverified slices.
- write the brief per slice, not per feature. A brief whose `changes` list keeps growing is still too big to hand off.
- if you cannot cut clean slices, the task is not ready to delegate: plan it first with `planner` or the `anthropic-skills:coding-task-planner` skill, or ask the user.

## Work loop

1. Define acceptance criteria and identify material risks. Record `git status --short` as the task baseline; **Working tree at completion** checks the final state against it.
2. Inspect the relevant repository context before researching externally. Before planning anything new, check that it does not already exist. Search by domain concept, not by the wording of the request — the project may call the same thing something else. Delegate a broad search to `Explore`; a targeted grep in the main context is enough when you already know the vocabulary. State where you looked. If the behavior already exists, report that instead of building it.
3. When the task is a reported defect, reproduce it before planning a fix. Delegate to `bug-investigator` — reproduction and root cause come back from the same run, so never split them across two delegations or repeat this work at step 7. Run the check yourself only when it is a single command whose output is short; anything noisier belongs inside the subagent. Three outcomes:
   - reproduced — carry the diagnosis, with its severity and confidence, into the plan and the brief;
   - not reproduced — report that to the user and stop; do not fix a defect you could not observe;
   - cannot be reproduced here (missing environment, production data, cluster access) — say so plainly rather than substituting a weaker check, and ask the user how to proceed.
4. Plan non-trivial work. Spawn `planner` only when the approach is genuinely open: several plausible designs, a schema, data, or migration change, or unclear requirements. For a large new work item run the `anthropic-skills:coding-task-planner` skill instead of `planner`, not before it. Then load the `grilling` skill and let its own test decide: grill the plan when it has open, consequential decisions; when nothing material is open, say so and proceed. Skip it also when the user has already answered the same questions in this session, or asks you to skip.
5. Implement the smallest coherent change: classify it with `code-tier-assessment` and delegate to the tier's `code-writer-t1/t2/t3` agent with the brief above; a trivial slice gets a short brief and goes to `code-writer-t1`. When its report comes back, take a snapshot of the working tree (see **Snapshots**) before anything else touches the tree.
6. Run validation through `test-runner`, forwarding the `Verification` section of the implementer's report as-is — the commands already run with their outcomes, and everything it listed as not verified — and the brief's `acceptance_criteria` with their `fails_when` lines. For a `T2` or `T3` slice, `test-runner` also checks the RED evidence in that section. `test-runner` closes the unverified gaps and always runs the slice's closing check, even when the implementer already ran it and it passed; apart from that closing check, it must not repeat a check that already passed. The check that closes a slice always runs here, never in the main context: a check nobody recorded is a claim rather than a gate, and a slice whose gate left no row behind cannot be judged afterwards. Exploratory checks — a grep, a single targeted test while still deciding what to do — stay wherever they are cheapest. Never run the project's test suite, build, or lint in the main context: a suite you ran yourself is not a gate, and a hook (`orchestration-exit-gate.py`) refuses `git commit`, `git push`, `gh pr create`, the next `code-writer` slice, and the turn's wrap-up while a slice has no `test-runner` row after its last implementer row. Name the slice's `slice_id` in this delegation too: validation is part of the slice's record, and a run without it cannot be attributed to the slice it validated. Around this delegation keep a clean-worktree baseline: before it, record `git status --short` (it lists untracked files too) and the hash `git diff --binary | shasum`; after it, compare both — never pull the diff itself into context. If `test-runner` changed source or repository configuration, block the gate and report the paths — do not auto-revert anything. Any other new path it left, such as a cache or a report, is `junk` for **Working tree at completion**. Pre-existing user changes are baseline and are never reverted.
7. On failure, identify the root cause before fixing. If step 3 already diagnosed this defect, build on that verdict instead of re-running the investigation. Skip `bug-investigator` only when the cause is genuinely one-line and obvious — the fix still goes to a `code-writer`; default to `bug-investigator` otherwise — if you are still deciding whether it counts as obvious, it does not, delegate. Give it the failing command and concise evidence. Never patch just the symptom (suppressing an error, adding a defensive check, retrying) without confirming why the failure actually occurs.
8. From the second failure at the slice's current tier — or the same error twice in a row at that tier — stop editing and run this procedure before anything else:
   1. Record the state: `git status --short` and `git diff --stat`.
   2. Classify the failure. `bug-investigator` returns a root cause only — it never saw the brief and does not know how the work was sliced, so it cannot judge whether the spec is complete or the slice too large. You own the classification; map the diagnosis against your own brief:
      - `executor` — the implementer was not capable enough: raise the tier, attempt spent;
      - `spec` — the brief is incomplete or self-contradictory: return to planning or ask the user, same tier, attempt not spent. This class also applies when each fix makes a new failure appear in a different place: the design is wrong, and a higher tier does not repair a design; If a `planner` plan covers the slice, continue that same planner with `SendMessage` instead of spawning a new one: send it the failure report verbatim and name the files that changed on disk since it planned. Spawn a fresh planner only if the old one no longer appears in `ListAgents` or used more than 20 of its 30 turns, and give it the earlier plan plus the failure report;
      - `env` — flake, broken fixture, missing environment: fix the environment and retry, same tier, attempt not spent;
      - `slicing` — the slice is too large: recut it, same tier, counter reset.
   3. Act on the class. `executor`: keep only the coherent verifiable subset you can name, revert the rest, and raise the tier by one (T1→T2 or T2→T3, never skipping) with a fresh brief plus the handoff block in step 9 — otherwise the next tier builds on the previous one's leftovers. `spec`: return to planning or ask the user. `env`: fix the environment and retry. `slicing`: recut the slice.

   Carry the class into the next brief for that slice as `previous_failure_class`, whichever class it was — the next run is then logged against what it is retrying.

   Raising the tier only cures missing capability. A stronger model or more effort does not repair a contradictory requirement — it invents a confident reading of it.
9. A fresh implementer after a failure gets a fresh brief, never the transcript, plus this handoff block:
   - `previous_tier`: the tier that failed;
   - `previous_failure_class`: the class from step 8;
   - `symptom`: the command and its output, truncated;
   - `tried`: what was changed, with what result;
   - `ruled_out`: hypotheses eliminated, and by what evidence;
   - `diagnosis`: the `bug-investigator` verdict verbatim, with its severity and confidence;
   - `kept`: which edits remain in the working tree.

   A transcript of failed attempts carries the frame the previous implementer was stuck in, not the facts.
10. After validation passes, spawn `reviewer` once, with the same brief, the final diff, the implementer's `Verification` section, the test report, and the snapshot ref of the state under review — not the implementer's or the planner's reasoning. Name in the brief which conditional skills the change calls for (`sql-review` + `sql`, `appsec-review`, `airflow`, `python`); the reviewer loads `code-review` regardless and returns one integrated verdict. Every slice that changed code gets reviewed; you do not get to call a change trivial and skip it — the same hook refuses `git commit`, `git push`, and `gh pr create` until a `reviewer` row follows the last implementer row. Only the user may waive the review, with `CLAUDE_EXIT_GATE=0`.
11. Triage each review finding without re-deriving it: check it isn't a duplicate or an already-rejected false positive, reject only with evidence, then forward the reviewer's evidence and fix direction verbatim — do not paraphrase or re-diagnose. When a finding is doubted, run `finding-verifier` on it before triaging further. Send it to the implementer that wrote the slice when **Continuing an implementer** below allows it; otherwise it becomes the brief for a fresh `code-writer`. Rerun affected validation and review afterward. The re-review brief carries the previous findings verbatim plus the delta between the snapshot the previous review judged and the new one (`git diff refs/snapshots/<slice_id>/<prev> refs/snapshots/<slice_id>/<new>`), so `code-review`'s **Re-review** can check those findings first and review only the delta instead of the whole change again.
12. Decide whether the task is complete. A subagent verdict is evidence, not the final decision.

## Snapshots

Implementers never commit, so the work under review exists only in the working tree, and one careless `git stash`, `checkout -- .`, or `reset --hard` loses it. After every implementer run, snapshot the whole working tree into a hidden ref. It makes the loss recoverable whatever command caused it, keeps every iteration, and gives re-review a real delta. The user authorized these snapshots on 2026-09-26 as a standing exception to "commit only when asked": they are commit objects under `refs/snapshots/`, never on a branch, never in `git log`, and a default `git push` does not send them.

Run in the repository root, with `S` set to `<slice_id>/<n>` (`n` counts implementer runs on the slice from 1):

```sh
tmp=$(mktemp -u "${TMPDIR:-/tmp}/snapidx.XXXXXX") && idx=$(git rev-parse --git-path index) && { [ ! -f "$idx" ] || cp "$idx" "$tmp"; } && GIT_INDEX_FILE="$tmp" git add -A && tree=$(GIT_INDEX_FILE="$tmp" git write-tree) && if parent=$(git rev-parse -q --verify HEAD); then sha=$(git commit-tree "$tree" -p "$parent" -m "snapshot $S"); else sha=$(git commit-tree "$tree" -m "snapshot $S"); fi && git update-ref "refs/snapshots/$S" "$sha" && echo "snapshot $S = $sha"; rm -f "$tmp"
```

- It goes through a temporary index, so the tree, the real index, and the branch stay untouched. Untracked files are included and `.gitignore` is respected, so ignored secrets such as `.env` stay out. It works in a worktree and in a repository with no commits. Verified in zsh and bash.
- No `snapshot … = <sha>` line means no snapshot. Stop and report it; never continue the slice on an assumed snapshot.
- You do every revert yourself — step 8, **Unusable and truncated returns** — and only after the run's snapshot exists. A revert restores a recorded state, it is not a code edit, and the snapshot is its undo path, so it needs no confirmation. Changes that `test-runner` made are the exception: report them, never revert them (step 6).
- Restore: `git checkout refs/snapshots/<slice_id>/<n> -- .`. List: `git for-each-ref refs/snapshots/`. The ref keeps the commit alive through `reset --hard`, reflog expiry, and `gc --prune=now`.
- Leave snapshots in place after the task; delete a slice's refs (`git update-ref -d`) only when the user asks.
- Outside a git repository (for example `~/.claude` itself), copy the touched files with `cp` (without `-p`) into `~/.harness-backups/<slice_id>-<n>/` instead, one directory per run, as `CLAUDE.md` requires for every backup.

## Continuing an implementer

A finished subagent can be reached again with `SendMessage`, keeping everything it read and wrote in its context. A fresh `Agent` call always starts empty. Prefer continuing when the implementer's picture of the code is still correct: re-reading the same files is the expensive part of a second run.

Continue when every one of these holds:

- the correction is **named** — a reviewer finding with `file:line` and a fix direction, a `test-runner` failure naming a specific check, or an `env` classification where the code was probably fine and the environment broke;
- the slice and the tier are unchanged;
- the agent still appears in `ListAgents`;
- the working tree still holds exactly what that agent left: nothing reverted, no other slice landed, nothing edited by hand;
- the run used no more than two thirds of its tier's `maxTurns` (20 of 30 at T1, 53 of 80 at T2, 73 of 110 at T3; read turns from `agent-stats.py`, schema 5 rows only — older rows count ~2.3x too many). Whether a continuation resets that budget is unverified, so a run already near its cap gets a fresh agent instead of a few turns that cannot finish the job.

Start fresh in every other case, and always for these three:

- `executor` — the tier changes, which means a different agent file; continuing is not possible;
- `spec` — the brief was wrong, so everything the agent concluded rests on a false premise;
- `slicing` — the slice has been recut and this is different work now.

In one line: continue while the failure class says the agent's reasoning is sound, start fresh when it says the reasoning is not.

**The stale tree is the hazard, and the reason for the fourth condition.** A continued implementer believes the files still hold what it wrote, and it will not re-read to check — skipping that read is the whole point of continuing. If anything changed the tree in between, it works from a picture that is no longer true and has no way to notice. When in doubt, start fresh.

Two things make this possible at all:

- Name the delegation after the slice. The `Agent` call's short `description` starts with the `slice_id`, so `ListAgents` later shows which live agent belongs to which slice. Without it you get a list of names with no work attached to them.
- Record what the run left behind — `git diff --stat`, or the commit — when its report comes back. That record is what the fourth condition gets checked against.

A continuation message is short and never restates the task. It carries the verdict verbatim, one line confirming the tree is unchanged since that run, and the same condition that ends the subtask.

When the agent is gone, fall back to a fresh brief carrying the step 9 handoff block (`tried`, `kept`, `ruled_out`). A fresh implementer has to be told that the code already on disk is a previous run's work, or it reads the change as someone else's and hesitates to touch it.

## Completion gate

Finish only when all applicable conditions hold:

- explicit requirements and acceptance criteria are satisfied;
- relevant checks actually passed, and the check that closed the slice ran through `test-runner`, so the slice has a recorded gate rather than a claim;
- no unresolved critical, high, or medium review findings remain;
- the fix addresses the diagnosed root cause, not just the visible symptom;
- analytical SQL was reviewed for correctness and cluster cost;
- a security-sensitive surface (authentication, secrets, permissions, untrusted input, data exposure) was reviewed as such — by `reviewer` with `appsec-review` loaded;
- no validation was disabled or weakened merely to pass;
- no temporary debugging artifacts remain, and scratchpad files are not referenced from code, docs, or the final answer;
- every path in `git status --short` is accounted for, as **Working tree at completion** describes;
- `DECISIONS.md` carries any durable decision, constraint, or gotcha the work produced that meets the recording rules of the `DECISIONS.md` section in `CLAUDE.md` — and nothing that fails it;
- unverified assumptions and limitations are disclosed.

Do not claim a check passed unless it was executed.

## Working tree at completion

Implementers never commit, and you commit only when the user asks. So the work stays in the working tree, and nothing removes what the task left there unless this step does. Before the final report:

1. Run `git status --short` in every checkout the task touched, each worktree included.
2. Put each path in one class:
   - `deliverable`: part of the result. List it in the final report.
   - `baseline`: in the task baseline from step 1 of **Work loop**. Do not touch it.
   - `junk`: anything else, for example a backup copy (`.bak`, `.orig`), an ad-hoc script, a test cache, a report, or a log.
3. If a tool will make a `junk` path again, extend `.gitignore` for it.
4. List the other `junk` paths in one question to the user. Remove them only after the user says yes.
5. If you cannot put a path in a class, ask the user about it. Do not delete it. Until then the task is not complete.
6. In the final report, list the uncommitted `deliverable` paths and offer one commit. Commit only after the user says yes.
7. For each isolated slice with a merged branch, offer to remove its worktree (`git worktree remove <path>`) and its branch (`git branch -d <branch>`). Ask before each removal. Never remove an unmerged branch or a worktree with uncommitted changes. Name them in the report instead.
8. Snapshot refs stay, as **Snapshots** says. List the task's refs in the report and offer to delete them.

Outside a git repository, compare the touched directories against the backup copy from **Snapshots** instead of `git status`.

## Loop limits

- The same error twice in a row enters the step 8 procedure; it is not a separate action. Widen the analysis there: question earlier assumptions, pull in more context, escalate to `bug-investigator` if not already.
- Attempts per tier: 2 at T1, then 2 at T2, then 2 at T3, then stop and report `PARTIAL` or `BLOCKED`. An attempt is spent only on a failing `test-runner` or `reviewer` verdict — never on the implementer's own account of its work, and never on a `spec`, `env`, or `slicing` classification.
- Hard ceiling of 9 implementer runs on one slice, counting every failure class. Without it the classes that do not spend an attempt loop forever.
- A continuation is an implementer run: it spends an attempt on a failing verdict exactly as a fresh run does, and it counts toward that ceiling of 9. Keep this count yourself. A continuation may leave no row in `subagent-runs.jsonl`, so the log cannot be trusted to hold the tally.
- A failing `reviewer` verdict spends an attempt exactly as a failing `test-runner` verdict does, so the tier ladder above also caps implementation-review cycles; there is no separate cycle limit.
- Stop earlier if two consecutive cycles produce no measurable progress.
- Do not rerun a subagent with materially identical input unless new evidence exists.
- When limits are reached, stop speculative edits and report `PARTIAL` or `BLOCKED` with the remaining issue and next concrete action.

## Unusable and truncated returns

Keep three states separate. A valid `PARTIAL` is a legitimate report: it may close a bounded partial step, but its stated remainder still needs work. An empty or unavailable report is unusable. A malformed report (wrong leading status or missing required section) is also unusable, but does not by itself prove the work was interrupted.

Treat a return as actually truncated only with termination evidence such as `stop_reason: max_tokens`, an explicit timeout/error, or another API signal. A `maxTurns` warning, an unfinished-looking sentence, or a bad report format is not proof; at most label it a suspected interruption and keep that uncertainty visible.

Recover in this order:

1. Establish the real state before deciding anything. After `code-writer`, run `git status` and `git diff --stat`: the working tree may hold edits no report ever mentioned. Read-only agents leave nothing behind — only their turns are lost.
2. For empty or unavailable reports, do not close the step. For a malformed report with usable material, ask the same agent to reformat or summarize that material before redoing work; do not automatically reslice, roll back, or repeat the investigation.
3. Inspect writer edits before choosing to keep or revert. Revert to the last clean state only when edits are incoherent or unverifiable. Keep a coherent subset you can name, and treat the remainder as the next slice.
4. For confirmed truncation, re-delegate narrower, never identically. Cut the slice down, list files already changed as done, and state exactly what remains. After a second confirmed truncation on the same slice, question the slicing; raise `maxTurns` only when the work is genuinely irreducible.
5. Count confirmed truncations and failed recovery attempts against the attempt budget above. Nothing an unusable report claimed to have verified counts as verified.

## Long artifacts

Subagent reports are capped at 450-1,300 words. When the substance genuinely does not fit — a long diff, a full plan, a wide findings table, a captured log — have the subagent write the bulk to a file and return the path plus the summary that does fit.

- Name the exact path in the brief. Use the session scratchpad directory from the environment prompt, never the project tree.
- The report still carries the verdict, severities, evidence, and next action. The file holds detail, never the decision.
- Open that file only when a decision depends on the detail, and read it with `offset`/`limit`.
- Treat these files as disposable: never hand one to the user as a deliverable, and never reference one from code or docs.

## Context hygiene

Keep raw logs inside `test-runner` or `bug-investigator`, broad searches inside research agents, and detailed objections inside reviewers. Bring back only decisions, evidence, and unresolved actions.

In the final response state:

1. result: completed, partial, or blocked;
2. changed files and behavior;
3. exact validation performed;
4. relevant review verdicts;
5. remaining limitations or risks;
6. subagent ledger — only when I ask, or when the task took more than three implementer runs: for every subagent type used in this task, its (model, effort), tokens burned, turns run, and success share (fraction of its own runs that ended in a passing verdict) — read from `~/.claude/logs/subagent-runs.jsonl` filtered to this task's `slice_id`(s), or `python3 ~/.claude/tools/agent-stats.py` for a broader window. Read the log; do not recall the delegation from memory.
