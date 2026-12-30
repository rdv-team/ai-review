"""Единый модуль текстового I/O review-tasks (D7).

Единственные реализации BOM-снимающего чтения и LF-нормализованной записи:

- `read_text_safe(path)` — вернуть текст файла (UTF-8 с BOM-снятием и
  fallback-decode `errors="replace"`); отсутствующий файл → пустая строка;
- `read_text_required(path)` — то же, но отсутствующий файл → `FileNotFoundError`;
- `write_text_lf(path, content)` — записать UTF-8 без BOM с LF EOL, создавая
  родительские каталоги.

Потребители: `cli.py`, `adapters/opencode.py`, `mcp_registry.py`,
`index_json/build.py` и `config.py`. Обёртки
доменных ошибок (`ConfigError`/`IdeAdapterError`) остаются в вызывающих модулях.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
import tempfile
from pathlib import Path


def _decode_bom(data: bytes) -> str:
    # utf-8 с фолбэком; BSL и конфиги в проекте — utf-8, BOM снимается.
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def read_text_safe(path: Path) -> str:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return ""
    return _decode_bom(data)


def read_text_required(path: Path) -> str:
    return _decode_bom(path.read_bytes())


def write_text_lf(path: Path, content: str) -> None:
    """Записать UTF-8 без BOM c LF EOL."""
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    path.write_bytes(normalized.encode("utf-8"))


def _copy_windows_dacl(source: Path, target: Path) -> None:
    """Apply the original DACL before putting any data in the temporary file."""
    import ctypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    dacl = 0x4  # DACL_SECURITY_INFORMATION

    def descriptor(path: Path) -> bytes:
        size = ctypes.c_ulong()
        security.GetFileSecurityW(str(path), dacl, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not security.GetFileSecurityW(str(path), dacl, buffer, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer.raw

    original = descriptor(source)
    if descriptor(target) == original:
        return
    protected = 0x80000000 if original[3] & 0x10 else 0  # SE_DACL_PROTECTED
    if not security.SetFileSecurityW(str(target), dacl | protected, original):
        raise ctypes.WinError(ctypes.get_last_error())
    # Windows may clear SE_DACL_AUTO_INHERITED when setting the same ACL.
    actual = descriptor(target)
    if actual[4:] != original[4:] or (actual[3] ^ original[3]) & ~0x04 or actual[:3] != original[:3]:
        raise PermissionError("Could not preserve file security")


def _copy_permissions(source: Path, target: Path, fd: int) -> None:
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError("Expected a regular file")
    if os.name == "nt":
        _copy_windows_dacl(source, target)
        return
    current = os.fstat(fd)
    if (info.st_uid, info.st_gid) != (current.st_uid, current.st_gid):
        os.fchown(fd, info.st_uid, info.st_gid)
    if sys.platform == "darwin":
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        with source.open("rb") as stream:
            if libc.fcopyfile(stream.fileno(), fd, None, 1):  # COPYFILE_ACL
                raise OSError(ctypes.get_errno(), "Could not preserve file ACL")
    elif sys.platform.startswith("linux"):
        acl = "system.posix_acl_access"
        try:
            data = os.getxattr(source, acl)
        except OSError as exc:
            if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
                raise
            if acl in os.listxattr(fd):
                os.removexattr(fd, acl)
        else:
            os.setxattr(fd, acl, data)
    os.fchmod(fd, stat.S_IMODE(info.st_mode))


def replace_text_lf(path: Path, content: str, *, preserve_permissions: bool = False) -> None:
    """Write UTF-8 with LF and atomically replace a file in its existing directory."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if preserve_permissions:
                _copy_permissions(path, temporary, descriptor)
            stream.write(normalized.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
