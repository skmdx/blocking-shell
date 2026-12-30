# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.12,<2", "tiktoken>=0.12,<1", "tree-sitter>=0.25,<0.26", "tree-sitter-bash>=0.25,<0.26"]
# ///
"""Exercise suggestions through real MCP, SQLite, and systemd execution."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scratch_space import ScratchSpace
from test_repl import call
from test_patterns import python_command


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--plugin', type=Path, default=Path(__file__).resolve().parents[1])
    plugin = parser.parse_args().plugin.resolve()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        space = ScratchSpace(root, 'one')
        scratch = space.create()
        env = dict(os.environ, SCRATCH_ROOT=directory, CODEX_THREAD_ID='one',
                   BLOCKING_SHELL_STATE_DIR=str(root/'state'))

        @asynccontextmanager
        async def connect():
            async with stdio_client(StdioServerParameters(
                    command=sys.executable, args=[str(plugin/'server.py')], env=env)) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session

        arguments = dict(cmd=python_command(), workdir=directory, scratch_ref=scratch['scratch_ref'],
                         memory_max_mib=64, max_output_tokens=30)
        async with connect() as session:
            first = await call(session, 'run', arguments)
            assert first['exit_code'] == 0 and 'suggestion' not in first, first
            await call(session, 'run', dict(arguments, workdir='relative'), error=True)
            second = await call(session, 'run', dict(arguments, cmd=python_command(1)))
            assert 'suggestion' not in second, second

        async with connect() as session:
            third = await call(session, 'rerun')
            assert third['exit_code'] == 0 and 'suggestion' in third, third
            assert await call(session, 'result') == third
            third_detail = await call(session, 'result', dict(detail=True))
            saved = json.loads(Path(third_detail['result_path']).read_text())
            assert saved['suggestion'] == third['suggestion']
            assert saved['suggestion_error'] is None
            assert saved['memory_swap_max_bytes'] is None
            assert saved['accounting_error'] is None and saved['cleanup_error'] is None
            assert saved['io_read_bytes'] is not None and saved['io_write_bytes'] is not None
            fourth = await call(session, 'rerun')
            assert 'suggestion' not in fourth, fourth
            isolated = await call(session, 'run', arguments, owner='two')
            assert 'suggestion' not in isolated, isolated
            # Concurrent accepted calls can cross the threshold only once.
            results = await asyncio.gather(*(call(session, 'run', arguments, owner='two') for _ in range(2)))
            assert sum('suggestion' in result for result in results) == 1, results
        assert not space.delete().get('skipped_active')
    await check_suggestion_failure_preserves_result(plugin)
    await check_live_plugin_removal_survives(plugin)
    print('MCP suggestions: third call, restart, rerun, recovery, isolation, concurrency, failure isolation and live removal passed')


async def check_suggestion_failure_preserves_result(plugin: Path):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        space = ScratchSpace(root, 'err')
        scratch = space.create()
        env = dict(os.environ, CODEX_WORK=directory, SCRATCH_ROOT=directory,
                   CODEX_THREAD_ID='err', BLOCKING_SHELL_STATE_DIR=str(root/'state'))
        bootstrap = '\n'.join([
            'import asyncio, os, sys',
            f'sys.path.insert(0, {str(plugin)!r})',
            'import server',
            'def boom(*args, **kwargs):',
            '    raise RuntimeError("suggestion boom")',
            'server.SessionState.suggestion = boom',
            'os.chdir(server.DEFAULT_WORKDIR)',
            'asyncio.run(server.serve())',
        ])
        async with stdio_client(StdioServerParameters(
                command=sys.executable, args=['-c', bootstrap], env=env)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                ran = await call(session, 'run', dict(
                    cmd='keep=alive; echo surviving-result', workdir=directory,
                    scratch_ref=scratch['scratch_ref']), owner='err')
                assert ran['exit_code'] == 0 and ran['output_tail'] == 'surviving-result\n', ran
                assert 'suggestion' not in ran, ran
                assert ran['suggestion_error'] == 'RuntimeError: suggestion boom', ran
                recovered = await call(session, 'result', owner='err')
                assert recovered == ran, (recovered, ran)
                detail = await call(session, 'result', dict(detail=True), owner='err')
                saved = json.loads(Path(detail['result_path']).read_text())
                assert saved['exit_code'] == 0 and saved['output_tail'] == 'surviving-result\n', saved
                assert saved['suggestion'] is None, saved
                assert saved['suggestion_error'] == 'RuntimeError: suggestion boom', saved
                follow = await call(session, 'run', dict(cmd='echo "$keep"'), owner='err')
                assert follow['exit_code'] == 0 and follow['output_tail'] == 'alive\n', follow
        assert not space.delete().get('skipped_active')


async def check_live_plugin_removal_survives(plugin: Path):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        copied = root / 'plugin-copy'
        copied.mkdir()
        for source in plugin.glob('*.py'):
            shutil.copy2(source, copied / source.name)
        space = ScratchSpace(root, 'live')
        scratch = space.create()
        env = dict(os.environ, CODEX_WORK=directory, SCRATCH_ROOT=directory,
                   CODEX_THREAD_ID='live', BLOCKING_SHELL_STATE_DIR=str(root/'state'))
        async with stdio_client(StdioServerParameters(
                command=sys.executable, args=[str(copied/'server.py')], env=env)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                warmup = await call(session, 'run', dict(
                    cmd='echo before-removal', workdir=directory,
                    scratch_ref=scratch['scratch_ref']), owner='live')
                assert warmup['exit_code'] == 0 and warmup['output_tail'] == 'before-removal\n', warmup
                # Simulate plugin cache rotation deleting the running server's source directory.
                shutil.rmtree(copied)
                assert not copied.exists()
                results = []
                for idx in range(3):
                    res = await call(session, 'run', dict(
                        cmd=python_command(idx), workdir=directory,
                        scratch_ref=scratch['scratch_ref'], memory_max_mib=64, max_output_tokens=30),
                        owner='live')
                    assert res['exit_code'] == 0 and 'suggestion_error' not in res, res
                    results.append(res)
                assert 'suggestion' in results[-1], results[-1]
                assert await call(session, 'result', owner='live') == results[-1]
        assert not space.delete().get('skipped_active')


if __name__ == '__main__':
    asyncio.run(main())
