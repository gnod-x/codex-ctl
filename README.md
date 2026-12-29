English · [简体中文](README.zh-CN.md)

# codex-ctl

Run a Codex task, review its changes and send a correction to the same thread.
`codex-ctl` is a small Python 3.11+ controller for the official Codex CLI
app-server. It uses only the standard library at runtime. Codex handles model
access, authentication and thread storage.

## Choosing a command

`codex exec` works well for scripted runs and supports `exec resume` and JSON events.
Choose `codex-ctl` when a script or another agent needs to manage the thread across
several review cycles.

| Need | `codex exec` | `codex-ctl` |
| --- | --- | --- |
| Continue work | Resume a saved run with `exec resume` | Save an ID at creation, then `send` follow-ups or queue work on a running daemon |
| Non-TTY approvals | Configure the execution policy | Route reviews to Codex and explicitly decline remaining interactive requests |
| Detect stalls | Set deadlines in the caller | Separate total and idle limits, heartbeats with elapsed time, idle time and active command |
| Observe progress | Consume CLI output or JSON events | Read short stderr entries for commands, compaction, model switches, reviews and token usage |
| Hand off to a person | Open the thread with `codex resume` | Inspect turns and use `resume-tui` with the same ID |

A resumed thread preserves conversation history and can reuse a warm prompt prefix.
Cache hits depend on the model, provider and elapsed time. Each default RPC invocation
starts its own stdio process. Use a running daemon for independent queue delivery.

## Install from a checkout

Install and configure **Codex CLI 0.177 or later** and use Python 3.11 or later.
Run one of the following from the checkout root on a POSIX system.

```sh
# With pipx
pipx install .

# With pip in an activated virtual environment
python -m pip install .

# Direct launcher, with ~/.local/bin on PATH
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/bin/codex-ctl" "$HOME/.local/bin/codex-ctl"
```

The launcher resolves symlinks and imports `src/` directly. Keep the checkout in place.
An installed package also supports `python -m codex_ctl`.
Check the installation with `codex-ctl --version` and `codex-ctl --help`.

## First review cycle

The following `start` and `send` commands run real Codex turns under your local configuration.

```sh
codex-ctl status -n 3
id_file="$(mktemp)"
codex-ctl start -C "$PWD" --name "Test review" --save-id "$id_file" \
  -s read-only "Review the tests for missing boundary cases. Do not edit files."
thread_id="$(cat "$id_file")"
codex-ctl read "$thread_id" --turns
codex-ctl send "$thread_id" "Which single test would you add first?"
codex-ctl read "$thread_id" --last-assistant
codex-ctl resume-tui "$thread_id"
```

For long tasks use `-f spec.txt`, `-f -`, a positional `-` or piped stdin.
Use `--json` for a single machine-readable result. Use `--stream` for live assistant
text, with a blank line between messages. When combined, `--json` takes precedence.
Ordinary success prints the final answer. If a turn fails, inspect the exit code
even when stdout contains useful partial text. Errors appear on stderr or in the JSON result.

## Command reference

```text
codex-ctl [--sock PATH] COMMAND ...
codex-ctl --version
```

| Command | Behavior |
| --- | --- |
| `status [-n N] [--json]` | Report the local daemon version and recent threads, newest first. Default limit is 10. |
| `start [--name NAME] [--save-id FILE] [PROMPT]` | Create a thread in the current directory and run its first turn. The ID is saved before the turn starts. |
| `send ID [--via rpc\|queue] [PROMPT]` | Resume a thread. Both transports wait by default. Omit `-C` to retain its directory. |
| `queue ID [--wait] [PROMPT]` | Run `codex queue --resume` and return after submission. An exact name also works for submission. Use an ID to follow the rollout. |
| `read ID [--turns] [--last-assistant] [--json]` | Show thread metadata, include turns, or print only the latest nonempty assistant message. |
| `interrupt ID TURN_ID` | Request interruption of the selected turn. |
| `resume-tui ID [-C DIR] [--no-approve-for-me]` | Replace this process with `codex resume`. The default passes `--approve-for-me`. |

- **Transport.** RPC uses `codex app-server --stdio`. Place `--sock PATH` before the
  command to use `codex app-server proxy --sock PATH`. Stdio rejects `--no-wait`
  because closing its child would terminate the turn. Use `queue` or
  `send ID --via queue --no-wait` for detached work. A persistent socket proxy
  also accepts `--no-wait`.
- **Overrides.** `start` and RPC `send` accept `-m/--model`, `--effort`,
  `-C/--cwd`, `-s/--sandbox`, `-a/--approval-policy` and `--approvals-reviewer`.
  New threads default to `workspace-write`, `on-request` and `auto_review`.
  `send` inherits thread settings. `--approve-for-me` fills missing policy values
  with the new-thread defaults. Explicit flags win. Review the sandbox and approval
  policy before delegating work. Interactive requests reaching this client are declined.
- **Waiting.** `--timeout` and `--idle-timeout` take seconds. Any target-thread
  notification refreshes the RPC idle timer. `--heartbeat` reports quiet RPC turns
  and `-q/--quiet` suppresses progress. Timeouts and SIGINT/SIGTERM request
  `turn/interrupt` for a running RPC turn. The signal exit codes are 130 and 143.
- **Queue.** Queue delivery forwards the prompt and an explicit `-C`. Model, effort
  and review settings come from the worker. Waiting follows new JSONL records after
  the pre-submission offset. It needs a local rollout named with the thread ID.
  Avoid overlapping submissions to one thread. A queue wait timeout stops observation
  and leaves worker execution to the daemon.

## Environment

| Variable | Default | Meaning |
| --- | --- | --- |
| `CODEX_CTL_BIN` | `codex` | Executable name or path, without extra arguments |
| `CODEX_CTL_MODEL` | unset | Model for `start`, otherwise inherited from Codex |
| `CODEX_CTL_EFFORT` | unset | Reasoning effort for `start`, otherwise inherited from Codex |
| `CODEX_CTL_TIMEOUT` | `1800` | Total wait in seconds |
| `CODEX_CTL_IDLE_TIMEOUT` | `600` | Maximum idle seconds |
| `CODEX_CTL_HEARTBEAT` | `60` | Seconds between RPC progress reports during quiet periods |
| `CODEX_CTL_SESSIONS_ROOT` | `~/.codex/sessions` | Local rollout directory |

Empty values use defaults. Zero disables the respective timer. Invalid or negative
integer settings produce a warning and fall back to the default. With no model or
effort override, Codex reads its own configuration, typically `~/.codex/config.toml`.
The default daemon status socket is `~/.codex/app-server-control/app-server-control.sock`.

## Orchestration skill

Point an orchestrator at [skills/codex-ctl](skills/codex-ctl/SKILL.md), or copy the
entire directory into its skill search path. For example, from a checkout with
`codex-ctl` on PATH, link it for Claude Code if the destination is free.

```sh
mkdir -p "$HOME/.claude/skills"
ln -s "$PWD/skills/codex-ctl" "$HOME/.claude/skills/codex-ctl"
```

The skill guides independent diff review and verification. Its Codex metadata
disables implicit invocation. An explicit `$codex-ctl` invocation remains available.

## Protocol and offline checks

The app-server protocol is experimental. This project targets Codex CLI **>=0.177**.
The tests exercise both approval formats, empty permissions, MCP declines, token
usage, transport failures and signals against a real subprocess using synthetic data.
They require neither a Codex installation nor model credentials. When updating
protocol support, compare the fixtures with locally generated official schemas.

```sh
python -B -m unittest discover -v -s tests
python -B -m py_compile bin/codex-ctl src/codex_ctl/*.py tests/*.py

# Optional offline schema export with the installed Codex CLI
codex app-server generate-json-schema --experimental --out build/schema
```

Treat prompts, command logs, rollouts and JSON output as potentially sensitive.
Inspect them before sharing diagnostics. See the [changelog](CHANGELOG.md) and
[MIT license](LICENSE).
