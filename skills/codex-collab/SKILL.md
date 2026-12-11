---
name: codex-collab
description: >-
  Orchestrate local Codex CLI collaboration from Antigravity via non-interactive
  codex exec and resume runs. Use when the user asks Antigravity to plan and
  hand off implementation/bugfixes to Codex for review-and-execution plus
  independent verification ("让 codex 做/审查并执行，你来验收", "和 codex 协作开发"),
  or asks to invoke local Codex CLI for an independent read-only code review or
  incremental rereview ("用 codex cli 审一下 PR/diff"). Do not use for copyable
  manual cross-window prompts to Codex desktop for multi-day or multi-stage
  async work (use handoff instead), pure single-agent tasks, or editing this
  skill itself.
---

# Codex Collab

Drive local `codex exec` / `codex exec resume` runs through a single wrapper script so Antigravity handles scoping, isolation, independent verification, and Git mutations while Codex provides cross-model review and execution.

## Mode Routing

| User intent | Mode | Sandbox | Division of work |
| --- | --- | --- | --- |
| Plan & delegate implementation (default for "和 codex 协作做") | `implement` | `workspace-write` | Antigravity designs → Codex checks the plan, applies minimal edits, runs targeted checks → Antigravity verifies independently and handles Git mutations |
| Independent code review / rereview of Antigravity changes | `review` | `read-only` | Antigravity passes target range & baseline → Codex reviews read-only → Antigravity fixes confirmed issues and optionally resumes Codex for delta verification |
| Multi-day, multi-stage, or desktop-interactive async work | Route to `handoff` | — | Do not force long interactive Codex desktop threads into headless CLI runs |

## Core Workflow

### 1. Scope Before Dispatch (`implement`)

- For small, bounded, or already approved fixes, move directly to execution.
- For complex, cross-module, or ambiguous work, clarify key trade-offs with the user first.
- Prepare an isolated `git worktree` and branch per independent deliverable. When multiple independent PRs do not share files, you may launch parallel `run_codex.py` background tasks in separate worktrees.

### 2. Draft a Compact Brief

- **`implement`**: Read [references/implement-prompt.md](references/implement-prompt.md) and fill in concrete repo facts—root cause with file/line pointers, **pre-implementation checks** (with explicit stop conditions if an assumption fails or scope expands), smallest change set, explicit non-goals, targeted validation commands, and output items.
- **`review`**:
  - If the target repository defines a local PR review entry doc (for example, `docs/研发规范/PR审查指南.md`), prefer its Codex-specific prompt verbatim.
  - Otherwise, read [references/review-prompt.md](references/review-prompt.md).
  - Do **not** append blanket phrases like "严格按 `code-change-review/SKILL.md` 模板输出" inside the Codex review prompt. Both tools load `code-change-review` automatically as baseline discipline; stacking explicit template commands causes duplicated summaries and lowers recall.

### 3. Execute via `run_codex.py`

Do **not** probe `which codex`, `codex --version`, or `codex exec --help` before calling; only inspect the environment if the script returns exit code `127` (missing binary) or reports a CLI flag mismatch.

```bash
python3 <skill-dir>/scripts/run_codex.py \
  --mode implement \
  --workdir /abs/path/to/worktree \
  --label short-task-name \
  --prompt-file /abs/path/to/prompt.md
```

- Start long runs asynchronously with the host shell tool rather than polling in a loop.
- By default, omit `--model` and `--effort` so Codex inherits `$CODEX_HOME/config.toml` (typically `~/.codex/config.toml`). Pass them only when the user explicitly requests an override.
- Pass `--add-dir <dir>` only when Codex genuinely needs write access outside the worktree (do **not** grant `.git` write access just to let Codex commit).
- To continue a thread for fixes or incremental rereview, reuse the returned `thread_id` (the script places `-C`, `-s`, and `--add-dir` before `resume` as required by Codex CLI):

```bash
python3 <skill-dir>/scripts/run_codex.py \
  --mode implement \
  --workdir /abs/path/to/worktree \
  --resume <thread_id> \
  --label short-task-name-r2 \
  --prompt-file /abs/path/to/followup.md
```

The script streams raw events to `events.jsonl` and prints only a compact JSON summary to stdout (`ok`, `mode`, `sandbox`, `resumed`, `thread_id`, `model`, `model_source`, `reasoning_effort`, `effort_source`, `workdir`, `exit_code`, `duration_seconds`, `usage`, `error`, `out_dir`, `last_message_file`). Read `last_message_file` for Codex's full reply.

### 4. Git and Sandbox Boundary

- In `implement` mode, instruct Codex **not** to run `git commit`, `git push`, branch deletion, or edits outside its worktree. A linked `git worktree` points `.git` back to the main repository metadata directory, so `workspace-write` blocks creating `index.lock` with `Operation not permitted`.
- Keep all repository-specific policies (issue trackers, PR CLI commands, release steps, dependency bootstrap) in the target repo's instructions and task brief—never hard-code them here.

### 5. Independent Verification and Follow-up

- **When Codex pauses on a pre-check**: Verify its cited file/line evidence directly. If the issue is truly out of scope or breaks the agreed design, stop and present options to the user instead of telling Codex to force it through.
- **When `implement` finishes**: Never accept Codex's summary at face value. Inspect `git status -s` and `git diff` directly; for non-trivial or risky changes, launch a fresh read-only subagent for cross-model review against the real diff. Reuse Codex's targeted checks when its command scope and working tree state match, and re-run only targeted checks needed to verify edits or gaps—do **not** blindly run the full repository suite on narrow fixes. For user-visible UI changes, capture a screenshot when visual verification helps the user inspect or share the result.
- **When follow-up edits are needed**: Resume the same `thread_id` with concrete findings (file, line, impact, minimal fix).
- **Completion**: Only after verification passes, let Antigravity perform the authorized `git commit`, `git push`, PR creation, or merge.

## Artifacts and Cleanup

- Default output folder (inside Antigravity): `$ANTIGRAVITY_APP_DATA_DIR/brain/$ANTIGRAVITY_CONVERSATION_ID/scratch/codex-collab/<timestamp>-<label>/` containing `prompt.md`, `last-message.md`, `events.jsonl`, `stderr.log`, and `meta.json`.
- Outside Antigravity, the script falls back to `$TMPDIR/codex-collab/<timestamp>-<label>/`. Pass `--out-dir <dir>` to override explicitly.
- Keeping artifacts under the `codex-collab/` subdirectory avoids polluting target repositories and preserves `thread_id` logs across restarts during active work. Archived conversations retain their `scratch/` files; prune old runs across conversations when desired (adjust `+14` as needed):

```bash
find ~/.gemini/antigravity/brain/*/scratch/codex-collab -mindepth 1 -maxdepth 1 -mtime +14 -exec rm -rf {} +
```

## Required Status Line in User Report

Whenever reporting a completed or paused collaboration step back to the user, include one concise metadata summary alongside the technical conclusion:

- Mode & sandbox (`implement / workspace-write` or `review / read-only`), fresh vs. resumed, and `thread_id`
- Model and reasoning effort, plus source (`config` vs. `cli`)
- Target worktree / branch
- Codex objections or findings raised, with accept/reject disposition and reason
- Targeted checks verified (commands and quantitative results) plus unverified scope
