// 브라우저 회귀 시험 — `node onboarding/preview.browser.test.mjs`
// 외부 패키지를 설치하지 않는다. 아래 순서로 확인한다.
//   1) 소스 수준 회귀(복사 판정, 지연 결과 무시, 포커스, 숨김 버튼, 문구, 터치 높이)
//   2) browser-probe.py를 실행해 실제 브라우저에서 같은 항목과 넘침을 확인한다.
//      Python+Playwright와 Chromium이 이미 있으면 실행한다. 없는 것이 확인된 경우만 SKIP이고 나머지 이상은 실패다.
// 캡처는 저장소 밖 TEMP(DOT_ONBOARDING_SHOTS, 기본 %TEMP%\dot-onboarding-browser-shots)에만 쓴다.
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { spawnSync } from 'node:child_process';
import { judgeProbe } from './probe-gate.mjs';

const here = dirname(fileURLToPath(import.meta.url));
const html = readFileSync(join(here, 'index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*)<\/script>/)[1];
const failures = [];
const check = (name, ok) => { if (!ok) failures.push(name); };

// 1. 복사: 실패 경로는 실패만, 성공 경로는 성공만 알린다.
const fallbackBody = script.match(/function fallback\(\) \{([\s\S]*?)\n    \}/);
check('복사 실패 경로 있음', Boolean(fallbackBody));
check('복사 실패에서 성공 알림 없음', Boolean(fallbackBody) && !fallbackBody[1].includes('s5copyOk'));
check('복사 실패 문구 분리', script.includes("setLive('s5copyFail')"));
check('복사 성공 별도 경로', script.includes("setLive('s5copyOk')"));
check('liveCopied 잔재 없음', !script.includes('liveCopied'));

// 2. 지연된 복사 결과 무시.
check('복사 티켓 비교', script.includes('ticket === copyTicket') && script.includes('view.step === 5'));
check('언어 변경 시 티켓 증가', /function setLang[\s\S]{0,400}copyTicket \+= 1/.test(script));
check('단계 이동 시 티켓 증가', /function go\(step\)[\s\S]{0,300}copyTicket \+= 1/.test(script));
check('상위 변경 시 티켓 증가', /function resetFrom[\s\S]{0,120}copyTicket \+= 1/.test(script));

// 3. 내비게이션 숨김(자리 유지).
check('1단계 이전 숨김', /view\.step === 1 \? 'hidden'/.test(script));
check('5단계 다음 숨김', /view\.step === 5 \? 'hidden'/.test(script));
check('숨김은 visibility', script.includes(".style.visibility"));

// 4. 포커스.
check('제목 포커스 가능', /id="step-title" tabindex="-1"/.test(html));
check('단계 이동 후 제목 포커스', /function go\(step\)[\s\S]{0,300}focusTitle\(\)/.test(script));
check('제목을 화면 안으로', /function focusTitle\(\)[\s\S]{0,500}scrollBy/.test(script));
check('재렌더 포커스 유지 함수', /function keepFocus\(render\)/.test(script));
check('입력 변경에 포커스 유지', /if \(t\.id === 'b2-connected'\)[\s\S]{0,90}keepFocus/.test(script));
check('라디오 변경에 포커스 유지', /if \(t\.name === 'g'\)[\s\S]{0,90}keepFocus/.test(script));
check('계정 버튼 포커스 유지', /if \(t\.dataset\.acct\)[\s\S]{0,120}keepFocus/.test(script));
check('채팅 선택 포커스 유지', /if \(t\.dataset\.chat\)[\s\S]{0,200}keepFocus/.test(script));

// 5. 언어 전환 상태 유지.
check('details 열림 상태 저장', /state\.detailsOpen = event\.target\.open/.test(script));
check('details 다시 열기', /state\.detailsOpen \? ' open'/.test(script));
check('모달 오류 상태 저장', /state\.dlgError/.test(script));
check('모달 포커스 복원', /if \(focusId\)[\s\S]{0,200}\.focus\(\)/.test(script));

// 6. 모바일 복사 터치 높이.
check('복사 버튼 44px', /#btn-copy\{min-height:44px/.test(html));

// 7. 문구.
const dict = html.match(/var I18N = ([\s\S]*?)\n  \/\* I18N_END \*\//)[1].replace(/;\s*$/, '');
const I18N = new Function('return ' + dict)();
check('기본 채팅 지침(ko)', I18N.ko.s5pGuide === '기본 채팅 지침');
check('기본 채팅 지침(en)', I18N.en.s5pGuide === 'Default chat instructions');
check('예시 답변 숫자만(ko, 배지 별도)', I18N.ko.s5rSend === '42');
check('예시 답변 숫자만(en, 배지 별도)', I18N.en.s5rSend === '42');

// 7-1. 이번 수정 회귀(모달 오류 지움, aria-pressed, 접근성 이름).
check('대화상자 이름 연결', /<dialog id="dlg" aria-labelledby="dlg-title"/.test(html));
check('세 채팅 버튼 aria-pressed', (script.match(/data-chat="(local|send|reject)" aria-pressed="'/g) || []).length === 3);
check('체크 시 오류 지움', /t\.id === 'dlg-check' && t\.checked && state\.dlgError/.test(script));

check('닫을 때 오류 알림 지움', /function closeDialog\(\)[\s\S]{0,300}clearLive\(\)/.test(script));
check('미리보기 조건 전 disabled', /id="btn-preview"[^\n]*disabled/.test(script));
check('계정 상태는 설치 상태에서 파생', /function acctValue\(key\)/.test(script) && !/state\.account\[t\.dataset\.acct\] = 'example'/.test(script));

// 8. 실제 브라우저 탐침(browser-probe.py) 실행.
//    SKIP은 확인된 의존성 부재(python 실행 파일, playwright 모듈, Chromium 실행 파일)뿐이다.
//    그 밖의 비정상 종료, 비정상 JSON, 빈 checks, 불완전 결과는 모두 실패다.
const probe = spawnSync('python', [join(here, 'browser-probe.py')], {
  encoding: 'utf8',
  env: { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf8' }
});
const judged = judgeProbe(probe);
for (const f of judged.failures) check(f, false);
const browserSkipped = judged.skipped;
const browserSummary = judged.summary;
console.log(browserSkipped ? 'SKIP(브라우저): ' + browserSummary : '브라우저 탐침 ' + browserSummary);

if (failures.length) {
  console.error(`FAIL ${failures.length}`);
  for (const f of failures) console.error(' - ' + f);
  process.exit(1);
}
console.log(browserSkipped
  ? 'PASS(정적만): 소스 회귀 통과. 브라우저 확인은 SKIP이라 실행하지 않았습니다.'
  : 'PASS: 복사 판정, 지연 결과, 포커스, 숨김 버튼, 문구, 터치 높이, 브라우저 확인');
