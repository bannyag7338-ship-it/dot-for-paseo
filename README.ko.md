# Dot for Paseo

[English](README.md) | [계정 연결](docs/CONNECT.ko.md) | [코딩 맡기기](docs/CODING.ko.md)

파세오에서 내 ChatGPT 닷을 에이전트로 선택해 질문하고, 코드를 검토하거나 수정을 맡깁니다. OpenAI나 파세오의 공식 제품이 아닌 개인 프로젝트입니다.

| 하고 싶은 일 | 방법 |
| --- | --- |
| 질문, 공개 웹 조사, 붙여 넣은 코드 검토 | **Dot for Paseo**로 새 채팅을 열고 질문하세요. |
| 코드 수정과 시험 | [코딩을 승인하고 폴더를 지정](docs/CODING.ko.md)한 뒤 바꿀 내용을 한 문장으로만 말하세요(파일은 닷이 찾습니다). 파일을 직접 적는 예전 `/code app:src/first.py -- 빈 입력 오류를 고치고 시험해 줘`는 다른 설정이 필요하고 같은 브릿지에서 함께 쓸 수 없습니다. 변경 내용과 시험 보고를 받습니다. |
| 다른 AI에서 닷에게 일 맡기기 | [MCP 연결](#다른-ai에서-닷-쓰기)로 작업을 보내고 결과를 받으세요. |

## 준비물

- Python 3.11 이상, Git, 파세오 0.21.5 이상이 설치된 Windows PC. 일반 PowerShell에서 `paseo.cmd plugin ls`가 실행되는지 확인하세요. 파세오 **설정 → 플러그인 → Enable plugins**를 켜세요. 이 스위치는 설치된 모든 플러그인에 적용됩니다.
- 닷과 커스텀 MCP 서버를 쓸 수 있는 ChatGPT 계정. 한 계정에는 브릿지 하나만 연결하세요. 이미 연결했다면 [기존 연결 안내](docs/CONNECT.ko.md#기존에-닷을-쓰던-경우)를 먼저 보세요.
- 내 PC의 브릿지에 연결할 **고정 공개 HTTPS 주소**. 터널은 직접 준비하세요. 주소가 바뀌면 연결이 끊깁니다. 설치기가 알려 주는 공개 포트만 연결하세요. 관리자 포트는 외부에 열지 마세요.

## 설치와 연결

### 1. ChatGPT에서 콜백 주소 복사하기

커스텀 MCP 서버(커넥터) 추가 화면을 열고 `https://chatgpt.com/connector/oauth/`로 시작하는 콜백 주소를 복사하세요. 이 화면을 닫지 마세요.

### 2. 일반 PowerShell에서 설치하기

관리자 권한 없이 실행하세요.

```powershell
git clone https://github.com/bannyag7338-ship-it/dot-for-paseo.git
cd dot-for-paseo
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

1. 언어(`ko` 또는 `en`), 내 공개 HTTPS 주소, 복사한 콜백 주소를 순서대로 입력하세요. 설정 폴더를 만들려면 `y`를 입력하세요.
2. 자동 시작 질문에서 Enter를 누르면 브릿지가 지금 켜지고 로그인할 때마다 실행됩니다. `n`을 골랐다면 화면의 첫 명령을 새 창에서 실행하고 그 창을 열어 두세요. 둘째 명령은 설정을 점검합니다.
3. 플러그인이 실행 중인지 확인하세요. 실패했다면 **Enable plugins**와 `paseo.cmd plugin ls`를 확인하세요. 설치기는 플러그인이 실패해도 연결 정보를 보여 줍니다.
4. 터널을 화면에 나온 주소(예: `http://127.0.0.1:28765`)로 연결하세요. 다른 포트가 나오면 그 번호를 쓰세요. 다음 단계에서 쓸 설치기 창은 그대로 두세요.

설치기는 `%LOCALAPPDATA%\DotForPaseo`에 가상환경, 브릿지 설정과 플러그인 기본값을 만듭니다. 다시 실행하면 기존 `bridge.toml`과 `chat.toml`을 유지합니다. 플러그인을 불러올 때 쓰는 저장소 폴더도 남겨 두세요.

### 3. ChatGPT에서 커넥터 연결하기

설치기가 보여 준 표대로 1단계 화면을 채우세요. [입력값과 콜백 확인 방법](docs/CONNECT.ko.md)을 참고하세요.

로그인하면 **Connect dot-bridge** 페이지가 열립니다. 주소창이 내 HTTPS 주소인지 확인하세요. **Owner key** 입력란이 보일 때 설치기 창에서 Enter를 누르고 **그 페이지에만** 붙여 넣은 뒤 **Allow**를 누르세요. 키는 30초 뒤 클립보드에서 지워집니다. 로그인은 5분 안에 마치세요. 키를 채팅에 보내지 마세요.

### 4. ChatGPT에서 닷에게 지침 보내기

설치기 창에서 Enter를 눌러 기본 지침을 복사한 뒤 연결한 계정의 **ChatGPT 닷 채팅**에 한 번 보내세요. 파세오에 보내지 마세요. 저장과 연결에 성공했고 구독이 생겼거나 이미 있는지 확인하세요.

코딩 승인 복사는 선택입니다. 기본 지침을 먼저 붙여 넣은 뒤 선택하세요. 질문만 하려면 Enter로 건너뛰세요. 나중에도 [코딩 안내](docs/CODING.ko.md)에서 복사할 수 있습니다.

### 5. 파세오에서 첫 질문 보내기

**Dot for Paseo**로 새 채팅을 열고 `17+25는? 숫자만 답해.`를 보내세요. `bat_`로 시작하는 접수 번호에 이어 `42`가 오면 연결됐습니다. [플러그인 설정](paseo-plugin/README.ko.md)의 경로 칸은 비워 두세요. 설치기가 만든 `paseo.json`에서 읽습니다.

## 채팅과 코딩

일반 질문은 검사 후 바로 보냅니다. 매번 확인하려면 플러그인 설정에서 `confirm`을 켜고 **Save**를 누른 뒤 새 채팅을 여세요. **이번만 닷에 전송**을 고를 때만 보냅니다. **로컬 확인만**과 **거절**은 보내지 않습니다. 여러 줄은 첫 줄 `[닷]`, 마지막 줄 `[/닷]`으로 감싸세요. 같은 채팅에서 `재조회 bat_...`로 진행 상황과 결과를 봅니다.

일반 채팅은 열린 폴더를 읽지 않습니다. 질문, 기본 지침, 길이가 맞으면 마지막으로 성공한 문답 한 쌍을 보냅니다. 요청할 때만 공개 웹을 검색하고 붙여 넣은 코드는 실행 없이 검토합니다. 전송 내용은 브릿지의 작업 기록에 남습니다. 경로나 비밀값 검사가 모든 내용을 걸러내지는 않습니다. 공유할 수 있는 글만 보내세요.

[코딩 요청](docs/CODING.ko.md)은 따로 확인합니다. 지정한 커밋의 파일만 보내고 닷이 자기 임시 환경에서 수정하고 시험합니다. 결과를 검증한 뒤 직접 검토하고 적용하세요. 내 PC에 자동으로 쓰지 않습니다.

## 다른 AI에서 닷 쓰기

브릿지를 켜고 신뢰하는 로컬 AI에만 연결하세요. 이 MCP 서버는 관리자 키가 든 `bridge.toml`을 읽습니다. **전송 확인 창이 없습니다.** Claude Code에 등록하려면 PowerShell에서 다음 명령을 실행하세요.

```powershell
claude mcp add dot-bridge -- "$env:LOCALAPPDATA\DotForPaseo\venv\Scripts\dot-bridge.exe" mcp-stdio --config "$env:LOCALAPPDATA\DotForPaseo\config\bridge.toml"
```

다른 도구에는 아래 실행 파일과 인자를 stdio 서버로 등록하세요. 직접 실행하면 입력을 기다립니다.

```powershell
& "$env:LOCALAPPDATA\DotForPaseo\venv\Scripts\dot-bridge.exe" mcp-stdio --config "$env:LOCALAPPDATA\DotForPaseo\config\bridge.toml"
```

`dispatcher_enqueue_batch`로 맡기고 `dispatcher_get_batch`로 결과를 받습니다. `dispatcher_list_batches`는 목록, `dispatcher_cancel_batch`는 취소, `dispatcher_list_subscriptions`는 구독 확인용입니다. 코딩은 [승인 후 파일 묶기와 MCP 인자](docs/CODING.ko.md#다른-ai에서-닷-쓰기)를 따르세요.

## 직접 설치와 문제 해결

설치기를 쓰지 않으려면 [설정 준비](docs/PASEO_SETUP.md), [플러그인 설치](paseo-plugin/README.ko.md), [계정 연결](docs/CONNECT.ko.md) 순서로 진행하세요. 주소 오류, 여러 계정, 답이 오지 않을 때의 조치도 계정 연결 안내에 있습니다.

## 제거

먼저 진행 중인 작업을 확인하세요. 취소할 때는 `bat_...`를 실제 접수 번호로 바꾸세요. ChatGPT에서 이미 시작한 작업은 그 대화에서도 멈추세요.

```powershell
$dot = "$env:LOCALAPPDATA\DotForPaseo\venv\Scripts\dot-bridge.exe"
$cfg = "$env:LOCALAPPDATA\DotForPaseo\config\bridge.toml"
& $dot status --config $cfg
& $dot cancel bat_... --config $cfg
```

저장소에서 `powershell -ExecutionPolicy Bypass -File .\uninstall.ps1`을 실행하세요. 예약 작업과 플러그인을 제거합니다. 설치 폴더는 기본으로 남깁니다. `y`를 고르면 키와 작업 기록까지 지웁니다. [터널과 ChatGPT 연결도 해제](docs/CONNECT.ko.md#연결-해제)하세요.

## 계정 없이 둘러보기

내 PC에서 [오프라인 미리보기](onboarding/index.html)를 브라우저로 여세요. 설정을 바꾸거나 질문을 보내지 않습니다. `42`는 예시입니다.
