"""Opt-in coding turns. Only the bridge sees the repository and its settings."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .pack import (
    PackError, _alias_repo, _git, _parse_spec, _strict_loads, _unsafe_char, build_pack, verify_result,
)
from .paseo_acp_queue import check
from .sandbox import ReadOnlySandbox


def prepare(settings, command: str):
    """Rebuild on send so the approval covers the exact preview, including HEAD."""
    if not isinstance(command, str) or not command.startswith('/code ') or len(command) > 32000:
        raise PackError('invalid command')
    paths, _, instructions = command[6:].partition(' -- ')
    check(instructions)
    modify, readonly = [], []
    specs = paths.split()
    if not 1 <= len(specs) <= 32:
        raise PackError('expected 1 to 32 files')
    for spec in specs:
        name = spec.removeprefix('?')
        alias, _ = _parse_spec(name)
        if alias not in settings.paseo_coding_roots:
            raise PackError('not a coding root')
        (readonly if spec.startswith('?') else modify).append(name)
    if not modify:
        raise PackError('missing modify file')
    return prepare_specs(settings, modify, readonly, instructions)


def prepare_specs(settings, modify, readonly, instructions, *, base=None, addendum=''):
    """One pack from already-split ``alias:path`` specs. ``base`` pins the commit (default: current HEAD)."""
    sandbox = ReadOnlySandbox(settings.skills_dir, settings.readonly_roots)
    _, top, _ = _alias_repo(settings, sandbox, _parse_spec(modify[0])[0])
    if base is None:
        base = _git(top, 'rev-parse', '--verify', 'HEAD').decode('ascii').strip()
    with TemporaryDirectory() as folder:
        root = Path(folder)
        task, out = root / 'task.txt', root / 'pack'
        task.write_bytes(instructions.encode('utf-8'))
        build_pack(settings, modify=modify, readonly=readonly, base=base, instructions_file=task,
                   acceptance_file=None, out=out, title='Paseo')
        batch = _strict_loads((out / 'batch.json').read_text('utf-8'), 'batch')
        manifest = _strict_loads((out / 'manifest.json').read_text('utf-8'), 'manifest')
    # The server supplies its own per-turn request ID, not the CLI's pack ID.
    del batch['request_id']
    batch['persistent'] = True
    batch['tasks'][0]['max_attempts'] = 1
    if addendum:
        batch['instructions'] += addendum
        if len(batch['instructions']) > 16000:
            raise PackError('instructions too long')
    preview = json.dumps(batch, ensure_ascii=False, indent=2)
    # Escape invisible formatting as JSON (including surrogate pairs). Literal
    # backslashes stay doubled, so parsing the preview still gives the exact batch.
    preview = ''.join(json.dumps(c)[1:-1] if c != '\n' and _unsafe_char(c) else c for c in preview)
    digest = hashlib.sha256(preview.encode('utf-8')).hexdigest()
    return batch, manifest, preview, digest


def verified_summary(settings, manifest, task):
    """No returned path is used as a filename. Never execute or apply the result."""
    if any(f['alias'] not in settings.paseo_coding_roots for f in manifest['files']):
        raise PackError('coding root no longer allowed')
    with TemporaryDirectory() as folder:
        meta, result = Path(folder) / 'manifest.json', Path(folder) / 'collect.json'
        meta.write_text(json.dumps(manifest), encoding='utf-8')
        result.write_text(json.dumps({'tasks': [task]}), encoding='utf-8')
        report = verify_result(settings, meta, result, task['task_id'])
    return {'base': report['base_sha'], 'diff': [line for f in report['files'] for line in f['diff']],
            'tests': task['result'].get('tests'), 'notes': task['result'].get('notes'),
            'test_sources': report['test_sources']}
