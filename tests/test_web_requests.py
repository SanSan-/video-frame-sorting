"""Проверки входных данных до запуска изменяющих операций."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frame_sorter.service import analyze_folder, apply_rename
from frame_sorter.web import app as web_app
from tests.conftest import content_hashes


@pytest.fixture
def guarded_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    def reject_start(*_args):
        pytest.fail("Некорректный запрос дошёл до запуска фоновой задачи")

    monkeypatch.setattr(web_app, "_start_job", reject_start)
    return TestClient(web_app.app, headers={"Origin": "http://testserver"})


@pytest.mark.parametrize("action", ["rename", "undo", "rebuild"])
def test_only_json_true_confirms_file_operation(
    guarded_client: TestClient, frame_directory: Path, action: str
) -> None:
    plan = analyze_folder(frame_directory)
    if action != "rename":
        apply_rename(frame_directory, plan.csv_path)
    before = content_hashes(frame_directory)

    payload = {"folder": str(frame_directory)}
    url = f"/api/{action}"
    assert guarded_client.post(url, json=payload).status_code == 400
    for value in (False, None, "true", "yes", "on", 1, 1.0, [], {}):
        response = guarded_client.post(url, json={**payload, "confirm": value})
        assert response.status_code == 400, (value, response.text)
        assert "подтверждение" in response.json()["detail"]
    assert content_hashes(frame_directory) == before


@pytest.mark.parametrize("output", ["bad\x00name.mp4", "bad\x00dir/result.mp4"])
def test_rebuild_rejects_null_byte_before_job(
    guarded_client: TestClient, frame_directory: Path, output: str
) -> None:
    apply_rename(frame_directory, analyze_folder(frame_directory).csv_path)
    before = content_hashes(frame_directory)
    response = guarded_client.post(
        "/api/rebuild",
        json={"folder": str(frame_directory), "confirm": True, "output_video": output},
    )

    assert response.status_code == 400
    assert "нулевой символ" in response.json()["detail"]
    assert content_hashes(frame_directory) == before
