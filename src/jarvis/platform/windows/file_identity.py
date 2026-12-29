"""Find a local file or folder again after it was moved or renamed on its drive.

NTFS gives every item an ID that stays with it across moves and renames, and is not given to another item
once it is deleted. Reading an ID opens nothing for reading and needs no administrator rights."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
from typing import NamedTuple, Optional

_SHARE_ALL = 0x7
_OPEN_EXISTING = 3
_BACKUP_SEMANTICS = 0x02000000  # required to open a folder
_INVALID = ctypes.c_void_p(-1).value
_LONG_PREFIX = '\\\\?\\'


class FileIdentity(NamedTuple):
    volume: int
    file_id: int


class _FileIdDescriptor(ctypes.Structure):
    # FILE_ID_DESCRIPTOR with Type 0 (a 64-bit file ID); the union is as large as its 128-bit member.
    _fields_ = [('size', wintypes.DWORD), ('type', wintypes.DWORD), ('file_id', ctypes.c_uint64),
                ('unused', ctypes.c_uint64)]


def _kernel32():
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.OpenFileById.argtypes = [ctypes.c_void_p, ctypes.POINTER(_FileIdDescriptor), wintypes.DWORD,
                                      wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    kernel32.OpenFileById.restype = ctypes.c_void_p
    kernel32.GetFinalPathNameByHandleW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    return kernel32


def identity(path: str) -> Optional[FileIdentity]:
    """The item's identity, or ``None`` when its file system has none that fits (ReFS, some network drives)."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return FileIdentity(info.st_dev, info.st_ino) if 0 < info.st_ino < 2 ** 63 else None


def find(item: FileIdentity, drive: str) -> Optional[str]:
    """Where the item is now on ``drive`` (such as ``C:``), or ``None`` when it is gone, in the recycle bin or the
    drive is another one."""
    root = f'{drive}\\'
    try:
        if os.stat(root).st_dev != item.volume:
            return None
    except OSError:
        return None
    kernel32 = _kernel32()
    volume = kernel32.CreateFileW(root, 0, _SHARE_ALL, None, _OPEN_EXISTING, _BACKUP_SEMANTICS, None)
    if volume == _INVALID:
        return None
    try:
        wanted = _FileIdDescriptor(ctypes.sizeof(_FileIdDescriptor), 0, item.file_id, 0)
        handle = kernel32.OpenFileById(volume, ctypes.byref(wanted), 0, _SHARE_ALL, None, _BACKUP_SEMANTICS)
    finally:
        kernel32.CloseHandle(volume)
    if handle in (_INVALID, None):
        return None
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        length = kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
    finally:
        kernel32.CloseHandle(handle)
    if not 0 < length < len(buffer):
        return None
    path = buffer.value[len(_LONG_PREFIX):] if buffer.value.startswith(_LONG_PREFIX) else buffer.value
    if any(part.casefold() == '$recycle.bin' for part in Path(path).parts):
        return None
    return path
