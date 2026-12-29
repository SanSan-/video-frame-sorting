"""Отказ при создании обратного плана и повторное восстановление по журналу."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from frame_sorter import io_utils, renamer, windows_files
from frame_sorter.exceptions import TransactionError, ValidationError
from frame_sorter.service import analyze_folder, apply_rename, preview_rename, recover_transaction
from tests.conftest import content_hashes


def _journal(folder: Path) -> Path:
    path, = (folder / io_utils.STATE_DIRECTORY_NAME).glob("transaction-*.json")
    return path


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _check_uncertain_owner(folder: Path, path: Path) -> None:
    before = path.read_bytes()
    for selected in (None, _journal(folder)):
        with pytest.raises(TransactionError, match="обратного плана"):
            recover_transaction(folder, selected)
        assert path.read_bytes() == before
        assert _read(_journal(folder))["status"] != "rolled_back"
        with pytest.raises(TransactionError, match="незавершённая"):
            analyze_folder(folder)

    path.rename(folder / "сохранено")
    recover_transaction(folder)
    assert _read(_journal(folder))["status"] == "rolled_back"


@pytest.mark.parametrize("part", ["csv", "meta.json"])
@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("replace", [False, True])
def test_changed_undo_part_prevents_completion(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
    part: str, published: bool, replace: bool,
) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    plan = analyze_folder(folder)
    operation = "rename" if os.name == "nt" else "link"
    publish = getattr(os, operation)
    replacement = folder / "посторонний"
    changed = {}

    def alter(path):
        data = path.read_bytes()
        if replace:
            # Точные копии планов не дают права удалять чужой файл.
            replacement.write_bytes(data)
            replacement.replace(path)
        else:
            path.write_bytes(b"!" + data[1:])
        changed["identity"] = renamer._file_identity(path)
        changed["bytes"] = path.read_bytes()

    def tamper(source, destination, *args, **kwargs):
        if not Path(destination).match(f"frame-sort-undo-*.{part}"):
            return publish(source, destination, *args, **kwargs)
        if not published:
            alter(source)
        publish(source, destination)
        if published:
            alter(destination)
        changed["path"] = destination

    with monkeypatch.context() as patch:
        patch.setattr(os, operation, tamper)
        with pytest.raises(TransactionError, match="обратного плана"):
            apply_rename(folder, plan.csv_path)

    assert content_hashes(folder) == original
    path = changed["path"]
    if replace:
        assert _read(_journal(folder))["status"] not in ("rolled_back", "completed")
        assert renamer._file_identity(path) == changed["identity"]
        assert path.read_bytes() == changed["bytes"]
        _check_uncertain_owner(folder, path)
    else:
        assert _read(_journal(folder))["status"] == "rolled_back"
        assert not path.exists()
    assert not list(folder.glob("frame-sort-undo-*"))
    assert not list(folder.glob(".frame-sort-undo-*.tmp"))
    result = apply_rename(folder, plan.csv_path)
    assert preview_rename(folder, result.undo_csv_path).frame_count == len(original)


@pytest.mark.skipif(os.name != "nt", reason="Проверка блокировки записи в Windows.")
def test_both_parts_protected_until_completion(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder)
    write = renamer.atomic_write_json
    attempts = []

    def try_to_change(path, data, **kwargs):
        if data.get("status") == "completed":
            for part in folder.glob("frame-sort-undo-*"):
                with pytest.raises(PermissionError):
                    part.write_bytes(b"unexpected")
                destination = part.with_suffix(".чужой")
                with pytest.raises(PermissionError):
                    part.rename(destination)
                attempts.append(part)
        write(path, data, **kwargs)

    monkeypatch.setattr(renamer, "atomic_write_json", try_to_change)
    result = apply_rename(folder, plan.csv_path)
    assert set(attempts) == {result.undo_csv_path, io_utils.metadata_path_for(result.undo_csv_path)}
    assert _read(result.journal_path)["status"] == "completed"
    assert preview_rename(folder, result.undo_csv_path).frame_count == len(content_hashes(folder))


@pytest.mark.parametrize("part", ["csv", "meta.json"])
@pytest.mark.parametrize("damaged_intent", [False, True])
def test_process_exits_before_file_registration(
    frame_directory: Path, part: str, damaged_intent: bool,
) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    plan = analyze_folder(folder)
    # Немедленное завершение процесса исключает обработчики исключений и закрытие из finally.
    program = """
import os, sys
from frame_sorter import io_utils
from frame_sorter.service import apply_rename

create = io_utils._StagedFile._create
def crash(stream, path):
    create(stream, path)
    if path.match(f".frame-sort-undo-*.{sys.argv[3]}.*.tmp"):
        os._exit(90)

io_utils._StagedFile._create = crash
apply_rename(sys.argv[1], sys.argv[2])
"""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", program, folder, plan.csv_path, part],
        timeout=60, check=False,
    )

    assert result.returncode == 90
    record = _read(_journal(folder))
    stage = folder / record["undo_stages"][f"frame-sort-undo-{record['transaction_id']}.{part}"]
    if os.name == "nt":
        assert not stage.exists()
        stage.write_bytes(b"foreign")
    assert stage.name not in record.get("undo_files", {})
    assert stage.name in record["undo_stages"].values()
    if damaged_intent:
        name = f"frame-sort-undo-{record['transaction_id']}.{part}"
        record["undo_stages"][name] = f".{name}.{'0' * 32}.tmp"
        io_utils.atomic_write_json(_journal(folder), record)
    _check_uncertain_owner(folder, stage)
    assert content_hashes(folder) == original
    assert not list(folder.glob("frame-sort-undo-*"))


def _interrupt_registered(folder: Path, patch: pytest.MonkeyPatch) -> Path:
    plan = analyze_folder(folder)
    write = io_utils._write_text

    def stop(descriptor, text):
        if text.startswith("position,source_filename"):
            raise SystemExit
        write(descriptor, text)

    with patch.context() as context:
        context.setattr(io_utils, "_write_text", stop)
        with pytest.raises(SystemExit):
            apply_rename(folder, plan.csv_path)
    temporary, = folder.glob(".frame-sort-undo-*.csv.*.tmp")
    assert temporary.name in _read(_journal(folder))["undo_files"]
    return temporary


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("missing", ["all", "entry", "legacy"])
def test_lost_ownership_blocks_completion(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, missing: str, published: bool,
) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    temporary = _interrupt_registered(folder, monkeypatch)
    journal = _journal(folder)
    data = _read(journal)
    if published:
        final = folder / f"frame-sort-undo-{data['transaction_id']}.csv"
        temporary = temporary.rename(final)
    if missing == "entry":
        del data["undo_files"][temporary.name]
    else:
        del data["undo_files"]
    if missing == "legacy":
        data.pop("undo_stages", None)
    io_utils.atomic_write_json(journal, data)
    _check_uncertain_owner(folder, temporary)
    assert content_hashes(folder) == original


@pytest.mark.parametrize("explicit", [False, True])
def test_linked_state_directory_cleans_only_frame_folder(
    frame_directory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    state = tmp_path / "журналы"
    state.mkdir()
    try:
        (folder / io_utils.STATE_DIRECTORY_NAME).symlink_to(state, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows не разрешила создание символьной ссылки.")
        raise
    temporary = _interrupt_registered(folder, monkeypatch)
    foreign = state.parent / temporary.name
    foreign.write_bytes(b"foreign")
    journal = _journal(folder)
    recover_transaction(folder, journal if explicit else None)
    assert not temporary.exists()
    assert foreign.read_bytes() == b"foreign"
    assert content_hashes(folder) == original
    assert _read(journal)["status"] == "rolled_back"


@pytest.mark.skipif(os.name != "nt", reason="Удаление по дескриптору Windows.")
def test_replacement_after_identity_check_is_excluded(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = frame_directory
    stage = _interrupt_registered(folder, monkeypatch)
    foreign = folder / "другой.csv"
    foreign.write_bytes(b"foreign")
    identity = renamer._file_identity
    checked = []

    def replace(file):
        result = identity(file)
        if result == expected:
            checked.append(file)
            with pytest.raises(PermissionError):
                foreign.replace(stage)
        return result

    expected = identity(stage)
    monkeypatch.setattr(renamer, "_file_identity", replace)
    recover_transaction(folder)
    assert checked
    assert not stage.exists()
    assert foreign.read_bytes() == b"foreign"
    assert _read(_journal(folder))["status"] == "rolled_back"


def test_replacement_before_cleanup_blocks_recovery(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = frame_directory
    stage = _interrupt_registered(folder, monkeypatch)
    foreign = folder / "другой.csv"
    foreign.write_bytes(b"foreign")
    foreign.replace(stage)
    _check_uncertain_owner(folder, stage)
    assert (folder / "сохранено").read_bytes() == b"foreign"


def test_legacy_registration_allows_cleanup(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = _interrupt_registered(frame_directory, monkeypatch)
    journal = _journal(frame_directory)
    data = _read(journal)
    del data["undo_stages"]
    io_utils.atomic_write_json(journal, data)
    foreign = stage.with_suffix(".сосед.tmp")
    foreign.write_bytes(b"other")

    recover_transaction(frame_directory)
    assert not stage.exists()
    assert foreign.read_bytes() == b"other"
    assert _read(journal)["status"] == "rolled_back"


def test_intended_name_must_match_registered_stage(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = _interrupt_registered(frame_directory, monkeypatch)
    journal = _journal(frame_directory)
    data = _read(journal)
    name, = data["undo_stages"]
    data["undo_stages"][name] = f".{name}.{'0' * 32}.tmp"
    io_utils.atomic_write_json(journal, data)

    with pytest.raises(TransactionError, match="обратного плана"):
        recover_transaction(frame_directory)
    assert stage.exists()
    assert _read(journal)["status"] != "rolled_back"


@pytest.mark.parametrize("lost_identity", [False, True])
def test_wrong_name_in_both_registrations_cannot_hide_remaining_file(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, lost_identity: bool,
) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    stage = _interrupt_registered(folder, monkeypatch)
    journal = _journal(folder)
    record = _read(journal)
    name, = record["undo_stages"]
    wrong = f".{name}.{'0' * 32}.tmp"
    record["undo_stages"][name] = wrong
    record["undo_files"][wrong] = record["undo_files"].pop(stage.name)
    if lost_identity:
        record["undo_files"][wrong] = record["undo_files"][name] = []
    io_utils.atomic_write_json(journal, record)
    other = stage.with_suffix(".сосед.tmp")
    other.write_bytes(b"foreign")

    _check_uncertain_owner(folder, stage)

    assert other.read_bytes() == b"foreign"
    assert content_hashes(folder) == original


@pytest.mark.parametrize("published", [False, True])
def test_similar_unrelated_stage_does_not_block_identified_owner(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, published: bool,
) -> None:
    folder = frame_directory
    stage = _interrupt_registered(folder, monkeypatch)
    journal = _journal(folder)
    name, = _read(journal)["undo_stages"]
    other = folder / f".{name}.{'0' * 32}.tmp"
    other.write_bytes(b"foreign")
    if published:
        stage = stage.rename(folder / name)

    recover_transaction(folder)

    assert not stage.exists()
    assert other.read_bytes() == b"foreign"
    assert _read(journal)["status"] == "rolled_back"


@pytest.mark.parametrize("published", [False, True])
def test_contradictory_ownership_prevents_removing_foreign_stage(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, published: bool,
) -> None:
    folder = frame_directory
    stage = _interrupt_registered(folder, monkeypatch)
    journal = _journal(folder)
    data = _read(journal)
    saved = stage.rename(folder / "исходный")
    if published:
        name, = data["undo_stages"]
        stage = folder / name
    stage.write_bytes(b"foreign")
    data["undo_files"][stage.name] = renamer._file_identity(stage)
    io_utils.atomic_write_json(journal, data)

    with pytest.raises(TransactionError, match="обратного плана"):
        recover_transaction(folder)

    assert stage.read_bytes() == b"foreign"
    assert saved.is_file()
    assert _read(journal)["status"] != "rolled_back"


@pytest.mark.skipif(os.name != "nt", reason="Проверка дескриптора ссылки Windows.")
def test_stage_link_cannot_redirect_cleanup(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = _interrupt_registered(frame_directory, monkeypatch)
    saved = stage.rename(frame_directory / "оригинал")
    try:
        stage.symlink_to(saved)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows не разрешила создание символьной ссылки.")
        raise

    with pytest.raises(TransactionError, match="обратного плана"):
        recover_transaction(frame_directory)
    assert saved.is_file()
    assert stage.is_symlink()
    assert _read(_journal(frame_directory))["status"] != "rolled_back"


@pytest.mark.parametrize("explicit", [True, False])
def test_failed_completion_before_rollback_keeps_recovery_possible(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    from frame_sorter.web.workflow import inspect_folder_artifacts

    folder = frame_directory
    original = content_hashes(folder)
    plan = analyze_folder(folder)
    write = renamer.atomic_write_json
    obstacles = []

    def interrupt(path: Path, data: dict, **kwargs) -> None:
        if data.get("status") == "completed" and not obstacles:
            obstacle = folder / f".frame-sort-{data['transaction_id']}-00123456.tmp"
            obstacle.write_bytes(b"foreign")
            obstacles.append(obstacle)
            raise OSError("Ошибка записи завершения")
        write(path, data, **kwargs)

    monkeypatch.setattr(renamer, "atomic_write_json", interrupt)
    with pytest.raises(TransactionError, match="автоматический откат"):
        apply_rename(folder, plan.csv_path)
    journal = _journal(folder)
    assert _read(journal)["status"] == "verifying"
    assert _read(journal)["rollback_error"]
    assert not any(inspect_folder_artifacts(folder)["actions"].values())
    with pytest.raises(TransactionError, match="незавершённая"):
        analyze_folder(folder)
    with pytest.raises(TransactionError):
        recover_transaction(folder, journal if explicit else None)
    obstacle, = obstacles
    assert obstacle.read_bytes() == b"foreign"
    obstacle.rename(folder / "сохранено")
    recover_transaction(folder, journal if explicit else None)
    assert _read(journal)["status"] == "rolled_back"
    assert original == content_hashes(folder)
    assert not list(folder.glob("frame-sort-undo-*"))
    preview_rename(folder, plan.csv_path)


@pytest.mark.skipif(os.name != "nt", reason="Блокировка удаления в Windows")
@pytest.mark.parametrize("explicit", [False, True])
def test_retry_after_partial_undo_cleanup_with_unrelated_stage(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    plan = analyze_folder(folder)
    write = io_utils._write_text

    def interrupt(descriptor, text):
        if '"algorithm_version": "undo-v1"' in text:
            raise SystemExit
        write(descriptor, text)

    with monkeypatch.context() as context:
        context.setattr(io_utils, "_write_text", interrupt)
        with pytest.raises(SystemExit):
            apply_rename(folder, plan.csv_path)
    journal = _journal(folder)
    csv_path, = folder.glob("frame-sort-undo-*.csv")
    metadata, = folder.glob(".frame-sort-undo-*.meta.json.*.tmp")
    other = folder / f".{csv_path.name}.{'0' * 32}.tmp"
    other.write_bytes(b"foreign")
    with metadata.open("rb"):
        with pytest.raises(OSError):
            recover_transaction(folder)
        assert _read(journal)["status"] == "rollback_sources"
        assert not csv_path.exists()
        assert metadata.exists()
        assert content_hashes(folder) == original
        with pytest.raises(TransactionError, match="незавершённая"):
            analyze_folder(folder)
    recover_transaction(folder, journal if explicit else None)
    assert not metadata.exists()
    assert other.read_bytes() == b"foreign"
    assert content_hashes(folder) == original
    assert _read(journal)["status"] == "rolled_back"
    assert analyze_folder(folder).csv_path == plan.csv_path


def _block_foreign_name(folder: Path, context, part: str) -> Path:
    plan = analyze_folder(folder)
    rename = os.rename
    locked = []

    def occupy(source, target):
        if target.name.startswith("frame-sort-undo-") and target.name.endswith(part):
            target.write_bytes(b"another owner")
            locked.append(target.open("rb"))
        rename(source, target)

    context.setattr(os, "rename", occupy)
    try:
        with pytest.raises(TransactionError):
            apply_rename(folder, plan.csv_path)
        assert _read(_journal(folder))["status"] == "rollback_sources"
        with pytest.raises(TransactionError, match="незавершённая"):
            analyze_folder(folder)
    finally:
        for stream in locked:
            stream.close()
    foreign, = folder.glob(f"frame-sort-undo-*.{part}")
    return foreign


@pytest.mark.skipif(os.name != "nt", reason="Блокировка удаления в Windows")
@pytest.mark.parametrize("part", ["csv", "meta.json"])
@pytest.mark.parametrize("explicit", [False, True])
def test_recovery_preserves_same_foreign_file(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, part: str, explicit: bool,
) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    with monkeypatch.context() as context:
        foreign = _block_foreign_name(folder, context, part)
    assert not list(folder.glob(".frame-sort-*.tmp"))
    journal = _journal(folder)
    identity = renamer._file_identity(foreign)
    recover_transaction(folder, journal if explicit else None)
    assert _read(journal)["status"] == "rolled_back"
    assert renamer._file_identity(foreign) == identity
    assert foreign.read_bytes() == b"another owner"
    assert content_hashes(folder) == original
    preview_rename(folder, analyze_folder(folder).csv_path)


@pytest.mark.skipif(os.name != "nt", reason="Блокировка удаления в Windows")
@pytest.mark.parametrize("damage", ["replace", "missing", "invalid", "owner"])
def test_conflict_must_still_be_identified(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    folder = frame_directory
    with monkeypatch.context() as context:
        foreign = _block_foreign_name(folder, context, "csv")
    journal = _journal(folder)
    data = _read(journal)
    if damage == "replace":
        foreign.rename(folder / "previous.csv")
        foreign.write_bytes(b"different owner")
    elif damage == "missing":
        del data["undo_conflicts"]
    elif damage == "owner":
        data["undo_files"].clear()
    else:
        data["undo_conflicts"][foreign.name] = [0, 0]
    io_utils.atomic_write_json(journal, data)
    _check_uncertain_owner(folder, foreign)


@pytest.mark.skipif(os.name != "nt", reason="Блокировка удаления в Windows")
def test_conflict_journal_failure_keeps_stage(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = frame_directory
    write = renamer.atomic_write_json

    def interrupt(path, data, **kwargs):
        if "undo_conflicts" in data:
            raise OSError("сбой регистрации конфликта")
        write(path, data, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(renamer, "atomic_write_json", interrupt)
        foreign = _block_foreign_name(folder, context, "csv")
    stage, = folder.glob(".frame-sort-undo-*.tmp")
    recover_transaction(folder)
    assert not stage.exists()
    assert foreign.read_bytes() == b"another owner"
    assert _read(_journal(folder))["status"] == "rolled_back"


@pytest.mark.parametrize("operation", ["sort", "undo", "no_moves"])
@pytest.mark.parametrize("failure", [
    "crash", "disk", "flush", "flush_explicit", "candidate", "pending", "confirmed",
])
def test_recover_unconfirmed_commit_after_restart(
    frame_directory: Path, operation: str, failure: str,
) -> None:
    from frame_sorter.web.workflow import inspect_folder_artifacts

    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    if operation != "sort":
        first = apply_rename(folder, plan)
        plan = first.undo_csv_path if operation == "undo" else analyze_folder(folder).csv_path
    before = content_hashes(folder)
    previous = set(io_utils.transaction_journals(folder))
    pairs = {p: p.read_bytes() for p in folder.glob("frame-sort-undo-*")}
    preview = preview_rename(folder, plan)
    assert bool(preview.rename_count) == (operation != "no_moves")
    changed = folder / (preview.first_changes[0][1] if preview.first_changes else min(before))

    child = """
import os, sys
from pathlib import Path
from frame_sorter import io_utils, renamer, service
from frame_sorter.exceptions import TransactionError

folder, plan, frame = map(Path, sys.argv[1:4])
failure = sys.argv[4]
replace, write = io_utils.install_prepared, io_utils._write_text
phase = "initial"

def flush(fd, text):
    global phase
    if phase == "replaced":
        raise OSError("Запись недоступна")
    write(fd, text)
    if '"status": "completed"' in text:
        phase = "prepared"

def interrupt(fd, source, target):
    global phase
    if phase != "prepared" or not target.name.startswith("transaction-"):
        return replace(fd, source, target)
    change_time()
    replace(fd, source, target)
    if failure == "crash":
        os._exit(71)
    phase = "replaced"

def change_time():
    info = frame.stat()
    os.utime(frame, ns=(info.st_atime_ns, info.st_mtime_ns + 100_000_000))
    assert frame.stat().st_mtime_ns != info.st_mtime_ns

confirm = renamer._confirm_installed_journal
def at_commit(ready, offset, root, snapshot, changed):
    sync = os.fsync

    def stop(fd):
        sync(fd)
        if fd == ready and failure.startswith("flush"):
            os._exit(73)

    polls = 0

    def observe():
        nonlocal polls
        polls += 1
        if failure in ("candidate", "pending"):
            if polls == 2 and failure == "candidate":
                change_time()
                return False
            if polls == (3 if failure == "candidate" else 4):
                change_time()
                os._exit(73)
        result = changed()
        if failure.startswith("flush"):
            change_time()
        return result

    os.fsync = stop
    confirm(ready, offset, root, snapshot, observe)
    os._exit(74)

if failure in ("crash", "disk"):
    io_utils._write_text = flush
    io_utils.install_prepared = interrupt
else:
    renamer._confirm_installed_journal = at_commit
try:
    service.apply_rename(folder, plan)
except TransactionError:
    assert phase == "replaced"
    sys.exit(72)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", child, folder, plan, changed, failure],
        timeout=30, capture_output=True,
    )
    expected = {"crash": 71, "disk": 72, "confirmed": 74}.get(failure, 73)
    assert result.returncode == expected, result.stderr
    journal, = set(io_utils.transaction_journals(folder)) - previous
    if failure == "confirmed":
        record = _read(journal)
        assert record["status"] == "completed"
        preview_rename(folder, record["undo_csv_path"])
        if operation == "undo":
            restored = content_hashes(folder)
            with pytest.raises(ValidationError, match="новый анализ"):
                apply_rename(folder, record["undo_csv_path"])
            assert content_hashes(folder) == restored
        else:
            apply_rename(folder, record["undo_csv_path"])
            assert content_hashes(folder) == before
        return
    if failure == "pending":
        assert _read(journal)["confirmation_pending"] == 1
    else:
        assert _read(journal)["status"] == "verifying"
    assert io_utils.read_artifact_json(journal)["status"] == "verifying"
    assert not any(inspect_folder_artifacts(folder)["actions"].values())
    with pytest.raises(TransactionError, match="незавершённая"):
        analyze_folder(folder)
    with pytest.raises(TransactionError, match="незавершённая"):
        apply_rename(folder, plan)
    assert recover_transaction(folder, journal if failure in ("disk", "flush_explicit") else None) == journal
    assert _read(journal)["status"] == "rolled_back"
    with pytest.raises(TransactionError, match="уже завершена"):
        recover_transaction(folder, journal)
    assert content_hashes(folder) == before
    assert {p: p.read_bytes() for p in folder.glob("frame-sort-undo-*")} == pairs
    assert not list(folder.glob(".frame-sort-*.tmp"))
    assert analyze_folder(folder).frame_count == len(before)


@pytest.mark.skipif(os.name != "nt", reason="Фиксация журнала в Windows")
@pytest.mark.parametrize("operation", ["sort", "undo", "no_moves"])
@pytest.mark.parametrize("when", ["before", "after", "restored"])
def test_metadata_change_at_journal_installation(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, operation: str, when: str,
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    if operation != "sort":
        first = apply_rename(folder, plan)
        plan = first.undo_csv_path if operation == "undo" else analyze_folder(folder).csv_path
    previous = set(io_utils.transaction_journals(folder))
    pairs = set(folder.glob("frame-sort-undo-*"))
    before = content_hashes(folder)
    old_time = {p.name: p.stat().st_mtime_ns for p in folder.glob("*.jpg")}
    set_info = windows_files._set_file_info
    observed = []

    def interrupt(fd, kind, info):
        if kind != 22:
            return set_info(fd, kind, info)
        frame = min(folder.glob("*.jpg"))
        if when == "after":
            set_info(fd, kind, info)
        stamp = frame.stat().st_mtime_ns + 1_000_000_000
        os.utime(frame, ns=(stamp, stamp))
        if when != "after":
            set_info(fd, kind, info)
        if when == "restored":
            previous_stamp = stamp - 1_000_000_000
            os.utime(frame, ns=(previous_stamp, previous_stamp))
        journal, = set(io_utils.transaction_journals(folder)) - previous
        with pytest.raises(PermissionError):
            journal.read_bytes()
        observed.append(journal)

    with monkeypatch.context() as patch:
        patch.setattr(windows_files, "_set_file_info", interrupt)
        with pytest.raises(TransactionError, match="метаданные JPEG"):
            apply_rename(folder, plan)
    journal, = observed
    assert _read(journal)["status"] == "rolled_back"
    assert content_hashes(folder) == before
    assert set(folder.glob("frame-sort-undo-*")) == pairs
    assert not list(folder.rglob("*.tmp"))
    for name, stamp in old_time.items():
        os.utime(folder / name, ns=(stamp, stamp))
    preview_rename(folder, apply_rename(folder, plan).undo_csv_path)


def _stop_at_journal_rename(folder: Path, plan: Path, point: str) -> Path:
    child = """
import os, sys
from frame_sorter import service, windows_files
set_info = windows_files._set_file_info

def stop(fd, kind, info):
    if kind == 22 and sys.argv[3] == "before":
        os._exit(73)
    set_info(fd, kind, info)
    if kind == 22:
        os._exit(74)

windows_files._set_file_info = stop
service.apply_rename(sys.argv[1], sys.argv[2])
"""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", child, folder, plan, point],
        capture_output=True, timeout=30,
    )
    assert result.returncode == (73 if point == "before" else 74), result.stderr
    return _journal(folder)


@pytest.mark.skipif(os.name != "nt", reason="Прерывание смены имени в Windows")
@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("point", ["before", "after"])
def test_interrupted_journal_installation(frame_directory: Path, explicit: bool, point: str) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    before = content_hashes(folder)
    journal = _stop_at_journal_rename(folder, plan, point)
    assert _read(journal)["status"] == "verifying"
    with pytest.raises(TransactionError):
        analyze_folder(folder)
    selected = journal if explicit else None
    recover_transaction(folder, selected)
    assert _read(journal)["status"] == "rolled_back"
    assert not list(folder.rglob("*.tmp"))
    assert not list(folder.glob("frame-sort-undo-*"))
    with pytest.raises(TransactionError):
        recover_transaction(folder, selected)
    assert content_hashes(folder) == before
    preview_rename(folder, plan)


@pytest.mark.skipif(os.name != "nt", reason="Проверка файла по дескриптору Windows")
@pytest.mark.parametrize("damage", ["content", "substitution", "locked"])
def test_unconfirmed_journal_stage_blocks_recovery(frame_directory: Path, damage: str) -> None:
    folder = frame_directory
    journal = _stop_at_journal_rename(folder, analyze_folder(folder).csv_path, "before")
    stage, = journal.parent.glob("*.tmp")
    data = stage.read_bytes()
    if damage == "content":
        stage.write_bytes(b"changed")
    elif damage == "substitution":
        stage.rename(stage.with_suffix(".saved"))
        stage.write_bytes(data)
    expected = stage.read_bytes()
    if damage == "locked":
        with stage.open("rb"), pytest.raises(TransactionError):
            recover_transaction(folder)
    else:
        with pytest.raises(TransactionError):
            recover_transaction(folder)
    assert stage.read_bytes() == expected
    assert _read(journal)["status"] != "rolled_back"
    with pytest.raises(TransactionError):
        analyze_folder(folder)
    if damage != "locked":
        stage.rename(stage.with_suffix(".foreign"))
    recover_transaction(folder, journal)
    assert _read(journal)["status"] == "rolled_back"
    assert not list(folder.rglob("*.tmp"))


@pytest.mark.skipif(os.name != "nt", reason="Защита временного журнала в Windows")
def test_reused_stage_name_on_publication_failure(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    before = content_hashes(folder)
    publish = renamer.publish_verified_journal
    reused = []

    def replace_stage(fd, target):
        pending, = target.parent.glob("*.tmp")
        publish(fd, target)
        pending.write_bytes(b"other")
        reused.append(pending)
        raise OSError("Отказ после переноса")

    with monkeypatch.context() as patch:
        patch.setattr(renamer, "publish_verified_journal", replace_stage)
        with pytest.raises(TransactionError):
            apply_rename(folder, plan)
    foreign, = reused
    assert foreign.read_bytes() == b"other"
    assert _read(_journal(folder))["status"] != "rolled_back"
    assert content_hashes(folder) == before
    with pytest.raises(TransactionError):
        recover_transaction(folder)
    foreign.rename(foreign.with_suffix(".saved"))
    recover_transaction(folder)
    assert _read(_journal(folder))["status"] == "rolled_back"
    assert not list(folder.rglob("*.tmp"))
    preview_rename(folder, plan)


@pytest.mark.skipif(os.name != "nt", reason="Промежуточная запись журнала Windows")
@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_reused_checkpoint_name(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, failure: type[BaseException],
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    before = content_hashes(folder)
    foreign = []

    install = io_utils.install_prepared
    write = io_utils._write_text
    checkpoint = False

    def remember(fd, text):
        nonlocal checkpoint
        write(fd, text)
        checkpoint = '"completion_stage":' in text

    def interrupt(fd, temporary, target):
        install(fd, temporary, target)
        if checkpoint and not foreign:
            assert not temporary.exists()
            temporary.write_bytes(b"other")
            foreign.append(temporary)
            raise failure()

    with monkeypatch.context() as patch:
        patch.setattr(io_utils, "_write_text", remember)
        patch.setattr(io_utils, "install_prepared", interrupt)
        with pytest.raises(KeyboardInterrupt if failure is KeyboardInterrupt else TransactionError):
            apply_rename(folder, plan)
    reused, = foreign
    _check_reused_journal(folder, reused, plan, before)


def _check_reused_journal(folder: Path, reused: Path, plan: Path, before: dict) -> None:
    assert reused.read_bytes() == b"other"
    assert content_hashes(folder) == before
    journal = _journal(folder)
    for selected in (journal, None):
        assert _read(journal)["status"] == "rollback_sources"
        with pytest.raises(TransactionError):
            analyze_folder(folder)
        with pytest.raises(TransactionError):
            recover_transaction(folder, selected)
        assert reused.read_bytes() == b"other"
    reused.rename(reused.with_suffix(".saved"))
    recover_transaction(folder)
    assert _read(journal)["status"] == "rolled_back"
    assert not list(folder.rglob("*.tmp"))
    preview_rename(folder, plan)


def _interrupt_confirmation(patch, when, change):
    """Вмешательство при записи самого признака и его сбросе, независимо от числа опросов."""
    confirm = renamer._confirm_status
    triggered = []

    class Mapping:
        def __init__(self, data):
            self.data = data

        def __getattr__(self, name):
            return getattr(self.data, name)

        def __getitem__(self, key):
            return self.data[key]

        def __setitem__(self, key, value):
            if value == ord("0") and not triggered:
                triggered.append(key)
                if when == "marker":
                    change()
            self.data[key] = value

        def flush(self):
            self.data.flush()
            if when == "flush" and triggered and self.data[triggered[0]] == ord("0"):
                change()

    def intercept(fd, data, offset, status, verify):
        confirm(fd, Mapping(data), offset, status, verify)

    patch.setattr(renamer, "_confirm_status", intercept)


@pytest.mark.skipif(os.name != "nt", reason="Завершение отката в Windows")
@pytest.mark.parametrize("entry", ["rollback", "auto", "explicit"])
@pytest.mark.parametrize("when", ["cleanup", "writing", "install", "marker", "flush"])
def test_late_reuse_before_rollback_confirmation(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, entry: str, when: str,
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    before = content_hashes(folder)
    publish = renamer.publish_verified_journal
    cleanup = renamer._remove_unfinished_undo
    write = io_utils._write_text
    names = []
    replace = io_utils.install_prepared
    confirming = False

    def install(fd, source, target):
        replace(fd, source, target)
        if confirming and when == "install":
            names[0].write_bytes(b"other")

    def stop(fd, target):
        temporary, = target.parent.glob("*.tmp")
        names.append(temporary)
        publish(fd, target)
        if entry != "rollback":
            temporary.write_bytes(b"blocked")
        raise OSError("Отказ после установки")

    def occupy(*args):
        nonlocal confirming
        cleanup(*args)
        confirming = True
        if when == "cleanup":
            names[0].write_bytes(b"other")

    def interrupt(fd, text):
        write(fd, text)
        if confirming and when == "writing":
            names[0].write_bytes(b"other")

    with monkeypatch.context() as patch:
        patch.setattr(io_utils, "install_prepared", install)
        patch.setattr(renamer, "publish_verified_journal", stop)
        patch.setattr(renamer, "_remove_unfinished_undo", occupy)
        patch.setattr(io_utils, "_write_text", interrupt)
        if when in ("marker", "flush"):
            _interrupt_confirmation(patch, when, lambda: names[0].write_bytes(b"other"))
        with pytest.raises(TransactionError):
            apply_rename(folder, plan)
        if entry != "rollback":
            assert names[0].read_bytes() == b"blocked"
            names[0].unlink()
            selected = _journal(folder) if entry == "explicit" else None
            with pytest.raises(TransactionError):
                recover_transaction(folder, selected)
    _check_reused_journal(folder, names[0], plan, before)


@pytest.mark.skipif(os.name != "nt", reason="Остановка при подтверждении отката в Windows")
def test_stop_after_installing_rollback_record(frame_directory: Path) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    before = content_hashes(folder)
    child = """
import os, sys
from frame_sorter import io_utils, renamer, service
cleanup, replace = renamer._remove_unfinished_undo, io_utils.install_prepared

def fail(*args):
    raise OSError("Прервано до фиксации")

def on_cleanup(*args):
    cleanup(*args)
    io_utils.install_prepared = stop

def stop(fd, source, target):
    replace(fd, source, target)
    source.write_bytes(b"other")
    os._exit(75)

renamer._remove_unfinished_undo = on_cleanup
renamer._complete_verified = fail
service.apply_rename(*sys.argv[1:])
"""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", child, folder, plan],
        timeout=30, capture_output=True,
    )
    assert result.returncode == 75, result.stderr
    reused, = _journal(folder).parent.glob("*.tmp")
    _check_reused_journal(folder, reused, plan, before)


@pytest.mark.skipif(os.name != "nt", reason="Защита имён при подтверждении отката в Windows")
@pytest.mark.parametrize("route", ["automatic", "folder", "journal"])
@pytest.mark.parametrize("part", ["source", "frame", "csv", "json"])
def test_rollback_confirmation_protects_restored_set(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, route: str, part: str,
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    before = content_hashes(folder)
    publish = renamer._publish_rollback
    attempts = []

    def fail(*args, **kwargs):
        raise OSError("Отказ до подтверждения")

    def occupy(*args, **kwargs):
        data = _read(_journal(folder))
        entry = data["entries"][0]
        other = folder / entry["temporary"]
        if part == "source":
            try:
                (folder / entry["source"]).rename(other)
            except PermissionError:
                pass
        else:
            if part != "frame":
                other = folder / next(v for k, v in data["undo_stages"].items() if k.endswith(part))
            other.write_bytes(b"foreign")
        attempts.append(other)
        publish(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(renamer, "_complete_verified", fail)
        patch.setattr(renamer, "_publish_rollback", occupy if route == "automatic" else fail)
        with pytest.raises(TransactionError):
            apply_rename(folder, plan)
        journal = _journal(folder)
        if route != "automatic":
            patch.setattr(renamer, "_publish_rollback", occupy)
            selected = journal if route == "journal" else None
            if part == "source":
                recover_transaction(folder, selected)
            else:
                with pytest.raises(TransactionError):
                    recover_transaction(folder, selected)
    foreign, = attempts
    assert content_hashes(folder) == before
    if part != "source":
        assert _read(journal)["status"] == "rollback_sources"
        with pytest.raises((TransactionError, ValidationError)):
            analyze_folder(folder)
        assert foreign.read_bytes() == b"foreign"
        foreign.unlink()
        recover_transaction(folder)
    assert _read(journal)["status"] == "rolled_back"
    assert not foreign.exists()
    assert content_hashes(folder) == before
    preview_rename(folder, plan)


@pytest.mark.skipif(os.name != "nt", reason="Перенос открытого файла в Windows")
@pytest.mark.parametrize("phase", [
    "prepared", "phase1", "phase2", "verifying", "checkpoint",
    "rollback_targets", "rollback_sources", "confirmation",
])
def test_journal_object_survives_interrupted_transfer(frame_directory: Path, phase: str) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    before = content_hashes(folder)
    child = """
import os, sys, json
from frame_sorter import io_utils, renamer, service
folder, plan, phase = sys.argv[1:]
write, install = io_utils._write_text, io_utils.install_prepared
state = None

def remember(fd, text):
    global state
    write(fd, text)
    if '"status":' in text:
        data = json.loads(text)
        state = "checkpoint" if "completion_stage" in data else data["status"]

def interrupt(fd, source, target):
    if state != phase:
        return install(fd, source, target)
    foreign = source.with_suffix(".foreign")
    foreign.write_bytes(b"foreign")
    try:
        source.rename(source.with_suffix(".aside"))
        foreign.rename(source)
    except PermissionError:
        pass
    install(fd, source, target)
    os._exit(76)

def fail(*args):
    raise OSError("Прервано до фиксации")

confirm = renamer._publish_rollback
def on_confirmation(*args, **kwargs):
    global phase
    phase = "rollback_sources"
    return confirm(*args, **kwargs)

if phase.startswith("rollback") or phase == "confirmation":
    renamer._complete_verified = fail
    renamer._publish_rollback = on_confirmation
io_utils._write_text = remember
io_utils.install_prepared = interrupt
service.apply_rename(folder, plan)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", child, folder, plan, phase],
        capture_output=True, timeout=30,
    )
    assert result.returncode == 76, result.stderr
    journal = _journal(folder)
    expected = {"checkpoint": "verifying", "confirmation": "rollback_sources"}.get(phase, phase)
    assert _read(journal)["status"] == expected
    other, = journal.parent.glob("*.foreign")
    with pytest.raises((TransactionError, ValidationError)):
        preview_rename(folder, plan)
    recover_transaction(folder)
    assert other.read_bytes() == b"foreign"
    assert _read(journal)["status"] == "rolled_back"
    assert content_hashes(folder) == before
    preview_rename(folder, plan)


@pytest.mark.skipif(os.name != "nt", reason="Момент подтверждения журнала Windows")
@pytest.mark.parametrize("operation", ["sort", "undo", "no_moves"])
@pytest.mark.parametrize("restore", [True, False])
@pytest.mark.parametrize("poll", [1, 2, "marker", "flush"])
def test_timestamp_after_status_poll(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, operation: str, restore: bool, poll: int | str,
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    if operation != "sort":
        first = apply_rename(folder, plan)
        plan = first.undo_csv_path if operation == "undo" else analyze_folder(folder).csv_path
    before = content_hashes(folder)
    stamps = {name: (folder / name).stat().st_mtime_ns for name in before}
    previous = set(io_utils.transaction_journals(folder))
    pairs = set(folder.glob("frame-sort-undo-*"))
    confirm = renamer._confirm_installed_journal
    observed = []

    def change_time():
        path = min(folder.glob("*.jpg"))
        stamp = path.stat().st_mtime_ns
        os.utime(path, ns=(stamp, stamp + 100_000_000))
        assert path.stat().st_mtime_ns != stamp
        if restore:
            os.utime(path, ns=(stamp, stamp))

    def intercept(fd, offset, root, snapshot, changed):
        def after_poll():
            result = changed()
            observed.append(result)
            if len(observed) == poll:
                change_time()
            return result

        confirm(fd, offset, root, snapshot, after_poll)

    with monkeypatch.context() as patch:
        patch.setattr(renamer, "_confirm_installed_journal", intercept)
        if isinstance(poll, str):
            _interrupt_confirmation(patch, poll, change_time)
        with pytest.raises(TransactionError, match="метаданные JPEG"):
            apply_rename(folder, plan)
    assert observed[-1]
    if isinstance(poll, int):
        assert len(observed) > poll
    journal, = set(io_utils.transaction_journals(folder)) - previous
    assert _read(journal)["status"] == "rolled_back"
    assert content_hashes(folder) == before
    assert set(folder.glob("frame-sort-undo-*")) == pairs
    assert not list(folder.rglob("*.tmp"))
    if not restore:
        with pytest.raises(ValidationError):
            preview_rename(folder, plan)
        for name, stamp in stamps.items():
            os.utime(folder / name, ns=(stamp, stamp))
    preview_rename(folder, apply_rename(folder, plan).undo_csv_path)


@pytest.mark.skipif(os.name != "nt", reason="Прерывание между записью и подтверждением в Windows")
@pytest.mark.parametrize("explicit", [False, True])
def test_stop_before_rollback_acknowledgement(frame_directory: Path, explicit: bool) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    before = content_hashes(folder)
    child = """
import os, sys
from frame_sorter import renamer, service
check = renamer._check_restored
calls = 0

def fail(*args):
    raise OSError("Ошибка при фиксации")

def interrupt(root, path, journal):
    global calls
    calls += 1
    if calls == 3:
        (root / journal["entries"][0]["temporary"]).write_bytes(b"foreign")
        os._exit(79)
    check(root, path, journal)

renamer._complete_verified = fail
renamer._check_restored = interrupt
service.apply_rename(*sys.argv[1:])
"""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", child, folder, plan],
        timeout=30, capture_output=True,
    )
    assert result.returncode == 79, result.stderr
    journal = _journal(folder)
    raw = _read(journal)
    assert raw["confirmation_pending"] == 1
    assert io_utils.read_artifact_json(journal)["status"] == "rollback_sources"
    with pytest.raises(TransactionError):
        preview_rename(folder, plan)
    selected = journal if explicit else None
    with pytest.raises(TransactionError):
        recover_transaction(folder, selected)
    foreign = folder / raw["entries"][0]["temporary"]
    assert foreign.read_bytes() == b"foreign"
    foreign.unlink()
    assert recover_transaction(folder, selected) == journal
    assert _read(journal)["confirmation_pending"] == 0
    assert io_utils.read_artifact_json(journal)["status"] == "rolled_back"
    assert content_hashes(folder) == before
    preview_rename(folder, plan)


@pytest.mark.parametrize("flag", [True, None, 0.0, 2, "0"])
def test_invalid_journal_confirmation_blocks_operations(tmp_path: Path, flag) -> None:
    path = tmp_path / io_utils.STATE_DIRECTORY_NAME / "transaction-test.json"
    io_utils.atomic_write_json(path, {"status": "rolled_back", "confirmation_pending": flag})
    entries = io_utils.completed_transactions(tmp_path)
    with pytest.raises(TransactionError, match="признак"):
        next(entries)


@pytest.mark.skipif(os.name != "nt", reason="Наблюдение за файловой системой Windows")
@pytest.mark.parametrize("route", ["automatic", "folder", "journal"])
@pytest.mark.parametrize("part", [
    "journal", "frame", "csv", "stage", "receipt", "receipt-before", "link-before",
])
def test_reoccupation_inside_final_rollback_check(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, route: str, part: str,
) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    plan = analyze_folder(folder).csv_path
    stages = renamer._undo_stage_names
    installed = renamer._publish_rollback
    occupied = []
    passes = 0

    def fail(*args, **kwargs):
        raise OSError("Остановлено перед подтверждением")

    def intercept(fd, temporary, path, **options):
        receipt = path.with_name(f".{path.name}.transfer")
        install = renamer.journal_transfer.install

        def occupy_before_watch(*args):
            install(*args)
            if part == "link-before":
                receipt.symlink_to(folder / "missing")
            else:
                receipt.write_bytes(b"foreign")
            occupied.append(receipt)

        def observe(root, name, intended, owned):
            nonlocal passes
            if name.endswith(".meta.json"):
                passes += 1
                if passes == 5:
                    csv = name.removesuffix(".meta.json") + ".csv"
                    target = {
                        "journal": temporary,
                        "receipt": receipt,
                        "frame": root / f".frame-sort-{path.stem[12:]}-00000000.tmp",
                        "csv": root / csv,
                        "stage": root / intended[csv],
                    }[part]
                    with target.open("xb") as stream:
                        stream.write(b"foreign")
                    occupied.append(target)
            return stages(root, name, intended, owned)

        with monkeypatch.context() as patch:
            if part.endswith("-before"):
                patch.setattr(renamer.journal_transfer, "install", occupy_before_watch)
            else:
                patch.setattr(renamer, "_undo_stage_names", observe)
            installed(fd, temporary, path, **options)

    with monkeypatch.context() as patch:
        patch.setattr(renamer, "_complete_verified", fail)
        patch.setattr(renamer, "_publish_rollback", intercept if route == "automatic" else fail)
        with pytest.raises(TransactionError):
            apply_rename(folder, plan)
        journal = _journal(folder)
        if route != "automatic":
            patch.setattr(renamer, "_publish_rollback", intercept)
            with pytest.raises(TransactionError):
                recover_transaction(folder, journal if route == "journal" else None)
    target, = occupied
    if part == "link-before":
        assert target.is_symlink() and not target.exists()
    else:
        assert target.read_bytes() == b"foreign"
    assert _read(journal)["status"] == "rollback_sources"
    with pytest.raises(TransactionError):
        analyze_folder(folder)
    with pytest.raises(TransactionError):
        apply_rename(folder, plan)
    assert content_hashes(folder) == original
    target.unlink()
    recover_transaction(folder, journal if route == "journal" else None)
    assert content_hashes(folder) == original
    assert _read(journal)["status"] == "rolled_back"
    preview_rename(folder, plan)


@pytest.mark.skipif(os.name != "nt", reason="События изменения метаданных Windows")
@pytest.mark.parametrize("kind", ["sort", "undo", "no_moves"])
def test_timestamp_restored_while_preparing_undo(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    if kind != "sort":
        first = apply_rename(folder, plan)
        plan = first.undo_csv_path if kind == "undo" else analyze_folder(folder).csv_path
    original = content_hashes(folder)
    pairs = set(folder.glob("frame-sort-undo-*"))
    history = set(io_utils.transaction_journals(folder))
    prepare = renamer._write_undo_plan

    def change(*args, **kwargs):
        path = min(folder.glob("*.jpg"))
        stamp = path.stat().st_mtime_ns
        os.utime(path, ns=(stamp, stamp + 1_000_000_000))
        assert path.stat().st_mtime_ns != stamp
        os.utime(path, ns=(stamp, stamp))
        assert path.stat().st_mtime_ns == stamp
        return prepare(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(renamer, "_write_undo_plan", change)
        with pytest.raises(TransactionError, match="метаданные JPEG"):
            apply_rename(folder, plan)
    journal, = set(io_utils.transaction_journals(folder)) - history
    assert _read(journal)["status"] == "rolled_back"
    assert set(folder.glob("frame-sort-undo-*")) == pairs
    assert content_hashes(folder) == original
    preview_rename(folder, plan)
    apply_rename(folder, plan)
