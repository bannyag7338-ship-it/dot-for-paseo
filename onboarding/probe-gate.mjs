// 브라우저 탐침 결과 판정. SKIP은 확인된 의존성 부재(python 실행 파일, playwright 모듈, Chromium)뿐이고
// 비정상 종료, 비정상 JSON, 빈 checks, 불완전 결과는 모두 실패다.
const SKIP_DEPS = ['playwright', 'chromium'];

// spawnSync 결과를 받아 { skipped, summary, failures } 를 돌려준다.
export function judgeProbe(probe) {
  const failures = [];
  const fail = (why) => failures.push('브라우저 탐침: ' + why);
  if (probe.error) {
    if (probe.error.code === 'ENOENT') return { skipped: true, summary: 'python 실행 파일 없음', failures };
    fail('실행 오류 ' + probe.error.message);
    return { skipped: false, summary: '', failures };
  }
  const lines = String(probe.stdout || '').trim().split(String.fromCharCode(10)).filter(Boolean);
  let result = null;
  try { result = lines.length ? JSON.parse(lines[lines.length - 1]) : null; } catch (e) { result = null; }
  const tail = String(probe.stderr || '').trim().split(String.fromCharCode(10)).slice(-1)[0] || '';
  if (!result || typeof result !== 'object' || Array.isArray(result)) {
    fail('결과 JSON 없음 또는 형식 오류 (종료 ' + probe.status + ') ' + tail);
    return { skipped: false, summary: '', failures };
  }
  if (result.skip !== undefined) {
    if (probe.status === 0 && SKIP_DEPS.includes(result.dependency) && typeof result.skip === 'string') {
      return { skipped: true, summary: result.skip, failures };
    }
    fail('허용되지 않는 SKIP (종료 ' + probe.status + ')');
    return { skipped: false, summary: '', failures };
  }
  const checks = result.checks;
  const names = checks && typeof checks === 'object' && !Array.isArray(checks) ? Object.keys(checks) : [];
  if (names.length === 0) fail('checks 비어 있음');
  else if (result.complete !== true) fail('불완전한 결과 (complete 아님)');
  else if (!Array.isArray(result.fails)) fail('fails 형식 오류');
  else {
    if (probe.status !== 0) fail('비정상 종료 ' + probe.status);
    for (const name of names) if (checks[name] !== true) failures.push('브라우저: ' + name);
    for (const name of result.fails) failures.push('브라우저 실패: ' + name);
    return { skipped: false, summary: names.length + '항목, 캡처 ' + result.shots_dir, failures };
  }
  return { skipped: false, summary: '', failures };
}
