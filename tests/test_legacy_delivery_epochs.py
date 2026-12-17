"""Migrate the pre-epoch delivery schema, including overlapping webhook retries."""
import asyncio
import json
import time

import pytest
from cryptography.fernet import Fernet

from dot_bridge.store import EVENT_NAME, BridgeStore


@pytest.mark.parametrize('case', ['mixed', 'old_success', 'current_success', 'no_event', 'missing', 'same_time'])
async def test_legacy_epochs(tmp_path, case):
    store = BridgeStore(tmp_path / 'legacy.sqlite3', Fernet.generate_key().decode())
    await store.initialize()
    for sub in ('a', 'b'):
        await store.upsert_subscription(
            subscription_id=sub, event_name=EVENT_NAME, owner='owner', channel='default',
            delivery_url=f'https://example.invalid/{sub}', secret='fake',
            expires_at=time.time()+3600, verified_at=time.time(), expected_revoke_epoch=0,
        )

    def seed(db):
        db.execute('ALTER TABLE deliveries RENAME TO unused_empty_table')
        db.execute('''CREATE TABLE deliveries (
            delivery_id TEXT PRIMARY KEY, subscription_id TEXT NOT NULL, batch_id TEXT NOT NULL,
            event_name TEXT NOT NULL, payload_json TEXT NOT NULL, status TEXT NOT NULL,
            attempts INTEGER NOT NULL, next_attempt_at REAL NOT NULL, leased_until REAL,
            last_error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)''')
        db.execute("INSERT INTO batches(batch_id,title,status,created_at,updated_at) VALUES ('x','x','queued',1,2)")
        db.execute("INSERT INTO tasks(task_id,batch_id,seq,title,prompt,status,created_at,updated_at) "
                   "VALUES ('t','x',1,'t','p','queued',1,2)")
        if case != 'missing':
            db.execute('INSERT INTO wake_log(batch_id,wake_epoch,event_attempted_at,fallback_due_at,updated_at) '
                       'VALUES (?,?,?,?,?)', ('x', 3, None if case == 'no_event' else 2, time.time()+600, 2))
        for event in ('old', 'new'):
            if event == 'new' and case == 'no_event':
                continue
            stamp = 2 if event == 'new' or case == 'same_time' else 1
            for sub in ('a', 'b'):
                success = (event == 'old' and case == 'old_success') or (
                    event == 'new' and case == 'current_success' and sub == 'a')
                db.execute('INSERT INTO deliveries VALUES (?,?,?,?,?,?,0,0,NULL,NULL,?,?)',
                           (event+sub, sub, 'x', EVENT_NAME, json.dumps({'eventId':event}),
                            'delivered' if success else 'pending', stamp, 9))

    await store.run(seed)
    await asyncio.gather(store.initialize(), store.initialize())
    sent = []
    while delivery := await store.claim_due_delivery():
        sent.append((delivery['payload']['eventId'], delivery['subscription_id']))
        await store.mark_delivery_result(delivery_id=delivery['delivery_id'], batch_id='x',
                                         success=False, attempts=1)
    if case == 'no_event':
        assert not sent
        return
    if case == 'missing':
        assert len({event for event, _ in sent}) == 1
        assert all(event not in ('old', 'new') for event, _ in sent)
    else:
        assert all(event == 'new' for event, _ in sent)
    assert sorted(sub for _, sub in sent) == (['b'] if case == 'current_success' else ['a', 'b'])
    fallback = await store.claim_due_smtp_fallback(cooldown_seconds=0)
    assert bool(fallback) == (case != 'current_success')
