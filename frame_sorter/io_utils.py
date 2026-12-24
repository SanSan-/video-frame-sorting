"""Проверка входных кадров и атомарная запись текстовых артефактов."""

from __future__ import annotations

import hashlib
import io
import json
import ntpath
import os
import re
import tempfile
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Literal, Mapping

from PIL import Image

from frame_sorter.exceptions import TransactionError, ValidationError
from frame_sorter.models import FrameEntry, FrameSequence

FRAME_NAME_RE = re.compile(
    r"^(?P<prefix>.+_)(?P<index>\d+)(?P<extension>\.jpe?g)$",
    re.IGNORECASE,
)
UNDO_VERSION = "undo-v1"
STATE_DIRECTORY_NAME = ".frame-sort-state"
SUPPORTED_EXTENSIONS = frozenset({".jpg", ".jpeg"})
_NATURAL_PART_RE = re.compile(r"(\d+)")


@dataclass(frozen=True)
class PlanExpectation:
    """Подтверждённая операция и идентификатор выбранной для отмены сортировки."""

    kind: Literal["sort", "undo"]
    transaction_id: str | None = None


@dataclass(frozen=True)
class TransactionRevision:
    """Порядок завершённых транзакций, включая журналы без номера поколения."""

    journal_path: Path
    transaction_id: str
    generation: int
    legacy_mtime_ns: int

    @property
    def order_key(self) -> tuple[int, int, str]:
        return self.generation, self.legacy_mtime_ns, self.journal_path.name


def validate_frames_directory(folder: str | Path) -> FrameSequence:
    """Проверяет один каталог и задаёт естественный исходный порядок JPEG."""
    root = _resolve_frames_root(folder)
    latest = max(
        (revision for revision, _ in completed_transactions(root)),
        key=lambda revision: revision.order_key,
        default=None,
    )
    paths = _collect_frame_paths(root)
    frames = _build_frame_entries(paths)
    target_names, naming_mode = _build_target_names(paths)
    return FrameSequence(
        folder=root,
        frames=frames,
        target_names=target_names,
        naming_mode=naming_mode,
        base_transaction_id=latest.transaction_id if latest else None,
        transaction_generation=latest.generation if latest else 0,
    )


def expand_user_path(value: str | Path) -> Path:
    """Раскрывает домашний каталог и объясняет отказ при недоступном профиле."""
    try:
        return Path(value).expanduser()
    except RuntimeError as exc:
        raise ValidationError(f"Не удалось определить домашний каталог для пути: {value}") from exc


def _resolve_frames_root(folder: str | Path) -> Path:
    """Разрешает и проверяет путь к каталогу кадров."""
    try:
        root = expand_user_path(folder).resolve(strict=True)
    except OSError as exc:
        raise ValidationError(f"Каталог не найден: {folder}") from exc
    if not root.is_dir():
        raise ValidationError(f"Ожидался каталог с кадрами: {root}")
    return root


def resolve_output_name(candidate: Path) -> Path:
    """Разрешает родительский каталог, оставляя конечную запись без перехода по ссылке."""
    try:
        return candidate.parent.resolve(strict=False) / candidate.name
    except (OSError, RuntimeError) as exc:
        raise ValidationError(f"Некорректный путь итогового видео: {candidate}") from exc


def output_name_occupied(path: Path) -> bool:
    """Даже ссылка на отсутствующий файл занимает имя результата."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ValidationError(f"Не удалось проверить имя итогового файла: {path}") from exc
    return True


def _collect_frame_paths(root: Path) -> list[Path]:
    """Собирает проверенные JPEG без рекурсивного обхода."""
    paths: list[Path] = []
    try:
        with os.scandir(root) as scanner:
            entries = list(scanner)
    except OSError as exc:
        raise ValidationError(f"Не удалось прочитать каталог {root}: {exc}") from exc
    for entry in entries:
        suffix = Path(entry.name).suffix.casefold()
        if suffix not in SUPPORTED_EXTENSIONS:
            continue
        _validate_frame_entry(entry)
        paths.append(Path(entry.path))
    if not paths:
        raise ValidationError(f"В каталоге нет кадров JPEG: {root}")
    paths.sort(key=lambda path: natural_name_key(path.name))
    if len({path.name.casefold() for path in paths}) != len(paths):
        raise ValidationError("Имена JPEG должны быть уникальны без учёта регистра.")
    return paths


def _validate_frame_entry(entry: os.DirEntry[str]) -> None:
    """Отвергает ссылки и необычные объекты с расширением JPEG."""
    try:
        if entry.is_symlink():
            raise ValidationError(
                f"Символическая ссылка JPEG не поддерживается: {entry.name}"
            )
        if not entry.is_file(follow_symlinks=False):
            raise ValidationError(f"Ожидался обычный JPEG-файл: {entry.name}")
    except OSError as exc:
        raise ValidationError(f"Не удалось проверить файл {entry.name}: {exc}") from exc


def _build_frame_entries(paths: list[Path]) -> tuple[FrameEntry, ...]:
    """Снимает метаданные каждого кадра в проверенном порядке."""
    frames: list[FrameEntry] = []
    for index, path in enumerate(paths):
        try:
            stat = path.stat()
        except OSError as exc:
            raise ValidationError(f"Не удалось прочитать сведения о {path.name}: {exc}") from exc
        frames.append(
            FrameEntry(index=index, path=path, size=stat.st_size, mtime_ns=stat.st_mtime_ns)
        )
    return tuple(frames)


def natural_name_key(name: str) -> tuple[tuple[tuple[int, object, int], ...], str]:
    """Упорядочивает по числам, затем по написанию равных чисел в имени."""
    parts: list[tuple[int, object, int]] = []
    for part in _NATURAL_PART_RE.split(name):
        if not part:
            continue
        if part.isdecimal():
            parts.append((1, int(part), len(part)))
        else:
            parts.append((0, part.casefold(), len(part)))
    return tuple(parts), name.casefold()


def safe_jpeg_name(name: object) -> bool:
    """Проверяет компонент пути Windows, в том числе предел в 255 единиц UTF-16."""
    if not isinstance(name, str) or ntpath.isreserved(name):
        return False
    path = Path(name)
    try:
        length = len(name.encode("utf-16-le")) // 2
    except UnicodeError:
        return False
    return path.name == name and length <= 255 and path.suffix.casefold() in SUPPORTED_EXTENSIONS


def _build_target_names(paths: list[Path]) -> tuple[tuple[str, ...], str]:
    """Сохраняет привычный числовой шаблон либо создаёт нейтральные имена."""
    matches = [FRAME_NAME_RE.fullmatch(path.name) for path in paths]
    if all(match is not None for match in matches):
        typed_matches = [match for match in matches if match is not None]
        prefixes = {match.group("prefix") for match in typed_matches}
        widths = {len(match.group("index")) for match in typed_matches}
        extensions = {match.group("extension").casefold() for match in typed_matches}
        if len(prefixes) == len(widths) == len(extensions) == 1:
            prefix = typed_matches[0].group("prefix")
            width = max(len(str(len(paths) - 1)), len(typed_matches[0].group("index")))
            extension = typed_matches[0].group("extension")
            return (
                tuple(f"{prefix}{position:0{width}d}{extension}" for position in range(len(paths))),
                "preserved-numeric-pattern",
            )
    width = max(5, len(str(len(paths) - 1)))
    return (
        tuple(
            f"frame_{position:0{width}d}{path.suffix}"
            for position, path in enumerate(paths)
        ),
        "generated-frame-pattern",
    )


def frame_snapshot(
    sequence: FrameSequence,
    content_hashes: Mapping[str, str] | None = None,
) -> list[dict[str, int | str]]:
    """Возвращает снимок имён, метаданных и необязательных SHA-256."""
    snapshot: list[dict[str, int | str]] = []
    for frame in sequence.frames:
        item: dict[str, int | str] = {
            "name": frame.name,
            "size": frame.size,
            "mtime_ns": frame.mtime_ns,
        }
        if content_hashes is not None:
            digest = content_hashes.get(frame.name)
            if digest is None:
                raise ValidationError(f"Не найден SHA-256 кадра: {frame.name}")
            item["sha256"] = digest
        snapshot.append(item)
    return snapshot


def frame_content_hashes(sequence: FrameSequence) -> dict[str, str]:
    """Считает SHA-256 содержимого каждого JPEG для проверки перед записью."""
    hashes = {}
    for frame in sequence.frames:
        try:
            with frame.path.open("rb") as stream:
                with Image.open(stream, formats=("JPEG",)) as image:
                    if image.format != "JPEG":
                        raise ValidationError(f"Ожидался формат JPEG: {frame.name}")
                stream.seek(0)
                hashes[frame.name] = hashlib.file_digest(stream, "sha256").hexdigest()
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
            raise ValidationError(f"Не удалось проверить JPEG {frame.name}: {exc}") from exc
    return hashes


def snapshot_digest(snapshot: Iterable[dict[str, Any]]) -> str:
    """Вычисляет стабильный отпечаток снимка каталога."""
    payload = json.dumps(
        list(snapshot), ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def file_sha256(path: Path) -> str:
    """Считает SHA-256 небольшого служебного файла."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class _StagedFile(io.FileIO):
    """Создаёт временный файл обратной пары и регистрирует до передачи вызывающему коду."""

    def __init__(
        self, temporary: Path, destination: Path, on_stage: Callable[[Path, Path, int], None],
    ) -> None:
        try:
            self._create(temporary)
            on_stage(temporary, destination, self.fileno())
        except (Exception, KeyboardInterrupt):
            if not self.closed:
                # Повторная регистрация идемпотентна. Занятое имя не открывалось.
                with self:
                    on_stage(temporary, destination, self.fileno())
            raise

    def _create(self, temporary: Path) -> None:
        super().__init__(temporary, "x")


def _write_text(descriptor: int, text: str) -> None:
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="", closefd=False) as stream:
        stream.write(text)
        stream.flush()
        os.fsync(descriptor)


def atomic_write_text(
    path: Path, text: str, *, on_stage: Callable[[Path, Path, int], None] | None = None
) -> None:
    """Атомарно записывает UTF-8 без BOM в каталог назначения."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if on_stage is not None:
        # После регистрации уборкой управляет откат с проверкой идентификатора.
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        with _StagedFile(temporary, path, on_stage) as staged:
            _write_text(staged.fileno(), text)
        if os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path)
            temporary.unlink()
        return

    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        try:
            _write_text(descriptor, text)
        finally:
            os.close(descriptor)
        os.replace(temporary, path)
    except (Exception, KeyboardInterrupt):
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise


def atomic_write_json(
    path: Path, data: dict[str, Any], *, on_stage: Callable[[Path, Path, int], None] | None = None
) -> None:
    """Атомарно записывает читаемый JSON как UTF-8 без BOM."""
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", on_stage=on_stage)


def metadata_path_for(csv_path: Path) -> Path:
    """Возвращает единое имя метаданных для CSV-плана."""
    return csv_path.with_suffix(".meta.json")


def read_artifact_json(path: Path) -> Any:
    """Читает JSON и отклоняет непарные суррогаты, которые декодер допускает в строках."""
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    if re.search(r"\\u[dD][89a-fA-F]", text):
        # Экранированные пары разрешены. Проверяем уже декодированное значение.
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    return data


def completed_transactions(folder: Path) -> Iterator[tuple[TransactionRevision, dict[str, Any]]]:
    """Читает журналы и блокирует работу до восстановления незавершённых транзакций."""
    state_dir = folder / STATE_DIRECTORY_NAME
    for journal in state_dir.glob("transaction-*.json"):
        try:
            data = read_artifact_json(journal)
        except (OSError, ValueError, RecursionError) as exc:
            raise TransactionError(
                f"Не удалось проверить журнал транзакции {journal}: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise TransactionError(f"Журнал {journal.name} не является объектом JSON.")
        if data.get("status") == "rolled_back":
            continue
        if data.get("status") != "completed":
            raise TransactionError(
                "Обнаружена незавершённая транзакция. Сначала требуется восстановление: "
                f"{journal}"
            )
        if "kind" in data and data["kind"] not in ("sort", "undo"):
            raise TransactionError(f"Журнал {journal.name} содержит неизвестный вид операции.")
        yield _transaction_revision(journal, data), data


def _transaction_revision(journal: Path, data: dict[str, Any]) -> TransactionRevision:
    transaction_id = data.get("transaction_id")
    if (
        not isinstance(transaction_id, str)
        or not transaction_id
        or journal.name != f"transaction-{transaction_id}.json"
    ):
        raise TransactionError(f"Журнал {journal.name} содержит неверный идентификатор.")
    if "generation" in data:
        generation = data["generation"]
        if not isinstance(generation, int) or isinstance(generation, bool) or generation < 1:
            raise TransactionError(f"Журнал {journal.name} содержит неверное поколение.")
        return TransactionRevision(journal, transaction_id, generation, 0)
    try:
        return TransactionRevision(journal, transaction_id, 0, journal.stat().st_mtime_ns)
    except OSError as exc:
        raise TransactionError(f"Не удалось проверить дату журнала {journal}: {exc}") from exc


__all__ = [
    "FRAME_NAME_RE",
    "STATE_DIRECTORY_NAME",
    "SUPPORTED_EXTENSIONS",
    "PlanExpectation",
    "TransactionRevision",
    "atomic_write_json",
    "atomic_write_text",
    "completed_transactions",
    "expand_user_path",
    "file_sha256",
    "frame_content_hashes",
    "frame_snapshot",
    "metadata_path_for",
    "natural_name_key",
    "output_name_occupied",
    "read_artifact_json",
    "resolve_output_name",
    "safe_jpeg_name",
    "snapshot_digest",
    "validate_frames_directory",
]
