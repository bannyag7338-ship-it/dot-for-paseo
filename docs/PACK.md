# `pack`과 `verify`: 구현과 시험 맡길 자료 묶기, 결과 검증

처음이라면 [코딩 맡기기](CODING.ko.md)부터 보세요. 아래는 명령줄 참고 자료입니다. `pack`은 입력을 고정하고 `verify`는 결과를 대조합니다. 둘 다 로컬에서만 실행합니다. 파일을 보내거나 결과를 적용하지 않습니다.

## pack

```
dot-bridge pack --config bridge.toml --base <전체 40hex 커밋> \
  --modify my-app:src/a.py [--modify ...] [--readonly my-app:src/b.py ...] \
  --instructions-file instr.txt [--acceptance-file acc.txt] --out <새 폴더> [--title "..."]
```

- 입력은 설정의 `[readonly_roots]` 별칭과 상대 경로(`별칭:경로`)입니다. 같은 git 저장소의 여러 별칭을 함께 쓸 수 있고, 최종 키는 저장소 기준 상대 경로입니다.
- 현재 읽기 정책(`_checked_file`)을 통과하는 **현재 추적 파일**만 받습니다. 추적하지 않는 허용 루트(`review` 등)는 제외합니다.
- 내용은 `--base` 커밋의 git blob 원본 바이트입니다(`ls-tree -z` 모드 100644와 100755만). 링크, 서브모듈, 필터나 LFS, NUL, UTF-8이 아닌 파일은 거부합니다. 민감정보 마스킹 때문에 내용이 달라지는 파일(JSON 포함)과 로컬 절대 경로가 있는 파일도 거부합니다.
- 경로는 `/`만 쓰고 NFC여야 합니다. 대소문자나 빈칸 충돌, 중복, 제어 문자, `..`는 거부합니다.
- 출력 폴더는 **새 폴더**이고, 승인 루트, 저장소, 링크를 거치는 경로 밖이어야 합니다. `manifest.json`(경로, 바이트, SHA-256, 역할, `pack_id`)과 `batch.json`(`dot-bridge enqueue`와 호환)을 만듭니다.
- 본문은 prompt 마지막 줄의 JSON 문자열 맵(`PACK_FILES_JSON=`)으로 넣어 LF, CRLF, BOM, 끝 개행을 그대로 보존합니다. 쓰기 전에 파싱 왕복을 검사합니다.
- 한도는 prompt 32,000자, instructions 16,000자, HTTP 512 KiB, 수정 대상 반환 JSON 384 KiB입니다. 넘으면 참조, 분할, 정규화 없이 거부합니다. 원본을 그대로 넣는 방식만 지원합니다.
- `pack_id`는 기준 SHA, 파일(경로, 역할, 바이트, 해시), 지시와 합격 조건 해시를 묶은 해시입니다. 작업 제목, `request_id`, 멱등 키 안내에 씁니다.
- `--notify-paseo-agent-id <ID>`(선택)는 완료 알림 대상으로 `batch.json`에 들어갑니다. 첫 글자는 영문자나 숫자이고 전체는 `[A-Za-z0-9._-]` 1자에서 128자입니다. 설치기 기본값은 알림 끔입니다. 알림을 따로 설정하지 않았다면 생략하세요. 빈 값이나 공백만 주면 거부합니다.
- **`batch.json`을 직접 열어 확인한 뒤** `dot-bridge enqueue --file <out>/batch.json --no-sync --persistent`로 등록하세요.

### 재시도와 `request_id`

`batch.json`의 기본 `request_id`는 `pack_id`입니다.

- 응답을 받지 못해 다시 등록할 때는 **처음 쓴 `batch.json`과 같은 요청 키**로 등록하세요. 처음에 `--request-id`를 지정했다면 그 값을 그대로 쓰세요.
- 기준 SHA, 파일 경로, 역할, 내용, 지시나 합격 조건이 바뀌면 `pack`을 다시 실행하세요. 새 `pack_id`가 생깁니다.
- **제목이나 알림 대상만** 바꾸면 `pack_id`는 그대로인데 요청 본문이 달라집니다. 이미 등록한 키로 `enqueue`하면 `409 request_id_conflict`가 납니다. 중복 등록을 막으려고 키를 자동으로 바꾸지 않습니다. 다른 제목이나 알림 대상으로 **별도 작업을 새로 등록할 때만** `enqueue --request-id <새 키>`를 지정하세요. 이미 등록한 작업의 제목이나 알림 대상은 바뀌지 않습니다.

## verify

```
dot-bridge collect <batch_id> --out collect.json
dot-bridge verify --config bridge.toml --manifest <out>/manifest.json --collect collect.json --task-id <task_id>
```

- manifest 구조와 `pack_id`를 다시 계산하고, 기준 커밋의 git 원본과 다시 대조합니다. 지정한 작업이 하나뿐이고 `completed`이며 제목이 일치하는지도 확인합니다.
- `result`는 정확히 `pack_id`, `base_sha`, `input_hashes`, `files`, `sha256`을 가집니다. `test_sources`, `tests`, `mode`, `notes`는 선택입니다. 중복 키, 잘못된 타입, 크기 초과, NaN은 거부합니다.
- `files`에는 수정을 허용한 경로 전부의 **전문 문자열**만 넣습니다. 패치, 발췌, 추가 경로는 거부합니다. `sha256`은 수정한 산출물을 다시 계산해 일치해야 하고, readonly 파일은 원본과 일치해야 합니다. 시험 소스는 `test_sources`로만 받습니다.
- `test_sources`는 ASCII 소문자 `tests/`로 시작하는 새 파일만 허용합니다. 기존 디렉터리에 파일을 추가할 수 있습니다. 기준 커밋의 파일, 링크, 서브모듈이나 다른 결과 파일과 경로가 같거나 서로 부모와 자식이면 거부합니다(NFC 정규화와 대소문자 접기 적용). 참고용이고 자동으로 적용하지 않습니다.
- 경로, `mode`, `task_id`의 제어 문자, C1 문자, bidi 문자는 거부합니다. 오류와 diff 출력은 터미널에서 안전하게 보이도록 이스케이프합니다. 결과 본문의 로컬 절대 경로는 입력과 같이 거부합니다.
- 결과나 시험 소스에 비밀이 있으면 내용을 출력하지 않고 거부합니다. 통과하면 기준 blob과 비교한 diff를 출력합니다. 제어 문자는 안전하게 표시하고 끝 개행 변경도 포함합니다.
- 보고된 해시와 시험 결과는 실행을 증명하지 않습니다. 통과한 뒤에는 격리된 작업 공간에서 직접 재현하고, 따로 검토하세요.

## 제한

- 원본을 그대로 넣는 방식이라 한 작업의 파일 합계가 prompt 한도에 들어가야 합니다. 큰 파일은 거부합니다.
- 필터와 LFS 속성은 현재 작업 트리의 속성으로 검사합니다. 로컬 절대 경로 검사는 어림 규칙이라 놓치는 경우가 있으니 `batch.json`을 직접 읽어 확인하세요.
- 작업 폴더의 줄바꿈이 git 원본과 달라도 항상 git blob 기준입니다.
