# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.12,<2", "tiktoken>=0.12,<1", "tree-sitter>=0.25,<0.26", "tree-sitter-bash>=0.25,<0.26"]
# ///
"""Regression tests for Scratch ownership, deleted cwd recovery, and teardown."""
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
import uuid

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
from scratch_space import ScratchSpace
from shell_session import ShellSession, startup_environment


async def call(session: ClientSession, name: str, arguments: dict | None = None,
               owner: str = 'one', error: bool = False):
    value = await session.call_tool(name, arguments or {}, meta={'threadId': owner})
    assert bool(value.isError) == error, value
    if error:
        return value
    assert value.content == [] and value.structuredContent is not None, value
    return value.structuredContent


def error_text(result) -> str:
    return '\n'.join(getattr(item, 'text', '') for item in result.content)


@asynccontextmanager
async def server_session(root: Path):
    work = root / 'work'
    tmp = root / 'tmp'
    codex = root / 'codex'
    work.mkdir(exist_ok=True)
    tmp.mkdir(exist_ok=True)
    codex.mkdir(exist_ok=True)
    env = dict(
        os.environ,
        CODEX_WORK=str(work),
        SCRATCH_ROOT=str(tmp),
        CODEX_HOME=str(codex),
        BLOCKING_SHELL_STATE_DIR=str(root / 'state'),
        BASH_ENV='',
    )
    env.pop('CODEX_THREAD_ID', None)
    async with stdio_client(StdioServerParameters(
            command=sys.executable, args=[str(PLUGIN / 'server.py')], env=env)) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            yield session, work, tmp


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_pre_accept_rollback_and_explicit_scratch_preservation(self):
        with tempfile.TemporaryDirectory(prefix='bs-life-') as directory:
            root = Path(directory)
            async with server_session(root) as (session, _work, tmp):
                space = ScratchSpace(tmp, 'rollback')
                await call(session, 'run', dict(cmd='true', workdir='/nonexistent-blocking-shell-dir'),
                           owner='rollback', error=True)
                self.assertEqual(space.list()['directories'], [])

                await call(session, 'run', dict(cmd='true', workdir='$SCRATCH_DIR/missing'),
                           owner='rollback', error=True)
                self.assertEqual(space.list()['directories'], [])

                explicit = space.create()
                await call(session, 'run', dict(
                    cmd='true', scratch_ref=explicit['scratch_ref'], workdir='$SCRATCH_DIR/missing'),
                    owner='rollback', error=True)
                self.assertEqual(space.list()['directories'], [explicit])
            self.assertEqual(list((root / 'tmp').glob('blocking-shell-*')), [])

    async def test_external_scratch_delete_outside_and_inside_cwd(self):
        with tempfile.TemporaryDirectory(prefix='bs-life-') as directory:
            root = Path(directory)
            async with server_session(root) as (session, work, tmp):
                # 1. cwd outside $SCRATCH_DIR: next run allocates fresh Scratch and preserves Bash state.
                outside = ScratchSpace(tmp, 'outside')
                first = await call(session, 'run', dict(cmd='kept=42; printf "%s" "$SCRATCH_DIR"'),
                                   owner='outside')
                s1 = first['scratch_ref']
                self.assertEqual(outside.delete([s1]), {'deleted': [s1]})
                self.assertEqual(outside.delete([s1]), {'deleted': [], 'missing': [s1]})
                self.assertEqual((await call(session, 'result', owner='outside'))['state'], 'expired')

                second = await call(
                    session, 'run',
                    dict(cmd='test -d "$SCRATCH_DIR" && printf "%s|%s" "$kept" "$SCRATCH_DIR"'),
                    owner='outside',
                )
                s2 = second['scratch_ref']
                self.assertNotEqual(s2, s1)
                self.assertTrue(second['output_tail'].startswith('42|'), second)
                self.assertTrue(Path(second['output_tail'].split('|', 1)[1]).is_dir())

                # 2. cwd inside $SCRATCH_DIR: deleting it blocks cwd-less runs without leaking Scratch or state.
                inside = ScratchSpace(tmp, 'inside')
                entered = await call(
                    session, 'run',
                    dict(cmd='kept=99; mkdir -p "$SCRATCH_DIR/sub" && cd "$SCRATCH_DIR/sub" && pwd'),
                    owner='inside',
                )
                s_in = entered['scratch_ref']
                self.assertEqual(inside.delete([s_in]), {'deleted': [s_in]})

                blocked = await call(session, 'run', dict(cmd='echo should-not-run'),
                                     owner='inside', error=True)
                self.assertIn('workdir', error_text(blocked).lower())
                self.assertEqual(inside.list()['directories'], [])

                recovered = await call(
                    session, 'run',
                    dict(cmd='printf "%s|%s|%s" "$kept" "$PWD" "$SCRATCH_DIR"', workdir='$SCRATCH_DIR'),
                    owner='inside',
                )
                s_new = recovered['scratch_ref']
                self.assertNotEqual(s_new, s_in)
                kept, pwd_val, scratch_val = recovered['output_tail'].split('|')
                self.assertEqual(kept, '99')
                self.assertEqual(pwd_val, scratch_val)
                self.assertEqual(recovered['workdir'], scratch_val)

                # Delete again and recover with an explicit absolute workdir outside Scratch.
                self.assertEqual(inside.delete([s_new]), {'deleted': [s_new]})
                await call(session, 'run', dict(cmd='echo blocked-again'), owner='inside', error=True)
                self.assertEqual(inside.list()['directories'], [])

                escaped = await call(
                    session, 'run',
                    dict(cmd='printf "%s|%s" "$kept" "$PWD"', workdir=str(work)),
                    owner='inside',
                )
                self.assertEqual(escaped['output_tail'], f'99|{work}')
                self.assertEqual(escaped['workdir'], str(work))

                # 3. Deleted and recreated non-scratch cwd: unlinked inode must be detected.
                ephemeral = work / 'ephemeral'
                ephemeral.mkdir()
                await call(session, 'run', dict(cmd='kept=77', workdir=str(ephemeral)), owner='recreated')
                ephemeral.rmdir()
                ephemeral.mkdir()
                stale = await call(session, 'run', dict(cmd='touch should-not-run'),
                                   owner='recreated', error=True)
                self.assertIn('workdir', error_text(stale).lower())
                fixed = await call(
                    session, 'run',
                    dict(cmd='touch ok && printf "%s" "$kept"', workdir=str(ephemeral)),
                    owner='recreated',
                )
                self.assertEqual(fixed['output_tail'], '77')
                self.assertTrue((ephemeral / 'ok').is_file())

                # 4. reset(workdir='$SCRATCH_DIR') must fail instead of expanding to CODEX_WORK.
                bad_reset = await call(session, 'reset', dict(workdir='$SCRATCH_DIR'),
                                       owner='outside', error=True)
                self.assertIn('workdir', error_text(bad_reset).lower())
            self.assertEqual(list((root / 'tmp').glob('blocking-shell-*')), [])

    async def test_idle_bash_death_cleans_cgroup_and_recovers(self):
        with tempfile.TemporaryDirectory(prefix='bs-life-') as directory:
            root = Path(directory)
            async with server_session(root) as (session, _work, tmp):
                started = await call(session, 'run', dict(cmd='sleep 60 & echo "$!"'), owner='killed')
                child_pid = int(started['output_tail'].strip())
                detail = await call(session, 'result', dict(detail=True), owner='killed')
                bash_pid = detail['pid']
                self.assertTrue(Path(f'/proc/{bash_pid}').exists())
                self.assertTrue(Path(f'/proc/{child_pid}').exists())

                os.kill(bash_pid, signal.SIGKILL)
                async with asyncio.timeout(5):
                    while Path(f'/proc/{bash_pid}').exists():
                        await asyncio.sleep(0.02)

                lost = await call(session, 'run', dict(cmd='echo after-kill'), owner='killed', error=True)
                self.assertIn('state lost', error_text(lost).lower())
                self.assertFalse(Path(f'/proc/{child_pid}').exists())
                self.assertEqual(list(tmp.glob('blocking-shell-*')), [])

                await call(session, 'reset', dict(login=False), owner='killed')
                recovered = await call(session, 'run', dict(cmd='echo recovered'), owner='killed')
                self.assertEqual(recovered['output_tail'], 'recovered\n')
            self.assertEqual(list((root / 'tmp').glob('blocking-shell-*')), [])

    async def test_multi_session_shutdown_stops_cgroups_and_preserves_logs(self):
        with tempfile.TemporaryDirectory(prefix='bs-life-') as directory:
            root = Path(directory)
            pids: list[int] = []
            refs: dict[str, str] = {}
            async with server_session(root) as (session, _work, _tmp):
                for owner in ('alpha', 'beta'):
                    res = await call(session, 'run', dict(cmd='sleep 60 & echo "$!"'), owner=owner)
                    detail = await call(session, 'result', dict(detail=True), owner=owner)
                    child_pid = int(res['output_tail'].strip())
                    pids.extend([detail['pid'], child_pid])
                    refs[owner] = res['run_ref']
                    self.assertTrue(Path(f'/proc/{detail["pid"]}').exists())
                    self.assertTrue(Path(f'/proc/{child_pid}').exists())

            for pid in pids:
                self.assertFalse(Path(f'/proc/{pid}').exists(), f'process {pid} leaked on shutdown')
            self.assertEqual(list((root / 'tmp').glob('blocking-shell-*')), [])

            # Auto-created Scratch logs must survive shutdown for post-restart recovery.
            async with server_session(root) as (session, _work, _tmp):
                for owner, run_ref in refs.items():
                    recovered = await call(session, 'result', dict(run_ref=run_ref), owner=owner)
                    self.assertEqual(recovered['run_ref'], run_ref)
                    self.assertEqual(recovered['exit_code'], 0)
                    self.assertNotIn('state', recovered)

    async def test_shell_session_close_and_idle_handle_unloaded_units(self):
        with tempfile.TemporaryDirectory(prefix='bs-unit-') as directory:
            root = Path(directory)
            session = ShellSession(root)
            session.env = startup_environment()
            session.deadline = 'blocking-shell-missing-' + uuid.uuid4().hex
            self.assertIsNone(await session.idle())
            self.assertIsNone(session.deadline)

            runtime = root / 'blocking-shell-fake'
            runtime.mkdir()
            sock = runtime / 'control.sock'
            listener = await asyncio.start_unix_server(lambda r, w: w.close(), path=sock)
            session.runtime = runtime
            session.listener = listener
            session.unit = 'blocking-shell-missing-' + uuid.uuid4().hex + '.service'
            session.pid = 999999

            self.assertIsNone(await session.close())
            self.assertIsNone(session.unit)
            self.assertIsNone(session.listener)
            self.assertIsNone(session.runtime)
            self.assertIsNone(session.pid)
            self.assertFalse(runtime.exists())

            # Closing when runtime was already deleted externally must not raise.
            session.runtime = root / 'already-gone'
            self.assertIsNone(await session.close())
            self.assertIsNone(session.runtime)


if __name__ == '__main__':
    unittest.main()
