"""Лёгкое восстановление этапов веб-процесса по файловым артефактам."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from frame_sorter.analysis import ALGORITHM_VERSION
from frame_sorter.exceptions import TransactionError, ValidationError
from frame_sorter.io_utils import (
    PlanExpectation,
    TransactionRevision,
    completed_transactions,
    metadata_path_for,
    read_artifact_json,
)
from frame_sorter.renamer import check_sort_candidate, check_undo_candidate, transaction_kind

PLAN_CSV_NAME = "frame-sort-plan.csv"
UNDO_CSV_GLOB = "frame-sort-undo-*.csv"
UNDO_META_GLOB = "frame-sort-undo-*.meta.json"
PLAN_ARTIFACT_LABEL = "таблицы сортировки"
UNDO_ARTIFACT_LABEL = "обратного CSV"
CACHE_CANDIDATE_DETAIL = "Кандидат кеша найден; полная проверка при запуске."


class WorkflowArtifactError(ValueError):
    """Артефакт этапа отсутствует или находится вне выбранного каталога."""


@dataclass(frozen=True)
class _ArtifactCandidate:
    csv_path: Path
    metadata_path: Path
    journal_path: Path | None = None
    base_transaction_id: str | None = None


@dataclass(frozen=True)
class _TransactionRecord:
    kind: str | None
    revision: TransactionRevision
    undo_csv_path: Path
    journal: dict[str, Any]


def inspect_folder_artifacts(folder: Path) -> dict[str, Any]:
    """Находит кандидаты кеша, не сканируя и не открывая JPEG."""
    root = _resolve_folder(folder)
    warnings: list[str] = []
    plan, undo, transaction, blocked, plan_is_newer = _classify_artifacts(
        root,
        warnings,
    )
    stages, actions = _workflow_presentation(
        plan,
        undo,
        transaction,
        blocked,
        plan_is_newer,
    )
    return {
        "folder": str(root),
        "stages": stages,
        "actions": actions,
        "artifacts": _artifact_paths(plan, undo),
        "warnings": warnings,
    }


def _classify_artifacts(
    root: Path,
    warnings: list[str],
) -> tuple[
    _ArtifactCandidate | None,
    _ArtifactCandidate | None,
    _TransactionRecord | None,
    bool,
    bool,
]:
    plan = _inspect_pair(root, root / PLAN_CSV_NAME, PLAN_ARTIFACT_LABEL, warnings)
    transaction, blocked = _transaction_state(root, warnings, plan)
    plan_is_newer = (
        plan is not None
        and transaction is not None
        and plan.base_transaction_id == transaction.revision.transaction_id
    )
    undo: _ArtifactCandidate | None = None
    if blocked:
        plan = None
    elif transaction is None and plan is not None and plan.base_transaction_id is not None:
        warnings.append("Не найден журнал переименования, указанный в плане. Нужен новый анализ.")
        plan = None
    elif transaction is not None and not plan_is_newer:
        plan = None
        if transaction.kind == "sort":
            undo = _candidate_from_transaction(root, transaction, warnings)
        elif transaction.kind == "undo":
            warnings.append(
                "Последняя завершённая транзакция восстановила исходные имена; "
                "требуется новый анализ."
            )
    else:
        _warn_orphan_undo_pairs(root, transaction, warnings)

    if transaction is not None and transaction.kind == "undo" and not plan_is_newer:
        warnings.append(
            "Обратные CSV прошлых поколений не считаются текущим состоянием."
        )
    return plan, undo, transaction, blocked, plan_is_newer


def _workflow_presentation(
    plan: _ArtifactCandidate | None,
    undo: _ArtifactCandidate | None,
    transaction: _TransactionRecord | None,
    blocked: bool,
    plan_is_newer: bool,
) -> tuple[dict[str, dict[str, Any]], dict[str, bool]]:
    stages = _empty_stages()
    actions = {
        "analyze": not blocked,
        "rename": False,
        "undo": False,
        "rebuild": False,
    }
    if blocked:
        stages = _blocked_stages()
    elif (
        transaction is not None
        and transaction.kind == "sort"
        and undo is None
        and not plan_is_newer
    ):
        stages = _blocked_stages(
            "Последняя сортировка не подтверждена полной парой обратного CSV."
        )
        actions["analyze"] = False
    elif undo is not None:
        stages = {
            "analysis": _stage(
                "completed",
                cached=True,
                detail=CACHE_CANDIDATE_DETAIL,
            ),
            "rename": _stage(
                "completed",
                cached=True,
                detail=CACHE_CANDIDATE_DETAIL,
            ),
            "rebuild": _stage(
                "ready",
                cached=False,
                detail="Отсортированные кадры можно собрать в MP4.",
            ),
        }
        actions = {
            "analyze": False,
            "rename": False,
            "undo": True,
            "rebuild": True,
        }
    elif plan is not None:
        stages = {
            "analysis": _stage(
                "completed",
                cached=True,
                detail=CACHE_CANDIDATE_DETAIL,
            ),
            "rename": _stage(
                "ready",
                cached=False,
                detail="Полная проверка CSV и SHA кадров выполняется при запуске.",
            ),
            "rebuild": _stage(
                "blocked",
                cached=False,
                detail="Сначала требуется переименовать кадры.",
            ),
        }
        actions = {
            "analyze": False,
            "rename": True,
            "undo": False,
            "rebuild": False,
        }
    return stages, actions


def _artifact_paths(
    plan: _ArtifactCandidate | None,
    undo: _ArtifactCandidate | None,
) -> dict[str, str | None]:
    return {
        "plan_csv": str(plan.csv_path) if plan else None,
        "plan_meta": str(plan.metadata_path) if plan else None,
        "undo_csv": str(undo.csv_path) if undo else None,
        "undo_meta": str(undo.metadata_path) if undo else None,
        "journal": str(undo.journal_path) if undo and undo.journal_path else None,
    }


def resolve_cached_plan_for_rename(
    folder: Path,
    requested_csv: Path | None = None,
) -> Path:
    """Возвращает безопасный путь полной пары плана для строгого preview."""
    root = _resolve_folder(folder)
    csv_path = _resolve_artifact_path(root, requested_csv or root / PLAN_CSV_NAME)
    if csv_path.name != PLAN_CSV_NAME:
        raise WorkflowArtifactError(
            f"Ожидался кеш таблицы сортировки {PLAN_CSV_NAME}."
        )
    _require_complete_pair(csv_path, PLAN_ARTIFACT_LABEL)
    return csv_path


def select_undo_plan(folder: Path) -> tuple[Path, PlanExpectation]:
    """Фиксирует выбранную сортировку до постановки задачи в очередь."""
    root = _resolve_folder(folder)
    warnings: list[str] = []
    transaction, blocked = _transaction_state(root, warnings)
    if blocked:
        raise WorkflowArtifactError(
            "Обнаружена незавершённая транзакция; сначала требуется восстановление."
        )
    if transaction is None or transaction.kind != "sort":
        raise WorkflowArtifactError(
            "Нет завершённой сортировки, которую подтверждает обратный CSV."
        )
    plan = _inspect_pair(root, root / PLAN_CSV_NAME, PLAN_ARTIFACT_LABEL, [])
    if plan is not None and plan.base_transaction_id == transaction.revision.transaction_id:
        raise WorkflowArtifactError(
            "После последней транзакции создан новый план; сначала примените его."
        )
    candidate = _candidate_from_transaction(root, transaction, warnings)
    if candidate is None:
        raise WorkflowArtifactError(
            "Последняя сортировка не подтверждена своей полной парой обратного CSV."
        )
    return candidate.csv_path, PlanExpectation("undo", transaction.revision.transaction_id)


def require_rebuild_cache(folder: Path) -> Path:
    """Требует обратный CSV последней завершённой сортировки."""
    return select_undo_plan(folder)[0]


def require_undo_cache(folder: Path) -> Path:
    """Требует актуальный обратный CSV для восстановления исходных имён."""
    return require_rebuild_cache(folder)


def _empty_stages() -> dict[str, dict[str, Any]]:
    return {
        "analysis": _stage(
            "ready",
            cached=False,
            detail="Можно создать таблицу сортировки.",
        ),
        "rename": _stage(
            "blocked",
            cached=False,
            detail="Сначала требуется таблица сортировки.",
        ),
        "rebuild": _stage(
            "blocked",
            cached=False,
            detail="Сначала требуется переименовать кадры.",
        ),
    }


def _blocked_stages(
    detail: str = "Сначала требуется восстановить незавершённую транзакцию.",
) -> dict[str, dict[str, Any]]:
    return {
        "analysis": _stage("blocked", cached=False, detail=detail),
        "rename": _stage("blocked", cached=False, detail=detail),
        "rebuild": _stage("blocked", cached=False, detail=detail),
    }


def _stage(state: str, *, cached: bool, detail: str) -> dict[str, Any]:
    return {"state": state, "cached": cached, "detail": detail}


def _resolve_folder(folder: Path) -> Path:
    try:
        root = Path(folder).expanduser().resolve(strict=True)
    except OSError as exc:
        raise WorkflowArtifactError(f"Каталог не найден: {folder}") from exc
    if not root.is_dir():
        raise WorkflowArtifactError(f"Ожидался каталог: {root}")
    return root


def _resolve_artifact_path(root: Path, path: Path) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise WorkflowArtifactError(f"CSV не найден: {path}") from exc
    if (
        resolved.parent != root
        or resolved.suffix.casefold() != ".csv"
        or resolved.is_symlink()
        or not resolved.is_file()
    ):
        raise WorkflowArtifactError(
            "Кеш CSV должен быть обычным файлом в выбранном каталоге."
        )
    return resolved


def _inspect_pair(
    root: Path,
    csv_path: Path,
    label: str,
    warnings: list[str],
    journal: dict[str, Any] | None = None,
) -> _ArtifactCandidate | None:
    metadata_path = metadata_path_for(csv_path)
    csv_exists = _is_regular_file(csv_path)
    metadata_exists = _is_regular_file(metadata_path)
    if not csv_exists and not metadata_exists:
        return None
    if csv_exists != metadata_exists:
        missing = metadata_path.name if csv_exists else csv_path.name
        warnings.append(f"Неполная пара {label}: отсутствует {missing}.")
        return None
    metadata = _diagnose_metadata(root, metadata_path, warnings)
    if csv_path.name == PLAN_CSV_NAME and metadata and not _valid_sort_pair(csv_path, metadata, warnings):
        return None
    if journal is not None:
        if metadata is None:
            return None
        try:
            check_undo_candidate(csv_path, journal, metadata)
        except (ValidationError, OSError) as exc:
            warnings.append(f"Обратная пара {csv_path.name} не подтверждена: {exc}")
            return None

    return _ArtifactCandidate(
        csv_path,
        metadata_path,
        base_transaction_id=metadata.get("base_transaction_id") if metadata else None,
    )


def _valid_sort_pair(path: Path, metadata: dict[str, Any], warnings: list[str]) -> bool:
    version = metadata.get("algorithm_version")
    if isinstance(version, str) and version != ALGORITHM_VERSION:
        warnings.append(
            f"План {path.name} создан алгоритмом {version!r}; требуется {ALGORITHM_VERSION}."
        )
        return False
    if metadata.get("base_transaction_id") and "plan_id" in metadata:
        try:
            check_sort_candidate(path, metadata)
        except (ValidationError, OSError) as exc:
            warnings.append(f"План {path.name} не подтверждён: {exc}")
            return False
    return True


def _candidate_from_transaction(
    root: Path,
    transaction: _TransactionRecord,
    warnings: list[str],
) -> _ArtifactCandidate | None:
    revision = transaction.revision
    expected = root / f"frame-sort-undo-{revision.transaction_id}.csv"
    if transaction.undo_csv_path != expected:
        warnings.append(
            f"Журнал {revision.journal_path.name} указывает неожиданный обратный CSV."
        )
        return None
    candidate = _inspect_pair(root, expected, UNDO_ARTIFACT_LABEL, warnings, transaction.journal)
    if candidate is None:
        return None
    return _ArtifactCandidate(
        candidate.csv_path,
        candidate.metadata_path,
        revision.journal_path,
    )


def _warn_orphan_undo_pairs(
    root: Path,
    latest: _TransactionRecord | None,
    warnings: list[str],
) -> None:
    csv_paths = set(root.glob(UNDO_CSV_GLOB))
    for metadata_path in root.glob(UNDO_META_GLOB):
        csv_name = metadata_path.name.removesuffix(".meta.json") + ".csv"
        csv_paths.add(root / csv_name)
    if latest is not None:
        try:
            _inspect_linked_pairs(root, latest, csv_paths, warnings)
        except TransactionError as exc:
            warnings.append(str(exc))
            return
    for csv_path in sorted(csv_paths, key=_safe_mtime_ns, reverse=True):
        candidate = _inspect_pair(root, csv_path, UNDO_ARTIFACT_LABEL, warnings)
        if candidate is not None:
            warnings.append(
                f"{csv_path.name} проигнорирован: нет соответствующей "
                "завершённой транзакции сортировки."
            )


def _inspect_linked_pairs(
    root: Path,
    latest: _TransactionRecord,
    pending: set[Path],
    warnings: list[str],
) -> None:
    """Отделяет пары завершённых транзакций, не сохраняя все журналы в памяти."""
    expected = root / f"frame-sort-undo-{latest.revision.transaction_id}.csv"
    if expected in pending and latest.undo_csv_path == expected:
        _candidate_from_transaction(root, latest, warnings)
        pending.remove(expected)
    if not pending:
        return
    for revision, journal in completed_transactions(root):
        path = root / f"frame-sort-undo-{revision.transaction_id}.csv"
        if (
            path in pending
            and _same_path(journal.get("folder"), root)
            and _same_path(journal.get("undo_csv_path"), path)
        ):
            _inspect_pair(root, path, UNDO_ARTIFACT_LABEL, warnings, journal)
            pending.remove(path)


def _require_complete_pair(csv_path: Path, label: str) -> None:
    metadata_path = metadata_path_for(csv_path)
    if not _is_regular_file(csv_path) or not _is_regular_file(metadata_path):
        raise WorkflowArtifactError(f"Полная пара {label} не найдена.")


def _diagnose_metadata(
    root: Path,
    metadata_path: Path,
    warnings: list[str],
) -> dict[str, Any] | None:
    try:
        value = read_artifact_json(metadata_path)
    except (OSError, ValueError, RecursionError) as exc:
        warnings.append(
            f"Метаданные {metadata_path.name} будут проверены при запуске: {exc}"
        )
        return None
    if not isinstance(value, dict):
        warnings.append(
            f"Метаданные {metadata_path.name} не являются объектом JSON."
        )
        return None
    artifact_folder = value.get("folder")
    if isinstance(artifact_folder, str) and not _same_path(artifact_folder, root):
        warnings.append(
            f"Метаданные {metadata_path.name} указывают другой каталог; "
            "полная проверка будет выполнена при запуске."
        )
    return value


def _transaction_state(
    root: Path,
    warnings: list[str],
    plan: _ArtifactCandidate | None = None,
) -> tuple[_TransactionRecord | None, bool]:
    try:
        latest = max(completed_transactions(root), key=lambda item: item[0].order_key, default=None)
        if latest is None:
            return None, False
        superseded = plan is not None and plan.base_transaction_id == latest[0].transaction_id
        record = _parse_completed_transaction(root, *latest, warnings, superseded=superseded)
        return record, record is None
    except TransactionError as exc:
        warnings.append(str(exc))
        return None, True


def _parse_completed_transaction(
    root: Path,
    revision: TransactionRevision,
    value: dict[str, Any],
    warnings: list[str],
    *,
    superseded: bool,
) -> _TransactionRecord | None:
    journal_path = revision.journal_path
    if not _same_path(value.get("folder"), root):
        warnings.append(
            f"Журнал {journal_path.name} содержит несогласованные реквизиты транзакции."
        )
        return None
    try:
        source = value.get("csv_path")
        if (
            not isinstance(source, str)
            or "\x00" in source
            or not Path(source).is_absolute()
            or Path(source).suffix.lower() != ".csv"
        ):
            raise WorkflowArtifactError("ожидался абсолютный путь исходного CSV")
        undo_csv_path = _record_csv_path(root, value.get("undo_csv_path"))
    except (OSError, ValueError) as exc:
        warnings.append(
            f"Журнал {journal_path.name} содержит небезопасный путь: {exc}"
        )
        return None
    # После повторного анализа доступен только новый план. Историю проверим при выборе отмены.
    kind = None if superseded else transaction_kind(root, value)
    if not superseded and kind is None:
        warnings.append("Не удалось установить вид операции по неполной истории.")
    return _TransactionRecord(kind, revision, undo_csv_path, value)


def _record_csv_path(
    root: Path,
    value: Any,
) -> Path:
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise WorkflowArtifactError("ожидался абсолютный путь CSV")
    path = Path(value).expanduser().resolve(strict=False)
    if path.parent != root or path.suffix.casefold() != ".csv":
        raise WorkflowArtifactError("CSV находится вне выбранного каталога")
    return path


def _same_path(value: Any, expected: Path) -> bool:
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        return False
    try:
        resolved = Path(value).expanduser().resolve(strict=False)
    except (OSError, ValueError):
        return False
    return os.path.normcase(str(resolved)) == os.path.normcase(str(expected))


def _is_regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _safe_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return -1


__all__ = [
    "WorkflowArtifactError",
    "inspect_folder_artifacts",
    "require_rebuild_cache",
    "require_undo_cache",
    "resolve_cached_plan_for_rename",
    "select_undo_plan",
]
