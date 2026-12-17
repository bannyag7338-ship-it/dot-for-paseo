"""Fixed git calls for direct work mode (bridge side reads, ACP side applies).

No shell. Repository config can not start a program through these calls: the
file-system monitor is switched off, and a repository where any tracked file has
a filter attribute is refused (``filtered``) before ``status`` or
``checkout-index`` could run a clean or smudge program. A filter driver that is
only registered globally (a default Git LFS install) does not matter: only an
attribute that really applies to a tracked file in this repository does.
"""

import os
import re
import subprocess
from pathlib import Path

SHA = re.compile(r"[0-9a-f]{40}")
_PREFIX = ("git", "--no-optional-locks", "-c", "core.fsmonitor=false", "--literal-pathspecs")
_BUSY_MARKS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply")


class GitError(ValueError):
    """A git call failed. The message never carries paths or output."""


def run(top, *args, data=None, ok=(0,), timeout=30, env_extra=None) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in ("GIT_EXEC_PATH",)}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_EDITOR="true", GIT_ASKPASS="", GIT_OPTIONAL_LOCKS="0")
    env.update(env_extra or {})
    try:
        proc = subprocess.run(
            [*_PREFIX, "-C", str(top), *args],
            input=data if data is not None else b"",  # never inherit stdin (ACP's reader owns it)
            capture_output=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise GitError("git failed to run") from None
    if proc.returncode not in ok:
        raise GitError(f"git {args[0]} failed")
    return proc.stdout


def norm(path) -> str:
    return os.path.normcase(str(path))


def toplevel(path) -> Path:
    out = run(path, "rev-parse", "--show-toplevel").decode("utf-8", "strict").strip()
    if not out:
        raise GitError("not a repository")
    return Path(out).resolve(strict=True)


def head(top) -> str:
    out = run(top, "rev-parse", "--verify", "HEAD").decode("ascii", "strict").strip()
    if not SHA.fullmatch(out):
        raise GitError("unexpected object id")
    return out


def git_path(top, name: str) -> Path:
    out = run(top, "rev-parse", "--git-path", name).decode("utf-8", "strict").strip()
    path = Path(out)
    return path if path.is_absolute() else Path(top) / path


def busy(top) -> bool:
    """True when tracked files differ from HEAD (staged or not) or an operation is in progress."""
    if run(top, "status", "--porcelain=v1", "-z", "--untracked-files=no", "--ignore-submodules=none").strip(b"\0 "):
        return True
    return any(git_path(top, mark).exists() for mark in _BUSY_MARKS)


def hooks(top) -> bool:
    """True when any hook could run for a commit. Hooks are never bypassed; the caller refuses."""
    if run(top, "config", "--get", "core.hooksPath", ok=(0, 1)).strip():
        return True
    folder = git_path(top, "hooks")
    if not folder.is_dir():
        return False
    return any(item.is_file() and not item.name.endswith(".sample") for item in folder.iterdir())


def filtered(top) -> bool:
    """True when any tracked file in this repository really has a filter attribute set."""
    names = run(top, "ls-files", "-z", timeout=60)
    if not names:
        return False
    out = run(top, "check-attr", "-z", "--stdin", "filter", data=names, timeout=60).split(bytes(1))
    return any(v not in (b"unspecified", b"unset", b"") for v in out[2::3])
