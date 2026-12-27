"""Защита файлов Windows до проверки и удаления по дескриптору."""

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator


@contextmanager
def watch_directory(folder: Path) -> Iterator[Callable[[], bool]]:
    """Сигнализирует об изменениях имён, атрибутов, времени или размера за весь обход."""
    if os.name != "nt":
        yield lambda: False
        return

    import _winapi
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    start = kernel.FindFirstChangeNotificationW
    start.argtypes = (wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD)
    start.restype = wintypes.HANDLE
    close = kernel.FindCloseChangeNotification
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    # Даже без рекурсии замена журнала может менять время самого каталога состояния.
    handle = start(str(folder), False, 0x01 | 0x02 | 0x04 | 0x08 | 0x10)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield lambda: _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0
    finally:
        close(handle)


@contextmanager
def pending_journal(path: Path) -> Iterator[None]:
    """При переносе журнала разрешает смену имени, удерживая запрет чтения до проверки."""
    import _winapi

    share_delete = 4
    handle = _winapi.CreateFile(
        str(path), _winapi.GENERIC_READ, share_delete, 0, _winapi.OPEN_EXISTING, 0, 0,
    )
    try:
        yield
    finally:
        _winapi.CloseHandle(handle)


def publish_verified_journal(descriptor: int, target: Path) -> None:
    """Атомарно устанавливает готовый журнал вместо защищённой записи проверки."""
    import ctypes
    from ctypes import wintypes

    name = str(target)
    length = len(name.encode("utf-16-le"))

    class RenameInfo(ctypes.Structure):
        _fields_ = [
            ("flags", wintypes.DWORD), ("root", wintypes.HANDLE),
            ("length", wintypes.DWORD), ("name", wintypes.WCHAR * (length // 2 + 1)),
        ]

    # FileRenameInfoEx допускает замену записи с открытым дескриптором FILE_SHARE_DELETE.
    replace_existing = 1
    posix_semantics = 2
    info = RenameInfo(replace_existing | posix_semantics, None, length, name)
    mark_for_deletion(descriptor, delete=False)
    _set_file_info(descriptor, 22, info)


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


def mark_for_deletion(descriptor: int, *, delete: bool = True) -> None:
    """Задаёт удаление проверенного файла при закрытии того же дескриптора."""
    from ctypes import wintypes

    file_disposition_info = 4
    _set_file_info(descriptor, file_disposition_info, wintypes.BOOLEAN(delete))


def _set_file_info(descriptor: int, kind: int, info: object) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    set_info = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
    set_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    set_info.restype = wintypes.BOOL
    if not set_info(msvcrt.get_osfhandle(descriptor), kind, ctypes.byref(info), ctypes.sizeof(info)):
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
