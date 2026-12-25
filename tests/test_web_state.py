"""Проверки адреса запроса, состояния каталога и сохранения результатов задач."""

import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frame_sorter.service import analyze_folder, apply_rename
from frame_sorter.web import app as web_app
from tests.conftest import content_hashes


@pytest.mark.parametrize("scheme, default_port", [("http", ":80"), ("https", ":443")])
def test_origin_zero_port(tmp_path: Path, scheme: str, default_port: str) -> None:
    base = f"{scheme}://testserver"
    client = TestClient(web_app.app, base_url=base)

    def refresh(host_port: str, origin_port: str) -> int:
        return client.post(
            "/api/refresh", json={"folder": str(tmp_path)},
            headers={"Host": "testserver" + host_port, "Origin": base + origin_port},
        ).status_code

    assert refresh("", default_port) == 200
    assert refresh(default_port, "") == 200
    for port in ("", default_port):
        assert refresh(port, ":0") == 403
        assert refresh(":0", port) == 403


@pytest.fixture(params=["integer", "depth"])
def unreadable_json(request: pytest.FixtureRequest) -> Iterator[str]:
    """Синтаксически верный JSON, превышающий одно из ограничений декодера."""
    if request.param == "depth":
        # Декодер CPython 3.14 ограничен стеком потока, независимо от sys.getrecursionlimit().
        depth = 100_000
        yield "[" * depth + "]" * depth
        return
    previous = sys.get_int_max_str_digits()
    limit = sys.int_info.str_digits_check_threshold
    try:
        sys.set_int_max_str_digits(limit)
        yield '{"value":' + "9" * (limit + 1) + "}"
    finally:
        sys.set_int_max_str_digits(previous)


@pytest.mark.parametrize("artifact", ["plan", "journal"])
def test_refresh_warns_about_unreadable_json(
    frame_directory: Path, artifact: str, unreadable_json: str,
) -> None:
    path = analyze_folder(frame_directory).metadata_path
    if artifact == "journal":
        path = frame_directory / ".frame-sort-state" / "transaction-test.json"
        path.parent.mkdir(exist_ok=True)
    path.write_text(unreadable_json, encoding="utf-8")
    before = content_hashes(frame_directory)
    client = TestClient(web_app.app, raise_server_exceptions=False)
    response = client.post(
        "/api/refresh", json={"folder": str(frame_directory)}, headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 200
    workflow = response.json()["workflow"]
    assert any(path.name in item for item in workflow["warnings"])
    if artifact == "journal":
        assert not any(workflow["actions"].values())
    else:
        assert workflow["actions"]["rename"]
    assert content_hashes(frame_directory) == before
    assert path.read_text(encoding="utf-8") == unreadable_json


@pytest.fixture
def persistent_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(web_app.WEB_RUNTIME_LOGGING_ENV, "1")
    monkeypatch.setenv("WEB_JOB_DB", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setattr(web_app, "setup_web_logging", lambda: None)


@pytest.mark.usefixtures("persistent_app")
def test_failed_rename_survives_restart(frame_directory: Path, unreadable_json: str) -> None:
    path = analyze_folder(frame_directory).metadata_path
    path.write_text(unreadable_json, encoding="utf-8")
    before = content_hashes(frame_directory)

    with TestClient(web_app.app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/rename", headers={"Origin": "http://testserver"},
            json={"folder": str(frame_directory), "confirm": True},
        )
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        web_app._wait_for_workers()
        history = client.get(f"/api/jobs/{job_id}")

    with TestClient(web_app.app, raise_server_exceptions=False) as client:
        restored = client.get(f"/api/jobs/{job_id}")
        assert history.status_code == restored.status_code == 200
        job = restored.json()
        assert job == history.json()
        assert job["terminal"] and not job["active"] and not job["rebuild_ready"]
        assert job["status"] == "failed" and not job["persistence_error"]
        assert path.name in job["message"]
        events = [row["event"] for row in job["events"] if row["event"]["type"] == "done"]
        assert len(events) == 1 and events[0]["status"] == "failed"
        for route in ("/api/active-job", f"/api/job/{job_id}"):
            assert client.get(route).json()["status"] == "failed"
        assert client.get("/api/jobs").json()["jobs"][0]["status"] == "failed"
    assert content_hashes(frame_directory) == before
    assert not list((frame_directory / ".frame-sort-state").glob("transaction-*.json"))


@pytest.mark.usefixtures("persistent_app")
def test_saving_and_listing_jobs_do_not_inspect_files(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    inspected = []
    monkeypatch.setattr(web_app, "_rebuild_ready_for", inspected.append)
    with TestClient(web_app.app) as client:
        response = client.post(
            "/api/analyze", headers={"Origin": "http://testserver"},
            json={"folder": str(frame_directory)},
        )
        assert response.status_code == 202
        web_app._wait_for_workers()
        assert client.get("/api/jobs").json()["jobs"][0]["status"] == "completed"
        assert not inspected
        assert client.get("/api/active-job").status_code == 200
        assert inspected == [frame_directory]


@pytest.mark.parametrize("route", ["file", "directory"])
def test_analysis_rejects_reserved_csv_link(frame_directory: Path, route: str) -> None:
    result = frame_directory / "ordinary.csv"
    result.write_bytes(b"existing")
    if route == "file":
        link = target = frame_directory / ("frame-sort-undo-" + "a" * 32 + ".csv")
        destination = result
    else:
        link = frame_directory / ".frame-sort-state" / "linked"
        link.parent.mkdir()
        target = link / result.name
        destination = result.parent
    try:
        link.symlink_to(destination, target_is_directory=destination.is_dir())
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows не разрешила создание ссылки.")
        raise

    with TestClient(web_app.app) as client:
        response = client.post(
            "/api/analyze", headers={"Origin": "http://testserver"},
            json={"folder": str(frame_directory), "output_csv": str(target)},
        )
        assert response.status_code == 202
        web_app._wait_for_workers()
        job_id = response.json()["job_id"]
        assert client.get(f"/api/job/{job_id}").json()["status"] == "failed"
    assert link.is_symlink() and result.read_bytes() == b"existing"
    assert not result.with_suffix(".meta.json").exists()


def test_refresh_without_home_returns_input_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing_home(path: Path) -> Path:
        assert str(path) == "~"
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "expanduser", missing_home)
    client = TestClient(web_app.app, raise_server_exceptions=False)
    response = client.post(
        "/api/refresh", headers={"Origin": "http://testserver"}, json={"folder": "~"},
    )
    assert response.status_code == 400
    assert "домашн" in response.json()["detail"]


def test_refresh_blocks_if_history_becomes_unreadable(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = frame_directory
    first = apply_rename(folder, analyze_folder(folder).csv_path)
    apply_rename(folder, analyze_folder(folder).csv_path)
    analyze_folder(folder)
    assert web_app.inspect_folder_artifacts(folder)["actions"]["rename"]
    read_text = Path.read_text
    reads = 0

    def fail_after_first_read(path, *args, **kwargs):
        nonlocal reads
        if path == first.journal_path:
            reads += 1
            if reads > 1:
                raise PermissionError("Ошибка повторного чтения")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_after_first_read)
    workflow = web_app.inspect_folder_artifacts(folder)
    assert reads == 2
    assert not any(workflow["actions"].values())
    assert any(first.journal_path.name in warning for warning in workflow["warnings"])


@pytest.mark.parametrize(
    "value",
    [
        None, [], "relative.csv", "C:/invalid.txt", "C:/broken?.csv", "C:/NUL.csv",
        "C:/bad:stream.csv", "C:/" + "a" * 250 + "\U0001f4c4.csv", "C:/file.csv/",
        "?:/bad.csv", "//server/sh\x00are/plan.csv", "//server//plan.csv",
    ],
)
def test_invalid_source_path_blocks_history(frame_directory: Path, value: object) -> None:
    from frame_sorter.exceptions import TransactionError
    from frame_sorter.io_utils import atomic_write_json

    folder = frame_directory
    sorted_frames = apply_rename(folder, analyze_folder(folder).csv_path)
    journal = sorted_frames.journal_path
    data = json.loads(journal.read_text(encoding="utf-8"))
    data["csv_path"] = value
    atomic_write_json(journal, data)
    with pytest.raises(TransactionError, match="csv_path"):
        analyze_folder(folder)
    assert not any(web_app.inspect_folder_artifacts(folder)["actions"].values())


@pytest.mark.parametrize(
    "source", [
        "//server/share/plan.CSV", r"\\?\UNC\server\share\plan.csv",
        r"\\?\Volume{12345678-1234-1234-1234-123456789abc}\plan.csv",
        "C:/" + "a" * 249 + "\U0001f4c4.csv", r"\\?\C:\архив\план.csv",
    ],
)
def test_valid_external_path_does_not_require_access(
    frame_directory: Path, source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frame_sorter.io_utils import atomic_write_json

    folder = frame_directory
    earlier = apply_rename(folder, analyze_folder(folder).csv_path)
    latest = apply_rename(folder, analyze_folder(folder).csv_path)
    for journal in (earlier.journal_path, latest.journal_path):
        data = json.loads(journal.read_text(encoding="utf-8"))
        data["csv_path"] = source
        atomic_write_json(journal, data)

    def guard(method):
        def local_only(path, *args, **kwargs):
            assert path != Path(source)
            return method(path, *args, **kwargs)

        return local_only

    for name in ("resolve", "open", "stat"):
        monkeypatch.setattr(Path, name, guard(getattr(Path, name)))
    actions = web_app.inspect_folder_artifacts(folder)["actions"]
    assert actions["undo"] and actions["rebuild"]
    apply_rename(folder, latest.undo_csv_path)
    assert web_app.inspect_folder_artifacts(folder)["actions"]["analyze"]


@pytest.mark.parametrize("field", ["snapshot_sha256", "folder", "undo_csv_path", "csv_path"])
def test_refresh_handles_invalid_artifact_text(frame_directory: Path, field: str) -> None:
    result = apply_rename(frame_directory, analyze_folder(frame_directory).csv_path)
    journal = field != "snapshot_sha256"
    path = result.journal_path if journal else result.undo_csv_path.with_suffix(".meta.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    data[field] = data[field] + "\x00x.csv" if journal else "\ud800"
    path.write_text(json.dumps(data), encoding="utf-8")
    before = content_hashes(frame_directory)
    client = TestClient(web_app.app, raise_server_exceptions=False)
    response = client.post(
        "/api/refresh", json={"folder": str(frame_directory)}, headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 200
    state = response.json()["workflow"]
    assert state["warnings"] and not state["actions"]["undo"] and not state["actions"]["rebuild"]
    if journal:
        assert not any(state["actions"].values())
    assert not web_app._rebuild_ready_for(frame_directory)
    assert content_hashes(frame_directory) == before
