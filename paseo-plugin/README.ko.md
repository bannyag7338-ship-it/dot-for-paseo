# 닷 파세오 플러그인 (Dot for Paseo)

[English](README.md) | [개요](../README.ko.md)

이 플러그인은 파세오에 `dot-for-paseo`라는 채팅 제공자를 더합니다. 내 파이썬 환경에 있는 닷 ACP 어댑터를 실행합니다.

설치기를 썼다면 바로 **Dot for Paseo**로 새 채팅을 여세요. 코드 수정과 시험은 변경하고 싶은 내용을 평범한 한 문장으로 보내면 됩니다(직접 업무 모드, [코딩 안내](../docs/CODING.ko.md)). 파일을 직접 적는 예전 `/code`는 다른 브릿지 설정이 필요한 대안입니다. 어느 쪽이든 전송 전에 항상 확인하고, `confirm`을 꺼도 항상 전송 전에 확인합니다.

## 준비물

- 닷 가상환경(Python 3.11 이상)과 `init`이 만든 `chat.toml` (가상환경의 `python.exe`와 `chat.toml`의 전체 경로가 필요합니다)
- 파세오 0.21.5 이상

## 설치와 설정

파세오 플러그인은 샌드박스 없이 실행됩니다. 플러그인 코드는 파세오를 돌리는 사용자 권한으로 그대로 돕니다. 믿을 수 있는 코드만 설치하세요.

### 1. [파세오] 플러그인 기능 켜기

파세오 **설정**에서 **플러그인** 화면을 열고 **Enable plugins**를 켭니다. 이 스위치(`pluginsEnabled`)는 이 플러그인만이 아니라 그 데몬의 모든 플러그인을 켭니다.

### 2. [PowerShell] 플러그인 설치하기

저장소 폴더에서 아래 명령을 실행하세요. 별도 빌드는 필요 없습니다.

```
paseo.cmd plugin install (Resolve-Path .\paseo-plugin).Path
paseo.cmd plugin ls
```

목록에서 `dot-for-paseo`를 찾으세요. 다음 단계에서 설정을 저장한 뒤 `running`인지 확인하세요.

### 3. [파세오] 설정 세 칸 채우기

설치기를 썼다면 `python`과 `config`를 모두 비워 두세요. 그러면 `python`, `config`, `lang`은 `%LOCALAPPDATA%\DotForPaseo\paseo.json`에서 읽습니다. 이때 `confirm`은 화면이나 파일에서 하나라도 켜면 켜집니다. 경로를 하나라도 입력하면 파일 대신 화면의 네 값만 씁니다.

파세오 **설정, 플러그인**에서 **Dot for Paseo**를 찾아 설정을 열고 아래 세 칸을 채웁니다. 네 번째 `confirm`은 선택입니다.

| 칸       | 값                                              |
| -------- | ----------------------------------------------- |
| `python` | 닷 가상환경 안 `python.exe`의 전체 경로         |
| `config` | `init`이 만든 `chat.toml`의 전체 경로           |
| `lang`   | `ko` 또는 `en` (기본값은 `en`)                  |
| `confirm` | 끔(기본값) 또는 켬. 끄면 검사를 통과한 질문이 바로 닷에 갑니다. 켜면 보내기 전에 매번 확인 창이 뜹니다. |

경로는 따옴표 없이 적고 **Save**를 누르세요.

직접 설치할 때 경로가 틀리면 오류에 잘못된 칸 이름만 나옵니다. 두 경로를 확인하세요.

### 4. [파세오] 새 채팅 열기

파세오에서 새 채팅을 열고 제공자에서 **Dot for Paseo**(`dot-for-paseo`)를 고르세요. 제공자 이름은 영어(`Dot for Paseo`)로 표시됩니다. 저장한 설정은 다음 새 세션부터 적용됩니다.

첫 질문과 전송 확인 방법은 [계정 연결 안내](../docs/CONNECT.ko.md)를 보세요.

## 제거

PowerShell에서 아래 명령을 실행하세요.

```
paseo.cmd plugin remove dot-for-paseo
```

플러그인과 화면에 저장한 설정을 제거합니다. 원본 폴더, 가상환경, 브릿지 설정과 계정 연결은 남습니다.

## 실행하는 명령

플러그인은 셸 없이 다음 명령을 실행합니다. `confirm`을 켜면 끝에 `--confirm`을 붙입니다.

```
<python> -I -m dot_bridge.paseo_acp --config <config> --lang <lang> --chat-only
```

- 파세오가 주는 기본 환경에서 `PYTHONPATH`, `PYTHONHOME`, `PYTHONSTARTUP`, `PYTHONUSERBASE`를 지웁니다. 채팅을 열 때 파세오가 더하는 세션 환경에서도 한 번 더 지웁니다. 실제 방어선은 `python -I`입니다. 이 옵션이 있으면 파이썬이 이 변수들을 무시합니다.
- 플러그인은 `chat.toml`을 읽지 않습니다.
- 새 채팅 세션을 열 때마다 설정을 다시 읽습니다.
- 닷이 시작되지 않으면 정해진 안내 문구 하나만 보입니다. 내 경로는 나오지 않습니다.

## 파세오 도구는 닷에 넘기지 않습니다

파세오 플러그인 API에는 MCP 도구를 제공자에게 넘기지 않는 스위치가 없습니다. 그래서 플러그인이 두 가지로 막습니다. 채팅을 열 때 빈 `mcpServers` 목록을 보내고, 닷 ACP 어댑터는 `session/new`의 `mcpServers` 목록을 아예 읽지 않습니다.

## 개발자용

Node.js 22.6 이상과 npm은 여기서만 필요합니다. 파세오가 TypeScript 파일을 직접 묶습니다. `node_modules`는 타입 검사와 시험에만 씁니다.

```
cd paseo-plugin
npm ci
npm run typecheck
npm test
```
