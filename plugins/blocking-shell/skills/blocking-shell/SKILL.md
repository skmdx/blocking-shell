---
name: blocking-shell
description: Reuse Bash variables, functions and cwd across blocking MCP calls. Use for successive shell snippets and long builds or tests without polling.
---

## Run in the persistent Bash

Call `run` directly, outside code-mode cells, for authorized stateful shell work
and long builds, tests or waits. Avoid chaining short read-only `sed`/`cat`/`rg`
inspections into `blocking-shell` when ordinary shell or targeted reads suffice.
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
Without a selection or after deletion, `run` creates storage automatically.
`SCRATCH_DIR` is exported on every call.
`workdir="$SCRATCH_DIR"` and its subdirectories are supported.
Use the returned scratch_ref with Scratch delete when logs are no longer needed.
An active execution holds a lease. Move cwd out of storage before deleting it.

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
session_memory_peak_bytes covers the entire Bash lifetime. Missing counters are
null. Investigate accounting_error or cleanup_error before relying on
measurements or cleanup.

The initial memory limit is 8 GiB for Bash and descendants. A changed memory
limit persists.

Ordinary nonzero exit status retains state. Shell exit (including exec or errexit),
timeout, cancellation and OOM stop the entire cgroup (`KillMode=control-group`)
and lose state. After `state_lost`, call `reset` and restore only needed setup.
Reset stops descendants and clears Bash state, retaining omitted cwd/login/memory
settings and all saved results. Invalid paths do not discard a live shell. Server
restart loses Bash state; compaction alone does not.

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
An optional suggestion about repeated long commands is advisory.

Background jobs share the session cgroup and persist until they end, reset,
`state_lost` (timeout/cancellation/OOM/exit) or server shutdown. Do not mix
cancel-on-signal background commands (such as `codex-control job steer`) with
short-timeout runs. Commands have no interactive stdin or PTY. FD 197/198 and
names beginning `__blocking_shell_` are reserved for the driver. Do not modify
them.

## Wait for an already running command

One run call with `tail --pid=PID -f /dev/null` (GNU tail) can wait for an existing
OS process without polling. Use the actual process PID, not an exec session ID
or persistent shell PID. Then read the original session's output once.
The wait's success confirms only that the PID vanished; its limits and resource
statistics apply to the waiting process, not the original work.
