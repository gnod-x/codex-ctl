# Changelog

## 0.2.0

- Add `models`, `fork`, `review`, `compact`, `revert` and `steer` using the stable Codex CLI 0.177.4 app-server protocol.
- Add images, output schemas, extra writable roots, network access, reasoning summaries, developer instructions and ephemeral thread creation.
- Filter recent threads by directory, search term or archive status. Report custom socket handshakes, thread effort, failed turns and item counts.
- Return a single JSON object on success, invalid input, RPC failure, timeout or interruption. Resolve timers only for commands that use them. Accept dash-prefixed prompts after `--`.
- Require the owning daemon socket for `interrupt` and `steer`. Detect the default socket with an optional `CODEX_CTL_SOCKET` override.
- Reject RPC-only queue overrides. Follow delayed rollouts, capture usage and final text, and support heartbeats and signals during queue waits.
- Track active tools, plans, warnings, review reports and completed file changes. Count separate compactions and optionally append target notifications to `--events-file`.
- Honor configured pre-acknowledgement deadlines, preserve completion during timeout interruption and harden RPC shutdown and stderr capture.
- Extend a total timeout only for a recent assistant text stream with no active command or tool. Report retryable upstream errors in RPC results.
- Add pre-turn context-watermark compaction for RPC `send` and resumed `review`, with clean failure before starting a turn.
- Add opt-in default daemon socket reuse through `--auto-sock` or `CODEX_CTL_AUTO_SOCKET`, falling back to stdio when absent.
- Expand offline subprocess tests and add optional official schema comparison via `CODEX_CTL_SCHEMA_DIR`.

## 0.1.0

First release.

- Start and resume local Codex threads over stdio or a Unix socket proxy.
- Stream separate assistant messages, return a clean final answer, and keep partial text on failure.
- Track commands, compaction, model changes, automatic reviews and token usage on stderr.
- Bound waits with total and idle timeouts, print heartbeats, and forward interruption requests.
- Decline interactive approvals in unattended runs using Codex CLI 0.177 response shapes.
- Queue work, follow local rollouts, inspect threads and hand a session to the Codex TUI.
- Ship a standard-library Python CLI, a checkout launcher, an opt-in orchestration skill and offline subprocess tests.
