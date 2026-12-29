from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from frame_sorter.web import app as web_app
from frame_sorter.web.job_store import SQLiteJobStore


ORIGIN = {"Origin": "http://testserver"}


class FakeService:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.block = False
        self.renamed = False
        self.rebuild_calls: list[tuple[Path, Path | None, Path | None]] = []

    def analyze_folder(self, folder, output_csv, *, emit_event):
        emit_event({"progress": 40, "message": "Кадры сравниваются."})
        if self.block:
            assert self.release.wait(2)
        csv_path = output_csv or folder / "frame-sort-plan.csv"
        csv_path.write_text(
            "position,source_filename\n",
            encoding="utf-8",
            newline="",
        )
        csv_path.with_suffix(".meta.json").write_text(
            "{}\n",
            encoding="utf-8",
            newline="",
        )
        return {"folder": str(folder), "csv_path": str(csv_path), "frame_count": 4}

    def preview_rename(self, folder, csv_path, *, expected):
        return {"folder": str(folder), "csv_path": str(csv_path), "rename_count": 2}

    def apply_rename(self, folder, csv_path, *, emit_event, expected):
        emit_event({"progress": 60, "message": "Файлы переименовываются."})
        self.renamed = True
        undo_csv = folder / "frame-sort-undo-test.csv"
        _write_sort_journal(folder, undo_csv, "test", source_csv=csv_path)
        return {
            "folder": str(folder),
            "renamed_count": 2,
            "undo_csv_path": str(undo_csv),
        }

    def rebuild_sorted_video(self, folder, original_video, output_video, *, undo_csv, expected, emit_event):
        assert undo_csv.parent == folder and expected.kind == "undo"
        emit_event({"phase": "encoding", "processed": 3, "total": 4})
        emit_event(
            {
                "type": "media_probe",
                "role": "output",
                "phase": "verifying_video",
                "processed": 4,
                "total": 4,
                "container_duration_seconds": "12.500000",
                "message": "Новый MP4 проверен.",
            }
        )
        self.rebuild_calls.append((folder, original_video, output_video))
        return {
            "folder": str(folder),
            "output_video": str(output_video) if output_video is not None else None,
            "frame_count": 4,
        }


def _wait(client: TestClient, job_id: str) -> dict:
    for _ in range(100):
        payload = client.get(f"/api/job/{job_id}").json()
        if payload["terminal"]:
            return payload
        threading.Event().wait(0.01)
    raise AssertionError("Фоновая задача не завершилась.")


def _write_sort_journal(
    folder: Path,
    undo_csv: Path,
    transaction_id: str,
    *,
    source_csv: Path | None = None,
) -> Path:
    from frame_sorter.analysis import sort_plan_id
    from frame_sorter.io_utils import snapshot_digest
    from frame_sorter.models import AnalysisSettings, FrameSequence
    from frame_sorter.renamer import _write_undo_plan

    sequence = FrameSequence(folder, (), (), "test")
    path, plan_id = _write_undo_plan(sequence, [], [], transaction_id=transaction_id, folder=folder)
    assert path == undo_csv
    state_dir = folder / ".frame-sort-state"
    state_dir.mkdir(exist_ok=True)
    journal = state_dir / f"transaction-{transaction_id}.json"
    journal.write_text(
        json.dumps(
            {
                "transaction_id": transaction_id,
                "entries": [],
                "kind": "sort",
                "plan_id": sort_plan_id(AnalysisSettings(), snapshot_digest([]), [], None),
                "undo_plan_id": plan_id,
                "status": "completed",
                "folder": str(folder.resolve()),
                "csv_path": str(source_csv or folder / "frame-sort-plan.csv"),
                "undo_csv_path": str(undo_csv),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
        newline="",
    )
    return journal


def test_analyze_then_confirmed_rename(tmp_path: Path, monkeypatch) -> None:
    service = FakeService()
    monkeypatch.setattr(web_app, "service_api", service)
    client = TestClient(web_app.app)

    started = client.post("/api/analyze", headers=ORIGIN, json={"folder": str(tmp_path)})
    assert started.status_code == 202
    analyzed = _wait(client, started.json()["job_id"])
    assert analyzed["status"] == "completed"
    assert analyzed["result"]["frame_count"] == 4

    rejected = client.post("/api/rename", headers=ORIGIN, json={"folder": str(tmp_path)})
    assert rejected.status_code == 400
    started_rename = client.post(
        "/api/rename",
        headers=ORIGIN,
        json={"folder": str(tmp_path), "confirm": True},
    )
    assert started_rename.status_code == 202
    renamed = _wait(client, started_rename.json()["job_id"])
    assert renamed["status"] == "completed"
    assert service.renamed is True


def test_only_one_background_job_is_active(tmp_path: Path, monkeypatch) -> None:
    service = FakeService()
    service.block = True
    monkeypatch.setattr(web_app, "service_api", service)
    client = TestClient(web_app.app)
    first = client.post("/api/analyze", headers=ORIGIN, json={"folder": str(tmp_path)})
    try:
        second = client.post("/api/analyze", headers=ORIGIN, json={"folder": str(tmp_path)})
        assert second.status_code == 409
    finally:
        service.release.set()
    assert _wait(client, first.json()["job_id"])["status"] == "completed"


def _enable_test_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_app, "service_api", FakeService())
    monkeypatch.setenv(web_app.WEB_RUNTIME_LOGGING_ENV, "1")
    monkeypatch.setenv("WEB_JOB_DB", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setattr(web_app, "setup_web_logging", lambda: None)


def _run_test_analysis(client: TestClient, folder: Path) -> str:
    response = client.post("/api/analyze", headers=ORIGIN, json={"folder": str(folder)})
    assert response.status_code == 202
    job_id = response.json()["job_id"]
    assert _wait(client, job_id)["status"] == "completed"
    return job_id


@pytest.mark.parametrize("previous", [False, True])
@pytest.mark.parametrize("failure", ["save", "start"])
def test_start_failure_preserves_last_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous: bool, failure: str,
) -> None:
    _enable_test_history(tmp_path, monkeypatch)

    def refuse(*args, **kwargs):
        raise RuntimeError("отказ запуска")

    with TestClient(web_app.app) as client:
        if previous:
            _run_test_analysis(client, tmp_path)
        store = web_app._job_store
        assert store is not None
        saved = store.list()
        assert len(saved) == int(previous)
        last = client.get("/api/active-job").json()
        with monkeypatch.context() as fault:
            fault.setattr(store if failure == "save" else threading.Thread, failure, refuse)
            with pytest.raises(RuntimeError, match="отказ запуска"):
                web_app._start_job("analysis", tmp_path, web_app._run_analysis, None)

        for route in ("/api/active", "/api/active-job"):
            response = client.get(route)
            assert response.status_code == 200
            assert response.json() == last
        assert store.list() == saved
        assert all(not job["active"] for job in client.get("/api/jobs").json()["jobs"])
        assert set(web_app._job_conditions) == set(web_app._jobs) == {job["job_id"] for job in saved}
        assert not web_app._workers
        _run_test_analysis(client, tmp_path)


def _history(client: TestClient) -> dict[str, dict]:
    jobs = client.get("/api/jobs").json()["jobs"]
    return {row["job_id"]: client.get(f"/api/jobs/{row['job_id']}").json() for row in jobs}


def _check_recent_jobs(client: TestClient, started: list[str]) -> None:
    expected = started[:0:-1]
    assert len(expected) == 16
    for path in ("job", "jobs"):
        assert client.get(f"/api/{path}/{started[0]}").status_code == 404
    jobs = client.get("/api/jobs?limit=100").json()["jobs"]
    assert [item["job_id"] for item in jobs] == expected
    assert all(not item["active"] for item in jobs)
    store = web_app._job_store
    assert store is not None
    assert [item["job_id"] for item in store.list()] == expected
    for path in ("active", "active-job"):
        assert client.get(f"/api/{path}").json()["job_id"] == started[-1]


def test_history_after_failed_terminal_save(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_test_history(tmp_path, monkeypatch)
    with TestClient(web_app.app) as client:
        store = web_app._job_store
        assert store is not None
        save = store.save

        def refuse_terminal(snapshot, *args, **kwargs):
            if snapshot["terminal"]:
                raise sqlite3.OperationalError("отказ сохранения завершения")
            save(snapshot, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(store, "save", refuse_terminal)
            first = _run_test_analysis(client, tmp_path)
        assert client.get(f"/api/job/{first}").json()["persistence_error"] == "отказ сохранения завершения"
        assert store.load(first)["active"]
        started = [first, *(_run_test_analysis(client, tmp_path) for _ in range(16))]
        _check_recent_jobs(client, started)
    with TestClient(web_app.app) as client:
        _check_recent_jobs(client, started)


@pytest.mark.parametrize("clock", ["backwards", "same"])
def test_history_uses_launch_order_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: str,
) -> None:
    _enable_test_history(tmp_path, monkeypatch)
    # При равных датах сортировка идентификаторов также даёт обратный порядок.
    numbers = iter(range(17, 0, -1))
    monkeypatch.setattr(web_app, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=next(numbers))))
    now = 1000.0
    monkeypatch.setattr(web_app, "time", SimpleNamespace(time=lambda: now))
    started = []
    with TestClient(web_app.app) as client:
        for i in range(17):
            if clock == "backwards":
                now = 1000.0 + i if i < 16 else 500.0
            started.append(_run_test_analysis(client, tmp_path))
        _check_recent_jobs(client, started)
    with TestClient(web_app.app) as client:
        _check_recent_jobs(client, started)


def _deny_commit(action: int, operation: str | None, *_args) -> int:
    if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _refuse_start(
    folder: Path, monkeypatch: pytest.MonkeyPatch, store: SQLiteJobStore, failure: str,
) -> None:
    workers: list[threading.Thread] = []
    service_calls: list[Path] = []
    start = threading.Thread.start

    def track_start(worker: threading.Thread) -> None:
        if failure == "start":
            raise RuntimeError("отказ запуска")
        start(worker)
        workers.append(worker)

    def unexpected_analysis(folder, *_args, **_kwargs):
        service_calls.append(folder)
        return {}

    with monkeypatch.context() as fault:
        fault.setattr(threading.Thread, "start", track_start)
        fault.setattr(web_app.service_api, "analyze_folder", unexpected_analysis)
        if failure == "commit":
            store._connection.set_authorizer(_deny_commit)
        try:
            expected = RuntimeError if failure == "start" else sqlite3.DatabaseError
            with pytest.raises(expected):
                web_app._start_job("analysis", folder, web_app._run_analysis, None)
        finally:
            store._connection.set_authorizer(None)
        for worker in workers:
            worker.join(timeout=3)
            assert not worker.is_alive()
    assert len(workers) == int(failure == "commit")
    assert not service_calls
    assert not store._connection.in_transaction
    assert not web_app._workers


@pytest.mark.parametrize("failure", ["start", "commit"])
def test_start_failure_preserves_full_history_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _enable_test_history(tmp_path, monkeypatch)
    with TestClient(web_app.app) as client:
        for _ in range(16):
            _run_test_analysis(client, tmp_path)
        store = web_app._job_store
        assert store is not None
        saved = store.list()
        history = _history(client)
        assert len(history) == len(saved) == 16
        assert all(job["events"][-1]["event"]["type"] == "done" for job in history.values())
        previous = client.get("/api/active-job").json()

        _refuse_start(tmp_path, monkeypatch, store, failure)

        assert _history(client) == history
        assert store.list() == saved
        for route in ("/api/active", "/api/active-job"):
            assert client.get(route).json() == previous

    with TestClient(web_app.app) as client:
        assert _history(client) == history
        store = web_app._job_store
        assert store is not None and store.list() == saved
        new_id = _run_test_analysis(client, tmp_path)
        remaining = _history(client)
        assert len(remaining) == 16
        assert remaining.pop(new_id)["status"] == "completed"
        oldest = saved[-1]["job_id"]
        del history[oldest]
        assert remaining == history
        assert store.list()[1:] == saved[:-1]
        assert client.get(f"/api/jobs/{oldest}").status_code == 404


@pytest.mark.parametrize("version", ["local-return-v1", "local-return-v2"])
def test_direct_rename_rejects_stale_algorithm_without_changing_frames(
    frame_directory: Path,
    version: str,
) -> None:
    from frame_sorter.io_utils import atomic_write_json
    from frame_sorter.service import analyze_folder
    from tests.conftest import content_hashes

    analysis = analyze_folder(frame_directory)
    metadata = json.loads(analysis.metadata_path.read_text(encoding="utf-8"))
    metadata["algorithm_version"] = version
    atomic_write_json(analysis.metadata_path, metadata)
    before = content_hashes(frame_directory)
    client = TestClient(web_app.app)

    started = client.post(
        "/api/rename",
        headers=ORIGIN,
        json={"folder": str(frame_directory), "confirm": True},
    )

    assert started.status_code == 202
    completed = _wait(client, started.json()["job_id"])
    assert completed["status"] == "failed"
    assert "новый анализ" in completed["error"]
    assert content_hashes(frame_directory) == before
    assert not (frame_directory / ".frame-sort-state").exists()
    assert not list(frame_directory.glob(".frame-sort-*.tmp"))
    assert not list(frame_directory.glob("frame-sort-undo-*.csv"))


@pytest.mark.parametrize("override", [None, "undo-v1", "base_transaction_id"])
def test_direct_rename_rejects_restored_plan_after_undo(
    frame_directory: Path,
    override: str | None,
) -> None:
    from frame_sorter.io_utils import atomic_write_json
    from frame_sorter.service import analyze_folder, apply_rename
    from tests.conftest import content_hashes

    plan = analyze_folder(frame_directory)
    previous_pair = {path: path.read_bytes() for path in (plan.csv_path, plan.metadata_path)}
    original = content_hashes(frame_directory)
    renamed = apply_rename(frame_directory, plan.csv_path)
    restored = apply_rename(frame_directory, renamed.undo_csv_path)
    analyze_folder(frame_directory)
    newer = restored.journal_path.stat().st_mtime_ns + 10_000_000_000
    for path, data in previous_pair.items():
        if path == plan.metadata_path and override is not None:
            metadata = json.loads(data.decode("utf-8"))
            if override == "base_transaction_id":
                metadata[override] = restored.transaction_id
            else:
                metadata["algorithm_version"] = override
            atomic_write_json(path, metadata)
        else:
            path.write_bytes(data)
        os.utime(path, ns=(newer, newer))
    client = TestClient(web_app.app)
    started = client.post(
        "/api/rename",
        headers=ORIGIN,
        json={"folder": str(frame_directory), "confirm": True},
    )

    assert started.status_code == 202
    completed = _wait(client, started.json()["job_id"])
    assert completed["status"] == "failed"
    assert "новый анализ" in completed["error"]
    assert content_hashes(frame_directory) == original
    assert set(restored.journal_path.parent.glob("transaction-*.json")) == {
        renamed.journal_path,
        restored.journal_path,
    }
    assert set(frame_directory.glob("frame-sort-undo-*.csv")) == {
        renamed.undo_csv_path,
        restored.undo_csv_path,
    }
    assert not list(frame_directory.glob(".frame-sort-*.tmp"))
    assert web_app.inspect_folder_artifacts(frame_directory)["actions"]["rename"] is False


def _web_action(folder: Path, action: str) -> str:
    client = TestClient(web_app.app)
    started = client.post(
        f"/api/{action}", headers=ORIGIN, json={"folder": str(folder), "confirm": True}
    )
    if started.status_code == 409:
        return "rejected"
    assert started.status_code == 202
    return _wait(client, started.json()["job_id"])["status"]


def _copy_plan(source: Path, target: Path) -> None:
    copyfile(source, target)
    copyfile(source.with_suffix(".meta.json"), target.with_suffix(".meta.json"))


def _transaction_files(folder: Path) -> dict[Path, bytes]:
    return {
        path: path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file() and path.name != ".frame-sort.lock"
    }


def _damage_journal_path(journal: Path, field: str) -> None:
    from frame_sorter.io_utils import atomic_write_json

    record = json.loads(journal.read_text(encoding="utf-8"))
    original = record[field]
    record[field] = original + "\x00" if field == "folder" else original[:-4] + "\x00.csv"
    atomic_write_json(journal, record)


@pytest.mark.parametrize("field", ["folder", "csv_path", "undo_csv_path"])
@pytest.mark.parametrize("older", [False, True])
def test_damaged_journal_blocks_new_plan(frame_directory: Path, field: str, older: bool) -> None:
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    last = apply_rename(folder, first.undo_csv_path)
    analyze_folder(folder)
    assert web_app.inspect_folder_artifacts(folder)["actions"]["rename"]
    damaged = first.journal_path if older else last.journal_path
    _damage_journal_path(damaged, field)
    before = _transaction_files(folder)

    assert _web_action(folder, "rename") == "failed"
    assert _web_action(folder, "analyze") == "failed"
    response = TestClient(web_app.app).post("/api/refresh", headers=ORIGIN, json={"folder": str(folder)})
    assert response.status_code == 200
    state = response.json()["workflow"]
    assert not any(state["actions"].values())
    assert any(damaged.name in warning and field in warning for warning in state["warnings"])
    assert _transaction_files(folder) == before


@pytest.mark.parametrize("operation", ["undo", "rebuild"])
def test_earlier_journal_blocks_direct_web_action(frame_directory: Path, operation: str) -> None:
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    earlier = apply_rename(folder, analyze_folder(folder).csv_path)
    apply_rename(folder, analyze_folder(folder).csv_path)
    assert web_app.inspect_folder_artifacts(folder)["actions"][operation]
    _damage_journal_path(earlier.journal_path, "csv_path")
    before = _transaction_files(folder)

    assert _web_action(folder, operation) == "rejected"
    assert _transaction_files(folder) == before


@pytest.mark.parametrize("operation", ["undo", "rename"])
def test_web_rechecks_all_journals_after_lock(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from frame_sorter import renamer
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    earlier = apply_rename(folder, analyze_folder(folder).csv_path)
    apply_rename(folder, analyze_folder(folder).csv_path)
    if operation == "rename":
        analyze_folder(folder)
    apply_locked = renamer._apply_locked
    before = {}

    def damage_after_lock(*args, **kwargs):
        _damage_journal_path(earlier.journal_path, "undo_csv_path")
        before.update(_transaction_files(folder))
        return apply_locked(*args, **kwargs)

    monkeypatch.setattr(renamer, "_apply_locked", damage_after_lock)
    assert _web_action(folder, operation) == "failed"
    assert before and _transaction_files(folder) == before


def test_cli_refuses_damaged_history(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from frame_sorter import cli
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    earlier = apply_rename(folder, analyze_folder(folder).csv_path)
    latest = apply_rename(folder, analyze_folder(folder).csv_path)
    plan = analyze_folder(folder)
    _damage_journal_path(earlier.journal_path, "csv_path")
    before = _transaction_files(folder)
    monkeypatch.setattr(cli, "setup_logging", lambda: logging.getLogger("test_cli_history"))
    commands = [["analyze"], ["rebuild", "--output-video", str(folder / "result.mp4")]]
    for csv in (latest.undo_csv_path, plan.csv_path):
        commands.extend([[action, "--csv", str(csv)] for action in ("preview", "apply")])

    for command in commands:
        caplog.clear()
        assert cli.main([*command, "--folder", str(folder)]) == 1
        assert earlier.journal_path.name in caplog.text
        assert _transaction_files(folder) == before


def test_web_operation_rejects_undo_instead_of_sort(frame_directory: Path) -> None:
    from frame_sorter.service import analyze_folder, apply_rename

    plan = analyze_folder(frame_directory)
    sorted_frames = apply_rename(frame_directory, plan.csv_path)
    restored = apply_rename(frame_directory, sorted_frames.undo_csv_path)
    _copy_plan(restored.undo_csv_path, plan.csv_path)
    before = _transaction_files(frame_directory)
    assert _web_action(frame_directory, "rename") == "failed"
    assert _transaction_files(frame_directory) == before
    assert web_app.inspect_folder_artifacts(frame_directory)["actions"]["analyze"]


def test_undo_journal_cannot_be_relabelled_as_sort(frame_directory: Path) -> None:
    from frame_sorter.exceptions import ValidationError
    from frame_sorter.io_utils import atomic_write_json
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    renamed = apply_rename(folder, analyze_folder(folder).csv_path)
    restored = apply_rename(folder, renamed.undo_csv_path)
    journal = json.loads(restored.journal_path.read_text(encoding="utf-8"))
    journal["kind"] = "sort"
    atomic_write_json(restored.journal_path, journal)
    before = _transaction_files(folder)
    actions = web_app.inspect_folder_artifacts(folder)["actions"]
    assert not actions["undo"] and not actions["rebuild"]
    assert _web_action(folder, "undo") == _web_action(folder, "rebuild") == "rejected"
    with pytest.raises(ValidationError):
        apply_rename(folder, restored.undo_csv_path)
    assert _transaction_files(folder) == before


@pytest.mark.parametrize("replacement", ["pair", "targets", "legacy"])
def test_web_operation_undo_requires_selected_sort(
    frame_directory: Path, replacement: str
) -> None:
    from frame_sorter.io_utils import atomic_write_json
    from frame_sorter.service import analyze_folder, apply_rename
    from tests.conftest import content_hashes

    folder = frame_directory
    for index, frame in enumerate(sorted(folder.glob("*.jpg"))):
        frame.rename(folder / f"A {3 * index + 1}.jpg")
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    first_snapshot = content_hashes(folder)
    apply_rename(folder, first.undo_csv_path)
    for frame in list(folder.glob("A *.jpg")):
        frame.rename(folder / frame.name.replace("A", "B"))
    original = content_hashes(folder)
    second = apply_rename(folder, analyze_folder(folder).csv_path)
    assert content_hashes(folder) == first_snapshot
    if replacement == "legacy":
        journal = json.loads(second.journal_path.read_text(encoding="utf-8"))
        for key in ("kind", "entry_count", "undo_plan_id"):
            journal.pop(key, None)
        atomic_write_json(second.journal_path, journal)
    undo_csv = second.undo_csv_path
    undo_meta = undo_csv.with_suffix(".meta.json")
    valid = {path: path.read_bytes() for path in (undo_csv, undo_meta)}
    metadata = json.loads(valid[undo_meta])
    assert "base_transaction_id" not in metadata
    if replacement == "targets":
        metadata["target_names"] = [name.replace("B", "A") for name in metadata["target_names"]]
        atomic_write_json(undo_meta, metadata)
    else:
        _copy_plan(first.undo_csv_path, undo_csv)
    before = _transaction_files(folder)
    assert _web_action(folder, "undo") in {"failed", "rejected"}
    assert _transaction_files(folder) == before
    actions = web_app.inspect_folder_artifacts(folder)["actions"]
    assert not actions["undo"] and not actions["rebuild"]
    assert _web_action(folder, "rebuild") == "rejected"
    for path, data in valid.items():
        path.write_bytes(data)
    assert _web_action(folder, "undo") == "completed"
    assert content_hashes(folder) == original


@pytest.mark.parametrize("replacement", ["sort", "sort_after_preview", "generation"])
def test_web_operation_rechecks_undo_under_lock(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    from frame_sorter.service import analyze_folder, apply_rename
    from tests.conftest import content_hashes

    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    snapshot = content_hashes(folder)
    expected = {}
    preview = web_app.service_api.preview_rename

    def replace_with_sort() -> None:
        replacement_plan = analyze_folder(folder, output_csv=folder.parent / "replacement.csv")
        _copy_plan(replacement_plan.csv_path, first.undo_csv_path)

    def replace_after_preview(*args, **kwargs):
        result = preview(*args, **kwargs)
        if replacement == "generation":
            apply_rename(folder, first.undo_csv_path)
            apply_rename(folder, analyze_folder(folder).csv_path)
        else:
            replace_with_sort()
        assert content_hashes(folder) == snapshot
        expected.update(_transaction_files(folder))
        return result

    if replacement == "sort":
        replace_with_sort()
        expected.update(_transaction_files(folder))
    else:
        monkeypatch.setattr(web_app.service_api, "preview_rename", replace_after_preview)
    status = _web_action(folder, "undo")
    assert status in {"failed", "rejected"}
    assert _transaction_files(folder) == expected


def test_direct_rename_accepts_new_analysis_after_undo(frame_directory: Path) -> None:
    from frame_sorter.service import analyze_folder, apply_rename

    plan = analyze_folder(frame_directory)
    original_csv = plan.csv_path.read_bytes()
    renamed = apply_rename(frame_directory, plan.csv_path)
    restored = apply_rename(frame_directory, renamed.undo_csv_path)
    newer = restored.journal_path.stat().st_mtime_ns + 10_000_000_000
    os.utime(renamed.journal_path, ns=(newer, newer))
    assert web_app.inspect_folder_artifacts(frame_directory)["actions"]["analyze"]

    fresh = analyze_folder(frame_directory)
    metadata = json.loads(fresh.metadata_path.read_text(encoding="utf-8"))
    assert fresh.csv_path.read_bytes() == original_csv
    assert fresh.plan_id != plan.plan_id
    assert metadata["base_transaction_id"] == restored.transaction_id
    assert web_app.inspect_folder_artifacts(frame_directory)["actions"]["rename"]
    client = TestClient(web_app.app)
    started = client.post(
        "/api/rename",
        headers=ORIGIN,
        json={"folder": str(frame_directory), "confirm": True},
    )
    assert started.status_code == 202
    completed = _wait(client, started.json()["job_id"])
    assert completed["status"] == "completed"
    assert completed["rebuild_ready"] is True


def test_rebuild_requires_rename_confirmation_and_new_output(tmp_path: Path, monkeypatch) -> None:
    service = FakeService()
    monkeypatch.setattr(web_app, "service_api", service)
    client = TestClient(web_app.app)

    rejected = client.post(
        "/api/rebuild",
        headers=ORIGIN,
        json={"folder": str(tmp_path), "confirm": True},
    )
    assert rejected.status_code == 409

    analysis = client.post("/api/analyze", headers=ORIGIN, json={"folder": str(tmp_path)})
    assert _wait(client, analysis.json()["job_id"])["status"] == "completed"
    rename = client.post(
        "/api/rename",
        headers=ORIGIN,
        json={"folder": str(tmp_path), "confirm": True},
    )
    renamed = _wait(client, rename.json()["job_id"])
    assert renamed["status"] == "completed"
    assert renamed["rebuild_ready"] is True

    original_video = tmp_path / "исходное видео.mp4"
    original_video.write_bytes(b"mp4")
    output_video = tmp_path / "новое имя.mp4"
    unconfirmed = client.post(
        "/api/rebuild",
        headers=ORIGIN,
        json={"folder": str(tmp_path), "output_video": str(output_video)},
    )
    assert unconfirmed.status_code == 400

    existing_output = tmp_path / "существующее.mp4"
    existing_output.write_bytes(b"mp4")
    overwrite = client.post(
        "/api/rebuild",
        headers=ORIGIN,
        json={
            "folder": str(tmp_path),
            "output_video": str(existing_output),
            "confirm": True,
        },
    )
    assert overwrite.status_code == 409

    started = client.post(
        "/api/rebuild",
        headers=ORIGIN,
        json={
            "folder": str(tmp_path),
            "original_video": str(original_video),
            "output_video": str(output_video),
            "confirm": True,
        },
    )
    assert started.status_code == 202
    rebuilt = _wait(client, started.json()["job_id"])
    assert rebuilt["status"] == "completed"
    assert rebuilt["result"]["output_video"] == str(output_video.resolve())
    assert rebuilt["phase"] == "verifying_video"
    assert rebuilt["processed"] == 4
    assert rebuilt["total"] == 4
    assert rebuilt["diagnostics"][-1]["container_duration_seconds"] == "12.500000"
    detail = client.get(f"/api/jobs/{rebuilt['job_id']}").json()
    assert any(
        entry["event"].get("type") == "media_probe"
        for entry in detail["events"]
    )
    assert service.rebuild_calls == [
        (tmp_path.resolve(), original_video.resolve(), output_video.resolve())
    ]


def test_pick_video_returns_named_path(tmp_path: Path, monkeypatch) -> None:
    selected = tmp_path / "новое имя.mp4"
    monkeypatch.setattr(web_app, "pick_video_path", lambda kind, **_kwargs: selected)
    response = TestClient(web_app.app).post(
        "/api/pick-video",
        headers=ORIGIN,
        json={"kind": "output", "folder": str(tmp_path)},
    )
    assert response.status_code == 200
    assert response.json() == {
        "kind": "output",
        "path": str(selected),
        "original_video": None,
        "output_video": str(selected),
    }


def test_refresh_restores_rebuild_from_existing_undo_pair(
    tmp_path: Path,
    monkeypatch,
) -> None:
    undo_csv = tmp_path / "frame-sort-undo-existing.csv"
    _write_sort_journal(tmp_path, undo_csv, "existing")

    response = TestClient(web_app.app).post(
        "/api/refresh",
        headers=ORIGIN,
        json={"folder": str(tmp_path)},
    )

    assert response.status_code == 200
    workflow = response.json()["workflow"]
    assert workflow["actions"] == {
        "analyze": False,
        "rename": False,
        "undo": True,
        "rebuild": True,
    }
    assert workflow["artifacts"]["undo_csv"] == str(undo_csv)


def test_rebuild_uses_disk_artifact_without_previous_web_job(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = FakeService()
    monkeypatch.setattr(web_app, "service_api", service)
    undo_csv = tmp_path / "frame-sort-undo-existing.csv"
    _write_sort_journal(tmp_path, undo_csv, "existing")

    started = TestClient(web_app.app).post(
        "/api/rebuild",
        headers=ORIGIN,
        json={"folder": str(tmp_path), "confirm": True},
    )

    assert started.status_code == 202
    completed = _wait(TestClient(web_app.app), started.json()["job_id"])
    assert completed["status"] == "completed"
    assert service.rebuild_calls == [(tmp_path.resolve(), None, None)]


def test_undo_uses_disk_artifact_and_resets_workflow(
    frame_directory: Path,
) -> None:
    from frame_sorter.service import analyze_folder, apply_rename

    analysis = analyze_folder(frame_directory)
    renamed = apply_rename(frame_directory, analysis.csv_path)
    client = TestClient(web_app.app)

    unconfirmed = client.post(
        "/api/undo",
        headers=ORIGIN,
        json={"folder": str(frame_directory)},
    )
    assert unconfirmed.status_code == 400

    started = client.post(
        "/api/undo",
        headers=ORIGIN,
        json={"folder": str(frame_directory), "confirm": True},
    )
    assert started.status_code == 202
    completed = _wait(client, started.json()["job_id"])
    assert completed["status"] == "completed"
    assert completed["kind"] == "undo"
    assert completed["message"] == "Исходные имена восстановлены."
    assert completed["result"]["renamed_count"] == renamed.renamed_count
    assert "undo_csv_path" not in completed["result"]
    assert completed["result"]["redo_csv_path"].endswith(".csv")

    refreshed = client.post(
        "/api/refresh",
        headers=ORIGIN,
        json={"folder": str(frame_directory)},
    )
    assert refreshed.status_code == 200
    workflow = refreshed.json()["workflow"]
    assert workflow["actions"] == {
        "analyze": True,
        "rename": False,
        "undo": False,
        "rebuild": False,
    }
    assert workflow["artifacts"]["plan_csv"] is None
    assert workflow["artifacts"]["undo_csv"] is None

    repeated = client.post(
        "/api/undo",
        headers=ORIGIN,
        json={"folder": str(frame_directory), "confirm": True},
    )
    assert repeated.status_code == 409


def test_active_job_snapshot_does_not_read_workflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_if_called(_folder: Path) -> bool:
        raise AssertionError("Активная задача не должна читать журналы транзакций.")

    monkeypatch.setattr(web_app, "_rebuild_ready_for", fail_if_called)
    snapshot = web_app._job_snapshot(
        {
            "folder": str(tmp_path),
            "active": True,
            "logs": [],
            "diagnostics": [],
            "result": None,
        }
    )

    assert snapshot["rebuild_ready"] is False


def test_post_requires_exact_origin_and_loopback_host(tmp_path: Path) -> None:
    client = TestClient(web_app.app)
    assert client.post("/api/analyze", json={"folder": str(tmp_path)}).status_code == 403
    assert client.post(
        "/api/analyze",
        headers={"Origin": "http://localhost"},
        json={"folder": str(tmp_path)},
    ).status_code == 403
    assert client.get("/api/health", headers={"Host": "example.test"}).status_code == 403


def test_index_has_required_short_buttons() -> None:
    response = TestClient(web_app.app).get("/")
    assert response.status_code == 200
    assert "Создать CSV" in response.text
    assert "Переименовать" in response.text
    assert "Вернуть имена" in response.text
    assert '<output id="workflowWarnings"' in response.text
    assert 'id="undo"' in response.text
    assert 'aria-describedby="renameDetail" hidden disabled' in response.text
    assert "Собрать MP4" in response.text
    assert '<label for="original-video">Исходный MP4</label>' in response.text
    assert 'id="original-video"' in response.text
    assert 'id="output-video"' in response.text
    assert '<script src="/static/app.js" type="module"></script>' in response.text
    assert "<img" not in response.text.casefold()


def test_frontend_undo_uses_workflow_action_and_async_endpoint() -> None:
    script = TestClient(web_app.app).get("/static/app.js")

    assert script.status_code == 200
    assert "actions.undo === true" in script.text
    assert "undoButton.hidden = !canUndo" in script.text
    assert "undoButton.disabled = locked || !hasFolder || !canUndo" in script.text
    assert 'window.confirm("Вернуть исходные имена файлов?' in script.text
    assert '"/api/undo"' in script.text


def test_frontend_uses_validated_relative_sse_and_top_level_await() -> None:
    script = TestClient(web_app.app).get("/static/app.js")

    assert script.status_code == 200
    assert "const safeJobId = validatedJobId(jobId)" in script.text
    assert "const streamPath = `/api/stream/${safeJobId}?cursor=${safeCursor}`" in script.text
    assert "new EventSource(streamPath)" in script.text
    assert "await initialize()" in script.text
    assert "initialize().catch" not in script.text


def test_openapi_documents_http_errors() -> None:
    paths = TestClient(web_app.app).get("/openapi.json").json()["paths"]

    assert set(paths["/api/pick"]["post"]["responses"]) >= {"200", "409", "500"}
    assert set(paths["/api/refresh"]["post"]["responses"]) >= {"200", "400", "422"}
    assert set(paths["/api/pick-video"]["post"]["responses"]) >= {"200", "409", "422", "500"}
    for path in ("/api/analyze", "/api/rename", "/api/undo", "/api/rebuild"):
        assert set(paths[path]["post"]["responses"]) >= {"202", "400", "409", "422"}
    for path in ("/api/job/{job_id}", "/api/jobs/{job_id}"):
        assert set(paths[path]["get"]["responses"]) >= {"200", "404", "422"}


def test_sse_replays_events_and_honors_cursor(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(web_app, "service_api", FakeService())
    client = TestClient(web_app.app)
    started = client.post("/api/analyze", headers=ORIGIN, json={"folder": str(tmp_path)})
    completed = _wait(client, started.json()["job_id"])

    stream = client.get(f"/api/stream/{completed['job_id']}?cursor=0")
    assert stream.status_code == 200
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert "id: 1\n" in stream.text
    assert '"type":"done"' in stream.text

    exhausted = client.get(
        f"/api/stream/{completed['job_id']}?cursor={completed['latest_event_id']}"
    )
    assert exhausted.status_code == 200
    assert exhausted.text == ""


@pytest.mark.parametrize("cursor", [9, 14])
def test_sse_recovers_after_unsaved_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cursor: int,
) -> None:
    _enable_test_history(tmp_path, monkeypatch)
    ready = threading.Event()
    release = threading.Event()

    def analyze(_folder, _output_csv, *, emit_event):
        emit_event({"progress": 20})
        emit_event({"progress": 40})
        ready.set()
        assert release.wait(5)
        return {}

    monkeypatch.setattr(web_app.service_api, "analyze_folder", analyze)
    with TestClient(web_app.app) as client:
        store = web_app._job_store
        assert store is not None
        try:
            started = client.post("/api/analyze", headers=ORIGIN, json={"folder": str(tmp_path)})
            job_id = started.json()["job_id"]
            assert ready.wait(5)
            snapshot = store.load(job_id)
            assert snapshot is not None
            assert [entry["id"] for entry in snapshot["events"]] == list(range(1, 9))

            def refuse(*_args, **_kwargs):
                raise sqlite3.OperationalError("отказ записи")

            monkeypatch.setattr(store, "save", refuse)
            for number in range(9, cursor + 1):
                web_app._append_log(job_id, f"Сообщение {number}")
            stream = web_app._iter_sse(job_id, 8)
            for number in range(9, cursor + 1):
                assert next(stream).startswith(f"id: {number}\n")
            stream.close()
        finally:
            release.set()
        assert _wait(client, job_id)["persistence_error"] == "отказ записи"
        assert store.load(job_id) == snapshot

    with TestClient(web_app.app) as client:
        path = f"/api/stream/{job_id}"
        resumed = client.get(path, params={"cursor": cursor})
        assert resumed.status_code == 200
        lines = resumed.text.splitlines()
        assert len(lines) == 3
        event_id = int(lines[0].removeprefix("id: "))
        assert cursor < event_id <= 2**53 - 1
        terminal = json.loads(lines[1].removeprefix("data: "))
        assert terminal["type"] == "done" and terminal["status"] == "interrupted"
        recovered = client.get(f"/api/jobs/{job_id}").json()
        assert recovered["latest_event_id"] == event_id
        assert recovered["events"][-1] == {"id": event_id, "event": terminal}
        assert client.get(path, params={"cursor": event_id}).text == ""

    with TestClient(web_app.app) as client:
        assert client.get(f"/api/jobs/{job_id}").json() == recovered
        assert client.get(path, headers={"Last-Event-ID": str(event_id)}).text == ""


def test_sse_sends_keep_alive_while_waiting(monkeypatch) -> None:
    job_id = "sse-keep-alive"
    task = {
        "job_id": job_id,
        "events": [],
        "terminal": False,
        "terminal_event": None,
        "latest_event_id": 0,
    }
    condition = threading.Condition(web_app._state_lock)
    monkeypatch.setattr(web_app, "SSE_KEEP_ALIVE_SECONDS", 0.0)
    with web_app._state_lock:
        web_app._jobs[job_id] = task
        web_app._job_conditions[job_id] = condition

    stream = web_app._iter_sse(job_id, 0)
    try:
        assert next(stream) == ": keep-alive\n\n"
        done = {"type": "done", "status": "completed"}
        with web_app._state_lock:
            task["events"].append((1, done))
            task["terminal"] = True
            task["terminal_event"] = done
            task["latest_event_id"] = 1
        assert list(stream) == ['id: 1\ndata: {"type":"done","status":"completed"}\n\n']
    finally:
        with web_app._state_lock:
            web_app._jobs.pop(job_id, None)
            web_app._job_conditions.pop(job_id, None)


def test_job_logs_and_events_are_bounded(tmp_path: Path, monkeypatch) -> None:
    class ChattyService(FakeService):
        def analyze_folder(self, folder, output_csv, *, emit_event):
            for index in range(2_100):
                emit_event({"progress": 50, "message": f"Стадия {index}"})
            return super().analyze_folder(folder, output_csv, emit_event=emit_event)

    monkeypatch.setattr(web_app, "service_api", ChattyService())
    client = TestClient(web_app.app)
    started = client.post("/api/analyze", headers=ORIGIN, json={"folder": str(tmp_path)})
    completed = _wait(client, started.json()["job_id"])
    detailed = client.get(f"/api/jobs/{completed['job_id']}").json()

    assert len(detailed["logs"]) == web_app.LOG_HISTORY_LIMIT
    assert len(detailed["events"]) == web_app.EVENT_HISTORY_LIMIT
    assert detailed["events"][-1]["event"]["type"] == "done"


def test_background_worker_is_not_daemon(tmp_path: Path, monkeypatch) -> None:
    service = FakeService()
    service.block = True
    monkeypatch.setattr(web_app, "service_api", service)
    client = TestClient(web_app.app)
    started = client.post("/api/analyze", headers=ORIGIN, json={"folder": str(tmp_path)})
    job_id = started.json()["job_id"]
    try:
        assert web_app._workers[job_id].daemon is False
    finally:
        service.release.set()
    assert _wait(client, job_id)["status"] == "completed"


def test_sqlite_is_enabled_only_for_explicit_web_runtime(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "state" / "jobs.sqlite3"
    monkeypatch.setenv("WEB_JOB_DB", str(database))
    monkeypatch.delenv(web_app.WEB_RUNTIME_LOGGING_ENV, raising=False)
    with TestClient(web_app.app) as client:
        assert client.get("/api/health").status_code == 200
    assert not database.exists()

    store = SQLiteJobStore(database)
    snapshot = {
        "job_id": "f" * 32,
        "kind": "analysis",
        "folder": str(tmp_path),
        "status": "running",
        "active": True,
        "terminal": False,
        "progress": 45,
        "message": "Анализ выполняется.",
        "logs": ["Анализ выполняется."],
        "result": None,
        "error": None,
        "created_at": 1.0,
        "updated_at": 2.0,
        "completed_at": None,
        "latest_event_id": 1,
    }
    store.save(snapshot, [(1, {"type": "job", "status": "running"})])
    store.close()

    monkeypatch.setenv(web_app.WEB_RUNTIME_LOGGING_ENV, "1")
    monkeypatch.setattr(web_app, "setup_web_logging", lambda: None)
    with TestClient(web_app.app) as client:
        recovered = client.get("/api/active-job").json()
        assert recovered["job_id"] == "f" * 32
        assert recovered["status"] == "interrupted"
        assert recovered["terminal"] is True
        assert web_app._job_store is not None
    assert web_app._job_store is None


@pytest.mark.parametrize("action", ["undo", "rebuild"])
def test_web_rejects_foreign_metadata_in_legacy_undo_history(
    frame_directory: Path, action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frame_sorter.io_utils import atomic_write_json, metadata_path_for
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    renamed = apply_rename(folder, analyze_folder(folder).csv_path)
    restored = apply_rename(folder, renamed.undo_csv_path)
    for journal in (renamed.journal_path, restored.journal_path):
        record = json.loads(journal.read_text(encoding="utf-8"))
        del record["kind"], record["undo_plan_id"]
        atomic_write_json(journal, record)
    renamed.undo_csv_path.unlink()
    copyfile(metadata_path_for(restored.undo_csv_path), metadata_path_for(renamed.undo_csv_path))

    from frame_sorter import service

    monkeypatch.setattr(service, "rebuild_sequence", lambda *_: pytest.fail("Запущена сборка"))
    before = _transaction_files(folder)
    result = _web_action(folder, action)
    assert _transaction_files(folder) == before
    assert result == "rejected"


@pytest.mark.parametrize("late", [False, True])
def test_rebuild_rejects_dangling_output_link(
    tmp_path: Path, monkeypatch, dangling_output, late: bool
) -> None:
    _write_sort_journal(tmp_path, tmp_path / "frame-sort-undo-test.csv", "test")
    service = FakeService()
    monkeypatch.setattr(web_app, "service_api", service)
    output = tmp_path / "requested.mp4"
    start = web_app._start_job
    if late:
        def occupy_then_start(*args):
            dangling_output(output)
            return start(*args)

        monkeypatch.setattr(web_app, "_start_job", occupy_then_start)
    else:
        dangling_output(output)
        monkeypatch.setattr(web_app, "_start_job", lambda *_: pytest.fail("Создана задача"))
    client = TestClient(web_app.app)
    response = client.post(
        "/api/rebuild",
        headers=ORIGIN,
        json={"folder": str(tmp_path), "confirm": True, "output_video": str(output)},
    )

    if late:
        assert response.status_code == 202
        job = _wait(client, response.json()["job_id"])
        assert job["status"] == "failed" and "уже существует" in job["error"]
    else:
        assert response.status_code == 409
    assert output.is_symlink() and not output.readlink().exists()
    assert not service.rebuild_calls


@pytest.mark.parametrize("failure", ["changed", "write", "probe"])
def test_web_rebuild_frees_copies_on_failure(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from frame_sorter import service
    from tests.conftest import content_hashes

    folder = frame_directory
    transaction = service.apply_rename(folder, service.analyze_folder(folder).csv_path)
    before = content_hashes(folder)
    copies = []
    copy = service.shutil.copyfileobj

    def copy_with_failure(source, target) -> None:
        copies.append(Path(target.name))
        if failure == "write" and len(copies) == 2:
            raise OSError("Диск заполнен")
        copy(source, target)
        if failure == "changed":
            target.write(b"changed")

    monkeypatch.setattr(service.shutil, "copyfileobj", copy_with_failure)
    if failure != "probe":
        monkeypatch.setattr(service, "rebuild_sequence", lambda *_: pytest.fail("Запущена сборка"))
    assert _web_action(folder, "rebuild") == "failed"
    assert copies and not copies[0].parent.exists()
    assert content_hashes(folder) == before
    assert not list(folder.parent.glob("*.mp4"))
    service.apply_rename(folder, transaction.undo_csv_path)


def test_web_rebuild_keeps_confirmed_order_after_cli_undo(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil
    import subprocess
    import time

    import numpy as np

    from frame_sorter import service
    from tests.conftest import content_hashes

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("Требуются FFmpeg и ffprobe.")
    folder = frame_directory
    original = folder.with_suffix(".mp4")
    subprocess.run([
        ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "testsrc2=size=96x64:rate=25:duration=0.48", "-an", "-c:v", "libx264", original,
    ], check=True, timeout=15)
    initial = content_hashes(folder)
    transaction = service.apply_rename(folder, service.analyze_folder(folder).csv_path)
    sorted_hashes = content_hashes(folder)
    assert sorted_hashes != initial
    preview = service.preview_rename
    encode = service.rebuild_sequence
    copies = []

    def undo_after_preview(*args, **kwargs):
        checked = preview(*args, **kwargs)
        service.apply_rename(folder, transaction.undo_csv_path)
        return checked

    def inspect_copy(sequence, *args):
        copies.append(sequence.frames[0].path.parent)
        assert copies[0] != folder and content_hashes(copies[0]) == sorted_hashes
        assert content_hashes(folder) == initial
        result = encode(sequence, *args)
        assert result.folder == folder and result.original_video == original
        return result

    monkeypatch.setattr(service, "preview_rename", undo_after_preview)
    monkeypatch.setattr(service, "rebuild_sequence", inspect_copy)
    client = TestClient(web_app.app)
    data = {"folder": str(folder), "confirm": True}
    post = client.post("/api/rebuild", headers=ORIGIN, json=data)
    assert post.status_code == 202
    deadline = time.monotonic() + 30
    while True:
        job = client.get("/api/job/" + post.json()["job_id"]).json()
        if job["terminal"]:
            break
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert job["status"] == "completed", job.get("error")
    assert not copies[0].exists() and job["result"]["folder"] == str(folder)
    assert client.post("/api/rebuild", headers=ORIGIN, json=data).status_code == 409
    decoded = subprocess.run([
        ffmpeg, "-nostdin", "-v", "error", "-i", job["result"]["output_video"],
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ], check=True, capture_output=True, timeout=15).stdout
    images = np.frombuffer(decoded, dtype=np.uint8).reshape((-1, 64, 96, 3))
    # Возвратный кадр с жёлтым прямоугольником должен оказаться третьим, а не девятым.
    centers = [np.nonzero((p[:, :, 0] > 200) & (p[:, :, 2] < 120))[1].mean() for p in images]
    expected = [10.5 + 3 * i for i in (0, 1, 1, 2, 3, 4, 5, 6, 7, 9, 10, 11)]
    np.testing.assert_allclose(centers, expected, atol=0.5)


@pytest.mark.parametrize("entry", ["web", "cli", "script"])
def test_history_changes_during_sort_check(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    import logging

    import rename_frames
    from frame_sorter import cli, io_utils
    from frame_sorter.service import analyze_folder, apply_rename

    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    apply_rename(folder, first.undo_csv_path)
    plan = analyze_folder(folder)
    before = _transaction_files(folder)
    digest = io_utils._jpeg_hash
    checks = 0

    def damage_during_apply(frame):
        nonlocal checks
        if frame.index == 0:
            checks += 1
            if checks == (2 if entry == "web" else 1):
                _damage_journal_path(first.journal_path, "csv_path")
        return digest(frame)

    monkeypatch.setattr(io_utils, "_jpeg_hash", damage_during_apply)
    monkeypatch.setattr(cli, "setup_logging", lambda: logging.getLogger("test_check"))
    args = ["--folder", str(folder), "--csv", str(plan.csv_path)]
    if entry == "web":
        assert _web_action(folder, "rename") == "failed"
    elif entry == "cli":
        assert cli.main(["apply", *args]) == 1
    else:
        assert rename_frames.main([*args, "--apply"]) == 1
    assert checks == (2 if entry == "web" else 1)
    if os.name == "nt":
        assert _transaction_files(folder) == before
        _damage_journal_path(first.journal_path, "csv_path")
    assert cli.main(["preview", *args]) == 1
    assert first.journal_path.read_bytes() != before[first.journal_path]
    first.journal_path.write_bytes(before[first.journal_path])
    assert _transaction_files(folder) == before
    assert web_app.inspect_folder_artifacts(folder)["actions"]["rename"]
