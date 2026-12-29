"""Безопасная пересборка MP4 из проверенной последовательности JPEG-кадров."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field as dataclass_field
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from functools import cached_property
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterator

from PIL import Image

from frame_sorter.exceptions import FrameSorterError, ValidationError
from frame_sorter.io_utils import (
    confirm_sequence,
    expand_user_path,
    file_sha256,
    protected_frames,
    output_name_occupied,
    resolve_output_name,
    validate_frames_directory,
    watch_jpegs,
)
from frame_sorter.models import FrameSequence
from frame_sorter.mp4_times import set_track_dates
from frame_sorter.windows_files import mark_for_deletion, read_lock, windows_file

FFPROBE_TIMEOUT_SECONDS = 10 * 60
FFMPEG_TIMEOUT_SECONDS = 4 * 60 * 60
_VIDEO_TIME_BASE_DENOMINATOR = 90_000
_VIDEO_TICK = Fraction(1, _VIDEO_TIME_BASE_DENOMINATOR)
_VIDEO_TIME_BASE = f"1:{_VIDEO_TIME_BASE_DENOMINATOR}"
_MANIFEST_FRAME_RATE = str(_VIDEO_TIME_BASE_DENOMINATOR)
_TIMESTAMP_TOLERANCE = Decimal("0.001")
_STDERR_TAIL_LIMIT = 8 * 1024
_SOURCE_ROLE = "исходного"
_OUTPUT_ROLE = "итогового"
ProgressCallback = Callable[[dict[str, Any]], None]
logger = logging.getLogger(__name__)


class VideoRebuildError(FrameSorterError):
    """Ошибка запуска FFmpeg либо проверки созданного видео."""


class _FailureReason(Enum):
    """Причина отказа, установленная до сокращения диагностики."""

    READ_ERROR = "ошибка чтения входных данных"
    UNSUPPORTED_FORMAT = "несовместимость формата с MP4"
    OTHER = ""


class _CommandFailedError(VideoRebuildError):
    """Отказ внешнего процесса с сохранённой ограниченной диагностикой."""

    def __init__(self, message: str, reason: _FailureReason) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class VideoRebuildResult:
    """Проверенный результат атомарно завершённой пересборки."""

    folder: Path
    original_video: Path
    output_video: Path
    frame_count: int
    audio_copied: bool
    audio_timestamps_repaired: bool
    source_duration_seconds: float
    output_duration_seconds: float

    def to_dict(self) -> dict[str, Any]:
        """Возвращает сериализуемое представление для CLI и веб-интерфейса."""
        data = asdict(self)
        for key in ("folder", "original_video", "output_video"):
            data[key] = str(data[key])
        return data


@dataclass(frozen=True)
class _MediaProbe:
    """Минимальные проверенные сведения одного запуска ffprobe."""

    video_stream: dict[str, Any]
    video_frames: tuple[dict[str, Any], ...]
    audio_stream_count: int
    audio_stream: dict[str, Any] | None
    audio_frames: tuple[dict[str, Any], ...]
    reported_duration: Decimal | Fraction | None
    start_time: Decimal = Decimal(0)
    format_tags: dict[str, str] = dataclass_field(default_factory=dict)
    chapters: tuple[dict[str, Any], ...] = ()

    def duration_seconds(self, timing: _FrameTiming) -> Decimal:
        """Для вывода и лимита FFmpeg используем секунды, сохраняя точный резерв для AAC."""
        return timing.total_duration if self.reported_duration is None else _seconds(self.reported_duration)


@dataclass(frozen=True)
class _AudioTimestampRepair:
    """Параметры перенумерации AAC-пакетов без перекодирования звука."""

    sample_rate: int
    samples_per_packet: int


@dataclass(frozen=True)
class _FrameTiming:
    """Нормализованные метки времени и длительности кадров."""

    normalized_pts: tuple[Fraction, ...]
    durations: tuple[Decimal | Fraction, ...]
    start_offset: Fraction = Fraction(0)

    @cached_property
    def last_duration_ticks(self) -> int:
        """Одно значение для кодирования и последующей проверки пакета."""
        return _last_video_duration_ticks(self.durations[-1])

    @property
    def last_duration_seconds(self) -> Decimal:
        return _seconds(self.durations[-1])

    @property
    def encoded_last_duration(self) -> Decimal:
        return Decimal(self.last_duration_ticks) / _VIDEO_TIME_BASE_DENOMINATOR

    @property
    def total_duration(self) -> Decimal:
        return _seconds(self.normalized_pts[-1]) + self.last_duration_seconds


def rebuild_video(
    folder: str | Path,
    original_video: str | Path | None = None,
    output_video: str | Path | None = None,
    emit_event: ProgressCallback | None = None,
) -> VideoRebuildResult:
    """Пересобирает JPEG в новый MP4 с временной шкалой исходного видео."""
    return rebuild_sequence(validate_frames_directory(folder), original_video, output_video, emit_event)


def rebuild_sequence(
    sequence: FrameSequence,
    original_video: str | Path | None,
    output_video: str | Path | None,
    emit_event: ProgressCallback | None,
    original_folder: Path | None = None,
) -> VideoRebuildResult:
    """Сверяет переданные кадры, сохраняя пути результата относительно каталога пользователя."""
    folder = original_folder or sequence.folder
    source = _resolve_original_video(folder, original_video)
    output = _resolve_output_video(folder, source, output_video)
    with ExitStack() as protection:
        try:
            if os.name == "nt":
                protection.enter_context(read_lock(source))
            if not stat.S_ISREG(source.lstat().st_mode):
                raise VideoRebuildError(f"Исходный MP4 подменён: {source}")
        except OSError as exc:
            raise VideoRebuildError(f"Не удалось защитить исходный MP4: {source}") from exc
        return _rebuild_from_source(sequence, source, output, emit_event, folder)


def _rebuild_from_source(
    sequence: FrameSequence, source: Path, output: Path, emit_event: ProgressCallback | None,
    original_folder: Path,
) -> VideoRebuildResult:
    ffprobe = _resolve_tool("ffprobe")
    ffmpeg = _resolve_tool("ffmpeg")
    frame_count = len(sequence.frames)

    _emit(
        emit_event,
        phase="probing",
        processed=0,
        total=frame_count,
        message="Проверяется временная шкала исходного видео.",
    )
    source_probe = _probe_media(source, ffprobe, ffmpeg=ffmpeg)
    source_timing = _frame_timing(
        source_probe,
        expected_count=frame_count,
        output=False,
    )
    source_duration = source_probe.duration_seconds(source_timing)
    source_has_audio = source_probe.audio_stream_count > 0
    audio_timestamp_repair = _audio_timestamp_repair(source_probe)
    selected_duration = _selected_output_duration(source_probe, source_timing, audio_timestamp_repair)
    audio_stream_index = (
        _integer(source_probe.audio_stream.get("index"), "индекс аудиопотока")
        if source_probe.audio_stream is not None
        else None
    )
    _emit(
        emit_event,
        type="media_probe",
        role="source",
        phase="probing",
        processed=frame_count,
        total=frame_count,
        frame_count=frame_count,
        audio_stream_count=source_probe.audio_stream_count,
        container_duration_seconds=_decimal_text(source_duration),
        video_timeline_duration_seconds=_decimal_text(source_timing.total_duration),
        message=(
            f"Исходный MP4: кадров {frame_count}, видеоряд "
            f"{_decimal_text(source_timing.total_duration)} с, контейнер "
            f"{_decimal_text(source_duration)} с, аудиопотоков "
            f"{source_probe.audio_stream_count}."
            + (
                " Временные метки AAC расходятся с числом сэмплов; "
                "аудиодорожка будет нормализована без изменения числа сэмплов."
                if audio_timestamp_repair is not None
                else ""
            )
        ),
    )

    manifest: _TemporaryFile | None = None
    temporary: _TemporaryFile | None = None
    failure: FrameSorterError | None = None
    try:
        with _protected_inputs(sequence) as check_inputs:
            manifest, expected_digest = _write_concat_manifest(
                output.parent,
                tuple(frame.path for frame in sequence.frames),
                source_timing.durations,
            )
            temporary = _reserve_temporary_output(output)
            _emit(
                emit_event,
                phase="rebuilding",
                processed=0,
                total=frame_count,
                message="FFmpeg пересобирает видео во временный файл.",
            )
            with (
                manifest.protect(),
                temporary.protect(writable=True),
                _preserve_track_tags(source_probe, temporary),
            ):
                if file_sha256(manifest.path) != expected_digest:
                    raise VideoRebuildError("Список кадров FFmpeg изменился после записи.")
                _run_ffmpeg(
                    ffmpeg,
                    manifest.path,
                    source,
                    temporary.path,
                    source_timing,
                    source_duration,
                    audio_timestamp_repair,
                    audio_stream_index,
                    check_inputs,
                )
        with _publish_video(temporary, output):
            _emit(
                emit_event,
                phase="verifying_video",
                processed=0,
                total=frame_count,
                message="Созданное видео проверяется перед публикацией.",
            )
            output_probe = _probe_media(temporary.path, ffprobe)
            output_timing = _frame_timing(
                output_probe,
                expected_count=frame_count,
                output=True,
            )
            output_duration = output_probe.duration_seconds(output_timing)
            _emit(
                emit_event,
                type="media_probe",
                role="output",
                phase="verifying_video",
                processed=frame_count,
                total=frame_count,
                frame_count=len(output_probe.video_frames),
                audio_stream_count=output_probe.audio_stream_count,
                container_duration_seconds=_decimal_text(output_duration),
                video_timeline_duration_seconds=_decimal_text(output_timing.total_duration),
                message=(
                    f"Новый MP4: кадров {len(output_probe.video_frames)}, видеоряд "
                    f"{_decimal_text(output_timing.total_duration)} с, контейнер "
                    f"{_decimal_text(output_duration)} с, аудиопотоков "
                    f"{output_probe.audio_stream_count}."
                ),
            )
            _verify_rebuilt_video(
                source_probe=source_probe,
                source_timing=source_timing,
                source_duration=selected_duration,
                source_has_audio=source_has_audio,
                audio_timestamps_repaired=audio_timestamp_repair is not None,
                output_probe=output_probe,
                output_timing=output_timing,
                output_duration=output_duration,
            )
            if audio_timestamp_repair is not None:
                _verify_repaired_aac(
                    temporary.path, ffprobe, audio_timestamp_repair, len(source_probe.audio_frames),
                )
            if audio_stream_index is not None:
                _verify_audio_data(ffprobe, source, audio_stream_index, temporary.path)
        temporary = None
    except FrameSorterError as exc:
        failure = exc
        raise
    finally:
        _remove_temporary_file(manifest, failure)
        _remove_temporary_file(temporary, failure)

    _emit(
        emit_event,
        phase="completed",
        processed=frame_count,
        total=frame_count,
        output_video=str(output),
        message=f"Видео пересобрано: {output}",
    )
    return VideoRebuildResult(
        folder=original_folder,
        original_video=source,
        output_video=output,
        frame_count=frame_count,
        audio_copied=source_has_audio,
        audio_timestamps_repaired=audio_timestamp_repair is not None,
        source_duration_seconds=float(source_duration),
        output_duration_seconds=float(output_duration),
    )


@dataclass(frozen=True)
class _TemporaryFile:
    """Принадлежность пути определяется файлом, который был открыт при создании."""

    path: Path
    owner: os.stat_result

    def check_owner(self, descriptor: int | None = None) -> os.stat_result:
        current = self.path.lstat() if descriptor is None else os.fstat(descriptor)
        if not os.path.samestat(self.owner, current):
            raise VideoRebuildError(f"Временный файл подменён: {self.path}")
        return current

    @contextmanager
    def protect(self, *, writable: bool = False) -> Iterator[os.stat_result]:
        """В Windows запрещает удаление, а на этапе проверки ещё и запись."""
        with ExitStack() as stack:
            try:
                if os.name == "nt":
                    stack.enter_context(windows_file(self.path, writable=writable))
                current = self.check_owner()
            except OSError as exc:
                raise VideoRebuildError(f"Не удалось защитить временный файл: {self.path}") from exc
            yield current


@contextmanager
def _preserve_track_tags(source: _MediaProbe, temporary: _TemporaryFile) -> Iterator[None]:
    tags = {
        b"vide": _media_tags(source.video_stream, "видеопотока"),
        b"soun": _media_tags(source.audio_stream, "аудиопотока"),
    }
    try:
        yield
    except _CommandFailedError as exc:
        if any("timecode" in fields for fields in tags.values()):
            raise VideoRebuildError(f"Не удалось собрать MP4 с полем timecode. {exc}") from exc
        raise

    # FFmpeg присваивает дорожкам дату контейнера даже при раздельном копировании тегов.
    dates = {
        kind: fields["creation_time"] for kind, fields in tags.items()
        if "creation_time" in fields and fields["creation_time"] != source.format_tags.get("creation_time")
    }
    if dates:
        try:
            with temporary.path.open("r+b") as file:
                temporary.check_owner(file.fileno())
                set_track_dates(file, dates)
        except (OSError, ValueError, OverflowError) as exc:
            raise VideoRebuildError("Не удалось перенести поле creation_time дорожки MP4.") from exc


@contextmanager
def _publish_video(temporary: _TemporaryFile, output: Path) -> Iterator[None]:
    """Сохраняет защиту проверяемого файла до атомарного занятия выходного имени."""
    conflict = f"Итоговый файл появился во время пересборки и не будет перезаписан: {output}"
    with temporary.protect() as checked:
        yield
        if output_name_occupied(output):
            raise VideoRebuildError(conflict)
        try:
            current = temporary.check_owner()
            if (
                current.st_size != checked.st_size
                or current.st_mtime_ns != checked.st_mtime_ns
                or current.st_ctime_ns != checked.st_ctime_ns
            ):
                raise VideoRebuildError(f"Временный MP4 изменился при проверке: {temporary.path}")
            os.link(temporary.path, output)
        except FileExistsError as exc:
            raise VideoRebuildError(conflict) from exc
        except OSError as exc:
            raise VideoRebuildError(
                f"Не удалось опубликовать проверенное видео: {output}"
            ) from exc
    _remove_temporary_file(temporary)


def _resolve_original_video(folder: Path, value: str | Path | None) -> Path:
    candidate = folder.parent / f"{folder.name}.mp4" if value is None else expand_user_path(value)
    try:
        path = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValidationError(f"Исходное видео не найдено: {candidate}") from exc
    if not path.is_file() or path.suffix.casefold() != ".mp4":
        raise ValidationError(f"Ожидался исходный MP4-файл: {path}")
    return path


def _resolve_output_video(
    folder: Path,
    source: Path,
    value: str | Path | None,
) -> Path:
    candidate = (
        folder.parent / f"{folder.name}_sorted.mp4"
        if value is None
        else expand_user_path(value)
    )
    output = resolve_output_name(candidate)
    if output.suffix.casefold() != ".mp4":
        raise ValidationError("Путь итогового видео должен иметь расширение .mp4.")
    if _path_key(output) == _path_key(source):
        raise ValidationError("Итоговый файл не может совпадать с исходным видео.")
    if output_name_occupied(output):
        raise ValidationError(f"Итоговый файл уже существует: {output}")
    if not output.parent.is_dir():
        raise ValidationError(f"Каталог итогового видео не найден: {output.parent}")
    return output


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _resolve_tool(name: str) -> str:
    executable = shutil.which(name)
    if executable is None:
        raise ValidationError(
            f"Не найден {name}. Установите FFmpeg и добавьте его каталог в PATH."
        )
    return executable


def _probe_json(command: list[str]) -> dict[str, Any]:
    completed = _run_command(command, timeout=FFPROBE_TIMEOUT_SECONDS, operation="ffprobe")
    try:
        payload = json.loads(completed.stdout)
    except (TypeError, ValueError, RecursionError) as exc:
        raise VideoRebuildError("ffprobe вернул некорректный JSON.") from exc
    if not isinstance(payload, dict):
        raise VideoRebuildError("ffprobe вернул JSON неподдерживаемого вида.")
    return payload


def _check_container_format(format_data: Any, role: str) -> None:
    name = format_data.get("format_name") if isinstance(format_data, dict) else None
    if not isinstance(name, str) or {"mp4", "mov"}.isdisjoint(name.casefold().split(",")):
        raise VideoRebuildError(f"ffprobe не подтвердил формат MP4/MOV {role} видео.")


def _check_output_video(
    streams: list[dict[str, Any]], frames: tuple[dict[str, Any], ...],
) -> None:
    """Сверяет фактический видеопоток до публикации временного файла."""
    if len(streams) != 1:
        raise VideoRebuildError("В результате должен быть ровно один видеопоток.")
    stream = streams[0]
    if stream.get("codec_name") != "h264":
        raise VideoRebuildError("ffprobe не подтвердил кодек H.264 итогового видео.")
    reordered = stream.get("has_b_frames")
    if type(reordered) is not int or reordered != 0 or any(frame.get("pict_type") == "B" for frame in frames):
        raise VideoRebuildError("Не удалось подтвердить отсутствие B-кадров в итоговом видео.")


def _reported_duration(
    format_data: dict[str, Any], streams: list[Any], *, output: bool,
) -> Decimal | Fraction | None:
    """Сохраняет явный ноль результата для диагностики при проверке длительности."""
    duration = _finite_decimal(format_data.get("duration"))
    if duration is not None and (output or duration > 0):
        return duration
    durations = (_media_duration(stream) for stream in streams if isinstance(stream, dict))
    return max((value for value in durations if value is not None), default=None)


def _probe_media(path: Path, ffprobe: str, *, ffmpeg: str | None = None) -> _MediaProbe:
    command = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_entries",
        (
            "stream=index,codec_type,codec_name,has_b_frames,sample_rate,nb_frames,duration,duration_ts,"
            "start_time,time_base,avg_frame_rate,"
            "r_frame_rate:frame=media_type,stream_index,pict_type,pts,pts_time,"
            "best_effort_timestamp_time,pkt_duration_time,duration_time,duration,pkt_duration,"
            "nb_samples:format=duration,start_time,format_name"
            ":format_tags:stream_tags=language,handler_name,creation_time,timecode"
            ":chapter=time_base,start,end:chapter_tags=title"
        ),
        "-show_streams",
        "-show_frames",
        "-show_format",
        "-show_chapters",
        os.fspath(path),
    ]
    payload = _probe_json(command)
    output = ffmpeg is None
    format_data = payload.get("format")
    _check_container_format(format_data, _OUTPUT_ROLE if output else _SOURCE_ROLE)
    streams = payload.get("streams")
    frames = payload.get("frames")
    if not isinstance(streams, list) or not isinstance(frames, list):
        raise VideoRebuildError("ffprobe не вернул сведения о потоках и кадрах.")
    video_streams = [
        stream for stream in streams
        if isinstance(stream, dict) and stream.get("codec_type") == "video"
    ]
    if not video_streams:
        raise VideoRebuildError(f"В видео нет видеопотока: {path.name}")
    video_stream = video_streams[0]
    stream_index = _integer(video_stream.get("index"), "индекс видеопотока")
    video_frames = _stream_frames(frames, "video", stream_index)
    if output:
        _check_output_video(video_streams, video_frames)
    audio_streams = tuple(
        stream
        for stream in streams
        if isinstance(stream, dict) and stream.get("codec_type") == "audio"
    )
    audio_stream = (
        _select_audio_stream(path, audio_streams, ffmpeg)
        if ffmpeg is not None
        else next(iter(audio_streams), None)
    )
    audio_stream_index = (
        _optional_integer(audio_stream.get("index"))
        if audio_stream is not None
        else None
    )
    audio_frames = _stream_frames(frames, "audio", audio_stream_index)
    return _MediaProbe(
        video_stream=video_stream,
        video_frames=video_frames,
        audio_stream_count=len(audio_streams),
        audio_stream=audio_stream,
        audio_frames=audio_frames,
        reported_duration=_reported_duration(format_data, streams, output=output),
        format_tags=_media_tags(format_data, "контейнера"),
        chapters=_probe_chapters(payload),
        start_time=_finite_decimal(format_data.get("start_time")) or Decimal(0),
    )


def _media_tags(data: dict[str, Any] | None, label: str) -> dict[str, str]:
    tags = data.get("tags", {}) if isinstance(data, dict) else {}
    if not isinstance(tags, dict) or not all(isinstance(value, str) for value in tags.values()):
        raise VideoRebuildError(f"ffprobe вернул некорректные метаданные {label}.")
    return tags


def _probe_chapters(payload: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    chapters = payload.get("chapters", [])
    if not isinstance(chapters, list) or not all(isinstance(item, dict) for item in chapters):
        raise VideoRebuildError("ffprobe вернул некорректный список глав.")
    return tuple(chapters)


def _stream_frames(
    frames: list[Any], media_type: str, stream_index: int | None,
) -> tuple[dict[str, Any], ...]:
    return tuple(
        frame
        for frame in frames
        if isinstance(frame, dict)
        and frame.get("media_type") == media_type
        and _optional_integer(frame.get("stream_index")) == stream_index
    )


def _select_audio_stream(
    source: Path,
    streams: tuple[dict[str, Any], ...],
    ffmpeg: str,
) -> dict[str, Any] | None:
    """Выбирает первый поток, допускающий копирование в MP4 данным FFmpeg."""
    if not streams:
        return None
    rejection = ""
    with tempfile.TemporaryDirectory(prefix="frame-sort-audio-") as directory:
        temporary_output = Path(directory) / "audio.mp4"
        for stream in streams:
            stream_index = _integer(stream.get("index"), "индекс аудиопотока")
            if stream_index < 0:
                raise VideoRebuildError("ffprobe вернул отрицательный индекс аудиопотока.")
            command = [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-i", os.fspath(source), "-map", f"0:{stream_index}",
                "-map_metadata", "-1", "-map_chapters", "-1", "-c:a", "copy",
                "-frames:a", "1", "-f", "mp4", "-y", os.fspath(temporary_output),
            ]
            try:
                _run_command(command, timeout=FFPROBE_TIMEOUT_SECONDS, operation="ffmpeg")
            except _CommandFailedError as exc:
                if exc.reason is not _FailureReason.UNSUPPORTED_FORMAT:
                    raise
                rejection = str(exc)
            else:
                return stream
    raise VideoRebuildError(
        "Ни один аудиопоток не совместим с копированием в MP4 без перекодирования. "
        f"Последний отказ: {rejection}"
    )


_STREAM_END = r"(?:end(?:s|ed|ing)?|terminat(?:e[sd]?|ing|ion)|stop(?:s|ped|ping)?|clos(?:e[sd]?|ing|ure))"
_READ_ERROR = re.compile(
    r"input/output error|i/o error|partial file|moov atom not found|"
    r"corrupt packet|packet corrupt|invalid packet|"
    r"permission denied|no such file or directory|input buffer underrun|"
    rf"\b{_STREAM_END}\s+(?:prematurely|unexpectedly|abruptly|early|too (?:early|soon))\b|"
    rf"\b{_STREAM_END}\s+(?:well\s+)?(?:before|(?:earlier|sooner)\s+than)\b|"
    rf"\b(?:premature|unexpected|abrupt)(?:ly)?\s+(?:(?:stream|file)\s+)?{_STREAM_END}\b|"
    r"\bend of (?:the )?(?:stream|track) (?:was )?(?:reached|detected) (?:unexpectedly|abruptly)\b|"
    r"\bcut short\b|"
    r"end of file|short read|"
    r"\bEOF\b|read timeout|read timed out|incomplete input",
    re.IGNORECASE | re.ASCII,
)
_STREAM_SUBJECT = re.compile(r"\b(?:file|track|stream)\b", re.IGNORECASE | re.ASCII)
_END_WORD = re.compile(rf"\b{_STREAM_END}\b", re.IGNORECASE | re.ASCII)
_UNEXPECTED = re.compile(r"\b(?:unexpected|abrupt|premature)(?:ly)?\b", re.IGNORECASE | re.ASCII)
_TIME_VALUE = (
    r"\s*(?P<time>(?:\d{1,12}:[0-5]\d:)?\d{1,18}(?:\.\d{1,24})?)"
    r"(?:\s*(?P<unit>milliseconds?|ms|microseconds?|[uµμ]s|seconds?|secs?|s))?(?!\w|\.\d)"
)
_DURATION_LABEL = r"(?:expected|declared|advertised)"
_REPORT_TIME = re.compile(
    rf"\b(?:(?P<expected>{_DURATION_LABEL})(?:\s+(?:stream|track|file))?"
    r"(?:\s+(?:duration|end|length))?"
    r"(?:\s+(?:of|at|is|was))?(?:\s*[:=])?|at|after)" + _TIME_VALUE, re.IGNORECASE | re.ASCII,
)
_DURATION_CONTINUATION = re.compile(
    rf"(?:;|\r\n?|\n)(?=[ \t]*(?:\([ \t]*)?{_DURATION_LABEL}\b)|"
    r"(?<=,)(?:\r\n?|\n)(?=[ \t]*(?:stream|track|file)\b)", re.IGNORECASE | re.ASCII,
)
_SHORT_INPUT = re.compile(
    r"\b(?:premature(?:ly)?|truncated|interrupted|too (?:early|soon|short)|"
    r"\d+(?:\s*[a-zµμ]+)?\s+(?:early|short)|"
    r"(?:earlier|sooner|shorter) than|short of|"
    r"before(?: reaching)?(?: the| its)? (?:expected|declared|advertised|end))\b",
    re.IGNORECASE | re.ASCII,
)
_INPUT_OPERATION = re.compile(
    r"(?<![\\/])\b(?:read|reading|demux|demuxer|demuxing|decoding|input|packet|packets|"
    r"av_read_frame|avio_read|avformat_open_input|"
    r"seek|seeking|retrieving a packet)\b",
    re.IGNORECASE | re.ASCII,
)
_SIZE = r"\d+ (?:bytes?|[kmgt]i?b)"
_BYTE_COUNT = rf"(?: \({_SIZE}\))?"
_PACKETS = rf"\d+ packets?{_BYTE_COUNT}"
_LOG_SOURCE = re.compile(r"\[[\w#/.:,-]+(?: @ [0-9a-fx]+)?\]", re.IGNORECASE | re.ASCII)
_REPORT_PREFIX = re.compile(
    rf"^(?:{_LOG_SOURCE.pattern}\s+)?"
    r"(?:input stream #\d+:\d+(?: \(\w+\))?:\s+|total:\s+|statistics:\s+)?",
    re.IGNORECASE | re.ASCII,
)
_READ_ACTION = r"(?:(?:was|were|(?:has|have) been) )?(?:read|demuxed)"
_QUANTITY = rf"(?:{_PACKETS}|{_SIZE})"
_REPORT_MODIFIER = re.compile(r"\b(?:successfully|(?:a )?total of|in total|total)\b", re.IGNORECASE | re.ASCII)
_SOURCE_LABEL = r"(?: from (?:input file|(?:input )?stream #\d+:\d+))?"
_READ_SUMMARY = re.compile(
    rf"(?:read {_QUANTITY}|{_QUANTITY} {_READ_ACTION}{_BYTE_COUNT}){_SOURCE_LABEL}",
    re.IGNORECASE | re.ASCII,
)
_READ_COUNTER = re.compile(rf"{_QUANTITY}|\d+ seeks?", re.IGNORECASE | re.ASCII)
_DECODE_SUMMARY = re.compile(
    r"\d+ frames? decoded(?: \(\d+ samples?\))?",
    re.IGNORECASE | re.ASCII,
)
_ERROR_LABEL = r"(?:(?:decoding|read|reading) )?errors?"
_NO_ERRORS = re.compile(
    rf"0+ {_ERROR_LABEL}|{_ERROR_LABEL} ?[:=] ?0+",
    re.IGNORECASE | re.ASCII,
)
_INLINE_FIELDS = re.compile(rf"\(([^()]+)\)(?= {_READ_ACTION}\b)", re.IGNORECASE | re.ASCII)
_REPORT_SEPARATOR = re.compile(r"[,;()]|\.(?!\d)| (?:with|and) | ", re.IGNORECASE | re.ASCII)
_REPORT_FIELDS = (_READ_SUMMARY, _DECODE_SUMMARY, _NO_ERRORS, _READ_COUNTER)
_INPUT_FILE_LABEL = re.compile(r"input file #\d+ \(<path>\):", re.IGNORECASE | re.ASCII)
_FAILURE_WORD = re.compile(
    r"\b(?:error|errors|fail|failed|failure|cannot|can't|could not|unable|invalid|corrupt|corrupted|"
    r"truncated|truncation|incomplete|timeout|timed out|aborted|inaccessible|unreadable)\b",
    re.IGNORECASE | re.ASCII,
)
_UNSUPPORTED_FORMAT = re.compile(
    r"codec not currently supported in container|is not standard, to mux anyway set strict|"
    r"in MP4 support is experimental",
    re.IGNORECASE | re.ASCII,
)
_MUX_FOLLOWUP = re.compile(
    r"(?:could not find tag for codec|could not write header|error opening output files?|"
    r"error initializing output stream|(?<=conversion )failed)\b",
    re.IGNORECASE | re.ASCII,
)


def _independent_failure(stderr: str, start: int, end: int) -> bool:
    """Отделяет отказ записи заголовка MP4 от других ошибок в той же строке."""
    mux_error = False
    for word in _FAILURE_WORD.finditer(stderr, start, end):
        if _MUX_FOLLOWUP.match(stderr, word.start(), end):
            mux_error = True
        elif not mux_error or not stderr.startswith("Invalid argument", word.start(), end):
            return True
    return False


def _report_field(report: str, offset: int) -> re.Match[str] | None:
    for pattern in _REPORT_FIELDS:
        field = pattern.match(report, offset)
        if field:
            return field
    return None


def _valid_report_fields(report: str) -> bool:
    """Читает поля целиком, не отделяя значение от подписи и не пропуская остаток."""
    summary = False
    offset = 0
    while offset < len(report):
        separator = _REPORT_SEPARATOR.match(report, offset)
        if separator:
            offset = separator.end()
            continue
        field = _report_field(report, offset)
        if not field:
            return False
        offset = field.end()
        if offset < len(report) and not _REPORT_SEPARATOR.match(report, offset):
            return False
        summary |= field.re is not _READ_COUNTER
    return summary


def _is_read_report(line: str) -> bool:
    """Принимает только целую сводку без ошибок, включая счётчики кадров и сэмплов."""
    report = _REPORT_PREFIX.sub("", line.strip(), count=1)
    if _INPUT_FILE_LABEL.fullmatch(report):
        return True
    # Положение признака успеха и общего количества не меняет смысл отчёта.
    # Любые другие слова, включая отрицание и ошибки, остаются для полной проверки.
    report = " ".join(_REPORT_MODIFIER.sub(" ", report).split())
    report = report.replace(" )", ")").replace("( ", "(")
    # В «3 packets (3 KiB, 0 errors) were read» группа разделяет части одной фразы.
    report = _INLINE_FIELDS.sub(lambda m: "" if _valid_report_fields(m[1]) else m[0], report)
    return _valid_report_fields(" ".join(report.split()))


def _report_seconds(match: re.Match[str]) -> Fraction:
    parts = match["time"].split(":")
    value = Fraction(parts[-1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + value
    unit = (match["unit"] or "s").casefold()
    if unit.startswith(("ms", "milli")):
        return value / 1000
    if unit.startswith(("us", "μs", "micro")):
        return value / 1_000_000
    return value


def _short_duration(report: str) -> bool:
    """Сопоставляет соседние позицию и длительность в любом порядке, каждую только один раз."""
    previous = None
    for current in _REPORT_TIME.finditer(report):
        if previous is None or bool(previous["expected"]) == bool(current["expected"]):
            previous = current
            continue
        position, expected = (previous, current) if current["expected"] else (current, previous)
        if _report_seconds(position) < _report_seconds(expected):
            return True
        previous = None
    return False


def _stream_interrupted(message: str) -> bool:
    if not _STREAM_SUBJECT.search(message):
        return False
    if _SHORT_INPUT.search(message):
        return True
    if not _END_WORD.search(message):
        return False
    if _UNEXPECTED.search(message):
        return True
    return any(_short_duration(report) for report in message.split(";"))


def _duration_reports(stderr: str) -> str:
    """Повторный префикс того же источника не прерывает показания длительности."""
    previous = None
    lines = []
    for line in stderr.splitlines(keepends=True):
        content = line.lstrip(" \t")
        match = _LOG_SOURCE.match(content)
        source = match.group() if match else None
        if match and source == previous:
            line = content[match.end():]
        lines.append(line)
        previous = source
    reports = _REPORT_TIME.sub(lambda m: " ".join(m.group().split()), "".join(lines))
    return _DURATION_CONTINUATION.sub(" ", reports)


def _failure_reason(stderr: str) -> _FailureReason:
    """Сбой чтения важнее несовместимости независимо от порядка сообщений."""
    if _READ_ERROR.search(stderr):
        return _FailureReason.READ_ERROR
    # Сохраняем границы самостоятельных сводок. Переносы внутри показаний времени
    # и перед продолжением одного сообщения не должны разрывать пару.
    if _END_WORD.search(stderr):
        stderr = _duration_reports(stderr)
    independent_error = False
    # При уровне error сообщение о чтении нельзя списывать на несовместимость
    # кодека. Нейтральная статистика должна занимать всю строку.
    for line in re.finditer(r"[^\r\n]+", stderr):
        message = line.group()
        if _is_read_report(message):
            continue
        if _INPUT_OPERATION.search(message) or _stream_interrupted(message):
            return _FailureReason.READ_ERROR
        if _independent_failure(stderr, *line.span()):
            independent_error = True
    if not independent_error and _UNSUPPORTED_FORMAT.search(stderr):
        return _FailureReason.UNSUPPORTED_FORMAT
    return _FailureReason.OTHER


def _selected_output_duration(
    probe: _MediaProbe,
    timing: _FrameTiming,
    repair: _AudioTimestampRepair | None = None,
) -> Decimal:
    """Учитывает конец выбранного звука и видеоряд без начальной задержки."""
    if probe.audio_stream is None:
        return timing.total_duration
    if probe.audio_stream_count == 1 and timing.start_offset == 0:
        return probe.duration_seconds(timing)
    if repair is not None:
        audio_duration = Decimal(len(probe.audio_frames) * repair.samples_per_packet) / repair.sample_rate
        return max(timing.total_duration, audio_duration)
    audio_start = _finite_decimal(probe.audio_stream.get("start_time"))
    audio_start = probe.start_time if audio_start is None else audio_start
    duration = _media_duration(probe.audio_stream)
    if duration is not None:
        audio_end = audio_start + _seconds(duration)
    elif probe.audio_frames:
        last_frame = probe.audio_frames[-1]
        last_duration = _audio_frame_duration(last_frame, probe.audio_stream)
        if last_duration is None:
            raise VideoRebuildError("Не удалось определить длительность выбранного аудиопотока.")
        time_base = _positive_time_base(probe.audio_stream.get("time_base"))
        timestamp = _frame_timestamp(last_frame, len(probe.audio_frames) - 1, time_base)
        audio_end = _seconds(timestamp + last_duration)
    else:
        raise VideoRebuildError("Не удалось определить длительность выбранного аудиопотока.")
    return max(timing.total_duration, audio_end - probe.start_time)


def _audio_frame_duration(frame: dict[str, Any], stream: dict[str, Any]) -> Fraction | None:
    duration = _media_duration(stream, frame)
    if duration is not None:
        return duration
    samples = _audio_frame_samples(frame)
    sample_rate = _positive_audio_integer(stream.get("sample_rate"))
    return Fraction(samples, sample_rate) if samples and sample_rate else None


def _audio_timestamp_repair(probe: _MediaProbe) -> _AudioTimestampRepair | None:
    """Находит AAC, чьи пакетные PTS не соответствуют числу декодируемых сэмплов."""
    stream = probe.audio_stream
    frames = probe.audio_frames
    if (
        stream is None
        or not frames
        or str(stream.get("codec_name") or "").casefold() != "aac"
    ):
        return None
    duration = _media_duration(stream) or probe.reported_duration
    sample_rate = _positive_audio_integer(stream.get("sample_rate"))
    if duration is None or sample_rate is None:
        return None
    samples_per_packet = _audio_frame_samples(frames[0])
    if samples_per_packet is None or any(
        _audio_frame_samples(frame) != samples_per_packet for frame in frames
    ):
        return None
    try:
        time_base = _positive_time_base(stream.get("time_base"))
        first_timestamp = _frame_timestamp(frames[0], 0, time_base)
        last_timestamp = _frame_timestamp(frames[-1], len(frames) - 1, time_base)
    except VideoRebuildError:
        return None
    last_duration = _media_duration(stream, frames[-1]) or Fraction(samples_per_packet, sample_rate)
    duration = Fraction(duration)
    timestamp_duration = last_timestamp - first_timestamp + last_duration
    sample_duration = Fraction(len(frames) * samples_per_packet, sample_rate)
    sample_tolerance = max(Fraction(2, 1000), Fraction(1, sample_rate))
    timestamp_tolerance = max(Fraction(1, 10), duration / 200)
    if (
        abs(sample_duration - duration) <= sample_tolerance
        and abs(timestamp_duration - duration) > timestamp_tolerance
    ):
        return _AudioTimestampRepair(
            sample_rate=sample_rate,
            samples_per_packet=samples_per_packet,
        )
    return None


def _frame_timing(
    probe: _MediaProbe,
    *,
    expected_count: int,
    output: bool,
) -> _FrameTiming:
    actual_count = len(probe.video_frames)
    if actual_count != expected_count:
        message = (
            f"Проверка итогового видео не пройдена: ожидалось кадров {expected_count}, "
            f"получено {actual_count}."
            if output
            else (
                f"Число кадров исходного видео ({actual_count}) не совпадает "
                f"с числом JPEG ({expected_count})."
            )
        )
        error_type = VideoRebuildError if output else ValidationError
        raise error_type(message)

    time_base = _positive_time_base(probe.video_stream.get("time_base"))
    first = _frame_timestamp(probe.video_frames[0], 0, time_base)
    normalized = tuple(
        _frame_timestamp(frame, index, time_base) - first
        for index, frame in enumerate(probe.video_frames)
    )
    durations: list[Fraction] = []
    for index in range(expected_count - 1):
        duration = normalized[index + 1] - normalized[index]
        if duration <= 0:
            raise VideoRebuildError(
                f"Метки времени видеокадров не возрастают на позиции {index + 1}."
            )
        durations.append(duration)
    last = _last_frame_duration(probe, normalized, durations, output=output)
    return _FrameTiming(
        normalized_pts=normalized, durations=(*durations, last),
        start_offset=first - Fraction(probe.start_time),
    )


def _seconds(value: Fraction | Decimal) -> Decimal:
    if isinstance(value, Fraction):
        return Decimal(value.numerator) / value.denominator
    return value


def _frame_pts(
    frame: dict[str, Any], time_base: Fraction | None, *, allow_estimate: bool = False,
) -> Fraction | None:
    """При наличии исходных целых PTS не используем округлённые секунды ffprobe."""
    timestamp = _tick_time(frame.get("pts"), time_base)
    if timestamp is not None:
        return timestamp
    timestamp = frame.get("pts_time")
    if allow_estimate and timestamp in (None, "", "N/A"):
        timestamp = frame.get("best_effort_timestamp_time")
    value = _finite_decimal(timestamp)
    return Fraction(value) if value is not None else None


def _frame_timestamp(frame: dict[str, Any], position: int, time_base: Fraction | None) -> Fraction:
    value = _frame_pts(frame, time_base, allow_estimate=True)
    if value is not None:
        return value
    raise VideoRebuildError(
        f"ffprobe не вернул PTS либо best_effort_timestamp для кадра {position}."
    )


def _positive_time_base(value: Any) -> Fraction | None:
    if not isinstance(value, str):
        return None
    try:
        time_base = Fraction(value)
    except (ValueError, ZeroDivisionError):
        return None
    return time_base if time_base > 0 else None


def _tick_time(value: Any, time_base: Fraction | None) -> Fraction | None:
    """Принимает целую метку ffprobe без округления входного числа."""
    if isinstance(value, str):
        value = _optional_integer(value)
    return value * time_base if type(value) is int and time_base is not None else None


def _media_duration(
    stream: dict[str, Any], frame: dict[str, Any] | None = None, *, output: bool = False,
) -> Fraction | None:
    """Сначала проверяет точные длительности в шкале потока, затем округлённые секунды."""
    time_base = _positive_time_base(stream.get("time_base"))
    data = stream if frame is None else frame
    tick_keys = ("duration_ts",) if frame is None else ("duration", "pkt_duration")
    for key in tick_keys:
        exact = _tick_time(data.get(key), time_base)
        if exact is not None and (output or exact > 0):
            return exact
    second_keys = ("duration",) if frame is None else ("duration_time", "pkt_duration_time")
    for key in second_keys:
        seconds = _finite_decimal(data.get(key))
        if seconds is not None and (output or seconds > 0):
            return Fraction(seconds)
    return None


def _last_frame_duration(
    probe: _MediaProbe,
    normalized: tuple[Fraction, ...],
    previous_durations: list[Fraction],
    *,
    output: bool,
) -> Fraction:
    duration = _media_duration(probe.video_stream, probe.video_frames[-1], output=output)
    if duration is not None:
        return duration
    stream_duration = _media_duration(probe.video_stream, output=output)
    if stream_duration is not None:
        remainder = stream_duration - normalized[-1]
        if output or remainder > 0:
            return remainder
    if output:
        raise VideoRebuildError("Не удалось подтвердить длительность последнего кадра результата.")
    if previous_durations:
        return previous_durations[-1]
    rate = _positive_time_base(probe.video_stream.get("avg_frame_rate"))
    if rate is not None:
        return 1 / rate
    raise VideoRebuildError("Не удалось определить длительность единственного видеокадра.")


@contextmanager
def _protected_inputs(sequence: FrameSequence) -> Iterator[Callable[[], None]]:
    """Удерживает проверенные записи JPEG до завершения чтения кодировщиком."""
    try:
        with protected_frames(sequence), watch_jpegs(sequence.folder) as changed:
            def check_inputs() -> None:
                confirm_sequence(sequence)
                if changed():
                    raise ValidationError("Состав или метаданные JPEG изменились при запуске FFmpeg.")

            yield check_inputs
            # Изменение при создании процесса ещё можно обнаружить до публикации.
            check_inputs()
    except (ValidationError, PermissionError) as exc:
        raise VideoRebuildError(f"Не удалось обеспечить неизменность входов JPEG и FFmpeg: {exc}") from exc


def _write_concat_manifest(
    directory: Path,
    frames: tuple[Path, ...],
    durations: tuple[Decimal | Fraction, ...],
) -> tuple[_TemporaryFile, str]:
    if len(frames) != len(durations):
        raise VideoRebuildError("Число кадров и длительностей ffconcat не совпадает.")
    manifest = None
    digest = hashlib.sha256()
    option = f"option framerate {_MANIFEST_FRAME_RATE}\noption pattern_type none\n"
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", delete=False,
            prefix=".frame-sort-", suffix=".ffconcat", dir=directory,
        ) as stream:
            manifest = _TemporaryFile(Path(stream.name), os.fstat(stream.fileno()))
            def append_line(text: str) -> None:
                digest.update(text.encode("utf-8"))
                stream.write(text)

            append_line("ffconcat version 1.0\n")
            for frame, duration in zip(frames, _manifest_durations(durations), strict=True):
                append_line(_concat_file_line(frame) + "\n")
                append_line(option)
                append_line(f"duration {_decimal_text(duration)}\n")
            # Повтор задаёт конечную метку. trim удаляет его, setts задаёт длительность пакета.
            append_line(_concat_file_line(frames[-1]) + "\n")
            append_line(option)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException as exc:
        _remove_temporary_file(manifest, exc if isinstance(exc, FrameSorterError) else None)
        raise
    return manifest, digest.hexdigest()


def _manifest_durations(durations: tuple[Decimal | Fraction, ...]) -> Iterator[Decimal]:
    """Округляет границы интервалов, чтобы погрешность не накапливалась от кадра к кадру."""
    elapsed = Fraction(0)
    previous_us = 0
    for duration in durations:
        elapsed += Fraction(duration)
        end_us = round(elapsed * 1_000_000)
        yield Decimal(end_us - previous_us).scaleb(-6)
        previous_us = end_us


def _concat_file_line(path: Path) -> str:
    # Принудительный декодер MJPEG может извлечь вложение из PNG или TIFF.
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise VideoRebuildError(f"Ожидался обычный JPEG-файл: {path.name}")
        absolute = path.resolve(strict=True).as_posix()
        with Image.open(path, formats=("JPEG",)) as image:
            if image.format != "JPEG":
                raise VideoRebuildError(f"Ожидался формат JPEG: {path.name}")
            image.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise VideoRebuildError(f"Не удалось прочитать JPEG {path.name}: {exc}") from exc
    escaped = absolute.replace("'", "'\\''")
    return f"file '{escaped}'"


def _decimal_text(value: Decimal | Fraction) -> str:
    return format(value, "f")


def _reserve_temporary_output(output: Path) -> _TemporaryFile:
    descriptor, name = tempfile.mkstemp(
        prefix=f".{output.stem}.",
        suffix=".building.mp4",
        dir=output.parent,
    )
    try:
        return _TemporaryFile(Path(name), os.fstat(descriptor))
    finally:
        os.close(descriptor)


def _run_ffmpeg(
    ffmpeg: str,
    manifest: Path,
    source: Path,
    temporary_output: Path,
    timing: _FrameTiming,
    container_duration: Decimal,
    audio_timestamp_repair: _AudioTimestampRepair | None,
    audio_stream_index: int | None = None,
    before_start: Callable[[], None] | None = None,
) -> None:
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-xerror",
        "-f",
        "concat",
        "-safe",
        "0",
        "-codec:v",
        "mjpeg",
        "-i",
        os.fspath(manifest),
        "-i",
        os.fspath(source),
        "-map",
        "0:v:0",
        "-map_metadata",
        "1",
        "-map_metadata:s:v:0",
        "1:s:v:0",
        "-map_chapters",
        "1",
        "-vf",
        f"trim=end_frame={len(timing.normalized_pts)}",
        "-c:v",
        "libx264",
        "-bf",
        "0",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-fps_mode:v",
        "passthrough",
        "-enc_time_base:v",
        _VIDEO_TIME_BASE,
        "-video_track_timescale",
        str(_VIDEO_TIME_BASE_DENOMINATOR),
        "-bsf:v",
        _last_video_packet_duration_filter(len(timing.normalized_pts), timing.last_duration_ticks),
    ]
    if audio_stream_index is not None:
        command.extend(["-map", f"1:{audio_stream_index}", "-c:a", "copy"])
        command.extend(["-map_metadata:s:a:0", f"1:s:{audio_stream_index}"])
    if audio_timestamp_repair is not None:
        samples = audio_timestamp_repair.samples_per_packet
        sample_rate = audio_timestamp_repair.sample_rate
        command.extend(
            [
                "-bsf:a",
                (
                    f"setts=pts=N*{samples}:dts=N*{samples}:duration={samples}:"
                    f"time_base=1/{sample_rate}"
                ),
            ]
        )
    if audio_timestamp_repair is None:
        # Предел FFmpeg имеет микросекундную точность и должен включать последний пакет целиком.
        encoded_end = _seconds(timing.normalized_pts[-1]) + timing.encoded_last_duration
        output_limit = max(container_duration, timing.total_duration, encoded_end)
        if output_limit.as_tuple().exponent < -6:
            output_limit = output_limit.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
        command.extend(["-t", _decimal_text(output_limit)])
    command.extend(
        ["-movflags", "+faststart+use_metadata_tags", "-y", os.fspath(temporary_output)]
    )
    _run_command(command, timeout=FFMPEG_TIMEOUT_SECONDS, operation="ffmpeg", before_start=before_start)


def _last_video_packet_duration_filter(
    frame_count: int,
    duration_ticks: int,
) -> str:
    """Фиксирует длительность последнего H.264-пакета в шкале 1/90000."""
    if frame_count < 1:
        raise VideoRebuildError("Некорректна длительность последнего видеокадра.")
    last_packet = frame_count - 1
    return (
        "setts=duration="
        f"if(eq(N\\,{last_packet})\\,{duration_ticks}\\,DURATION)"
    )


def _last_video_duration_ticks(last_frame_duration: Decimal | Fraction) -> int:
    """Переводит длительность в единицы по 1/90000 с, округляя половину вверх."""
    if (
        isinstance(last_frame_duration, Decimal) and not last_frame_duration.is_finite()
    ) or last_frame_duration <= 0:
        raise VideoRebuildError("Некорректна длительность последнего видеокадра.")
    numerator, denominator = last_frame_duration.as_integer_ratio()
    ticks, remainder = divmod(numerator * _VIDEO_TIME_BASE_DENOMINATOR, denominator)
    return max(1, ticks + int(2 * remainder >= denominator))


def _run_command(
    command: list[str],
    *,
    timeout: int,
    operation: str,
    before_start: Callable[[], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    started_at = time.monotonic()
    logger.info("Запущен %s: %s", operation, subprocess.list2cmdline(command))
    if before_start is not None:
        before_start()
    try:
        completed = subprocess.run(
            command,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - started_at
        logger.error("%s превысил тайм-аут за %.3f с.", operation, elapsed)
        raise VideoRebuildError(
            f"{operation} не завершился за отведённое время."
        ) from exc
    except OSError as exc:
        raise VideoRebuildError(f"Не удалось запустить {operation}: {exc}") from exc
    elapsed = time.monotonic() - started_at
    # Все вызовы FFmpeg и ffprobe ограничены уровнем error. Даже при коде 0
    # декодер может сообщить о пропущенном кадре и вернуть неполные данные.
    stderr = completed.stderr or ""
    if completed.returncode != 0 or stderr.strip():
        # Имена каталогов в повторённой команде не являются признаками ошибки.
        reason = _failure_reason(_without_command_paths(stderr, command))
        detail = ": ".join(filter(None, (reason.value, _stderr_tail(stderr))))
        status = f"{operation} завершился с кодом {completed.returncode}"
        if completed.returncode == 0:
            status += " и сообщил об ошибке"
        logger.error(
            "%s за %.3f с: %s",
            status,
            elapsed,
            detail or "описание ошибки отсутствует",
        )
        suffix = f": {detail}" if detail else "."
        raise _CommandFailedError(f"{status}{suffix}", reason)
    logger.info("%s завершён успешно за %.3f с.", operation, elapsed)
    return completed


def _without_command_paths(stderr: str, command: list[str]) -> str:
    """Нормализует лишь копию диагностики для классификации, сохраняя исходный текст ошибки."""
    paths = {arg for arg in command[1:] if os.path.isabs(arg)}
    if os.name == "nt":
        paths = {path.replace("\\", "/") for path in paths}
        stderr = stderr.replace("\\", "/")
    for path in sorted(paths, key=len, reverse=True):
        if os.name == "nt":
            stderr = re.sub(re.escape(path), "<path>", stderr, flags=re.IGNORECASE)
        else:
            stderr = stderr.replace(path, "<path>")
    return stderr


def _stderr_tail(value: str | None) -> str:
    normalized = (value or "").strip()
    if len(normalized) <= _STDERR_TAIL_LIMIT:
        return normalized
    return "…" + normalized[-_STDERR_TAIL_LIMIT:]


def _verify_rebuilt_video(
    *,
    source_probe: _MediaProbe,
    source_timing: _FrameTiming,
    source_duration: Decimal,
    source_has_audio: bool,
    output_probe: _MediaProbe,
    output_timing: _FrameTiming,
    output_duration: Decimal,
    audio_timestamps_repaired: bool = False,
) -> None:
    _verify_audio_preserved(source_probe, output_probe, audio_timestamps_repaired)
    _verify_metadata(source_probe, output_probe)
    if source_has_audio and abs(output_timing.start_offset) > _TIMESTAMP_TOLERANCE:
        raise VideoRebuildError(
            "Проверка итогового видео не пройдена: метка первого видеокадра "
            "отличается от начала контейнера больше чем на 1 мс."
        )
    _verify_video_timestamps(source_timing, output_timing)
    _verify_last_frame_duration(source_timing, output_probe, output_timing)
    expected_video_duration = source_timing.total_duration
    video_tolerance = max(Decimal("0.050"), expected_video_duration * Decimal("0.002"))
    _verify_duration("видеоряда", output_timing.total_duration, expected_video_duration, video_tolerance)
    expected_container_duration = source_duration if source_has_audio else expected_video_duration
    container_tolerance = max(
        Decimal("0.100"),
        expected_container_duration * Decimal("0.01"),
    )
    _verify_duration("контейнера", output_duration, expected_container_duration, container_tolerance)


def _verify_metadata(source: _MediaProbe, output: _MediaProbe) -> None:
    """Сравнивает пользовательские данные, не включая их значения в диагностику."""
    technical = {"major_brand", "minor_version", "compatible_brands", "encoder"}
    for key, value in source.format_tags.items():
        if key not in technical and output.format_tags.get(key) != value:
            raise VideoRebuildError(f"Не сохранено поле метаданных контейнера {key}.")
    _verify_stream_tags(source.video_stream, output.video_stream, "видеопотока")
    if source.audio_stream is not None:
        _verify_stream_tags(source.audio_stream, output.audio_stream, "аудиопотока")

    if len(source.chapters) != len(output.chapters):
        raise VideoRebuildError("Изменилось число глав итогового видео.")
    pairs = zip(source.chapters, output.chapters, strict=True)
    for number, (before, after) in enumerate(pairs, start=1):
        if _chapter_content(before, number) != _chapter_content(after, number):
            raise VideoRebuildError(f"Не сохранены название, порядок или границы главы {number}.")


def _verify_stream_tags(
    source: dict[str, Any], output: dict[str, Any] | None, label: str
) -> None:
    expected = _media_tags(source, label)
    actual = _media_tags(output, label)
    for key in ("language", "handler_name", "creation_time", "timecode"):
        if key in expected and expected[key] != actual.get(key):
            raise VideoRebuildError(f"Не сохранено поле метаданных {label} {key}.")


def _chapter_content(
    chapter: dict[str, Any], number: int,
) -> tuple[str | None, Fraction, Fraction]:
    """Сопоставляет точные границы в секундах независимо от временной базы."""
    title = _media_tags(chapter, f"главы {number}").get("title")
    scale = _positive_time_base(chapter.get("time_base"))
    start = chapter.get("start")
    end = chapter.get("end")
    if scale is None or type(start) is not int or type(end) is not int or end < start:
        raise VideoRebuildError(f"Некорректные границы главы {number}.")
    return title, start * scale, end * scale


def _verify_duration[T: (Decimal, Fraction)](label: str, actual: T, expected: T, tolerance: T) -> None:
    delta = abs(actual - expected)
    if actual <= 0 or delta > tolerance:
        # В диагностике не округляем допуск в сторону увеличения.
        with localcontext(rounding=ROUND_DOWN):
            shown_tolerance = _seconds(tolerance)
        raise VideoRebuildError(
            f"Проверка итогового видео не пройдена: длительность {label} отличается "
            f"от ожидаемой: получено {_decimal_text(_seconds(actual))} с, ожидалось "
            f"{_decimal_text(_seconds(expected))} с, разница {_decimal_text(_seconds(delta))} с, "
            f"допуск {_decimal_text(shown_tolerance)} с."
        )


def _audio_packet_data(ffprobe: str, path: Path, selector: str) -> tuple[int, list[str]]:
    """Читает контрольные суммы пакетов выбранной дорожки без меток времени."""
    payload = _probe_json([
        ffprobe, "-v", "error", "-print_format", "json", "-select_streams", selector,
        "-count_packets", "-show_packets", "-show_data_hash", "sha256",
        "-show_entries", "stream=index,channels,nb_read_packets:packet=stream_index,data_hash",
        os.fspath(path),
    ])
    streams = payload.get("streams")
    if not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict):
        raise VideoRebuildError("Не подтверждена дорожка звуковых пакетов.")
    stream = streams[0]
    channels = _positive_audio_integer(stream.get("channels"))
    if channels is None:
        raise VideoRebuildError("Не подтверждено число звуковых каналов.")
    index = stream.get("index")
    if type(index) is not int or index < 0 or (selector != "a:0" and str(index) != selector):
        raise VideoRebuildError("Изменился индекс дорожки звуковых пакетов.")
    count = _positive_audio_integer(stream.get("nb_read_packets"))
    packets = payload.get("packets")
    if not isinstance(packets, list) or count != len(packets):
        raise VideoRebuildError("Не подтверждено число звуковых пакетов.")
    return channels, [_packet_digest(packet, index) for packet in packets]


def _packet_digest(packet: Any, stream_index: int) -> str:
    index = packet.get("stream_index") if isinstance(packet, dict) else None
    if type(index) is not int or index != stream_index:
        raise VideoRebuildError("Не подтверждена принадлежность звуковых пакетов.")
    digest = packet.get("data_hash")
    if not isinstance(digest, str) or not re.fullmatch(r"SHA256:[0-9a-fA-F]{64}", digest):
        raise VideoRebuildError("Не подтверждены контрольные суммы звуковых пакетов.")
    return digest.casefold()


def _verify_audio_data(ffprobe: str, source: Path, index: int, output: Path) -> None:
    channels, packets = _audio_packet_data(ffprobe, source, str(index))
    output_channels, output_packets = _audio_packet_data(ffprobe, output, "a:0")
    if output_channels != channels:
        raise VideoRebuildError("Изменилось число каналов выбранного аудиопотока.")
    if output_packets != packets:
        raise VideoRebuildError("Изменилось содержимое или порядок звуковых пакетов.")


def _verify_audio_preserved(
    source: _MediaProbe, output: _MediaProbe, timestamps_repaired: bool,
) -> None:
    expected = 1 if source.audio_stream_count else 0
    if output.audio_stream_count != expected:
        raise VideoRebuildError(
            f"Неверное число аудиопотоков в результате: {output.audio_stream_count} вместо {expected}."
        )
    if not expected:
        return
    source_codec, source_rate = _audio_parameters(source.audio_stream, _SOURCE_ROLE)
    output_codec, output_rate = _audio_parameters(output.audio_stream, _OUTPUT_ROLE)
    if source_codec != output_codec:
        raise VideoRebuildError("В результате изменился кодек выбранного аудиопотока.")
    if source_rate != output_rate:
        raise VideoRebuildError(
            "Изменилась частота дискретизации выбранного аудиопотока "
            f"({output_rate} вместо {source_rate} Гц)."
        )
    _verify_audio_counts(source, output)
    if not timestamps_repaired:
        _verify_copied_audio_timestamps(source, output)


def _audio_parameters(stream: dict[str, Any] | None, role: str) -> tuple[str, int]:
    if stream is None:
        raise VideoRebuildError(f"Не получены параметры {role} аудиопотока.")
    codec = stream.get("codec_name")
    if not isinstance(codec, str) or codec.strip().casefold() in ("", "unknown", "n/a"):
        raise VideoRebuildError(f"Неизвестен кодек {role} аудиопотока.")
    sample_rate = _positive_audio_integer(stream.get("sample_rate"))
    if sample_rate is None:
        raise VideoRebuildError(f"Неизвестна частота дискретизации {role} аудиопотока.")
    return codec.casefold(), sample_rate


def _verify_audio_counts(source: _MediaProbe, output: _MediaProbe) -> None:
    source_count = len(source.audio_frames)
    output_count = len(output.audio_frames)
    if source_count != output_count:
        raise VideoRebuildError(
            "Проверка итогового видео не пройдена: число аудиокадров отличается "
            f"от исходного ({output_count} вместо {source_count})."
        )
    if not source_count:
        raise VideoRebuildError("Нет аудиокадров для проверки выбранной дорожки.")
    source_samples = _audio_sample_count(source.audio_frames)
    output_samples = _audio_sample_count(output.audio_frames)
    if source_samples is None or output_samples is None:
        role = _SOURCE_ROLE if source_samples is None else _OUTPUT_ROLE
        raise VideoRebuildError(
            f"Невозможно установить число сэмплов {role} аудиопотока: "
            "отсутствует или некорректно значение nb_samples аудиокадра."
        )
    if output_samples != source_samples:
        raise VideoRebuildError(
            "Проверка итогового видео не пройдена: число аудиосэмплов отличается "
            f"от исходного ({output_samples} вместо {source_samples})."
        )


def _verify_copied_audio_timestamps(source: _MediaProbe, output: _MediaProbe) -> None:
    """Сравнивает метки в секундах относительно начала каждого контейнера."""
    frames = zip(source.audio_frames, output.audio_frames, strict=True)
    source_base = _positive_time_base((source.audio_stream or {}).get("time_base"))
    output_base = _positive_time_base((output.audio_stream or {}).get("time_base"))
    source_start = Fraction(source.start_time)
    output_start = Fraction(output.start_time)
    for index, (original, copied) in enumerate(frames):
        source_pts = _frame_pts(original, source_base)
        output_pts = _frame_pts(copied, output_base)
        if source_pts is None or output_pts is None:
            role = _SOURCE_ROLE if source_pts is None else _OUTPUT_ROLE
            raise VideoRebuildError(f"Неизвестна метка PTS {role} аудиокадра {index}.")
        expected = source_pts - source_start
        actual = output_pts - output_start
        if abs(actual - expected) > _TIMESTAMP_TOLERANCE:
            raise VideoRebuildError(
                f"Изменилась метка PTS аудиокадра {index}: получено {_decimal_text(actual)} с, "
                f"ожидалось {_decimal_text(expected)} с, допуск {_decimal_text(_TIMESTAMP_TOLERANCE)} с."
            )


def _aac_time_base(streams: Any) -> Fraction:
    match streams:
        case [{"time_base": str(value)}]:
            numerator, _, denominator = value.partition("/")
            left = _optional_integer(numerator)
            right = _optional_integer(denominator)
            if left is not None and right is not None and min(left, right) > 0:
                return Fraction(left, right)
    raise VideoRebuildError("ffprobe не вернул корректную временную базу исправленного аудиопотока AAC.")


def _aac_packet_ticks(packet: Any, field: str, index: int) -> int:
    value = packet.get(field) if isinstance(packet, dict) else None
    if not isinstance(value, int) or isinstance(value, bool):
        label = "длительность" if field == "duration" else field.upper()
        raise VideoRebuildError(f"Неизвестна или некорректна {label} пакета AAC {index}.")
    return value


def _verify_repaired_aac(
    path: Path, ffprobe: str, repair: _AudioTimestampRepair, expected_count: int,
) -> None:
    """Сверяет все метки и интервалы пакетов AAC со шкалой сэмплов от нуля."""
    payload = _probe_json([
        ffprobe, "-v", "error", "-print_format", "json", "-select_streams", "a:0",
        "-show_packets", "-show_entries", "packet=pts,dts,duration:stream=time_base",
        os.fspath(path),
    ])
    packets = payload.get("packets")
    if not isinstance(packets, list):
        raise VideoRebuildError("ffprobe не вернул список пакетов исправленной дорожки AAC.")
    if len(packets) != expected_count:
        raise VideoRebuildError(
            "Число пакетов AAC после исправления отличается от ожидаемого "
            f"({len(packets)} вместо {expected_count})."
        )
    time_base = _aac_time_base(payload.get("streams"))
    step = Fraction(repair.samples_per_packet, repair.sample_rate) / time_base
    for index, packet in enumerate(packets):
        expected_numerator = index * step.numerator
        for field in ("pts", "dts"):
            timestamp = _aac_packet_ticks(packet, field, index)
            if timestamp * step.denominator != expected_numerator:
                raise VideoRebuildError(
                    f"Неверная метка {field.upper()} пакета AAC {index}: "
                    f"получено {timestamp}, ожидалось {index * step} в единицах {time_base} с."
                )
        duration = _aac_packet_ticks(packet, "duration", index)
        if duration * step.denominator != step.numerator:
            _verify_duration(
                f"пакета AAC {index}",
                Decimal(duration * time_base.numerator) / time_base.denominator,
                Decimal(repair.samples_per_packet) / repair.sample_rate,
                Decimal(0),
            )


def _verify_video_timestamps(
    source_timing: _FrameTiming,
    output_timing: _FrameTiming,
) -> None:
    for position, (source_pts, output_pts) in enumerate(
        zip(
            source_timing.normalized_pts,
            output_timing.normalized_pts,
            strict=True,
        )
    ):
        if abs(output_pts - source_pts) > _TIMESTAMP_TOLERANCE:
            raise VideoRebuildError(
                "Проверка итогового видео не пройдена: метка времени кадра "
                f"{position} отличается от исходной."
            )


def _verify_last_frame_duration(
    source_timing: _FrameTiming,
    output_probe: _MediaProbe,
    output_timing: _FrameTiming,
) -> None:
    output_time_base = _positive_time_base(output_probe.video_stream.get("time_base"))
    if output_time_base != _VIDEO_TICK:
        raise VideoRebuildError(
            "Проверка итогового видео не пройдена: ffprobe не вернул корректную "
            f"временную базу видеопотока {_VIDEO_TICK}."
        )
    last_frame_duration_tolerance = _VIDEO_TICK / 2 + Fraction(1, 1_000_000)
    _verify_duration(
        "последнего кадра", Fraction(output_timing.durations[-1]),
        Fraction(source_timing.last_duration_ticks, _VIDEO_TIME_BASE_DENOMINATOR),
        last_frame_duration_tolerance,
    )


def _audio_frame_samples(frame: dict[str, Any]) -> int | None:
    return _positive_audio_integer(frame.get("nb_samples"))


def _positive_audio_integer(value: Any) -> int | None:
    """Проверяет частоту или число сэмплов без округления."""
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = _optional_integer(value)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return value


def _audio_sample_count(frames: tuple[dict[str, Any], ...]) -> int | None:
    total = 0
    for frame in frames:
        samples = _audio_frame_samples(frame)
        if samples is None:
            return None
        total += samples
    return total


def _integer(value: Any, label: str) -> int:
    parsed = _optional_integer(value)
    if parsed is None:
        raise VideoRebuildError(f"ffprobe вернул некорректный {label}.")
    return parsed


def _optional_integer(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _finite_decimal(value: Any) -> Decimal | None:
    if value in (None, "", "N/A"):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _remove_windows_file(temporary: _TemporaryFile) -> None:
    """Windows удаляет только проверенную ссылку при закрытии этого дескриптора."""
    with windows_file(temporary.path, delete=True) as descriptor:
        temporary.check_owner(descriptor)
        mark_for_deletion(descriptor)


def _remove_temporary_file(
    temporary: _TemporaryFile | None, failure: FrameSorterError | None = None,
) -> None:
    if temporary is None:
        return
    try:
        if os.name == "nt":
            _remove_windows_file(temporary)
        else:
            temporary.check_owner()
            temporary.path.unlink()
    except FileNotFoundError:
        return
    except (OSError, VideoRebuildError) as exc:
        message = f"Не удалось удалить временный файл {temporary.path}: {exc}"
        logger.warning("%s", message)
        if failure is not None:
            # Сохраняем исходный тип исключения, его причину и диагностику команды.
            failure.args = (f"{failure} {message}",)


def _emit(callback: ProgressCallback | None, **event: Any) -> None:
    if callback is not None:
        callback(dict(event))


__all__ = ["VideoRebuildError", "VideoRebuildResult", "rebuild_video"]
