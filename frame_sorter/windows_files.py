"""Защита файлов Windows до проверки и удаления по дескриптору."""

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def _open_handle(path: Path, *, writable: bool = False, delete: bool = False) -> int:
    """Открывает саму запись без перехода по ссылке и исключает её подмену."""
    import _winapi

    # FILE_SHARE_READ и, пока FFmpeg пишет в MP4, FILE_SHARE_WRITE. FILE_SHARE_DELETE запрещён.
    sharing = 1 | 2 if writable else 1
    delete_access = 0x00010000
    open_reparse_point = 0x00200000
    access = _winapi.GENERIC_READ | (delete_access if delete else 0)
    return _winapi.CreateFile(
        str(path), access, sharing, 0, _winapi.OPEN_EXISTING, open_reparse_point, 0,
    )


@contextmanager
def read_lock(path: Path) -> Iterator[None]:
    """Удерживает запись без расходования ограниченных дескрипторов библиотеки C."""
    import _winapi

    handle = _open_handle(path)
    try:
        yield
    finally:
        _winapi.CloseHandle(handle)


@contextmanager
def windows_file(path: Path, *, writable: bool = False, delete: bool = False) -> Iterator[int]:
    """Открывает защищённый файл с доступом через файловый дескриптор Python."""
    import _winapi
    import msvcrt

    handle = _open_handle(path, writable=writable, delete=delete)
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except OSError:
        _winapi.CloseHandle(handle)
        raise
    # После передачи владения в библиотеку C достаточно закрыть файловый дескриптор.
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def mark_for_deletion(descriptor: int) -> None:
    """Задаёт удаление проверенного файла при закрытии того же дескриптора."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    set_info = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
    set_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    set_info.restype = wintypes.BOOL
    file_disposition_info = 4
    delete_file = wintypes.BOOLEAN(1)
    if not set_info(
        msvcrt.get_osfhandle(descriptor), file_disposition_info,
        ctypes.byref(delete_file), ctypes.sizeof(delete_file),
    ):
        raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def protect_plan_peer(path: Path) -> Iterator[bool]:
    """Удерживает соседнюю запись или резервирует свободное имя до закрытия."""
    import _winapi

    try:
        handle = _open_handle(path)
        existed = True
    except FileNotFoundError:
        delete_access = 0x00010000
        delete_on_close = 0x04000000
        create_new = 1
        handle = _winapi.CreateFile(str(path), delete_access, 0, 0, create_new, delete_on_close, 0)
        existed = False
    try:
        yield existed
    finally:
        _winapi.CloseHandle(handle)
