---
name: codex-ctl
description: Use when an orchestrating agent such as Claude Code or Antigravity delegates engineering work to the local Codex CLI. Use official app-server JSON-RPC to continue a warm thread, review changes and independently verify the result.
---

# Delegate a bounded task to Codex

1. Inspect the workspace, instructions, current changes and available tests. Keep the user's authorization boundaries intact.
2. Give `start` a concrete outcome, allowed paths, forbidden actions and acceptance checks. Choose a supported model and effort explicitly for reproducibility. Save the thread ID outside tracked files.
3. Watch stderr for commands, compaction, approval decisions and token counts. Keep stdout for the answer or `--json` result.
4. Inspect the diff independently, including new files and unrelated edits. Send specific findings back to the same thread with `send`. Keeping the prompt prefix stable improves the chance of a cache hit.
5. Rerun the relevant checks independently. Report the evidence and any remaining limits. Pause for the user if further work needs new authorization.

```sh
codex-ctl status -n 5
codex-ctl start -C "$PROJECT" -m "$MODEL" --effort "$EFFORT" \
  --timeout 1800 --idle-timeout 600 --save-id "$ID_FILE" -f "$SPEC_FILE"
thread_id="$(cat "$ID_FILE")"
codex-ctl read "$thread_id" --turns
codex-ctl send "$thread_id" -m "$MODEL" --effort "$EFFORT" \
  --timeout 1200 --idle-timeout 300 "Fix the failing regression and rerun the focused test."
codex-ctl resume-tui "$thread_id"
```

Set the shell variables to the intended workspace, model, effort and file paths first.
Omit `-C` on `send` to keep the thread directory. Allow more idle time than the longest silent check.
Use `--no-wait` only with queue delivery in this workflow. A local stdio process owns its turn.

## Interpreting stderr

- `compaction` means Codex condensed history. Recheck important constraints before continuing.
- `modelRerouted` identifies a model change. Check it against the task requirements.
- `autoReview(denied)` includes the reason. Confirm scope before retrying or handing off.
- `idle_timeout` signals a lack of thread activity. Check the last command and thread status.
- `eof` means the transport closed unexpectedly. Use `read --turns` and inspect the diff before resubmitting work.
