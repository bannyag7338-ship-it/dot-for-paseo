# 브라우저 회귀 탐침 — `node onboarding/preview.browser.test.mjs`가 호출한다.
# 외부 패키지를 설치하지 않는다. 이미 있는 Playwright(Python)와 Chromium이 없으면 SKIP으로 끝난다.
# 클립보드는 페이지 안에서 모의 객체로 바꿔 성공,실패,지연을 재현한다. 실제 클립보드는 건드리지 않는다.
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SHOTS = os.environ.get("DOT_ONBOARDING_SHOTS") or os.path.join(
    os.environ.get("TEMP", "/tmp"), "dot-onboarding-browser-shots")
FILE = "file:///" + os.path.join(HERE, "index.html").replace("\\", "/")

try:
    from playwright.sync_api import sync_playwright
except ModuleNotFoundError as exc:  # Playwright 모듈이 없음이 확인되면 설치하지 않고 건너뛴다.
    if getattr(exc, "name", "") and str(exc.name).split(".")[0] == "playwright":
        print(json.dumps({"skip": "playwright unavailable: %s" % exc, "dependency": "playwright"}))
        sys.exit(0)
    raise


def find_browser():
    root = os.path.join(os.path.expanduser("~"), "AppData", "Local", "ms-playwright")
    candidates = []
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            for rel in ("chrome-win64/chrome.exe", "chrome-headless-shell-win64/chrome-headless-shell.exe"):
                path = os.path.join(root, name, rel)
                if os.path.isfile(path):
                    candidates.append(path)
    return candidates[-1] if candidates else None


def main():
    exe = find_browser()
    result = {"checks": {}, "shots": []}
    fails = []

    def ck(name, ok):
        result["checks"][name] = bool(ok)
        if not ok:
            fails.append(name)

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()
        except Exception as exc:
            if "Executable doesn't exist" in str(exc):  # Chromium 실행 파일 부재가 확인된 경우만 SKIP
                print(json.dumps({"skip": "chromium unavailable", "dependency": "chromium"}))
                sys.exit(0)
            raise
        errors = []
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, locale="ko-KR", permissions=[])
        pg = ctx.new_page()
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(FILE)
        pg.wait_for_timeout(100)

        # 1. 복사 실패는 실패만 알린다(모의 클립보드).
        pg.evaluate("""() => {
          window.clipCalls = [];
          Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
            writeText(text) { window.clipCalls.push(text); return Promise.reject(new Error('denied')); }
          }});
        }""")
        pg.click("#btn-check")
        pg.click("#btn-next")
        for cid in ["#b2-connected", "#b2-consent", "#b2-subscribed"]:
            pg.check(cid)
        pg.click("#btn-next")
        pg.click("#btn-next")
        for cid in ["#r-backup", "#r-only", "#r-auto"]:
            pg.check(cid)
        pg.click("#btn-preview")
        pg.click("#btn-next")
        pg.click("#btn-copy")
        pg.wait_for_timeout(250)
        ck("복사 실패 안내", "직접 선택해 복사" in pg.inner_text("#copy-note"))
        ck("복사 실패 시 성공 알림 없음", "복사했습니다" not in pg.inner_text("#live"))
        ck("모의 클립보드 writeText 호출됨(실제 클립보드 미사용)", len(pg.evaluate("() => window.clipCalls")) >= 1)

        # 2. 지연된 성공이 언어 변경 뒤에 표시되지 않는다.
        pg.evaluate("""() => {
          window.resolveCopy = null;
          Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
            writeText() { return new Promise((res) => { window.resolveCopy = res; }); }
          }});
        }""")
        pg.evaluate("""() => { document.getElementById('copy-note').textContent = ''; }""")
        pg.click("#btn-copy")
        pg.click("#lang [data-lang='en']")
        pg.wait_for_timeout(60)
        pg.evaluate("() => { if (window.resolveCopy) window.resolveCopy(); }")
        pg.wait_for_timeout(120)
        ck("지연 성공 무시(언어 변경)", "복사했습니다" not in pg.inner_text("#copy-note"))
        pg.click("#lang [data-lang='ko']")

        # 3. 지연된 성공이 단계 이동 뒤에 표시되지 않는다.
        pg.evaluate("""() => {
          window.resolveCopy = null;
          Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
            writeText() { return new Promise((res) => { window.resolveCopy = res; }); }
          }});
        }""")
        pg.click("#btn-copy")
        pg.click("#btn-prev")
        pg.click("#btn-next")
        pg.evaluate("() => { if (window.resolveCopy) window.resolveCopy(); }")
        pg.wait_for_timeout(120)
        ck("지연 성공 무시(단계 이동)", "복사했습니다" not in pg.inner_text("#copy-note"))

        # 성공 경로 확인
        pg.evaluate("""() => {
          Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
            writeText() { return Promise.resolve(); }
          }});
        }""")
        pg.click("#btn-copy")
        pg.wait_for_timeout(150)
        ck("복사 성공 안내", "복사했습니다" in pg.inner_text("#copy-note"))

        # 4. 문구: 기본 채팅 지침, 예시 답변만.
        body = pg.inner_text("#step-body")
        ck("지침 표기(ko)", "기본 채팅 지침" in body)
        pressed = pg.evaluate("""() => [...document.querySelectorAll('#chat-group button')].map((b) => b.getAttribute('aria-pressed'))""")
        ck("세 버튼 모두 aria-pressed 표기", pressed == ["false", "false", "false"])
        pg.click("[data-chat='send']")
        pressed = pg.evaluate("""() => [...document.querySelectorAll('#chat-group button')].map((b) => b.getAttribute('aria-pressed'))""")
        ck("선택 하나만 true", pressed == ["false", "true", "false"])
        pg.click("[data-chat='send']")
        res = pg.inner_text("#step-body .res")
        ck("전송 결과 배지와 42(ko)", res.count("예시") == 1 and res.count("42") == 1 and "예시 답변" not in res)
        ck("실제 전송 완료 주장 없음", "전송했습니다" not in pg.inner_text("#step-body"))

        # 4-1. 한영 5단계 문구와 375px 넘침, 질문과 답변 함께 안내.
        for lg, hist, badge in (("ko", "질문과 답변", "예시"), ("en", "question and answer", "Example")):
            pg.click("#lang [data-lang='%s']" % lg)
            ck("직전 문답 안내 질문과 답변 함께(%s)" % lg, hist in pg.inner_text(".preview"))
            pg.click("[data-chat='send']") if pg.get_attribute("[data-chat='send']", "aria-pressed") != "true" else None
            r = pg.inner_text("#step-body .res")
            ck("배지 하나와 42 하나(%s)" % lg, r.count(badge) == 1 and r.count("42") == 1 and "answer 42" not in r.lower())
            pg.set_viewport_size({"width": 375, "height": 760})
            ov = pg.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
            ck("375px 5단계 넘침 없음(%s)" % lg, ov)
            os.makedirs(SHOTS, exist_ok=True)
            pg.screenshot(path=os.path.join(SHOTS, "step5-375-%s.png" % lg))
            pg.set_viewport_size({"width": 1440, "height": 900})
        pg.click("#lang [data-lang='ko']")
        pg.click("[data-chat='send']") if pg.get_attribute("[data-chat='send']", "aria-pressed") == "true" else None

        # 5. 내비게이션 숨김.
        pg.click("#tab-account")
        pg.click("#tab-install")
        pg.click(".step[data-step='1']")
        ck("1단계 이전 숨김", pg.evaluate("() => getComputedStyle(document.getElementById('btn-prev')).visibility") == "hidden")
        pg.click("#btn-check")
        pg.click("#btn-next")
        for cid in ["#b2-connected", "#b2-consent", "#b2-subscribed"]:
            pg.check(cid)
        pg.click("#btn-next")
        pg.click("#btn-next")
        for cid in ["#r-backup", "#r-only", "#r-auto"]:
            pg.check(cid)
        pg.click("#btn-preview")
        pg.click("#btn-next")
        ck("5단계 다음 숨김", pg.evaluate("() => getComputedStyle(document.getElementById('btn-next')).visibility") == "hidden")
        ck("숨김에도 폭 유지(높이)", pg.evaluate("() => document.getElementById('btn-next').offsetWidth > 0"))

        # 6. 단계 이동: 제목 포커스 + 화면 안.
        pg.click(".step[data-step='2']")
        pg.wait_for_timeout(80)
        focus = pg.evaluate("() => document.activeElement && document.activeElement.id")
        ck("단계 이동 후 제목 포커스", focus == "step-title")
        geom = pg.evaluate("""() => {
          const t = document.getElementById('step-title').getBoundingClientRect();
          const h = document.querySelector('header').getBoundingClientRect();
          return { top: t.top, bottom: t.bottom, headerBottom: h.bottom, vh: innerHeight };
        }""")
        ck("제목이 화면 안", geom["top"] >= 0 and geom["bottom"] <= geom["vh"])
        ck("제목이 머리글 아래", geom["top"] >= geom["headerBottom"] - 1)

        # 7. 입력/라디오/계정 버튼 재렌더 뒤 포커스 유지.
        pg.focus("#b2-connected")
        pg.check("#b2-connected")
        ck("체크 후 포커스 유지", pg.evaluate("() => document.activeElement && document.activeElement.id") == "b2-connected")
        pg.check("#b2-consent")
        pg.check("#b2-subscribed")
        pg.click("#btn-next")
        pg.focus("#g-readonly")
        pg.check("#g-impl")
        ck("라디오 후 포커스 유지", pg.evaluate("() => document.activeElement && document.activeElement.id") == "g-impl")
        pg.check("#g-readonly")
        pg.click("#btn-next")
        pg.check("#r-backup")
        pg.click("#lang [data-lang='en']")
        pg.click("#lang [data-lang='ko']")
        ck("언어 전환 뒤 백업 체크 유지", pg.is_checked("#r-backup"))
        pg.check("#r-only")
        pg.check("#r-auto")
        pg.click("#btn-preview")
        ck("미리보기 후 포커스 유지", pg.evaluate("() => document.activeElement && document.activeElement.id") == "btn-preview")

        # 8. details 열림 상태가 언어 전환 뒤 유지.
        pg.click(".step[data-step='3']")
        ck("3단계 라디오 유지", pg.is_checked("#g-readonly"))
        pg.click("#diff-summary")
        ck("details 열림", pg.evaluate("() => document.querySelector('details').open"))
        pg.click("#lang [data-lang='en']")
        ck("details 언어 전환 뒤 열림 유지", pg.evaluate("() => document.querySelector('details').open"))
        pg.click("#lang [data-lang='ko']")

        # 9. 모달: 오류 지움, 언어 전환, 체크와 포커스 유지.
        pg.click("#tab-account")
        pg.click("#acct-disconnect")
        pg.click("#dlg-ok")
        ck("모달 오류 표시", "확인란을 먼저" in pg.inner_text("#dlg-err"))
        ck("모달 오류 라이브 표시", pg.inner_text("#live") != "")
        # 체크하지 않은 상태에서 언어를 바꾸면 오류가 그 언어로 유지된다.
        pg.click("#dlg-lang [data-lang='en']")
        ck("모달 오류 언어 유지", "Check the box first" in pg.inner_text("#dlg-err"))
        pg.click("#dlg-lang [data-lang='ko']")
        ck("모달 오류 한국어 복귀", "확인란을 먼저" in pg.inner_text("#dlg-err"))
        # 확인란을 선택하면 그 즉시 오류와 라이브 문구가 지워진다.
        pg.check("#dlg-check")
        pg.wait_for_timeout(150)
        ck("확인 즉시 오류 지움", pg.inner_text("#dlg-err") == "")
        ck("확인 즉시 라이브 지움", pg.inner_text("#live") == "")
        # 체크 뒤 언어를 바꿔도 오류가 되살아나지 않고 체크와 포커스가 유지된다.
        pg.focus("#dlg-check")
        pg.evaluate("""() => { document.getElementById('dlg-lang').querySelector("[data-lang='en']").click(); }""")
        pg.wait_for_timeout(60)
        ck("모달 열린 채 전환", pg.evaluate("() => document.getElementById('dlg').open"))
        ck("모달 체크 유지", pg.is_checked("#dlg-check"))
        ck("모달 포커스 유지(복원)", pg.evaluate("() => document.activeElement && document.activeElement.id") == "dlg-check")
        ck("모달 오류 잔상 없음(전환 뒤)", pg.inner_text("#dlg-err") == "")
        pg.click("#dlg-lang [data-lang='ko']")
        ck("다시 한국어로 오류 없음", pg.inner_text("#dlg-err") == "")
        pg.click("#dlg-cancel")
        # 닫았다 다시 열어도 오류 잔상이 없다.
        pg.click("#acct-disconnect")
        ck("다시 열어도 오류 잔상 없음", pg.inner_text("#dlg-err") == "")
        ck("다시 열면 체크 해제", not pg.is_checked("#dlg-check"))
        pg.click("#dlg-ok")
        ck("재개방 뒤 오류 표시", "확인란을 먼저" in pg.inner_text("#dlg-err"))
        pg.click("#dlg-check")
        pg.wait_for_timeout(120)
        ck("재개방 뒤 확인 시 지움", pg.inner_text("#dlg-err") == "")
        pg.click("#dlg-cancel")

        # 9-2. 접근성 이름과 Tab 순환.
        ck("대화상자 이름 연결", pg.evaluate("() => document.getElementById('dlg').getAttribute('aria-labelledby')") == "dlg-title")
        pg.click("#acct-disconnect")
        pg.wait_for_timeout(80)
        ck("대화상자 이름 값", pg.evaluate("""() => {
            const t = document.getElementById('dlg-title').textContent;
            return t.length > 0;
        }"""))
        # Tab과 Shift+Tab이 배경 페이지 컨트롤로 나가지 않는지 실제 키 입력으로 본다.
        # 네이티브 dialog가 브라우저 UI로 포커스를 넘기는 동안 body에 머무는 것은 결함이 아니다.
        def focus_state():
            return pg.evaluate("""() => {
              const a = document.activeElement;
              const inDlg = document.getElementById('dlg').contains(a);
              const onPage = Boolean(a && (a.closest('#main') || a.closest('header') || a.closest('.panel')));
              return { inDlg: inDlg, onPage: onPage };
            }""")
        seq_ok = []
        seen_in = {"fwd": False, "back": False}
        for _ in range(10):
            pg.keyboard.press("Tab")
            st = focus_state()
            seen_in["fwd"] = seen_in["fwd"] or st["inDlg"]
            seq_ok.append(st["inDlg"] or not st["onPage"])
        for _ in range(10):
            pg.keyboard.press("Shift+Tab")
            st = focus_state()
            seen_in["back"] = seen_in["back"] or st["inDlg"]
            seq_ok.append(st["inDlg"] or not st["onPage"])
        ck("Tab 앞으로 대화상자 안 포커스 도달", seen_in["fwd"])
        ck("Shift+Tab 뒤로 대화상자 안 포커스 도달", seen_in["back"])
        ck("Tab 순환 중 배경 페이지 컨트롤 없음", all(seq_ok))
        ck("대화상자 열린 채 Tab", pg.evaluate("() => document.getElementById('dlg').open"))
        pg.keyboard.press("Escape")

        # 9-3. 오류 알림 잔상: 취소, Escape, 재렌더 뒤에 이전 오류가 다시 뜨지 않는다. 해제 확정 뒤 포커스는 BODY로 떨어지지 않는다.
        live = lambda: pg.inner_text("#live")
        active = lambda: pg.evaluate("() => document.activeElement && (document.activeElement.id || document.activeElement.tagName)")
        for how in ("cancel", "escape"):
            pg.click("#tab-account")
            pg.click("#acct-disconnect")
            pg.click("#dlg-ok")
            ck("오류 알림 표시(%s)" % how, "확인란을 먼저" in live())
            if how == "cancel":
                pg.click("#dlg-cancel")
            else:
                pg.keyboard.press("Escape")
            ck("닫은 뒤 이전 오류 알림 지움(%s)" % how, live() == "")
            pg.click("#tab-install")
            pg.click(".step[data-step='1']")
            pg.select_option("#check-case", "missing")  # 전체 재렌더
            pg.select_option("#check-case", "ok")
            ck("재렌더 뒤 이전 오류 알림 없음(%s)" % how, "확인란을 먼저" not in live() and "Check the box" not in live())
            pg.click("#tab-account")
            pg.click("#acct-disconnect")
            pg.check("#dlg-check")
            pg.wait_for_timeout(80)
            ck("체크 뒤 라이브 비어 있음(%s)" % how, live() == "")
            pg.click("#dlg-cancel")
        pg.click("#acct-disconnect")
        pg.click("#dlg-ok")
        pg.click("#dlg-check")
        pg.click("#dlg-ok")
        pg.wait_for_timeout(100)
        ck("해제 확정 뒤 포커스가 BODY가 아님", active() == "acct-disconnect")
        ck("해제 확정 뒤 대화상자 닫힘", not pg.evaluate("() => document.getElementById('dlg').open"))

        # 9-4. 계정 상태와 설치 단계가 모순되지 않는다. 재확인이 동의나 권한을 켜지 않는다.
        def rows():
            return pg.evaluate("() => [...document.querySelectorAll('#acct-list li')].map((li) => li.querySelector('.chip').className.replace('chip ', ''))")
        ck("해제 직후 연결 bad, 나머지 unknown", rows() == ["bad", "unknown", "unknown", "unknown"])
        pg.click("#btn-refresh")
        ck("재확인이 아무것도 확인됨으로 바꾸지 않음", rows() == ["bad", "unknown", "unknown", "unknown"])
        for key in ("subscription", "permission", "response"):
            pg.click("#acct-" + key)
        ck("개별 재확인도 설치에 없는 값은 미확인", rows() == ["bad", "unknown", "unknown", "unknown"])
        pg.click("#tab-install")
        pg.click(".step[data-step='1']")
        pg.click("#btn-check")
        pg.click("#btn-next")
        ck("해제 뒤 설치 연결 미체크", not pg.is_checked("#b2-connected"))
        ck("해제 뒤 설치 동의 미체크", not pg.is_checked("#b2-consent"))
        pg.click("#tab-account")
        pg.click("#acct-connection")
        ck("다시 연결은 연결만 표시", rows() == ["example", "unknown", "unknown", "unknown"])
        pg.click("#tab-install")
        pg.click(".step[data-step='2']")
        ck("다시 연결이 설치 연결과 일치", pg.is_checked("#b2-connected"))
        ck("다시 연결이 동의를 켜지 않음", not pg.is_checked("#b2-consent"))
        ck("다시 연결이 구독을 켜지 않음", not pg.is_checked("#b2-subscribed"))
        pg.check("#b2-consent")
        pg.check("#b2-subscribed")
        pg.click("#tab-account")
        ck("설치에서 표시한 동의, 구독이 계정에 반영", rows() == ["example", "example", "example", "unknown"])
        pg.click("#lang [data-lang='en']")
        ck("영어에서도 같은 상태", rows() == ["example", "example", "example", "unknown"])
        pg.click("#tab-install")
        pg.uncheck("#b2-consent")
        pg.click("#tab-account")
        ck("동의 해제가 계정에 반영", rows() == ["example", "example", "unknown", "unknown"])
        pg.click("#lang [data-lang='ko']")

        # 9-5. 변경 미리보기는 세 확인이 모두 있어야 눌린다.
        pg.click("#tab-install")
        pg.check("#b2-consent")
        pg.click("#btn-next")
        pg.click("#btn-next")
        ck("조건 전 미리보기 비활성", pg.is_disabled("#btn-preview"))
        pg.check("#r-backup")
        pg.check("#r-only")
        ck("두 개만으로 여전히 비활성", pg.is_disabled("#btn-preview"))
        pg.focus("#r-auto")
        pg.keyboard.press("Space")
        ck("키보드 체크로 활성", pg.is_enabled("#btn-preview") and pg.is_checked("#r-auto"))
        ck("체크 변경 뒤 포커스 유지", pg.evaluate("() => document.activeElement.id") == "r-auto")
        pg.keyboard.press("Space")
        ck("체크 해제하면 다시 비활성", pg.is_disabled("#btn-preview"))
        pg.keyboard.press("Space")
        pg.keyboard.press("Tab")
        ck("키보드로 미리보기 도달", pg.evaluate("() => document.activeElement.id") == "btn-preview")
        pg.keyboard.press("Enter")
        ck("키보드 Enter로 미리보기 결과", pg.inner_text("#step-body").count("예시") >= 1 and pg.evaluate("() => document.querySelector('#step-body .res') !== null"))
        pg.uncheck("#r-only")
        ck("확인 해제 시 미리보기 결과 사라짐", pg.evaluate("() => document.querySelector('#step-body .res') === null"))
        ck("확인 해제 시 다시 비활성", pg.is_disabled("#btn-preview"))
        pg.click("#lang [data-lang='en']")
        ck("영어에서도 비활성 유지", pg.is_disabled("#btn-preview"))
        pg.click("#lang [data-lang='ko']")

        # 9-1. 초기화 모달은 대기 작업 확인을 요구하지 않는다.
        pg.click("#tab-account")
        pg.click("#btn-reset")
        ck("초기화 모달 확인란 숨김", pg.evaluate("() => document.getElementById('dlg-check-wrap').hidden"))
        ck("초기화 모달 확인 없이 실행", pg.is_visible("#dlg-ok"))
        pg.click("#dlg-ok")
        ck("초기화 모달 닫힘", not pg.evaluate("() => document.getElementById('dlg').open"))
        ck("초기화 후 첫 단계", pg.inner_text("#step-title") == "파세오 점검")
        ck("배지 한국어", pg.inner_text("#badge-text") == "오프라인 미리보기: 설정 변경이나 전송 없음")
        pg.click("#lang [data-lang='en']")
        ck("배지 영어", pg.inner_text("#badge-text") == "Offline preview: no changes or messages sent")
        # 설치 탭이 보이는 상태에서 5단계까지 실제로 진행해, 사용자에게 보이는 단계 제목을 한영으로 확인한다.
        pg.click("#tab-install")
        pg.click("#btn-check")
        pg.click("#btn-next")
        for cid in ["#b2-connected", "#b2-consent", "#b2-subscribed"]:
            pg.check(cid)
        pg.click("#btn-next")
        pg.click("#btn-next")
        for cid in ["#r-backup", "#r-only", "#r-auto"]:
            pg.check(cid)
        pg.click("#btn-preview")
        pg.click("#btn-next")
        ck("설치 탭 표시(5단계 확인 시)", pg.is_visible("#step-body") and pg.is_visible("#step-title"))
        ck("5단계 영어 제목 Chat example", pg.inner_text("#step-title").strip() == "Chat example")
        pg.click("#lang [data-lang='ko']")
        ck("5단계 한국어 제목 채팅 예시", pg.is_visible("#step-title") and pg.inner_text("#step-title").strip() == "채팅 예시")
        # 10. 계정 버튼 포커스 유지.
        pg.click("#tab-account")
        pg.focus("#acct-subscription")
        pg.click("#acct-subscription")
        ck("계정 버튼 포커스 유지", pg.evaluate("() => document.activeElement && document.activeElement.id") == "acct-subscription")

        ck("pageerror 없음", not errors)

        # 11. 모바일: 복사 버튼 터치 높이, 넘침(두 언어, 다크).
        shots = result["shots"]
        for width in (360, 375, 850, 1440):
            for lang in ("ko", "en"):
                for scheme in ("light", "dark"):
                    c2 = browser.new_context(viewport={"width": width, "height": 760}, color_scheme=scheme,
                                              locale="ko-KR" if lang == "ko" else "en-US")
                    page = c2.new_page()
                    page.goto(FILE)
                    page.wait_for_timeout(80)
                    over = page.evaluate("""() => {
                      const d = document.documentElement;
                      const bad = [];
                      document.querySelectorAll('body *').forEach((n) => {
                        const r = n.getBoundingClientRect();
                        if (r.width && r.right > d.clientWidth + 1) bad.push(n.tagName);
                      });
                      return { sw: d.scrollWidth, cw: d.clientWidth, bad: bad.slice(0, 3) };
                    }""")
                    ck(f"넘침 없음 {width}-{lang}-{scheme}", over["sw"] <= over["cw"] + 1 and not over["bad"])
                    if width == 360:
                        page.click("#btn-check")
                        page.click("#btn-next")
                        for cid in ["#b2-connected", "#b2-consent", "#b2-subscribed"]:
                            page.check(cid)
                        page.click("#btn-next")
                        page.click("#btn-next")
                        for cid in ["#r-backup", "#r-only", "#r-auto"]:
                            page.check(cid)
                        page.click("#btn-preview")
                        page.click("#btn-next")
                        h = page.evaluate("() => document.getElementById('btn-copy').getBoundingClientRect().height")
                        ck("복사 버튼 터치 44px", h >= 44)
                        # 작은 버튼은 위아래 44px 안 어디를 눌러도 그 버튼이 받는지 실제 히트 테스트로 본다.
                        touch = page.evaluate("""() => {
                          const bad = [];
                          document.querySelectorAll('#btn-copy, .seg2 button, .btn.small').forEach((b) => {
                            const r = b.getBoundingClientRect();
                            if (!r.width) return;
                            const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                            for (const dy of [-21, 21]) {
                              const t = document.elementFromPoint(cx, cy + dy);
                              if (!t || !(t === b || b.contains(t))) { bad.push(b.id || b.textContent.trim()); break; }
                            }
                          });
                          return bad;
                        }""")
                        ck("작은 버튼 터치 44px 판정 %s-%s" % (lang, scheme), not touch)
                        name = "mobile-%s-%s.png" % (lang, scheme)
                        os.makedirs(SHOTS, exist_ok=True)
                        page.screenshot(path=os.path.join(SHOTS, name))
                        shots.append(name)
                    c2.close()

        # 12. PC 한국어/영어 첫 화면 캡처
        for lang in ("ko", "en"):
            c3 = browser.new_context(viewport={"width": 1440, "height": 900},
                                      locale="ko-KR" if lang == "ko" else "en-US")
            p3 = c3.new_page()
            p3.goto(FILE)
            p3.wait_for_timeout(100)
            os.makedirs(SHOTS, exist_ok=True)
            p3.screenshot(path=os.path.join(SHOTS, "pc-%s.png" % lang))
            shots.append("pc-%s.png" % lang)
            c3.close()

        browser.close()

    result["fails"] = fails
    result["complete"] = True
    result["shots_dir"] = SHOTS
    print(json.dumps(result, ensure_ascii=False))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
