"""Принадлежность промежуточной записи в момент смены имени журнала Windows."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from frame_sorter import io_utils
from frame_sorter.exceptions import TransactionError
from frame_sorter.windows_files import mark_for_deletion, rename_prepared, windows_file


def _receipt(path: Path) -> Path:
    return path.with_name(f".{path.name}.transfer")


def _identity(descriptor: int) -> list[int]:
    info = os.fstat(descriptor)
    return [info.st_dev, info.st_ino]


def _fingerprint(descriptor: int) -> dict[str, Any]:
    with os.fdopen(descriptor, "rb", closefd=False) as stream:
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"identity": _identity(descriptor), "sha256": digest}


def install(descriptor: int | None, temporary: Path, path: Path) -> None:
    """Сначала фиксирует обе стороны переноса, пока временная запись удаляется при закрытии."""
    if descriptor is None:
        io_utils.install_prepared(descriptor, temporary, path)
        return
    with windows_file(_receipt(path), delete=True, exclusive_create=True) as receipt:
        with windows_file(path) as previous:
            record = {
                "receipt": _identity(receipt),
                "previous": _fingerprint(previous),
                "stage": _fingerprint(descriptor),
                "name": temporary.name,
            }
        with os.fdopen(receipt, "wb", closefd=False) as stream:
            stream.write(json.dumps(record).encode("utf-8"))
            stream.flush()
            os.fsync(receipt)
        mark_for_deletion(receipt, delete=False)
        try:
            io_utils.install_prepared(descriptor, temporary, path)
        finally:
            mark_for_deletion(receipt)


def _read_receipt(descriptor: int, path: Path) -> dict[str, Any]:
    with os.fdopen(descriptor, "rb", closefd=False) as stream:
        record = json.load(stream)
    pattern = rf"\.{re.escape(path.name)}\.[0-9a-f]{{32}}\.tmp"
    if (
        not isinstance(record, dict)
        or record.get("receipt") != _identity(descriptor)
        or not isinstance(record.get("name"), str)
        or not re.fullmatch(pattern, record["name"])
    ):
        raise TransactionError("Не удалось подтвердить регистрацию переноса журнала.")
    return record


def _finish_transfer(path: Path, record: dict[str, Any]) -> bool:
    with windows_file(path) as installed:
        current = _fingerprint(installed)
    if current == record.get("stage"):
        # Перенос состоялся. Прежнее имя уже мог занять другой файл.
        return False
    if current != record.get("previous"):
        raise TransactionError("Журнал изменился после подготовки переноса.")
    temporary = path.with_name(record["name"])
    try:
        temporary.lstat()
    except FileNotFoundError:
        # Остановка до снятия автоматического удаления сохранила прежнюю фазу.
        return False
    with windows_file(temporary, delete=True) as stage:
        if _fingerprint(stage) != record.get("stage"):
            raise TransactionError("Временная запись фазы журнала изменилась.")
        # В подготовленную фазу уже могли попасть идентификаторы частей отмены.
        rename_prepared(stage, path, replace=True)
    return True


def registration_present(path: Path) -> bool:
    """Учитывает и чужую запись, в том числе ссылку без цели."""
    try:
        _receipt(path).lstat()
    except FileNotFoundError:
        return False
    return True


def resume(path: Path) -> bool:
    """Завершает только зарегистрированный перенос под блокировкой каталога."""
    if os.name != "nt":
        return False
    try:
        if not registration_present(path):
            return False
        with windows_file(_receipt(path), delete=True) as descriptor:
            changed = _finish_transfer(path, _read_receipt(descriptor, path))
            mark_for_deletion(descriptor)
            return changed
    except (OSError, ValueError, RecursionError) as exc:
        raise TransactionError(f"Не удалось восстановить перенос журнала: {exc}") from exc
