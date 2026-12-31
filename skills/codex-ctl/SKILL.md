---
name: codex-ctl
description: Use when an orchestrating agent explicitly delegates engineering work or review to a local Codex thread. Run bounded turns, inspect progress and independently verify the result through codex-ctl.
---

# Delegate a bounded task to Codex

1. Inspect the workspace, instructions, current changes and tests. Confirm the user's authorization covers the task and any write or network access.
2. Use `models` to check model IDs and supported reasoning efforts. Use `status -C DIR` or `status --search TERM` to find a thread. Add `--archived` to search archived threads.
3. Give `start` a concrete outcome, allowed paths, forbidden actions and acceptance checks. Set the model and effort explicitly for reproducibility. Save the ID and any diagnostic files outside the repository.
4. Inspect `read ID --turns`, the diff, new files and test results independently. Use `review ID` for a second assessment and `send ID` for focused corrections. Reuse the thread when its context still applies.
5. Rerun the relevant checks independently. Report the evidence and remaining limits. Pause if further work needs new authorization.

```sh
codex-ctl models
codex-ctl status -C "$PROJECT" -n 5
codex-ctl start -C "$PROJECT" -m "$MODEL" --effort "$EFFORT" \
  --timeout 1800 --timeout-grace 120 --idle-timeout 600 --save-id "$ID_FILE" -f "$SPEC_FILE"
thread_id="$(cat "$ID_FILE")"
codex-ctl read "$thread_id" --turns
codex-ctl review "$thread_id" --uncommitted --json
codex-ctl send "$thread_id" -m "$MODEL" --effort "$EFFORT" \
  --timeout 1200 --timeout-grace 120 --compact-at 0.8 --idle-timeout 300 \
  "Fix the failing regression and rerun the focused test."
codex-ctl resume-tui "$thread_id"
```

Set the shell variables to the intended workspace, model, effort and file paths first.
Omit `-C` on `send` to keep the thread directory. `CODEX_CTL_MODEL` and `CODEX_CTL_EFFORT`
only supply defaults for `start`. Put `--` before dash-prefixed prompts.

## Choose the operation

- `review` without an ID or with `--new` creates a read-only thread. Select one of `--uncommitted`, `--base BRANCH`, `--commit SHA [--title TITLE]` or `--custom TEXT`.
- `fork ID [--last-turn TURN_ID]` creates a separate history and prints its ID. Without a prompt it never reads ambient stdin, including an open pipe with available bytes. Use positional `-` or `-f -` to opt in to piped input. `start` and `fork` support `--name`, `--save-id` and `--ephemeral`. Keep persisted threads for follow-ups.
- `start`, RPC `send` and prompted `fork` accept `-i/--image`, `--output-schema`, `--summary`, `--developer-instructions`, `--add-dir` and `--network-access`. Additional writable roots require `workspace-write`. The controller declines interactive requests.
- `--timeout-grace` allows a recent assistant text stream to finish after the total timeout when no command or tool is active. `--compact-at RATIO` compacts before RPC `send` or resumed `review` when reported context reaches the watermark. Do not use it with queue delivery.
- `compact ID` waits for a new compaction after the RPC acknowledgement. Recheck key constraints afterward. `revert ID --before-turn TURN_ID` truncates persistent history on paginated threads. The server rejects legacy non-paginated threads. Confirm the intended boundary and authorization first. Working-tree files remain untouched.
- A stdio controller owns its running turn. Send SIGINT or SIGTERM to that process to interrupt it. `steer ID TURN_ID` and `interrupt ID TURN_ID` require its owning daemon socket via `--sock PATH` or the detected default (`CODEX_CTL_SOCKET`). Check a custom socket with `codex-ctl --sock PATH status`.
- Use `queue ID` for detached work. `queue ID --wait` and `send ID --via queue` observe a local rollout. Model and policy overrides belong to the worker. Queue timeouts stop observation. Reserve `--no-wait` for queue delivery or a persistent proxy.

## Interpret results

- `--json` overrides `--stream` and emits one object even on error. Inspect the exit status, `ok` when present, `status`, `error`, `threadId` and `turnId`. Signals exit with 130 or 143. Avoid retrying blindly after EOF or a lost acknowledgement.
- Heartbeats identify active commands and tools. Allow more idle time than the longest silent check. `-q` suppresses progress. `idle_timeout` means the target stopped producing activity.
- `--auto-sock` or `CODEX_CTL_AUTO_SOCKET=1` opts into the configured default daemon socket when it exists. Without the option, turns remain isolated on stdio.
- Watch stderr for plans, file changes, subagent activity, `modelRerouted`, `autoReview(denied)`, warnings and token counts. Confirm scope before retrying a declined action.
- For authorized diagnostics, `--events-file FILE` appends raw target-thread notifications on `start`, RPC `send`, prompted `fork` and `review`. Treat JSONL, prompts and command output as sensitive.
