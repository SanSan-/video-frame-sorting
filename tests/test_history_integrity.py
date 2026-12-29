"""Проверка всей истории перед выбором, просмотром и исполнением операции."""

import os
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest

from frame_sorter.exceptions import TransactionError, ValidationError
from frame_sorter.io_utils import (
    STATE_DIRECTORY_NAME,
    atomic_write_json,
    metadata_path_for,
    read_artifact_json,
    snapshot_digest,
)
from frame_sorter.renamer import LOCK_FILE_NAME
from frame_sorter.service import (
    analyze_folder,
    apply_rename,
    preview_rename,
    rebuild_video,
    recover_transaction,
)
from frame_sorter.web.workflow import inspect_folder_artifacts


def _files(folder: Path) -> dict[Path, bytes]:
    return {
        p: p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file() and p.name != LOCK_FILE_NAME
    }


def _legacy_journal(path: Path) -> None:
    journal = read_artifact_json(path)
    journal["schema_version"] = 1
    fields = (
        "kind", "generation", "undo_plan_id", "entry_count", "entries_sha256",
        "undo_files", "undo_stages",
    )
    for field in fields:
        journal.pop(field, None)
    atomic_write_json(path, journal)


@pytest.mark.parametrize("moved", [False, True])
@pytest.mark.parametrize("damage", ["size", "sha256", "missing_size", "missing_hash", "float", None])
def test_legacy_entry_must_match_snapshot(frame_directory: Path, moved: bool, damage: str | None) -> None:
    folder = frame_directory
    result = apply_rename(folder, analyze_folder(folder).csv_path)
    _legacy_journal(result.journal_path)
    journal = read_artifact_json(result.journal_path)
    undo = result.undo_csv_path
    if moved:
        original = undo
        undo = original.rename(folder.parent / "restore.csv")
        metadata_path_for(original).rename(metadata_path_for(undo))
    assert preview_rename(folder, undo).rename_count == result.renamed_count
    if damage is None:
        assert apply_rename(folder, undo).renamed_count == result.renamed_count
        return

    entry = journal["entries"][-1]
    if damage == "missing_size":
        del entry["size"]
    elif damage == "missing_hash":
        del entry["sha256"]
    elif damage == "float":
        entry["size"] = float(entry["size"])
    else:
        entry[damage] = 1 if damage == "size" else "0" * 64
    atomic_write_json(result.journal_path, journal)
    before = _files(folder.parent)
    for operation in (apply_rename, preview_rename):
        with pytest.raises(ValidationError):
            operation(folder, undo)
        assert _files(folder.parent) == before
    actions = inspect_folder_artifacts(folder)["actions"]
    assert not actions["undo"] and not actions["rebuild"]


def test_modern_entry_checked_even_with_recalculated_digest(frame_directory: Path) -> None:
    result = apply_rename(frame_directory, analyze_folder(frame_directory).csv_path)
    journal = read_artifact_json(result.journal_path)
    journal["entries"][0]["size"] += 1
    journal["entries_sha256"] = snapshot_digest(journal["entries"])
    atomic_write_json(result.journal_path, journal)
    with pytest.raises(ValidationError):
        preview_rename(frame_directory, result.undo_csv_path)


@pytest.mark.parametrize("damage", ["missing", "arbitrary", "lost_history"])
def test_sort_label_does_not_prove_sort(frame_directory: Path, damage: str) -> None:
    folder = frame_directory
    result = apply_rename(folder, analyze_folder(folder).csv_path)
    restored = apply_rename(folder, result.undo_csv_path)
    journal = read_artifact_json(restored.journal_path)
    journal["kind"] = "sort"
    if damage == "missing":
        del journal["plan_id"]
    elif damage == "arbitrary":
        journal["plan_id"] = "a" * 64
    else:
        result.journal_path.unlink()
        del journal["generation"]
    atomic_write_json(restored.journal_path, journal)
    before = _files(folder)
    actions = inspect_folder_artifacts(folder)["actions"]
    assert actions == {"analyze": True, "rename": False, "undo": False, "rebuild": False}
    with pytest.raises(ValidationError):
        apply_rename(folder, restored.undo_csv_path)
    assert _files(folder) == before
    again = apply_rename(folder, analyze_folder(folder).csv_path)
    preview_rename(folder, again.undo_csv_path)


@pytest.mark.parametrize("action", ["refresh", "analyze", "preview", "apply", "rebuild", "recover"])
def test_inaccessible_journal_listing_blocks_operation(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder)
    assert preview_rename(folder, plan.csv_path).rename_count > 0
    state = folder / STATE_DIRECTORY_NAME
    state.mkdir()
    atomic_write_json(state / "transaction-hidden.json", {"status": "phase1"})
    before = _files(folder)
    scan = os.scandir

    def inaccessible(path):
        if Path(path) == state:
            raise PermissionError("Нет доступа к списку")
        return scan(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", inaccessible)
        if action == "refresh":
            workflow = inspect_folder_artifacts(folder)
            assert workflow["warnings"] and not any(workflow["actions"].values())
        else:
            operations = {
                "analyze": lambda: analyze_folder(folder, folder / "other.csv"),
                "preview": lambda: preview_rename(folder, plan.csv_path),
                "apply": lambda: apply_rename(folder, plan.csv_path),
                "rebuild": lambda: rebuild_video(folder),
                "recover": lambda: recover_transaction(folder),
            }
            with pytest.raises(TransactionError, match="Нет доступа к списку"):
                operations[action]()
    assert _files(folder) == before


@pytest.mark.parametrize("legacy", [False, True])
def test_new_sort_after_moved_legacy_undo(frame_directory: Path, legacy: bool) -> None:
    """Потеря прежней местной пары не отменяет доказательство новой сортировки."""
    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    _legacy_journal(first.journal_path)
    external = first.undo_csv_path.rename(folder.parent / "external.csv")
    metadata_path_for(first.undo_csv_path).rename(metadata_path_for(external))
    restored = apply_rename(folder, external)
    latest = apply_rename(folder, analyze_folder(folder).csv_path)
    if legacy:
        for i, result in enumerate((first, restored, latest), 1):
            _legacy_journal(result.journal_path)
            os.utime(result.journal_path, (i, i))
    actions = inspect_folder_artifacts(folder)["actions"]
    assert actions["undo"] and actions["rebuild"]
    preview_rename(folder, latest.undo_csv_path)
    apply_rename(folder, latest.undo_csv_path)


@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize("apply", [False, True])
def test_modified_earlier_record_invalidates_sort_check(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, apply: bool, restore: bool,
) -> None:
    from frame_sorter import renamer

    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    apply_rename(folder, first.undo_csv_path)
    plan = analyze_folder(folder)
    before = _files(folder)
    data = read_artifact_json(first.journal_path)
    original = renamer._check_sort_identity

    def replace_record(*args):
        original(*args)
        atomic_write_json(first.journal_path, {**data, "undo_plan_id": "changed"})
        if restore:
            atomic_write_json(first.journal_path, data)

    with monkeypatch.context() as patch:
        patch.setattr(renamer, "_check_sort_identity", replace_record)
        with pytest.raises(ValidationError, match="история"):
            (apply_rename if apply else preview_rename)(folder, plan.csv_path)
    atomic_write_json(first.journal_path, data)
    assert _files(folder) == before
    preview_rename(folder, plan.csv_path)


def _swap_history(journal: Path) -> None:
    state = journal.parent
    saved = state.with_name("saved")
    incoming = state.with_name("incoming")
    data = read_artifact_json(journal)
    atomic_write_json(incoming / journal.name, {**data, "undo_plan_id": "other"})
    try:
        state.rename(saved)
        incoming.rename(state)
        assert read_artifact_json(journal)["undo_plan_id"] == "other"
    finally:
        if saved.exists():
            if state.exists():
                state.rename(incoming)
            saved.rename(state)
        (incoming / journal.name).unlink()
        incoming.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="Наблюдение за каталогом в Windows")
@pytest.mark.parametrize("kind", ["first", "sort", "undo", "neighbor"])
@pytest.mark.parametrize("action", [preview_rename, apply_rename])
def test_history_directory_during_strict_check(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, kind: str, action,
) -> None:
    from frame_sorter import renamer

    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    if kind != "first":
        first = apply_rename(folder, plan)
        plan = first.undo_csv_path if kind == "undo" else analyze_folder(folder).csv_path
    preview_rename(folder, plan)
    before = _files(folder)
    hashes = renamer.protected_frame_hashes
    observed = []

    def intercept(sequence):
        result = hashes(sequence)
        observed.append(sequence.folder)
        if kind in ("sort", "undo"):
            _swap_history(first.journal_path)
        else:
            path = folder / ("neighbor" if kind == "neighbor" else STATE_DIRECTORY_NAME)
            path.mkdir()
            path.rmdir()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(renamer, "protected_frame_hashes", intercept)
        if kind == "neighbor":
            action(folder, plan)
            assert observed == [folder]
            return
        with pytest.raises(ValidationError, match="история"):
            action(folder, plan)
    assert observed == [folder]
    assert _files(folder) == before
    action(folder, plan)


@pytest.mark.skipif(os.name != "nt", reason="Наблюдение за каталогом в Windows")
@pytest.mark.parametrize("change", ["directory", "earlier", "latest", "mapped_first", "mapped_last", "listing", "last"])
def test_history_directory_during_web_copy(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    import shutil
    import subprocess

    from frame_sorter import service
    from tests.test_web_app import _web_action

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Требуются FFmpeg и ffprobe.")
    folder = frame_directory
    original = folder.with_suffix(".mp4")
    output = folder.with_name(folder.name + "_sorted.mp4")
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "testsrc2=size=96x64:rate=25:duration=0.48", "-an", "-c:v", "libx264", original,
    ], check=True, timeout=15)
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    latest = apply_rename(folder, analyze_folder(folder).csv_path)
    before = _files(folder)
    copies = []
    copy = service.shutil.copyfileobj

    def swap(source, target):
        copy(source, target)
        if not copies:
            copies.append(Path(target.name).parent)
            if change in {"listing", "last"}:
                return
            if change == "directory":
                _swap_history(first.journal_path)
            elif change.startswith("mapped"):
                with ExitStack() as writer:
                    _mapped_write((first if change == "mapped_first" else latest).journal_path, writer)
            else:
                _hold_reverted_write(handles, (first if change == "earlier" else latest).journal_path)

    with ExitStack() as handles, monkeypatch.context() as patch:
        if change in {"listing", "last"}:
            handles.enter_context(_change_during_acquisition(monkeypatch, latest.journal_path, change))
        patch.setattr(service.shutil, "copyfileobj", swap)
        assert _web_action(folder, "rebuild") == "failed"
    if change in {"listing", "last"}:
        assert not copies
    else:
        assert copies and not copies[0].exists()
    assert not output.exists()
    assert _files(folder) == before
    assert _web_action(folder, "rebuild") == "completed"
    assert output.stat().st_size > 0


def _hold_reverted_write(handles: ExitStack, journal: Path) -> None:
    raw = journal.read_bytes()
    offset = raw.index(b'csv_path": "') + len(b'csv_path": "')
    writer = handles.enter_context(journal.open("r+b", buffering=0))
    writer.seek(offset)
    writer.write(b"z")
    assert journal.read_bytes() != raw
    writer.seek(offset)
    writer.write(raw[offset:offset + 1])
    assert journal.read_bytes() == raw


@pytest.mark.skipif(os.name != "nt", reason="Контроль открытой записи Windows")
@pytest.mark.parametrize("earlier", [True, False])
@pytest.mark.parametrize("undo", [True, False])
@pytest.mark.parametrize("action", ["preview", "apply", "handoff", "alias"])
def test_open_history_writer_during_check(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, earlier: bool, undo: bool, action: str,
) -> None:
    from frame_sorter import renamer

    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    latest = apply_rename(folder, analyze_folder(folder).csv_path)
    plan = latest.undo_csv_path if undo else analyze_folder(folder).csv_path
    journal = (first if earlier else latest).journal_path
    if action == "alias":
        alias = folder.parent / "other-name.json"
        alias.hardlink_to(journal)
        journal = alias
    before = _files(folder)
    hashes, watch = renamer.protected_frame_hashes, renamer._watch_plan
    attempts = []

    def alter(*args, **kwargs):
        result = hashes(*args, **kwargs)
        attempts.append(journal)
        _hold_reverted_write(handles, journal)
        return result

    @contextmanager
    def release_before_preparation(*args, **kwargs):
        with watch(*args, **kwargs):
            yield
        if action == "handoff":
            handles.close()

    operation = preview_rename if action == "preview" else apply_rename
    with ExitStack() as handles, monkeypatch.context() as patch:
        patch.setattr(renamer, "protected_frame_hashes", alter)
        patch.setattr(renamer, "_watch_plan", release_before_preparation)
        with pytest.raises(ValidationError, match="история"):
            operation(folder, plan)
    assert attempts == [journal]
    preview_rename(folder, plan)
    assert _files(folder) == before
    with journal.open("rb"):
        apply_rename(folder, plan)


def _mapped_write(journal: Path, handles: ExitStack) -> None:
    import mmap

    with journal.open("r+b") as writer:
        mapping = handles.enter_context(mmap.mmap(writer.fileno(), 0))
    offset = mapping.find(b'csv_path": "') + len(b'csv_path": "')
    previous = mapping[offset]
    mapping[offset] = ord("!")
    assert journal.read_bytes()[offset] == ord("!")
    mapping[offset] = previous


@pytest.mark.skipif(os.name != "nt", reason="Отображение файлов Windows")
@pytest.mark.parametrize("earlier", [True, False])
@pytest.mark.parametrize("undo", [True, False])
@pytest.mark.parametrize("action", [preview_rename, apply_rename])
@pytest.mark.parametrize("timing", ["before", "during"])
def test_history_mapping_excluded_through_validation(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, earlier: bool, undo: bool, action, timing: str,
) -> None:
    from frame_sorter import renamer

    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    last = apply_rename(folder, analyze_folder(folder).csv_path)
    journal = (first if earlier else last).journal_path
    plan = last.undo_csv_path if undo else analyze_folder(folder).csv_path
    before = _files(folder)
    hashes = renamer.protected_frame_hashes
    attempts = []

    def probe(*args):
        result = hashes(*args)
        attempts.append(journal)
        with ExitStack() as writer, pytest.raises(PermissionError):
            _mapped_write(journal, writer)
        return result

    with monkeypatch.context() as patch, ExitStack() as handles:
        patch.setattr(renamer, "protected_frame_hashes", probe)
        if timing == "before":
            _mapped_write(journal, handles)
            with pytest.raises(ValidationError, match="истори"):
                action(folder, plan)
            assert not attempts
            assert _files(folder) == before
        else:
            action(folder, plan)
            assert attempts == [journal]
    with journal.open("r+b"):
        pass
    if timing == "before":
        action(folder, plan)


@contextmanager
def _change_during_acquisition(monkeypatch, journal: Path, timing: str):
    from frame_sorter import renamer

    listing, lock = renamer.transaction_journals, renamer.read_lock
    attempts = []
    target = journal
    if timing == "alias":
        target = journal.parent.parent.parent / "journal-link.json"
        target.hardlink_to(journal)

    def touch():
        attempts.append(target)
        with ExitStack() as writer:
            _mapped_write(target, writer)

    def records(root):
        if not attempts and timing == "listing":
            touch()
        return sorted(listing(root), key=lambda entry: entry == journal)

    def acquire(path):
        if not attempts and path == journal:
            touch()
        return lock(path)

    with monkeypatch.context() as patch:
        patch.setattr(renamer, "transaction_journals", records)
        patch.setattr(renamer, "read_lock", acquire)
        yield
    assert attempts == [target]


@pytest.mark.skipif(os.name != "nt", reason="Отображение журналов Windows")
@pytest.mark.parametrize("timing", ["listing", "last", "alias"])
@pytest.mark.parametrize("undo", [True, False])
@pytest.mark.parametrize("action", [preview_rename, apply_rename])
def test_history_protected_from_first_enumeration(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, timing: str, undo: bool, action,
) -> None:
    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    last = apply_rename(folder, analyze_folder(folder).csv_path)
    plan = last.undo_csv_path if undo else analyze_folder(folder).csv_path
    journal = (first if undo else last).journal_path
    before = _files(folder)
    with _change_during_acquisition(monkeypatch, journal, timing):
        with pytest.raises(ValidationError, match="истори"):
            action(folder, plan)
    assert _files(folder) == before
    with journal.open("r+b"):
        pass
    action(folder, plan)


@pytest.mark.skipif(os.name != "nt", reason="Время доступа Windows")
def test_history_access_signal_required(frame_directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from frame_sorter import renamer

    folder = frame_directory
    plan = apply_rename(folder, analyze_folder(folder).csv_path).undo_csv_path
    before = _files(folder)
    with monkeypatch.context() as patch:
        patch.setattr(renamer, "file_access_boundary_ns", lambda: 2**63 - 1)
        for action in (preview_rename, apply_rename):
            with pytest.raises(ValidationError, match="время доступа"):
                action(folder, plan)
    assert _files(folder) == before
    preview_rename(folder, plan)
