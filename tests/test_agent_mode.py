"""Direct work mode end to end: synthetic projects, a local ASGI bridge, a simulated Dot. No account."""

import asyncio
import hashlib
import io
import json
import subprocess

import httpx
import pytest

from dot_bridge import chat_agent
from dot_bridge import paseo_acp as acp
from dot_bridge import paseo_acp_text as text
from dot_bridge.apps import create_admin_app
from dot_bridge.engine import DotBridgeEngine
from dot_bridge.paseo_acp_queue import client
from tests.test_paseo_acp_chat_key import CHAT, make_settings

FAKE_SECRET = 'pass' + 'word = ' + chr(34) + 'hunter2' * 3 + chr(34)
FAKE_TOKEN = 'to' + 'ken = ' + chr(34) + 'abc123' * 4 + chr(34)
ROOT_LIKE = chr(67) + ':' + chr(47) + 'x'
ASK = '장바구니가 비면 합계 화면이 터져. 고치고 테스트해 줘. 금액이 0인 상품도 정상이어야 해.'
OLD_A = 'def total(items):\n    return sum(i["price"] for i in items) / len(items)\n'
NEW_A = 'def total(items):\n    return sum(i["price"] for i in items) if items else 0\n'
TEST_A = 'from shop.summary import total\n\n\ndef test_zero():\n    assert total([{"price": 0}]) == 0\n'
OLD_B = 'def total(items):\n    return "B-VERSION-MARKER"\n'
TESTS_OK = {
    'executed': True, 'environment': 'scratch',
    'attempts': [{'command': 'python -m unittest', 'exit_code': 1, 'result': 'ZeroDivisionError'},
                 {'command': 'python -m unittest', 'exit_code': 0, 'result': 'ok'}],
    'final': 'passed',
}


def git(folder, *args):
    return subprocess.run(['git', '-C', str(folder), '-c', 'user.name=Example', '-c', 'user.email=example',
                           '-c', 'commit.gpgSign=false', *args],
                          check=True, capture_output=True).stdout


def make_repo(folder, files, eol=False):
    folder.mkdir()
    git(folder, 'init', '-q')
    git(folder, 'config', 'core.autocrlf', 'true' if eol else 'false')
    for name, body in files.items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body if isinstance(body, bytes) else body.encode())
    git(folder, 'add', '-A')
    git(folder, 'commit', '-qm', 'sample')
    return folder


@pytest.fixture
def world(tmp_path):
    a = make_repo(tmp_path / 'proj-a', {'shop/summary.py': OLD_A, 'tests/test_summary.py': TEST_A,
                                        'README.md': 'cart\n'})
    b = make_repo(tmp_path / 'proj-b', {'shop/summary.py': OLD_B, 'tests/test_summary.py': 'B-TEST-MARKER\n'})
    cfg = make_settings(tmp_path)
    cfg.paseo_agent_roots = {'a': a, 'b': b}
    return cfg, a, b


def rpc(method, rid, **params):
    return json.dumps({'jsonrpc': '2.0', 'method': method, 'id': rid, 'params': params}).encode() + b'\n'


class Dot:
    """Claims queued tasks and answers like a model would, from what the prompt shows."""

    def __init__(self, engine, script):
        self.engine, self.script, self.prompts, self.rounds = engine, script, [], []
        self.stop = asyncio.Event()
        self.job = asyncio.create_task(self.loop())

    async def loop(self):
        while not self.stop.is_set():
            for task in (await self.engine.store.claim_tasks(worker_id='sample'))['claimed']:
                batch = await self.engine.store.get_batch(task['batch_id'])
                row = batch['tasks'][0]
                self.prompts.append(batch['instructions'] + '\n' + row['prompt'])
                kind = batch['metadata']['agent']['kind']
                self.rounds.append(kind)
                result = self.script(kind, row['prompt'], batch)
                if result is None:
                    continue
                await self.engine.store.submit_result(
                    task_id=task['task_id'], claim_token=task['claim_token'], status='completed',
                    result=result, idempotency_key=task['task_id'])
            await asyncio.sleep(0.02)

    async def close(self):
        self.stop.set()
        await self.job


def listing_of(prompt):
    block = prompt.split('## 파일 이름 목록', 1)[1].split('\n\n', 1)[0]
    return [line for line in block.split('\n')[1:] if line and not line.startswith('(')]


def good_script(new_text=NEW_A, tests=TESTS_OK, extra=None):
    def script(kind, prompt, batch):
        if kind == 'explore':
            names = listing_of(prompt)
            if 'STEP_1_JSON' not in prompt:
                return {'read': [n for n in names if n.endswith('summary.py')]}
            return {'modify': [n for n in names if n.endswith('shop/summary.py')],
                    'readonly': [n for n in names if n.startswith('tests/')]}
        meta = batch['metadata']['coding']
        hashes = {f['path']: f['sha256'] for f in meta['files']}
        sha = {**hashes, 'shop/summary.py': hashlib.sha256(new_text.encode()).hexdigest()}
        result = {'pack_id': meta['pack_id'], 'base_sha': meta['base_sha'], 'input_hashes': hashes,
                  'files': {'shop/summary.py': new_text}, 'sha256': sha, 'tests': tests, 'notes': 'done',
                  **(extra or {})}
        return result
    return script


class Rig:
    def __init__(self, cfg, cwd, lang='ko', confirm=True):
        self.cfg, self.cwd, self.lang, self.confirm = cfg, cwd, lang, confirm
        self.out = io.BytesIO()

    async def __aenter__(self):
        self.engine = DotBridgeEngine(self.cfg)
        await self.engine.initialize()
        app = create_admin_app(self.cfg, engine=self.engine)
        self.http = client(self.cfg.admin_port, CHAT, httpx.ASGITransport(app=app), chat=True)
        await self.http.__aenter__()
        self.adapter = acp.Adapter(self.http, self.out, self.lang, self.confirm)
        self.adapter.receive(rpc('initialize', 1, protocolVersion=1))
        params = {} if self.cwd is None else {'cwd': str(self.cwd)}
        self.adapter.receive(rpc('session/new', 2, **params))
        self.sid = self.messages()[-1]['result']['sessionId']
        self.dot = None
        self.asked = []
        return self

    async def __aexit__(self, *exc):
        if self.dot:
            await self.dot.close()
        await self.http.__aexit__(*exc)

    def messages(self):
        return [json.loads(x) for x in self.out.getvalue().splitlines()]

    def shown(self):
        return [m['params']['update']['content']['text'].rstrip('\n') for m in self.messages()
                if m.get('method') == 'session/update']

    async def say(self, body, choose, rid=3, wait=30):
        """Send one prompt; ``choose(title, option ids)`` returns the option id to select, or None to decline."""
        self.adapter.receive(rpc('session/prompt', rid, sessionId=self.sid,
                                 prompt=[{'type': 'text', 'text': body}]))
        job = self.adapter.active[self.sid]
        seen = len(self.messages())
        async with asyncio.timeout(wait):
            while not job.done():
                await asyncio.sleep(0.02)
                for msg in self.messages()[seen:]:
                    if msg.get('method') == 'session/request_permission':
                        title = msg['params']['toolCall']['title']
                        ids = [o['optionId'] for o in msg['params']['options']]
                        self.asked.append((title, ids, msg['params']['toolCall']['content'][0]['content']['text']))
                        pick = choose(title, ids)
                        outcome = {'outcome': 'selected', 'optionId': pick} if pick else {'outcome': 'cancelled'}
                        self.adapter.receive(json.dumps({'jsonrpc': '2.0', 'id': msg['id'],
                                                        'result': {'outcome': outcome}}).encode() + b'\n')
                seen = len(self.messages())
        return self.shown()


def approve_all(title, ids):
    return 'apply' if 'apply' in ids else 'send'


def send_only(title, ids):
    return None if 'apply' in ids else 'send'


async def batches(rig):
    return await rig.engine.store.list_batches()


def heads(folder):
    return git(folder, 'rev-parse', 'HEAD').decode().strip()


async def test_natural_request_explores_codes_applies_and_keeps_projects_apart(world):
    cfg, a, b = world
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, good_script())
        before = heads(a)
        shown = await rig.say(ASK, approve_all)
        # Dot chose its own files: nothing was named by the user or by the bridge.
        assert rig.dot.rounds == ['explore', 'explore', 'code']
        every = '\n'.join(rig.dot.prompts)
        assert 'B-VERSION-MARKER' not in every and 'B-TEST-MARKER' not in every
        assert str(a) not in every and str(b) not in every and 'proj-a' not in every
        assert '/ len(items)' in every
        titles = [t for t, _, _ in rig.asked]
        assert titles.count(text.TEXT['ko']['confirm_title']) == 3
        assert titles[-1] == text.TEXT['ko']['agent_apply_title']
        assert rig.asked[-1][1] == ['hold', 'apply', 'deny']
        assert (a / 'shop/summary.py').read_bytes() == NEW_A.encode()
        assert heads(a) != before and git(a, 'rev-parse', 'HEAD^').decode().strip() == before
        assert git(a, 'diff-tree', '--no-commit-id', '--name-only', '-r', 'HEAD').decode().split() == ['shop/summary.py']
        assert git(a, 'status', '--porcelain').decode().strip() == ''
        assert any('로컬 커밋했습니다' in x for x in shown) and not any(str(a) in x for x in shown)
        assert (b / 'shop/summary.py').read_bytes() == OLD_B.encode()
        # The next request starts from the new commit and sees the earlier fix.
        rig.dot.prompts.clear()
        await rig.say('빈 장바구니 안내 문구도 바꿔 줘', send_only, rid=4)
        assert 'if items else 0' in '\n'.join(rig.dot.prompts)


async def test_other_project_is_bound_by_its_own_folder(world):
    cfg, a, b = world
    async with Rig(cfg, b) as rig:
        rig.dot = Dot(rig.engine, good_script())
        await rig.say(ASK, send_only)
        every = '\n'.join(rig.dot.prompts)
        assert 'B-VERSION-MARKER' in every and '/ len(items)' not in every and 'cart' not in every
        assert (a / 'shop/summary.py').read_bytes() == OLD_A.encode()


@pytest.mark.parametrize('mode', ['unknown', 'plain', 'none'])
async def test_unbound_folders_stay_ordinary_chat(world, tmp_path, mode):
    cfg, a, _ = world
    cwd = {'unknown': tmp_path, 'plain': tmp_path / 'nope', 'none': None}[mode]
    if mode == 'plain':
        cwd.mkdir()
    async with Rig(cfg, cwd, confirm=True) as rig:
        shown = await rig.say('17+25?', lambda t, ids: None)
        assert shown == [text.TEXT['ko']['no_consent']]
        assert rig.asked[0][0] == text.TEXT['ko']['confirm_title'] and 'agent' not in rig.asked[0][2]
        assert await batches(rig) == []


async def test_plain_prefix_and_lookup_keep_working_in_a_bound_session(world):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        shown = await rig.say('채팅: 안녕', lambda t, ids: None)
        assert shown == [text.TEXT['ko']['no_consent']]
        assert '채팅:' not in rig.asked[0][2] and '안녕' in rig.asked[0][2]
        assert await batches(rig) == []
        shown = await rig.say('/status', lambda t, ids: None, rid=4)
        assert shown[-1] == text.TEXT['ko']['lookup_id_missing']


async def test_agent_mode_is_off_when_a_read_only_root_exists(world):
    cfg, a, _ = world
    cfg.readonly_roots = {'docs': a}
    engine = DotBridgeEngine(cfg)
    await engine.initialize()
    app = create_admin_app(cfg, engine=engine)
    async with client(cfg.admin_port, CHAT, httpx.ASGITransport(app=app), chat=True) as http:
        for path in ('/agent/open', '/agent/step', '/agent/code'):
            response = await http.post('/api/chat/agent' + path.removeprefix('/agent'), json={'cwd': str(a)})
            assert response.status_code in (404, 405)


async def test_nothing_is_sent_without_the_exact_send_choice(world):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, good_script())
        shown = await rig.say(ASK, lambda t, ids: 'local')
        assert shown == [text.TEXT['ko']['no_consent']] and await batches(rig) == []
        shown = await rig.say(ASK, lambda t, ids: None, rid=4)
        assert shown[-1] == text.TEXT['ko']['no_consent'] and await batches(rig) == []


@pytest.mark.parametrize('answer', ['send', 'local', 'hold', None])
async def test_only_the_apply_choice_applies(world, answer):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, good_script())
        before = heads(a)
        await rig.say(ASK, lambda t, ids: answer if 'apply' in ids else 'send')
        assert heads(a) == before and (a / 'shop/summary.py').read_bytes() == OLD_A.encode()
        assert rig.shown()[-1] == text.TEXT['ko']['agent_declined']


@pytest.mark.parametrize('tests', [
    {**TESTS_OK, 'final': 'failed'},
    {**TESTS_OK, 'attempts': [{'command': 'x', 'exit_code': 1, 'result': 'bad'}]},
    {'executed': False, 'attempts': [], 'final': 'passed'},
    'all tests passed',
    {'executed': True, 'surprise': 1},
])
async def test_no_apply_choice_without_a_clean_test_report(world, tests):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, good_script(tests=tests))
        before = heads(a)
        await rig.say(ASK, approve_all)
        assert [t for t, _, _ in rig.asked].count(text.TEXT['ko']['agent_apply_title']) == 0
        assert rig.shown()[-1] == text.TEXT['ko']['agent_no_apply_tests']
        assert not any('통과' == x for x in rig.shown()) and heads(a) == before


async def test_tracked_edits_staged_edits_and_merges_refuse_to_start(world):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, good_script())
        (a / 'README.md').write_text('edited\n')
        assert (await rig.say(ASK, approve_all))[-1] == text.TEXT['ko']['agent_dirty']
        git(a, 'add', 'README.md')
        assert (await rig.say(ASK, approve_all, rid=4))[-1] == text.TEXT['ko']['agent_dirty']
        git(a, 'reset', '-q', '--hard')
        (a / '.git' / 'MERGE_HEAD').write_text(heads(a) + '\n')
        assert (await rig.say(ASK, approve_all, rid=5))[-1] == text.TEXT['ko']['agent_dirty']
        assert await batches(rig) == [] and rig.asked == []


async def test_a_hook_blocks_the_apply_and_nothing_is_bypassed(world):
    cfg, a, _ = world
    hook = a / '.git' / 'hooks' / 'pre-commit'
    hook.write_text('#!/bin/sh\nexit 0\n')
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, good_script())
        before = heads(a)
        shown = await rig.say(ASK, approve_all)
        assert text.TEXT['ko']['agent_apply_hooks'] in shown[-1] and heads(a) == before
        assert (a / 'shop/summary.py').read_bytes() == OLD_A.encode()
    assert not hasattr(chat_agent, 'apply')


async def test_head_moving_after_the_request_blocks_the_apply(world):
    cfg, a, _ = world

    def script(kind, prompt, batch):
        if kind == 'code':
            (a / 'README.md').write_text('moved\n')
            git(a, 'commit', '-qam', 'user commit meanwhile')
        return good_script()(kind, prompt, batch)

    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, script)
        shown = await rig.say(ASK, approve_all)
        assert text.TEXT['ko']['agent_apply_head'] in shown[-1]
        assert (a / 'shop/summary.py').read_bytes() == OLD_A.encode()


async def test_edit_between_rounds_stops_the_next_preview(world):
    cfg, a, _ = world

    def script(kind, prompt, batch):
        if kind == 'explore' and 'STEP_1_JSON' not in prompt:
            (a / 'README.md').write_text('edited while waiting\n')
        return good_script()(kind, prompt, batch)

    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, script)
        shown = await rig.say(ASK, approve_all)
        assert shown[-1] == text.TEXT['ko']['agent_changed'] and rig.dot.rounds == ['explore']


@pytest.mark.parametrize('bad', [
    {'read': ['../proj-b/shop/summary.py']}, {'read': ['b:shop/summary.py']}, {'read': ['--help']},
    {'read': ['shop/summary.py ']}, {'read': ['missing.py']}, {'read': []}, {'read': 'shop/summary.py'},
    {'read': ['shop/summary.py'], 'extra': 1}, {'modify': ['?shop/summary.py']}, {'modify': []},
    {'modify': ['shop/summary.py'], 'readonly': ['shop/summary.py']}, {'search': ''}, {'search': 'a\nb'},
    {'answer': FAKE_TOKEN}, [], 'text', {'search': 'x', 'read': ['README.md']},
])
async def test_dot_can_not_inject_paths_or_shapes(world, bad):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, lambda kind, prompt, batch: bad)
        shown = await rig.say(ASK, approve_all)
        assert shown[-1] == text.TEXT['ko']['agent_bad_result'] and rig.dot.rounds == ['explore']
        assert (a / 'shop/summary.py').read_bytes() == OLD_A.encode()


async def test_search_never_returns_blocked_files(world):
    cfg, a, _ = world
    (a / 'notes.txt').write_text('needle' + chr(10) + FAKE_SECRET + chr(10))
    (a / 'open.txt').write_text('needle in a haystack\n')
    git(a, 'add', '-A')
    git(a, 'commit', '-qm', 'notes')
    sent = []

    def script(kind, prompt, batch):
        sent.append(prompt)
        if 'STEP_1_JSON' not in prompt:
            return {'search': 'needle'}
        return {'answer': 'done'}

    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, script)
        await rig.say('needle를 찾아 줘', approve_all)
        joined = '\n'.join(sent)
        assert 'open.txt' in joined.split('STEP_1_JSON', 1)[1] and FAKE_SECRET not in joined
        assert 'notes.txt' in joined.split('## 파일 이름 목록', 1)[1].split('## 탐색 자료')[0]


async def test_secret_looking_request_is_not_sent(world):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        shown = await rig.say(FAKE_SECRET + ' 쓰는 부분 고쳐 줘', approve_all)
        assert shown == [text.TEXT['ko']['reject_secret']] and await batches(rig) == []


async def test_cancel_after_sending_cancels_the_batch(world):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, lambda *a: None)
        rig.adapter.receive(rpc('session/prompt', 3, sessionId=rig.sid, prompt=[{'type': 'text', 'text': ASK}]))
        job = rig.adapter.active[rig.sid]
        seen = 0
        async with asyncio.timeout(30):
            while not job.done():
                await asyncio.sleep(0.02)
                for msg in rig.messages()[seen:]:
                    if msg.get('method') == 'session/request_permission':
                        rig.adapter.receive(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {
                            'outcome': {'outcome': 'selected', 'optionId': 'send'}}}).encode() + b'\n')
                    if msg.get('method') == 'session/update' and text.TEXT['ko']['working'] in str(msg):
                        rig.adapter.receive(json.dumps({'jsonrpc': '2.0', 'method': 'session/cancel',
                                                        'params': {'sessionId': rig.sid}}).encode() + b'\n')
                seen = len(rig.messages())
        (batch,) = await batches(rig)
        assert (await rig.engine.store.get_batch(batch['batch_id']))['tasks'][0]['status'] == 'cancelled'
        assert rig.messages()[-1]['result']['stopReason'] == 'cancelled'
        assert rig.dot.rounds.count('code') == 0


async def test_api_checks_state_alias_and_digest(world):
    cfg, a, b = world
    engine = DotBridgeEngine(cfg)
    await engine.initialize()
    app = create_admin_app(cfg, engine=engine)
    async with client(cfg.admin_port, CHAT, httpx.ASGITransport(app=app), chat=True) as http:
        opened = (await http.post('/api/chat/agent/open', json={'cwd': str(a)})).json()
        assert opened == {'alias': 'a', 'head': heads(a), 'filtered': False, 'dirty': False}
        assert (await http.post('/api/chat/agent/open', json={'cwd': str(a / 'shop')})).json()['alias'] == 'a'
        assert (await http.post('/api/chat/agent/open', json={'cwd': 'relative'})).status_code == 404
        assert (await http.post('/api/chat/agent/open', json={'cwd': str(a), 'x': 1})).status_code == 404
        body = {'alias': 'a', 'head': opened['head'], 'request': ASK, 'steps': [], 'lang': 'ko'}
        url = '/api/chat/agent/step'
        sample = (await http.post(url, json=body)).json()
        assert sample['digest'] == hashlib.sha256(sample['preview'].encode()).hexdigest()
        assert 'shop/summary.py' in sample['preview'] and 'return sum' not in sample['preview']
        assert (await http.post(url, json={**body, 'alias': 'b'})).status_code == 409  # b is at another commit
        assert (await http.post(url, json={**body, 'alias': 'zz'})).status_code == 422
        assert (await http.post(url, json={**body, 'head': heads(b)})).status_code == 409
        assert (await http.post(url, json={**body, 'steps': [{'read': ['../x']}]})).status_code == 422
        assert (await http.post(url, json={**body, 'steps': [{'read': ['README.md']}] * 4})).status_code == 422
        key = '0123456789abcdef0123456789abcdef'
        assert (await http.post(url, json={**body, 'digest': 'x' * 64, 'request_id': key})).status_code == 409
        assert (await http.post(url, json={**body, 'digest': sample['digest']})).status_code == 422
        assert (await http.post(url, json=body, headers={'Authorization': ''})).status_code == 401
        assert not await engine.store.list_batches()
        ok = await http.post(url, json={**body, 'digest': sample['digest'], 'request_id': key})
        assert ok.status_code == 202 and len(await engine.store.list_batches()) == 1


def test_directive_and_test_report_shapes():
    names = {'a.py', 'b.py'}
    assert chat_agent.parse_directive({'read': ['a.py'], 'dot_mode': 'x'}, names) == {'read': ['a.py']}
    assert chat_agent.parse_directive({'modify': ['a.py']}, names) == {'modify': ['a.py'], 'readonly': []}
    for bad in ({'read': ['A.py']}, {'read': ['a.py', 'a.py']}, {'read': ['a.py'] * 6}, {'dot_mode': 'x'},
                {'modify': ['a.py'], 'readonly': ['a.py']}, {'search': 'x' * 101}):
        with pytest.raises(ValueError):
            chat_agent.parse_directive(bad, names)
    assert chat_agent.normalize_tests(TESTS_OK)['final'] == 'passed'
    for claim in ({**TESTS_OK, 'attempts': []}, {**TESTS_OK, 'executed': False}, 'passed', None,
                  {**TESTS_OK, 'attempts': [{'command': 'x', 'exit_code': True, 'result': 'y', 'z': 1}]}):
        assert chat_agent.normalize_tests(claim)['final'] == 'unknown'
    assert chat_agent.normalize_tests({**TESTS_OK, 'final': 'not_run', 'executed': False})['final'] == 'not_run'


async def test_line_endings_wholesale_change_is_refused_and_crlf_files_keep_theirs(tmp_path):
    crlf = b'def total(items):\r\n    return sum(items) / len(items)\r\n'
    fixed_crlf = b'def total(items):\r\n    return sum(items) if items else 0\r\n'
    repo = make_repo(tmp_path / 'crlf', {'shop/summary.py': crlf, 'tests/test_summary.py': 'x\n'})
    cfg = make_settings(tmp_path)
    cfg.paseo_agent_roots = {'c': repo}
    async with Rig(cfg, repo) as rig:
        rig.dot = Dot(rig.engine, good_script(new_text=fixed_crlf.decode().replace('\r\n', '\n')))
        shown = await rig.say(ASK, approve_all)
        assert text.TEXT['ko']['agent_apply_eol'] in shown[-1]
        assert (repo / 'shop/summary.py').read_bytes() == crlf
    async with Rig(cfg, repo) as rig:
        rig.dot = Dot(rig.engine, good_script(new_text=fixed_crlf.decode()))
        await rig.say(ASK, approve_all)
        assert (repo / 'shop/summary.py').read_bytes() == fixed_crlf
        assert git(repo, 'status', '--porcelain').decode().strip() == ''


async def test_autocrlf_checkout_gets_working_copy_line_endings(tmp_path):
    lf = 'def total(items):\n    return sum(items) / len(items)\n'
    repo = make_repo(tmp_path / 'auto', {'shop/summary.py': lf, 'tests/test_summary.py': 'x\n'}, eol=True)
    (repo / 'shop/summary.py').unlink()
    git(repo, 'checkout', '--', 'shop/summary.py')  # git itself writes the CRLF working copy
    cfg = make_settings(tmp_path)
    cfg.paseo_agent_roots = {'c': repo}
    async with Rig(cfg, repo) as rig:
        rig.dot = Dot(rig.engine, good_script(new_text='def total(items):\n    return sum(items) if items else 0\n'))
        await rig.say(ASK, approve_all)
        assert (repo / 'shop/summary.py').read_bytes() == b'def total(items):' + bytes([13, 10]) + b'    return sum(items) if items else 0' + bytes([13, 10])
        assert git(repo, 'show', 'HEAD:shop/summary.py').decode() == 'def total(items):\n    return sum(items) if items else 0\n'.replace('\r', '')


async def test_english_session_uses_english_text(world):
    cfg, a, _ = world
    async with Rig(cfg, a, lang='en') as rig:
        rig.dot = Dot(rig.engine, good_script())
        shown = await rig.say('Fix the empty cart total and test it.', approve_all)
        assert any('Applied and committed locally' in x for x in shown)
        assert rig.asked[-1][0] == text.TEXT['en']['agent_apply_title']


FAIL_THEN_PASS = {**TESTS_OK, 'final': 'failed', 'attempts': [{'command': 'python -m unittest', 'exit_code': 1, 'result': 'zero item broke'}]}


async def test_failed_report_makes_the_bridge_retry_with_the_previous_diff_and_failure(world):
    cfg, a, _ = world
    rounds = []
    first = 'def total(items):\n    return sum(i["price"] for i in items) / max(len(items), 1)\n'

    def script(kind, prompt, batch):
        if kind == 'code':
            rounds.append(batch['instructions'] + prompt)
            if len(rounds) == 1:
                return good_script(new_text=first, tests=FAIL_THEN_PASS)(kind, prompt, batch)
        return good_script()(kind, prompt, batch)

    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, script)
        await rig.say(ASK, approve_all)
        assert len(rounds) == 2
        assert 'zero item broke' not in rounds[0] and 'zero item broke' in rounds[1] and 'max(len(items), 1)' in rounds[1]
        titles = [t for t, _, _ in rig.asked]
        assert titles.count(text.TEXT['ko']['confirm_title']) == 4  # every round asks again
        assert (a / 'shop/summary.py').read_bytes() == NEW_A.encode()
        titles_seen = [(await rig.engine.store.get_batch(b['batch_id']))['title'] for b in await batches(rig)]
        assert any(t.startswith('[agent-explore]') for t in titles_seen)


async def test_retry_stops_after_two_extra_rounds_and_never_applies_a_failure(world):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, good_script(tests=FAIL_THEN_PASS))
        before = heads(a)
        await rig.say(ASK, approve_all)
        assert rig.dot.rounds.count('code') == 3 and heads(a) == before
        assert rig.shown()[-1] == text.TEXT['ko']['agent_no_apply_tests']


async def test_retry_needs_the_turn_key_of_the_batch(world):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, good_script(tests=FAIL_THEN_PASS))
        await rig.say(ASK, lambda t, ids: 'send' if 'apply' not in ids else None)
        code = [b for b in await batches(rig)][0]
        sent = [t for t in rig.dot.prompts]
        assert all(rig.adapter.sessions[rig.sid].turns[k].key not in p for k in rig.adapter.sessions[rig.sid].turns for p in sent)
        body = {'alias': 'a', 'head': heads(a), 'request': ASK, 'modify': ['shop/summary.py'],
                'readonly': ['tests/test_summary.py'], 'lang': 'ko'}
        other = next(iter(rig.adapter.sessions[rig.sid].turns))
        for retry in ({'batch': other}, {'batch': other, 'key': 'f' * 32}, {'batch': 'bat_' + '0' * 16, 'key': 'f' * 32}):
            r = await rig.http.post('/api/chat/agent/code', json={**body, 'retry': retry})
            assert r.status_code in (404, 422)


async def test_signing_blocks_the_apply(world):
    cfg, a, _ = world
    git(a, 'config', 'commit.gpgsign', 'true')
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, good_script())
        before = heads(a)
        shown = await rig.say(ASK, approve_all)
        assert text.TEXT['ko']['agent_apply_sign'] in shown[-1] and heads(a) == before


async def test_dirty_message_points_to_the_plain_chat_prefix(world):
    cfg, a, _ = world
    (a / 'README.md').write_text('x\n')
    async with Rig(cfg, a) as rig:
        shown = await rig.say(ASK, approve_all)
        assert '채팅: 질문' in shown[-1] and await batches(rig) == []


# ---- apply races: a person saving or staging while the apply runs ----
from dot_bridge import agent_apply, agent_git  # noqa: E402


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def make_plan_for(repo, files, request='fix'):
    head = heads(repo)
    hashes = {p: {'base': sha((repo / p).read_bytes()), 'result': sha(t)} for p, t in files.items()}
    return agent_apply.make_plan(repo, head, {'files': files, 'hashes': hashes}, request), head


@pytest.fixture
def raced(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / 'race', {'shop/summary.py': OLD_A, 'README.md': 'cart' + chr(10)})
    real = agent_git.run
    hooks = {}

    def run(top, *args, **kw):
        action = hooks.pop(args[0], None)
        if action:
            action()
        return real(top, *args, **kw)

    monkeypatch.setattr(agent_git, 'run', run)
    return repo, hooks


def test_edit_before_the_swap_is_never_overwritten(raced):
    repo, hooks = raced
    plan, head = make_plan_for(repo, {'shop/summary.py': NEW_A})
    user = OLD_A + '# autosaved' + chr(10)
    hooks['checkout-index'] = lambda: (repo / 'shop/summary.py').write_bytes(user.encode())
    with pytest.raises(agent_apply.ApplyError):
        agent_apply.apply(plan)
    assert (repo / 'shop/summary.py').read_text() == user and heads(repo) == head


def test_edit_after_the_swap_stays_and_the_commit_is_the_verified_text(raced):
    repo, hooks = raced
    plan, head = make_plan_for(repo, {'shop/summary.py': NEW_A})
    user = NEW_A + '# edited right after' + chr(10)
    hooks['update-ref'] = lambda: (repo / 'shop/summary.py').write_bytes(user.encode())
    agent_apply.apply(plan)
    assert git(repo, 'show', 'HEAD:shop/summary.py').decode() == NEW_A
    assert (repo / 'shop/summary.py').read_text() == user


def test_other_staged_file_never_enters_the_commit(raced):
    repo, hooks = raced
    plan, head = make_plan_for(repo, {'shop/summary.py': NEW_A})

    def stage():
        (repo / 'shop/other.py').write_bytes(b'X = 3' + bytes([10]))
        git(repo, 'add', 'shop/other.py')

    hooks['update-ref'] = stage
    agent_apply.apply(plan)
    assert git(repo, 'diff-tree', '--no-commit-id', '--name-only', '-r', 'HEAD').decode().split() == ['shop/summary.py']
    assert git(repo, 'diff', '--cached', '--name-only').decode().split() == ['shop/other.py']


def test_moved_head_fails_the_compare_and_only_our_files_are_restored(raced):
    repo, hooks = raced
    plan, head = make_plan_for(repo, {'shop/summary.py': NEW_A, 'README.md': 'new readme' + chr(10)})

    def user_commit():
        (repo / 'shop/user.py').write_bytes(b'U = 1' + bytes([10]))
        git(repo, 'add', 'shop/user.py')
        git(repo, 'commit', '-qm', 'user commit', '--', 'shop/user.py')

    hooks['update-ref'] = user_commit
    mine = heads(repo)
    with pytest.raises(agent_apply.ApplyError):
        agent_apply.apply(plan)
    assert (repo / 'shop/summary.py').read_bytes() == OLD_A.encode() and (repo / 'README.md').read_text() == 'cart' + chr(10)
    assert git(repo, 'status', '--porcelain').decode().strip() == '' and heads(repo) != head
    assert git(repo, 'log', '-1', '--format=%s').decode().strip() == 'user commit'
    assert not list((repo / '.git').glob('dot-apply-*'))


def test_failed_apply_keeps_a_newer_edit_and_the_backup(raced):
    repo, hooks = raced
    plan, head = make_plan_for(repo, {'shop/summary.py': NEW_A, 'README.md': 'new readme' + chr(10)})
    user = 'user edit after our write' + chr(10)

    def both():
        (repo / 'README.md').write_bytes(user.encode())
        (repo / 'shop/user.py').write_bytes(b'U = 1' + bytes([10]))
        git(repo, 'add', 'shop/user.py')
        git(repo, 'commit', '-qm', 'user commit', '--', 'shop/user.py')

    hooks['update-ref'] = both
    with pytest.raises(agent_apply.ApplyError) as info:
        agent_apply.apply(plan)
    assert info.value.key == 'agent_apply_rollback'
    assert (repo / 'README.md').read_text() == user
    assert (repo / 'shop/summary.py').read_bytes() == OLD_A.encode()
    assert list((repo / '.git').glob('dot-apply-*'))  # the originals stay recoverable


def test_a_path_recreated_during_the_swap_is_not_overwritten(raced, monkeypatch):
    repo, hooks = raced
    plan, head = make_plan_for(repo, {'shop/summary.py': NEW_A})
    real_link = agent_apply.os.link

    def link(src, dst):
        (repo / 'shop/summary.py').write_bytes(b'someone else' + bytes([10]))
        return real_link(src, dst)

    monkeypatch.setattr(agent_apply.os, 'link', link)
    with pytest.raises(agent_apply.ApplyError):
        agent_apply.apply(plan)
    assert (repo / 'shop/summary.py').read_bytes() == b'someone else' + bytes([10]) and heads(repo) == head


def test_a_repository_with_a_filter_attribute_is_refused(tmp_path):
    repo = make_repo(tmp_path / 'filt', {'a.txt': 'x' + chr(10), 'shop/summary.py': OLD_A, '.gitattributes': '*.txt filter=nothing' + chr(10)})
    assert agent_git.filtered(repo) is True
    with pytest.raises(agent_apply.ApplyError) as info:
        make_plan_for(repo, {'shop/summary.py': NEW_A})
    assert info.value.key == 'agent_apply_filter'
    plain = make_repo(tmp_path / 'plain', {'a.txt': 'x' + chr(10)})
    assert agent_git.filtered(plain) is False


async def test_filter_repository_never_starts_direct_work(tmp_path):
    repo = make_repo(tmp_path / 'filt2', {'a.txt': 'x' + chr(10), 'shop/summary.py': OLD_A, '.gitattributes': '*.txt filter=nothing' + chr(10)})
    cfg = make_settings(tmp_path)
    cfg.paseo_agent_roots = {'f': repo}
    async with Rig(cfg, repo) as rig:
        shown = await rig.say(ASK, approve_all)
        assert shown[-1] == text.TEXT['ko']['agent_filter'] and await batches(rig) == []


async def test_unexpected_error_ends_the_request_without_details(world, monkeypatch):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        async def boom(*args, **kw):
            raise RuntimeError('secret-path ' + ROOT_LIKE)
        monkeypatch.setattr('dot_bridge.paseo_acp_agent.route', boom)
        shown = await rig.say(ASK, approve_all)
        assert shown == [text.TEXT['ko']['internal_error']]
        assert rig.messages()[-1]['result']['stopReason'] == 'end_turn' and 'secret' not in rig.out.getvalue().decode()


async def test_the_next_request_shows_only_the_names_just_applied(world):
    cfg, a, _ = world
    async with Rig(cfg, a) as rig:
        rig.dot = Dot(rig.engine, good_script())
        await rig.say(ASK, approve_all)
        rig.dot.prompts.clear()
        await rig.say('안내 문구도 바꿔 줘', send_only, rid=4)
        first = rig.dot.prompts[0]
        assert '직전에 고쳐 적용한 파일' in first and first.count('shop/summary.py') >= 2
        assert NEW_A.strip().split(chr(10))[1] not in first.split('## 이 채팅에서')[1].split('## 파일 이름')[0]
