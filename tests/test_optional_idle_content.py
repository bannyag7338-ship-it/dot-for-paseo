"""Smoke-test a distribution built without the private research content."""

import shutil
import subprocess
import sys
from pathlib import Path


def test_bridge_without_idle_content(tmp_path):
    package = tmp_path / "dot_bridge"
    package.mkdir()
    for source in (Path(__file__).parents[1] / "src" / "dot_bridge").glob("*.py"):
        if source.name not in ("idle_content.py", "concert_radar.py"):
            shutil.copyfile(source, package / source.name)

    # A fresh interpreter cannot reuse modules already imported during collection.
    script = """
import asyncio, sys
from pathlib import Path
from cryptography.fernet import Fernet
sys.path.insert(0, sys.argv[1])
from dot_bridge import apps, idle_radar, public_cli
from dot_bridge.config import Settings
from dot_bridge.engine import DotBridgeEngine

root = Path(sys.argv[1])
assert Path(idle_radar.__file__).parent == root / 'dot_bridge'
assert not idle_radar.content_available()

async def check():
    cfg = Settings(public_base_url='https://example.invalid', owner_key='a'*32, api_key='b'*32,
                   storage_key=Fernet.generate_key().decode(), db_path=root / 'test.db', skills_dir=root)
    assert not cfg.idle_radar.enabled
    for enabled in (False, True):
        cfg.idle_radar.enabled = enabled
        app = DotBridgeEngine(cfg)
        await app.initialize()
        assert not app.store.idle_enabled
        assert await app.store.try_idle_radar() is None
        batch = await app.enqueue_batch(title='manual', tasks=[dict(title='one', prompt='test')])
        response = await app.store.claim_tasks(worker_id='test')
        assert response['claimed'][0]['batch_id'] == batch['batch_id']
        await app.close()

asyncio.run(check())
"""
    subprocess.run([sys.executable, "-I", "-c", script, str(tmp_path)], check=True, timeout=60)
