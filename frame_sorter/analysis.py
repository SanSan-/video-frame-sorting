"""Локальный анализ почти одинаковых возвратных кадров."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import ExifTags, Image, ImageOps, UnidentifiedImageError

from frame_sorter.exceptions import AnalysisCancelledError, ValidationError
from frame_sorter import io_utils
from frame_sorter.io_utils import (
    STATE_DIRECTORY_NAME,
    UNDO_VERSION,
    atomic_write_json,
    atomic_write_text,
    confirm_sequence,
    expand_user_path,
    file_sha256,
    frame_snapshot,
    metadata_path_for,
    protected_frames,
    safe_jpeg_name,
    snapshot_digest,
    validate_frames_directory,
)
from frame_sorter.models import (
    AnalysisResult,
    AnalysisSettings,
    DuplicateMatch,
    FrameSequence,
)
from frame_sorter.windows_files import FileTransaction, file_transaction, mark_for_deletion, protect_plan_peer

ALGORITHM_VERSION = "local-return-v3"
DEFAULT_PLAN_NAME = "frame-sort-plan.csv"
ProgressCallback = Callable[[dict[str, Any]], None]
CancelCheck = Callable[[], bool]
PixelKey = tuple[tuple[int, int], bytes]


class _DisjointSet:
    """Минимальная структура объединения групп повторов."""

    def __init__(self, size: int) -> None:
        self.parent = list(range(size))

    def find(self, value: int) -> int:
        while self.parent[value] != value:
            self.parent[value] = self.parent[self.parent[value]]
            value = self.parent[value]
        return value

    def union(self, left: int, right: int) -> None:
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root != right_root:
            self.parent[right_root] = left_root


def analyze_frames(
    folder: str | Path,
    *,
    output_csv: str | Path | None = None,
    settings: AnalysisSettings | None = None,
    emit_event: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> AnalysisResult:
    """Анализирует каталог и атомарно публикует CSV-перестановку."""
    active_settings = AnalysisSettings()
    if settings is not None:
        _validate_settings(settings)
    sequence = validate_frames_directory(folder)
    if not all(map(safe_jpeg_name, sequence.target_names)):
        raise ValidationError("Недопустимое итоговое имя JPEG. Предел длины — 255 единиц UTF-16.")
    csv_path = _resolve_output_path(sequence, output_csv)
    metadata_path = metadata_path_for(csv_path)
    _emit(
        emit_event,
        phase="loading",
        processed=0,
        total=len(sequence.frames),
        message=f"Найдено кадров: {len(sequence.frames)}.",
    )
    with protected_frames(sequence):
        result = _analyze_sequence(
            sequence, csv_path, metadata_path, active_settings, emit_event, cancel_check,
        )
    _emit(
        emit_event,
        phase="completed",
        processed=len(sequence.frames),
        total=len(sequence.frames),
        duplicates=result.duplicate_count,
        csv_path=str(csv_path),
        message=f"CSV создан: {csv_path}",
    )
    return result


def _analyze_sequence(
    sequence: FrameSequence,
    csv_path: Path,
    metadata_path: Path,
    active_settings: AnalysisSettings,
    emit_event: ProgressCallback | None,
    cancel_check: CancelCheck | None,
) -> AnalysisResult:
    thumbnails, hashes, content_hashes, pixel_keys = _load_features(
        sequence,
        active_settings,
        emit_event=emit_event,
        cancel_check=cancel_check,
    )
    adjacent = _adjacent_costs(thumbnails)
    matches = _find_disruptive_returns(
        thumbnails,
        hashes,
        adjacent,
        active_settings,
        emit_event=emit_event,
        cancel_check=cancel_check,
    )
    order, cluster_count = _stable_cluster_order(pixel_keys, matches)
    metrics = _measure_order(thumbnails, order, adjacent)
    moved_count = sum(position != source for position, source in enumerate(order))
    strict_similarity_count = sum(
        match.acceptance_mode == "strict-known-lag" for match in matches
    )
    snapshot = frame_snapshot(sequence, content_hashes)
    snapshot_sha256 = snapshot_digest(snapshot)
    plan_id = sort_plan_id(active_settings, snapshot_sha256, order, sequence.base_transaction_id)
    _raise_if_cancelled(cancel_check)
    confirm_sequence(sequence)
    _publish_plan(
        sequence,
        csv_path,
        metadata_path,
        active_settings,
        snapshot,
        snapshot_sha256,
        plan_id,
        order,
        matches,
        cluster_count,
        moved_count,
        metrics,
    )
    return AnalysisResult(
        folder=sequence.folder,
        csv_path=csv_path,
        metadata_path=metadata_path,
        plan_id=plan_id,
        frame_count=len(sequence.frames),
        duplicate_count=len(matches),
        strict_similarity_count=strict_similarity_count,
        cluster_count=cluster_count,
        moved_count=moved_count,
        total_cost_before=metrics["total_cost_before"],
        total_cost_after=metrics["total_cost_after"],
        p95_before=metrics["p95_before"],
        p95_after=metrics["p95_after"],
        large_edges_before=int(metrics["large_edges_before"]),
        large_edges_after=int(metrics["large_edges_after"]),
    )


def _load_features(
    sequence: FrameSequence,
    settings: AnalysisSettings,
    *,
    emit_event: ProgressCallback | None,
    cancel_check: CancelCheck | None,
) -> tuple[np.ndarray, np.ndarray, dict[str, str], list[PixelKey]]:
    count = len(sequence.frames)
    thumbnails = np.empty(
        (count, settings.thumbnail_height, settings.thumbnail_width), dtype=np.uint8
    )
    hashes = np.empty((count, settings.hash_width * settings.hash_width), dtype=np.bool_)
    content_hashes: dict[str, str] = {}
    pixel_keys: list[PixelKey] = []
    for position, frame in enumerate(sequence.frames):
        _raise_if_cancelled(cancel_check)
        try:
            encoded = frame.path.read_bytes()
            content_hashes[frame.name] = hashlib.sha256(encoded).hexdigest()
            with Image.open(io.BytesIO(encoded), formats=("JPEG",)) as source:
                if source.format != "JPEG":
                    raise ValidationError(f"Ожидался формат JPEG: {frame.name}")
                normalized, pixel_key = _image_features(source)
                pixel_keys.append(pixel_key)
                thumbnail = normalized.resize(
                    (settings.thumbnail_width, settings.thumbnail_height),
                    Image.Resampling.BILINEAR,
                )
                hash_image = normalized.resize(
                    (settings.hash_width + 1, settings.hash_width),
                    Image.Resampling.LANCZOS,
                )
                thumbnails[position] = np.asarray(thumbnail, dtype=np.uint8)
                hash_pixels = np.asarray(hash_image, dtype=np.uint8)
                hashes[position] = (hash_pixels[:, 1:] > hash_pixels[:, :-1]).reshape(-1)
        except Image.DecompressionBombError as exc:
            raise ValidationError(
                f"Не удалось декодировать {frame.name}: превышен предел числа пикселей."
            ) from exc
        except UnidentifiedImageError as exc:
            raise ValidationError(f"Не удалось декодировать {frame.name}: ожидался JPEG.") from exc
        except (OSError, SyntaxError, ValueError) as exc:
            raise ValidationError(f"Не удалось декодировать {frame.name}: {exc}") from exc
        if (position + 1) % 128 == 0 or position + 1 == count:
            _emit(
                emit_event,
                phase="loading",
                processed=position + 1,
                total=count,
                message=f"Подготовлено кадров: {position + 1} из {count}.",
            )
    return thumbnails, hashes, content_hashes, pixel_keys


def _image_features(source: Image.Image) -> tuple[Image.Image, PixelKey]:
    # Для кадров без поворота не нужна дополнительная полноразмерная копия.
    orientation = source.getexif().get(ExifTags.Base.Orientation, 1)
    image = source if orientation == 1 else ImageOps.exif_transpose(source)
    rgb = image if image.mode == "RGB" else image.convert("RGB")
    return image.convert("L"), (rgb.size, hashlib.sha256(rgb.tobytes()).digest())


def _adjacent_costs(thumbnails: np.ndarray) -> np.ndarray:
    if len(thumbnails) < 2:
        return np.empty(0, dtype=np.float64)
    costs = np.empty(len(thumbnails) - 1, dtype=np.float64)
    for index in range(len(costs)):
        costs[index] = _mae(thumbnails[index], thumbnails[index + 1])
    return costs


def _find_disruptive_returns(
    thumbnails: np.ndarray,
    hashes: np.ndarray,
    adjacent: np.ndarray,
    settings: AnalysisSettings,
    *,
    emit_event: ProgressCallback | None,
    cancel_check: CancelCheck | None,
) -> list[DuplicateMatch]:
    matches: list[DuplicateMatch] = []
    strict_similarity_count = 0
    rejected_by_context_count = 0
    total = len(thumbnails)
    for index in range(2, total - 1):
        _raise_if_cancelled(cancel_check)
        evaluation = _evaluate_disruptive_return(
            thumbnails,
            hashes,
            adjacent,
            settings,
            index,
        )
        if evaluation is None:
            continue
        match, rejected_by_context = evaluation
        if match is not None:
            matches.append(match)
            if match.acceptance_mode == "strict-known-lag":
                strict_similarity_count += 1
        elif rejected_by_context:
            rejected_by_context_count += 1
        if index % 128 == 0 or index == total - 2:
            _emit(
                emit_event,
                phase="analyzing",
                processed=index + 1,
                total=total,
                duplicates=len(matches),
            )
    _emit(
        emit_event,
        phase="analyzing",
        processed=total,
        total=total,
        duplicates=len(matches),
        strict_similarity_count=strict_similarity_count,
        rejected_by_context_count=rejected_by_context_count,
        message=(
            f"Найдено дёргающих возвратов: {len(matches)}; "
            f"по строгому совпадению известного лага: {strict_similarity_count}; "
            f"отклонено контекстом: {rejected_by_context_count}."
        ),
    )
    return matches


def _evaluate_disruptive_return(
    thumbnails: np.ndarray,
    hashes: np.ndarray,
    adjacent: np.ndarray,
    settings: AnalysisSettings,
    index: int,
) -> tuple[DuplicateMatch | None, bool] | None:
    candidate = _nearest_return_candidate(thumbnails, hashes, settings, index)
    if candidate is None:
        return None
    source_index, distance, hash_distance = candidate
    similarity_is_allowed = (
        distance <= settings.max_thumbnail_mae
        and hash_distance <= settings.max_hash_distance
    )
    if not similarity_is_allowed:
        return None, False

    left_jump = float(adjacent[index - 1])
    right_jump = float(adjacent[index])
    bypass_jump = _mae(thumbnails[index - 1], thumbnails[index + 1])
    jump_threshold = max(
        settings.max_thumbnail_mae,
        settings.jump_multiplier * distance,
    )
    jumps_are_disruptive = (
        left_jump > jump_threshold and right_jump > jump_threshold
    )
    if not jumps_are_disruptive:
        return None, False

    # Возвращаемся к целым суммам, чтобы округление средних не нарушило строгое неравенство.
    area = thumbnails[index].size
    numerator, denominator = settings.bypass_ratio.as_integer_ratio()
    context_is_smooth = (
        denominator * round(bypass_jump * area)
        < numerator * round(min(left_jump, right_jump) * area)
    )
    strict_known_lag = (
        index - source_index in settings.strict_return_lags
        and distance <= settings.strict_max_thumbnail_mae
        and hash_distance <= settings.strict_max_hash_distance
    )
    if not context_is_smooth and not strict_known_lag:
        return None, True
    acceptance_mode = "context" if context_is_smooth else "strict-known-lag"
    return (
        DuplicateMatch(
            source_index=source_index,
            duplicate_index=index,
            thumbnail_mae=distance,
            hash_distance=hash_distance,
            left_jump=left_jump,
            right_jump=right_jump,
            bypass_jump=bypass_jump,
            acceptance_mode=acceptance_mode,
        ),
        False,
    )


def _nearest_return_candidate(
    thumbnails: np.ndarray,
    hashes: np.ndarray,
    settings: AnalysisSettings,
    index: int,
) -> tuple[int, float, int] | None:
    start = max(0, index - settings.max_lookback)
    stop = index - 1
    if stop <= start:
        return None
    hamming = np.count_nonzero(hashes[start:stop] != hashes[index], axis=1)
    candidate_count = min(settings.candidate_count, len(hamming))
    nearest_offsets = np.argsort(hamming, kind="stable")[:candidate_count]
    candidate_indices = nearest_offsets + start
    candidate_distances = np.asarray(
        [_mae(thumbnails[candidate], thumbnails[index]) for candidate in candidate_indices]
    )
    best_offset = int(np.argmin(candidate_distances))
    return (
        int(candidate_indices[best_offset]),
        float(candidate_distances[best_offset]),
        int(hamming[int(nearest_offsets[best_offset])]),
    )


def _stable_cluster_order(
    pixel_keys: list[PixelKey], matches: list[DuplicateMatch]
) -> tuple[list[int], int]:
    groups = _DisjointSet(len(pixel_keys))
    for match in matches:
        groups.union(match.source_index, match.duplicate_index)
    components: dict[int, list[int]] = defaultdict(list)
    for index in range(len(pixel_keys)):
        components[groups.find(index)].append(index)
    # Обход по возрастанию уже задаёт порядок групп по первому появлению.
    cluster_count = sum(len(values) > 1 for values in components.values())

    # Сохраняем места изображений, назначая одинаковым кадрам имена в исходном порядке.
    sources: dict[PixelKey, list[int]] = defaultdict(list)
    for index in reversed(range(len(pixel_keys))):
        sources[pixel_keys[index]].append(index)
    order = [
        sources[pixel_keys[index]].pop()
        for component in components.values()
        for index in component
    ]
    return order, cluster_count


def _measure_order(
    thumbnails: np.ndarray, order: list[int], adjacent: np.ndarray
) -> dict[str, float]:
    reordered = np.empty(max(0, len(order) - 1), dtype=np.float64)
    for position in range(len(reordered)):
        reordered[position] = _mae(
            thumbnails[order[position]], thumbnails[order[position + 1]]
        )
    if not len(adjacent):
        return {
            "total_cost_before": 0.0,
            "total_cost_after": 0.0,
            "p95_before": 0.0,
            "p95_after": 0.0,
            "large_edges_before": 0.0,
            "large_edges_after": 0.0,
        }
    threshold = float(np.percentile(adjacent, 95))
    return {
        "total_cost_before": float(adjacent.sum()),
        "total_cost_after": float(reordered.sum()),
        "p95_before": threshold,
        "p95_after": float(np.percentile(reordered, 95)),
        "large_edges_before": float(np.count_nonzero(adjacent > threshold)),
        "large_edges_after": float(np.count_nonzero(reordered > threshold)),
    }


def _publish_plan(
    sequence: FrameSequence,
    csv_path: Path,
    metadata_path: Path,
    settings: AnalysisSettings,
    snapshot: list[dict[str, int | str]],
    snapshot_sha256: str,
    plan_id: str,
    order: list[int],
    matches: list[DuplicateMatch],
    cluster_count: int,
    moved_count: int,
    metrics: dict[str, float],
) -> None:
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(("position", "source_filename"))
    for position, source_index in enumerate(order):
        writer.writerow((position, sequence.frames[source_index].name))
    csv_text = output.getvalue()
    csv_digest = hashlib.sha256(csv_text.encode("utf-8")).hexdigest()
    csv_info: os.stat_result

    def publish_csv(fd: int | None, temporary: Path, target: Path) -> None:
        nonlocal csv_info
        csv_info = os.fstat(fd) if fd is not None else temporary.lstat()
        _publish_plan_file(sequence.folder, csv_path, fd, temporary, target)

    def publish_metadata(fd: int | None, temporary: Path, target: Path) -> None:
        _publish_plan_file(
            sequence.folder, csv_path, fd, temporary, target, expected_csv=(csv_info, csv_digest),
            transaction=transaction,
        )

    atomic_write_text(csv_path, csv_text, publish=publish_csv)
    metadata: dict[str, Any] = {
        "schema_version": 1,
        "algorithm_version": ALGORITHM_VERSION,
        "plan_id": plan_id,
        "base_transaction_id": sequence.base_transaction_id,
        "folder": str(sequence.folder),
        "naming_mode": sequence.naming_mode,
        "target_names": list(sequence.target_names),
        "frame_count": len(sequence.frames),
        "csv_sha256": csv_digest,
        "snapshot_sha256": snapshot_sha256,
        "snapshot": snapshot,
        "settings": settings.to_dict(),
        "summary": {
            "duplicate_count": len(matches),
            "strict_similarity_count": sum(
                match.acceptance_mode == "strict-known-lag" for match in matches
            ),
            "cluster_count": cluster_count,
            "moved_count": moved_count,
            **metrics,
        },
        "matches": [
            {
                "source_index": match.source_index,
                "duplicate_index": match.duplicate_index,
                "lag": match.duplicate_index - match.source_index,
                "thumbnail_mae": round(match.thumbnail_mae, 6),
                "hash_distance": match.hash_distance,
                "acceptance_mode": match.acceptance_mode,
            }
            for match in matches
        ],
    }
    replacing = os.name == "nt" and metadata_path.exists()
    try:
        with file_transaction() if replacing else nullcontext(None) as transaction:
            if transaction is None:
                atomic_write_json(metadata_path, metadata, publish=publish_metadata)
            else:
                atomic_write_json(metadata_path, metadata, publish_locked=publish_metadata, transaction=transaction)
    except OSError as exc:
        raise ValidationError(f"Недоступна атомарная запись метаданных {metadata_path}: {exc}") from exc


def _publish_plan_file(
    folder: Path, csv_path: Path, fd: int | None, temporary: Path, target: Path, *,
    expected_csv: tuple[os.stat_result, str] | None = None,
    transaction: FileTransaction | None = None,
) -> None:
    """Проверяет назначение после записи и удерживает соседнее имя до публикации."""
    peer = metadata_path_for(csv_path) if target == csv_path else csv_path
    _require_plan_destination(folder, csv_path)
    try:
        with protect_plan_peer(peer) if os.name == "nt" else nullcontext(True) as existed:
            if existed:
                _require_plan_destination(folder, csv_path)
            elif peer == csv_path:
                raise ValidationError("Перед записью метаданных исчез CSV.")
            if expected_csv is not None:
                info, digest = expected_csv
                if not os.path.samestat(info, csv_path.lstat()) or file_sha256(csv_path) != digest:
                    raise ValidationError("Перед записью метаданных CSV изменился.")
            if transaction is not None:
                _reserve_metadata(transaction, target)
            io_utils.install_prepared(fd, temporary, target, replace=target == csv_path and target.exists())
            if transaction is not None:
                transaction.commit()
    except OSError as exc:
        raise ValidationError(f"Не удалось опубликовать план {target}: {exc}") from exc


def _reserve_metadata(transaction: FileTransaction, target: Path) -> None:
    """Снимает старую запись внутри транзакции, пока внешнему процессу недоступна замена."""
    with transaction.open(target) as descriptor:
        if target.is_symlink():
            raise ValidationError("Путь метаданных не должен быть символьной ссылкой.")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            _reject_undo_metadata(stream.read())
        mark_for_deletion(descriptor)


def _require_plan_destination(folder: Path, csv_path: Path) -> None:
    if _check_plan_destination(folder, csv_path) != csv_path:
        raise ValidationError("За время анализа изменился путь результата.")


def _resolve_output_path(
    sequence: FrameSequence, output_csv: str | Path | None
) -> Path:
    path = sequence.folder / DEFAULT_PLAN_NAME if output_csv is None else expand_user_path(output_csv)
    if path.suffix.casefold() != ".csv":
        raise ValidationError("Путь результата должен иметь расширение .csv.")
    return _check_plan_destination(sequence.folder, path)


def _check_plan_destination(folder: Path, path: Path) -> Path:
    """Проверяет запрошенное имя и полное имя Windows до выбора соседних метаданных."""
    try:
        _check_plan_pair(path)
        parent = path.parent.resolve(strict=False)
        try:
            destination = path.resolve(strict=True)
        except FileNotFoundError:
            destination = parent / path.name
        if destination.name != path.name:
            _check_plan_pair(destination)
    except OSError as exc:
        raise ValidationError(f"Не удалось проверить путь результата {path}: {exc}") from exc
    state = (folder / STATE_DIRECTORY_NAME).resolve(strict=False)
    if parent.is_relative_to(state) or any(
        part.casefold() == STATE_DIRECTORY_NAME for part in (*path.parent.parts, *parent.parts)
    ):
        raise ValidationError("План нельзя записывать в служебный каталог транзакций.")
    return destination


def _check_plan_pair(path: Path) -> None:
    meta = metadata_path_for(path)
    if path.is_symlink() or meta.is_symlink():
        raise ValidationError("Путь результата не должен быть символьной ссылкой.")
    if path.suffix.casefold() != ".csv":
        raise ValidationError("Полное имя результата должно иметь расширение .csv.")
    if re.fullmatch(r"frame-sort-undo-[0-9a-f]{32}\.csv", path.name, re.IGNORECASE):
        raise ValidationError("Имя зарезервировано для обратного плана.")
    try:
        _reject_undo_metadata(meta.read_bytes())
    except FileNotFoundError:
        return


def _reject_undo_metadata(contents: bytes) -> None:
    try:
        data = json.loads(contents.decode("utf-8"))
    except (ValueError, RecursionError):
        # Повреждённые метаданные обычного плана допускают повторный анализ.
        return
    if isinstance(data, dict) and data.get("algorithm_version") == UNDO_VERSION:
        raise ValidationError("Анализ не может заменить обратный план.")


def sort_plan_id(
    settings: AnalysisSettings,
    snapshot_sha256: str,
    order: list[int],
    base_transaction_id: str | None,
) -> str:
    """Связывает сортировку со снимком, порядком кадров и поколением каталога."""
    payload = {
        "algorithm_version": ALGORITHM_VERSION,
        "base_transaction_id": base_transaction_id,
        "settings": settings.to_dict(),
        "snapshot_sha256": snapshot_sha256,
        "order": order,
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_settings(settings: AnalysisSettings) -> None:
    defaults = AnalysisSettings()
    if settings.bypass_ratio != defaults.bypass_ratio:
        raise ValidationError(f"Коэффициент обхода не соответствует {ALGORITHM_VERSION}.")
    if settings != defaults:
        raise ValidationError(f"Параметры анализа не соответствуют {ALGORITHM_VERSION}.")


def _mae(left: np.ndarray, right: np.ndarray) -> float:
    return float(np.mean(np.abs(left.astype(np.int16) - right.astype(np.int16))))


def _raise_if_cancelled(cancel_check: CancelCheck | None) -> None:
    if cancel_check is not None and cancel_check():
        raise AnalysisCancelledError("Анализ отменён пользователем.")


def _emit(callback: ProgressCallback | None, **event: Any) -> None:
    if callback is not None:
        callback(dict(event))


__all__ = ["ALGORITHM_VERSION", "DEFAULT_PLAN_NAME", "analyze_frames"]
