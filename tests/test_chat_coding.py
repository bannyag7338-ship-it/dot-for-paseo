"""Synthetic Git files, a local ASGI bridge and a simulated Dot. No external account."""

import asyncio
import hashlib
import io
import json
import subprocess
import tomllib

import httpx
import pytest

from dot_bridge.apps import create_admin_app
from dot_bridge.engine import DotBridgeEngine
from dot_bridge.pack import PackError, root_entry
from dot_bridge.paseo_acp import Adapter
from dot_bridge.paseo_acp_queue import Session, client
from tests.test_paseo_acp_chat_key import CHAT, TURN, make_settings

CMD = '/code app:first.py ?app:ref.py -- Return None on empty input. Test both cases.'
OLD = 'def first(items): return items[0]\n'
NEW = 'def first(items): return items[0] if items else None\n'


def git(folder, *args):
    subprocess.run(['git', '-C', str(folder), '-c', 'user.name=Example', '-c',
                    'user.email=example', '-c', 'commit.gpgSign=false', *args],
                   check=True, capture_output=True)


@pytest.fixture
def config(tmp_path):
    repo = tmp_path / 'sample repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    (repo / 'first.py').write_bytes(OLD.encode())
    (repo / 'ref.py').write_bytes(b'ITEMS = []\n')
    git(repo, 'add', 'first.py', 'ref.py')
    git(repo, 'commit', '-qm', 'sample')
    cfg = make_settings(tmp_path)
    cfg.readonly_roots = {'app': repo, 'other': repo}
    cfg.paseo_coding_roots = ['app']
    return cfg


async def connect(config):
    engine = DotBridgeEngine(config)
    await engine.initialize()
    app = create_admin_app(config, engine=engine)
    return engine, client(config.admin_port, CHAT, httpx.ASGITransport(app=app), chat=True)


def test_entry_is_one_quoted_toml_key(config):
    folder = config.readonly_roots['app']
    entry = root_entry(config, 'a.b', folder)
    assert tomllib.loads(entry) == {'a.b': folder.as_posix()}
    for alias in ('app', 'bad\nkey'):
        with pytest.raises(PackError):
            root_entry(config, alias, folder)
    with pytest.raises(PackError):
        root_entry(config, 'notgit', folder.parent)


async def test_disabled_even_with_readonly_root(config):
    config.paseo_coding_roots = []
    engine, http = await connect(config)
    async with http:
        response = await http.post('/api/chat/batches/code', json={'command': CMD})
        assert response.status_code in (403, 404, 405)
        assert not await engine.store.list_batches()


async def test_no_dispatch_without_exact_approval(config):
    engine, http = await connect(config)
    async with http:
        url = '/api/chat/batches/code'
        for command in (CMD.replace('app:', 'other:'), CMD.replace('first.py', '../first.py'),
                        CMD.replace('first.py', 'missing.py'), CMD.replace('app:', '?app:')):
            assert (await http.post(url, json={'command': command})).status_code == 422
        assert (await http.post(url, json={'command': CMD}, headers={'Authorization': ''})).status_code == 401
        preview = (await http.post(url, json={'command': CMD})).json()
        assert 'ITEMS' in preview['preview'] and 'def first' in preview['preview']
        assert str(config.readonly_roots['app']) not in preview['preview']
        args = {'command': CMD, 'digest': preview['digest'], 'request_id': TURN}
        assert (await http.post(url, json={**args, 'command': CMD + ' Changed.'})).status_code == 409
        folder = config.readonly_roots['app']
        (folder / 'first.py').write_bytes(NEW.encode())
        git(folder, 'commit', '-qam', 'change after preview')
        assert (await http.post(url, json=args)).status_code == 409
        assert not await engine.store.list_batches()


@pytest.mark.parametrize('prefix', ['/code', '코딩:', 'code:'])
async def test_always_asks_even_in_direct_chat(config, prefix):
    engine, http = await connect(config)
    async with http:
        adapter = Adapter(http, io.BytesIO(), confirm=False)
        adapter.sessions['one'] = Session()
        adapter.ids.add(1)
        seen = []

        async def decline(sid, preview, lang):
            seen.append(preview)
            return False

        adapter.confirm = decline
        adapter.active['one'] = asyncio.current_task()
        await adapter.prompt(1, 'one', [{'type': 'text', 'text': CMD.replace('/code', prefix)}])
        assert len(seen) == 1 and 'def first' in seen[0]
        assert not await engine.store.list_batches()


@pytest.mark.parametrize('valid', [True, False])
async def test_code_verify_and_recall(config, valid):
    engine, http = await connect(config)
    session, messages = Session(lang='en', previous=('old', 'private context')), []

    async def approve(preview):
        assert 'private context' not in preview
        return True

    async with http:
        job = asyncio.create_task(session.code(http, CMD, messages.append, approve, interval=0.01))
        try:
            async with asyncio.timeout(10):
                while not session.turns and not job.done():
                    await asyncio.sleep(0.01)
            turn, = session.turns.values()
            batch = await engine.store.get_batch(turn.batch)
            meta = batch['metadata']['coding']
            hashes = {f['path']: f['sha256'] for f in meta['files']}
            task, = (await engine.store.claim_tasks(worker_id='sample'))['claimed']
            result = {'pack_id': meta['pack_id'], 'base_sha': meta['base_sha'], 'input_hashes': hashes,
                      'files': {'first.py': NEW}, 'tests': 'two passed',
                      'sha256': {**hashes, 'first.py': hashlib.sha256(NEW.encode()).hexdigest()} if valid else hashes}
            await engine.store.submit_result(task_id=task['task_id'], claim_token=task['claim_token'],
                                             status='completed', result=result, idempotency_key=meta['pack_id'])
            await asyncio.wait_for(job, 10)
            shown = messages[-1]
            await session.run(http, '/status ' + turn.batch, messages.append)
            assert messages[-1] == shown
            assert ('+def first' in shown and 'two passed' in shown) if valid else ('failed verification' in shown and 'def first' not in shown)
            assert session.previous == ('old', 'private context')
            assert (config.readonly_roots['app'] / 'first.py').read_bytes() == OLD.encode()
        finally:
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
