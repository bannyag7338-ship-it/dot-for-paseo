"""Local apply for direct work mode. Runs only in the ACP process, after its own consent.

The bridge and the chat key can not write here. The commit is built from verified
objects only (private index, compare-and-set on the expected parent), and a working
file is replaced only after the original was moved aside atomically and re-checked.
A change is applied only when the
folder is exactly as it was at the pinned commit (no staged or tracked edits, no
merge in progress), no hook could run, and every file still matches the base the
verified result was built from. Hooks and filters are never bypassed: if one
exists the apply is refused. Nothing is pushed.
"""

import hashlib
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import agent_git
from .agent_git import GitError
from .pack import PackError, _blob_at_base, _diff, _unsafe_char, _validate_rel
from .sandbox import _is_reparse_or_symlink

MAX_FILES = 6
MAX_BYTES = 96 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")


class ApplyError(ValueError):
    """``key`` is a fixed text-catalogue key. No path, output or file text is carried."""

    def __init__(self, key):
        super().__init__(key)
        self.key = key


@dataclass
class Plan:
    top: Path
    head: str
    files: dict
    modes: dict
    diff: list
    message: str
    seen: dict  # path -> sha256 of the working file when the plan was made
    origin: dict  # path -> blob id at the pinned commit


def _same(top, head):
    try:
        if agent_git.norm(agent_git.toplevel(top)) != agent_git.norm(top):
            raise ApplyError("agent_apply_moved")
        if agent_git.head(top) != head:
            raise ApplyError("agent_apply_head")
        if agent_git.filtered(top):
            raise ApplyError("agent_apply_filter")  # before status: a clean filter could run
        if agent_git.busy(top):
            raise ApplyError("agent_apply_dirty")
        if agent_git.hooks(top):
            raise ApplyError("agent_apply_hooks")
        if agent_git.run(top, "config", "--type=bool", "--get", "commit.gpgsign", ok=(0, 1)).strip() == b"true":
            raise ApplyError("agent_apply_sign")  # signing could prompt or wait: never started here
    except GitError:
        raise ApplyError("agent_apply_git") from None


def _links(top, path):
    """The working file for ``path`` bytes hash; refuses links, reparse points and multiple hard links."""
    target = Path(top) / path
    walk = target
    while True:
        if _is_reparse_or_symlink(walk):
            raise ApplyError("agent_apply_link")
        if walk == Path(top):
            break
        walk = walk.parent
    if not target.is_file() or os.lstat(target).st_nlink > 1:
        raise ApplyError("agent_apply_link")
    return hashlib.sha256(target.read_bytes()).hexdigest()


def _subject(request):
    line = "".join(" " if _unsafe_char(c) else c for c in str(request)).strip()
    line = " ".join(line.split())
    return "Dot: " + (line[:60] if line else "change")


def make_plan(top, head, report, request) -> Plan:
    top = Path(top)
    _same(top, head)
    files, hashes = report.get("files"), report.get("hashes")
    if (
        not isinstance(files, dict)
        or not isinstance(hashes, dict)
        or not 1 <= len(files) <= MAX_FILES
        or set(files) != set(hashes)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items())
        or sum(len(v.encode("utf-8")) for v in files.values()) > MAX_BYTES
    ):
        raise ApplyError("agent_apply_report")
    modes, diff, seen, origin = {}, [], {}, {}
    try:
        for path in sorted(files):
            _validate_rel(path, "apply")
            pair = hashes[path]
            if (
                not isinstance(pair, dict)
                or set(pair) != {"base", "result"}
                or not all(isinstance(pair[k], str) and SHA256.fullmatch(pair[k]) for k in pair)
                or hashlib.sha256(files[path].encode("utf-8")).hexdigest() != pair["result"]
            ):
                raise ApplyError("agent_apply_report")
            data = _blob_at_base(top, head, path)
            if hashlib.sha256(data).hexdigest() != pair["base"]:
                raise ApplyError("agent_apply_base")
            old = data.decode("utf-8")
            if "\r\n" in old and "\r" not in files[path]:
                raise ApplyError("agent_apply_eol")
            entry = agent_git.run(top, "ls-tree", "-z", head, "--", path).split(b"\0")[0].split()
            flag = agent_git.run(top, "ls-files", "-v", "-z", "--", path)
            if len(entry) < 3 or entry[0] not in (b"100644", b"100755") or not flag.startswith(b"H "):
                raise ApplyError("agent_apply_base")
            modes[path] = entry[0].decode("ascii")
            seen[path] = _links(top, path)
            origin[path] = entry[2].decode("ascii")
            diff.extend(_diff(path, old, files[path]))
    except (PackError, GitError, OSError, UnicodeError):
        raise ApplyError("agent_apply_base") from None
    message = _subject(request) + "\n\nApplied from a verified Dot result in Paseo.\n\n" + "\n".join("- " + p for p in sorted(files))
    return Plan(top, head, dict(files), modes, diff, message, seen, origin)


def _sha(top, path):
    try:
        return hashlib.sha256((Path(top) / path).read_bytes()).hexdigest()
    except OSError:
        return None


def _undo_files(top, swapped, written):
    """Put back originals this apply moved aside. Anything a person wrote since is left untouched."""
    lost = False
    for path, backup in reversed(swapped):
        target = Path(top) / path
        try:
            if target.exists():
                if _sha(top, path) != written.get(path):
                    lost = True  # a newer file is there: keep it, keep the backup, report
                    continue
                os.remove(target)
            os.link(backup, target)  # never overwrites: fails if something appeared meanwhile
            os.remove(backup)
        except OSError:
            lost = True
    return lost


def _undo_index(top, plan, indexed, ids):
    """Index entries this apply set go back to the pinned commit, only where they are still ours."""
    lost = False
    for path in indexed:
        try:
            row = agent_git.run(top, "ls-files", "-s", "-z", "--", path).split()
            if len(row) >= 2 and row[1].decode("ascii") == ids[path]:
                agent_git.run(top, "update-index", "--cacheinfo", f"{plan.modes[path]},{plan.origin[path]},{path}")
            elif not (len(row) >= 2 and row[1].decode("ascii") == plan.origin[path]):
                lost = True
        except (GitError, ValueError):
            lost = True
    return lost


def apply(plan: Plan) -> str:
    """Commit exactly the verified blobs, then bring the folder in line without ever overwriting a person's edit.

    The commit is built from verified objects in a private index and the branch moves with a compare-and-set on
    the expected parent, so nothing a person stages or saves can enter it. Each working file is moved aside
    atomically, its bytes are checked again, and the new file is put in place only if the path is still free.
    """
    top, paths = plan.top, sorted(plan.files)
    _same(top, plan.head)
    work = None
    swapped, indexed, written, ids = [], [], {}, {}
    try:
        flags = agent_git.run(top, "ls-files", "-v", "-z", "--", *paths).split(b"\0")
        if any(not item.startswith(b"H ") for item in flags if item):
            raise ApplyError("agent_apply_dirty")
        # After the consent window: the real files must still be the ones that were checked.
        if any(_links(top, p) != plan.seen[p] for p in paths):
            raise ApplyError("agent_apply_dirty")
        work = agent_git.git_path(top, "dot-apply-" + uuid.uuid4().hex)
        os.mkdir(work)
        env = {"GIT_INDEX_FILE": str(work / "index")}
        agent_git.run(top, "read-tree", plan.head, env_extra=env)
        for path in paths:
            oid = agent_git.run(top, "hash-object", "-w", "--no-filters", "--stdin", data=plan.files[path].encode("utf-8"))
            ids[path] = oid.decode("ascii").strip()
            agent_git.run(top, "update-index", "--cacheinfo", f"{plan.modes[path]},{ids[path]},{path}", env_extra=env)
        tree = agent_git.run(top, "write-tree", env_extra=env).decode("ascii").strip()
        commit = agent_git.run(
            top, "commit-tree", tree, "-p", plan.head, "-F", "-", data=plan.message.encode("utf-8"), timeout=120
        ).decode("ascii").strip()
        out = work / "out"
        os.mkdir(out)
        agent_git.run(top, "checkout-index", "-f", "--prefix", out.as_posix() + "/", "--", *paths, env_extra=env)
        for number, path in enumerate(paths):
            target, backup, fresh = Path(top) / path, work / f"old-{number}", out / path
            if _sha(top, path) != plan.seen[path]:
                raise ApplyError("agent_apply_dirty")
            os.rename(target, backup)  # atomic move of whatever is there right now
            swapped.append((path, backup))
            if hashlib.sha256(backup.read_bytes()).hexdigest() != plan.seen[path]:
                raise ApplyError("agent_apply_dirty")  # saved in the last instant: undone below, theirs returns
            os.link(fresh, target)  # fails if the path was recreated meanwhile
            written[path] = _sha(top, path)
        for path in paths:
            row = agent_git.run(top, "ls-files", "-s", "-z", "--", path).split()
            if len(row) < 2 or row[1].decode("ascii") != plan.origin[path]:
                raise ApplyError("agent_apply_dirty")  # staged by someone meanwhile: never replaced
        for path in paths:
            agent_git.run(top, "update-index", "--cacheinfo", f"{plan.modes[path]},{ids[path]},{path}")
            indexed.append(path)
        agent_git.run(top, "update-ref", "-m", "dot: apply verified change", "HEAD", commit, plan.head)
    except (GitError, ApplyError, OSError) as exc:
        failed = exc if isinstance(exc, ApplyError) else ApplyError("agent_apply_git")
        lost = _undo_index(top, plan, indexed, ids)
        lost = _undo_files(top, swapped, written) or lost
        if lost:
            raise ApplyError("agent_apply_rollback") from None  # backups stay in the git folder
        _drop(work)
        raise failed from None
    _drop(work)
    try:
        new = agent_git.head(top)
        parent = agent_git.run(top, "rev-parse", "--verify", "HEAD^").decode("ascii").strip()
        names = {x for x in agent_git.run(top, "diff-tree", "--no-commit-id", "--name-only", "-r", "--no-renames", "-z", "HEAD").split(b"\0") if x}
        if new != commit or parent != plan.head or names != {p.encode("utf-8") for p in paths}:
            raise ApplyError("agent_apply_check")
        for path in paths:
            row = agent_git.run(top, "ls-tree", "-z", "HEAD", "--", path).split(b"\0")[0].split()
            if len(row) < 3 or row[2].decode("ascii") != ids[path]:
                raise ApplyError("agent_apply_check")
    except GitError:
        raise ApplyError("agent_apply_check") from None
    return new[:12]


def _drop(work):
    if work is not None:
        shutil.rmtree(work, ignore_errors=True)
