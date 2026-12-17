"""Short fixed messages for the public setup command (Korean and English).

No catalogue uses a middle dot. Messages never contain paths, keys, argument
values or system error text; the only variable parts are the approval code and
port numbers filled in by the caller.
"""

KO = "ko"
EN = "en"
LANGS = (KO, EN)

TEXT = {
    KO: {
        "preview": "미리보기입니다. 바뀐 것은 없습니다. 승인하려면 같은 인자에 --approve {code} 를 붙여 다시 실행하세요.",
        "ready": "설정 파일이 준비됐습니다. 다음: 브릿지를 실행하고 계정을 연결하세요.",
        "incomplete": "새 폴더가 불완전합니다. 쓰지 말고 내용을 확인한 뒤 지우고, 새 폴더로 다시 하세요.",
        "unchanged": "아무것도 바꾸지 않았습니다.",
        "help": (
            "사용법: python -I -m dot_bridge.paseo_setup init --dir <새 폴더> --origin <https 주소>"
            " --callback <https 콜백> --public-port <번호> --admin-port <번호> [--lang ko|en]"
            " [--approve <코드>]\n"
            "승인 코드 없이는 미리보기만 합니다. 기존 폴더와 설정은 쓰지 않습니다."
        ),
        "errors": {
            "args-invalid": "인자가 올바르지 않습니다.",
            "windows-only": "Windows에서만 씁니다.",
            "path-invalid": "폴더 경로가 올바르지 않습니다.",
            "drive-unsupported": "로컬 고정 드라이브만 씁니다.",
            "parent-invalid": "상위 폴더가 없거나 링크라서 쓰지 않습니다.",
            "parent-owner": "상위 폴더가 현재 사용자 소유가 아닙니다.",
            "fs-not-ntfs": "로컬 NTFS만 씁니다.",
            "exists": "대상이 이미 있습니다. 기존 폴더는 쓰지 않습니다.",
            "origin-invalid": "공개 https 주소가 올바르지 않습니다.",
            "callback-invalid": "ChatGPT 콜백 주소가 올바르지 않습니다.",
            "port-invalid": "포트가 올바르지 않거나 서로 같습니다.",
            "port-busy": "포트가 이미 쓰이고 있습니다.",
            "approval-mismatch": "승인 코드가 계획과 다릅니다. 미리보기부터 다시 하세요.",
            "acl-unexpected": "권한 확인이 맞지 않습니다.",
            "acl-read-failed": "권한을 읽지 못했습니다.",
            "acl-build-failed": "권한을 만들지 못했습니다.",
            "create-failed": "만들지 못했습니다.",
            "create-mismatch": "만든 결과가 계획과 다릅니다.",
            "write-failed": "쓰지 못했습니다.",
            "write-mismatch": "쓴 내용이 맞지 않습니다.",
            "verify-failed": "설정 대조에 실패했습니다.",
            "open-failed": "열지 못했습니다.",
            "info-failed": "정보를 읽지 못했습니다.",
            "read-failed": "읽지 못했습니다.",
            "remove-failed": "표시 파일을 지우지 못했습니다.",
            "internal-error": "예상 밖 오류입니다.",
        },
    },
    EN: {
        "preview": "Preview only. Nothing was changed. To approve, add --approve {code} to the same arguments.",
        "ready": "Setup files are ready. Next: start the bridge and connect your account.",
        "incomplete": "The new folder is incomplete. Do not use it. Check it, delete it by hand, then start again with a new folder.",
        "unchanged": "Nothing was changed.",
        "help": (
            "Usage: python -I -m dot_bridge.paseo_setup init --dir <new folder> --origin <https address>"
            " --callback <https callback> --public-port <number> --admin-port <number> [--lang ko|en]"
            " [--approve <code>]\n"
            "Without an approval code this only previews. Existing folders and settings are never used."
        ),
        "errors": {
            "args-invalid": "The arguments are not valid.",
            "windows-only": "Windows only.",
            "path-invalid": "The folder path is not valid.",
            "drive-unsupported": "Only local fixed drives are used.",
            "parent-invalid": "The parent folder is missing or a link, so it is not used.",
            "parent-owner": "The parent folder is not owned by the current user.",
            "fs-not-ntfs": "Local NTFS only.",
            "exists": "The target already exists. Existing folders are never used.",
            "origin-invalid": "The public https address is not valid.",
            "callback-invalid": "The ChatGPT callback address is not valid.",
            "port-invalid": "A port is not valid or both are the same.",
            "port-busy": "A port is already in use.",
            "approval-mismatch": "The approval code does not match the plan. Preview again.",
            "acl-unexpected": "The permission check did not match.",
            "acl-read-failed": "Could not read permissions.",
            "acl-build-failed": "Could not build permissions.",
            "create-failed": "Could not create it.",
            "create-mismatch": "The result differs from the plan.",
            "write-failed": "Could not write.",
            "write-mismatch": "The written content does not match.",
            "verify-failed": "The settings cross-check failed.",
            "open-failed": "Could not open it.",
            "info-failed": "Could not read file information.",
            "read-failed": "Could not read.",
            "remove-failed": "Could not remove the marker file.",
            "internal-error": "Unexpected error.",
        },
    },
}
