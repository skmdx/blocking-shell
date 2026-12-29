# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.12,<2", "tiktoken>=0.12,<1", "tree-sitter>=0.25,<0.26", "tree-sitter-bash>=0.25,<0.26"]
# ///
"""Real stdio MCP, persistent Bash and systemd cgroup acceptance."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import CancelledNotification, CancelledNotificationParams, ClientNotification, TextContent

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
from scratch_space import ScratchSpace


async def call(session, name, arguments=None, owner='one', error=False):
    value = await session.call_tool(name, arguments or {}, meta={'threadId': owner})
    assert bool(value.isError) == error, value
    if error:
        return value
    assert value.content == [] and value.structuredContent is not None, value
    return value.structuredContent


async def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / 'tmp').mkdir()
        (root / 'codex').mkdir()
        startup = root / 'startup.bash'
        startup.write_text('startup_count=$(( ${startup_count:-0} + 1 ))\n')
        (root / 'codex/config.toml').write_text(
            '[shell_environment_policy.set]\nBASH_ENV=' + json.dumps(str(startup)) + '\n')
        env = dict(os.environ, CODEX_WORK=directory, SCRATCH_ROOT=str(root / 'tmp'),
                   CODEX_HOME=str(root / 'codex'), BLOCKING_SHELL_STATE_DIR=str(root / 'state'),
                   BASH_ENV='/nonexistent-ignored-by-config', CODEX_THREAD_ID='fallback')
        space = ScratchSpace(root / 'tmp', 'one')

        @asynccontextmanager
        async def connect():
            async with stdio_client(StdioServerParameters(
                    command=sys.executable, args=[str(PLUGIN / 'server.py')], env=env)) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    yield session

        async with connect() as s:
            tools = (await s.list_tools()).tools
            assert {t.name for t in tools} == {'run', 'rerun', 'result', 'reset'}
            schema = next(t for t in tools if t.name == 'run').inputSchema
            assert schema['required'] == ['cmd']
            assert schema['properties']['timeout_seconds']['default'] == 30
            await call(s, 'rerun', error=True)
            reset_info = await call(s, 'reset', dict(login=False))
            assert reset_info['workdir'] == directory and reset_info['login'] is False
            assert 'unit' not in reset_info and 'pid' not in reset_info, reset_info
            source = root / 'setup.bash'
            source.write_text('from_source=loaded\n')
            command = ('v=41; export EXPORTED=ok; f(){ echo function; }; '
                       'shopt -s expand_aliases nullglob; alias hi="echo alias"\n'
                       'set -- first second; umask 027\n'
                       f'source {shlex.quote(str(source))}\nmkdir sub; cd sub\n'
                       'printf "%s:%s\\n" "$startup_count" "$CODEX_THREAD_ID"')
            selected = space.create()
            a = await call(s, 'run', dict(cmd=command, scratch_ref=selected['scratch_ref']))
            assert a['exit_code'] == 0 and a['output_tail'] == '1:one\n', a
            assert a['workdir'] == str(root / 'sub') and a['scratch_ref'] == selected['scratch_ref'], a
            assert not ({'state', 'status', 'output_truncated', 'log_path', 'result_path',
                         'unit', 'pid', 'elapsed_seconds', 'cpu_seconds',
                         'session_memory_peak_bytes', 'io_read_bytes', 'io_write_bytes'} & a.keys()), a
            b = await call(s, 'run', dict(cmd='v=$((v+1)); echo "$v:$EXPORTED:$from_source:$1:$2:$startup_count"; f; hi; umask; shopt -q nullglob'))
            assert b['output_tail'] == '42:ok:loaded:first:second:1\nfunction\nalias\n0027\n', b
            assert set(b.keys()) == {'run_ref', 'exit_code', 'output_tail'}, b
            assert await call(s, 'result') == b
            a_detail = await call(s, 'result', dict(run_ref=a['run_ref'], detail=True))
            b_detail = await call(s, 'result', dict(detail=True))
            assert b_detail['status'] == 'completed' and b_detail['pid'] == a_detail['pid']
            assert b_detail['unit'] == a_detail['unit'] and b_detail['scratch_ref'] == a['scratch_ref']
            assert Path(b_detail['log_path']).parent.parent == Path(selected['path'])
            assert b_detail['workdir'] == str(root / 'sub')
            assert 'memory_peak_bytes' not in b_detail and b_detail['session_memory_peak_bytes'] > 0
            assert b_detail['cpu_seconds'] is not None and b_detail['io_write_bytes'] is not None
            assert Path(b_detail['log_path']).is_file() and Path(b_detail['result_path']).is_file()
            assert json.loads(Path(b_detail['result_path']).read_text())['timeout_seconds'] == 30
            c = await call(s, 'run', dict(cmd='false'))
            assert set(c.keys()) == {'run_ref', 'status', 'exit_code'}, c
            assert c['status'] == 'failed' and c['exit_code'] == 1, c
            c = await call(s, 'run', dict(cmd='echo "$v"; printf err >&2; cat <<\'EOF\'\n日本語\nEOF'))
            assert c['output_tail'] == '42\nerr日本語\n', c
            other = await call(s, 'run', dict(cmd='echo "${v-unset}:$CODEX_THREAD_ID"'), owner='two')
            other_detail = await call(s, 'result', dict(detail=True), owner='two')
            assert other['output_tail'] == 'unset:two\n' and other_detail['pid'] != a_detail['pid']
            assert other['scratch_ref'] != selected['scratch_ref']
            ag_raw = await s.call_tool('run', dict(cmd='echo ag'),
                                       meta={'antigravity.google/conversation_id': 'ag-one'})
            assert not ag_raw.isError and ag_raw.structuredContent is None and len(ag_raw.content) == 1
            assert isinstance(ag_raw.content[0], TextContent)
            ag_text = ag_raw.content[0].text
            assert '\n' not in ag_text and json.loads(ag_text)['output_tail'] == 'ag\n'
            increment = await call(s, 'run', dict(cmd='v=$((v+1)); echo "$v"'))
            assert increment['output_tail'] == '43\n'
            again = await call(s, 'rerun')
            assert again['output_tail'] == '44\n'
            await call(s, 'run', dict(cmd='touch should-not-exist', workdir='/missing-workdir'), error=True)
            assert await call(s, 'result') == again
            again = await call(s, 'rerun', dict(run_ref=increment['run_ref']))
            assert again['output_tail'] == '45\n'
            before = again
            task = asyncio.create_task(call(s, 'run', dict(cmd='echo busy > "$SCRATCH_DIR/ready"; sleep 1; echo done')))
            ready = Path(a_detail['log_path']).parent.parent / 'ready'
            for _ in range(200):
                if ready.exists():
                    break
                await asyncio.sleep(.01)
            assert ready.exists()
            active = await call(s, 'result')
            assert active['state'] == 'running' and 'exit_code' not in active, active
            assert 'unit' not in active and 'pid' not in active and 'result_path' not in active, active
            assert space.delete([a['scratch_ref']])['skipped_active'] == [a['scratch_ref']]
            assert await call(s, 'result', dict(run_ref=before['run_ref'])) == before
            queued = asyncio.create_task(call(s, 'run', dict(cmd='echo serialized')))
            first, second = await asyncio.gather(task, queued)
            assert first['output_tail'] == 'done\n' and second['output_tail'] == 'serialized\n'
            large = await call(s, 'run', dict(cmd="python3 -c 'print(\"日本語🐍\"*10000)'", max_output_tokens=8))
            assert large['output_truncated'] and 'result_path' not in large and len(Path(large['log_path']).read_text()) > 10000
            large_detail = await call(s, 'result', dict(detail=True))
            saved = json.loads(Path(large_detail['result_path']).read_text())
            assert saved['output_tokens'] <= 8 and '�' not in large['output_tail']
            assert saved['systemd_log_path'] is None
            slow = await call(s, 'run', dict(cmd='sleep 5.1; echo slow'))
            assert slow['output_tail'] == 'slow\n' and slow['elapsed_seconds'] >= 5.0, slow
            assert slow['cpu_seconds'] is not None and slow['session_memory_peak_bytes'] > 0, slow
            assert slow['io_read_bytes'] is not None and slow['io_write_bytes'] is not None, slow
            assert not ({'unit', 'pid', 'log_path', 'result_path', 'workdir', 'scratch_ref'} & slow.keys()), slow
            assert await call(s, 'result') == slow
            timed = await call(s, 'run', dict(cmd='echo started; (sleep 3; touch escaped) & wait', timeout_seconds=1))
            assert timed['status'] == 'timeout' and timed['state_lost'] and 'elapsed_seconds' in timed, timed
            assert Path(timed['systemd_log_path']).is_file(), timed
            await call(s, 'run', dict(cmd='true'), error=True)
            assert await call(s, 'result') == timed
            await call(s, 'reset')
            fresh = await call(s, 'run', dict(cmd='echo "${v-unset}:$startup_count:$CODEX_THREAD_ID"'))
            assert fresh['output_tail'] == 'unset:1:one\n', fresh
            assert 'workdir' not in fresh and 'scratch_ref' not in fresh, fresh
            fresh_detail = await call(s, 'result', dict(detail=True))
            assert fresh_detail['pid'] != a_detail['pid']
            dead = await call(s, 'run', dict(cmd='exit 7'))
            assert dead['state_lost'] and dead['exit_code'] == 7, dead
            await call(s, 'reset')
            dead = await call(s, 'run', dict(cmd='set -e; false; echo unreachable'))
            assert dead['state_lost'] and dead['exit_code'] == 1 and 'output_tail' not in dead, dead
            await call(s, 'reset')
            start = await call(s, 'run', dict(cmd='sleep 60 & echo "$!"'))
            child = int(start['output_tail'])
            assert Path(f'/proc/{child}').exists()
            await call(s, 'reset')
            assert not Path(f'/proc/{child}').exists(), child
            oom = await call(s, 'run', dict(
                cmd='unit=$(basename "$(sed -n "s/^0:://p" /proc/self/cgroup)"); '
                    'systemctl --user set-property --runtime "$unit" MemorySwapMax=16M || exit; '
                    "python3 -c 'a=bytearray(256*1024*1024)'; echo unreachable",
                memory_max_mib=64))
            assert oom['state_lost'] and oom['unit_result'] == 'oom-kill', oom
            assert 'unreachable' not in oom.get('output_tail', ''), oom
            await call(s, 'reset', dict(memory_max_mib=8192))
            request_id = s._request_id
            task = asyncio.create_task(call(s, 'run', dict(cmd='sleep 60 & echo "$!" > cancel-ready; wait')))
            marker = root / 'sub/cancel-ready'
            async with asyncio.timeout(5):
                while not marker.exists():
                    await asyncio.sleep(.01)
            child = int(marker.read_text())
            await s.send_notification(ClientNotification(CancelledNotification(
                method='notifications/cancelled', params=CancelledNotificationParams(requestId=request_id))))
            try:
                await task
            except McpError as error:
                assert 'cancel' in str(error).lower(), error
            else:
                raise AssertionError('cancelled request unexpectedly succeeded')
            # Protocol cancellation acknowledges before shielded cleanup finishes.
            await call(s, 'run', dict(cmd='true'), error=True)
            cancelled = await call(s, 'result')
            assert cancelled['status'] == 'cancelled' and cancelled['state_lost'], cancelled
            assert not Path(f'/proc/{child}').exists()
            await call(s, 'reset')
            retained = await call(s, 'run', dict(cmd='echo restart-history'))
            assert not (root / 'sub/escaped').exists()
            print('persistence, isolation, serialization, output, timeout, exit, reset: passed', flush=True)

        assert not list((root / 'tmp').glob('blocking-shell-*')), 'runtime directories leaked'
        async with connect() as s:
            assert await call(s, 'result') == retained
            repeat = await call(s, 'rerun')
            assert repeat['output_tail'] == 'restart-history\n' and repeat['workdir'] == directory, repeat
            assert repeat['scratch_ref'] == selected['scratch_ref']
            space.delete([repeat['scratch_ref']])
            assert (await call(s, 'result'))['state'] == 'expired'
            new = await call(s, 'run', dict(cmd='echo new-storage'))
            assert new['scratch_ref'] != repeat['scratch_ref'] and 'workdir' not in new, new

            replacement = space.create()
            switched = await call(s, 'run', dict(cmd='false', scratch_ref=replacement['scratch_ref']))
            assert switched['exit_code'] == 1 and switched['scratch_ref'] == replacement['scratch_ref']
            await call(s, 'run', dict(cmd='true', scratch_ref=new['scratch_ref'],
                                      workdir='$SCRATCH_DIR/missing'), error=True)
            await call(s, 'run', dict(cmd='true', scratch_ref=selected['scratch_ref']), error=True)
            assert await call(s, 'result') == switched
            await call(s, 'reset')
            reused = await call(s, 'run', dict(cmd='echo "$SCRATCH_DIR"; pwd', workdir='$SCRATCH_DIR'))
            assert reused['output_tail'] == (replacement['path'] + '\n') * 2, reused
            assert 'scratch_ref' not in reused, reused

        async with connect() as s:
            restored = await call(s, 'run', dict(cmd='echo "$SCRATCH_DIR"'))
            assert restored['scratch_ref'] == replacement['scratch_ref']
            assert restored['output_tail'] == replacement['path'] + '\n'
            override = await call(s, 'rerun', dict(scratch_ref=new['scratch_ref']))
            assert override['scratch_ref'] == new['scratch_ref']
            following = await call(s, 'run', dict(cmd='echo "$SCRATCH_DIR"'))
            assert following['output_tail'] == override['output_tail'] != restored['output_tail']
            assert 'scratch_ref' not in following, following
        print('restart recovery, rerun, scratch expiry and shutdown: passed', flush=True)


if __name__ == '__main__':
    asyncio.run(main())
