"""Проверка CSV и транзакционное переименование исходных кадров."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import mmap
import ntpath
import os
import re
import stat
import uuid
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterator, NoReturn

from filelock import FileLock, Timeout

from frame_sorter import journal_transfer
from frame_sorter.analysis import ALGORITHM_VERSION, sort_plan_id
from frame_sorter.exceptions import TransactionError, ValidationError
from frame_sorter.io_utils import (
    STATE_DIRECTORY_NAME,
    SUPPORTED_EXTENSIONS,
    UNDO_VERSION,
    PlanExpectation,
    atomic_write_json,
    atomic_write_text,
    completed_transactions,
    confirm_history,
    confirm_sequence,
    expand_user_path,
    file_sha256,
    protected_frame_hashes,
    protected_frames,
    frame_snapshot,
    metadata_path_for,
    natural_name_key,
    read_artifact_json,
    safe_jpeg_name,
    snapshot_digest,
    transaction_journals,
    validate_frames_directory,
    watch_jpegs,
)
from frame_sorter.models import AnalysisSettings, FrameSequence, RenamePreview, RenameResult
from frame_sorter.windows_files import (
    file_access_boundary_ns,
    mark_for_deletion,
    read_lock,
    publish_verified_journal,
    watch_directory,
    watch_files,
    windows_file,
)

ProgressCallback = Callable[[dict[str, Any]], None]
LOCK_FILE_NAME = ".frame-sort.lock"
UNDO_NAMING_MODE = "undo-original-names"
ROLLBACK_PHASES = frozenset(
    {
        "prepared",
        "phase1",
        "phase2",
        "verifying",
        "completed",
        "rollback_targets",
        "rollback_sources",
    }
)
TARGET_ROLLBACK_PHASES = frozenset(
    {"phase2", "verifying", "completed", "rollback_targets"}
)


CaptureFrames = Callable[[FrameSequence, dict[str, str]], None]


@contextmanager
def _watch_plan(folder: Path, hold: ExitStack | None = None) -> Iterator[None]:
    """Выявляет и замену с возвратом исходного содержимого до конца строгой проверки."""
    state = folder / STATE_DIRECTORY_NAME
    with ExitStack() as watches:
        try:
            frames = watches.enter_context(watch_jpegs(folder, include_history=True))
            history = watches.enter_context(watch_directory(state)) if state.is_dir() else None
            protected = _protect_history(folder, hold if hold is not None else watches)
        except OSError as exc:
            raise ValidationError(f"Не удалось установить наблюдение при проверке плана: {exc}") from exc
        # Проверяем состав повторно под защитой всех открытых записей.
        if os.name == "nt" and protected != {p.name for p in transaction_journals(folder)}:
            raise ValidationError("Перед проверкой изменилась история переименований.")
        try:
            yield
        except PermissionError as exc:
            raise ValidationError(f"При проверке недоступны кадры, план или история переименований: {exc}") from exc
        if (history and history()) or frames():
            raise ValidationError("Во время проверки изменились JPEG или история переименований.")


def _check_history_access(journal: Path, boundary: int) -> None:
    """Закрытие отображения до блокировки может не изменить время записи."""
    info = journal.lstat()
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValidationError("Нельзя защитить файл истории по ссылке. Верните обычный журнал.")
    if info.st_atime_ns >= boundary:
        raise ValidationError("При открытии истории обнаружено обращение к журналу.")
    # На томе без сигнала доступа прежние байты не доказывают отсутствие записи.
    with journal.open("rb") as stream:
        stream.read(1)
    if journal.stat().st_atime_ns < boundary:
        raise ValidationError("Не удалось подтвердить время доступа к истории.")


def _protect_history(folder: Path, locks: ExitStack) -> set[str]:
    if os.name != "nt":
        return set()
    try:
        boundary = file_access_boundary_ns()
        journals = transaction_journals(folder)
        for journal in journals:
            locks.enter_context(read_lock(journal))
            _check_history_access(journal, boundary)
        return {p.name for p in journals}
    except OSError as exc:
        raise ValidationError(f"Недоступна история переименований при проверке плана: {exc}") from exc


def preview_rename(
    folder: str | Path, csv_path: str | Path, *, expected: PlanExpectation | None = None,
    capture: CaptureFrames | None = None,
) -> RenamePreview:
    """Полностью проверяет план без изменения исходных файлов."""
    root = _resolve_folder(folder)
    with _watch_plan(root):
        sequence, plan, metadata = _validated_plan(root, csv_path, expected, preview=True)
        if capture is not None:
            capture(sequence, {item["name"]: item["sha256"] for item in metadata["snapshot"]})
    changes = [(source, target) for source, target in plan if source != target]
    return RenamePreview(
        folder=sequence.folder,
        csv_path=_resolve_csv(csv_path),
        plan_id=str(metadata["plan_id"]),
        frame_count=len(plan),
        rename_count=len(changes),
        first_changes=tuple(changes[:10]),
    )


def apply_rename(
    folder: str | Path,
    csv_path: str | Path,
    *,
    emit_event: ProgressCallback | None = None,
    expected: PlanExpectation | None = None,
) -> RenameResult:
    """Применяет проверенный план в две фазы с журналом и откатом."""
    root = _resolve_folder(folder)
    lock = FileLock(str(root / LOCK_FILE_NAME), timeout=0)
    try:
        with lock:
            return _apply_locked(root, csv_path, emit_event=emit_event, expected=expected)
    except Timeout as exc:
        raise TransactionError(f"Каталог уже переименовывается другим процессом: {root}") from exc


def recover_transaction(folder: str | Path, journal_path: str | Path | None = None) -> Path:
    """Проверяемо откатывает последнюю незавершённую транзакцию."""
    root = _resolve_folder(folder)
    selected = expand_user_path(journal_path) if journal_path is not None else None
    lock = FileLock(str(root / LOCK_FILE_NAME), timeout=0)
    try:
        with lock:
            journal = _find_recovery_journal(root, selected)
            data, entries = _recovery_data(root, journal)
            if journal_transfer.resume(journal):
                data, entries = _recovery_data(root, journal)
            _rollback_transaction(root, journal, data, entries, data["status"], recovered=True)
            return journal
    except Timeout as exc:
        raise TransactionError(f"Каталог уже занят другим процессом: {root}") from exc


def _recovery_data(root: Path, journal: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data = _read_json(journal)
    status = data.get("status")
    if status in ("completed", "rolled_back"):
        raise TransactionError(f"Транзакция уже завершена: {journal}")
    _validate_rollback_phase(status)
    if journal.name != f"transaction-{data.get('transaction_id')}.json":
        raise TransactionError("Идентификатор транзакции не соответствует журналу.")
    return data, _journal_entries(root, data)


def _apply_locked(
    folder: Path,
    csv_path: str | Path,
    *,
    emit_event: ProgressCallback | None,
    expected: PlanExpectation | None,
) -> RenameResult:
    with ExitStack() as history_locks:
        with _watch_plan(folder, history_locks):
            sequence, plan, metadata = _validated_plan(folder, csv_path, expected)
            changes = [(source, target) for source, target in plan if source != target]
            transaction_id = uuid.uuid4().hex
            journal_path, journal, entries = _prepare_transaction(
                folder,
                sequence,
                changes,
                metadata,
                csv_path,
                transaction_id,
            )
        try:
            atomic_write_json(journal_path, journal, before_replace=partial(confirm_history, sequence))
            history_locks.close()
            undo_csv = _execute_transaction(
                folder,
                sequence,
                plan,
                metadata,
                journal_path,
                journal,
                entries,
                emit_event,
            )
        except KeyboardInterrupt as exc:
            _rollback_after_failure(folder, journal_path, journal, exc)
            raise
        except Exception as exc:
            rollback_error = _rollback_after_failure(folder, journal_path, journal, exc)
            _raise_apply_failure(exc, rollback_error, journal_path)
    _emit(
        emit_event,
        phase="completed",
        processed=len(entries),
        total=len(entries),
        undo_csv_path=str(undo_csv),
        message=f"Переименование завершено. Обратный CSV: {undo_csv}",
    )
    return RenameResult(
        folder=folder,
        transaction_id=transaction_id,
        renamed_count=len(entries),
        journal_path=journal_path,
        undo_csv_path=undo_csv,
    )


def _prepare_transaction(
    folder: Path,
    sequence: FrameSequence,
    changes: list[tuple[str, str]],
    metadata: dict[str, Any],
    csv_path: str | Path,
    transaction_id: str,
) -> tuple[Path, dict[str, Any], list[dict[str, Any]]]:
    state_dir = folder / STATE_DIRECTORY_NAME
    journal_path = state_dir / f"transaction-{transaction_id}.json"
    sizes = {frame.name: frame.size for frame in sequence.frames}
    hashes = {
        str(item["name"]): str(item["sha256"])
        for item in metadata["snapshot"]
    }
    entries = [
        {
            "source": source,
            "temporary": f".frame-sort-{transaction_id}-{position:08d}.tmp",
            "target": target,
            "size": sizes[source],
            "sha256": hashes[source],
        }
        for position, (source, target) in enumerate(changes)
    ]
    _ensure_temporary_names_available(folder, entries)
    journal: dict[str, Any] = {
        "schema_version": 2,
        "transaction_id": transaction_id,
        "generation": sequence.transaction_generation + 1,
        "status": "prepared",
        "folder": str(folder),
        "kind": "undo" if metadata["naming_mode"] == UNDO_NAMING_MODE else "sort",
        "entry_count": len(entries),
        "entries_sha256": snapshot_digest(entries),
        "plan_id": metadata["plan_id"],
        "csv_path": str(_resolve_csv(csv_path)),
        "entries": entries,
    }
    return journal_path, journal, entries


def _ensure_temporary_names_available(
    folder: Path, entries: list[dict[str, Any]]
) -> None:
    for entry in entries:
        temporary = folder / str(entry["temporary"])
        if temporary.exists():
            raise TransactionError(f"Временное имя уже занято: {temporary}")


def _execute_transaction(
    folder: Path,
    sequence: FrameSequence,
    plan: list[tuple[str, str]],
    metadata: dict[str, Any],
    journal_path: Path,
    journal: dict[str, Any],
    entries: list[dict[str, Any]],
    emit_event: ProgressCallback | None,
) -> Path:
    _run_rename_phase(
        folder,
        journal_path,
        journal,
        entries,
        phase="phase1",
        source_key="source",
        target_key="temporary",
        emit_event=emit_event,
    )
    _run_rename_phase(
        folder,
        journal_path,
        journal,
        entries,
        phase="phase2",
        source_key="temporary",
        target_key="target",
        emit_event=emit_event,
    )
    _start_phase(journal_path, journal, "verifying")
    _ensure_temporary_names_available(folder, entries)
    return _publish_undo_pair(sequence, plan, metadata["snapshot"], journal_path, journal)


def _publish_undo_pair(
    sequence: FrameSequence,
    plan: list[tuple[str, str]],
    original_snapshot: list[dict[str, Any]],
    journal_path: Path,
    journal: dict[str, Any],
) -> Path:
    """Удерживает проверенные JPEG и обратную пару до записи завершённого журнала."""
    def prepare_undo_file(temporary: Path, destination: Path) -> None:
        # После аварийной остановки до регистрации имя известно, но удалять файл ещё нельзя.
        journal.setdefault("undo_stages", {})[destination.name] = temporary.name
        atomic_write_json(journal_path, journal, publish=journal_transfer.install)

    def record_undo_file(temporary: Path, destination: Path, descriptor: int) -> None:
        owned = journal.setdefault("undo_files", {})
        if temporary.name in owned:
            return
        identity = _file_identity(descriptor)
        owned[temporary.name] = identity
        if _file_identity(temporary) != identity:
            raise TransactionError("Временный файл обратного плана подменён.")
        owned[destination.name] = identity
        atomic_write_json(journal_path, journal, publish=journal_transfer.install)

    def verify_undo_file(path: Path, text: str) -> None:
        if os.name == "nt":
            locks.enter_context(read_lock(path))
        if _file_identity(path) != journal["undo_files"][path.name]:
            raise TransactionError(f"Файл обратного плана подменён: {path.name}")
        if file_sha256(path) != hashlib.sha256(text.encode("utf-8")).hexdigest():
            raise TransactionError(f"Содержимое обратного плана изменилось: {path.name}")

    with ExitStack() as locks, watch_jpegs(sequence.folder) as changed:
        snapshot = _verify_targets(sequence.folder, plan, original_snapshot, locks)
        undo_csv, undo_plan_id = _write_undo_plan(
            sequence,
            plan,
            snapshot,
            transaction_id=journal["transaction_id"],
            folder=sequence.folder,
            on_stage=record_undo_file,
            on_prepare=prepare_undo_file,
            on_publish=verify_undo_file,
        )
        journal["undo_csv_path"] = str(undo_csv)
        journal["undo_plan_id"] = undo_plan_id
        _complete_verified(sequence.folder, snapshot, journal_path, journal, changed)
    return undo_csv


def _complete_verified(
    folder: Path, snapshot: list[dict[str, int | str]], path: Path, journal: dict[str, Any],
    changed: Callable[[], bool],
) -> None:
    """Устанавливает журнал с восстанавливаемой фазой вплоть до проверки по месту."""
    def commit(ready: int, temporary: Path, target: Path) -> None:
        offset = _stage_completion(ready, temporary, target, journal)
        publish_verified_journal(ready, target)
        _confirm_installed_journal(ready, offset, folder, snapshot, changed)

    completed = {**journal, "status": "completed"}
    if os.name == "nt":
        atomic_write_json(path, {**completed, "confirmation_pending": 1}, publish_locked=commit)
    else:
        atomic_write_json(path, completed, before_replace=partial(_check_target_metadata, folder, snapshot))
    journal["status"] = "completed"


def _stage_completion(ready: int, temporary: Path, target: Path, journal: dict[str, Any]) -> int:
    """Сохраняет владельца до снятия признака удаления, обе записи остаются восстанавливаемыми."""

    # Оба значения одинаковой длины. Меняем только поле верхнего уровня, сохраняя
    # остальной JSON и возможность прочитать verifying при остановке после переноса.
    pending = {**journal, "confirmation_pending": 1}
    expected = (json.dumps(pending, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    prefix = b'\n  "status": "'
    offset = expected.index(prefix) + len(prefix)
    with mmap.mmap(ready, 0) as data:
        if data[offset:offset + 9] != b"completed":
            raise TransactionError("Неверный статус подготовленного журнала.")
        data[offset:offset + 9] = b"verifying"
        if data[:] != expected:
            raise TransactionError("Содержимое подготовленного журнала изменилось.")
        data.flush()
    os.fsync(ready)
    journal["completion_stage"] = {
        "name": temporary.name, "identity": _file_identity(ready),
        "sha256": hashlib.sha256(expected).hexdigest(),
    }
    atomic_write_json(target, journal, publish=journal_transfer.install)
    return offset


def _confirm_installed_journal(
    ready: int, offset: int, folder: Path, snapshot: list[dict[str, int | str]],
    changed: Callable[[], bool],
) -> None:
    """Читатели не могут открыть запись до завершения проверки и сброса данных."""
    def confirm_snapshot() -> None:
        if changed():
            raise TransactionError("Изменились метаданные JPEG при завершении транзакции.")

    with mmap.mmap(ready, 0) as data:
        _check_target_metadata(folder, snapshot)
        confirm_snapshot()
        # До последней сверки на диске и в отображении остаётся verifying.
        os.fsync(ready)
        confirm_snapshot()
        _confirm_status(ready, data, offset, b"completed", confirm_snapshot)


def _run_rename_phase(
    folder: Path,
    journal_path: Path,
    journal: dict[str, Any],
    entries: list[dict[str, Any]],
    *,
    phase: str,
    source_key: str,
    target_key: str,
    emit_event: ProgressCallback | None,
) -> None:
    _start_phase(journal_path, journal, phase)
    _emit(emit_event, phase=phase, processed=0, total=len(entries))
    for index, entry in enumerate(entries, start=1):
        _replace(folder / str(entry[source_key]), folder / str(entry[target_key]))
        if index % 128 == 0 or index == len(entries):
            _emit(emit_event, phase=phase, processed=index, total=len(entries))


def _start_phase(path: Path, journal: dict[str, Any], phase: str) -> None:
    journal["original_phase"] = phase
    _set_status(path, journal, phase)


def _rollback_after_failure(
    folder: Path,
    journal_path: Path,
    journal: dict[str, Any],
    error: BaseException,
) -> Exception | None:
    if journal["status"] == "prepared" and not journal_path.exists():
        return None
    journal["error"] = str(error)
    try:
        _rollback_transaction(
            folder,
            journal_path,
            journal,
            _journal_entries(folder, journal),
            str(journal.get("status", "prepared")),
        )
    except Exception as rollback_error:
        journal["rollback_error"] = str(rollback_error)
        _write_journal_best_effort(journal_path, journal)
        return rollback_error
    return None


def _write_journal_best_effort(path: Path, journal: dict[str, Any]) -> None:
    try:
        atomic_write_json(path, journal, publish=journal_transfer.install)
    except Exception:
        return


def _raise_apply_failure(
    error: Exception,
    rollback_error: Exception | None,
    journal_path: Path,
) -> NoReturn:
    if rollback_error is not None:
        raise TransactionError(
            "Переименование и автоматический откат завершились ошибкой. "
            f"Сохранён журнал восстановления: {journal_path}. "
            f"Ошибка отката: {rollback_error}"
        ) from error
    raise TransactionError(
        f"Переименование отменено, исходные имена восстановлены: {error}"
    ) from error


def _validated_plan(
    folder: str | Path, csv_path: str | Path, expected: PlanExpectation | None, *, preview: bool = False
) -> tuple[FrameSequence, list[tuple[str, str]], dict[str, Any]]:
    sequence = validate_frames_directory(folder)
    plan_path = _resolve_csv(csv_path)
    if expected is not None and (
        str(plan_path.parent) != str(sequence.folder) or metadata_path_for(plan_path).is_symlink()
    ):
        raise ValidationError("Для веб-операции нужна местная пара плана.")
    try:
        csv_bytes = plan_path.read_bytes()
    except OSError as exc:
        raise ValidationError(f"Не удалось прочитать CSV {plan_path}: {exc}") from exc
    with protected_frames(sequence):
        metadata = _validated_metadata(sequence, plan_path, csv_bytes)
        target_names = _validated_target_names(metadata, len(sequence.frames))
        plan = _validated_csv_plan(sequence, csv_bytes, target_names)
        kind = "undo" if metadata["naming_mode"] == UNDO_NAMING_MODE else "sort"
        if expected is not None and expected.kind != kind:
            raise ValidationError("Вид плана не соответствует подтверждённой операции.")
        if kind == "undo":
            _check_undo_history(sequence, plan_path, expected, metadata, plan, preview)
        else:
            if tuple(target_names) != sequence.target_names:
                raise ValidationError("Итоговые имена не соответствуют порядку сортировки. Выполните новый анализ.")
            _check_sort_identity(metadata, [source for source, _ in plan])
        confirm_sequence(sequence)
    return sequence, plan, metadata


def check_sort_candidate(path: Path, metadata: dict[str, Any]) -> None:
    """Проверяет привязку повторного анализа по местной паре без чтения JPEG."""
    csv_bytes = path.read_bytes()
    snapshot = metadata.get("snapshot")
    if (
        not metadata.get("plan_id")
        or metadata.get("algorithm_version") != ALGORITHM_VERSION
        or metadata.get("settings") != AnalysisSettings().to_dict()
        or metadata.get("folder") != str(path.parent)
        or not isinstance(snapshot, list)
        or metadata.get("snapshot_sha256") != snapshot_digest(snapshot)
        or metadata.get("csv_sha256") != hashlib.sha256(csv_bytes).hexdigest()
    ):
        raise ValidationError("Не подтверждена связь плана с повторным анализом.")
    rows = sorted(_read_csv_rows(csv_bytes))
    _check_sort_identity(metadata, [source for _, source in rows])


def _check_sort_identity(metadata: dict[str, Any], sources: list[str]) -> None:
    try:
        indices = {item["name"]: i for i, item in enumerate(metadata["snapshot"])}
        order = [indices[source] for source in sources]
        plan_id = sort_plan_id(
            AnalysisSettings(), metadata["snapshot_sha256"], order, metadata["base_transaction_id"]
        )
    except (KeyError, TypeError, UnicodeError) as exc:
        raise ValidationError("Неполные данные плана. Выполните новый анализ.") from exc
    if plan_id != metadata["plan_id"]:
        raise ValidationError("Идентификатор плана не совпадает. Выполните новый анализ.")


def _check_undo_history(
    sequence: FrameSequence,
    path: Path,
    expected: PlanExpectation | None,
    metadata: dict[str, Any],
    plan: list[tuple[str, str]],
    preview: bool,
) -> None:
    """Проверяет переносимую пару, для веб-запроса также сверяет выбранный путь и поколение."""
    transaction_id = sequence.base_transaction_id
    root = sequence.folder
    local_path = root / f"frame-sort-undo-{transaction_id}.csv"
    if not transaction_id or (
        expected is not None and (expected.transaction_id != transaction_id or path != local_path)
    ):
        raise ValidationError("После выбора обратного плана история переименований изменилась.")
    journal = _read_json(root / STATE_DIRECTORY_NAME / f"transaction-{transaction_id}.json")
    if (
        journal.get("status") != "completed"
        or journal.get("transaction_id") != transaction_id
        or journal.get("folder") != str(root)
        or journal.get("undo_csv_path") != str(local_path)
    ):
        raise ValidationError("Журнал не подтверждает последнюю транзакцию.")
    _check_undo_binding(journal, metadata, plan)
    kind = transaction_kind(root, journal, verified_metadata=metadata)
    if kind != "sort" and not (kind == "undo" and preview and expected is None):
        raise ValidationError("Журнал не подтверждает последнюю сортировку. Выполните новый анализ.")


def transaction_kind(
    folder: Path, data: dict[str, Any], *, verified_metadata: dict[str, Any] | None = None
) -> str | None:
    """Сверяет заявленный вид с историей и восстанавливает его для прежних журналов."""
    kind = data.get("kind")
    if kind == "undo":
        return kind
    plan_id = data.get("plan_id")
    if not isinstance(plan_id, str) or not plan_id:
        return None
    confirmed = _kind_from_history(folder, data, plan_id, verified_metadata)
    return confirmed if kind is None or kind == confirmed else None


def _kind_from_history(
    folder: Path, journal: dict[str, Any], plan_id: str, verified_metadata: dict[str, Any] | None
) -> str | None:
    """Сопоставляет удалённый или внешний входной план с прежними обратными парами."""
    latest = None
    for revision, previous in completed_transactions(folder):
        if revision.transaction_id == journal["transaction_id"]:
            continue
        if latest is None or revision.order_key > latest.order_key:
            latest = revision
        undo_id = _previous_undo_id(folder, previous)
        if undo_id == plan_id:
            return "undo"
    generation = latest.generation + 1 if latest else 1
    # Перенесённая пара прошлых поколений может отсутствовать. Доказательство сортировки
    # связывает текущие переносы и снимок с идентификатором предыдущего поколения.
    if journal.get("generation", generation) != generation:
        return None
    base_id = latest.transaction_id if latest else None
    metadata = verified_metadata or _verified_undo_metadata(folder, journal)
    return "sort" if _matches_original_sort(metadata, journal, base_id) else None


def _previous_undo_id(folder: Path, journal: dict[str, Any]) -> str | None:
    value = journal.get("undo_plan_id")
    if value is None:
        value = _verified_undo_metadata(folder, journal).get("plan_id")
    return value if isinstance(value, str) else None


def _matches_original_sort(
    metadata: dict[str, Any], journal: dict[str, Any], base_id: str | None
) -> bool:
    """Восстанавливает входной снимок и порядок сортировки по проверенной обратной паре."""
    if not metadata:
        return False
    sources = {item["target"]: item["source"] for item in journal["entries"]}
    original = {}
    try:
        for item in metadata["snapshot"]:
            name = sources.get(item["name"], item["name"])
            original[name] = {**item, "name": name}
        indices = {name: i for i, name in enumerate(metadata["target_names"])}
        order = [indices[name] for name in original]
        digest = snapshot_digest(original[name] for name in indices)
    except (KeyError, TypeError, UnicodeError):
        return False
    expected = sort_plan_id(AnalysisSettings(), digest, order, base_id)
    return journal["plan_id"] == expected


def _verified_undo_metadata(folder: Path, journal: dict[str, Any]) -> dict[str, Any]:
    """Учитывает только обратную пару, которую подтверждает её собственный журнал."""
    path = folder / f"frame-sort-undo-{journal['transaction_id']}.csv"
    if journal.get("folder") != str(folder) or journal.get("undo_csv_path") != str(path):
        return {}
    metadata = _local_plan_metadata(path)
    try:
        snapshot = metadata.get("snapshot")
        if (
            metadata.get("folder") != str(folder)
            or metadata.get("schema_version") != 1
            or not isinstance(snapshot, list)
            or metadata.get("frame_count") != len(snapshot)
            or metadata.get("snapshot_sha256") != snapshot_digest(snapshot)
        ):
            return {}
        check_undo_candidate(path, journal, metadata)
    except (ValidationError, OSError, UnicodeError):
        return {}
    return metadata


def _local_plan_metadata(path: Path) -> dict[str, Any]:
    metadata = metadata_path_for(path)
    if path.is_symlink() or not path.is_file() or metadata.is_symlink() or not metadata.is_file():
        return {}
    try:
        return _read_json(metadata)
    except ValidationError:
        return {}


def check_undo_candidate(path: Path, journal: dict[str, Any], metadata: dict[str, Any]) -> None:
    """Проверяет связь местной пары с сортировкой без обращения к JPEG."""
    csv_bytes = path.read_bytes()
    if (
        metadata.get("algorithm_version") != UNDO_VERSION
        or metadata.get("naming_mode") != UNDO_NAMING_MODE
        or metadata.get("settings") != {"kind": "undo"}
        or "base_transaction_id" in metadata
        or metadata.get("csv_sha256") != hashlib.sha256(csv_bytes).hexdigest()
    ):
        raise ValidationError("Не подтверждён вид обратного плана или изменён CSV.")
    rows = sorted(_read_csv_rows(csv_bytes), key=lambda row: row[0])
    targets = _validated_target_names(metadata, len(rows))
    if any(position != index for index, (position, _) in enumerate(rows)):
        raise ValidationError("Нарушен порядок строк обратного CSV.")
    _check_undo_binding(journal, metadata, [(name, targets[i]) for i, name in rows])


def _check_undo_binding(
    journal: dict[str, Any], metadata: dict[str, Any], plan: list[tuple[str, str]]
) -> None:
    digest = metadata.get("snapshot_sha256")
    rows = [(index, source) for index, (source, _) in enumerate(plan)]
    if not isinstance(digest, str) or not digest:
        raise ValidationError("Нет отпечатка снимка обратного плана.")
    plan_id = _undo_plan_id(journal["transaction_id"], digest, rows)
    if metadata.get("plan_id") != plan_id or (
        ("kind" in journal or "undo_plan_id" in journal) and journal.get("undo_plan_id") != plan_id
    ):
        raise ValidationError("Обратный план не соответствует выбранной сортировке.")
    entries = journal.get("entries")
    reverse = {source: target for source, target in plan if source != target}
    if (
        not isinstance(entries, list)
        or len(entries) != len(reverse)
        or journal.get("entry_count", len(entries)) != len(entries)
    ):
        raise ValidationError("Число обратных переносов не совпадает с журналом.")
    if journal.get("schema_version") == 2 and journal.get("entries_sha256") != snapshot_digest(entries):
        raise ValidationError("Контрольная сумма переносов не совпадает с журналом.")
    _check_reverse_entries(entries, reverse, metadata.get("snapshot"))


def _check_reverse_entries(
    entries: list[Any], reverse: dict[str, str], snapshot: Any
) -> None:
    """Связывает каждое перемещение с содержимым JPEG под итоговым именем."""
    if not isinstance(snapshot, list):
        raise ValidationError("Отсутствует снимок обратного плана.")
    try:
        files = {item["name"]: item for item in snapshot}
        for entry in entries:
            target = entry["target"]
            if reverse.pop(target) != entry["source"]:
                raise ValidationError("Восстанавливаемые имена не соответствуют журналу сортировки.")
            _check_file_fingerprint(entry)
            frame = files[target]
            if entry["size"] != frame["size"] or entry["sha256"] != frame["sha256"]:
                raise ValidationError("Запись журнала не соответствует снимку обратного плана.")
    except (KeyError, TypeError, TransactionError) as exc:
        raise ValidationError("Повреждена запись журнала или снимок обратного плана.") from exc


def _validated_metadata(
    sequence: FrameSequence, plan_path: Path, csv_bytes: bytes
) -> dict[str, Any]:
    metadata_path = metadata_path_for(plan_path)
    if not metadata_path.is_file():
        raise ValidationError(f"Не найдены метаданные плана: {metadata_path}")
    metadata = _read_json(metadata_path)
    if metadata.get("schema_version") != 1:
        raise ValidationError("Версия метаданных плана не поддерживается.")
    _validate_plan_kind(sequence, metadata)
    if not isinstance(metadata.get("plan_id"), str) or not metadata["plan_id"]:
        raise ValidationError("Метаданные не содержат корректный plan_id.")
    if metadata.get("folder") != str(sequence.folder):
        raise ValidationError("CSV был создан для другого каталога.")
    if metadata.get("csv_sha256") != hashlib.sha256(csv_bytes).hexdigest():
        raise ValidationError("CSV изменился после анализа; создайте новый план.")
    current_snapshot = frame_snapshot(sequence, protected_frame_hashes(sequence))
    if metadata.get("snapshot_sha256") != snapshot_digest(current_snapshot):
        raise ValidationError("Каталог кадров изменился после создания CSV.")
    if metadata.get("snapshot") != current_snapshot:
        raise ValidationError("Снимок каталога не совпадает с метаданными CSV.")
    if metadata.get("frame_count") != len(sequence.frames):
        raise ValidationError("Число кадров не совпадает с метаданными CSV.")
    return metadata


def _validate_plan_kind(sequence: FrameSequence, metadata: dict[str, Any]) -> None:
    """Сверяет вид плана с версией и привязкой к истории до подготовки транзакции."""
    mode = metadata.get("naming_mode")
    version = metadata.get("algorithm_version")
    settings = metadata.get("settings")
    if mode == UNDO_NAMING_MODE:
        if (
            version != UNDO_VERSION
            or settings != {"kind": "undo"}
            or "base_transaction_id" in metadata
        ):
            raise ValidationError("Метаданные обратного плана противоречат его виду.")
        return

    if (
        mode != sequence.naming_mode
        or version != ALGORITHM_VERSION
        or settings != AnalysisSettings().to_dict()
    ):
        raise ValidationError("Неверная версия, вид или параметры плана сортировки. Выполните новый анализ.")
    if (
        "base_transaction_id" not in metadata
        or metadata["base_transaction_id"] != sequence.base_transaction_id
    ):
        raise ValidationError("План не соответствует истории переименований. Выполните новый анализ.")


def _validated_target_names(
    metadata: dict[str, Any], frame_count: int
) -> list[str]:
    target_names = metadata.get("target_names")
    if not isinstance(target_names, list) or len(target_names) != frame_count:
        raise ValidationError("Метаданные не содержат полный список итоговых имён.")
    if not all(map(safe_jpeg_name, target_names)):
        raise ValidationError("Метаданные содержат небезопасное итоговое имя.")
    if len({name.casefold() for name in target_names}) != len(target_names):
        raise ValidationError("Итоговые имена должны быть уникальны без учёта регистра.")
    return target_names


def _validated_csv_plan(
    sequence: FrameSequence,
    csv_bytes: bytes,
    target_names: list[str],
) -> list[tuple[str, str]]:
    rows = _read_csv_rows(csv_bytes)
    expected_positions = set(range(len(sequence.frames)))
    positions = {position for position, _name in rows}
    if positions != expected_positions or len(rows) != len(sequence.frames):
        raise ValidationError("Позиции CSV должны идти от 0 без пропусков и повторов.")
    source_names = [name for _position, name in rows]
    if len(set(source_names)) != len(source_names):
        raise ValidationError("Каждый исходный файл должен встречаться в CSV один раз.")
    current_names = {frame.name for frame in sequence.frames}
    if set(source_names) != current_names:
        raise ValidationError("Набор исходных имён CSV не совпадает с каталогом.")
    ordered_rows = sorted(rows, key=lambda item: item[0])
    plan = [(source, target_names[position]) for position, source in ordered_rows]
    targets = [target for _source, target in plan]
    if len({target.casefold() for target in targets}) != len(targets):
        raise ValidationError("Итоговые имена не образуют безопасную биекцию каталога.")
    _ensure_targets_available(sequence.folder, current_names, targets)
    return plan


def _ensure_targets_available(
    folder: Path, current_names: set[str], targets: list[str]
) -> None:
    source_keys = {name.casefold() for name in current_names}
    for target in targets:
        target_path = folder / target
        if target_path.exists() and target.casefold() not in source_keys:
            raise ValidationError(f"Итоговое имя уже занято чужим файлом: {target}")


def _read_csv_rows(csv_bytes: bytes) -> list[tuple[int, str]]:
    try:
        with io.StringIO(csv_bytes.decode("utf-8"), newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            if reader.fieldnames != ["position", "source_filename"]:
                raise ValidationError(
                    "CSV должен содержать только position,source_filename."
                )
            rows: list[tuple[int, str]] = []
            for number, row in enumerate(reader, start=2):
                try:
                    position = int(row["position"])
                except (TypeError, ValueError) as exc:
                    raise ValidationError(
                        f"Некорректная позиция CSV в строке {number}."
                    ) from exc
                name = row["source_filename"]
                if None in row:
                    raise ValidationError(
                        f"Лишнее поле CSV в строке {number}."
                    )
                if not name or Path(name).name != name or name in {".", ".."}:
                    raise ValidationError(
                        f"Некорректное имя файла CSV в строке {number}."
                    )
                rows.append((position, name))
    except UnicodeError as exc:
        raise ValidationError("CSV должен быть UTF-8 без BOM.") from exc
    except csv.Error as exc:
        raise ValidationError(f"Ошибка формата CSV: {exc}") from exc
    return rows


def _write_undo_plan(
    sequence: FrameSequence,
    plan: list[tuple[str, str]],
    current_snapshot: list[dict[str, int | str]],
    *,
    transaction_id: str,
    folder: Path,
    on_stage: Callable[[Path, Path, int], None] | None = None,
    on_prepare: Callable[[Path, Path], None] | None = None,
    on_publish: Callable[[Path, str], None] | None = None,
) -> tuple[Path, str]:
    target_for_source = dict(plan)
    rows = [(frame.index, target_for_source[frame.name]) for frame in sequence.frames]
    undo_csv = folder / f"frame-sort-undo-{transaction_id}.csv"
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(("position", "source_filename"))
    writer.writerows(rows)
    csv_text = output.getvalue()
    atomic_write_text(
        undo_csv, csv_text, on_stage=on_stage, on_prepare=on_prepare, on_publish=on_publish,
    )
    digest = snapshot_digest(current_snapshot)
    plan_id = _undo_plan_id(transaction_id, digest, rows)
    metadata = {
        "schema_version": 1,
        "algorithm_version": UNDO_VERSION,
        "plan_id": plan_id,
        "folder": str(folder),
        "naming_mode": UNDO_NAMING_MODE,
        "target_names": [frame.name for frame in sequence.frames],
        "frame_count": len(sequence.frames),
        "csv_sha256": hashlib.sha256(csv_text.encode("utf-8")).hexdigest(),
        "snapshot_sha256": digest,
        "snapshot": current_snapshot,
        "settings": {"kind": "undo"},
        "summary": {"moved_count": sum(source != target for source, target in plan)},
    }
    atomic_write_json(
        metadata_path_for(undo_csv), metadata,
        on_stage=on_stage, on_prepare=on_prepare, on_publish=on_publish,
    )
    return undo_csv, plan_id


def _undo_plan_id(
    transaction_id: str, snapshot_sha256: str, rows: list[tuple[int, str]]
) -> str:
    payload = {
        "kind": "undo",
        "source_transaction_id": transaction_id,
        "snapshot_sha256": snapshot_sha256,
        "rows": rows,
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _verify_targets(
    folder: Path,
    plan: list[tuple[str, str]],
    snapshot: list[dict[str, Any]],
    locks: ExitStack,
) -> list[dict[str, int | str]]:
    """Сверяет и изменённые, и сохранённые имена до публикации обратной пары."""
    original = {item["name"]: item for item in snapshot}
    expected = {target: original[source] for source, target in plan}
    verified = []
    for name in sorted(expected, key=natural_name_key):
        path = folder / name
        if os.name == "nt":
            locks.enter_context(read_lock(path))
        item = expected[name]
        _verify_journal_file(path, item)
        verified.append({
            "name": name,
            "size": int(item["size"]),
            "mtime_ns": int(item["mtime_ns"]),
            "sha256": item["sha256"],
        })
    _check_target_metadata(folder, verified)
    return verified


def _check_target_metadata(folder: Path, snapshot: list[dict[str, int | str]]) -> None:
    actual = {
        path.name for path in folder.iterdir() if path.suffix.casefold() in SUPPORTED_EXTENSIONS
    }
    if actual != {item["name"] for item in snapshot}:
        raise TransactionError("Набор итоговых JPEG отличается от плана.")
    for item in snapshot:
        path = folder / str(item["name"])
        stat = path.lstat()
        if stat.st_size != item["size"] or stat.st_mtime_ns != item["mtime_ns"]:
            raise TransactionError(f"Изменились метаданные JPEG: {path.name}")


def _rollback_transaction(
    folder: Path,
    journal_path: Path,
    journal: dict[str, Any],
    entries: list[dict[str, Any]],
    phase: str,
    *,
    recovered: bool = False,
) -> None:
    """Идемпотентно откатывает транзакцию с устойчивой границей двух фаз."""
    _validate_rollback_phase(phase)
    if phase in TARGET_ROLLBACK_PHASES:
        _set_status(journal_path, journal, "rollback_targets")
        _restore_targets_to_temporary(entries)
    _set_status(journal_path, journal, "rollback_sources")
    _restore_sources(entries)
    with ExitStack() as restored:
        if os.name == "nt":
            for entry in entries:
                restored.enter_context(read_lock(Path(entry["source_path"])))
        _verify_restored_sources(entries)
        _remove_completion_stage(journal_path, journal)
        _remove_unfinished_undo(folder, journal_path, journal)
        _check_temporary_files(folder, journal["transaction_id"], set())
        result = dict(journal)
        if recovered:
            result["recovered"] = True
        if os.name == "nt":
            publish = partial(_publish_rollback, folder=folder, journal=result)
            atomic_write_json(journal_path, {**result, "confirmation_pending": 1}, publish=publish)
            result["status"] = "rolled_back"
        else:
            _set_status(journal_path, result, "rolled_back")
        journal.update(result)


def _check_restored(folder: Path, path: Path, journal: dict[str, Any]) -> None:
    """Повторная проверка не удаляет файлы, появившиеся после очистки."""
    if journal_transfer.registration_present(path):
        raise TransactionError("Повторно занято имя регистрации переноса журнала.")
    if _journal_stages(path):
        raise TransactionError("Повторно занято имя временного журнала.")
    transaction = journal["transaction_id"]
    _check_temporary_files(folder, transaction, set())
    for suffix in (".csv", ".meta.json"):
        name = f"frame-sort-undo-{transaction}{suffix}"
        if _undo_stage_names(folder, name, journal.get("undo_stages", {}), journal.get("undo_files", {})):
            raise TransactionError(f"Повторно занято временное имя обратного плана: {name}")
        final = folder / name
        if _part_present(final):
            if name not in journal.get("undo_conflicts", {}):
                raise TransactionError(f"Повторно занято имя обратного плана: {name}")
            _clean_final_part(final, journal)


def _journal_stages(path: Path) -> list[Path]:
    pattern = re.compile(rf"\.{re.escape(path.name)}\.[a-z0-9_]+\.tmp", re.IGNORECASE | re.ASCII)
    return [p for p in path.parent.iterdir() if pattern.fullmatch(p.name)]


def _publish_rollback(
    descriptor: int | None, temporary: Path, path: Path, *, folder: Path, journal: dict[str, Any],
) -> None:
    """Остановка до проверки остатков оставляет читаемую фазу восстановления."""
    if descriptor is None:
        raise TransactionError("Для подтверждения отката нужен защищённый журнал.")
    journal_transfer.install(descriptor, temporary, path)
    transaction = journal["transaction_id"].casefold()

    def related(name: str) -> bool:
        return transaction in name.casefold()

    def verify() -> None:
        _check_restored(folder, path, journal)
        if history_changed() or changed():
            raise TransactionError("Во время проверки отката изменились имена файлов транзакции.")

    # Одна подписка охватывает оба каталога. Для вынесенной по ссылке истории нужна и прямая.
    with (
        watch_files(folder, related, names_only=True, subtree=True) as changed,
        watch_files(path.parent, related, names_only=True) as history_changed,
        mmap.mmap(descriptor, 0) as data,
    ):
        pending = b'"rollback_sources"'
        prefix = b'\n  "status": '
        offset = data.find(prefix) + len(prefix)
        if data[offset:offset + len(pending)] != pending:
            raise TransactionError("Неверная фаза подтверждения отката.")
        verify()
        _confirm_status(descriptor, data, offset, b'"rolled_back"'.ljust(len(pending)), verify)


def _confirm_status(
    descriptor: int, data: mmap.mmap, offset: int, status: bytes, verify: Callable[[], None],
) -> None:
    """До завершения обеих проверок прерывание оставляет фазу восстановления."""
    key = b'\n  "confirmation_pending": '
    marker = data.rfind(key)
    if marker < 0 or data[marker + len(key)] != ord("1"):
        raise TransactionError("В журнале нет признака незавершённой записи.")
    target = slice(offset, offset + len(status))
    # Пока идёт хотя бы одна проверка, на диске остаётся сама фаза восстановления.
    # Сброс признака без финального статуса не открывает доступ к каталогу.
    previous = data[target]
    verify()
    try:
        data.flush()
        os.fsync(descriptor)
        verify()
        data[marker + len(key)] = ord("0")
        verify()
        data.flush()
        os.fsync(descriptor)
        verify()
        # Последняя успешная сверка принимает решение под исключительным доступом.
        data[target] = status
        data.flush()
        os.fsync(descriptor)
    except (Exception, KeyboardInterrupt):
        data[target] = previous
        data[marker + len(key)] = ord("1")
        data.flush()
        os.fsync(descriptor)
        raise


def _remove_completion_stage(path: Path, journal: dict[str, Any]) -> None:
    """Чужое, изменённое или незарегистрированное содержимое не удаляем."""
    stage = journal.get("completion_stage")
    try:
        leftovers = _journal_stages(path)
        if not leftovers:
            return
        if not isinstance(stage, dict) or [p.name for p in leftovers] != [stage.get("name")]:
            raise TransactionError("Не подтверждено имя временного журнала.")
        temporary = leftovers[0]
        with windows_file(temporary, delete=True) as descriptor:
            owner = stage.get("identity")
            if not _valid_file_identity(owner) or _file_identity(descriptor) != owner:
                raise TransactionError("Временный журнал подменён.")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest != stage.get("sha256"):
                raise TransactionError("Содержимое временного журнала изменилось.")
            mark_for_deletion(descriptor)
        if _part_present(temporary):
            raise TransactionError("Не удалось удалить временный журнал.")
    except OSError as exc:
        raise TransactionError(f"Не удалось проверить временный журнал: {exc}") from exc


def _file_identity(file: Path | int) -> list[int]:
    stat = os.fstat(file) if isinstance(file, int) else file.lstat()
    return [stat.st_dev, stat.st_ino]


def _remove_unfinished_undo(folder: Path, journal_path: Path, journal: dict[str, Any]) -> None:
    """Удаляет только подтверждённые части пары, включая остатки до регистрации."""
    owned = journal.get("undo_files", {})
    stages = journal.get("undo_stages", {})
    if not isinstance(owned, dict) or not isinstance(stages, dict):
        raise TransactionError("Неверный список файлов обратного плана.")
    stem = f"frame-sort-undo-{journal['transaction_id']}"
    names = (f"{stem}.csv", f"{stem}.meta.json")
    if not stages.keys() <= set(names):
        raise TransactionError("Неизвестное назначение обратного плана.")
    conflicts = journal.get("undo_conflicts", {})
    if not isinstance(conflicts, dict) or not conflicts.keys() <= set(names):
        raise TransactionError("Неверный список конфликтов обратного плана.")
    for name in names:
        final = folder / name
        for stage in _undo_stage_names(folder, name, stages, owned):
            _remove_undo_part(
                folder / stage, owned.get(stage),
                before_delete=partial(_record_conflict, final, journal_path, journal),
            )
        if _part_present(final):
            _clean_final_part(final, journal)


def _record_conflict(final: Path, journal_path: Path, journal: dict[str, Any]) -> None:
    """Сохраняет доказательство, пока собственный временный файл ещё удерживается."""
    conflicts = journal.get("undo_conflicts", {})
    if final.name in conflicts or not _part_present(final):
        return
    owner = journal["undo_files"].get(final.name)
    other = _file_identity(final)
    if not _valid_file_identity(owner) or not _valid_file_identity(other):
        raise TransactionError(f"Не подтверждена принадлежность файла обратного плана: {final.name}")
    if other != owner:
        updated = {**conflicts, final.name: other}
        atomic_write_json(journal_path, {**journal, "undo_conflicts": updated}, publish=journal_transfer.install)
        journal["undo_conflicts"] = updated


def _clean_final_part(path: Path, journal: dict[str, Any]) -> None:
    owned = journal.get("undo_files", {})
    owner = owned.get(path.name)
    conflicts = journal.get("undo_conflicts", {})
    if path.name not in conflicts:
        _remove_undo_part(path, owner)
        return
    other = conflicts[path.name]
    if (
        not _valid_file_identity(owner) or not _valid_file_identity(other) or owner == other
        or owner != owned.get(journal.get("undo_stages", {}).get(path.name))
    ):
        raise TransactionError(f"Не подтверждён конфликт файла обратного плана: {path.name}")
    if os.name == "nt":
        with windows_file(path, delete=True) as descriptor:
            actual = _file_identity(descriptor)
    else:
        actual = _file_identity(path)
    if actual != other:
        raise TransactionError(f"Сменился владелец файла обратного плана: {path.name}")


def _undo_stage_names(
    folder: Path, name: str, stages: dict[str, Any], owned: dict[str, Any],
) -> list[str]:
    """Имя без идентификатора позволяет найти препятствие, но не разрешает удаление."""
    pattern = re.compile(rf"\.{re.escape(name)}\.[0-9a-f]{{32}}\.tmp", re.IGNORECASE)
    stage = _registered_undo_stage(name, pattern, stages, owned)
    # Файл с идентификатором операции нельзя пропускать даже при ошибке в обоих именах.
    owner = owned.get(name)
    actual = []
    for path in folder.iterdir():
        if not pattern.fullmatch(path.name):
            continue
        if path.name == stage:
            actual.append(path.name)
        elif stage is None or not _valid_file_identity(owner) or _file_identity(path) == owner:
            raise TransactionError(f"Не подтверждено имя файла обратного плана: {path.name}")
    return actual


def _valid_file_identity(owner: Any) -> bool:
    """Сведения о части сохраняются и после удаления файла на предыдущем шаге отката."""
    return (
        isinstance(owner, list)
        and len(owner) == 2
        and all(type(value) is int and value >= 0 for value in owner)
        and owner[1] != 0
    )


def _registered_undo_stage(
    name: str, pattern: re.Pattern[str], stages: dict[str, Any], owned: dict[str, Any],
) -> str | None:
    """У временного и постоянного имён одной части общий идентификатор."""
    keys = [key for key in owned if pattern.fullmatch(key)]
    intended = stages.get(name)
    if name in stages and (not isinstance(intended, str) or not pattern.fullmatch(intended)):
        raise TransactionError("Неверное временное имя обратного плана.")
    if not keys:
        return None
    stage = keys[0]
    if len(keys) != 1 or (intended and intended != stage):
        raise TransactionError("Регистрация файла обратного плана противоречит журналу.")
    if name in owned and owned[stage] != owned[name]:
        raise TransactionError("Идентификаторы файла обратного плана не совпадают.")
    return stage


def _part_present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _remove_undo_part(
    path: Path, owner: Any, *, before_delete: Callable[[], None] | None = None,
) -> None:
    def verify(file: Path | int) -> None:
        if not _valid_file_identity(owner) or _file_identity(file) != owner:
            raise TransactionError(f"Не подтверждена принадлежность файла обратного плана: {path.name}")
        if before_delete is not None:
            before_delete()

    if os.name == "nt":
        with windows_file(path, delete=True) as descriptor:
            verify(descriptor)
            mark_for_deletion(descriptor)
    else:
        verify(path)
        path.unlink()
    if _part_present(path):
        raise TransactionError(f"Не удалось удалить файл обратного плана: {path.name}")


def _validate_rollback_phase(phase: str) -> None:
    if not isinstance(phase, str) or phase not in ROLLBACK_PHASES:
        raise TransactionError(f"Журнал содержит неизвестный статус: {phase}")


def _restore_targets_to_temporary(entries: list[dict[str, Any]]) -> None:
    for entry in entries:
        _restore_target_entry(entry)


def _restore_target_entry(entry: dict[str, Any]) -> None:
    target = Path(entry["target_path"])
    temporary = Path(entry["temporary_path"])
    if target.exists() and temporary.exists():
        raise TransactionError(
            f"Одновременно существуют итоговое и временное имя: {target.name}"
        )
    if target.exists():
        _verify_journal_file(target, entry)
        _replace(target, temporary)
        return
    if temporary.exists():
        _verify_journal_file(temporary, entry)
        return
    raise TransactionError(f"Не найден файл транзакции для отката: {target.name}")


def _restore_sources(entries: list[dict[str, Any]]) -> None:
    for entry in entries:
        _restore_source_entry(entry)


def _restore_source_entry(entry: dict[str, Any]) -> None:
    source = Path(entry["source_path"])
    temporary = Path(entry["temporary_path"])
    if temporary.exists():
        if source.exists():
            raise TransactionError(f"Откат столкнулся с занятым именем: {source}")
        _verify_journal_file(temporary, entry)
        _replace(temporary, source)
        return
    if source.exists():
        _verify_journal_file(source, entry)
        return
    raise TransactionError(
        f"Не найден файл транзакции для восстановления: {source.name}"
    )


def _verify_restored_sources(entries: list[dict[str, Any]]) -> None:
    for entry in entries:
        source = Path(entry["source_path"])
        temporary = Path(entry["temporary_path"])
        if not source.is_file() or temporary.exists():
            raise TransactionError(f"Откат не восстановил исходное имя: {source.name}")
        _verify_journal_file(source, entry)


def _check_temporary_files(folder: Path, transaction_id: str, expected: set[str]) -> None:
    prefix = f".frame-sort-{transaction_id}-".casefold()
    for path in folder.iterdir():
        name = path.name.casefold()
        if name.startswith(prefix) and name.endswith(".tmp") and name not in expected:
            raise TransactionError(f"Неучтённый временный файл транзакции: {path.name}")


def _check_journal_entry(raw: Any, temporary: str) -> None:
    if not isinstance(raw, dict) or raw.get("temporary") != temporary:
        raise TransactionError("Журнал содержит некорректную операцию.")
    for key in ("source", "target"):
        if not safe_jpeg_name(raw.get(key)):
            raise TransactionError("Журнал содержит небезопасное имя файла.")
    _check_file_fingerprint(raw)


def _check_file_fingerprint(raw: dict[str, Any]) -> None:
    size = raw.get("size")
    digest = raw.get("sha256")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise TransactionError("Журнал содержит неверный размер файла.")
    if not isinstance(digest, str) or len(digest) != 64 or any(
        digit not in "0123456789abcdef" for digit in digest
    ):
        raise TransactionError("В журнале отсутствует или повреждён SHA-256 файла.")


def _legacy_snapshot(
    journal: dict[str, Any], metadata: dict[str, Any], csv_bytes: bytes
) -> dict[str, dict[str, Any]]:
    """Проверяет снимок на момент создания плана, когда исходные имена ещё были на месте."""
    snapshot = metadata.get("snapshot")
    plan_id = journal.get("plan_id")
    if (
        not isinstance(plan_id, str)
        or not plan_id
        or metadata.get("plan_id") != plan_id
        or metadata.get("folder") != journal["folder"]
        or metadata.get("schema_version") != 1
        or metadata.get("csv_sha256") != hashlib.sha256(csv_bytes).hexdigest()
        or not isinstance(snapshot, list)
        or not snapshot
        or metadata.get("frame_count") != len(snapshot)
        or metadata.get("snapshot_sha256") != snapshot_digest(snapshot)
    ):
        raise TransactionError("Исходный план не подтверждает журнал восстановления.")
    files = {}
    for item in snapshot:
        if not isinstance(item, dict) or not safe_jpeg_name(item.get("name")):
            raise TransactionError("В исходном снимке повреждено имя файла.")
        _check_file_fingerprint(item)
        files[item["name"]] = item
    if len({name.casefold() for name in files}) != len(snapshot):
        raise TransactionError("В исходном снимке повторяются имена файлов.")
    return files


def _local_recovery_pair(folder: Path, value: Any) -> tuple[Path, Path] | None:
    """Из журнала берёт только имя, оба пути выбирает среди файлов каталога кадров."""
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise TransactionError("Журнал содержит некорректный путь к исходному CSV.")
    name = Path(value).name
    if Path(name).suffix.casefold() != ".csv":
        raise TransactionError("Путь в журнале не соответствует исходному CSV.")
    names = (name, metadata_path_for(Path(name)).name)
    found = {file.name: file for file in folder.iterdir() if file.name in names}
    if not found:
        return None
    if len(found) != 2 or any(file.is_symlink() or not file.is_file() for file in found.values()):
        if str(Path(value).parent) != str(folder):
            return None
        raise TransactionError("Для восстановления нужны местные CSV и метаданные без ссылок.")
    return found[names[0]], found[names[1]]


def _recovery_metadata(folder: Path, journal: dict[str, Any], path: Path) -> dict[str, Any] | None:
    """Для внешнего плана одноимённая местная пара может относиться к другой операции."""
    if str(Path(journal["csv_path"]).parent) == str(folder):
        return _read_json(path)
    try:
        metadata = _read_json(path)
    except ValidationError:
        return None
    plan_id = journal.get("plan_id")
    return metadata if plan_id and metadata.get("plan_id") == plan_id else None


def _legacy_unchanged_files(
    folder: Path, journal: dict[str, Any], entries: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Сверяет весь набор переносов с прежним планом и возвращает кадры без смены имени."""
    if "csv_path" not in journal:
        return {}
    pair = _local_recovery_pair(folder, journal["csv_path"])
    if pair is None:
        return {}
    metadata = _recovery_metadata(folder, journal, pair[1])
    if metadata is None:
        return {}
    csv_bytes = pair[0].read_bytes()
    files = _legacy_snapshot(journal, metadata, csv_bytes)
    targets = _validated_target_names(metadata, len(files))
    rows = _read_csv_rows(csv_bytes)
    if (
        len(rows) != len(files)
        or {position for position, _ in rows} != set(range(len(files)))
        or {name for _, name in rows} != files.keys()
    ):
        raise TransactionError("Исходный CSV не соответствует снимку каталога.")
    changes = {name: targets[i] for i, name in rows if name != targets[i]}
    if changes != {entry["source"]: entry["target"] for entry in entries}:
        raise TransactionError("Журнал не содержит полный набор перемещений исходного плана.")
    for entry in entries:
        item = files.pop(entry["source"])
        if entry["size"] != item["size"] or entry["sha256"] != item["sha256"]:
            raise TransactionError("Запись журнала не соответствует исходному снимку.")
    return files


def _check_legacy_recovery(
    folder: Path, journal: dict[str, Any], entries: list[dict[str, Any]]
) -> None:
    """Без контрольной суммы нужно подтвердить расположение каждого JPEG до отката."""
    try:
        expected = _legacy_unchanged_files(folder, journal, entries)
    except (OSError, ValueError, ValidationError) as exc:
        raise TransactionError(f"Не удалось проверить исходный план восстановления: {exc}") from exc
    role = "target" if journal["status"] in TARGET_ROLLBACK_PHASES else "source"
    for entry in entries:
        temporary = entry["temporary_path"]
        if temporary.exists():
            _verify_journal_file(temporary, entry)
        else:
            expected[entry[role]] = entry
    actual = {
        path.name for path in folder.iterdir() if path.suffix.casefold() in SUPPORTED_EXTENSIONS
    }
    if actual != expected.keys() or not (entries or expected):
        raise TransactionError(
            "Неполный журнал не подтверждает состав файлов транзакции. "
            "Проверьте наличие исходного CSV и его метаданных в каталоге кадров."
        )
    for name, fingerprint in expected.items():
        _verify_journal_file(folder / name, fingerprint)


def _check_journal_records(journal: dict[str, Any]) -> list[dict[str, Any]]:
    version = journal.get("schema_version")
    if type(version) is not int or version not in (1, 2):
        raise TransactionError("Формат журнала транзакции не поддерживается.")
    records = journal.get("entries")
    if not isinstance(records, list):
        raise TransactionError("Журнал не содержит список операций.")
    count = journal.get("entry_count")
    if version == 1 and "entry_count" not in journal and "kind" not in journal:
        return records
    if type(count) is not int or count != len(records):
        raise TransactionError("Число операций в журнале не соответствует записям.")
    if version == 2 and journal.get("entries_sha256") != snapshot_digest(records):
        raise TransactionError("Контрольная сумма SHA-256 записей журнала не совпадает.")
    return records


def _journal_entries(folder: Path, journal: dict[str, Any]) -> list[dict[str, Any]]:
    transaction_id = journal.get("transaction_id")
    if (
        journal.get("folder") != str(folder)
        or not isinstance(transaction_id, str)
        or not transaction_id
        or ntpath.isreserved(transaction_id)
        or Path(transaction_id).name != transaction_id
    ):
        raise TransactionError("Журнал не соответствует каталогу или формату транзакции.")
    entries: list[dict[str, Any]] = []
    raw_entries = _check_journal_records(journal)
    for index, raw in enumerate(raw_entries):
        _check_journal_entry(raw, f".frame-sort-{transaction_id}-{index:08d}.tmp")
        entries.append(
            {
                **raw,
                "source_path": folder / str(raw["source"]),
                "temporary_path": folder / str(raw["temporary"]),
                "target_path": folder / str(raw["target"]),
            }
        )
    for field in ("source", "target"):
        if len({entry[field].casefold() for entry in entries}) != len(entries):
            raise TransactionError("Журнал содержит повторные имена файлов.")
    _check_temporary_files(folder, transaction_id, {e["temporary"].casefold() for e in entries})
    if journal["schema_version"] == 1:
        _check_legacy_recovery(folder, journal, entries)
    return entries


def _local_recovery_journal(state_dir: Path, selected: Path) -> Path:
    """Проверяет сам каталог журнала, поскольку WindowsPath приравнивает разные имена K и K."""
    path = selected.resolve(strict=True)
    if not path.parent.samefile(state_dir):
        raise TransactionError("Журнал восстановления находится вне служебного каталога.")
    return path


def _find_recovery_journal(folder: Path, selected: Path | None) -> Path:
    state_dir = folder / STATE_DIRECTORY_NAME
    if selected is not None:
        return _local_recovery_journal(state_dir, selected)
    candidates: list[Path] = []
    for item in transaction_journals(folder):
        path = _local_recovery_journal(state_dir, item) if item.is_symlink() else item
        data = _read_json(path)
        if data.get("status") not in ("completed", "rolled_back"):
            candidates.append(path)
    if len(candidates) != 1:
        raise TransactionError(
            "Для автоматического восстановления должен существовать ровно один "
            f"незавершённый журнал; найдено: {len(candidates)}."
        )
    return candidates[0]


def _set_status(
    path: Path, journal: dict[str, Any], status: str,
) -> None:
    atomic_write_json(path, {**journal, "status": status}, publish=journal_transfer.install)
    journal["status"] = status


def _resolve_folder(folder: str | Path) -> Path:
    try:
        path = expand_user_path(folder).resolve(strict=True)
    except OSError as exc:
        raise ValidationError(f"Каталог не найден: {folder}") from exc
    if not path.is_dir():
        raise ValidationError(f"Ожидался каталог: {path}")
    return path


def _resolve_csv(csv_path: str | Path) -> Path:
    try:
        path = expand_user_path(csv_path).resolve(strict=True)
    except OSError as exc:
        raise ValidationError(f"CSV не найден: {csv_path}") from exc
    if not path.is_file() or path.suffix.casefold() != ".csv":
        raise ValidationError(f"Ожидался CSV-файл: {path}")
    return path


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = read_artifact_json(path)
    except (OSError, ValueError, RecursionError) as exc:
        raise ValidationError(f"Не удалось прочитать JSON {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValidationError(f"Ожидался объект JSON: {path}")
    return data


def _replace(source: Path, target: Path) -> None:
    """Переименовывает без перезаписи и служит точкой внедрения отказов в тестах."""
    if target.exists():
        raise TransactionError(f"Имя неожиданно оказалось занято: {target}")
    try:
        os.rename(source, target)
    except OSError as exc:
        if target.exists():
            raise TransactionError(f"Имя неожиданно оказалось занято: {target}") from exc
        raise


def _verify_journal_file(path: Path, entry: dict[str, Any]) -> None:
    """Не принимает посторонний файл за часть восстанавливаемой транзакции."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size != int(entry["size"]):
        raise TransactionError(f"Файл транзакции не совпадает с журналом: {path.name}")
    if file_sha256(path) != str(entry["sha256"]):
        raise TransactionError(f"Содержимое не совпадает с журналом: {path.name}")


def _emit(callback: ProgressCallback | None, **event: Any) -> None:
    if callback is None:
        return
    try:
        callback(dict(event))
    except Exception:
        # Диагностический callback не является частью файловой транзакции.
        return


__all__ = ["apply_rename", "preview_rename", "recover_transaction"]
