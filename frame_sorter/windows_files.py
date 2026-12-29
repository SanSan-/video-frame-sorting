"""Защита файлов Windows до проверки и удаления по дескриптору."""

import os
import struct
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator


def file_access_boundary_ns() -> int:
    """Начало нового такта файлового времени Windows после предыдущих обращений."""
    import ctypes

    clock = ctypes.WinDLL("kernel32").GetSystemTimeAsFileTime
    clock.argtypes = (ctypes.POINTER(ctypes.c_ulonglong),)
    clock.restype = None
    value = ctypes.c_ulonglong()
    clock(ctypes.byref(value))
    previous = value.value
    deadline = time.monotonic() + 1
    while value.value == previous and time.monotonic() < deadline:
        time.sleep(0.001)
        clock(ctypes.byref(value))
    if value.value <= previous:
        raise OSError("Не удалось определить начало проверки истории.")
    # FILETIME отсчитывает интервалы по 100 нс с 1601 года.
    return (value.value - 116444736000000000) * 100


@contextmanager
def watch_directory(folder: Path, *, subtree: bool = False) -> Iterator[Callable[[], bool]]:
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
    # Подписка на поддерево объединяет события JPEG и каталога журнала.
    handle = start(str(folder), subtree, 0x01 | 0x02 | 0x04 | 0x08 | 0x10)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield lambda: _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0
    finally:
        close(handle)


def _changed_names(data: bytes) -> Iterator[str]:
    """Читает цепочку FILE_NOTIFY_INFORMATION, длины имён указаны в байтах."""
    start = 0
    while True:
        following, _, size = struct.unpack_from("<III", data, start)
        yield data[start + 12:start + 12 + size].decode("utf-16-le", "surrogatepass")
        if not following:
            return
        start += following


@contextmanager
def watch_files(
    folder: Path, matches: Callable[[str], bool], *, names_only: bool = False, subtree: bool = False,
) -> Iterator[Callable[[], bool]]:
    """Замечает краткие изменения нужных файлов независимо от записи служебных соседей."""
    if os.name != "nt":
        yield lambda: False
        return

    import _winapi
    import ctypes
    from ctypes import wintypes as wt

    class Overlapped(ctypes.Structure):
        _fields_ = [
            ("internal", ctypes.c_size_t), ("high", ctypes.c_size_t),
            ("offset", wt.DWORD), ("offset_high", wt.DWORD), ("event", wt.HANDLE),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    request = kernel.ReadDirectoryChangesW
    request.argtypes = (wt.HANDLE, wt.LPVOID, wt.DWORD, wt.BOOL, wt.DWORD, wt.LPDWORD, wt.LPVOID, wt.LPVOID)
    result = kernel.GetOverlappedResult
    result.argtypes = (wt.HANDLE, wt.LPVOID, wt.LPDWORD, wt.BOOL)
    cancel = kernel.CancelIoEx
    cancel.argtypes = (wt.HANDLE, wt.LPVOID)
    # Буфер остаётся привязан к дескриптору каталога и между чтениями.
    data = ctypes.create_string_buffer(64 * 1024)
    pending = Overlapped()
    size = wt.DWORD()
    list_directory, share_all = 1, 7
    backup_semantics, overlapped = 0x02000000, 0x40000000
    flags = backup_semantics | overlapped
    handle = _winapi.CreateFile(str(folder), list_directory, share_all, 0, _winapi.OPEN_EXISTING, flags, 0)

    def start() -> None:
        ctypes.memset(ctypes.byref(pending), 0, ctypes.sizeof(pending))
        filters = 0x01 | 0x02 if names_only else 0x01 | 0x04 | 0x08 | 0x10
        if not request(
            handle, data, len(data), subtree, filters, None, ctypes.byref(pending), None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    def changed() -> bool:
        while _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0:
            if not result(handle, ctypes.byref(pending), ctypes.byref(size), True):
                raise ctypes.WinError(ctypes.get_last_error())
            # При переполнении буфера неизменность уже нельзя подтвердить.
            if not size.value or any(map(matches, _changed_names(data[:size.value]))):
                return True
            start()
        return False

    try:
        start()
        try:
            yield changed
        finally:
            # Закрываем запрос до освобождения памяти, даже при отказе вызывающей операции.
            cancel(handle, ctypes.byref(pending))
            result(handle, ctypes.byref(pending), ctypes.byref(size), True)
    finally:
        _winapi.CloseHandle(handle)


def publish_verified_journal(descriptor: int, target: Path) -> None:
    """Устанавливает журнал под исключительным доступом до подтверждения статуса."""
    _rename_file(descriptor, target, replace=True, posix=True)


def rename_prepared(descriptor: int, target: Path, *, replace: bool) -> None:
    """Обычный перенос соблюдает ограничения открытых дескрипторов назначения."""
    _rename_file(descriptor, target, replace=replace, posix=False)


def _rename_file(descriptor: int, target: Path, *, replace: bool, posix: bool) -> None:
    import ctypes
    from ctypes import wintypes

    name = str(target.absolute())
    length = len(name.encode("utf-16-le"))

    class RenameInfo(ctypes.Structure):
        _fields_ = [
            ("flags", wintypes.DWORD), ("root", wintypes.HANDLE),
            ("length", wintypes.DWORD), ("name", wintypes.WCHAR * (length // 2 + 1)),
        ]

    # FileRenameInfoEx допускает замену записи с открытым дескриптором FILE_SHARE_DELETE.
    # FileRenameInfo принимает BOOLEAN, FileRenameInfoEx — маску флагов.
    flags = int(replace) | (2 if posix else 0)
    info = RenameInfo(flags, None, length, name)
    mark_for_deletion(descriptor, delete=False)
    _set_file_info(descriptor, 22 if posix else 3, info)


def _open_handle(
    path: Path, *, writable: bool = False, delete: bool = False, exclusive_create: bool = False,
) -> int:
    """Открывает саму запись без перехода по ссылке и исключает её подмену."""
    import _winapi

    # FILE_SHARE_READ и, пока FFmpeg пишет в MP4, FILE_SHARE_WRITE. FILE_SHARE_DELETE запрещён.
    sharing = 1 | 2 if writable else 1
    delete_access = 0x00010000
    flags = 0x00200000  # FILE_FLAG_OPEN_REPARSE_POINT
    access = _winapi.GENERIC_READ | (delete_access if delete else 0)
    mode = _winapi.OPEN_EXISTING
    if exclusive_create:
        sharing = 0
        mode = 1  # CREATE_NEW исключает открытие занятого имени.
        access |= _winapi.GENERIC_WRITE | delete_access
        # FILE_FLAG_DELETE_ON_CLOSE действует уже при возврате из CreateFile.
        flags |= 0x04000000
    return _winapi.CreateFile(str(path), access, sharing, 0, mode, flags, 0)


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
def windows_file(
    path: Path, *, writable: bool = False, delete: bool = False, exclusive_create: bool = False,
) -> Iterator[int]:
    """Открывает защищённый файл с доступом через файловый дескриптор Python."""
    handle = _open_handle(path, writable=writable, delete=delete, exclusive_create=exclusive_create)
    with _descriptor(handle, os.O_RDWR if exclusive_create else os.O_RDONLY) as descriptor:
        yield descriptor


def open_temporary(path: str, _flags: int) -> int:
    """Открыватель FileIO с той же защитой до регистрации, что у журналов."""
    return _take_handle(_open_handle(Path(path), exclusive_create=True), os.O_RDWR)


def _take_handle(handle: int, mode: int) -> int:
    import _winapi
    import msvcrt

    try:
        return msvcrt.open_osfhandle(handle, mode)
    except OSError:
        _winapi.CloseHandle(handle)
        raise


@contextmanager
def _descriptor(handle: int, mode: int) -> Iterator[int]:
    # После передачи владения в библиотеку C достаточно закрыть файловый дескриптор.
    descriptor = _take_handle(handle, mode)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def mark_for_deletion(descriptor: int, *, delete: bool = True) -> None:
    """Задаёт удаление проверенного файла при закрытии того же дескриптора."""
    from ctypes import wintypes

    if delete:
        _set_file_info(descriptor, 4, wintypes.BOOLEAN(True))  # FileDispositionInfo
    else:
        # FileDispositionInfoEx с ON_CLOSE без DELETE снимает флаг самого открытия.
        _set_file_info(descriptor, 21, wintypes.DWORD(0x08))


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


class FileTransaction:
    """Удерживает проверенное имя NTFS до атомарной смены метаданных."""

    def __init__(self, handle: int, commit: Callable[[int], int]) -> None:
        self._handle = handle
        self._commit = commit

    @contextmanager
    def open(self, path: Path, *, create: bool = False) -> Iterator[int]:
        import _winapi
        import ctypes
        from ctypes import wintypes as w

        acquire = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileTransactedW
        acquire.argtypes = (
            w.LPCWSTR, w.DWORD, w.DWORD, w.HANDLE, w.DWORD, w.DWORD, w.HANDLE, w.HANDLE, w.HANDLE, w.HANDLE,
        )
        acquire.restype = w.HANDLE
        # DELETE позволяет снять только проверенную запись. Ссылку не разыменовываем.
        access = _winapi.GENERIC_READ | 0x00010000
        if create:
            access |= _winapi.GENERIC_WRITE
        handle = acquire(
            str(path), access, 0, None, 1 if create else _winapi.OPEN_EXISTING,
            0x00200000, None, self._handle, None, None,
        )
        if handle == w.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        with _descriptor(handle, os.O_RDWR if create else os.O_RDONLY) as fd:
            yield fd

    def commit(self) -> None:
        import ctypes

        if not self._commit(self._handle):
            raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def file_transaction() -> Iterator[FileTransaction]:
    """Закрытие последнего дескриптора без подтверждения отменяет все изменения."""
    import _winapi
    import ctypes
    from ctypes import wintypes as w

    manager = ctypes.WinDLL("KtmW32", use_last_error=True)
    create = manager.CreateTransaction
    create.argtypes = (w.HANDLE, w.HANDLE, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.LPCWSTR)
    create.restype = w.HANDLE
    commit = manager.CommitTransaction
    commit.argtypes = (w.HANDLE,)
    commit.restype = w.BOOL
    handle = create(None, None, 0, 0, 0, 0, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield FileTransaction(handle, commit)
    finally:
        _winapi.CloseHandle(handle)
