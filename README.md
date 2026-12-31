English · [简体中文](README.zh-CN.md)

# codex-ctl

Run, inspect and review local Codex threads from a terminal or an orchestrator.
`codex-ctl` 0.2.0 uses Python 3.11+ and the standard library. The official Codex
CLI handles authentication, model access, configuration and thread storage.
The controller targets the 0.177 series and checks its RPC messages against
the **0.177.4 stable schema**. No experimental API opt-in is needed.

## Install from a checkout

Configure Codex CLI first. On a POSIX system, choose one of these installation
methods from the checkout root.

```sh
# With pipx
pipx install .

# With pip in an activated virtual environment
python -m pip install .

# Direct launcher, with ~/.local/bin on PATH
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/bin/codex-ctl" "$HOME/.local/bin/codex-ctl"
```

The launcher follows symlinks and imports `src/` directly. Keep the checkout in
place. An installed package also supports `python -m codex_ctl`. Check the entry
point with `codex-ctl --version` and `codex-ctl --help`.

## First review cycle

The commands below create real Codex turns. Use a project you are authorized to inspect.

```sh
codex-ctl models
codex-ctl status -C "$PWD" -n 3
id_file="$(mktemp)"
codex-ctl start -C "$PWD" -s read-only --name "Test review" --save-id "$id_file" \
  "Find missing boundary tests. Do not edit files."
thread_id="$(cat "$id_file")"
codex-ctl read "$thread_id" --turns
codex-ctl send "$thread_id" "Which case would you test first?"
codex-ctl review "$thread_id" --base main --json
codex-ctl resume-tui "$thread_id"
```

## Command reference

Use `codex-ctl [--sock PATH] COMMAND ...` and `codex-ctl COMMAND --help`.
Every command except `resume-tui` supports `--json` and `-q/--quiet`.

| Command | Behavior |
| --- | --- |
| `status [-n N] [-C DIR] [--search TERM] [--archived]` | Show daemon status and recent threads by update time. The limit defaults to 10. Use `--archived` for archived threads. |
| `models [--all]` | Follow every model page and show IDs, the default model, default and supported efforts, and descriptions. Include hidden models with `--all`. JSON has a `models` array. |
| `start [PROMPT]` | Create a thread in the current directory by default and run its first turn. |
| `send ID [--via rpc\|queue] [--compact-at RATIO] [PROMPT]` | Continue a thread. Both transports wait by default. RPC can compact before a turn at a context-window watermark. Omit `-C` to preserve the thread directory. |
| `queue ID [--wait] [PROMPT]` | Submit through `codex queue` and return immediately by default. An exact thread name works for submission. Use an ID to follow a rollout. |
| `fork ID [--last-turn TURN_ID] [PROMPT]` | Copy history through the selected turn. Without a prompt, print the new ID or JSON with `threadId`, `forkedFrom` and `thread`. A prompt runs a turn on the fork. |
| `review [ID] [--new] [--compact-at RATIO] [-C DIR] [-m MODEL]` | Review in the supplied thread. Omitting the ID or using `--new` creates a read-only thread with approval policy `never`, in the current directory unless overridden. |
| `compact ID [--timeout SECONDS]` | Resume the thread and wait for a compaction notification or completed compaction item. Successful JSON includes `status` set to `compacted` and `elapsedSec`. |
| `revert ID --before-turn TURN_ID` | On paginated threads, truncate persistent turn history before the selected turn. The server rejects legacy non-paginated threads. Inspect the ID first. Working-tree files remain untouched. |
| `read ID [--turns] [--last-assistant]` | Show metadata including effort when available. Turn history includes durations, item counts and errors. JSON returns the thread, or a `text` result with `--last-assistant`. |
| `interrupt ID TURN_ID` | Request interruption of a running daemon turn. |
| `steer ID TURN_ID [-i IMAGE] [PROMPT]` | Send text and optional images to the specified running daemon turn. A stale turn ID fails the request. |
| `resume-tui ID [-C DIR] [--no-approve-for-me]` | Replace the process with `codex resume`. The default passes `--approve-for-me`. |

Choose one review target. The default `--uncommitted` covers staged, unstaged
and untracked changes. Use `--base BRANCH`, `--commit SHA [--title TITLE]` or
`--custom TEXT` for a different target. A review waits for completion and uses
the review report when there is no final assistant answer.

## Prompts and RPC options

Pass one positional prompt, `-f FILE` for UTF-8 text, `-f -`, a positional `-`
or piped stdin. Put `--` immediately before a prompt that starts with a dash.
A bare `fork ID` is always metadata-only when it has no prompt argument. Use
the positional `-` or `-f -` to read piped input explicitly. A bare fork never
waits on ambient stdin, even when an open pipe already contains data.

```sh
codex-ctl start -- "- Check the input boundaries."
codex-ctl send "$thread_id" --stream -- "--- Markdown"
codex-ctl fork "$thread_id" --name "Alternative" --save-id "$id_file"
codex-ctl start -s read-only -i diagram.png --output-schema answer.json \
  --summary concise "Describe the diagram."
```

`start` and `fork` support `--name NAME`, `--save-id FILE` and `--ephemeral`.
The ID is saved before the first turn. An ephemeral thread is intended for
temporary work and may be unavailable for later resume.

`start`, RPC `send` and `fork` accept these overrides.

| Flags | Effect |
| --- | --- |
| `-C/--cwd DIR`, `-m/--model MODEL`, `--developer-instructions TEXT` | Override the thread directory, model or developer instructions. |
| `-s/--sandbox`, `-a/--approval-policy`, `--approvals-reviewer` | `start` defaults to `workspace-write`, `on-request` and `auto_review`. `send` and `fork` inherit settings. `--approve-for-me` fills missing policy values with the start defaults. Explicit flags win. |
| `--effort VALUE`, `--summary auto\|concise\|detailed\|none` | Set reasoning effort and summary style for a turn. Check available efforts with `models`. |
| `-i/--image PATH_OR_URL` | Repeat to append local files, HTTP(S) URLs or data URLs after the text. Local files must exist. Also supported by `steer`. |
| `--output-schema FILE` | Read a UTF-8 JSON object as the final answer schema. |
| `--add-dir DIR`, `--network-access` | Add absolute writable roots to a workspace-write sandbox or enable network access. Repeat `--add-dir` for multiple roots. Read-only permits the network flag alone. |

Use turn options on `fork` with a prompt. Review permissions before granting
write or network access. This client declines interactive requests that reach
it, including approval, permission and MCP elicitation requests.

## Transports and waiting

- Each RPC invocation launches an independent `codex app-server --stdio` by
  default. `--sock PATH` selects `codex app-server proxy --sock PATH`. For a
  custom socket, `status` reports the handshake (`reachable` with `userAgent`,
  or `unreachable`). Stdio rejects `--no-wait`. A persistent proxy can accept it.
  `--auto-sock` or `CODEX_CTL_AUTO_SOCKET` opts into the configured default
  socket when its file exists. Missing sockets fall back to stdio.
- `interrupt` and `steer` need the daemon that owns the turn. They use an
  explicit socket or detect the default socket on disk. For local stdio work,
  send SIGINT or SIGTERM to the controller process.
- `start`, `send`, `queue --wait`, prompted `fork` and `review` support
  `--timeout`, `--idle-timeout` and `--heartbeat` in seconds. RPC deadlines
  include the wait for the turn acknowledgement. Target-thread notifications
  refresh the idle timer. A deadline or signal requests interruption of a
  known active RPC turn. Completion during a timeout interrupt counts as success.
  RPC turn commands also accept `--timeout-grace`. When the total timeout lands
  during recent assistant text streaming with no active command or tool, the
  reply may continue for the grace interval. A stalled stream or new work ends
  the grace, and the idle timeout and signals remain effective.
- RPC `send` and resumed `review` accept `--compact-at` from `0` exclusive to
  `1` inclusive. When the latest rollout or resume response reports a context
  ratio at or above the watermark, compaction completes before the new turn.
  Failed pre-turn compaction stops the request. Queue delivery does not support
  this option.
- Queue submission forwards the message and explicit `-C`. The worker controls
  model, effort, sandbox and review policy. `send --via queue` rejects RPC-only
  flags, including images, output schemas, additional roots, network access,
  developer instructions, summaries and event files. Use `--no-wait` to detach.
  Waiting reads new local rollout records after the pre-submission offset and
  allows up to 0.5 seconds for a new file. Avoid overlapping submissions to one
  thread. A timeout or signal stops observation and leaves the worker running.

## Results and diagnostics

Ordinary success prints the final answer. `--stream` prints assistant text as it
arrives. `--json` takes precedence and writes one JSON object to stdout, including
on invalid input, RPC failure, timeout or interruption. Errors contain `ok` set
to `false`, `status`, `error` and available thread, turn and signal IDs. Check
the exit code even if partial text is present. SIGINT and SIGTERM exit with 130
and 143. Without JSON, errors go to stderr even with `-q`.

Progress goes to stderr. Look for active commands and tools in heartbeats, file
changes, plans, web searches, subagent activity, automatic review decisions,
warnings, model changes, compaction and token counts. `-q` suppresses progress.
Wait results include `elapsedSec`, `usage` and `signal` when applicable. RPC
turns also report `compacted` and `filesChanged`.
RPC turn results include `retries`, counting retryable upstream error notifications.

On `start`, RPC `send`, prompted `fork` and `review`, `--events-file FILE`
appends target-thread notifications as JSONL, one object with `method` and
`params` per line. Events, command logs, prompts, rollouts and JSON output can
contain sensitive data. Keep them outside public repositories and inspect them
before sharing.

## Environment

| Variable | Default | Meaning |
| --- | --- | --- |
| `CODEX_CTL_BIN` | `codex` | Executable name or path without extra arguments |
| `CODEX_CTL_MODEL` | unset | Model override for `start` only |
| `CODEX_CTL_EFFORT` | unset | Effort override for `start` only |
| `CODEX_CTL_TIMEOUT` | `1800` | Total wait in seconds |
| `CODEX_CTL_TIMEOUT_GRACE` | `120` | Maximum extra seconds for an actively streaming assistant reply. Zero disables it. |
| `CODEX_CTL_IDLE_TIMEOUT` | `600` | Maximum idle seconds |
| `CODEX_CTL_HEARTBEAT` | `60` | Progress interval during quiet waits |
| `CODEX_CTL_SOCKET` | `~/.codex/app-server-control/app-server-control.sock` | Default socket for active-turn controls and status reference |
| `CODEX_CTL_AUTO_SOCKET` | `false` | Reuse the default daemon socket automatically when it exists. Truthy values are `1`, `true`, `yes` and `on`. |
| `CODEX_CTL_COMPACT_AT` | unset | Default context-window watermark for RPC `send` and resumed `review`, in `(0, 1]`. |
| `CODEX_CTL_SESSIONS_ROOT` | `~/.codex/sessions` | Local rollout directory |

Empty values use defaults. Zero disables a timer. Invalid or negative integers
warn and fall back only when parsing a command that uses that timer, including
its help. Without overrides Codex uses its own configuration.

## Orchestration and offline checks

The [orchestration skill](skills/codex-ctl/SKILL.md) guides independent diff
review and verification. Copy or link its entire directory into the intended
skill search path. Codex requires an explicit `$codex-ctl` invocation.

Tests use synthetic data and a fake app-server subprocess. No model, network,
real Codex executable or personal session directory is needed. Built-in wire
checks always run. For optional comparison, point `CODEX_CTL_SCHEMA_DIR` at an
existing stable schema export containing `ClientRequest.json`, `ServerRequest.json`,
`ServerNotification.json`, `ClientNotification.json`, `v1/` and `v2/`.

```sh
python3 -B -m unittest discover -v -s tests
CODEX_CTL_SCHEMA_DIR="$SCHEMA_DIR" python3 -B -m unittest discover -v -s tests -p "test_schema_contract.py"
python3 -B -m py_compile bin/codex-ctl src/codex_ctl/*.py tests/*.py
```

See the [changelog](CHANGELOG.md) and [MIT license](LICENSE).
