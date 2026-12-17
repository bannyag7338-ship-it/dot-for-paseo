"""Windows-only file helpers for the public setup command.

Everything here fails with a short fixed code (``Fail``). No path, setting text,
key or OS error text ever leaves this module. Local NTFS, current-user-owned
parents only. New folders and files are created with a protected ACL (current
user and SYSTEM only) in the same call that creates them, never fixed up later.
"""

from __future__ import annotations

import ctypes
import os
import re
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

INVALID = ctypes.c_void_p(-1).value
SYSTEM_SID = "S-1-5-18"
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
READ_CONTROL = 0x00020000
FILE_READ_ATTRIBUTES = 0x80
SHARE_ALL = 7
SHARE_READ = 1
SHARE_RW = 3
CREATE_NEW = 1
OPEN_EXISTING = 3
BACKUP_AND_NOFOLLOW = 0x02000000 | 0x00200000
ATTR_DIRECTORY = 0x10
ATTR_REPARSE = 0x400
FIXED_DRIVE = 3
RESERVED = frozenset(
    ["con", "prn", "aux", "nul", "conin$", "conout$"]
    + [f"com{n}" for n in range(1, 10)]
    + [f"lpt{n}" for n in range(1, 10)]
)


class Fail(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    def __str__(self) -> str:
        return self.code

    __repr__ = __str__


class _SA(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _FileTime(ctypes.Structure):
    _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]


class _Info(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("created", _FileTime),
        ("accessed", _FileTime),
        ("written", _FileTime),
        ("volume", wintypes.DWORD),
        ("size_hi", wintypes.DWORD),
        ("size_lo", wintypes.DWORD),
        ("links", wintypes.DWORD),
        ("index_hi", wintypes.DWORD),
        ("index_lo", wintypes.DWORD),
    ]


@dataclass(frozen=True)
class Identity:
    volume: int
    index: int
    attributes: int
    links: int


_LIB = None


def _lib():
    global _LIB
    if _LIB is not None:
        return _LIB
    V, D, B = ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    a = ctypes.WinDLL("advapi32", use_last_error=True)
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, D, D, V, D, D, V]
    k.CreateFileW.restype = V
    k.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, V]
    k.CreateDirectoryW.restype = B
    k.CloseHandle.argtypes = [V]
    k.CloseHandle.restype = B
    k.WriteFile.argtypes = [V, V, D, ctypes.POINTER(D), V]
    k.WriteFile.restype = B
    k.ReadFile.argtypes = [V, V, D, ctypes.POINTER(D), V]
    k.ReadFile.restype = B
    k.FlushFileBuffers.argtypes = [V]
    k.FlushFileBuffers.restype = B
    k.GetFileInformationByHandle.argtypes = [V, V]
    k.GetFileInformationByHandle.restype = B
    k.GetFinalPathNameByHandleW.argtypes = [V, wintypes.LPWSTR, D, D]
    k.GetFinalPathNameByHandleW.restype = D
    k.GetVolumeInformationByHandleW.argtypes = [
        V, wintypes.LPWSTR, D, ctypes.POINTER(D), ctypes.POINTER(D), ctypes.POINTER(D),
        wintypes.LPWSTR, D,
    ]
    k.GetVolumeInformationByHandleW.restype = B
    k.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    k.GetDriveTypeW.restype = ctypes.c_uint
    k.GetCurrentProcess.argtypes = []
    k.GetCurrentProcess.restype = V
    k.LocalFree.argtypes = [V]
    k.LocalFree.restype = V
    a.OpenProcessToken.argtypes = [V, D, ctypes.POINTER(V)]
    a.OpenProcessToken.restype = B
    a.GetTokenInformation.argtypes = [V, ctypes.c_int, V, D, ctypes.POINTER(D)]
    a.GetTokenInformation.restype = B
    a.ConvertSidToStringSidW.argtypes = [V, ctypes.POINTER(V)]
    a.ConvertSidToStringSidW.restype = B
    a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, D, ctypes.POINTER(V), ctypes.POINTER(D),
    ]
    a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = B
    a.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        V, D, D, ctypes.POINTER(V), ctypes.POINTER(D),
    ]
    a.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = B
    a.GetSecurityInfo.argtypes = [V, ctypes.c_int, D, ctypes.POINTER(V), V, V, V, ctypes.POINTER(V)]
    a.GetSecurityInfo.restype = D
    _LIB = (k, a)
    return _LIB


def _bad(handle) -> bool:
    return handle is None or handle == INVALID


def _close(handle) -> None:
    if not _bad(handle):
        _lib()[0].CloseHandle(handle)


# ------------------------------------------------------------------ paths


def local_path(raw: str) -> Path:
    """Absolute local-drive path only: no UNC, device, ADS, relative or parent parts."""
    if os.name != "nt":
        raise Fail("windows-only")
    if not isinstance(raw, str):
        raise Fail("path-invalid")
    text = raw.strip()
    if not text or text != raw or "\x00" in text or len(text) > 200:
        raise Fail("path-invalid")
    if text[0] in "\\/" or text.startswith("~"):
        raise Fail("path-invalid")
    text = text.replace("/", "\\")
    if len(text) < 4 or text[1] != ":" or text[2] != "\\":
        raise Fail("path-invalid")
    if not (text[0].isascii() and text[0].isalpha()) or ":" in text[2:]:
        raise Fail("path-invalid")
    drive = text[0].upper() + ":"
    if _lib()[0].GetDriveTypeW(drive + "\\") != FIXED_DRIVE:
        raise Fail("drive-unsupported")
    parts = text[3:].split("\\")
    for part in parts:
        low = part.lower().split(".")[0]
        if (
            not part
            or part in (".", "..")
            or part != part.rstrip(" .")
            or re.search(r'[<>:"|?*\x00-\x1f]', part)
            or low in RESERVED
        ):
            raise Fail("path-invalid")
    return Path(drive + "\\" + "\\".join(parts))


def chain_plain(path: Path) -> None:
    """Every step from the drive root to ``path`` is a real folder, not a reparse point."""
    current = None
    for part in path.parts:
        current = Path(part) if current is None else current / part
        try:
            attributes = os.lstat(current).st_file_attributes
        except OSError:
            raise Fail("parent-invalid") from None
        if attributes & ATTR_REPARSE or not attributes & ATTR_DIRECTORY:
            raise Fail("parent-invalid")


# ------------------------------------------------------------------ handles


def _open(path, access, share, flags=BACKUP_AND_NOFOLLOW):
    handle = _lib()[0].CreateFileW(str(path), access, share, None, OPEN_EXISTING, flags, None)
    if _bad(handle):
        raise Fail("open-failed")
    return handle


def identity(handle) -> Identity:
    info = _Info()
    if not _lib()[0].GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise Fail("info-failed")
    return Identity(
        int(info.volume),
        (int(info.index_hi) << 32) | int(info.index_lo),
        int(info.attributes),
        int(info.links),
    )


def final_path(handle) -> str:
    size = 1024
    while size <= 65536:
        buffer = ctypes.create_unicode_buffer(size)
        length = _lib()[0].GetFinalPathNameByHandleW(handle, buffer, size, 0)
        if not length:
            raise Fail("info-failed")
        if length < size:
            text = buffer.value
            return text[4:] if text.startswith("\\\\?\\") and text[5:6] == ":" else text
        size *= 2
    raise Fail("info-failed")


def _fs_name(handle) -> str:
    name = ctypes.create_unicode_buffer(64)
    serial, component, flags = wintypes.DWORD(0), wintypes.DWORD(0), wintypes.DWORD(0)
    if not _lib()[0].GetVolumeInformationByHandleW(
        handle, None, 0, ctypes.byref(serial), ctypes.byref(component), ctypes.byref(flags), name, 64
    ):
        raise Fail("info-failed")
    return name.value


def _sid_text(pointer) -> str:
    k, a = _lib()
    out = ctypes.c_void_p()
    if not a.ConvertSidToStringSidW(pointer, ctypes.byref(out)):
        raise Fail("acl-read-failed")
    try:
        return ctypes.wstring_at(out.value)
    finally:
        k.LocalFree(out)


def current_user_sid() -> str:
    k, a = _lib()
    token = ctypes.c_void_p()
    if not a.OpenProcessToken(k.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise Fail("acl-read-failed")
    try:
        needed = wintypes.DWORD(0)
        a.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            raise Fail("acl-read-failed")
        buffer = ctypes.create_string_buffer(needed.value)
        if not a.GetTokenInformation(token, 1, buffer, needed, ctypes.byref(needed)):
            raise Fail("acl-read-failed")
        return _sid_text(ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0])
    finally:
        k.CloseHandle(token)


def _owner_and_dacl(handle) -> tuple[str, str]:
    k, a = _lib()
    owner, sd = ctypes.c_void_p(), ctypes.c_void_p()
    # SE_FILE_OBJECT, OWNER | DACL
    if a.GetSecurityInfo(handle, 1, 5, ctypes.byref(owner), None, None, None, ctypes.byref(sd)) != 0:
        raise Fail("acl-read-failed")
    try:
        if not owner.value:
            raise Fail("acl-read-failed")
        text = ctypes.c_void_p()
        if not a.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd, 1, 4, ctypes.byref(text), None
        ):
            raise Fail("acl-read-failed")
        try:
            return _sid_text(owner.value), ctypes.wstring_at(text.value)
        finally:
            k.LocalFree(text)
    finally:
        k.LocalFree(sd)


def _check_dacl(sddl: str, user: str, ace_flags: str) -> None:
    match = re.fullmatch(r"D:([A-Z]*)((?:\([^)]*\))+)", sddl)
    if not match or "P" not in match.group(1):
        raise Fail("acl-unexpected")
    sids = []
    for ace in re.findall(r"\(([^)]*)\)", match.group(2)):
        parts = ace.split(";")
        if (
            len(parts) != 6
            or parts[0] != "A"
            or parts[1] != ace_flags
            or parts[2] not in ("FA", "0x1f01ff")
            or parts[3]
            or parts[4]
        ):
            raise Fail("acl-unexpected")
        sids.append(SYSTEM_SID if parts[5] == "SY" else parts[5])
    if len(sids) != 2 or set(sids) != {SYSTEM_SID, user}:
        raise Fail("acl-unexpected")


def verify_protected(handle, *, directory: bool) -> None:
    """Owner is the current user, the DACL is protected and holds only user + SYSTEM."""
    user = current_user_sid()
    owner, sddl = _owner_and_dacl(handle)
    if owner != user:
        raise Fail("acl-unexpected")
    _check_dacl(sddl, user, "OICI" if directory else "")


# ------------------------------------------------------------------ parent


@dataclass(frozen=True)
class Parent:
    volume: int
    index: int
    canonical: str


def check_parent(parent: Path) -> Parent:
    """Read-only: the parent is a plain local NTFS folder owned by the current user."""
    chain_plain(parent)
    handle = _open(parent, READ_CONTROL | FILE_READ_ATTRIBUTES, SHARE_ALL)
    try:
        ident = identity(handle)
        if ident.attributes & ATTR_REPARSE or not ident.attributes & ATTR_DIRECTORY:
            raise Fail("parent-invalid")
        if _fs_name(handle).upper() != "NTFS":
            raise Fail("fs-not-ntfs")
        if _owner_and_dacl(handle)[0] != current_user_sid():
            raise Fail("parent-owner")
        return Parent(ident.volume, ident.index, final_path(handle))
    finally:
        _close(handle)


def path_exists(path: Path) -> bool:
    return os.path.lexists(path)


# ------------------------------------------------------------------ create


def _security(directory: bool):
    user = current_user_sid()
    flags = "OICI" if directory else ""
    sddl = f"O:{user}D:P(A;{flags};FA;;;SY)(A;{flags};FA;;;{user})"
    pointer = ctypes.c_void_p()
    if not _lib()[1].ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(pointer), None
    ):
        raise Fail("acl-build-failed")
    return pointer, _SA(ctypes.sizeof(_SA), pointer.value, False)


class PrivateDir:
    """A new folder created with the protected ACL and held open (no delete share)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle = None
        self.made = False  # True once the folder exists, even if later checks fail

    def create(self, parent: Parent) -> None:
        k = _lib()[0]
        pointer, sa = _security(True)
        try:
            if not k.CreateDirectoryW(str(self.path), ctypes.byref(sa)):
                raise Fail("exists" if ctypes.get_last_error() == 183 else "create-failed")
        finally:
            k.LocalFree(pointer)
        self.made = True
        try:
            # Read and write sharing, never delete: the folder cannot be renamed
            # or swapped while files are written into it.
            self.handle = _open(self.path, READ_CONTROL | FILE_READ_ATTRIBUTES, SHARE_RW)
            ident = identity(self.handle)
            if ident.attributes & ATTR_REPARSE or not ident.attributes & ATTR_DIRECTORY:
                raise Fail("create-mismatch")
            if _fs_name(self.handle).upper() != "NTFS":
                raise Fail("fs-not-ntfs")
            expected = parent.canonical.rstrip("\\") + "\\" + self.path.name
            if final_path(self.handle).lower() != expected.lower():
                raise Fail("create-mismatch")
            verify_protected(self.handle, directory=True)
            again = check_parent(self.path.parent)
            if (again.volume, again.index) != (parent.volume, parent.index):
                raise Fail("create-mismatch")
        except BaseException:
            self.close()
            raise

    def child(self, name: str) -> Path:
        return self.path / name

    def make_dir(self, name: str) -> None:
        k = _lib()[0]
        target = self.child(name)
        pointer, sa = _security(True)
        try:
            if not k.CreateDirectoryW(str(target), ctypes.byref(sa)):
                raise Fail("exists" if ctypes.get_last_error() == 183 else "create-failed")
        finally:
            k.LocalFree(pointer)
        self._check_child(target, directory=True)

    def write_new(self, name: str, data: bytes) -> None:
        """Exclusive create with the protected ACL, write, flush, then read back and verify."""
        k = _lib()[0]
        target = self.child(name)
        pointer, sa = _security(False)
        try:
            handle = k.CreateFileW(
                str(target), GENERIC_WRITE, 0, ctypes.byref(sa), CREATE_NEW, 0x80, None
            )
        finally:
            k.LocalFree(pointer)
        if _bad(handle):
            raise Fail("exists" if ctypes.get_last_error() == 80 else "create-failed")
        try:
            view = memoryview(data)
            done = 0
            while done < len(data):
                chunk = bytes(view[done : done + 65536])
                buffer = ctypes.create_string_buffer(chunk, len(chunk))
                got = wintypes.DWORD(0)
                if (
                    not k.WriteFile(
                        handle, ctypes.cast(buffer, ctypes.c_void_p), len(chunk), ctypes.byref(got), None
                    )
                    or got.value == 0
                ):
                    raise Fail("write-failed")
                done += got.value
            if not k.FlushFileBuffers(handle):
                raise Fail("write-failed")
        finally:
            _close(handle)
        if self._check_child(target, directory=False, read=len(data) + 1) != data:
            raise Fail("write-mismatch")

    def _check_child(self, target: Path, *, directory: bool, read: int = 0) -> bytes:
        handle = _open(target, GENERIC_READ | READ_CONTROL | FILE_READ_ATTRIBUTES, SHARE_READ)
        try:
            ident = identity(handle)
            if ident.attributes & ATTR_REPARSE or bool(ident.attributes & ATTR_DIRECTORY) != directory:
                raise Fail("create-mismatch")
            if not directory and ident.links != 1:
                raise Fail("create-mismatch")
            if _fs_name(handle).upper() != "NTFS":
                raise Fail("fs-not-ntfs")
            if final_path(handle).lower() != (
                final_path(self.handle).rstrip("\\") + "\\" + target.name
            ).lower():
                raise Fail("create-mismatch")
            verify_protected(handle, directory=directory)
            if directory:
                return b""
            return _read(handle, read)
        finally:
            _close(handle)

    def read_back(self, name: str, limit: int) -> bytes:
        return self._check_child(self.child(name), directory=False, read=limit)

    def remove_file(self, name: str) -> None:
        self._check_child(self.child(name), directory=False, read=1)
        try:
            os.remove(self.child(name))
        except OSError:
            raise Fail("remove-failed") from None

    def close(self) -> None:
        _close(self.handle)
        self.handle = None


def _read(handle, limit: int) -> bytes:
    k = _lib()[0]
    buffer = ctypes.create_string_buffer(65536)
    data = bytearray()
    while len(data) < limit:
        got = wintypes.DWORD(0)
        want = min(limit - len(data), 65536)
        if not k.ReadFile(handle, ctypes.cast(buffer, ctypes.c_void_p), want, ctypes.byref(got), None):
            raise Fail("read-failed")
        if got.value == 0:
            break
        data += buffer.raw[: got.value]
    return bytes(data)
