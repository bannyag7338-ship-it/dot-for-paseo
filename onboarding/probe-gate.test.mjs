// 탐침 판정 합성 시험 — `node onboarding/probe-gate.test.mjs`
// 브라우저 없이 judgeProbe가 이상 결과를 실패로, 확인된 의존성 부재만 SKIP으로 판정하는지 본다.
import { judgeProbe } from './probe-gate.mjs';

const okJson = (extra) => JSON.stringify({ checks: { a: true }, fails: [], complete: true, shots_dir: 'x', ...extra });
const cases = [
  ['정상', { status: 0, stdout: okJson() }, 'pass'],
  ['비정상 종료(트레이스백)', { status: 1, stdout: '', stderr: 'Traceback ValueError' }, 'fail'],
  ['종료 0이지만 출력 없음', { status: 0, stdout: '' }, 'fail'],
  ['비정상 JSON', { status: 0, stdout: '{not json' }, 'fail'],
  ['JSON이 배열', { status: 0, stdout: '[]' }, 'fail'],
  ['빈 checks', { status: 0, stdout: JSON.stringify({ checks: {}, fails: [], complete: true }) }, 'fail'],
  ['checks 없음', { status: 0, stdout: JSON.stringify({ fails: [], complete: true }) }, 'fail'],
  ['불완전 결과(complete 없음)', { status: 0, stdout: JSON.stringify({ checks: { a: true }, fails: [] }) }, 'fail'],
  ['검사 하나 실패 + 종료 1', { status: 1, stdout: okJson({ checks: { a: true, b: false }, fails: ['b'] }) }, 'fail'],
  ['검사 false인데 종료 0', { status: 0, stdout: okJson({ checks: { a: false }, fails: [] }) }, 'fail'],
  ['fails 있는데 종료 0', { status: 0, stdout: okJson({ fails: ['z'] }) }, 'fail'],
  ['정상 JSON이나 종료 2', { status: 2, stdout: okJson() }, 'fail'],
  ['임의 사유 SKIP', { status: 0, stdout: JSON.stringify({ skip: 'whatever' }) }, 'fail'],
  ['오류 종료 SKIP', { status: 1, stdout: JSON.stringify({ skip: 'x', dependency: 'playwright' }) }, 'fail'],
  ['알 수 없는 의존성 SKIP', { status: 0, stdout: JSON.stringify({ skip: 'x', dependency: 'other' }) }, 'fail'],
  ['spawn 오류(ENOENT 아님)', { error: Object.assign(new Error('boom'), { code: 'EPERM' }) }, 'fail'],
  ['playwright 부재', { status: 0, stdout: JSON.stringify({ skip: 'missing', dependency: 'playwright' }) }, 'skip'],
  ['chromium 부재', { status: 0, stdout: JSON.stringify({ skip: 'missing', dependency: 'chromium' }) }, 'skip'],
  ['python 부재', { error: Object.assign(new Error('nf'), { code: 'ENOENT' }) }, 'skip']
];
const bad = [];
for (const [name, probe, want] of cases) {
  const r = judgeProbe(probe);
  const got = r.failures.length ? 'fail' : r.skipped ? 'skip' : 'pass';
  if (got !== want) bad.push(name + ' (기대 ' + want + ', 실제 ' + got + ')');
}
if (bad.length) {
  console.error('FAIL ' + bad.length);
  for (const b of bad) console.error(' - ' + b);
  process.exit(1);
}
console.log('PASS: 탐침 판정 합성 ' + cases.length + '건');
