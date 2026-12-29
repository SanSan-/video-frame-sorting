"""Проверка входных кадров и атомарная запись текстовых артефактов."""

from __future__ import annotations

import hashlib
import io
import json
import ntpath
import os
import re
import stat
import tempfile
import uuid
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Literal, Mapping

from PIL import Image

from frame_sorter.exceptions import TransactionError, ValidationError
from frame_sorter.models import FrameEntry, FrameSequence
from frame_sorter.windows_files import (
    FileTransaction, mark_for_deletion, open_temporary, read_lock, rename_prepared, watch_directory, watch_files,
    windows_file,
)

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
    latest, history = _history_snapshot(root)
    frames = _collect_frame_paths(root)
    target_names, naming_mode = _build_target_names([frame.path for frame in frames])
    return FrameSequence(
        folder=root,
        frames=frames,
        target_names=target_names,
        naming_mode=naming_mode,
        base_transaction_id=latest.transaction_id if latest else None,
        transaction_generation=latest.generation if latest else 0,
        history=history,
    )


def _history_snapshot(folder: Path) -> tuple[TransactionRevision | None, frozenset[tuple[str, int, str]]]:
    latest = None
    history = set()
    for revision, data in completed_transactions(folder):
        # Смена содержимого не обязана менять идентификатор или номер поколения.
        history.add((revision.journal_path.name, revision.legacy_mtime_ns, snapshot_digest([data])))
        if latest is None or revision.order_key > latest.order_key:
            latest = revision
    return latest, frozenset(history)


def confirm_history(sequence: FrameSequence) -> None:
    """Сверяет историю перед переносом подготовленного журнала в рабочее имя."""
    with (
        watch_jpegs(sequence.folder, include_history=True) as changed,
        watch_directory(sequence.folder / STATE_DIRECTORY_NAME) as history_changed,
    ):
        _, history = _history_snapshot(sequence.folder)
        if history != sequence.history or changed() or history_changed():
            raise ValidationError("История переименований изменилась до начала транзакции.")


def confirm_sequence(sequence: FrameSequence) -> None:
    """Повторно сверяет историю, состав и точное написание имён под защитой JPEG."""
    folder = sequence.folder
    state = folder / STATE_DIRECTORY_NAME
    try:
        with ExitStack() as watches:
            changed = watches.enter_context(watch_directory(folder, subtree=True))
            history = watches.enter_context(watch_directory(state)) if state.is_dir() else None
            current = validate_frames_directory(folder)
            # В Windows равенство Path не гарантирует совпадения регистра имён.
            same_names = all(a.name == b.name for a, b in zip(sequence.frames, current.frames))
            # Сначала проверяем отдельную подписку на историю, в том числе вынесенную по ссылке.
            if current != sequence or not same_names or (history and history()) or changed():
                raise ValidationError("Каталог кадров или история переименований изменились во время проверки.")
    except OSError as exc:
        raise ValidationError(f"Не удалось проверить каталог кадров: {exc}") from exc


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


def _collect_frame_paths(root: Path) -> tuple[FrameEntry, ...]:
    """Фиксирует идентификатор каждого JPEG при перечислении каталога."""
    frames: list[FrameEntry] = []
    try:
        with os.scandir(root) as scanner:
            for entry in scanner:
                if Path(entry.name).suffix.casefold() in SUPPORTED_EXTENSIONS:
                    _validate_frame_entry(entry)
                    frames.append(_frame_entry(0, Path(entry.path)))
    except OSError as exc:
        raise ValidationError(f"Не удалось прочитать каталог {root}: {exc}") from exc
    if not frames:
        raise ValidationError(f"В каталоге нет кадров JPEG: {root}")
    frames.sort(key=lambda frame: natural_name_key(frame.name))
    if len({frame.name.casefold() for frame in frames}) != len(frames):
        raise ValidationError("Имена JPEG должны быть уникальны без учёта регистра.")
    return tuple(replace(frame, index=index) for index, frame in enumerate(frames))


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


def _frame_entry(index: int, path: Path) -> FrameEntry:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValidationError(f"Не удалось прочитать сведения о {path.name}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ValidationError(f"Ожидался обычный JPEG-файл: {path.name}")
    return FrameEntry(index, path, info.st_size, info.st_mtime_ns, (info.st_dev, info.st_ino))


@contextmanager
def watch_jpegs(folder: Path, *, include_history: bool = False) -> Iterator[Callable[[], bool]]:
    """В строгом режиме отслеживает также имя каталога истории у его родителя."""
    with watch_files(folder, lambda name: Path(name).suffix.casefold() in SUPPORTED_EXTENSIONS) as changed:
        if include_history:
            # Запись временного журнала может менять время каталога без смены имени.
            with watch_files(folder, lambda name: name.casefold() == STATE_DIRECTORY_NAME, names_only=True) as moved:
                yield lambda: changed() or moved()
        else:
            yield changed


@contextmanager
def protected_frames(sequence: FrameSequence) -> Iterator[None]:
    """Сверяет открытые без перехода по ссылкам записи с исходным обходом каталога."""
    with ExitStack() as locks:
        for frame in sequence.frames:
            try:
                if os.name == "nt":
                    locks.enter_context(read_lock(frame.path))
            except OSError as exc:
                raise ValidationError(f"Не удалось защитить JPEG {frame.name}: {exc}") from exc
            if _frame_entry(frame.index, frame.path) != frame:
                raise ValidationError(f"JPEG изменился после проверки каталога: {frame.name}")
        yield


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
    with protected_frames(sequence):
        return protected_frame_hashes(sequence)


def protected_frame_hashes(sequence: FrameSequence) -> dict[str, str]:
    """Декодирует и хеширует кадры внутри уже открытого protected_frames."""
    return {frame.name: _jpeg_hash(frame) for frame in sequence.frames}


def _jpeg_hash(frame: FrameEntry) -> str:
    try:
        with frame.path.open("rb") as stream:
            with Image.open(stream, formats=("JPEG",)) as image:
                if image.format != "JPEG":
                    raise ValidationError(f"Ожидался формат JPEG: {frame.name}")
                image.load()
            stream.seek(0)
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ValidationError(f"Не удалось проверить JPEG {frame.name}: {exc}") from exc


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
            if os.name == "nt":
                mark_for_deletion(self.fileno(), delete=False)
        except (Exception, KeyboardInterrupt):
            if not self.closed:
                with self:
                    if os.name != "nt":
                        on_stage(temporary, destination, self.fileno())
            raise

    def _create(self, temporary: Path) -> None:
        super().__init__(temporary, "x", opener=open_temporary if os.name == "nt" else None)


def _write_text(descriptor: int, text: str) -> None:
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="", closefd=False) as stream:
        stream.write(text)
        stream.flush()
        os.fsync(descriptor)


PublishFile = Callable[[int | None, Path, Path], None]


def install_prepared(
    descriptor: int | None, temporary: Path, target: Path, *, replace: bool = True,
) -> None:
    """Переносит сам открытый объект. При отказе чужое имя не очищается."""
    if descriptor is None:
        os.replace(temporary, target)
        return
    try:
        rename_prepared(descriptor, target, replace=replace)
    except (Exception, KeyboardInterrupt):
        # При исключении после успешного переноса нельзя удалить установленный журнал.
        with suppress(OSError):
            if os.path.samestat(temporary.lstat(), os.fstat(descriptor)):
                mark_for_deletion(descriptor)
        raise


@contextmanager
def _prepared_text(path: Path, text: str) -> Iterator[tuple[int | None, Path]]:
    """В Windows исключает повторное открытие временного имени между записью и переносом."""
    if os.name == "nt":
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        with windows_file(temporary, exclusive_create=True, delete=True) as descriptor:
            _write_text(descriptor, text)
            yield descriptor, temporary
        return

    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    owner = None
    try:
        try:
            owner = os.fstat(descriptor)
            _write_text(descriptor, text)
        finally:
            os.close(descriptor)
        if not os.path.samestat(temporary.lstat(), owner):
            raise ValidationError("После записи изменился временный файл.")
        yield None, temporary
    except (Exception, KeyboardInterrupt):
        with suppress(OSError):
            if owner is not None and os.path.samestat(temporary.lstat(), owner):
                temporary.unlink()
        raise


def atomic_write_text(
    path: Path, text: str, *,
    on_stage: Callable[[Path, Path, int], None] | None = None,
    on_prepare: Callable[[Path, Path], None] | None = None,
    on_publish: Callable[[Path, str], None] | None = None,
    before_replace: Callable[[], None] | None = None,
    publish: PublishFile | None = None,
) -> None:
    """Атомарно записывает UTF-8 без BOM в каталог назначения."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if on_stage is not None:
        # После регистрации уборкой управляет откат с проверкой идентификатора.
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        if on_prepare is not None:
            on_prepare(temporary, path)
        with _StagedFile(temporary, path, on_stage) as staged:
            _write_text(staged.fileno(), text)
        if os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path)
            temporary.unlink()
        if on_publish is not None:
            on_publish(path, text)
        return

    with _prepared_text(path, text) as (descriptor, temporary):
        if before_replace is not None:
            before_replace()
        (publish or install_prepared)(descriptor, temporary, path)


def atomic_write_json(
    path: Path, data: dict[str, Any], *,
    on_stage: Callable[[Path, Path, int], None] | None = None,
    on_prepare: Callable[[Path, Path], None] | None = None,
    on_publish: Callable[[Path, str], None] | None = None,
    before_replace: Callable[[], None] | None = None,
    publish: PublishFile | None = None,
    publish_locked: Callable[[int, Path, Path], None] | None = None,
    transaction: FileTransaction | None = None,
) -> None:
    """Атомарно записывает читаемый JSON как UTF-8 без BOM."""
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if publish_locked is not None:
        # Имя может быть занято заново сразу после переноса. Не удаляем по пути.
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        prepared = (
            transaction.open(temporary, create=True) if transaction
            else windows_file(temporary, exclusive_create=True, delete=True)
        )
        with prepared as descriptor:
            _write_text(descriptor, text)
            publish_locked(descriptor, temporary, path)
        return
    atomic_write_text(
        path, text,
        on_stage=on_stage, on_prepare=on_prepare, on_publish=on_publish, before_replace=before_replace,
        publish=publish,
    )


def metadata_path_for(csv_path: Path) -> Path:
    """Возвращает единое имя метаданных для CSV-плана."""
    return csv_path.with_suffix(".meta.json")


def read_artifact_json(path: Path) -> Any:
    """Читает JSON и отклоняет непарные суррогаты, которые декодер допускает в строках."""
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    if isinstance(data, dict) and "confirmation_pending" in data and path.match("transaction-*.json"):
        _read_confirmation(data)
    if re.search(r"\\u[dD][89a-fA-F]", text):
        # Экранированные пары разрешены. Проверяем уже декодированное значение.
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    return data


def _read_confirmation(data: dict[str, Any]) -> None:
    """Прерванный перенос статуса не открывает новую работу с каталогом."""
    pending = data["confirmation_pending"]
    if not isinstance(pending, int) or isinstance(pending, bool) or pending not in (0, 1):
        raise ValueError("Неверный признак завершения записи журнала.")
    if pending:
        status = data.get("status")
        if status == "completed":
            data["status"] = "verifying"
        elif status == "rolled_back":
            data["status"] = "rollback_sources"


def transaction_journals(folder: Path) -> list[Path]:
    """Отсутствие хранилища допустимо. Ошибка чтения даже части списка блокирует операции."""
    state_dir = folder / STATE_DIRECTORY_NAME
    try:
        try:
            state_dir.lstat()
        except FileNotFoundError:
            return []
        return [path for path in state_dir.iterdir() if path.match("transaction-*.json")]
    except OSError as exc:
        raise TransactionError(f"Не удалось получить список журналов {state_dir}: {exc}") from exc


def completed_transactions(folder: Path) -> Iterator[tuple[TransactionRevision, dict[str, Any]]]:
    """Читает журналы и блокирует работу до восстановления незавершённых транзакций."""
    for journal in transaction_journals(folder):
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
        revision = _transaction_revision(journal, data)
        _validate_journal_paths(folder, revision, data)
        yield revision, data


def _validate_journal_paths(
    folder: Path, revision: TransactionRevision, data: dict[str, Any]
) -> None:
    """Проверяет привязку к каталогу и синтаксис путей без доступа к исходному CSV."""
    journal = revision.journal_path.name
    if data.get("folder") != str(folder):
        raise TransactionError(f"Журнал {journal} содержит неверный путь folder.")
    if not _valid_journal_csv_path(data.get("csv_path")):
        raise TransactionError(f"Журнал {journal} содержит неверный путь csv_path.")
    expected = folder / f"frame-sort-undo-{revision.transaction_id}.csv"
    undo = data.get("undo_csv_path")
    if undo != str(expected) or not _valid_journal_csv_path(undo):
        raise TransactionError(f"Журнал {journal} содержит неверный путь undo_csv_path.")


def _valid_journal_csv_path(value: object) -> bool:
    # Предел Windows в 32 767 единиц UTF-16 включает завершающий ноль.
    if not isinstance(value, str) or len(value.encode("utf-16-le")) // 2 >= 32_767:
        return False
    # У расширенного пути Windows разделители и компоненты передаются буквально.
    # Path скрыл бы пустой компонент или точку ещё до проверки.
    if value[:4].replace("/", "\\") == "\\\\?\\" and (
        "/" in value or any(part in {"", ".", ".."} for part in value[4:].split("\\"))
    ):
        return False
    if ntpath.isreserved(value):
        return False
    path = Path(value)
    if not path.is_absolute() or path.suffix.casefold() != ".csv" or not value.endswith(path.name):
        return False
    return _valid_csv_drive(path.drive) and all(
        len(part.encode("utf-16-le")) // 2 <= 255 for part in path.parts[1:]
    )


def _valid_csv_drive(drive: str) -> bool:
    """isreserved пропускает букву диска и начальные компоненты сетевого пути."""
    drive = drive.removeprefix("\\\\?\\")
    if drive.endswith(":"):
        return re.fullmatch("[A-Za-z]:", drive) is not None
    if re.search(r'[\x00-\x1f*?"<>|:]', drive):
        return False
    if drive[:4].upper() == "UNC\\":
        address = drive[4:]
    elif drive.startswith("\\\\"):
        address = drive[2:]
    else:
        volume = r"Volume\{[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\}"
        return re.fullmatch(volume, drive, re.IGNORECASE | re.ASCII) is not None
    components = address.split("\\")
    return len(components) == 2 and all(
        part.rstrip(" .") and len(part.encode("utf-16-le")) // 2 <= 255 for part in components
    )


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
    "confirm_history",
    "confirm_sequence",
    "protected_frame_hashes",
    "transaction_journals",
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
    "watch_jpegs",
]
