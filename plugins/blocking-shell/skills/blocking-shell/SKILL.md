---
name: blocking-shell
description: Wait for long builds, tests, or OS processes in one blocking MCP call without polling, and reuse persistent Bash state (variables, functions, sourced env, cwd) when steps genuinely share shell state. Do not use for one-off checks, short file reads, or sleep timers.
---

## Run in the persistent Bash

Call `run` directly, outside code-mode cells, for **long builds, tests, or
non-polling process waits**, and for **multi-step shell work that genuinely
shares persistent state** (sourced environments, variables, functions, `cwd`).
Do **not** use `blocking-shell` for one-off file reads, short single-file
inspections/checks, or chained commands whose combined output exceeds the tail
budget and drops leading lines (`output_truncated`)—use the ordinary shell or
targeted reads for short checks instead. When a legitimately long `blocking-shell`
run produces large output, raise `max_output_tokens` intentionally or read the
returned `log_path` / `result(detail=true)` once instead of re-running.
Usually pass only `cmd`. The default timeout is 30 seconds per call; for work
that may exceed 30 seconds, announce it first and set `timeout_seconds`
explicitly (1 to 86400 seconds). The call waits for completion.

Use `export`, `unset`, `source`, functions and `cd` normally. State persists within
this conversation, and calls serialize. Use `declare -p NAME`, `declare -f NAME`
or `compgen -v` to inspect it. Enable `shopt -s expand_aliases` for aliases.
Keep work noninteractive and in the foreground when its completion matters.

An optional `workdir` performs cd before execution. Initial cwd is CODEX_WORK or
~/codex-work. Bash login files and the user's configured BASH_ENV run once at
startup; reset rereads them. Use `reset(login=false)` to skip login files.
In Codex sessions, `CODEX_THREAD_ID` is propagated from MCP metadata (or the
inherited environment) into Bash across startup and `reset`.
There is no environment or bashrc registration API.
The initial cwd and scratch root are created if missing; explicit workdir must exist.

Pass `scratch_ref` once to select existing storage or switch directories.
Omit it on later `run` calls in this conversation, even after `reset` or a server restart.
Without a selection or after deletion, `run` creates a conversation-owned Scratch
directory automatically (rejected calls before acceptance roll back any newly
created Scratch and leave state unchanged). `SCRATCH_DIR` is exported on every
call, and `workdir="$SCRATCH_DIR"` (and its subdirectories) are supported.

Scratch storage—whether passed via `scratch_ref` or auto-created by
`blocking-shell`—belongs to the conversation, not to an individual server process.
`blocking-shell` holds a shared lease only while `run` or `result` is actively
executing, and never deletes Scratch on `reset` or server shutdown so
`output.log`, `result.json`, `result()` crash/restart recovery, `rerun()`, and
`$SCRATCH_DIR` files remain intact.

- **Do not delete the active `blocking-shell`'s `$SCRATCH_DIR` mid-task**:
  deleting it expires earlier `result()` / `log_path` / `rerun()` records, forces
  a new Scratch allocation on the next `run`, and leaves a shell whose `cwd` was
  inside `$SCRATCH_DIR` unable to run without an explicit existing `workdir`
  (such as `workdir="$SCRATCH_DIR"` or an absolute path) or `reset(workdir=...)`.
- **End-of-task cleanup**: in goal sessions, `scratch`'s goal-completion hooks
  clean up conversation Scratch automatically; do not manually delete mid-turn.
  In non-goal sessions, once all `blocking-shell` runs, `log_path`/`result`
  reads, and artifact exports are finished, move `cwd` out of `$SCRATCH_DIR` if
  the shell will remain in use, then call `scratch.delete` **once** (do not
  repeat `scratch.delete` on an already retired ref).

## Assess and recover

Responses use structuredContent (compact JSON text on text-only hosts).
Omitted state means finished; omitted status means completed (check status and
exit_code). Empty output_tail and false output_truncated are omitted; log_path
appears only when output is truncated. When `output_truncated` is true, read
the returned `log_path` directly instead of re-running the same read or command.
workdir and scratch_ref appear on first
use or change. CPU/IO/memory/elapsed metrics attach automatically on long or
heavy runs (>=5s elapsed, >=5s CPU, or >=64 MiB IO) and on timeout, state_lost
or accounting_error. Full output and result.json stay on disk; call
result(detail=true) when paths, unit, pid or short-run metrics are needed.
CPU/IO are cgroup deltas over the execution interval, including background jobs;
session_memory_peak_bytes is the cumulative cgroup peak across the Bash session
(not reset per command; resets on reset/restart). Missing counters are null.
Investigate accounting_error or cleanup_error before relying on measurements or
cleanup.

The initial memory limit is 8 GiB for Bash and descendants. A changed memory
limit persists.

Ordinary nonzero exit status retains state. Shell exit (including exec or errexit),
timeout, cancellation and OOM stop the entire cgroup (`KillMode=control-group`)
and lose state. After `state_lost`, call `reset` and restore only needed setup.
Reset stops descendants and clears Bash state, retaining omitted cwd/login/memory
settings and all saved results. Invalid paths or a deleted/unlinked current
`workdir` fail cleanly before execution without discarding a live shell (pass an
existing `workdir`, including `workdir="$SCRATCH_DIR"`, or `reset(workdir=...)`).
Server restart loses Bash state; compaction alone does not.

After a lost response, use result() before deciding to repeat side effects.
Omit run_ref for the last accepted execution; pass detail=true to fetch
log_path, result_path, unit, pid, workdir, scratch_ref and metrics. Finished
summaries match run; running, unknown and expired set state and do not establish
success. Use this for recovery or metadata lookup, not polling. History survives
server restart.

rerun() repeats the last accepted cmd and settings in current Bash state.
Select earlier work with run_ref. It reuses the saved scratch_ref unless
overridden. Subsequent run calls use the directory chosen by rerun.
It repeats side effects and requires the same authorization as run.
An optional suggestion about repeated long commands is advisory; if suggestion
generation fails, the run result is still saved and returned with
suggestion_error.

Background jobs share the session cgroup and persist until they end, reset,
`state_lost` (timeout/cancellation/OOM/exit) or server shutdown. Do not mix
cancel-on-signal background commands (such as `codex-control job steer`) with
short-timeout runs. Commands have no interactive stdin or PTY. FD 197/198 and
names beginning `__blocking_shell_` are reserved for the driver. Do not modify
them.

## Wait for an already running command

**Never use shell `sleep` in `blocking-shell` as a timer, countdown, or
lock-release wait.** To wait for an existing OS process without polling, run a
single call with GNU `tail --pid=PID -f /dev/null` (using the actual OS process
PID, not an exec session ID or persistent shell PID), then read the original
session's output once. The wait's success confirms only that the PID vanished;
its limits and resource statistics apply to the waiting process, not the
original work.
