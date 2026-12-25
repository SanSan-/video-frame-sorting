"""Единый доменный сервис для CLI и локального веб-интерфейса."""

from __future__ import annotations

import shutil
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable, Mapping

from frame_sorter.analysis import analyze_frames
from frame_sorter.exceptions import ValidationError
from frame_sorter.io_utils import (
    PlanExpectation,
    file_sha256,
    protected_frames,
    validate_frames_directory,
)
from frame_sorter.models import (
    AnalysisResult,
    AnalysisSettings,
    FrameSequence,
    RenamePreview,
    RenameResult,
)
from frame_sorter.renamer import CaptureFrames
from frame_sorter.renamer import apply_rename as _apply_rename
from frame_sorter.renamer import preview_rename as _preview_rename
from frame_sorter.renamer import recover_transaction
from frame_sorter.video import VideoRebuildResult, rebuild_sequence
from frame_sorter.video import rebuild_video as _rebuild_video

ProgressCallback = Callable[[dict[str, Any]], None]
CancelCheck = Callable[[], bool]


def analyze_folder(
    folder: str | Path,
    output_csv: str | Path | None = None,
    settings: AnalysisSettings | Mapping[str, Any] | None = None,
    *,
    emit_event: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> AnalysisResult:
    """Создаёт CSV сортировки для одного каталога."""
    active_settings = _coerce_settings(settings)
    return analyze_frames(
        folder,
        output_csv=output_csv,
        settings=active_settings,
        emit_event=emit_event,
        cancel_check=cancel_check,
    )


def preview_rename(
    folder: str | Path, csv_path: str | Path, *, expected: PlanExpectation | None = None,
    capture: CaptureFrames | None = None,
) -> RenamePreview:
    """Проверяет CSV без изменения исходных имён."""
    return _preview_rename(folder, csv_path, expected=expected, capture=capture)


def apply_rename(
    folder: str | Path,
    csv_path: str | Path,
    *,
    emit_event: ProgressCallback | None = None,
    expected: PlanExpectation | None = None,
) -> RenameResult:
    """Применяет CSV через файловую транзакцию."""
    return _apply_rename(folder, csv_path, emit_event=emit_event, expected=expected)


def rebuild_video(
    folder: str | Path,
    original_video: str | Path | None = None,
    output_video: str | Path | None = None,
    *,
    emit_event: ProgressCallback | None = None,
) -> VideoRebuildResult:
    """Пересобирает отсортированные JPEG в новый MP4 с исходным звуком."""
    return _rebuild_video(
        folder,
        original_video=original_video,
        output_video=output_video,
        emit_event=emit_event,
    )


def _capture_frames(
    resources: ExitStack, sequence: FrameSequence, expected_hashes: dict[str, str],
) -> FrameSequence:
    """Создаёт независимые файлы и связывает их с проверенным обратным планом."""
    directory = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="frame-sort-")))
    with protected_frames(sequence):
        for frame in sequence.frames:
            with frame.path.open("rb") as source, (directory / frame.name).open("xb") as target:
                shutil.copyfileobj(source, target)
        if validate_frames_directory(sequence.folder) != sequence:
            raise ValidationError("Сортировка изменилась при копировании кадров.")
    copied = validate_frames_directory(directory)
    resources.enter_context(protected_frames(copied))
    if {frame.name: file_sha256(frame.path) for frame in copied.frames} != expected_hashes:
        raise ValidationError("Копия кадров не соответствует подтверждённой сортировке.")
    return FrameSequence(
        folder=sequence.folder,
        frames=copied.frames,
        target_names=sequence.target_names,
        naming_mode=sequence.naming_mode,
        base_transaction_id=sequence.base_transaction_id,
        transaction_generation=sequence.transaction_generation,
    )


def rebuild_sorted_video(
    folder: Path,
    original_video: Path | None,
    output_video: Path | None,
    *,
    undo_csv: Path,
    expected: PlanExpectation,
    emit_event: ProgressCallback,
) -> VideoRebuildResult:
    """Фиксирует порядок при строгом просмотре и освобождает оригиналы до сборки."""
    if expected.kind != "undo" or not expected.transaction_id:
        raise ValidationError("Не указана подтверждающая транзакция сортировки.")
    with ExitStack() as resources:
        captured: list[FrameSequence] = []

        def capture(sequence: FrameSequence, hashes: dict[str, str]) -> None:
            captured.append(_capture_frames(resources, sequence, hashes))

        preview = preview_rename(folder, undo_csv, expected=expected, capture=capture)
        if len(captured) != 1:
            raise ValidationError("Не удалось зафиксировать проверенные кадры.")
        emit_event({
            "progress": 2,
            "message": f"Подтверждено отсортированных кадров: {preview.frame_count}. Сборка MP4 начата.",
        })
        return rebuild_sequence(captured[0], original_video, output_video, emit_event)


def _coerce_settings(
    settings: AnalysisSettings | Mapping[str, Any] | None,
) -> AnalysisSettings:
    if settings is None:
        return AnalysisSettings()
    if isinstance(settings, AnalysisSettings):
        return settings
    try:
        values = dict(settings)
        lags = values.get("strict_return_lags")
        if isinstance(lags, list):
            values["strict_return_lags"] = tuple(lags)
        return AnalysisSettings(**values)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Некорректные настройки анализа: {exc}") from exc


__all__ = [
    "analyze_folder",
    "apply_rename",
    "preview_rename",
    "recover_transaction",
    "rebuild_video",
    "rebuild_sorted_video",
]
