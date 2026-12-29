# Changelog

## 0.1.0

First release.

- Start and resume local Codex threads over stdio or a Unix socket proxy.
- Stream separate assistant messages, return a clean final answer, and keep partial text on failure.
- Track commands, compaction, model changes, automatic reviews and token usage on stderr.
- Bound waits with total and idle timeouts, print heartbeats, and forward interruption requests.
- Decline interactive approvals in unattended runs using Codex CLI 0.177 response shapes.
- Queue work, follow local rollouts, inspect threads and hand a session to the Codex TUI.
- Ship a standard-library Python CLI, a checkout launcher, an opt-in orchestration skill and offline subprocess tests.
