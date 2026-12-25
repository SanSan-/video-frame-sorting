from __future__ import annotations

import json
import os
from pathlib import Path
from shutil import copyfile

import pytest

from frame_sorter.analysis import ALGORITHM_VERSION
from frame_sorter.web.workflow import (
    WorkflowArtifactError,
    inspect_folder_artifacts,
    require_rebuild_cache,
    require_undo_cache,
    resolve_cached_plan_for_rename,
)


def test_empty_folder_requires_analysis_without_scanning_jpeg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "кадры"
    folder.mkdir()
    (folder / "произвольное имя.jpeg").write_bytes(b"not-opened")

    def reject_iteration(_path: Path):
        raise AssertionError("JPEG и содержимое каталога сканировать нельзя")

    monkeypatch.setattr(Path, "iterdir", reject_iteration)

    workflow = inspect_folder_artifacts(folder)

    assert workflow["folder"] == str(folder.resolve())
    assert workflow["stages"]["analysis"]["state"] == "ready"
    assert workflow["actions"] == {
        "analyze": True,
        "rename": False,
        "undo": False,
        "rebuild": False,
    }
    assert workflow["warnings"] == []


def test_complete_plan_pair_enables_rename_and_defers_validation(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    plan = folder / "frame-sort-plan.csv"
    plan.write_text("битый CSV", encoding="utf-8", newline="")
    plan.with_suffix(".meta.json").write_text("{", encoding="utf-8", newline="")

    workflow = inspect_folder_artifacts(folder)

    assert workflow["stages"]["analysis"] == {
        "state": "completed",
        "cached": True,
        "detail": "Кандидат кеша найден; полная проверка при запуске.",
    }
    assert workflow["actions"] == {
        "analyze": False,
        "rename": True,
        "undo": False,
        "rebuild": False,
    }
    assert workflow["artifacts"]["plan_csv"] == str(plan)
    assert any("будут проверены при запуске" in item for item in workflow["warnings"])
    assert resolve_cached_plan_for_rename(folder) == plan


def test_complete_undo_pair_dominates_plan_and_enables_rebuild(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    plan = _write_pair(folder, "frame-sort-plan")
    undo = _write_pair(folder, "frame-sort-undo-abc123")
    journal = _write_completed_journal(folder, undo, "abc123", confirmed=True)
    newer = journal.stat().st_mtime_ns + 10_000_000
    os.utime(plan, ns=(newer, newer))

    workflow = inspect_folder_artifacts(folder)

    assert workflow["stages"]["analysis"]["state"] == "completed"
    assert workflow["stages"]["rename"] == {
        "state": "completed",
        "cached": True,
        "detail": "Кандидат кеша найден; полная проверка при запуске.",
    }
    assert workflow["actions"] == {
        "analyze": False,
        "rename": False,
        "undo": True,
        "rebuild": True,
    }
    assert workflow["artifacts"]["undo_csv"] == str(undo)
    assert workflow["artifacts"]["journal"] == str(journal)
    assert require_rebuild_cache(folder) == undo
    assert require_undo_cache(folder) == undo


@pytest.mark.parametrize(("older", "newer"), [(None, None), (None, 1), (1, 2)])
def test_completed_undo_transaction_resets_workflow(
    tmp_path: Path, older: int | None, newer: int | None
) -> None:
    folder = _folder(tmp_path)
    _write_pair(folder, "frame-sort-plan")
    source_undo = _write_pair(folder, "frame-sort-undo-source")
    reverse_undo = _write_pair(folder, "frame-sort-undo-reverse")
    previous = _write_completed_journal(folder, source_undo, "source", generation=older)
    journal = _write_completed_journal(folder, reverse_undo, "reverse", generation=newer)
    value = json.loads(journal.read_text(encoding="utf-8"))
    value["csv_path"] = str(source_undo)
    journal.write_text(
        json.dumps(value, ensure_ascii=False),
        encoding="utf-8",
        newline="",
    )
    # Для журналов с номером поколения намеренно меняем временной порядок на обратный.
    os.utime(previous, (1, 1) if newer is None else (3, 3))
    os.utime(journal, (2, 2))
    os.utime(folder / "frame-sort-plan.csv", (4, 4))

    workflow = inspect_folder_artifacts(folder)

    assert workflow["actions"] == {
        "analyze": True,
        "rename": False,
        "undo": False,
        "rebuild": False,
    }
    assert workflow["artifacts"]["plan_csv"] is None
    assert workflow["artifacts"]["undo_csv"] is None
    with pytest.raises(WorkflowArtifactError, match="Нет завершённой сортировки"):
        require_undo_cache(folder)


@pytest.mark.parametrize("generation", [True, 0, -1, "2"])
def test_invalid_generation_blocks_cached_actions(tmp_path: Path, generation: object) -> None:
    folder = _folder(tmp_path)
    undo = _write_pair(folder, "frame-sort-undo-sort")
    _write_completed_journal(folder, undo, "sort", generation=generation)

    workflow = inspect_folder_artifacts(folder)

    assert not any(workflow["actions"].values())
    assert any("неверное поколение" in warning for warning in workflow["warnings"])


def test_undo_pair_without_journal_is_ignored(
    tmp_path: Path,
) -> None:
    folder = _folder(tmp_path)
    _write_pair(folder, "frame-sort-undo-no-journal")

    workflow = inspect_folder_artifacts(folder)

    assert workflow["actions"]["undo"] is False
    assert workflow["actions"]["rebuild"] is False
    assert workflow["artifacts"]["undo_csv"] is None
    assert workflow["artifacts"]["journal"] is None
    assert any("нет соответствующей" in item for item in workflow["warnings"])


@pytest.mark.parametrize("sort_count", [1, 3])
def test_reanalysis_recognizes_completed_undo_pairs(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, sort_count: int
) -> None:
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    for _ in range(sort_count):
        apply_rename(folder, analyze_folder(folder).csv_path)
    plan = analyze_folder(folder)
    original_open = Path.open
    journal_reads = 0

    def open_local(path: Path, *args, **kwargs):
        nonlocal journal_reads
        assert path.is_relative_to(folder)
        assert path.suffix.casefold() not in {".jpg", ".jpeg"}
        if path.name.startswith("transaction-"):
            journal_reads += 1
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_local)
    workflow = inspect_folder_artifacts(folder)

    assert workflow["actions"] == {
        "analyze": False, "rename": True, "undo": False, "rebuild": False,
    }
    assert workflow["artifacts"]["plan_csv"] == str(plan.csv_path)
    assert workflow["artifacts"]["undo_csv"] is None
    assert workflow["warnings"] == []
    assert journal_reads <= 2 * sort_count


@pytest.mark.parametrize("damage", ["csv", "journal"])
def test_reanalysis_reports_only_unconfirmed_undo_pairs(frame_directory: Path, damage: str) -> None:
    from frame_sorter.io_utils import atomic_write_json
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    older = apply_rename(folder, analyze_folder(folder).csv_path)
    latest = apply_rename(folder, analyze_folder(folder).csv_path)
    analyze_folder(folder)
    orphan = _write_pair(folder, "frame-sort-undo-orphan")
    partial = _write_pair(folder, "frame-sort-undo-partial")
    partial.unlink()
    damaged = latest.undo_csv_path
    if damage == "csv":
        damaged.write_bytes(damaged.read_bytes() + b"\n")
    else:
        journal = json.loads(latest.journal_path.read_text(encoding="utf-8"))
        journal["undo_csv_path"] = str(older.undo_csv_path)
        atomic_write_json(latest.journal_path, journal)

    workflow = inspect_folder_artifacts(folder)

    warnings = workflow["warnings"]
    if damage == "journal":
        assert not any(workflow["actions"].values())
        assert any(latest.journal_path.name in item and "undo_csv_path" in item for item in warnings)
        return
    assert workflow["actions"]["rename"]
    assert all(older.undo_csv_path.name not in item for item in warnings)
    assert any(orphan.name in item and "нет соответствующей" in item for item in warnings)
    assert any(partial.name in item and "Неполная пара" in item for item in warnings)
    assert any(damaged.name in item and "не подтверждена" in item for item in warnings)


def test_partial_pairs_do_not_unlock_actions(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    (folder / "frame-sort-plan.csv").write_text("csv", encoding="utf-8", newline="")
    (folder / "frame-sort-undo-x.meta.json").write_text(
        "{}", encoding="utf-8", newline=""
    )

    workflow = inspect_folder_artifacts(folder)

    assert workflow["actions"] == {
        "analyze": True,
        "rename": False,
        "undo": False,
        "rebuild": False,
    }
    assert len(workflow["warnings"]) == 2
    assert all("Неполная пара" in item for item in workflow["warnings"])
    with pytest.raises(WorkflowArtifactError, match="Полная пара"):
        resolve_cached_plan_for_rename(folder)
    with pytest.raises(WorkflowArtifactError, match="Нет завершённой сортировки"):
        require_rebuild_cache(folder)


def test_foreign_metadata_is_candidate_but_reported_for_strict_worker(
    tmp_path: Path,
) -> None:
    folder = _folder(tmp_path)
    plan = folder / "frame-sort-plan.csv"
    plan.write_text("csv", encoding="utf-8", newline="")
    plan.with_suffix(".meta.json").write_text(
        json.dumps({"folder": str(tmp_path / "другой")}, ensure_ascii=False),
        encoding="utf-8",
        newline="",
    )

    workflow = inspect_folder_artifacts(folder)

    assert workflow["actions"]["rename"] is True
    assert any("другой каталог" in item for item in workflow["warnings"])


def test_requested_plan_must_be_named_pair_inside_folder(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    custom = _write_pair(folder, "custom")
    outside = _write_pair(tmp_path, "frame-sort-plan")

    with pytest.raises(WorkflowArtifactError, match="Ожидался кеш"):
        resolve_cached_plan_for_rename(folder, custom)
    with pytest.raises(WorkflowArtifactError, match="выбранном каталоге"):
        resolve_cached_plan_for_rename(folder, outside)


@pytest.mark.parametrize("version", ["local-return-v1", "local-return-v2"])
def test_old_plan_requires_analysis_after_algorithm_upgrade(tmp_path: Path, version: str) -> None:
    folder = _folder(tmp_path)
    plan = _write_pair(folder, "frame-sort-plan")
    plan.with_suffix(".meta.json").write_text(
        json.dumps(
            {"folder": str(folder), "algorithm_version": version},
            ensure_ascii=False,
        ),
        encoding="utf-8",
        newline="",
    )

    workflow = inspect_folder_artifacts(folder)

    assert workflow["actions"]["analyze"] is True
    assert workflow["actions"]["rename"] is False
    assert any(f"требуется {ALGORITHM_VERSION}" in item for item in workflow["warnings"])


def test_latest_undo_transaction_requires_new_analysis(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    plan = _write_pair(folder, "frame-sort-plan")
    plan.with_suffix(".meta.json").write_text(
        json.dumps(
            {"folder": str(folder), "algorithm_version": "local-return-v1"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
        newline="",
    )
    undo = _write_pair(folder, "frame-sort-undo-original")
    journal = _write_completed_journal(folder, undo, "original")
    value = json.loads(journal.read_text(encoding="utf-8"))
    value["csv_path"] = str(undo)
    journal.write_text(
        json.dumps(value, ensure_ascii=False),
        encoding="utf-8",
        newline="",
    )

    workflow = inspect_folder_artifacts(folder)

    assert workflow["actions"] == {
        "analyze": True,
        "rename": False,
        "undo": False,
        "rebuild": False,
    }
    with pytest.raises(WorkflowArtifactError, match="Нет завершённой сортировки"):
        require_rebuild_cache(folder)


def test_new_plan_after_undo_transaction_enables_rename(frame_directory: Path) -> None:
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    renamed = apply_rename(folder, analyze_folder(folder).csv_path)
    apply_rename(folder, renamed.undo_csv_path)
    plan = analyze_folder(folder).csv_path
    os.utime(plan, (1, 1))
    os.utime(plan.with_suffix(".meta.json"), (1, 1))

    workflow = inspect_folder_artifacts(folder)

    assert workflow["actions"] == {
        "analyze": False,
        "rename": True,
        "undo": False,
        "rebuild": False,
    }


def test_unfinished_transaction_blocks_cached_actions(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    _write_pair(folder, "frame-sort-plan")
    undo = _write_pair(folder, "frame-sort-undo-sort")
    _write_completed_journal(folder, undo, "sort")
    state_dir = folder / ".frame-sort-state"
    (state_dir / "transaction-unfinished.json").write_text(
        json.dumps({"status": "phase1"}, ensure_ascii=False),
        encoding="utf-8",
        newline="",
    )

    workflow = inspect_folder_artifacts(folder)

    assert workflow["actions"] == {
        "analyze": False,
        "rename": False,
        "undo": False,
        "rebuild": False,
    }
    assert all(stage["state"] == "blocked" for stage in workflow["stages"].values())
    with pytest.raises(WorkflowArtifactError, match="незавершённая транзакция"):
        require_undo_cache(folder)


def test_authoritative_sort_does_not_fall_back_to_orphan_undo(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    _write_pair(folder, "frame-sort-plan")
    authoritative = _write_pair(folder, "frame-sort-undo-sort")
    _write_completed_journal(folder, authoritative, "sort", confirmed=True)
    orphan = _write_pair(folder, "frame-sort-undo-orphan")
    newer = authoritative.stat().st_mtime_ns + 10_000_000
    os.utime(orphan, ns=(newer, newer))
    os.utime(orphan.with_suffix(".meta.json"), ns=(newer, newer))

    assert require_undo_cache(folder) == authoritative


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("external", [False, True])
def test_workflow_cli_uses_transaction_kind(
    frame_directory: Path, legacy: bool, external: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frame_sorter.io_utils import atomic_write_json, metadata_path_for
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    csv = folder.parent / "external.csv" if external else folder / "frame-sort-undo-custom.csv"
    plan = analyze_folder(folder, output_csv=csv)
    renamed = apply_rename(folder, plan.csv_path)

    def downgrade(journal: Path, timestamp: int) -> None:
        data = json.loads(journal.read_text(encoding="utf-8"))
        for key in ("kind", "entry_count", "generation", "undo_plan_id"):
            data.pop(key, None)
        atomic_write_json(journal, data)
        os.utime(journal, (timestamp, timestamp))

    if legacy:
        downgrade(renamed.journal_path, 1)
    original_open = Path.open

    def open_local(path, *args, **kwargs):
        assert path.suffix.lower() not in {".jpg", ".jpeg"}
        assert path.is_relative_to(folder)
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(Path, "open", open_local)
        actions = inspect_folder_artifacts(folder)["actions"]
        assert actions["undo"] and actions["rebuild"]
        assert require_undo_cache(folder) == require_rebuild_cache(folder) == renamed.undo_csv_path
    restore = folder / "restore.csv"
    copyfile(renamed.undo_csv_path, restore)
    copyfile(metadata_path_for(renamed.undo_csv_path), metadata_path_for(restore))
    restored = apply_rename(folder, restore)
    if legacy:
        downgrade(restored.journal_path, 2)
    restore.unlink()
    metadata_path_for(restore).unlink()
    assert inspect_folder_artifacts(folder)["actions"] == {
        "analyze": True, "rename": False, "undo": False, "rebuild": False,
    }
    if external and legacy:
        repeated = apply_rename(folder, analyze_folder(folder, output_csv=csv).csv_path)
        downgrade(repeated.journal_path, 3)
        csv.unlink()
        metadata_path_for(csv).unlink()
        assert require_undo_cache(folder) == repeated.undo_csv_path


@pytest.mark.parametrize("has_plan_id", [False, True])
def test_legacy_plan_name_does_not_override_incomplete_history(tmp_path: Path, has_plan_id: bool) -> None:
    folder = _folder(tmp_path)
    missing = folder / "frame-sort-undo-original.csv"
    older = _write_completed_journal(folder, missing, "original")
    os.utime(older, (1, 1))
    pair = _write_pair(folder, "frame-sort-undo-latest")
    latest = _write_completed_journal(folder, pair, "latest")
    if has_plan_id:
        data = json.loads(latest.read_text(encoding="utf-8"))
        data["plan_id"] = "unknown"
        latest.write_text(json.dumps(data), encoding="utf-8")

    actions = inspect_folder_artifacts(folder)["actions"]
    assert not actions["undo"] and not actions["rebuild"]


def test_workflow_cli_unknown_kind_blocks_actions(frame_directory: Path) -> None:
    from frame_sorter.io_utils import atomic_write_json
    from frame_sorter.service import analyze_folder, apply_rename

    renamed = apply_rename(frame_directory, analyze_folder(frame_directory).csv_path)
    data = json.loads(renamed.journal_path.read_text(encoding="utf-8"))
    data["kind"] = "unknown"
    atomic_write_json(renamed.journal_path, data)
    assert not any(inspect_folder_artifacts(frame_directory)["actions"].values())


def _folder(tmp_path: Path) -> Path:
    folder = tmp_path / "кадры"
    folder.mkdir()
    return folder.resolve()


def _write_pair(folder: Path, stem: str) -> Path:
    folder.mkdir(exist_ok=True)
    if stem.startswith("frame-sort-undo-"):
        from frame_sorter.models import FrameSequence
        from frame_sorter.renamer import _write_undo_plan

        sequence = FrameSequence(folder, (), (), "test")
        transaction_id = stem.removeprefix("frame-sort-undo-")
        path, _ = _write_undo_plan(sequence, [], [], transaction_id=transaction_id, folder=folder)
        return path
    csv_path = folder / f"{stem}.csv"
    csv_path.write_text("position,source_filename\n", encoding="utf-8", newline="")
    csv_path.with_suffix(".meta.json").write_text(
        json.dumps(
            {
                "folder": str(folder),
                "algorithm_version": ALGORITHM_VERSION,
                "base_transaction_id": None,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
        newline="",
    )
    return csv_path


def _write_completed_journal(
    folder: Path,
    undo_csv: Path,
    transaction_id: str,
    *,
    generation: object = None,
    confirmed: bool = False,
) -> Path:
    state_dir = folder / ".frame-sort-state"
    state_dir.mkdir(exist_ok=True)
    journal = state_dir / f"transaction-{transaction_id}.json"
    details = {}
    if confirmed:
        from frame_sorter.analysis import sort_plan_id
        from frame_sorter.models import AnalysisSettings

        metadata = json.loads(undo_csv.with_suffix(".meta.json").read_text(encoding="utf-8"))
        details = {
            "kind": "sort",
            "plan_id": sort_plan_id(AnalysisSettings(), metadata["snapshot_sha256"], [], None),
            "undo_plan_id": metadata["plan_id"],
        }
    journal.write_text(
        json.dumps(
            {
                "transaction_id": transaction_id,
                "entries": [],
                "status": "completed",
                "folder": str(folder),
                "undo_csv_path": str(undo_csv),
                "csv_path": str(folder / "frame-sort-plan.csv"),
                **details,
                **({"generation": generation} if generation is not None else {}),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
        newline="",
    )
    return journal


@pytest.mark.parametrize("damage", ["missing", "foreign", "hash", "mapping", "path", "folder"])
def test_legacy_history_requires_a_verified_local_undo_pair(
    frame_directory: Path, damage: str
) -> None:
    from frame_sorter.io_utils import atomic_write_json, metadata_path_for
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    renamed = apply_rename(folder, analyze_folder(folder).csv_path)
    restore = folder / "restore.csv"
    pair = renamed.undo_csv_path
    meta = metadata_path_for(pair)
    copyfile(pair, restore)
    copyfile(meta, metadata_path_for(restore))
    restored = apply_rename(folder, restore)
    restore.unlink()
    metadata_path_for(restore).unlink()
    for journal in (renamed.journal_path, restored.journal_path):
        data = json.loads(journal.read_text(encoding="utf-8"))
        del data["kind"], data["undo_plan_id"]
        if journal == renamed.journal_path and damage == "path":
            data["undo_csv_path"] = str(folder.parent / pair.name)
        atomic_write_json(journal, data)
    if damage in {"missing", "foreign"}:
        if damage == "missing":
            pair.unlink()
        else:
            copyfile(restored.undo_csv_path, pair)
        copyfile(metadata_path_for(restored.undo_csv_path), meta)
    elif damage == "hash":
        pair.write_bytes(pair.read_bytes() + b"\n")
    elif damage in {"mapping", "folder"}:
        metadata = json.loads(meta.read_text(encoding="utf-8"))
        if damage == "mapping":
            metadata["target_names"].reverse()
        else:
            metadata["folder"] = str(folder.parent)
        atomic_write_json(meta, metadata)

    workflow = inspect_folder_artifacts(folder)
    assert workflow["actions"] == {
        "analyze": damage != "path", "rename": False, "undo": False, "rebuild": False,
    }
    reason = "undo_csv_path" if damage == "path" else "неполной истории"
    assert any(reason in notice for notice in workflow["warnings"])
    with pytest.raises(WorkflowArtifactError):
        require_undo_cache(folder)
    with pytest.raises(WorkflowArtifactError):
        require_rebuild_cache(folder)


def test_legacy_external_sort_uses_only_verified_local_history(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frame_sorter.io_utils import atomic_write_json
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    restored = apply_rename(folder, first.undo_csv_path)
    external = folder.parent / "external.csv"
    latest = apply_rename(folder, analyze_folder(folder, output_csv=external).csv_path)
    for result in (first, restored, latest):
        data = json.loads(result.journal_path.read_text(encoding="utf-8"))
        del data["kind"], data["undo_plan_id"]
        atomic_write_json(result.journal_path, data)
    original_open = Path.open

    def open_local(path: Path, *args, **kwargs):
        assert path.is_relative_to(folder)
        assert path.suffix.casefold() not in {".jpg", ".jpeg"}
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_local)
    actions = inspect_folder_artifacts(folder)["actions"]
    assert actions["undo"] and actions["rebuild"]
    assert require_undo_cache(folder) == require_rebuild_cache(folder) == latest.undo_csv_path


@pytest.mark.parametrize("numbered", [False, True])
@pytest.mark.parametrize(
    "damage", ["missing_history", "partial_input", "missing_plan_id", "no_moves"]
)
def test_legacy_restore_does_not_authorize_another_undo(
    frame_directory: Path, numbered: bool, damage: str
) -> None:
    from frame_sorter.io_utils import atomic_write_json, metadata_path_for
    from frame_sorter.service import analyze_folder, apply_rename, preview_rename
    from frame_sorter.web.workflow import select_undo_plan
    from tests.conftest import content_hashes

    folder = frame_directory
    if damage == "no_moves":
        folder = frame_directory.parent / "one"
        folder.mkdir()
        next(frame_directory.glob("*.jpg")).rename(folder / "cam_00.jpg")
    before = content_hashes(folder)
    sorted_frames = apply_rename(folder, analyze_folder(folder).csv_path)
    path, expected = select_undo_plan(folder)
    preview_rename(folder, path, expected=expected)
    restore = {
        "missing_history": folder.parent / "restore.csv",
        "partial_input": folder / "restore.csv",
    }.get(damage, folder / "frame-sort-plan.csv")
    copyfile(path, restore)
    copyfile(metadata_path_for(path), metadata_path_for(restore))
    restored = apply_rename(folder, restore)
    if damage == "no_moves":
        assert sorted_frames.renamed_count == restored.renamed_count == 0
    for timestamp, result in enumerate((sorted_frames, restored), start=1):
        data = json.loads(result.journal_path.read_text(encoding="utf-8"))
        del data["kind"], data["undo_plan_id"]
        data["schema_version"] = 1
        del data["entries_sha256"]
        if damage in {"missing_plan_id", "no_moves"}:
            del data["plan_id"]
        if not numbered:
            del data["generation"]
        atomic_write_json(result.journal_path, data)
        os.utime(result.journal_path, (timestamp, timestamp))
    if damage in {"missing_plan_id", "no_moves"}:
        restore.unlink()
        metadata_path_for(restore).unlink()
    if damage != "partial_input":
        sorted_frames.journal_path.unlink()
    else:
        atomic_write_json(metadata_path_for(restore), {
            "plan_id": data["plan_id"], "naming_mode": "preserved-numeric-pattern",
        })

    assert inspect_folder_artifacts(folder)["actions"] == {
        "analyze": True, "rename": False, "undo": False, "rebuild": False,
    }
    with pytest.raises(WorkflowArtifactError):
        select_undo_plan(folder)
    with pytest.raises(WorkflowArtifactError):
        require_rebuild_cache(folder)
    assert content_hashes(folder) == before
