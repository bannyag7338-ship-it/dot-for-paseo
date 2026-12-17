// 정적 확인 시험 — 브라우저 없이 `node onboarding/preview.test.mjs`로 실행한다.
// 화면 상호작용,언어 보존은 headless Playwright로 따로 실행했고 결과는 README에 적었다.
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const html = readFileSync(join(here, 'index.html'), 'utf8');
const failures = [];
function check(name, condition) {
  if (!condition) failures.push(name);
}

// 1. 단일 독립 파일: 외부 자원,링크,네트워크가 없다.
check('외부 링크 없음', !/<a\s/i.test(html) && !/href\s*=\s*["']http/i.test(html));
check('http(s) 주소 없음', !/https?:\/\//i.test(html));
check('외부 스크립트,스타일 없음', !/<script[^>]+src=/i.test(html) && !/<link[^>]+href=/i.test(html));
check('네트워크 API 없음', !/fetch\(|XMLHttpRequest|WebSocket|EventSource|sendBeacon/.test(html));
check('저장 API 없음', !/localStorage|sessionStorage|indexedDB|document\.cookie/.test(html));
check('파일/비밀번호 입력 없음', !/<input[^>]+type=["'](file|password)/i.test(html));
check('설치 명령/자격 증명 문구 없음', !/dot-bridge (init|serve)|pip install|\$env:|Invoke-Expression/.test(html));
const MIDDOT = String.fromCharCode(0xb7);
check('가운뎃점 없음(소스)', !html.includes(MIDDOT));
check('가운뎃점 없음(숫자 엔티티)', !/&#183;|&middot;/.test(html));

// 2. CSP: 외부 연결 차단.
const csp = html.match(/http-equiv="Content-Security-Policy" content="([^"]+)"/i);
check('CSP 존재', Boolean(csp));
if (csp) {
  for (const rule of ["default-src 'none'", "connect-src 'none'", "base-uri 'none'", "form-action 'none'"]) {
    check(`CSP ${rule}`, csp[1].includes(rule));
  }
}

// 3. 사전 파싱과 누락 차단.
const dictSource = html.match(/\/\* I18N_START \*\/[\s\S]*?var I18N = ([\s\S]*?)\n  \/\* I18N_END \*\//);
check('I18N 블록', Boolean(dictSource));
let I18N = null;
if (dictSource) {
  I18N = new Function('return ' + dictSource[1].replace(/;\s*$/, ''))();
  check('사전에 ko/en', Boolean(I18N.ko) && Boolean(I18N.en));
}
if (I18N) {
  const ko = Object.keys(I18N.ko);
  const en = Object.keys(I18N.en);
  const missingInEn = ko.filter((key) => !en.includes(key));
  const missingInKo = en.filter((key) => !ko.includes(key));
  check(`en 누락 키 ${missingInEn.join(',')}`, missingInEn.length === 0);
  check(`ko 누락 키 ${missingInKo.join(',')}`, missingInKo.length === 0);
  const empty = [...ko, ...en].filter((key) => !String(I18N.ko[key] || '').trim() || !String(I18N.en[key] || '').trim());
  check(`빈 문자열 키 ${empty.join(',')}`, empty.length === 0);
  const hangulInEn = en.filter((key) => /[가-힣]/.test(I18N.en[key]) && !/[가-힣]/.test(I18N.ko[key]) === false);
  // English values must not contain Hangul except the two language-button labels.
  const enWithHangul = en.filter((key) => /[가-힣]/.test(I18N.en[key]) && !['langKo'].includes(key));
  check(`en 값에 한글 ${enWithHangul.join(',')}`, enWithHangul.length === 0);
}

// 4. 코드가 참조하는 키가 사전에 있는지.
if (I18N) {
  const code = html.replace(dictSource[0], '');
  const unused = Object.keys(I18N.ko).filter((key) => !code.includes("'" + key + "'"));
  check(`미사용 키 ${unused.join(',')}`, unused.length === 0);
  // 반대 방향: 코드가 참조하는 키가 한쪽 언어에라도 없으면 실패한다.
  // 참조 후보 = t('키'), setLive('키') 직접 호출 + 키 이름 규칙에 맞는 모든 작은따옴표 문자열.
  const refs = new Set();
  for (const m of code.matchAll(/(?:t|setLive)\(\s*'([A-Za-z0-9]+)'/g)) refs.add(m[1]);
  for (const m of code.matchAll(/'((?:s[1-5]|a[A-Z]|dlg[A-Z]|live[A-Z]|step[0-9A-Z]|chip[A-Z])[A-Za-z0-9]*)'/g)) refs.add(m[1]);
  const lacking = [...refs].filter((key) => !(key in I18N.ko) || !(key in I18N.en));
  check(`코드가 참조하지만 사전에 없는 키 ${lacking.join(',')}`, lacking.length === 0);
  check('참조 키 수집이 비어 있지 않음', refs.size > 40);
}

// 5. 고정 표기,구조.
check('가칭 Dot for Paseo', html.includes('Dot for Paseo'));
check('언어 버튼', /data-lang="ko"/.test(html) && /data-lang="en"/.test(html));
check('언어 버튼 두 곳(상단,모달)', (html.match(/id="lang"/g) || []).length === 1 && (html.match(/id="dlg-lang"/g) || []).length === 1);
check('기본 언어 판정', /navigator\.language/.test(html) && /\^ko\/i\.test\(navigator\.language/.test(html));
check('등록 이름 고정 안내', /s4name/.test(html) && !/새 이름을 쓰/.test(html) && !/new name/.test(html));
check('전송 순서 로컬,전송,거절', html.indexOf('id="chat-local"') < html.indexOf('id="chat-send"') && html.indexOf('id="chat-send"') < html.indexOf('id="chat-reject"'));
check('전송 미리보기(질문,지침,직전)', /s5pQ/.test(html) && /s5pGuide/.test(html) && /s5pHistory/.test(html));
check('상단 배지 문구', html.includes('오프라인 미리보기: 설정 변경이나 전송 없음') && html.includes('Offline preview: no changes or messages sent'));
check('5단계 제목', html.includes("step5: '채팅 예시'") && html.includes("step5: 'Chat example'"));
check('변경 미리보기 버튼', html.includes("s4preview: '변경 미리보기'") && html.includes("s4preview: 'Preview changes'"));
check('초기화 모달은 확인 요구 없음', /kind !== 'disconnect'/.test(html) && /state\.dlgKind === 'disconnect' && !q\('dlg-check'\)\.checked/.test(html));
check('동의가 채팅 실행을 넓히지 않음', html.includes('일반 채팅은 코드를 실행하지 않습니다') && html.includes('does not let ordinary chat run code'));
check('HTTP 횟수 오해 방지(배차 없음)', !/배차/.test(html) && !/batch|dispatched/i.test(html));
check('해제 자동 취소 아님', /자동으로 취소되지 않습니다/.test(html) && /does not automatically cancel running work/i.test(html));
check('모달 예시 표기', /dlgEx/.test(html));
check('계정 4줄', ['aConn', 'aSub', 'aPerm', 'aResp'].every((k) => html.includes(k)));
check('대화상자 접근성 이름', /aria-labelledby="dlg-title"/.test(html));
check('채팅 버튼 aria-pressed 명시', (html.match(/data-chat="(local|send|reject)" aria-pressed=/g) || []).length === 3);
check('상태와 뷰 분리', /function base\(\)/.test(html) && /function renderStep[1-5]\(\)/.test(html) && /function renderAccount\(\)/.test(html));
check('언어 전환 함수', /function setLang\(lang\)/.test(html));

// 6. 반응형,접근성.
for (const [name, pattern] of [
  ['모바일 미디어쿼리', /max-width:620px/], ['다크 모드', /prefers-color-scheme:dark/],
  ['축소 동작 존중', /prefers-reduced-motion:reduce/], ['포커스 표시', /:focus-visible/],
  ['스크린리더 상태', /role="status" aria-live="polite"/], ['언어 그룹 이름', /langGroup/]
]) check(name, pattern.test(html));

if (failures.length) {
  console.error(`FAIL ${failures.length}`);
  for (const failure of failures) console.error(' - ' + failure);
  process.exit(1);
}
console.log('PASS: 오프라인,CSP,사전 누락,표기,구조,반응형 확인');
