# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.12,<2", "tiktoken>=0.12,<1", "tree-sitter>=0.25,<0.26", "tree-sitter-bash>=0.25,<0.26"]
# ///
"""Regression tests for CODEX_THREAD_ID propagation across startup and reset."""
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

PLUGIN = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def server_session(root: Path, env_thread_id: str | None = None):
    (root / 'tmp').mkdir(exist_ok=True)
    (root / 'codex').mkdir(exist_ok=True)
    startup = root / 'startup.bash'
    startup.write_text('startup_thread_id=${CODEX_THREAD_ID-unset}\n')
    (root / 'codex/config.toml').write_text(
        '[shell_environment_policy.set]\nBASH_ENV=' + json.dumps(str(startup)) + '\n')
    env = dict(os.environ, CODEX_WORK=str(root), SCRATCH_ROOT=str(root / 'tmp'),
               CODEX_HOME=str(root / 'codex'), BLOCKING_SHELL_STATE_DIR=str(root / 'state'),
               BASH_ENV='/nonexistent-ignored-by-config')
    if env_thread_id is None:
        env.pop('CODEX_THREAD_ID', None)
    else:
        env['CODEX_THREAD_ID'] = env_thread_id
    async with stdio_client(StdioServerParameters(
            command=sys.executable, args=[str(PLUGIN / 'server.py')], env=env)) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            yield session


async def call_json(session: ClientSession, name: str, arguments: dict | None = None,
                    meta: dict | None = None) -> dict:
    result = await session.call_tool(name, arguments or {}, meta=meta)
    assert not result.isError, result
    if meta and 'antigravity.google/conversation_id' in meta:
        assert result.structuredContent is None and len(result.content) == 1, result
        assert isinstance(result.content[0], TextContent), result
        return json.loads(result.content[0].text)
    assert result.content == [] and result.structuredContent is not None, result
    return result.structuredContent


PROBE_CMD = (
    'child=$(python3 -c \'import os; print(os.environ.get("CODEX_THREAD_ID", "unset"))\')\n'
    'printf "%s|%s|%s\\n" "${CODEX_THREAD_ID-unset}" "$child" "$startup_thread_id"'
)


class ThreadEnvTest(unittest.IsolatedAsyncioTestCase):
    async def test_meta_thread_id_propagates_across_start_and_reset(self):
        with tempfile.TemporaryDirectory(prefix='bs-env-') as directory:
            root = Path(directory)
            async with server_session(root, env_thread_id=None) as session:
                alpha_meta = {'threadId': 'codex-thr-alpha'}
                beta_meta = {'threadId': 'codex-thr-beta'}
                gamma_meta = {'threadId': 'codex-thr-gamma'}

                alpha = await call_json(session, 'run', dict(cmd=PROBE_CMD), meta=alpha_meta)
                self.assertEqual(alpha['output_tail'], 'codex-thr-alpha|codex-thr-alpha|codex-thr-alpha\n')

                beta = await call_json(session, 'run', dict(cmd=PROBE_CMD), meta=beta_meta)
                self.assertEqual(beta['output_tail'], 'codex-thr-beta|codex-thr-beta|codex-thr-beta\n')

                alpha_again = await call_json(session, 'run', dict(cmd=PROBE_CMD), meta=alpha_meta)
                self.assertEqual(alpha_again['output_tail'], 'codex-thr-alpha|codex-thr-alpha|codex-thr-alpha\n')

                await call_json(session, 'reset', dict(login=False), meta=alpha_meta)
                alpha_reset = await call_json(session, 'run', dict(cmd=PROBE_CMD), meta=alpha_meta)
                self.assertEqual(alpha_reset['output_tail'], 'codex-thr-alpha|codex-thr-alpha|codex-thr-alpha\n')

                lost = await call_json(session, 'run', dict(cmd='exit 7'), meta=alpha_meta)
                self.assertTrue(lost['state_lost'])
                await call_json(session, 'reset', dict(login=False), meta=alpha_meta)
                alpha_recovered = await call_json(session, 'run', dict(cmd=PROBE_CMD), meta=alpha_meta)
                self.assertEqual(alpha_recovered['output_tail'], 'codex-thr-alpha|codex-thr-alpha|codex-thr-alpha\n')

                # Calling reset before the first run must also propagate meta.threadId.
                await call_json(session, 'reset', dict(login=False), meta=gamma_meta)
                gamma = await call_json(session, 'run', dict(cmd=PROBE_CMD), meta=gamma_meta)
                self.assertEqual(gamma['output_tail'], 'codex-thr-gamma|codex-thr-gamma|codex-thr-gamma\n')
            self.assertEqual(list((root / 'tmp').glob('blocking-shell-*')), [])

    async def test_antigravity_conversation_id_does_not_set_codex_thread_id(self):
        with tempfile.TemporaryDirectory(prefix='bs-env-') as directory:
            root = Path(directory)
            async with server_session(root, env_thread_id=None) as session:
                ag_meta = {'antigravity.google/conversation_id': 'ag-conv-1'}
                first = await call_json(session, 'run', dict(cmd=PROBE_CMD), meta=ag_meta)
                self.assertEqual(first['output_tail'], 'unset|unset|unset\n')

                await call_json(session, 'reset', dict(login=False), meta=ag_meta)
                after_reset = await call_json(session, 'run', dict(cmd=PROBE_CMD), meta=ag_meta)
                self.assertEqual(after_reset['output_tail'], 'unset|unset|unset\n')
            self.assertEqual(list((root / 'tmp').glob('blocking-shell-*')), [])

    async def test_env_fallback_and_meta_override(self):
        with tempfile.TemporaryDirectory(prefix='bs-env-') as directory:
            root = Path(directory)
            async with server_session(root, env_thread_id='env-fallback') as session:
                fallback = await call_json(session, 'run', dict(cmd=PROBE_CMD))
                self.assertEqual(fallback['output_tail'], 'env-fallback|env-fallback|env-fallback\n')

                await call_json(session, 'reset', dict(login=False))
                fallback_reset = await call_json(session, 'run', dict(cmd=PROBE_CMD))
                self.assertEqual(fallback_reset['output_tail'], 'env-fallback|env-fallback|env-fallback\n')

                override_meta = {'threadId': 'meta-override'}
                override = await call_json(session, 'run', dict(cmd=PROBE_CMD), meta=override_meta)
                self.assertEqual(override['output_tail'], 'meta-override|meta-override|meta-override\n')

                await call_json(session, 'reset', dict(login=False), meta=override_meta)
                override_reset = await call_json(session, 'run', dict(cmd=PROBE_CMD), meta=override_meta)
                self.assertEqual(override_reset['output_tail'], 'meta-override|meta-override|meta-override\n')

                ag_meta = {'antigravity.google/conversation_id': 'ag-conv-2'}
                ag_with_env = await call_json(session, 'run', dict(cmd=PROBE_CMD), meta=ag_meta)
                self.assertEqual(ag_with_env['output_tail'], 'env-fallback|env-fallback|env-fallback\n')
            self.assertEqual(list((root / 'tmp').glob('blocking-shell-*')), [])


if __name__ == '__main__':
    unittest.main()
