"""Проверка чтения прерванной записи в новом процессе Windows."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from frame_sorter import io_utils
from frame_sorter.exceptions import TransactionError
from frame_sorter.service import analyze_folder, apply_rename, preview_rename, recover_transaction
from tests.conftest import content_hashes

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Запись журнала через дескриптор Windows")

_STOP = """
import json, os, sys
from pathlib import Path
from frame_sorter import renamer, service, windows_files

root, plan, event, stop = sys.argv[1:]
folder = Path(root)
publish = renamer._publish_rollback
transfer = windows_files._set_file_info
confirm = renamer._confirm_status
count = 0
names = []

def crash_at_transfer(fd, kind, info):
    global count
    if kind == 3 and Path(info.name).name.startswith("transaction-"):
        count += 1
        if str(count) == stop:
            os._exit(81)
    transfer(fd, kind, info)

def saved_name(fd, temporary, *args, **kwargs):
    names.append(temporary)
    publish(fd, temporary, *args, **kwargs)

def fail(*args):
    raise OSError("Прервано перед подтверждением")

def crash_at_confirmation(fd, data, offset, status, verify):
    class Decision:
        def __getattr__(self, key):
            return getattr(data, key)

        def __getitem__(self, key):
            return data[key]

        def __setitem__(self, key, value):
            if value != ord("0"):
                data[key] = value
                return
            if names:
                entry = next(folder.glob(".frame-sort-state/transaction-*.json"))
                if event == "journal":
                    target = names[0]
                elif event == "frame":
                    target = folder / (".frame-sort-" + entry.stem[12:] + "-00000000.tmp")
                else:
                    target = folder / next(iter(json.loads(data[:])["undo_stages"].values()))
                target.write_bytes(b"foreign")
            else:
                frame = min(folder.glob("*.jpg"))
                stamp = frame.stat().st_mtime_ns
                os.utime(frame, ns=(stamp, stamp + 1_000_000_000))
            if stop == "after":
                data[key] = value
            os._exit(81)

    confirm(fd, Decision(), offset, status, verify)

if event in ("journal", "frame", "undo_part", "rollback"):
    renamer._complete_verified = fail
    renamer._publish_rollback = saved_name
if stop.isdigit():
    windows_files._set_file_info = crash_at_transfer
else:
    renamer._confirm_status = crash_at_confirmation
service.apply_rename(folder, plan)
"""


def _stop(folder: Path, plan: Path, event: str, point: str) -> Path:
    before = set(io_utils.transaction_journals(folder))
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", _STOP, folder, plan, event, point],
        capture_output=True, timeout=30,
    )
    assert result.returncode == 81, result.stderr
    journal, = set(io_utils.transaction_journals(folder)) - before
    return journal


def _assert_recovery(folder, journal, original, explicit):
    selected = journal if explicit else None
    assert recover_transaction(folder, selected) == journal
    assert io_utils.read_artifact_json(journal)["status"] == "rolled_back"
    assert not list(folder.rglob("*.tmp"))
    assert not list(journal.parent.glob("*.transfer"))
    with pytest.raises(TransactionError):
        recover_transaction(folder, selected)
    assert content_hashes(folder) == original


@pytest.mark.parametrize("operation", ["sort", "undo", "no_moves", "journal", "frame", "undo_part"])
@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("point", ["before", "after"])
def test_stopped_during_provisional_decision(
    frame_directory: Path, operation: str, explicit: bool, point: str,
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder).csv_path
    if operation in ("undo", "no_moves"):
        first = apply_rename(folder, plan)
        plan = first.undo_csv_path if operation == "undo" else analyze_folder(folder).csv_path
    before = content_hashes(folder)
    pairs = set(folder.glob("frame-sort-undo-*"))
    times = {p: p.stat().st_mtime_ns for p in folder.glob("*.jpg")}

    journal = _stop(folder, plan, operation, point)

    rollback = operation in ("frame", "journal", "undo_part")
    assert io_utils.read_artifact_json(journal)["status"] == ("rollback_sources" if rollback else "verifying")
    with pytest.raises(TransactionError):
        analyze_folder(folder)
    with pytest.raises(TransactionError):
        apply_rename(folder, plan)
    if rollback:
        foreign, = folder.rglob("*.tmp")
        with pytest.raises(TransactionError):
            recover_transaction(folder, journal if explicit else None)
        assert foreign.read_bytes() == b"foreign"
        foreign.unlink()
    _assert_recovery(folder, journal, before, explicit)
    assert set(folder.glob("frame-sort-undo-*")) == pairs
    for path, stamp in times.items():
        os.utime(path, ns=(stamp, stamp))
    preview_rename(folder, plan)


@pytest.mark.parametrize("event,step", [
    *(("apply", index) for index in range(2, 10)),
    *(("rollback", index) for index in range(9, 12)),
])
@pytest.mark.parametrize("explicit", [True, False])
def test_stop_before_phase_transfer(frame_directory: Path, event: str, step: int, explicit: bool) -> None:
    folder = frame_directory
    before = content_hashes(folder)
    plan = analyze_folder(folder).csv_path

    journal = _stop(folder, plan, event, str(step))

    assert list(journal.parent.glob("*.tmp"))
    with pytest.raises(TransactionError):
        analyze_folder(folder)
    _assert_recovery(folder, journal, before, explicit)
    assert not list(folder.glob("frame-sort-undo-*"))
    preview_rename(folder, plan)


@pytest.mark.parametrize("replace", [False, True])
def test_changed_phase_record_blocks_cleanup(frame_directory: Path, replace: bool) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    plan = analyze_folder(folder).csv_path
    journal = _stop(folder, plan, "apply", "3")
    stage, = journal.parent.glob("*.tmp")
    data = stage.read_bytes()
    if replace:
        stage.rename(stage.with_suffix(".saved"))
    stage.write_bytes(data if replace else data + b" ")

    for chosen in (journal, None):
        with pytest.raises(TransactionError):
            recover_transaction(folder, chosen)
        assert stage.read_bytes() == (data if replace else data + b" ")
        with pytest.raises(TransactionError):
            analyze_folder(folder)

    stage.unlink()
    _assert_recovery(folder, journal, original, True)


_STOP_OPEN = """
import os, sys
from pathlib import Path
from frame_sorter import service, windows_files

root, plan, part = sys.argv[1:]
create = windows_files._open_handle

def stop(path, **kwargs):
    handle = create(path, **kwargs)
    if kwargs.get("exclusive_create") and path.suffix == part and any(Path(root).glob(".frame-sort-*.tmp")):
        print(path, flush=True)
        os._exit(87)
    return handle

windows_files._open_handle = stop
service.apply_rename(root, plan)
"""


@pytest.mark.parametrize("part", [".transfer", ".tmp"])
@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("foreign", [False, True])
def test_stop_at_creation_before_first_write(
    frame_directory: Path, part: str, explicit: bool, foreign: bool,
) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    plan = analyze_folder(folder).csv_path
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", _STOP_OPEN, folder, plan, part],
        capture_output=True, timeout=30,
    )
    assert result.returncode == 87, result.stderr
    temporary = Path(result.stdout.decode("utf-8").strip())
    journal, = io_utils.transaction_journals(folder)
    assert temporary.parent == journal.parent
    assert not temporary.exists()
    assert list(folder.glob(".frame-sort-*.tmp"))
    if foreign:
        temporary.write_bytes(b"foreign")
        with pytest.raises(TransactionError):
            recover_transaction(folder, journal if explicit else None)
        assert temporary.read_bytes() == b"foreign"
        temporary.unlink()
    _assert_recovery(folder, journal, original, explicit)
    preview_rename(folder, plan)
