from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from frame_sorter.web import app as web_app
from frame_sorter.web.job_store import RECOVERY_ERROR, SQLiteJobStore


def _snapshot(job_id: str, *, active: bool, terminal: bool, updated: float) -> dict:
    return {
        "job_id": job_id,
        "kind": "analysis",
        "folder": "D:/Кадры",
        "status": "running" if active else "completed",
        "active": active,
        "terminal": terminal,
        "progress": 50,
        "message": "Кадры сравниваются.",
        "logs": ["Кадры сравниваются."],
        "result": None,
        "error": None,
        "created_at": 10.0,
        "updated_at": updated,
        "completed_at": updated if terminal else None,
        "latest_event_id": 0,
    }


def test_roundtrip_unicode_and_bounded_history(tmp_path: Path) -> None:
    store = SQLiteJobStore(tmp_path / "jobs.sqlite3", max_jobs=2, max_events_per_job=2)
    try:
        for index in range(3):
            job_id = f"{index:032x}"
            snapshot = _snapshot(job_id, active=False, terminal=True, updated=20.0 + index)
            events = [
                (event_id, {"type": "log", "message": f"Сообщение {event_id}"})
                for event_id in range(1, 4)
            ]
            snapshot["latest_event_id"] = 3
            store.save(snapshot, events)

        jobs = store.list()
        assert [job["job_id"] for job in jobs] == [f"{2:032x}", f"{1:032x}"]
        assert [entry["id"] for entry in jobs[0]["events"]] == [2, 3]
        assert jobs[0]["folder"] == "D:/Кадры"
    finally:
        store.close()


def test_existing_history_keeps_insertion_order_when_recovered(tmp_path: Path) -> None:
    database = tmp_path / "existing.sqlite3"
    oldest = _snapshot("c" * 32, active=True, terminal=False, updated=40.0)
    latest = _snapshot("b" * 32, active=False, terminal=True, updated=20.0)
    with closing(SQLiteJobStore(database, max_jobs=2)) as store:
        store.save(oldest, [(1, {"type": "job", "status": "running"})])
        store.save(latest, [(1, {"type": "done", "status": "completed"})])
        # Повторное сохранение более ранней задачи не означает нового запуска.
        store.save({**oldest, "updated_at": 50.0})
        assert [job["job_id"] for job in store.list()] == [latest["job_id"], oldest["job_id"]]

    with closing(SQLiteJobStore(database, max_jobs=2)) as store:
        assert store.recover_interrupted() == [oldest["job_id"]]
        assert [job["job_id"] for job in store.list(limit=1)] == [latest["job_id"]]
        assert store.load(oldest["job_id"])["status"] == "interrupted"
        newest = _snapshot("a" * 32, active=False, terminal=True, updated=20.0)
        store.save(newest)
        assert store.load(oldest["job_id"]) is None
        assert [job["job_id"] for job in store.list()] == [newest["job_id"], latest["job_id"]]
        assert store.load(latest["job_id"])["events"][0]["event"]["type"] == "done"


def test_recovery_terminalizes_active_job_once(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    store = SQLiteJobStore(database)
    snapshot = _snapshot("a" * 32, active=True, terminal=False, updated=20.0)
    store.save(snapshot, [(1, {"type": "job", "status": "running"})])

    assert store.recover_interrupted() == ["a" * 32]
    recovered = store.load("a" * 32)
    assert recovered is not None
    assert recovered["status"] == "interrupted"
    assert recovered["active"] is False
    assert recovered["terminal"] is True
    assert recovered["error"] == RECOVERY_ERROR
    assert recovered["events"][-1]["event"]["type"] == "done"
    assert recovered["events"][-1]["event"]["status"] == "interrupted"
    assert store.recover_interrupted() == []
    store.close()


def test_recovery_reserves_last_safe_event_id(tmp_path: Path) -> None:
    database = tmp_path / "jobs.sqlite3"
    job_id = "e" * 32
    snapshot = _snapshot(job_id, active=True, terminal=False, updated=20.0)
    events = [(i, {"type": "log", "message": str(i)}) for i in range(1, 9)]
    with closing(SQLiteJobStore(database)) as store:
        store.save(snapshot, events)

    with closing(SQLiteJobStore(database)) as store:
        assert store.recover_interrupted() == [job_id]
        recovered = store.load(job_id)
        assert recovered is not None
        assert recovered["latest_event_id"] == 2**53 - 1
        assert [entry["id"] for entry in recovered["events"]] == [*range(1, 9), 2**53 - 1]
        assert recovered["events"][-1]["event"] == recovered["terminal_event"]
        assert recovered["terminal_event"]["status"] == "interrupted"

    with closing(SQLiteJobStore(database)) as store:
        assert store.recover_interrupted() == []
        assert store.load(job_id) == recovered


def test_live_events_cannot_take_recovery_id(log_store: SQLiteJobStore, tmp_path: Path) -> None:
    job_id = _start_with_logs(tmp_path, [])
    task = web_app._jobs[job_id]
    task["latest_event_id"] = 2**53 - 3
    web_app._append_log(job_id, "Последнее доступное событие")
    assert task["latest_event_id"] == 2**53 - 2
    before = log_store.load(job_id)
    with pytest.raises(OverflowError):
        web_app._append_log(job_id, "Недоступное событие")
    assert task["latest_event_id"] == 2**53 - 2
    assert log_store.load(job_id) == before
    snapshot = web_app.job(job_id)
    with pytest.raises(ValueError, match="event_id"):
        log_store.save(snapshot, [(2**53 - 1, {"type": "log"})])
    assert log_store.load(job_id) == before


def test_close_is_idempotent(tmp_path: Path) -> None:
    store = SQLiteJobStore(tmp_path / "jobs.sqlite3")
    store.close()
    store.close()


@pytest.fixture
def log_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SQLiteJobStore]:
    with closing(SQLiteJobStore(tmp_path / "history.sqlite3")) as store:
        monkeypatch.setattr(web_app, "_job_store", store)
        monkeypatch.setattr(web_app, "_jobs", {})
        monkeypatch.setattr(web_app, "_job_conditions", {})
        monkeypatch.setattr(web_app, "_workers", {})
        monkeypatch.setattr(web_app, "_active_job_id", None)
        yield store


def _start_with_logs(folder: Path, logs: list[str]) -> str:
    snapshot = _snapshot("b" * 32, active=True, terminal=False, updated=20.0)
    snapshot.update(folder=str(folder), logs=logs)
    with web_app._state_lock:
        web_app._hydrate_job_locked(snapshot)
    return snapshot["job_id"]


def _stored_logs(store: SQLiteJobStore, job_id: str) -> list[str]:
    with closing(sqlite3.connect(store.path)) as connection:
        row = connection.execute("SELECT snapshot_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    return json.loads(row[0])["logs"]


@pytest.mark.parametrize("separator", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("direct", [False, True], ids=["progress", "log"])
def test_multiline_message_displaces_one_old_line(
    log_store: SQLiteJobStore, tmp_path: Path, separator: str, direct: bool,
) -> None:
    existing = [f"Строка {i}" for i in range(1, 250)]
    job_id = _start_with_logs(tmp_path, existing)
    message = f"Первая{separator}Вторая"
    if direct:
        web_app._append_log(job_id, message)
    else:
        web_app._apply_event(job_id, {"message": message})

    expected = [*existing[1:], "Первая", "Вторая"]
    assert web_app.job(job_id)["logs"] == expected
    assert _stored_logs(log_store, job_id) == expected
    saved = log_store.load(job_id)
    assert saved is not None and saved["logs"] == expected
    logs = [entry["event"]["message"] for entry in saved["events"] if entry["event"]["type"] == "log"]
    assert logs == [message]


def test_log_compares_the_entire_previous_message(log_store: SQLiteJobStore, tmp_path: Path) -> None:
    job_id = _start_with_logs(tmp_path, [])
    for message in ("Первая\nВторая", "Первая\nВторая", "Вторая"):
        web_app._apply_event(job_id, {"message": message})

    # Повтор сообщения пропускается, но строка нового сообщения может совпадать с предыдущей.
    assert web_app.job(job_id)["logs"] == ["Первая", "Вторая", "Вторая"]
    assert _stored_logs(log_store, job_id) == ["Первая", "Вторая", "Вторая"]


def test_failed_job_keeps_last_250_error_lines(log_store: SQLiteJobStore, tmp_path: Path) -> None:
    job_id = _start_with_logs(tmp_path, ["Начало"])
    lines = [f"Ошибка {i}" for i in range(1, 252)]
    message = "\r\n".join(lines)
    web_app._fail_job(job_id, RuntimeError(message))

    snapshot = web_app.persisted_job(job_id)
    assert snapshot["status"] == "failed"
    assert snapshot["logs"] == lines[1:] == _stored_logs(log_store, job_id)
    saved = log_store.load(job_id)
    assert saved is not None and saved["logs"] == lines[1:]
    assert [event["event"]["type"] for event in saved["events"]] == ["log", "done"]
    assert saved["terminal_event"]["error"] == message


def test_store_normalizes_legacy_multiline_logs_and_recovery(log_store: SQLiteJobStore) -> None:
    job_id = "c" * 32
    snapshot = _snapshot(job_id, active=True, terminal=False, updated=20.0)
    lines = [f"Запись {i}" for i in range(251)]
    lines[-2] = ""
    snapshot["logs"] = ["\n".join(lines)]
    log_store.save(snapshot)
    assert _stored_logs(log_store, job_id) == lines[1:]

    # В старой базе одна запись могла занимать сразу несколько строк.
    with closing(sqlite3.connect(log_store.path)) as connection, connection:
        connection.execute(
            "UPDATE jobs SET snapshot_json=? WHERE job_id=?",
            (json.dumps(snapshot, ensure_ascii=False), job_id),
        )
    assert log_store.list()[0]["logs"] == lines[1:]
    assert log_store.recover_interrupted("Перезапуск\r\nРабота прервана") == [job_id]
    expected = [*lines[3:], "Ошибка: Перезапуск", "Работа прервана"]
    assert _stored_logs(log_store, job_id) == expected
    recovered = log_store.load(job_id)
    assert recovered is not None and recovered["logs"] == expected
    assert recovered["status"] == "interrupted"
    assert [event["event"]["type"] for event in recovered["events"]] == ["done"]
    assert log_store.recover_interrupted() == []
