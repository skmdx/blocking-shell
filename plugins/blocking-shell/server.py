# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.12,<2", "tiktoken>=0.12,<1", "tree-sitter>=0.25,<0.26", "tree-sitter-bash>=0.25,<0.26"]
# ///
"""Persistent Bash execution with blocking replies and durable results."""
import asyncio
from contextlib import ExitStack, asynccontextmanager
import fcntl
import json
import logging
import os
from pathlib import Path
import signal
import time
from typing import Annotated

import anyio
import tiktoken
from pydantic import Field
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from scratch_space import ScratchSpace
from session_state import SessionState
from shell_session import ShellSession, command_source, counter, metrics, snapshot

DEFAULT_WORKDIR = Path(os.environ.get('CODEX_WORK', Path.home() / 'codex-work'))
METRICS_ELAPSED_THRESHOLD = 5.0
METRICS_CPU_THRESHOLD = 5.0
METRICS_IO_THRESHOLD = 64 * 1024 * 1024
sessions: dict[str, ShellSession] = {}
terminating = False
logger = logging.getLogger('blocking-shell')


@asynccontextmanager
async def lifespan(app):
    try:
        yield
    finally:
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*(shell.close() for shell in list(sessions.values())),
                                 return_exceptions=True)
            sessions.clear()
        if terminating:
            # The SDK's stdin reader can be blocked in a worker thread. All
            # requests and shells are finalized here; do not wait for more stdin.
            os._exit(128 + signal.SIGTERM)


mcp = FastMCP("blocking-shell", lifespan=lifespan)
encoding = tiktoken.get_encoding("o200k_base")
max_token_bytes = max(map(len, encoding.token_byte_values()))


def meta_values(ctx: Context) -> dict:
    meta = ctx.request_context.meta
    return meta.model_dump() if meta else {}


def session_state(ctx: Context) -> SessionState:
    values = meta_values(ctx)
    return SessionState(values.get('threadId', values.get(
        'antigravity.google/conversation_id', os.environ.get('CODEX_THREAD_ID'))))


def codex_thread_id(ctx: Context) -> str | None:
    thread_id = meta_values(ctx).get('threadId')
    if isinstance(thread_id, str) and thread_id.strip():
        return thread_id
    fallback = os.environ.get('CODEX_THREAD_ID')
    return fallback if fallback and fallback.strip() else None


def session_shell(ctx: Context, state: SessionState) -> ShellSession:
    thread_id = codex_thread_id(ctx)
    shell = sessions.get(state.session)
    if shell is None:
        shell = ShellSession(DEFAULT_WORKDIR, codex_thread_id=thread_id)
        sessions[state.session] = shell
    elif thread_id is not None:
        shell.codex_thread_id = thread_id
    return shell


def antigravity(ctx: Context) -> bool:
    return 'antigravity.google/conversation_id' in meta_values(ctx)


def reply(ctx: Context, data: dict, error: bool = False) -> CallToolResult:
    # Antigravity currently exposes only content to its model. Send the same
    # payload once in the representation the calling host actually consumes.
    if antigravity(ctx):
        return CallToolResult(content=[TextContent(type='text', text=json.dumps(
            data, ensure_ascii=False, separators=(',', ':')))], isError=error)
    return CallToolResult(content=[], structuredContent=data, isError=error)


def output_tail(log: Path, budget: int) -> tuple[str, int, bool]:
    size = log.stat().st_size
    if budget == 0:
        return "", 0, size > 0
    # No budget-sized token sequence can exceed this vocabulary-derived bound.
    # Extra bytes cover a UTF-8 character crossing the read boundary.
    with log.open("rb") as reader:
        start = max(0, size - budget * max_token_bytes - 3)
        reader.seek(start)
        tail = reader.read().decode("utf-8", errors="replace")
    tokens = encoding.encode_ordinary(tail)
    truncated = start > 0 or len(tokens) > budget
    if len(tokens) > budget:
        tail = encoding.decode(tokens[-budget:], errors="ignore")
        tokens = encoding.encode_ordinary(tail)
        # Decoding a partial character can change tokenization at the boundary.
        while len(tokens) > budget:
            tail = tail[1:]
            tokens = encoding.encode_ordinary(tail)
    return tail, len(tokens), truncated



def rounded_cpu(value: float | None) -> float | None:
    return round(value, 3) if value is not None else None


def include_metrics(data: dict) -> bool:
    if data.get('state_lost') or data.get('status') == 'timeout' or data.get('accounting_error'):
        return True
    if (data.get('elapsed_seconds') or 0) >= METRICS_ELAPSED_THRESHOLD:
        return True
    if (data.get('cpu_seconds') or 0) >= METRICS_CPU_THRESHOLD:
        return True
    io_total = (data.get('io_read_bytes') or 0) + (data.get('io_write_bytes') or 0)
    return io_total >= METRICS_IO_THRESHOLD


def summarize(data: dict, detail: bool = False) -> dict:
    summary: dict = {'run_ref': data['run_ref']}
    if detail or data.get('status') != 'completed':
        summary['status'] = data['status']
    if data.get('exit_code') is not None:
        summary['exit_code'] = data['exit_code']
    if data.get('output_tail'):
        summary['output_tail'] = data['output_tail']
    if data.get('output_truncated'):
        summary['output_truncated'] = True
    if detail or data.get('workdir_changed', True):
        if 'workdir' in data:
            summary['workdir'] = data['workdir']
    if detail or data.get('scratch_changed', True):
        if 'scratch_ref' in data:
            summary['scratch_ref'] = data['scratch_ref']
    if detail or data.get('output_truncated'):
        if 'log_path' in data:
            summary['log_path'] = data['log_path']
    if detail:
        for key in ('result_path', 'unit', 'pid'):
            if key in data:
                summary[key] = data[key]
    if detail or include_metrics(data):
        if 'elapsed_seconds' in data:
            summary['elapsed_seconds'] = data['elapsed_seconds']
        if 'cpu_seconds' in data:
            summary['cpu_seconds'] = rounded_cpu(data['cpu_seconds'])
        for key in ('session_memory_peak_bytes', 'io_read_bytes', 'io_write_bytes'):
            if key in data:
                summary[key] = data[key]
    for key in ('state_lost', 'accounting_error', 'cleanup_error', 'suggestion', 'suggestion_error'):
        if data.get(key):
            summary[key] = data[key]
    if detail or data.get('state_lost'):
        if data.get('unit_result') is not None:
            summary['unit_result'] = data['unit_result']
        if data.get('systemd_log_path'):
            summary['systemd_log_path'] = data['systemd_log_path']
    return summary


SCRATCH_VARS = ('$SCRATCH_DIR', '${SCRATCH_DIR}')


def uses_scratch_var(value: str) -> bool:
    return any(value == var or value.startswith(var + '/') for var in SCRATCH_VARS)


def work_directory(value: str | None, scratch: Path | None) -> Path | None:
    if value is None:
        return None
    if scratch is not None:
        for variable in SCRATCH_VARS:
            if value == variable or value.startswith(variable + '/'):
                value = str(scratch) + value[len(variable):]
                break
    path = Path(value)
    if not path.is_absolute() or not path.is_dir():
        detail = ' after scratch expansion' if scratch is not None else ''
        raise ValueError(f'workdir must be an existing absolute directory{detail}')
    return path


def lease_scratch(stack: ExitStack, shell: ShellSession, state: SessionState,
                  requested: str | None) -> tuple[str, Path, bool]:
    space = ScratchSpace(session=state.session)

    def acquire(ref: str) -> tuple[str, Path]:
        return ref, stack.enter_context(space.lease(ref))

    if requested is not None:
        ref, logs = acquire(requested)
        return ref, logs, False
    candidate = shell.scratch_ref
    if candidate is None:
        previous = state.command()
        if previous is not None:
            candidate = previous.get('scratch_ref')
    if candidate is not None:
        try:
            ref, logs = acquire(candidate)
            return ref, logs, False
        except (ValueError, FileNotFoundError):
            pass
    fresh = space.create()['scratch_ref']
    try:
        ref, logs = acquire(fresh)
    except BaseException:
        space.delete([fresh])
        raise
    return ref, logs, True


def write_result(out: Path, data: dict) -> None:
    pending = out / 'result.pending'
    pending.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    pending.replace(out / 'result.json')


def attach_suggestion(state: SessionState, out: Path, data: dict,
                      cmd: str, workdir: str) -> None:
    """Compute optional advisory suggestion after core result.json is durable."""
    try:
        suggestion = state.suggestion(cmd, workdir, 'bash')
    except Exception as exc:
        detail = f'{type(exc).__name__}: {exc}' if str(exc) else type(exc).__name__
        logger.exception('Advisory suggestion failed for run_ref=%s', data['run_ref'])
        data['suggestion_error'] = detail
        write_result(out, data)
        return
    if suggestion is not None:
        data['suggestion'] = suggestion
        write_result(out, data)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=True))
async def run(
    cmd: Annotated[str, Field(description="Bash code; variables, exports, functions and cd persist.")],
    ctx: Context,
    workdir: Annotated[str | None, Field(
        description="Optional cd before execution; absolute path or $SCRATCH_DIR[/subdir].")] = None,
    scratch_ref: Annotated[str | None, Field(
        description="Set Scratch storage for this and later runs. Omit to reuse it or create if missing.")] = None,
    max_output_tokens: Annotated[int, Field(ge=0, strict=True,
        description="Returned log tail token limit, default 1000; read log_path when output_truncated is true.")] = 1000,
    timeout_seconds: Annotated[int, Field(ge=1, le=86400, strict=True,
        description="Foreground execution deadline in seconds (default 30; timeout stops the cgroup and loses state). Set explicitly for longer runs.")] = 30,
    memory_max_mib: Annotated[int | None, Field(ge=1, strict=True,
        description="Persistent shell and descendants' limit; initially 8192 MiB, then retained.")] = None,
) -> CallToolResult:
    """Run Bash and wait for completion. Usually pass only cmd.

    Use for long builds, tests or non-polling process waits (`tail --pid=PID -f
    /dev/null`), and for workflows that genuinely share persistent Bash state
    (variables, functions, sourced env, cwd). Do not use for one-off file reads,
    short inspections, chained reads that truncate output, or shell `sleep`
    timers. One noninteractive Bash per conversation; calls serialize. Startup
    files and BASH_ENV run once. Use export, source, cd, unset, declare -p and
    declare -f directly. Default cwd is CODEX_WORK or ~/codex-work. No stdin or
    PTY.
    Returns compact structured output: omitted status means completed, omitted
    output_tail/output_truncated mean empty/complete output, workdir and
    scratch_ref appear on first use or change, log_path appears on truncation
    (read log_path instead of re-running), and CPU/IO/memory/elapsed metrics
    attach on long/heavy/lost runs. Full logs and result.json stay on disk; use
    result(detail=true) for paths, unit, pid and metrics on short runs.
    Set timeout_seconds explicitly for work over 30s: timeout, cancellation,
    OOM or shell exit stop the entire cgroup (including background or
    cancel-on-signal descendants) and lose state; call reset afterward. Avoid
    mixing cancel-on-signal background commands with short-timeout runs. Server
    restart loses shell state; compaction retains it while the server lives.
    Scratch storage (explicit or auto-created) is conversation-owned and
    persists across reset/restart for logs and result(); do not delete the
    active $SCRATCH_DIR mid-task—clean up once with Scratch delete after all
    runs and log reads finish (goal sessions auto-clean on goal completion).
    """
    if '\0' in cmd:
        raise ValueError('cmd must not contain NUL')
    state = session_state(ctx)
    shell = session_shell(ctx, state)
    async with shell.lock:
        if shell.lost:
            raise ValueError(f'Bash state lost ({shell.lost}); call reset before run')
        if shell.unit and shell.dead is not None and shell.dead.done():
            shell.lost = 'shell exited'
            with anyio.CancelScope(shield=True):
                await shell.close()
            raise ValueError('Bash state lost (shell exited); call reset before run')
        if workdir is None and not shell.cwd_exists():
            raise ValueError(
                f'Current working directory no longer exists ({shell.workdir}); '
                'pass an existing workdir (for example "$SCRATCH_DIR" or an absolute path) '
                'or call reset(workdir=...).'
            )
        if workdir is not None and not uses_scratch_var(workdir):
            work_directory(workdir, None)
        created_ref: str | None = None
        accepted = False
        try:
            with ExitStack() as stack:
                ref, logs, created = lease_scratch(stack, shell, state, scratch_ref)
                if created:
                    created_ref = ref
                work = work_directory(workdir, logs)
                prev_workdir, prev_memory = shell.workdir, shell.memory_max_mib
                starting = not shell.unit
                if starting and work:
                    shell.workdir = work
                if starting and memory_max_mib is not None:
                    shell.memory_max_mib = memory_max_mib
                try:
                    await shell.start()
                except BaseException:
                    if starting:
                        shell.workdir, shell.memory_max_mib = prev_workdir, prev_memory
                    with anyio.CancelScope(shield=True):
                        await shell.close()
                    raise
                before = await shell.limits(memory_max_mib)
                unit = shell.unit
                assert unit is not None
                started = time.monotonic()
                arguments = dict(cmd=cmd, workdir=workdir, scratch_ref=ref,
                                 max_output_tokens=max_output_tokens, timeout_seconds=timeout_seconds,
                                 memory_max_mib=shell.memory_max_mib)
                out = state.accept(arguments, logs, dict(scratch_ref=ref, unit=shell.unit,
                                                        started=started, before=before))
                accepted = True
                shell.scratch_ref = ref
                with (out / 'active.lock').open('wb') as owner:
                    fcntl.flock(owner, fcntl.LOCK_EX)
                    log = out / 'output.log'
                    log.touch()
                    (out / 'command.bash').write_text(command_source(cmd, work, logs))
                    data: dict = dict(run_ref=out.name.removeprefix('blocking-shell-'),
                                state='finished', scratch_ref=ref, unit=shell.unit,
                                log_path=str(log), result_path=str(out / 'result.json'),
                                systemd_log_path=None, arguments=arguments)
                    status, exit_code, lost = 'completed', None, None
                    try:
                        await shell.arm_deadline(timeout_seconds)
                        async with asyncio.timeout(timeout_seconds):
                            exit_code, cwd = await shell.execute(out)
                        shell.workdir = Path(cwd)
                        if exit_code:
                            status = 'failed'
                    except TimeoutError:
                        status, lost = 'timeout', 'execution deadline exceeded'
                    except (EOFError, ConnectionError, asyncio.IncompleteReadError) as error:
                        status, lost = 'failed', str(error) or 'Bash exited'
                    except asyncio.CancelledError:
                        status, lost = 'cancelled', 'execution cancelled'
                        raise
                    except Exception:
                        status, lost = 'failed', 'execution control failed'
                        raise
                    finally:
                        with anyio.CancelScope(shield=True):
                            after, accounting_error = await snapshot(shell.env, unit)
                            if lost and status == 'failed':
                                code = counter(after, 'ExecMainStatus')
                                if after.get('ExecMainCode') in ('2', '3') and code is not None:
                                    code = -code
                                exit_code = code if after.get('ExecMainCode') != '0' else None
                                if after.get('Result') == 'timeout':
                                    status = 'timeout'
                            cleanup_error = None
                            if not lost:
                                cleanup_error = await shell.idle()
                                if cleanup_error:
                                    lost = 'could not clear execution deadline'
                            if lost:
                                assert shell.runtime is not None
                                shell.lost = lost
                                systemd_log = out / 'systemd.log'
                                systemd_log.write_text(
                                    (shell.runtime / 'systemd.log').read_text() +
                                    (shell.runtime / 'startup.log').read_text() +
                                    json.dumps(after, indent=2))
                                data['systemd_log_path'] = str(systemd_log)
                                cleanup_error = await shell.close() or cleanup_error
                            tail, count, truncated = output_tail(log, max_output_tokens)
                            current_workdir = str(shell.workdir)
                            data.update(status=status, exit_code=exit_code, state_lost=lost,
                                        elapsed_seconds=round(time.monotonic() - started, 3),
                                        **metrics(before, after), output_tail=tail,
                                        output_tokens=count, output_truncated=truncated,
                                        workdir=current_workdir,
                                        workdir_changed=current_workdir != shell.reported_workdir,
                                        scratch_changed=ref != shell.reported_scratch_ref,
                                        accounting_error=accounting_error,
                                        cleanup_error=cleanup_error, unit_result=after.get('Result'),
                                        properties=after, timeout_seconds=timeout_seconds,
                                        memory_max_bytes=counter(after, 'MemoryMax'),
                                        memory_swap_max_bytes=counter(after, 'MemorySwapMax'),
                                        control_group=after.get('ControlGroup'),
                                        output_bytes=log.stat().st_size, output_token_encoding='o200k_base',
                                        suggestion=None, suggestion_error=None)
                            write_result(out, data)
                    attach_suggestion(state, out, data, cmd, str(work or shell.workdir))
                    shell.reported_workdir = str(shell.workdir)
                    shell.reported_scratch_ref = ref
                    return reply(ctx, summarize(data))
        finally:
            if created_ref is not None and not accepted:
                ScratchSpace(session=state.session).delete([created_ref])


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
async def result(
    ctx: Context,
    run_ref: str | None = None,
    detail: Annotated[bool, Field(
        description="Include full paths, unit, pid, workdir, scratch_ref and resource metrics.")] = False,
) -> CallToolResult:
    """Recover a result or fetch full metadata; omit run_ref for the last accepted call.

    Finished results match run by default; pass detail=true for result_path,
    log_path, unit, pid, workdir, scratch_ref and resource metrics. Unfinished
    or missing runs set state to running, unknown or expired. History survives
    server restart; missing logs or ownership never imply success. Use after
    transport failure or when detailed metadata is needed, not for polling.
    """
    record = session_state(ctx).execution(run_ref)
    reference = record['run_ref']
    try:
        with ScratchSpace().lease(record['scratch_ref']) as logs:
            out = logs / ('blocking-shell-' + reference)
            saved = out / 'result.json'
            if not out.is_dir():
                return reply(ctx, dict(run_ref=reference, state='expired'))
            if saved.exists():
                return reply(ctx, summarize(json.loads(saved.read_text()), detail=detail))
            with (out / 'active.lock').open('rb') as owner:
                try:
                    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    active = True
                else:
                    active = False
            if not active:
                return reply(ctx, dict(run_ref=reference, state='unknown',
                                       reason='No saved result and no active request owner'))
            after, error = await snapshot(dict(os.environ), record['unit'])
            if saved.exists():
                return reply(ctx, summarize(json.loads(saved.read_text()), detail=detail))
            tail, _, truncated = output_tail(out / 'output.log',
                record.get('arguments', {}).get('max_output_tokens', 1000))
            measured = metrics(record.get('before', {}), after)
            data: dict = dict(run_ref=reference, state='running')
            if record.get('started') is not None:
                data['elapsed_seconds'] = round(time.monotonic() - record['started'], 3)
            data['cpu_seconds'] = rounded_cpu(measured['cpu_seconds'])
            data['session_memory_peak_bytes'] = measured['session_memory_peak_bytes']
            data['io_read_bytes'] = measured['io_read_bytes']
            data['io_write_bytes'] = measured['io_write_bytes']
            if tail:
                data['output_tail'] = tail
            if truncated:
                data['output_truncated'] = True
            if detail or truncated:
                data['log_path'] = str(out / 'output.log')
            if detail:
                data.update(result_path=str(saved), scratch_ref=record['scratch_ref'],
                            unit=record['unit'], pid=measured['pid'])
            if error:
                data['accounting_error'] = error
            return reply(ctx, data)
    except (ValueError, FileNotFoundError):
        return reply(ctx, dict(run_ref=reference, state='expired'))


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=True))
async def rerun(ctx: Context, run_ref: str | None = None, scratch_ref: str | None = None) -> CallToolResult:
    """Repeat the last or selected command in current Bash state, with fresh logs.

    Saved cmd and run settings survive server restart. Repeats side effects.
    Uses saved scratch_ref unless overridden. Following runs reuse that storage.
    Invalid requests do not replace history.
    """
    state = session_state(ctx)
    arguments = state.command() if run_ref is None else state.execution(run_ref).get('arguments')
    if arguments is None:
        if run_ref is None:
            raise ValueError('No previous blocking-shell command in this conversation')
        raise ValueError('This execution has no saved run settings; cannot rerun by ID')
    # Retained histories may predate the Bash-only API.
    arguments = {key: value for key, value in arguments.items()
                 if key not in ('shell', 'login')}
    if scratch_ref is not None:
        arguments['scratch_ref'] = scratch_ref
    return await run(ctx=ctx, **arguments)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=False))
async def reset(
    ctx: Context,
    workdir: str | None = None,
    login: bool | None = None,
    memory_max_mib: Annotated[int | None, Field(ge=1, strict=True)] = None,
) -> CallToolResult:
    """Restart this conversation's Bash and stop its descendants; discard live state.

    Omitted settings retain cwd, login choice and memory limit (initially true,
    8192 MiB). workdir must be absolute. Rereads startup files and BASH_ENV.
    Invalid settings leave the shell intact. Saved results/history remain.
    """
    state = session_state(ctx)
    shell = session_shell(ctx, state)
    async with shell.lock:
        work = work_directory(workdir, None) if workdir is not None else shell.workdir
        assert work is not None
        if not work.is_dir():
            raise ValueError('workdir must be an existing absolute directory')
        previous, accounting_error = await snapshot(shell.env, shell.unit) if shell.unit else ({}, None)
        error = None
        with anyio.CancelScope(shield=True):
            error = await shell.close()
        if error:
            shell.lost = 'reset cleanup failed'
            raise RuntimeError(error)
        shell.workdir = work
        if login is not None:
            shell.login = login
        if memory_max_mib is not None:
            shell.memory_max_mib = memory_max_mib
        shell.lost = None
        try:
            await shell.start()
        except BaseException:
            with anyio.CancelScope(shield=True):
                await shell.close()
            raise
        shell.reported_workdir = str(shell.workdir)
        data: dict = dict(workdir=str(shell.workdir), login=shell.login,
                          memory_max_mib=shell.memory_max_mib)
        if previous:
            data['previous_io_read_bytes'] = counter(previous, 'IOReadBytes')
            data['previous_io_write_bytes'] = counter(previous, 'IOWriteBytes')
        if accounting_error:
            data['accounting_error'] = accounting_error
        return reply(ctx, data)


async def serve():
    task = asyncio.current_task()
    assert task is not None

    def terminate():
        global terminating
        terminating = True
        task.cancel()

    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, terminate)
    try:
        await mcp.run_stdio_async()
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    DEFAULT_WORKDIR.mkdir(parents=True, exist_ok=True)
    os.chdir(DEFAULT_WORKDIR)
    Path(os.environ.get('SCRATCH_ROOT', DEFAULT_WORKDIR / 'tmp')).mkdir(
        parents=True, exist_ok=True, mode=0o700)
    asyncio.run(serve())
