# 설정 폴더 준비 (Windows, 사용자 한 명)

이 명령은 새 설정 폴더와 키 파일만 만듭니다. 브릿지 실행, 파세오 설정 변경, 외부 통신, 자동 시작은 하지 않습니다. 성공하면 설정 파일이 준비된 것입니다. 연결과 답변은 이후 단계에서 확인합니다.

## 수동 설치

일반 PowerShell에서 내려받은 저장소 폴더를 열고 실행하세요. 예시 주소와 콜백은 본인 값으로 바꾸세요. 상위 폴더와 가상환경은 새로 만들고 설정 폴더는 아직 만들지 않습니다.

```powershell
$homeDir = "$env:LOCALAPPDATA\DotManual"
New-Item -ItemType Directory -Path $homeDir | Out-Null
python -m venv "$homeDir\venv"
& "$homeDir\venv\Scripts\python.exe" -m pip install .
$dot = "$homeDir\venv\Scripts\dot-bridge.exe"
$plan = @('paseo','init','--dir',"$homeDir\config",'--origin','https://dot.example.com','--callback','https://chatgpt.com/connector/oauth/example','--public-port','28765','--admin-port','28766','--lang','ko')
& $dot @plan
& $dot @plan --approve (Read-Host 'approve 뒤의 16자리 코드')
& $dot serve --config "$homeDir\config\bridge.toml"
```

`code=ready`가 나온 뒤에만 마지막 줄을 실행하세요. 그 창은 열어 두고 다음 단계는 다른 창에서 하세요.

## 명령

닷 가상환경의 Python으로 실행합니다. 승인 코드가 없으면 미리보기만 하고 아무것도 바꾸지 않습니다.

```text
python -I -m dot_bridge.paseo_setup init --dir <새 폴더> --origin <내 공개 https 주소>
  --callback <ChatGPT 콜백 https 주소> --public-port <번호> --admin-port <번호>
  [--lang ko|en] [--approve <코드>]
```

1. `--approve` 없이 실행합니다. 점검만 하고 `code=preview approve=<16자리>`와 안내 한 줄을 출력합니다.
2. 출력을 확인한 뒤 **같은 인자에** `--approve <코드>`를 붙여 다시 실행합니다. 코드는 대상 경로, 상위 폴더의 파일 ID, 주소, 포트, 언어를 묶은 값입니다. 하나라도 바뀌면 거절됩니다(`approval-mismatch`).
3. 옵션 이름은 정확히 씁니다. 줄임말은 받지 않고, 같은 옵션을 두 번 쓰면 거절합니다.

종료 코드는 `0` 성공(미리보기 포함), `1` 아무것도 바꾸지 않고 거절, `3` 새 폴더가 불완전하게 남음입니다.

## 입력 조건

- `--dir`: **없는** 새 폴더이고, Windows 로컬 고정 드라이브의 절대 경로여야 합니다. UNC, 장치 경로, ADS, 상대 경로, `..`, 예약 이름, 끝의 점이나 공백은 거절합니다. 기존 폴더, 파일, 링크는 비어 있어도 쓰지 않습니다(`exists`).
- 상위 폴더: 드라이브 루트부터 상위 경로 전체가 실제 폴더여야 합니다. 링크나 정션이 하나라도 있으면 거절합니다. 로컬 NTFS와 현재 사용자 소유는 바로 위 폴더만 확인합니다.
- `--origin`: 내 공개 HTTPS 주소(`https://이름.도메인[:포트]`). 경로, 쿼리, 사용자 정보, IP 주소, `localhost`, `.local` 같은 내부용 이름은 거절합니다.
- `--callback`: ChatGPT 콜백 주소 하나. 호스트는 `chatgpt.com` 또는 `chat.openai.com`이고 경로가 있어야 합니다. 쿼리, 조각, 와일드카드는 쓰지 않습니다. 여러 개는 받지 않습니다.
- `--public-port`, `--admin-port`: 서로 다른 1024 이상의 포트이고, 지금 이 PC의 루프백에서 비어 있어야 합니다. `6767`, `8765`, `8766`, `18765`, `18766`은 거절합니다. 포트는 실행하는 순간에만 확인합니다. 그 뒤에 다른 프로그램이 같은 포트를 쓰면 충돌하니 브릿지를 켜기 전에 다시 확인하세요.

## 만들어지는 폴더

```text
<새 폴더>\
  bridge.toml    서버용. 새로 만든 키 4개와 설정 전체
  chat.toml      ACP 채팅용. host, admin_port, chat_key 세 키만
  data\          빈 폴더 (DB는 서버가 처음 실행할 때 만듭니다)
  skills\        빈 폴더
```

- 폴더와 하위 폴더, 파일은 만들어지는 순간부터 소유자가 현재 사용자이고, 현재 사용자와 SYSTEM만 전체 권한을 갖습니다. 나중에 권한을 고치지 않고, 이미 있는 파일에는 쓰지 않습니다.
- `bridge.toml`에는 `public_base_url`(내 주소), `redirect_uri`(콜백 하나), 서로 다른 새 키 4개(`owner_key`, `api_key`, `storage_key`, `chat_key`), `host="127.0.0.1"`, 두 포트, `db_path="data/bridge.sqlite3"`, `skills_dir="skills"`가 들어갑니다. SMTP, notify, 읽기 전용 루트, 추적 안 된 루트, 상태 스냅샷은 꺼져 있거나 비어 있습니다. `features.persistent_mode`는 켜져 있습니다.
- `chat.toml`의 `chat_key`는 `bridge.toml`의 것과 같습니다. 관리자 키는 들어 있지 않습니다.
- 항목마다 만든 직후 다시 열어 소유자, 보호된 권한, 링크 수, 최종 경로, 내용을 확인합니다. 마지막에는 두 파일을 다시 읽어 계획과 맞는지 대조합니다.
- 폴더를 만든 직후 `INCOMPLETE.txt`를 먼저 만들고, 모든 검증이 끝난 뒤 마지막에 지웁니다. 중간에 실패하면 이 파일이 남고 종료 코드 `3`과 출력의 `incomplete=1`로 알려 줍니다. 자동으로 지우지 않습니다. 내용을 확인하고 폴더를 직접 지운 뒤 새 폴더로 다시 하세요. `INCOMPLETE.txt`가 있거나 `bridge.toml`, `chat.toml`, `data`, `skills` 중 하나라도 없는 폴더는 쓰지 마세요.

## 성공한 뒤

성공하면 이렇게 출력합니다. 경로, 키, 주소는 출력하지 않습니다.

```text
code=ready public_port=<번호> admin_port=<번호> files=bridge.toml,chat.toml
```

1. 브릿지를 `<새 폴더>\bridge.toml`로 따로 시작합니다. 이 명령은 브릿지를 시작하지 않습니다.
2. 파세오 플러그인을 설치하고 설정 세 칸을 채웁니다. `python`에는 닷 가상환경의 `python.exe`, `config`에는 `<새 폴더>\chat.toml`, `lang`에는 `ko` 또는 `en`을 적습니다. [플러그인 안내](../paseo-plugin/README.ko.md)를 보세요.

## `--chat-only`

플러그인은 `python -I -m dot_bridge.paseo_acp --config <절대 경로> --chat-only`로 채팅 어댑터를 실행합니다. 이 옵션은 설정 파일이 정확히 `host`, `admin_port`, `chat_key` 세 키일 때만 시작합니다. 파일이 없거나 읽을 수 없거나, 세 키가 아니거나(관리자 키가 섞인 전체 설정 포함), 값이 틀리면 고정 문구를 내고 시작하지 않습니다. 전체 설정이나 관리자 키로 대신 돌아가지 않습니다. 줄임말은 `--ch` 이상만 받습니다. `--c`는 `--config`입니다.

## 주의

- 폴더 권한은 다른 Windows 사용자와 그룹만 막습니다. 같은 사용자로 도는 프로그램, 악성코드, 브라우저 확장 도우미, 같은 사용자 세션의 에이전트는 키를 읽습니다. 관리자 권한 사용자도 소유권을 가져와 읽습니다. 설정 폴더는 백업이나 클라우드 동기화 폴더 밖에 두세요. 안에 두면 키가 복사됩니다.
- 설정 폴더는 저장소 밖에 만드세요. 저장소 안에 두면 키 파일이 git에 올라갈 위험이 있습니다.
- 설정하는 동안 상위 폴더를 건드리지 마세요. 폴더 생성 직전이나 직후에 상위 폴더가 바뀌면 파일 ID와 최종 경로 대조에서 걸려 폴더가 불완전으로 표시됩니다.
- 호스트 이름이나 터널을 이미 다른 서비스가 쓰는지는 점검하지 않습니다. 직접 확인하세요.
- 수동 설정 명령에는 키 교체와 되돌리기 기능이 없습니다. 지워도 ChatGPT에 이미 승인한 연결과 대기 중인 작업은 그대로 남습니다.
- 콜백 주소는 `chatgpt.com`과 `chat.openai.com`만 받습니다.
