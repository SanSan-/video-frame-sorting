from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from frame_sorter import logging_utils
from frame_sorter.cli import build_parser, main
from frame_sorter.service import apply_rename
from rename_frames import main as rename_main
from tests.conftest import content_hashes


def _close_cli_handlers(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


@pytest.fixture
def cli_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Настраивает штатные обработчики CLI только на время одной проверки."""
    logger = logging.getLogger("frame_sorter")
    previous = logger.handlers, logger.level, logger.propagate
    monkeypatch.setattr(logging_utils, "LOGS_DIR", tmp_path / "logs")
    logger.handlers = []
    try:
        yield logging_utils.LOGS_DIR / "video-frame-sorting.log"
    finally:
        _close_cli_handlers(logger)
        logger.handlers, level, logger.propagate = previous
        logger.setLevel(level)


def test_analyze_pixel_limit_is_input_error(
    frame_directory: Path, cli_log: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from PIL import Image

    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 3000)
    original = content_hashes(frame_directory)

    assert main(["analyze", "--folder", str(frame_directory)]) == 1

    log = cli_log.read_text(encoding="utf-8")
    captured = capsys.readouterr()
    assert "пиксел" in log and min(original) in log
    assert "Traceback" not in log + captured.out + captured.err
    assert content_hashes(frame_directory) == original
    assert not list(frame_directory.glob("frame-sort-plan.*"))


@pytest.fixture
def cli_plan(
    frame_directory: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    cli_log: Path,
) -> Path:
    plan = tmp_path / "план.csv"

    assert main(["analyze", "--folder", str(frame_directory), "--output", str(plan)]) == 0
    assert plan.is_file()
    assert json.loads(capsys.readouterr().out)["moved_count"] > 0
    assert cli_log.is_file()
    # Следующая команда получает собственную консоль после завершения подготовки фикстуры.
    _close_cli_handlers(logging.getLogger("frame_sorter"))
    return plan


def test_cli_logs_successful_preview(
    frame_directory: Path,
    cli_plan: Path,
    cli_log: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = content_hashes(frame_directory)
    assert main(["preview", "--folder", str(frame_directory), "--csv", str(cli_plan)]) == 0

    preview = json.loads(capsys.readouterr().out)
    assert preview["csv_path"] == str(cli_plan)
    assert preview["frame_count"] == len(before)
    assert preview["rename_count"] > 0
    assert content_hashes(frame_directory) == before
    assert not (frame_directory / ".frame-sort-state").exists()
    log = cli_log.read_text(encoding="utf-8")
    assert not log.startswith("\ufeff")
    assert log.count(f"Предварительный просмотр завершён: {cli_plan}") == 1


@pytest.mark.parametrize("fail_on_target", [False, True])
def test_apply_logs_both_phases_before_moving_files(
    frame_directory: Path,
    cli_plan: Path,
    cli_log: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_on_target: bool,
) -> None:
    from frame_sorter import renamer

    before = content_hashes(frame_directory)
    move = renamer._replace

    def stop_at_first_target(source: Path, target: Path) -> None:
        if source.suffix == ".tmp":
            monkeypatch.setattr(renamer, "_replace", move)
            raise OSError("Сбой при назначении имени")
        move(source, target)

    if fail_on_target:
        monkeypatch.setattr(renamer, "_replace", stop_at_first_target)
    result = main(["apply", "--folder", str(frame_directory), "--csv", str(cli_plan)])

    assert result == (1 if fail_on_target else 0)
    log = cli_log.read_text(encoding="utf-8")
    first = "Перенос во временные имена"
    second = "Перенос в итоговые имена"
    final = "Операция не выполнена" if fail_on_target else "Переименование завершено"
    assert log.count(first) == log.count(second) == 1
    assert log.index(first) < log.index(second) < log.index(final)
    if fail_on_target:
        assert content_hashes(frame_directory) == before


def test_cli_analysis_and_separate_preview(
    frame_directory: Path, cli_plan: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = content_hashes(frame_directory)
    assert rename_main(["--folder", str(frame_directory), "--csv", str(cli_plan)]) == 0

    preview, _ = json.JSONDecoder().raw_decode(capsys.readouterr().out)
    assert preview["rename_count"] > 0
    assert content_hashes(frame_directory) == before
    assert not (frame_directory / ".frame-sort-state").exists()


@pytest.mark.parametrize("flag", ["--a", "--appl"])
def test_separate_script_rejects_abbreviated_apply(
    frame_directory: Path, cli_plan: Path, flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    before = content_hashes(frame_directory)
    args = ["--folder", str(frame_directory), "--csv", str(cli_plan), flag]
    with pytest.raises(SystemExit) as caught:
        rename_main(args)

    assert caught.value.code == 2
    assert flag in capsys.readouterr().err
    assert content_hashes(frame_directory) == before
    assert not (frame_directory / ".frame-sort-state").exists()


def test_separate_script_applies_with_full_flag(
    frame_directory: Path, cli_plan: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = content_hashes(frame_directory)
    args = ["--folder", str(frame_directory), "--csv", str(cli_plan), "--apply"]
    assert rename_main(args) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["renamed_count"] > 0
    journal = Path(result["journal_path"])
    assert json.loads(journal.read_text(encoding="utf-8"))["status"] == "completed"
    after = content_hashes(frame_directory)
    assert after != before
    assert sorted(after.values()) == sorted(before.values())


@pytest.fixture
def interrupted_journal(frame_directory: Path, cli_plan: Path) -> Path:
    def stop_after_phase_one(event: dict[str, object]) -> None:
        if event["phase"] == "phase1" and event["processed"] == event["total"]:
            raise SystemExit

    with pytest.raises(SystemExit):
        apply_rename(frame_directory, cli_plan, emit_event=stop_after_phase_one)
    (journal,) = (frame_directory / ".frame-sort-state").glob("transaction-*.json")
    assert json.loads(journal.read_text(encoding="utf-8"))["status"] == "phase1"
    return journal


def _temporary_files(folder: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in folder.glob(".frame-sort-*.tmp")}


def test_cli_logs_successful_recovery(
    frame_directory: Path,
    cli_plan: Path,
    cli_log: Path,
    interrupted_journal: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    metadata = json.loads(cli_plan.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert _temporary_files(frame_directory)
    assert main(["recover", "--folder", str(frame_directory)]) == 0

    message = f"Восстановление завершено: {interrupted_journal}"
    assert capsys.readouterr().out == message + "\n"
    assert not _temporary_files(frame_directory)
    assert content_hashes(frame_directory) == {
        item["name"]: item["sha256"] for item in metadata["snapshot"]
    }
    assert json.loads(interrupted_journal.read_text(encoding="utf-8"))["status"] == "rolled_back"
    log = cli_log.read_text(encoding="utf-8")
    assert not log.startswith("\ufeff")
    assert log.count(message) == 1


@pytest.mark.parametrize(
    "defect, diagnostic", [("status", "статус"), ("sha256", "SHA-256")], ids=["status", "sha256"]
)
def test_cli_recover_rejects_damaged_journal(
    frame_directory: Path,
    cli_log: Path,
    interrupted_journal: Path,
    defect: str,
    diagnostic: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = ["recover", "--folder", str(frame_directory)]
    data = json.loads(interrupted_journal.read_text(encoding="utf-8"))
    if defect == "status":
        data["status"] = []
    else:
        del data["entries"][0]["sha256"]
        args.extend(["--journal", str(interrupted_journal)])
    interrupted_journal.write_text(json.dumps(data), encoding="utf-8")
    journal_before = interrupted_journal.read_bytes()
    frames = content_hashes(frame_directory)
    temporary = _temporary_files(frame_directory)
    assert temporary

    assert main(args) == 1

    captured = capsys.readouterr()
    log = cli_log.read_text(encoding="utf-8")
    assert captured.out == ""
    assert diagnostic.casefold() in captured.err.casefold()
    assert diagnostic.casefold() in log.casefold()
    assert "Traceback" not in captured.err + log
    assert "Восстановление завершено" not in log
    assert interrupted_journal.read_bytes() == journal_before
    assert content_hashes(frame_directory) == frames
    assert _temporary_files(frame_directory) == temporary


def test_cli_parses_custom_video_paths(tmp_path: Path) -> None:
    arguments = build_parser().parse_args(
        [
            "rebuild",
            "--folder",
            str(tmp_path),
            "--original-video",
            str(tmp_path / "source.mp4"),
            "--output-video",
            str(tmp_path / "result.mp4"),
        ]
    )

    assert arguments.command == "rebuild"
    assert arguments.original_video == tmp_path / "source.mp4"
    assert arguments.output_video == tmp_path / "result.mp4"


@pytest.mark.parametrize("explicit", [False, True])
def test_rebuild_rejects_dangling_output(
    frame_directory: Path, cli_log: Path, dangling_output, explicit: bool, monkeypatch
) -> None:
    from frame_sorter import video

    parent = frame_directory.parent
    original = parent / f"{frame_directory.name}.mp4"
    original.write_bytes(b"source")
    name = "requested.mp4" if explicit else f"{frame_directory.name}_sorted.mp4"
    output = parent / name
    destination = dangling_output(output)
    monkeypatch.setattr(video, "_resolve_tool", lambda tool: pytest.fail(f"Запрошен {tool}"))
    args = ["rebuild", "--folder", str(frame_directory)]
    if explicit:
        args.extend(["--output-video", str(output)])

    assert main(args) == 1

    assert "уже существует" in cli_log.read_text(encoding="utf-8")
    assert output.is_symlink() and not destination.exists()
    assert original.read_bytes() == b"source"
