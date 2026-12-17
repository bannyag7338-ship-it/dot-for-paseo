"""Offline checks for chat coding, using synthetic data only."""

import hashlib
import json
import subprocess

import httpx
import pytest

from dot_bridge import public_cli
from dot_bridge.chat_coding import prepare
from dot_bridge.pack import PackError, verify_result
from dot_bridge.sandbox import ReadOnlySandbox, redact_secrets
from tests.test_chat_coding import CMD, NEW, config, connect, git
from tests.test_paseo_acp_chat_key import TURN


@pytest.mark.parametrize('name', [
    '.env', '.env.test', '.netrc', '.pgpass', 'test.PPK', '.htpasswd',
    'terraform.tfstate', 'service-account.json', 'Service-Account-test.JSON',
    'db.kdbx', 'test.keystore', '.keystore', '.kdbx',
])
def test_blocked_even_when_tracked_and_harmless(config, name):
    repo = config.readonly_roots['app']
    (repo / name).write_bytes(b'example\n')
    git(repo, 'add', '-f', '--', name)
    git(repo, 'commit', '-qm', 'tracked')
    with pytest.raises(PackError):
        prepare(config, CMD.replace('ref.py', name))


def test_untracked_and_git_link_are_not_inputs(config):
    repo = config.readonly_roots['app']
    (repo / 'new.py').write_bytes(b'example\n')
    with pytest.raises(PackError):
        prepare(config, CMD.replace('first.py', 'new.py'))
    # Commit an actual Git symlink over a regular working file without OS link privileges.
    blob = subprocess.check_output(['git', '-C', str(repo), 'hash-object', '-w', '--stdin'], input=b'ref.py').decode().strip()
    git(repo, 'update-index', '--add', '--cacheinfo', f'120000,{blob},first.py')
    git(repo, 'commit', '-qm', 'link')
    with pytest.raises(PackError, match='regular files'):
        prepare(config, CMD)


@pytest.mark.parametrize('body', [
    'postgres://user:demo@host/db', 'git+ssh://user:de%40mo@host',
    'PuTTY-User-Key-File-3: ssh-rsa\nPrivate-Lines: 1\ndemo',
    'machine test\n  login guest\n  password demo',
    'machine test login guest password demo', 'password: demo',
    '  password: a!', 'password: 값', 'password: "demo"',
])
def test_content_refused_in_ordinary_file(config, body):
    repo = config.readonly_roots['app']
    (repo / 'ref.py').write_bytes(body.encode())
    git(repo, 'commit', '-qam', 'example')
    with pytest.raises(PackError, match='sensitive content'):
        prepare(config, CMD)
    assert 'demo' not in redact_secrets(body)
    if body.startswith('PuTTY'):
        box = ReadOnlySandbox(config.skills_dir, config.readonly_roots)
        assert not box.search('app', 'demo')['matches']
        assert 'demo' not in box.read_file('app', 'ref.py', start_line=3)['content']


def test_not_a_password_value():
    for text in ('def check(password: str): pass', 'https://host:443/path?q=a@b', 'password: # empty',
                 'Password is required to continue.'):
        assert redact_secrets(text) == text


def test_preview_round_trip(config):
    repo = config.readonly_roots['app']
    controls = ''.join(map(chr, (27, 127, 133, 0x202E, 0x2066, 0x200B, 0xE0001)))
    escaped = chr(92) + 'u202e'
    (repo / 'ref.py').write_bytes(('한글' + controls + escaped).encode())
    git(repo, 'commit', '-qam', 'formatting')
    batch, _, preview, digest = prepare(config, CMD)
    assert not set(controls).intersection(preview)
    assert '한글' in preview and escaped in preview
    assert json.loads(preview) == batch
    # The pack embeds file bodies as another JSON object inside the prompt.
    assert json.dumps('한글' + controls + escaped, ensure_ascii=False) in batch['tasks'][0]['prompt']
    assert hashlib.sha256(preview.encode()).hexdigest() == digest


async def test_collect_chat_then_verify(config, tmp_path, monkeypatch):
    engine, http = await connect(config)
    async with http:
        url = '/api/chat/batches/code'
        digest = (await http.post(url, json={'command': CMD})).json()['digest']
        bid = (await http.post(url, json={'command': CMD, 'digest': digest, 'request_id': TURN})).json()['batch_id']
    meta = (await engine.store.get_batch(bid))['metadata']['coding']
    hashes = {f['path']: f['sha256'] for f in meta['files']}
    task, = (await engine.store.claim_tasks(worker_id='sample'))['claimed']
    result = {'pack_id': meta['pack_id'], 'base_sha': meta['base_sha'], 'input_hashes': hashes,
              'files': {'first.py': NEW}, 'tests': 'sample',
              'sha256': {**hashes, 'first.py': hashlib.sha256(NEW.encode()).hexdigest()}}
    await engine.store.submit_result(task_id=task['task_id'], claim_token=task['claim_token'],
                                     status='completed', result=result, idempotency_key=meta['pack_id'])
    data = await engine.store.get_batch(bid)
    monkeypatch.setattr(public_cli.Settings, 'from_file', lambda _: config)
    monkeypatch.setattr(public_cli, '_admin_client', lambda _: httpx.Client(
        base_url='http://test', transport=httpx.MockTransport(lambda req: httpx.Response(200, json=data))))
    out, manifest = tmp_path / 'result.json', tmp_path / 'manifest.json'
    args = ['collect', bid, '--out', str(out), '--manifest-out', str(manifest)]
    assert public_cli.main(args) == 0
    assert json.loads(manifest.read_text(encoding='utf-8')) == meta
    assert verify_result(config, manifest, out, task['task_id'])['ok']
    assert public_cli.main(args) == 1  # no overwrite
    data['metadata'] = {}
    assert public_cli.main(['collect', bid, '--manifest-out', str(tmp_path / 'missing.json'),
                            '--out', str(tmp_path / 'other.json')]) == 1
    assert not (tmp_path / 'missing.json').exists()
