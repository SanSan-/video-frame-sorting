from __future__ import annotations

import hashlib
import json
import os
from contextlib import ExitStack
from pathlib import Path

import pytest
from PIL import Image, ImageFile

from frame_sorter import io_utils, renamer
from frame_sorter.exceptions import TransactionError, ValidationError
from frame_sorter.service import analyze_folder, apply_rename, preview_rename
from tests.conftest import content_hashes


def test_preview_does_not_change_files(frame_directory: Path, tmp_path: Path) -> None:
    plan = tmp_path / "plan.csv"
    analyze_folder(frame_directory, output_csv=plan)
    before = content_hashes(frame_directory)

    preview = preview_rename(frame_directory, plan)

    assert preview.rename_count > 0
    assert content_hashes(frame_directory) == before
    assert not (frame_directory / ".frame-sort-state").exists()


def test_apply_preserves_content_and_undo_restores_names(
    frame_directory: Path, tmp_path: Path
) -> None:
    plan = tmp_path / "plan.csv"
    analyze_folder(frame_directory, output_csv=plan)
    original = content_hashes(frame_directory)
    original_multiset = sorted(original.values())

    result = apply_rename(frame_directory, plan)

    renamed = content_hashes(frame_directory)
    assert sorted(renamed.values()) == original_multiset
    assert result.renamed_count > 0
    assert result.undo_csv_path.is_file()
    journal = json.loads(result.journal_path.read_text(encoding="utf-8"))
    assert journal["status"] == "completed"
    assert journal["entry_count"] == result.renamed_count
    assert journal["kind"] == "sort"
    undo = json.loads(renamer.metadata_path_for(result.undo_csv_path).read_text(encoding="utf-8"))
    assert journal["undo_plan_id"] == undo["plan_id"]
    assert not list(frame_directory.glob(".frame-sort-*.tmp"))

    preview = preview_rename(frame_directory, result.undo_csv_path)
    assert preview.rename_count == result.renamed_count
    restored = apply_rename(frame_directory, result.undo_csv_path)
    assert json.loads(restored.journal_path.read_text(encoding="utf-8"))["kind"] == "undo"
    assert content_hashes(frame_directory) == original


def test_apply_rechecks_transaction_after_successful_preview(frame_directory: Path) -> None:
    plan = analyze_folder(frame_directory)
    original = content_hashes(frame_directory)
    preview_rename(frame_directory, plan.csv_path)
    renamed = apply_rename(frame_directory, plan.csv_path)
    restored = apply_rename(frame_directory, renamed.undo_csv_path)

    with pytest.raises(ValidationError, match="новый анализ"):
        preview_rename(frame_directory, plan.csv_path)
    with pytest.raises(ValidationError, match="новый анализ"):
        apply_rename(frame_directory, plan.csv_path)

    assert content_hashes(frame_directory) == original
    assert set(restored.journal_path.parent.glob("transaction-*.json")) == {
        renamed.journal_path,
        restored.journal_path,
    }


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
def test_rebound_sort_plan_rejected_after_valid_preview(
    frame_directory: Path, operation
) -> None:
    plan = analyze_folder(frame_directory)
    old = json.loads(plan.metadata_path.read_text(encoding="utf-8"))
    renamed = apply_rename(frame_directory, plan.csv_path)
    restored = apply_rename(frame_directory, renamed.undo_csv_path)
    fresh = analyze_folder(frame_directory)
    preview_rename(frame_directory, fresh.csv_path)
    assert fresh.plan_id != old["plan_id"]
    old["base_transaction_id"] = restored.transaction_id
    renamer.atomic_write_json(plan.metadata_path, old)
    before = _rename_files(frame_directory)

    with pytest.raises(ValidationError, match="новый анализ"):
        operation(frame_directory, plan.csv_path)

    assert _rename_files(frame_directory) == before


@pytest.mark.parametrize("reverse", [False, True])
def test_undo_snapshot_orders_equal_decimal_keys(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool
) -> None:
    for path, digit in zip(sorted(frame_directory.glob("*.jpg")), "1١۱߁१১੧૧୧௧౧೧", strict=True):
        path.rename(frame_directory / f"shot{digit}.jpg")
    original = content_hashes(frame_directory)
    plan = analyze_folder(frame_directory)
    renamed = apply_rename(frame_directory, plan.csv_path)

    def enumerate_targets(items, **options):
        if isinstance(items, set):
            items = sorted(items, reverse=reverse)
        return sorted(items, **options)

    monkeypatch.setattr(renamer, "sorted", enumerate_targets, raising=False)
    restored = apply_rename(frame_directory, renamed.undo_csv_path)
    assert content_hashes(frame_directory) == original
    preview_rename(frame_directory, restored.undo_csv_path)


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
@pytest.mark.parametrize("after_undo", [False, True], ids=["fresh", "restored"])
def test_sort_plan_rejects_undo_version(
    frame_directory: Path, operation, after_undo: bool
) -> None:
    plan = analyze_folder(frame_directory)
    preview_rename(frame_directory, plan.csv_path)
    if after_undo:
        renamed = apply_rename(frame_directory, plan.csv_path)
        apply_rename(frame_directory, renamed.undo_csv_path)

    metadata = json.loads(plan.metadata_path.read_text(encoding="utf-8"))
    metadata["algorithm_version"] = "undo-v1"
    renamer.atomic_write_json(plan.metadata_path, metadata)
    before = _rename_files(frame_directory)

    with pytest.raises(ValidationError, match="новый анализ"):
        operation(frame_directory, plan.csv_path)

    assert _rename_files(frame_directory) == before


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
@pytest.mark.parametrize(
    "inconsistent",
    [
        {"algorithm_version": renamer.ALGORITHM_VERSION},
        {"algorithm_version": renamer.ALGORITHM_VERSION, "base_transaction_id": None},
        {"settings": {}},
        {"naming_mode": "preserved-numeric-pattern"},
        {"base_transaction_id": None},
    ],
    ids=["version", "version-with-binding", "settings", "naming-mode", "binding"],
)
def test_undo_plan_rejects_inconsistent_metadata(
    frame_directory: Path, operation, inconsistent: dict
) -> None:
    plan = analyze_folder(frame_directory)
    result = apply_rename(frame_directory, plan.csv_path)
    path = renamer.metadata_path_for(result.undo_csv_path)
    metadata = json.loads(path.read_text(encoding="utf-8"))
    metadata.update(inconsistent)
    if "base_transaction_id" in inconsistent:
        metadata["base_transaction_id"] = result.transaction_id
    renamer.atomic_write_json(path, metadata)
    before = _rename_files(frame_directory)

    with pytest.raises(ValidationError):
        operation(frame_directory, result.undo_csv_path)

    assert _rename_files(frame_directory) == before


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
@pytest.mark.parametrize("damage", ["id", "targets", "missing", "superseded", "entries"])
def test_undo_verifies_latest_journal(
    frame_directory: Path, operation, damage: str
) -> None:
    folder = frame_directory
    result = apply_rename(folder, analyze_folder(folder).csv_path)
    undo = result.undo_csv_path
    preview_rename(folder, undo)
    if damage == "missing":
        result.journal_path.unlink()
    elif damage == "superseded":
        snapshot = content_hashes(folder)
        apply_rename(folder, undo)
        apply_rename(folder, analyze_folder(folder).csv_path)
        assert content_hashes(folder) == snapshot
    elif damage == "entries":
        journal = json.loads(result.journal_path.read_text(encoding="utf-8"))
        journal["entries_sha256"] = "0" * 64
        renamer.atomic_write_json(result.journal_path, journal)
    else:
        path = renamer.metadata_path_for(undo)
        metadata = json.loads(path.read_text(encoding="utf-8"))
        if damage == "id":
            metadata["plan_id"] = "other"
        else:
            names = metadata["target_names"]
            names[0], names[1] = names[1], names[0]
        renamer.atomic_write_json(path, metadata)
    before = _rename_files(folder)
    with pytest.raises(ValidationError):
        operation(folder, undo)
    assert _rename_files(folder) == before


@pytest.mark.parametrize("legacy", [False, True])
def test_moved_undo_preserves_binding(frame_directory: Path, tmp_path: Path, legacy: bool) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    result = apply_rename(folder, analyze_folder(folder).csv_path)
    if legacy:
        data = json.loads(result.journal_path.read_text(encoding="utf-8"))
        del data["kind"], data["undo_plan_id"], data["generation"]
        renamer.atomic_write_json(result.journal_path, data)
    restore = tmp_path / "restore.csv"
    result.undo_csv_path.rename(restore)
    renamer.metadata_path_for(result.undo_csv_path).rename(renamer.metadata_path_for(restore))
    assert preview_rename(folder, restore).rename_count == result.renamed_count
    restored = apply_rename(folder, restore)
    assert content_hashes(folder) == original
    preview_rename(folder, restored.undo_csv_path)
    before = _rename_files(folder)
    with pytest.raises(ValidationError):
        apply_rename(folder, restored.undo_csv_path)
    assert _rename_files(folder) == before


def _rename_files(folder: Path) -> dict[Path, str]:
    return {
        path: renamer.file_sha256(path)
        for path in folder.rglob("*")
        if path.is_file() and path.name != renamer.LOCK_FILE_NAME
    }


def test_failure_during_first_phase_rolls_back(
    frame_directory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = tmp_path / "plan.csv"
    analyze_folder(frame_directory, output_csv=plan)
    original = content_hashes(frame_directory)
    real_replace = renamer._replace
    calls = 0

    def fail_once(source: Path, target: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("имитация сбоя")
        real_replace(source, target)

    monkeypatch.setattr(renamer, "_replace", fail_once)

    with pytest.raises(TransactionError, match="восстановлены"):
        apply_rename(frame_directory, plan)

    assert content_hashes(frame_directory) == original
    journals = list((frame_directory / ".frame-sort-state").glob("transaction-*.json"))
    assert len(journals) == 1
    assert json.loads(journals[0].read_text(encoding="utf-8"))["status"] == "rolled_back"
    assert preview_rename(frame_directory, plan).rename_count > 0


def test_modified_csv_is_rejected(frame_directory: Path, tmp_path: Path) -> None:
    plan = tmp_path / "plan.csv"
    analyze_folder(frame_directory, output_csv=plan)
    with plan.open("a", encoding="utf-8", newline="") as stream:
        stream.write("\n")

    with pytest.raises(ValidationError, match="CSV изменился"):
        preview_rename(frame_directory, plan)


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
def test_missing_transaction_binding_requires_analysis(frame_directory: Path, operation) -> None:
    plan = analyze_folder(frame_directory)
    metadata = json.loads(plan.metadata_path.read_text(encoding="utf-8"))
    assert metadata.pop("base_transaction_id") is None
    renamer.atomic_write_json(plan.metadata_path, metadata)
    original = content_hashes(frame_directory)

    with pytest.raises(ValidationError, match="новый анализ"):
        operation(frame_directory, plan.csv_path)

    assert content_hashes(frame_directory) == original
    assert not (frame_directory / ".frame-sort-state").exists()


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
@pytest.mark.parametrize("algorithm_version", ["local-return-v1", "local-return-v2", None, []])
def test_plan_algorithm_is_checked_before_transaction(
    frame_directory: Path,
    operation,
    algorithm_version,
) -> None:
    analysis = analyze_folder(frame_directory)
    metadata = json.loads(analysis.metadata_path.read_text(encoding="utf-8"))
    if algorithm_version is None:
        metadata.pop("algorithm_version")
    else:
        metadata["algorithm_version"] = algorithm_version
    renamer.atomic_write_json(analysis.metadata_path, metadata)
    before = content_hashes(frame_directory)

    with pytest.raises(ValidationError, match="новый анализ"):
        operation(frame_directory, analysis.csv_path)

    assert content_hashes(frame_directory) == before
    assert not (frame_directory / ".frame-sort-state").exists()
    assert not list(frame_directory.glob(".frame-sort-*.tmp"))
    assert not list(frame_directory.glob("frame-sort-undo-*.csv"))


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
@pytest.mark.parametrize(
    "field", ["settings", "bad?.jpg", "CON.jpg", "имя:2.jpg", "a" * 252 + ".jpg"]
)
def test_invalid_sort_inputs_fail_before_journal(
    frame_directory: Path, operation, field: str
) -> None:
    plan = analyze_folder(frame_directory)
    metadata = json.loads(plan.metadata_path.read_text(encoding="utf-8"))
    if field == "settings":
        metadata["settings"]["jump_multiplier"] = 3
    else:
        metadata["target_names"][0] = field
    renamer.atomic_write_json(plan.metadata_path, metadata)
    before = _rename_files(frame_directory)

    with pytest.raises(ValidationError):
        operation(frame_directory, plan.csv_path)

    assert _rename_files(frame_directory) == before


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
def test_csv_replaced_after_digest_uses_verified_bytes(
    frame_directory: Path, operation, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = analyze_folder(frame_directory)
    count = preview_rename(frame_directory, plan.csv_path).rename_count
    assert count > 0
    hashes = renamer.protected_frame_hashes

    def replace_csv(sequence):
        rows = "".join(f"{f.index},{f.name}\n" for f in sequence.frames)
        renamer.atomic_write_text(plan.csv_path, "position,source_filename\n" + rows)
        return hashes(sequence)

    monkeypatch.setattr(renamer, "protected_frame_hashes", replace_csv)
    result = operation(frame_directory, plan.csv_path)

    assert (result.rename_count if operation is preview_rename else result.renamed_count) == count
    with pytest.raises(ValidationError):
        preview_rename(frame_directory, plan.csv_path)


def test_csv_with_extra_field_is_rejected(
    frame_directory: Path, tmp_path: Path
) -> None:
    plan = tmp_path / "strict.csv"
    analyze_folder(frame_directory, output_csv=plan)
    lines = plan.read_text(encoding="utf-8").splitlines()
    lines[1] = f"{lines[1]},лишнее"
    plan.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="")
    metadata_path = plan.with_suffix(".meta.json")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["csv_sha256"] = renamer.file_sha256(plan)
    renamer.atomic_write_json(metadata_path, metadata)

    with pytest.raises(ValidationError, match="Лишнее поле CSV"):
        preview_rename(frame_directory, plan)


def test_content_change_with_same_size_and_mtime_is_rejected(
    frame_directory: Path, tmp_path: Path
) -> None:
    plan = tmp_path / "content-hash.csv"
    analyze_folder(frame_directory, output_csv=plan)
    frame = next(frame_directory.glob("*.jpg"))
    stat = frame.stat()
    payload = bytearray(frame.read_bytes())
    payload[len(payload) // 2] ^= 1
    frame.write_bytes(payload)
    os.utime(frame, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    with pytest.raises(ValidationError, match="Каталог кадров изменился"):
        preview_rename(frame_directory, plan)


def test_arbitrary_names_are_renamed_and_restored(
    frame_directory: Path, tmp_path: Path
) -> None:
    for position, path in enumerate(sorted(frame_directory.glob("*.jpg"))):
        path.rename(frame_directory / f"сцена {position * 3 + 1}.jpg")
    original = content_hashes(frame_directory)
    plan = tmp_path / "arbitrary.csv"
    analyze_folder(frame_directory, output_csv=plan)

    result = apply_rename(frame_directory, plan)

    assert {path.name for path in frame_directory.glob("*.jpg")} == {
        f"frame_{position:05d}.jpg" for position in range(12)
    }
    apply_rename(frame_directory, result.undo_csv_path)
    assert content_hashes(frame_directory) == original


def test_keyboard_interrupt_rolls_back(
    frame_directory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = tmp_path / "interrupt.csv"
    analyze_folder(frame_directory, output_csv=plan)
    original = content_hashes(frame_directory)
    real_replace = renamer._replace
    calls = 0

    def interrupt_once(source: Path, target: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        real_replace(source, target)

    monkeypatch.setattr(renamer, "_replace", interrupt_once)

    with pytest.raises(KeyboardInterrupt):
        apply_rename(frame_directory, plan)

    assert content_hashes(frame_directory) == original


def test_failure_during_second_phase_rolls_back(
    frame_directory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = tmp_path / "phase2.csv"
    analyze_folder(frame_directory, output_csv=plan)
    original = content_hashes(frame_directory)
    real_replace = renamer._replace
    failed = False

    def fail_phase2_once(source: Path, target: Path) -> None:
        nonlocal failed
        if source.suffix == ".tmp" and not failed:
            failed = True
            raise OSError("имитация сбоя второй фазы")
        real_replace(source, target)

    monkeypatch.setattr(renamer, "_replace", fail_phase2_once)

    with pytest.raises(TransactionError, match="восстановлены"):
        apply_rename(frame_directory, plan)

    assert content_hashes(frame_directory) == original


def test_external_target_is_not_overwritten(
    frame_directory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = tmp_path / "collision.csv"
    analyze_folder(frame_directory, output_csv=plan)
    original = content_hashes(frame_directory)
    real_replace = renamer._replace
    injected = False
    external_path: Path | None = None

    def inject_external_file(source: Path, target: Path) -> None:
        nonlocal injected, external_path
        if source.suffix == ".tmp" and not injected:
            injected = True
            external_path = target
            target.write_bytes(b"external-file")
        real_replace(source, target)

    monkeypatch.setattr(renamer, "_replace", inject_external_file)

    with pytest.raises(TransactionError, match="автоматический откат"):
        apply_rename(frame_directory, plan)

    assert external_path is not None
    assert external_path.read_bytes() == b"external-file"
    transaction_files = {
        path.name: path
        for path in frame_directory.iterdir()
        if path.is_file() and path.name != external_path.name
    }
    assert sorted(path.read_bytes() for path in transaction_files.values() if path.suffix == ".tmp")
    assert set(original.values()).issubset(
        {
            renamer.file_sha256(path)
            for path in transaction_files.values()
            if path.suffix.casefold() in {".jpg", ".jpeg", ".tmp"}
        }
    )


def test_completed_callback_error_does_not_change_success(
    frame_directory: Path, tmp_path: Path
) -> None:
    plan = tmp_path / "callback.csv"
    analyze_folder(frame_directory, output_csv=plan)

    def reject_completed(event: dict[str, object]) -> None:
        if event.get("phase") == "completed":
            raise RuntimeError("сбой обработчика прогресса")

    result = renamer.apply_rename(frame_directory, plan, emit_event=reject_completed)

    assert result.journal_path.is_file()
    assert json.loads(result.journal_path.read_text(encoding="utf-8"))["status"] == "completed"


@pytest.mark.parametrize(
    ("status", "locations"),
    [
        ("prepared", {"a.jpg": "a", "b.jpg": "b"}),
        ("phase1", {".frame-sort-recovery-00000000.tmp": "a", "b.jpg": "b"}),
        ("phase2", {"b.jpg": "a", ".frame-sort-recovery-00000001.tmp": "b"}),
        ("verifying", {"b.jpg": "a", "a.jpg": "b"}),
        (
            "rollback_targets",
            {".frame-sort-recovery-00000000.tmp": "a", "a.jpg": "b"},
        ),
        (
            "rollback_sources",
            {"a.jpg": "a", ".frame-sort-recovery-00000001.tmp": "b"},
        ),
    ],
)
def test_recovery_resumes_each_transaction_phase(
    tmp_path: Path,
    status: str,
    locations: dict[str, str],
) -> None:
    folder, journal_path, originals = _create_recovery_case(
        tmp_path, status, locations
    )

    recovered = renamer.recover_transaction(folder, journal_path)

    assert recovered == journal_path
    assert (folder / "a.jpg").read_bytes() == originals["a"]
    assert (folder / "b.jpg").read_bytes() == originals["b"]
    assert not list(folder.glob(".frame-sort-*.tmp"))
    assert json.loads(journal_path.read_text(encoding="utf-8"))["status"] == "rolled_back"


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
@pytest.mark.parametrize("published", [True, False])
def test_failure_writing_prepared_journal(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, error, published: bool
) -> None:
    plan = analyze_folder(frame_directory)
    before = content_hashes(frame_directory)
    write = renamer.atomic_write_json

    def interrupt(path: Path, data: dict, **options) -> None:
        if data.get("status") == "prepared":
            if published:
                write(path, data)
            raise error("сбой при подготовке журнала")
        write(path, data, **options)

    monkeypatch.setattr(renamer, "atomic_write_json", interrupt)
    expected = KeyboardInterrupt if error is KeyboardInterrupt else TransactionError
    with pytest.raises(expected):
        apply_rename(frame_directory, plan.csv_path)

    journals = list(frame_directory.glob(".frame-sort-state/*.json"))
    assert len(journals) == int(published)
    if published:
        assert json.loads(journals[0].read_text(encoding="utf-8"))["status"] == "rolled_back"
    assert not list(frame_directory.glob(".frame-sort-*.tmp"))
    assert content_hashes(frame_directory) == before
    preview_rename(frame_directory, plan.csv_path)


def test_no_moves_still_verifies_every_file(frame_directory: Path) -> None:
    plan = analyze_folder(frame_directory)
    apply_rename(frame_directory, plan.csv_path)
    before = content_hashes(frame_directory)
    sorted_plan = analyze_folder(frame_directory)
    result = apply_rename(frame_directory, sorted_plan.csv_path)
    assert result.renamed_count == 0
    assert content_hashes(frame_directory) == before
    assert not list(frame_directory.glob(".frame-sort-*.tmp"))
    assert preview_rename(frame_directory, result.undo_csv_path).rename_count == 0


@pytest.mark.parametrize("operation", ["sort", "no_moves", "undo"])
@pytest.mark.parametrize(
    "change", [
        "before_verification", "after_publication", "extra_jpeg", "writing_journal",
        "last_frame", "commit",
    ],
)
def test_jpeg_snapshot_must_stay_current_until_completion(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, operation: str, change: str
) -> None:
    csv = analyze_folder(frame_directory).csv_path
    if operation != "sort":
        sorted_frames = apply_rename(frame_directory, csv)
        csv = (
            sorted_frames.undo_csv_path
            if operation == "undo"
            else analyze_folder(frame_directory).csv_path
        )
    preview = preview_rename(frame_directory, csv)
    assert (preview.rename_count == 0) == (operation == "no_moves")
    original = content_hashes(frame_directory)
    pairs = set(frame_directory.glob("frame-sort-undo-*"))
    journals = set(frame_directory.glob(".frame-sort-state/*.json"))
    write = renamer.atomic_write_json
    extra = frame_directory / "extra.jpeg"

    def change_frame(path: Path, data: dict, **options) -> None:
        write(path, data, **options)
        if change in {"writing_journal", "last_frame", "commit"}:
            return
        if change == "before_verification":
            if data.get("status") != "verifying" or "undo_stages" in data:
                return
        elif not path.name.endswith(".meta.json"):
            return
        alter_target()

    def alter_target() -> None:
        name = min(original) if change == "last_frame" else (
            preview.first_changes[0][1] if preview.first_changes else next(iter(original))
        )
        frame = frame_directory / name
        if change == "extra_jpeg":
            extra.write_bytes(frame.read_bytes())
        else:
            stat = frame.stat()
            os.utime(frame, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    write_text = io_utils._write_text

    def change_during_flush(descriptor: int, text: str) -> None:
        nonlocal pending
        write_text(descriptor, text)
        if '"status": "completed"' in text:
            pending = True
            if change == "writing_journal":
                alter_target()

    check, lstat, replace = renamer._check_target_metadata, Path.lstat, io_utils.install_prepared
    pending = False

    def late_metadata(root, snapshot):
        def read_info(path):
            info = lstat(path)
            if path.name == snapshot[-1]["name"]:
                alter_target()
            return info

        with monkeypatch.context() as inspection:
            if change == "last_frame" and pending:
                inspection.setattr(Path, "lstat", read_info)
            check(root, snapshot)

    def publish(fd, source, target):
        nonlocal pending
        if change == "commit" and pending:
            pending = False
            alter_target()
            replace(fd, source, target)
            if os.name == "nt":
                journal_path = Path(target)
                with pytest.raises(PermissionError):
                    journal_path.read_bytes()
        else:
            replace(fd, source, target)

    rollback = renamer._rollback_after_failure

    def check_reverted(root, path, journal, error):
        assert json.loads(path.read_text(encoding="utf-8"))["status"] == "verifying"
        return rollback(root, path, journal, error)

    monkeypatch.setattr(renamer, "_rollback_after_failure", check_reverted)
    monkeypatch.setattr(renamer, "_check_target_metadata", late_metadata)
    monkeypatch.setattr(io_utils, "install_prepared", publish)
    monkeypatch.setattr(io_utils, "_write_text", change_during_flush)
    monkeypatch.setattr(renamer, "atomic_write_json", change_frame)
    reason = "Набор итоговых JPEG" if change == "extra_jpeg" else "метаданные JPEG"
    with pytest.raises(TransactionError, match=reason):
        apply_rename(frame_directory, csv)

    (journal,) = set(frame_directory.glob(".frame-sort-state/*.json")) - journals
    data = json.loads(journal.read_text(encoding="utf-8"))
    assert data["status"] == "rolled_back"
    assert ("undo_stages" in data) == (change != "before_verification")
    assert set(frame_directory.glob("frame-sort-undo-*")) == pairs
    assert not list(frame_directory.glob(".frame-sort-*.tmp"))
    assert content_hashes(frame_directory) == original
    if change == "extra_jpeg":
        assert hashlib.sha256(extra.read_bytes()).hexdigest() in original.values()


@pytest.mark.skipif(os.name != "nt", reason="Проверка защиты файлов Windows")
@pytest.mark.parametrize("no_moves", [False, True])
def test_target_jpegs_locked_until_completed(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, no_moves: bool
) -> None:
    plan = analyze_folder(frame_directory)
    if no_moves:
        apply_rename(frame_directory, plan.csv_path)
        plan = analyze_folder(frame_directory)
    write = renamer.atomic_write_json
    protected = set()

    def try_replace(path: Path, data: dict, **options) -> None:
        if data.get("status") == "completed":
            for frame in frame_directory.glob("*.jpg"):
                destination = frame.with_suffix(".swap")
                with pytest.raises(PermissionError):
                    frame.rename(destination)
                protected.add(frame.name)
        write(path, data, **options)

    monkeypatch.setattr(renamer, "atomic_write_json", try_replace)
    result = apply_rename(frame_directory, plan.csv_path)
    assert (result.renamed_count == 0) == no_moves
    assert protected == content_hashes(frame_directory).keys()
    preview_rename(frame_directory, result.undo_csv_path)


@pytest.mark.parametrize("same_size", [True, False])
def test_unchanged_name_modified_in_phase_two_fails_verification(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, same_size: bool
) -> None:
    plan = analyze_folder(frame_directory)
    original = content_hashes(frame_directory)
    replace = renamer._replace
    changed = None

    def change_untouched(source: Path, target: Path) -> None:
        nonlocal changed
        if source.suffix == ".tmp" and changed is None:
            unchanged = list(frame_directory.glob("*.jpg"))
            assert len(unchanged) == 5
            changed = unchanged[0]
            stat = changed.stat()
            data = bytearray(changed.read_bytes())
            if same_size:
                data[-1] ^= 1
            else:
                data.pop()
            changed.write_bytes(data)
            os.utime(changed, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        replace(source, target)

    monkeypatch.setattr(renamer, "_replace", change_untouched)
    with pytest.raises(TransactionError, match="восстановлены"):
        apply_rename(frame_directory, plan.csv_path)
    assert changed is not None
    assert not list(frame_directory.glob("frame-sort-undo-*"))
    actual = content_hashes(frame_directory)
    assert actual.keys() == original.keys()
    assert {name for name in original if original[name] != actual[name]} == {changed.name}
    journal = next(frame_directory.glob(".frame-sort-state/*.json"))
    assert json.loads(journal.read_text(encoding="utf-8"))["status"] == "rolled_back"


@pytest.mark.parametrize("legacy", [True, False])
def test_incomplete_entries_keep_recovery_materials(tmp_path: Path, legacy: bool) -> None:
    folder, path, _ = _create_recovery_case(
        tmp_path, "phase1", {"a.jpg": "a", ".frame-sort-recovery-00000001.tmp": "b"}
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    if not legacy:
        data["entry_count"] = len(data["entries"])
    data["entries"].pop()
    renamer.atomic_write_json(path, data)
    before = _rename_files(folder)
    with pytest.raises(TransactionError):
        renamer.recover_transaction(folder)
    assert before == _rename_files(folder)
    with pytest.raises(TransactionError, match="незавершённая"):
        analyze_folder(folder)


@pytest.mark.parametrize("status", ["completed", "rolled_back"])
def test_terminal_journal_cannot_be_recovered(tmp_path: Path, status: str) -> None:
    folder, path, _ = _create_recovery_case(tmp_path, status, {"a.jpg": "a", "b.jpg": "b"})
    before = _rename_files(folder)
    with pytest.raises(TransactionError, match="уже завершена"):
        renamer.recover_transaction(folder, path)
    assert before == _rename_files(folder)


def test_busy_lock_blocks_apply_and_recovery(frame_directory: Path) -> None:
    plan = analyze_folder(frame_directory)
    before = _rename_files(frame_directory)
    with renamer.FileLock(str(frame_directory / renamer.LOCK_FILE_NAME)):
        with pytest.raises(TransactionError, match="другим процессом"):
            apply_rename(frame_directory, plan.csv_path)
        with pytest.raises(TransactionError, match="другим процессом"):
            renamer.recover_transaction(frame_directory)
    assert before == _rename_files(frame_directory)


def test_recovery_resumes_interrupted_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder, path, originals = _create_recovery_case(
        tmp_path, "phase2", {"a.jpg": "b", "b.jpg": "a"}
    )
    replace = renamer._replace

    def interrupt(source: Path, target: Path) -> None:
        replace(source, target)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(renamer, "_replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            renamer.recover_transaction(folder)
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "rollback_targets"
    renamer.recover_transaction(folder)
    for name, data in originals.items():
        assert (folder / f"{name}.jpg").read_bytes() == data


def test_recovery_rejects_unknown_status(tmp_path: Path) -> None:
    folder, journal_path, originals = _create_recovery_case(
        tmp_path,
        "неизвестный",
        {"a.jpg": "a", "b.jpg": "b"},
    )

    with pytest.raises(TransactionError, match="неизвестный статус"):
        renamer.recover_transaction(folder, journal_path)

    assert (folder / "a.jpg").read_bytes() == originals["a"]
    assert (folder / "b.jpg").read_bytes() == originals["b"]


def test_recovery_rejects_tampered_temporary_file(tmp_path: Path) -> None:
    temporary_name = ".frame-sort-recovery-00000000.tmp"
    folder, journal_path, _originals = _create_recovery_case(
        tmp_path,
        "phase1",
        {temporary_name: "a", "b.jpg": "b"},
    )
    temporary = folder / temporary_name
    payload = bytearray(temporary.read_bytes())
    payload[0] ^= 1
    temporary.write_bytes(payload)

    with pytest.raises(TransactionError, match="Содержимое не совпадает"):
        renamer.recover_transaction(folder, journal_path)

    assert temporary.read_bytes() == bytes(payload)
    assert not (folder / "a.jpg").exists()


def _create_recovery_case(
    tmp_path: Path,
    status: str,
    locations: dict[str, str],
) -> tuple[Path, Path, dict[str, bytes]]:
    folder = tmp_path / f"recovery-{status}"
    folder.mkdir()
    originals = {"a": b"source-a", "b": b"source-b"}
    for filename, content_key in locations.items():
        (folder / filename).write_bytes(originals[content_key])
    state_dir = folder / ".frame-sort-state"
    state_dir.mkdir()
    entries = [
        {
            "source": "a.jpg",
            "temporary": ".frame-sort-recovery-00000000.tmp",
            "target": "b.jpg",
            "size": len(originals["a"]),
            "sha256": hashlib.sha256(originals["a"]).hexdigest(),
        },
        {
            "source": "b.jpg",
            "temporary": ".frame-sort-recovery-00000001.tmp",
            "target": "a.jpg",
            "size": len(originals["b"]),
            "sha256": hashlib.sha256(originals["b"]).hexdigest(),
        },
    ]
    journal_path = state_dir / "transaction-recovery.json"
    renamer.atomic_write_json(
        journal_path,
        {
            "schema_version": 1,
            "transaction_id": "recovery",
            "status": status,
            "folder": str(folder),
            "entries": entries,
        },
    )
    return folder, journal_path, originals


@pytest.fixture
def similar_directories(tmp_path: Path) -> tuple[Path, Path]:
    local = tmp_path / "K"
    external = tmp_path / "K"
    local.mkdir()
    try:
        external.mkdir()
    except FileExistsError:
        pytest.skip("Файловая система не различает K и K.")
    assert not local.samefile(external)
    return local, external


@pytest.mark.parametrize("automatic", [True, False])
def test_recovery_rejects_journal_in_similar_directory(
    similar_directories: tuple[Path, Path], automatic: bool
) -> None:
    local, external = similar_directories
    temporary = ".frame-sort-recovery-00000000.tmp"
    folder, journal, originals = _create_recovery_case(
        local, "phase1", {temporary: "a", "b.jpg": "b"}
    )
    foreign = external / folder.name / journal.parent.name / journal.name
    foreign.parent.mkdir(parents=True)
    before = journal.read_bytes()
    foreign.write_bytes(before)
    if automatic:
        saved = journal.rename(folder / "saved.json")
        try:
            journal.symlink_to(foreign)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows не разрешила создание символьной ссылки.")
            raise

    with pytest.raises(TransactionError, match="вне служебного каталога"):
        renamer.recover_transaction(folder, None if automatic else foreign)

    assert journal.read_bytes() == foreign.read_bytes() == before
    assert (folder / temporary).read_bytes() == originals["a"]
    assert (folder / "b.jpg").read_bytes() == originals["b"]
    assert not (folder / "a.jpg").exists()
    if automatic:
        assert journal.is_symlink()
        journal.unlink()
        saved.rename(journal)
    assert renamer.recover_transaction(folder, journal).samefile(journal)
    assert (folder / "a.jpg").read_bytes() == originals["a"]
    assert foreign.read_bytes() == before


@pytest.mark.parametrize("has_metadata", [True, False])
def test_legacy_recovery_ignores_unrelated_plan_in_similar_directory(
    similar_directories: tuple[Path, Path], has_metadata: bool
) -> None:
    local, external = similar_directories
    folder, journal, originals = _create_recovery_case(
        local, "phase1", {".frame-sort-recovery-00000000.tmp": "a", "b.jpg": "b"}
    )
    csv = folder / "plan.csv"
    csv.write_bytes(b"other")
    metadata = renamer.metadata_path_for(csv)
    if has_metadata:
        renamer.atomic_write_json(metadata, {"plan_id": "other"})
    data = json.loads(journal.read_text(encoding="utf-8"))
    data.update(csv_path=str(external / folder.name / csv.name), plan_id="original")
    renamer.atomic_write_json(journal, data)

    assert renamer.recover_transaction(folder).samefile(journal)
    assert (folder / "a.jpg").read_bytes() == originals["a"]
    assert (folder / "b.jpg").read_bytes() == originals["b"]
    assert csv.read_bytes() == b"other"
    assert metadata.exists() is has_metadata


def _interrupt_after_last_move(
    folder: Path, csv_path: Path, *, legacy: bool = True
) -> tuple[Path, dict]:
    def interrupt(event: dict) -> None:
        if event["phase"] == "phase2" and event["processed"] == event["total"]:
            raise SystemExit

    with pytest.raises(SystemExit):
        apply_rename(folder, csv_path, emit_event=interrupt)
    assert not list(folder.glob(".frame-sort-*.tmp"))
    path = next(folder.glob(".frame-sort-state/transaction-*.json"))
    journal = json.loads(path.read_text(encoding="utf-8"))
    assert journal["status"] == "phase2"
    assert journal.pop("entry_count") == len(journal["entries"]) > 0
    if legacy:
        journal["schema_version"] = 1
        del journal["entries_sha256"]
    return path, journal


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy"])
def test_recovery_rejects_lost_last_move_after_phase_two(
    frame_directory: Path, legacy: bool
) -> None:
    next(frame_directory.glob("*.jpg")).rename(frame_directory / "кадр.jpg")
    plan = analyze_folder(frame_directory)
    path, journal = _interrupt_after_last_move(frame_directory, plan.csv_path, legacy=legacy)
    if legacy:
        del journal["kind"]
    journal["entries"].pop()
    renamer.atomic_write_json(path, journal)
    before = _rename_files(frame_directory)

    with pytest.raises(TransactionError):
        renamer.recover_transaction(frame_directory)

    assert _rename_files(frame_directory) == before
    with pytest.raises(TransactionError, match="незавершённая"):
        analyze_folder(frame_directory)
    with pytest.raises(TransactionError, match="незавершённая"):
        apply_rename(frame_directory, plan.csv_path)
    assert _rename_files(frame_directory) == before


@pytest.mark.parametrize("keep_pair", [True, False])
@pytest.mark.parametrize("counted", [True, False])
def test_recovery_legacy_complete_after_phase_two(
    frame_directory: Path, tmp_path: Path, keep_pair: bool, counted: bool
) -> None:
    if not keep_pair:
        for i, path in enumerate(sorted(frame_directory.glob("*.jpg"))):
            path.rename(frame_directory / f"кадр {i * 3}.jpg")
    original = content_hashes(frame_directory)
    plan = analyze_folder(frame_directory, output_csv=tmp_path / "outside.csv")
    path, journal = _interrupt_after_last_move(frame_directory, plan.csv_path)
    if counted:
        journal["entry_count"] = len(journal["entries"])
    else:
        del journal["kind"]
    renamer.atomic_write_json(path, journal)
    if keep_pair:
        for source in (plan.csv_path, plan.metadata_path):
            (frame_directory / source.name).write_bytes(source.read_bytes())
        plan.csv_path.write_bytes(b"changed outside")
    else:
        assert len(journal["entries"]) == len(original)
        plan.csv_path.unlink()
        plan.metadata_path.unlink()

    assert renamer.recover_transaction(frame_directory) == path

    assert content_hashes(frame_directory) == original
    assert not list(frame_directory.glob(".frame-sort-*.tmp"))
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "rolled_back"


@pytest.mark.parametrize(
    "damage",
    ["plan_id", "csv", "snapshot", "target", "missing_pair", "missing_csv", "size", "path"],
)
def test_recovery_legacy_requires_reliable_evidence(
    frame_directory: Path, damage: str
) -> None:
    plan = analyze_folder(frame_directory)
    path, journal = _interrupt_after_last_move(frame_directory, plan.csv_path)
    del journal["kind"]
    metadata = json.loads(plan.metadata_path.read_text(encoding="utf-8"))
    if damage == "plan_id":
        journal["plan_id"] = "another"
    elif damage == "csv":
        plan.csv_path.write_bytes(plan.csv_path.read_bytes() + b"\n")
    elif damage == "snapshot":
        metadata["snapshot"][0]["size"] += 1
        renamer.atomic_write_json(plan.metadata_path, metadata)
    elif damage == "target":
        metadata["target_names"].reverse()
        renamer.atomic_write_json(plan.metadata_path, metadata)
    elif damage == "missing_csv":
        plan.csv_path.unlink()
    elif damage == "size":
        journal["entries"][-1]["size"] += 1
    elif damage == "path":
        journal["csv_path"] = "relative.csv"
    else:
        plan.csv_path.unlink()
        plan.metadata_path.unlink()
        journal["entries"].pop()
    renamer.atomic_write_json(path, journal)
    before = _rename_files(frame_directory)

    with pytest.raises(TransactionError):
        renamer.recover_transaction(frame_directory)
    assert _rename_files(frame_directory) == before


@pytest.mark.parametrize("damage", ["name", "duplicate", "source", "position"])
def test_recovery_legacy_checks_snapshot_and_csv_bijection(
    frame_directory: Path, damage: str
) -> None:
    plan = analyze_folder(frame_directory)
    path, journal = _interrupt_after_last_move(frame_directory, plan.csv_path)
    del journal["kind"]
    renamer.atomic_write_json(path, journal)
    metadata = json.loads(plan.metadata_path.read_text(encoding="utf-8"))
    snapshot = metadata["snapshot"]
    if damage in {"name", "duplicate"}:
        snapshot[0]["name"] = "../unsafe.jpg" if damage == "name" else snapshot[1]["name"]
        metadata["snapshot_sha256"] = renamer.snapshot_digest(snapshot)
    else:
        lines = plan.csv_path.read_text(encoding="utf-8").splitlines()
        lines[1] = "0,missing.jpg" if damage == "source" else lines[2]
        renamer.atomic_write_text(plan.csv_path, "\n".join(lines) + "\n")
        metadata["csv_sha256"] = renamer.file_sha256(plan.csv_path)
    renamer.atomic_write_json(plan.metadata_path, metadata)
    before = _rename_files(frame_directory)

    with pytest.raises(TransactionError):
        renamer.recover_transaction(frame_directory)
    assert _rename_files(frame_directory) == before


@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("other", ["csv", "unrelated", "invalid"])
def test_legacy_external_plan_with_unrelated_local_csv(
    frame_directory: Path, tmp_path: Path, complete: bool, other: str
) -> None:
    if complete:
        for i, path in enumerate(sorted(frame_directory.glob("*.jpg"))):
            path.rename(frame_directory / f"cam_{i + 80}.jpg")
    original = content_hashes(frame_directory)
    plan = analyze_folder(frame_directory, output_csv=tmp_path / "outside.csv")
    path, journal = _interrupt_after_last_move(frame_directory, plan.csv_path)
    assert (len(journal["entries"]) == len(original)) is complete
    del journal["kind"]
    renamer.atomic_write_json(path, journal)
    csv = frame_directory / plan.csv_path.name
    meta = frame_directory / plan.metadata_path.name
    csv.write_bytes(b"other")
    if other == "unrelated":
        renamer.atomic_write_json(meta, {"plan_id": "other"})
    elif other == "invalid":
        meta.write_bytes(b"{")
    before = _rename_files(frame_directory)

    if complete:
        assert renamer.recover_transaction(frame_directory) == path
        assert content_hashes(frame_directory) == original
        assert csv.read_bytes() == b"other"
        assert (renamer.file_sha256(meta) if meta.exists() else None) == before.get(meta)
    else:
        with pytest.raises(TransactionError):
            renamer.recover_transaction(frame_directory)
        assert _rename_files(frame_directory) == before


@pytest.mark.parametrize("link", [None, "csv", "metadata"])
def test_legacy_recovery_uses_only_local_regular_files(
    frame_directory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link: str | None
) -> None:
    plan = analyze_folder(frame_directory, output_csv=tmp_path / "external.csv")
    path, journal = _interrupt_after_last_move(frame_directory, plan.csv_path)
    assert len(journal["entries"]) < len(content_hashes(frame_directory))
    del journal["kind"]
    renamer.atomic_write_json(path, journal)
    external = {"csv": plan.csv_path, "metadata": plan.metadata_path}
    if link is not None:
        for key, source in external.items():
            destination = frame_directory / source.name
            if key == link:
                try:
                    destination.symlink_to(source)
                except OSError as exc:
                    if getattr(exc, "winerror", None) == 1314:
                        pytest.skip("Windows не разрешила создание символьной ссылки.")
                    raise
            else:
                destination.write_bytes(source.read_bytes())
    before = _rename_files(frame_directory)
    original_stat, original_open = Path.stat, Path.open

    def guard_stat(file, *args, **kwargs):
        assert file not in external.values()
        return original_stat(file, *args, **kwargs)

    def guard_open(file, *args, **kwargs):
        assert file not in external.values() and not file.is_symlink()
        return original_open(file, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", guard_stat)
        patch.setattr(Path, "open", guard_open)
        with pytest.raises(TransactionError):
            renamer.recover_transaction(frame_directory)

    assert _rename_files(frame_directory) == before


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
@pytest.mark.parametrize("damage", ["order", "quote"])
def test_strict_sort_plan_before_transaction(
    frame_directory: Path, tmp_path: Path, operation, damage: str
) -> None:
    folder = tmp_path / "two"
    folder.mkdir()
    for position, source in enumerate(sorted(frame_directory.glob("*.jpg"))[:2], start=8):
        source.rename(folder / f"cam_{position:02d}.jpg")
    plan = analyze_folder(folder)
    preview_rename(folder, plan.csv_path)
    metadata = json.loads(plan.metadata_path.read_text(encoding="utf-8"))
    if damage == "order":
        metadata["target_names"].reverse()
    else:
        csv = plan.csv_path.read_text(encoding="utf-8").rstrip()
        header, name = csv.rsplit(",", 1)
        renamer.atomic_write_text(plan.csv_path, f'{header},"{name}')
        metadata["csv_sha256"] = renamer.file_sha256(plan.csv_path)
    renamer.atomic_write_json(plan.metadata_path, metadata)
    before = _rename_files(folder)

    with pytest.raises(ValidationError):
        operation(folder, plan.csv_path)

    assert _rename_files(folder) == before
    assert not (folder / ".frame-sort-state").exists()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("damage", ["source", "loss"])
def test_recovery_rejects_consistent_count_with_wrong_moves(
    frame_directory: Path, legacy: bool, damage: str
) -> None:
    plan = analyze_folder(frame_directory)
    path, _ = _interrupt_after_last_move(frame_directory, plan.csv_path)
    journal = json.loads(path.read_text(encoding="utf-8"))
    if legacy:
        journal["schema_version"] = 1
        journal.pop("entries_sha256", None)
    else:
        plan.csv_path.unlink()
        plan.metadata_path.unlink()
    if damage == "loss":
        journal["entries"].pop()
        journal["entry_count"] -= 1
    else:
        journal["entries"][0]["source"] = "other.jpg"
    renamer.atomic_write_json(path, journal)
    before = _rename_files(frame_directory)

    with pytest.raises(TransactionError):
        renamer.recover_transaction(frame_directory)

    assert _rename_files(frame_directory) == before
    with pytest.raises(TransactionError, match="незавершённая"):
        analyze_folder(frame_directory)


@pytest.mark.parametrize("part", ["csv", "meta.json"])
@pytest.mark.parametrize("blocked", [False, True])
@pytest.mark.parametrize("stage", ["creation", "registration", "descriptor", "path", "write"])
def test_interrupted_undo_write_cleans_only_owned_files(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, part: str, blocked: bool, stage: str
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder)
    before = content_hashes(folder)
    sync, unlink, identity, stat = os.fsync, Path.unlink, renamer._file_identity, os.fstat
    temporary = foreign = None

    def interrupt(descriptor):
        nonlocal temporary, foreign
        if temporary is None:
            candidate = next(folder.glob(f".frame-sort-undo-*.{part}.*.tmp"), None)
            if candidate and os.path.samestat(candidate.stat(), stat(descriptor)):
                temporary = candidate
                foreign = temporary.with_suffix(".чужой.tmp")
                foreign.write_bytes(b"other")
                if blocked and os.name == "nt":
                    # Удерживаем открытый объект даже при исключительном доступе Windows.
                    readers.enter_context(os.fdopen(os.dup(descriptor), "rb"))
                raise KeyboardInterrupt
        if stage == "descriptor":
            return stat(descriptor)
        return sync(descriptor)

    write_undo_plan = renamer._write_undo_plan

    def interrupt_registration(*args, on_stage, **kwargs):
        def register(source, target, descriptor):
            if temporary is None and source.match(f".frame-sort-undo-*.{part}.*.tmp"):
                interrupt(descriptor)
            on_stage(source, target, descriptor)

        return write_undo_plan(*args, on_stage=register, **kwargs)

    last_descriptor = None

    def interrupt_stage(file):
        nonlocal last_descriptor
        if isinstance(file, int):
            last_descriptor = file
        elif temporary is None and file.match(f".frame-sort-undo-*.{part}.*.tmp"):
            assert last_descriptor is not None
            interrupt(last_descriptor)
        return identity(file)

    def deny_cleanup(path, **options):
        if path == temporary:
            raise PermissionError("Файл занят")
        unlink(path, **options)

    with monkeypatch.context() as patch, ExitStack() as readers:
        if stage == "creation":
            create = io_utils._StagedFile._create

            def create_interrupted(stream, path):
                create(stream, path)
                if path.match(f".frame-sort-undo-*.{part}.*.tmp"):
                    interrupt(stream.fileno())

            patch.setattr(io_utils._StagedFile, "_create", create_interrupted)
        elif stage == "registration":
            patch.setattr(renamer, "_write_undo_plan", interrupt_registration)
        elif stage == "descriptor":
            patch.setattr(os, "fstat", interrupt)
        elif stage == "path":
            patch.setattr(renamer, "_file_identity", interrupt_stage)
        else:
            patch.setattr(os, "fsync", interrupt)
        if blocked and os.name != "nt":
            patch.setattr(Path, "unlink", deny_cleanup)
        with pytest.raises(KeyboardInterrupt):
            apply_rename(folder, plan.csv_path)
        assert temporary is not None
        path = next(folder.glob(".frame-sort-state/transaction-*.json"))
        if blocked:
            assert temporary.exists()
            assert json.loads(path.read_text(encoding="utf-8"))["status"] != "rolled_back"
            with pytest.raises(TransactionError, match="незавершённая"):
                analyze_folder(folder)
            with pytest.raises((TransactionError, OSError)):
                renamer.recover_transaction(folder)
    if blocked:
        renamer.recover_transaction(folder)
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "rolled_back"
    assert content_hashes(folder) == before
    assert not temporary.exists()
    assert foreign.read_bytes() == b"other"
    assert not list(folder.glob("frame-sort-undo-*"))
    preview_rename(folder, plan.csv_path)


@pytest.mark.parametrize("posix", [False, True])
def test_undo_publication_preserves_competing_csv(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, posix: bool
) -> None:
    from unittest.mock import Mock

    plan = analyze_folder(frame_directory)
    before = content_hashes(frame_directory)
    system = Mock(wraps=os)
    system.name = "posix" if posix else os.name
    publish = "link" if system.name == "posix" else "rename"

    def occupy(temporary, destination):
        destination.write_bytes(b"other")
        getattr(os, publish)(temporary, destination)

    getattr(system, publish).side_effect = occupy
    monkeypatch.setattr(io_utils, "os", system)
    if posix:
        monkeypatch.setattr(renamer, "os", system)
    with pytest.raises(TransactionError, match="восстановлены"):
        apply_rename(frame_directory, plan.csv_path)

    assert content_hashes(frame_directory) == before
    (foreign,) = frame_directory.glob("frame-sort-undo-*")
    assert foreign.read_bytes() == b"other"
    assert not list(frame_directory.glob(".frame-sort-undo-*.tmp"))
    journal, = io_utils.transaction_journals(frame_directory)
    assert io_utils.read_artifact_json(journal)["status"] == "rolled_back"


def test_occupied_undo_stage_is_never_registered(tmp_path: Path) -> None:
    path = tmp_path / "foreign.tmp"
    path.write_bytes(b"foreign")
    with pytest.raises(FileExistsError):
        io_utils._StagedFile(path, tmp_path / "undo.csv", lambda *_: pytest.fail("Чужой файл"))
    assert path.read_bytes() == b"foreign"


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
@pytest.mark.parametrize("undo", [False, True])
def test_truncated_jpeg_with_consistent_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation, undo: bool,
) -> None:
    frame = tmp_path / "image.jpg"
    Image.new("RGB", (64, 64), "orange").save(frame)
    frame.write_bytes(frame.read_bytes()[:-16])
    # Получаем согласованный план и журнал, как у клиента с терпимым декодером.
    with monkeypatch.context() as context:
        context.setattr(ImageFile, "LOAD_TRUNCATED_IMAGES", True)
        plan = analyze_folder(tmp_path).csv_path
        if undo:
            plan = apply_rename(tmp_path, plan).undo_csv_path
        preview_rename(tmp_path, plan)

    def files():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    before = files()
    with pytest.raises(ValidationError, match="JPEG"):
        operation(tmp_path, plan)
    assert files() == before


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
@pytest.mark.parametrize("undo", [True, False])
@pytest.mark.parametrize("change", ["addition", "time", "history", "generation"])
def test_plan_still_current_after_hashing(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, operation, undo: bool, change: str,
) -> None:
    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    last = apply_rename(folder, analyze_folder(folder).csv_path)
    plan = last.undo_csv_path if undo else analyze_folder(folder).csv_path
    before = content_hashes(folder)
    extra = folder / "extra.jpeg"
    journals = set(io_utils.transaction_journals(folder))
    path = first.journal_path if change == "history" else last.journal_path
    previous = path.read_bytes()
    frame = min(folder.glob("*.jpg"))
    info = frame.stat()
    digest = io_utils._jpeg_hash

    def change_input(entry):
        value = digest(entry)
        if entry.index == 0:
            if change == "addition":
                extra.write_bytes(frame.read_bytes())
            elif change == "time":
                os.utime(frame, ns=(info.st_atime_ns, info.st_mtime_ns + 100_000_000))
            else:
                data = json.loads(previous)
                if change == "history":
                    data["csv_path"] = "relative.csv"
                else:
                    data["generation"] += 1
                io_utils.atomic_write_json(path, data)
        return value

    with monkeypatch.context() as patch:
        patch.setattr(io_utils, "_jpeg_hash", change_input)
        with pytest.raises((TransactionError, ValidationError)):
            operation(folder, plan)
    assert set(io_utils.transaction_journals(folder)) == journals
    assert content_hashes(folder) == before
    assert not list(folder.glob(".frame-sort-*.tmp"))
    extra.unlink(missing_ok=True)
    path.write_bytes(previous)
    os.utime(frame, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert preview_rename(folder, plan).frame_count == len(before)
