"""Точные пути каталогов и проверка истории до изменения файлов через API и CLI."""

import json
import logging
import os
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frame_sorter import cli
from frame_sorter.exceptions import ValidationError
from frame_sorter.io_utils import PlanExpectation, atomic_write_json, metadata_path_for
from frame_sorter.service import analyze_folder, apply_rename, preview_rename, rebuild_sorted_video
from frame_sorter.web import app as web_app
from tests.test_web_app import ORIGIN, _transaction_files, _wait, _web_action


def _snapshots(first: Path, second: Path) -> tuple[dict[Path, bytes], dict[Path, bytes]]:
    return _transaction_files(first), _transaction_files(second)


def _refresh(folder: Path) -> dict:
    result = TestClient(web_app.app).post(
        "/api/refresh", headers=ORIGIN, json={"folder": str(folder)}
    )
    assert result.status_code == 200
    assert result.json()["folder"] == str(folder.resolve(strict=True))
    return result.json()["workflow"]


@pytest.mark.parametrize("second", ["\u212a", "K\u00a0", "K\ufeff"])
def test_similar_folder_names_do_not_share_state(frame_directory: Path, second: str) -> None:
    original = frame_directory.rename(frame_directory.with_name("K"))
    analyze_folder(original)
    other = shutil.copytree(original, original.with_name(second))
    before = _snapshots(original, other)
    assert not _refresh(original)["warnings"]
    state = _refresh(other)
    assert state["actions"]["rename"]
    assert any("другой каталог" in line for line in state["warnings"])
    assert _web_action(other, "rename") == "failed"
    assert _snapshots(original, other) == before
    analyze_folder(other)
    assert _web_action(other, "rename") == "completed"
    assert _transaction_files(original) == before[0]


def test_web_plan_must_be_local_even_for_similar_paths(frame_directory: Path) -> None:
    folder = frame_directory.rename(frame_directory.with_name("K"))
    other = folder.with_name("\u212a")
    other.mkdir()
    plan = analyze_folder(folder, output_csv=other / "frame-sort-plan.csv")
    before = _snapshots(folder, other)
    response = TestClient(web_app.app).post(
        "/api/rename", headers=ORIGIN,
        json={"folder": str(folder), "csv_path": str(plan.csv_path), "confirm": True},
    )
    assert response.status_code == 409
    expected = PlanExpectation("sort")
    for operation in (preview_rename, apply_rename):
        with pytest.raises(ValidationError, match="местная пара"):
            operation(folder, plan.csv_path, expected=expected)
    assert _snapshots(folder, other) == before
    # Командная строка разрешает внешний план, привязанный к выбранному каталогу.
    assert apply_rename(folder, plan.csv_path).journal_path.is_file()


def test_web_undo_and_rebuild_require_local_pair(frame_directory: Path) -> None:
    folder = frame_directory.rename(frame_directory.with_name("K"))
    other = folder.with_name("\u212a")
    other.mkdir()
    plan = analyze_folder(folder)
    # Нечувствительный к регистру путь к тому же каталогу допустим в Windows.
    alias = folder.with_name("k")
    assert _refresh(alias)["actions"]["rename"]
    renamed = apply_rename(folder, alias / plan.csv_path.name, expected=PlanExpectation("sort"))
    expected = PlanExpectation("undo", renamed.transaction_id)
    undo = renamed.undo_csv_path
    preview_rename(alias, alias / undo.name, expected=expected)
    external = undo.rename(other / undo.name)
    metadata_path_for(undo).rename(metadata_path_for(external))
    before = _snapshots(folder, other)
    actions = _refresh(folder)["actions"]
    assert not actions["undo"] and not actions["rebuild"]
    assert _web_action(folder, "undo") == "rejected"
    assert _web_action(folder, "rebuild") == "rejected"
    with pytest.raises(ValidationError, match="местная пара"):
        rebuild_sorted_video(
            folder, None, None, undo_csv=external, expected=expected, emit_event=lambda _: None,
        )
    for operation in (preview_rename, apply_rename):
        with pytest.raises(ValidationError, match="местная пара"):
            operation(folder, external, expected=expected)
    assert _snapshots(folder, other) == before
    assert apply_rename(folder, external).journal_path.is_file()


@pytest.mark.parametrize("latest", [False, True])
def test_journal_invalid_paths_block_cli_and_api(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    latest: bool,
) -> None:
    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    second = apply_rename(folder, first.undo_csv_path)
    plan = analyze_folder(folder)
    journal = (second if latest else first).journal_path
    data = json.loads(journal.read_text(encoding="utf-8"))
    prefix = "C:\\" + ("a" * 250 + "\\") * 130
    stem = prefix + "x" * (32766 - len(prefix) - len("a.csv"))
    monkeypatch.setattr(cli, "setup_logging", lambda: logging.getLogger("test_path_length"))

    for invalid in (
        "//?/C:/frames/plan.csv", "//?/UNC/server/share/plan.csv",
        r"\\?/C:\frames\..\plan.csv", r"/\?\C:\frames\plan.csv", r"\/?\UNC\host\share\plan.csv",
        r"\\?\C:\frames\\plan.csv", r"\\?\UNC\server\share\frames\\plan.csv",
        r"\\?\Volume{12345678-1234-1234-1234-123456789abc}\frames\\plan.csv",
        r"\\?\C:\frames/plan.csv", r"\\?\C:\frames\.\plan.csv", r"\\?\C:\frames\..\plan.csv",
        stem + "aa.csv", stem + "\U0001f4c4.csv",
        r"\\\share\plan.csv", r"\\?\UNC\\share\plan.csv",
        r"\\server\\plan.csv", r"\\?\UNC\server\\plan.csv",
        "//" + "a" * 256 + "/share/plan.csv", "//?/UNC/server/" + "b" * 256 + "/plan.csv",
    ):
        data["csv_path"] = invalid
        atomic_write_json(journal, data)
        before = _transaction_files(folder)
        caplog.clear()
        assert cli.main(["apply", "--folder", str(folder), "--csv", str(plan.csv_path)]) == 1
        assert journal.name in caplog.text and "csv_path" in caplog.text
        assert _web_action(folder, "rename") == "failed"
        state = _refresh(folder)
        assert not any(state["actions"].values())
        assert any(journal.name in line and "csv_path" in line for line in state["warnings"])
        assert _transaction_files(folder) == before

    for valid in (
        r"\\?\C:\frames\missing.csv", r"C:\frames\\missing.csv",
        r"\\?\UNC\host\share\missing.csv", "//host/share/missing.csv",
    ):
        data["csv_path"] = valid
        atomic_write_json(journal, data)
        assert _refresh(folder)["actions"]["rename"]
        preview_rename(folder, plan.csv_path)

    data["csv_path"] = stem + "a.csv"
    atomic_write_json(journal, data)
    assert _refresh(folder)["actions"]["rename"]
    assert _web_action(folder, "rename") == "completed"


@pytest.mark.parametrize("explicit", [True, False])
def test_cached_plan_accepts_windows_case_alias(frame_directory: Path, explicit: bool) -> None:
    folder = frame_directory
    plan = analyze_folder(folder, output_csv=folder / "FRAME-SORT-PLAN.CSV")
    state = _refresh(folder)
    assert state["actions"]["rename"]
    path = state["artifacts"]["plan_csv"]
    assert plan.csv_path.samefile(path)
    payload = {"folder": str(folder), "confirm": True}
    if explicit:
        payload["csv_path"] = path
    with TestClient(web_app.app) as client:
        response = client.post("/api/rename", headers=ORIGIN, json=payload)
        assert response.status_code == 202
        assert _wait(client, response.json()["job_id"])["status"] == "completed"
    assert _refresh(folder)["actions"]["undo"]


@pytest.mark.parametrize("damage", ["missing_id", "stale_id", "changed_snapshot", "csv_hash"])
def test_after_undo_plan_must_confirm_new_analysis(frame_directory: Path, damage: str) -> None:
    folder = frame_directory
    plan = analyze_folder(folder)
    renamed = apply_rename(folder, plan.csv_path)
    restored = apply_rename(folder, renamed.undo_csv_path)
    if damage in ("changed_snapshot", "csv_hash"):
        plan = analyze_folder(folder)
    data = json.loads(plan.metadata_path.read_text(encoding="utf-8"))
    data["base_transaction_id"] = restored.transaction_id
    if damage == "missing_id":
        del data["plan_id"]
    elif damage == "changed_snapshot":
        data["snapshot"][0]["size"] += 1
    elif damage == "csv_hash":
        del data["csv_sha256"]
    atomic_write_json(plan.metadata_path, data)
    before = _transaction_files(folder)
    state = _refresh(folder)
    assert state["warnings"]
    assert state["actions"] == {"analyze": True, "rename": False, "undo": False, "rebuild": False}
    assert _web_action(folder, "rename") == "failed"
    assert _transaction_files(folder) == before


@pytest.mark.parametrize("action", ["preview", "apply", "script", "undo", "rebuild"])
@pytest.mark.parametrize(("field", "value"), [("kind", "undo"), ("undo_plan_id", "other")])
def test_history_replaced_during_strict_check(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, action: str, field: str, value: str,
) -> None:
    import rename_frames
    from frame_sorter import renamer, service

    folder = frame_directory
    result = apply_rename(folder, analyze_folder(folder).csv_path)
    journal = result.journal_path
    original = json.loads(journal.read_text(encoding="utf-8"))
    before = _transaction_files(folder)
    calls = []
    kind = renamer.transaction_kind
    encoded = []

    def replace_record(*args, **kwargs):
        if kwargs.get("verified_metadata"):
            calls.append(True)
            if len(calls) == (2 if action == "undo" else 1):
                atomic_write_json(journal, {**original, field: value})
        return kind(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(renamer, "transaction_kind", replace_record)
        patch.setattr(service, "rebuild_sequence", lambda *args: encoded.append(args))
        patch.setattr(cli, "setup_logging", lambda: logging.getLogger("history"))
        args = ["--folder", str(folder), "--csv", str(result.undo_csv_path)]
        if action == "script":
            assert rename_frames.main([*args, "--apply"]) == 1
        elif action in ("preview", "apply"):
            assert cli.main([action, *args]) == 1
        else:
            assert _web_action(folder, action) == "failed"

    assert len(calls) == (2 if action == "undo" else 1)
    assert not encoded
    if os.name == "nt":
        assert _transaction_files(folder) == before
        atomic_write_json(journal, {**original, field: value})
    assert json.loads(journal.read_text(encoding="utf-8")) == {**original, field: value}
    damaged = _transaction_files(folder)
    with pytest.raises(ValidationError):
        apply_rename(folder, result.undo_csv_path)
    assert _transaction_files(folder) == damaged
    atomic_write_json(journal, original)
    assert before == _transaction_files(folder)
    assert not folder.with_name(folder.name + "_sorted.mp4").exists()
    preview_rename(folder, result.undo_csv_path)
    assert _web_action(folder, "undo") == "completed"


@pytest.mark.parametrize("restore", [False, True])
def test_history_changed_during_copy_validation(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, restore: bool,
) -> None:
    from frame_sorter import service

    folder = frame_directory
    renamed = apply_rename(folder, analyze_folder(folder).csv_path)
    record = json.loads(renamed.journal_path.read_text(encoding="utf-8"))
    copies = []
    hash_file = service.file_sha256

    def change_on_first_hash(path):
        if not copies:
            copies.append(path.parent)
            atomic_write_json(renamed.journal_path, {**record, "kind": "undo"})
            if restore:
                atomic_write_json(renamed.journal_path, record)
        return hash_file(path)

    monkeypatch.setattr(service, "file_sha256", change_on_first_hash)
    monkeypatch.setattr(service, "rebuild_sequence", lambda *args: pytest.fail("Запущен кодировщик"))
    expected = PlanExpectation("undo", renamed.transaction_id)
    with pytest.raises(ValidationError, match="история"):
        rebuild_sorted_video(
            folder, None, None, undo_csv=renamed.undo_csv_path, expected=expected, emit_event=lambda event: None,
        )
    assert len(copies) == 1 and not copies[0].exists()


@pytest.mark.skipif(os.name != "nt", reason="Защита файлов истории Windows")
@pytest.mark.parametrize("earlier", [False, True])
@pytest.mark.parametrize("action", ["sort", "undo", "rebuild", "web"])
def test_link_to_history_file_blocks_strict_check(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, action: str, earlier: bool,
) -> None:
    from frame_sorter import service

    folder = frame_directory
    result = apply_rename(folder, analyze_folder(folder).csv_path)
    journal = result.journal_path
    if earlier:
        apply_rename(folder, result.undo_csv_path)
        result = apply_rename(folder, analyze_folder(folder).csv_path)
    plan = analyze_folder(folder).csv_path if action == "sort" else result.undo_csv_path
    physical = journal.rename(folder.parent / "history.json")
    journal.symlink_to(physical)
    before = _transaction_files(folder)
    snapshots = []
    capture = service._capture_frames

    def record_copy(*args):
        copied = capture(*args)
        snapshots.append(copied.folder)
        return copied

    with monkeypatch.context() as patch:
        patch.setattr(service, "_capture_frames", record_copy)
        patch.setattr(service, "rebuild_sequence", lambda *args: pytest.fail("Запущен кодировщик"))
        patch.setattr(cli, "setup_logging", lambda: logging.getLogger("history"))
        if action == "web":
            assert _web_action(folder, "rebuild") == "failed"
        elif action == "rebuild":
            expected = PlanExpectation("undo", result.transaction_id)
            with pytest.raises(ValidationError, match="истори"):
                rebuild_sorted_video(
                    folder, None, None, undo_csv=plan, expected=expected,
                    emit_event=lambda event: None,
                )
        else:
            for command, operation in (("preview", preview_rename), ("apply", apply_rename)):
                with pytest.raises(ValidationError, match="истори"):
                    operation(folder, plan)
                assert cli.main([command, "--folder", str(folder), "--csv", str(plan)]) == 1

    assert journal.is_symlink() and _transaction_files(folder) == before
    assert not snapshots and not folder.with_name(folder.name + "_sorted.mp4").exists()
    journal.unlink()
    physical.rename(journal)
    preview_rename(folder, plan)
    apply_rename(folder, plan)


@pytest.mark.skipif(os.name != "nt", reason="Каталог истории Windows")
def test_link_to_history_directory_allows_regular_records(frame_directory: Path) -> None:
    folder = frame_directory
    result = apply_rename(folder, analyze_folder(folder).csv_path)
    state = result.journal_path.parent
    actual = state.rename(folder.parent / "history")
    state.symlink_to(actual, target_is_directory=True)
    preview_rename(folder, result.undo_csv_path)
    restored = apply_rename(folder, result.undo_csv_path)
    assert restored.journal_path.parent.samefile(actual)
