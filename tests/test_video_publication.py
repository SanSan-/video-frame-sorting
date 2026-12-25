from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
from contextlib import ExitStack, contextmanager
from multiprocessing.connection import Connection
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from frame_sorter import video
from tests.test_video import _install_tools, _probe_payload, _stub_media_tools, _write_jpeg

_TIMEOUT = 20


def _receive(channel: Connection) -> Any:
    if not channel.poll(_TIMEOUT):
        raise TimeoutError("Не получено сообщение от участника публикации MP4.")
    return channel.recv()


def _publish(folder: Path, output: Path, content: bytes, channel: Connection) -> None:
    probe = _probe_payload(["0.000", "0.040"], duration="0.080", audio=False)
    occupied = video.output_name_occupied

    def wait_after_check(path: Path) -> bool:
        present = occupied(path)
        if path == output:
            # Вернём уже полученный ответ, даже если другой процесс успел занять путь.
            patches.setattr(video, "output_name_occupied", occupied)
            channel.send(("checked", present))
            command = _receive(channel)
            assert command == "publish"
        return present

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        path = Path(command[-1])
        if Path(command[0]).stem == "ffmpeg":
            path.write_bytes(content)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        assert Path(command[0]).stem == "ffprobe"
        if path.name.endswith(".building.mp4"):
            assert path.read_bytes() == content
            patches.setattr(video, "output_name_occupied", wait_after_check)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(probe), stderr="")

    with channel, pytest.MonkeyPatch.context() as patches:
        _install_tools(patches)
        patches.setattr(video.subprocess, "run", run)
        try:
            result = video.rebuild_video(folder, output_video=output)
        except video.VideoRebuildError as exc:
            channel.send(("rejected", str(exc)))
        else:
            assert result.output_video == output
            channel.send(("published", content))


@contextmanager
def _publisher(folder: Path, output: Path, content: bytes) -> Iterator[Connection]:
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    worker = context.Process(target=_publish, args=(folder, output, content, child))
    with parent, child:
        worker.start()
        child.close()
        try:
            yield parent
            worker.join(_TIMEOUT)
            assert worker.exitcode == 0
        finally:
            if worker.is_alive():
                worker.kill()
                worker.join(_TIMEOUT)
            worker.close()


@pytest.mark.parametrize("external_writer", [None, "file", "link"])
def test_concurrent_publication_never_replaces_existing_mp4(
    tmp_path: Path, external_writer: str | None, dangling_output
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    frames = {"1.jpg": _write_jpeg(folder / "1.jpg"), "2.jpg": _write_jpeg(folder / "2.jpg", "red")}
    original = tmp_path / "frames.mp4"
    original.write_bytes(b"source")
    output = tmp_path / "result.mp4"

    with (
        _publisher(folder, output, b"first") as first,
        _publisher(folder, output, b"second") as second,
    ):
        checks = [_receive(channel) for channel in (first, second)]
        assert checks == [("checked", False), ("checked", False)]
        if external_writer == "link":
            destination = dangling_output(output)
            target = output.readlink()
        elif external_writer == "file":
            with output.open("xb") as stream:
                stream.write(b"external")
        for channel in (first, second):
            channel.send("publish")
        results = [_receive(channel) for channel in (first, second)]

    winners = [value for status, value in results if status == "published"]
    errors = [value for status, value in results if status == "rejected"]
    assert len(winners) == (0 if external_writer else 1), results
    assert len(errors) == 2 - len(winners)
    expected = {folder, original, output}
    if external_writer == "link":
        assert output.is_symlink() and output.readlink() == target
        assert not destination.exists()
        expected.add(destination.parent)
    else:
        assert output.read_bytes() == (b"external" if external_writer else winners[0])
    for message in errors:
        assert str(output) in message
        assert "не будет перезаписан" in message or "уже существует" in message
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == frames
    assert original.read_bytes() == b"source"
    assert set(tmp_path.iterdir()) == expected


def _publish_verified(reserved: video._TemporaryFile, output: Path) -> None:
    with video._publish_video(reserved, output):
        assert reserved.path.read_bytes() == b"verified"


@pytest.mark.parametrize("occupied", [False, True])
def test_publish_by_hard_link_respects_late_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, occupied: bool
) -> None:
    temporary = tmp_path / "result.building.mp4"
    temporary.write_bytes(b"verified")
    reserved = video._TemporaryFile(temporary, temporary.lstat())
    output = tmp_path / "result.mp4"

    def link(source: Path, target: Path) -> None:
        if occupied:
            target.write_bytes(b"external")
        os.link(source, target)
        assert source.samefile(target)

    monkeypatch.setattr(video, "os", SimpleNamespace(name="posix", path=os.path, link=link))
    if occupied:
        with pytest.raises(video.VideoRebuildError, match="не будет перезаписан") as exc:
            _publish_verified(reserved, output)
        assert isinstance(exc.value.__cause__, FileExistsError)
        assert output.read_bytes() == b"external"
    else:
        _publish_verified(reserved, output)
        assert output.read_bytes() == b"verified"
        assert not temporary.exists()


@pytest.mark.parametrize("occupied", [False, True])
def test_unsupported_hard_links_never_trigger_unsafe_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, occupied: bool
) -> None:
    temporary = tmp_path / "result.building.mp4"
    temporary.write_bytes(b"verified")
    reserved = video._TemporaryFile(temporary, temporary.lstat())
    output = tmp_path / "result.mp4"
    failure = OSError("Файловая система не поддерживает жёсткие ссылки.")

    def unsupported_link(_source: Path, target: Path) -> None:
        if occupied:
            target.write_bytes(b"external")
        raise failure

    monkeypatch.setattr(video, "os", SimpleNamespace(name="posix", path=os.path, link=unsupported_link))
    with pytest.raises(video.VideoRebuildError, match="Не удалось опубликовать") as exc:
        _publish_verified(reserved, output)
    assert exc.value.__cause__ is failure
    assert str(output) in str(exc.value)
    if occupied:
        assert output.read_bytes() == b"external"
    else:
        assert not output.exists()


@pytest.fixture
def checked_movie(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, Any]]:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "0.jpg")
    (tmp_path / "frames.mp4").write_bytes(b"source")
    source = _probe_payload(["0"], duration="0.040", audio=False)
    output = _probe_payload(["0"], duration="0.040", audio=False)
    _stub_media_tools(monkeypatch, source, output)
    return folder, output


@pytest.mark.skipif(os.name != "nt", reason="Проверка запрета записи и удаления в Windows.")
@pytest.mark.parametrize("replace", [False, True], ids=["write", "replace"])
@pytest.mark.parametrize("stage", ["before_probe", "probe", "publication"])
def test_video_protected_through_publication(
    tmp_path: Path, checked_movie, monkeypatch: pytest.MonkeyPatch, stage: str, replace: bool,
) -> None:
    folder, _ = checked_movie
    other = tmp_path / "other.mp4"
    other.write_bytes(b"changed")
    attempts = []

    def interfere() -> None:
        temporary, = tmp_path.glob("*.building.mp4")
        attempts.append(temporary)
        if replace:
            with pytest.raises(PermissionError):
                other.replace(temporary)
        else:
            with pytest.raises(PermissionError):
                temporary.write_bytes(b"changed")

    def progress(event: dict[str, Any]) -> None:
        if stage == "before_probe":
            if event["phase"] == "verifying_video" and not event["processed"]:
                interfere()
            return
        if event.get("role") != "output":
            return
        if stage == "probe":
            interfere()
        else:
            def final_check(path: Path) -> bool:
                assert not path.exists()
                interfere()
                return False

            monkeypatch.setattr(video, "output_name_occupied", final_check)

    result = video.rebuild_video(folder, emit_event=progress)

    assert len(attempts) == 1
    assert result.output_video.read_bytes() == b"rebuilt"
    assert other.read_bytes() == b"changed"
    assert not attempts[0].exists()


def test_replaced_temporary_movie_is_neither_published_nor_deleted(tmp_path: Path, checked_movie) -> None:
    folder, _ = checked_movie
    other = tmp_path / "other.mp4"
    other.write_bytes(b"foreign")

    def substitute(event: dict[str, Any]) -> None:
        if event["phase"] == "rebuilding" and not event["processed"]:
            temporary, = tmp_path.glob("*.building.mp4")
            other.replace(temporary)

    with pytest.raises(video.VideoRebuildError):
        video.rebuild_video(folder, emit_event=substitute)

    assert not (tmp_path / "frames_sorted.mp4").exists()
    remaining, = tmp_path.glob("*.building.mp4")
    assert remaining.read_bytes() == b"foreign"


@pytest.mark.skipif(os.name != "nt", reason="Открытый список кадров удерживается от удаления в Windows.")
def test_blocked_manifest_cleanup_reports_path_and_original_error(
    tmp_path: Path, checked_movie, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder, _ = checked_movie
    damaged = folder / "0.jpg"
    damaged.write_bytes(b"not-a-jpeg")
    line = video._concat_file_line
    with ExitStack() as readers:
        def hold_manifest(path: Path) -> str:
            manifest, = tmp_path.glob("*.ffconcat")
            readers.enter_context(manifest.open("rb"))
            return line(path)

        monkeypatch.setattr(video, "_concat_file_line", hold_manifest)
        with pytest.raises(video.VideoRebuildError, match="JPEG") as caught:
            video.rebuild_video(folder)

    remaining, = tmp_path.glob("*.ffconcat")
    assert str(remaining) in str(caught.value)
    assert damaged.read_bytes() == b"not-a-jpeg"
    assert (tmp_path / "frames.mp4").read_bytes() == b"source"
    assert set(tmp_path.iterdir()) == {folder, remaining, tmp_path / "frames.mp4"}


@pytest.mark.skipif(os.name != "nt", reason="Открытый файл удерживается от удаления в Windows.")
def test_blocked_movie_cleanup_reports_path_and_original_error(tmp_path: Path, checked_movie) -> None:
    folder, output = checked_movie
    output["frames"][0]["duration_time"] = "0.02"

    with ExitStack() as readers:
        def hold(event: dict[str, Any]) -> None:
            if event.get("role") == "output":
                temporary, = tmp_path.glob("*.building.mp4")
                readers.enter_context(temporary.open("rb"))

        with pytest.raises(video.VideoRebuildError, match="длительность последнего кадра") as caught:
            video.rebuild_video(folder, emit_event=hold)

    remaining, = tmp_path.glob("*.building.mp4")
    assert str(remaining) in str(caught.value)
    assert not (tmp_path / "frames_sorted.mp4").exists()
    assert not list(tmp_path.glob("*.ffconcat"))
    assert (tmp_path / "frames.mp4").read_bytes() == b"source"


@pytest.mark.skipif(os.name != "nt", reason="Открытый файл удерживается от удаления в Windows.")
def test_blocked_cleanup_after_publication_only_warns(tmp_path: Path, checked_movie, caplog) -> None:
    folder, _ = checked_movie
    with ExitStack() as readers:
        def hold(event: dict[str, Any]) -> None:
            if event.get("role") == "output":
                temporary, = tmp_path.glob("*.building.mp4")
                readers.enter_context(temporary.open("rb"))

        result = video.rebuild_video(folder, emit_event=hold)

    remaining, = tmp_path.glob("*.building.mp4")
    assert str(remaining) in caplog.text
    assert result.output_video.read_bytes() == b"rebuilt"
    assert not list(tmp_path.glob("*.ffconcat"))


@pytest.mark.skipif(os.name != "nt", reason="Удаление по дескриптору Windows.")
def test_cleanup_does_not_delete_replacement_after_owner_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "final.mp4"
    temporary = video._reserve_temporary_output(output)
    temporary.path.write_bytes(b"checked")
    os.link(temporary.path, output)
    other = tmp_path / "other.mp4"
    other.write_bytes(b"foreign")
    check_owner = video._TemporaryFile.check_owner
    attempts = []

    def substitute(current, *args):
        result = check_owner(current, *args)
        attempts.append(current.path)
        with pytest.raises(PermissionError):
            other.replace(current.path)
        return result

    monkeypatch.setattr(video._TemporaryFile, "check_owner", substitute)
    video._remove_temporary_file(temporary)

    assert attempts == [temporary.path]
    assert not temporary.path.exists()
    assert other.read_bytes() == b"foreign"
    assert output.read_bytes() == b"checked"


@pytest.mark.skipif(os.name != "nt", reason="Открытый файл удерживается от удаления в Windows.")
def test_conflict_check_failure_keeps_validation_error_and_cleanup_path(
    tmp_path: Path, checked_movie, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder, _ = checked_movie
    with ExitStack() as readers:
        def deny(path: Path) -> bool:
            raise video.ValidationError(f"Нет доступа к цели {path}")

        def hold(event: dict[str, Any]) -> None:
            if event.get("role") == "output":
                temporary, = tmp_path.glob("*.building.mp4")
                readers.enter_context(temporary.open("rb"))
                monkeypatch.setattr(video, "output_name_occupied", deny)

        with pytest.raises(video.ValidationError, match="Нет доступа к цели") as caught:
            video.rebuild_video(folder, emit_event=hold)

    remaining, = tmp_path.glob("*.building.mp4")
    assert str(remaining) in str(caught.value)
    assert not (tmp_path / "frames_sorted.mp4").exists()
    assert not list(tmp_path.glob("*.ffconcat"))


def test_unreadable_output_entry_is_not_free(tmp_path: Path, monkeypatch) -> None:
    output = tmp_path / "requested.mp4"
    lstat = Path.lstat

    def deny(path):
        if path == output:
            raise PermissionError("Отказано в доступе")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", deny)
    with pytest.raises(video.ValidationError, match="проверить"):
        video._resolve_output_video(tmp_path, tmp_path / "source.mp4", output)


@pytest.mark.skipif(os.name != "nt", reason="Защита входных файлов Windows.")
@pytest.mark.parametrize("target", ["manifest", "first", "last", "encoding"])
def test_video_input_protection_through_encoding(
    tmp_path: Path, checked_movie, monkeypatch: pytest.MonkeyPatch, target: str,
) -> None:
    from PIL import Image
    from PIL.PngImagePlugin import PngInfo

    folder, _ = checked_movie
    _write_jpeg(folder / "1.jpg")
    media = _probe_payload(["0", "0.04"], duration="0.08", audio=False)
    _stub_media_tools(monkeypatch, media, media)
    frames = sorted(folder.glob("*.jpg"))
    before = {p: p.read_bytes() for p in frames}
    attempts = []

    def substitute(event: dict) -> None:
        if event["phase"] != "rebuilding" or target == "encoding":
            return
        attempts.append(target)
        if target == "manifest":
            manifest, = tmp_path.glob("*.ffconcat")
            content = manifest.read_bytes()
            assert b"/0.jpg" in content
            manifest.write_bytes(content.replace(b"/0.jpg", b"/1.jpg"))
        else:
            path = frames[0 if target == "first" else -1]
            chunks = PngInfo()
            chunks.add(b"prIv", before[path])
            Image.new("RGB", (96, 64), "red").save(path, format="PNG", pnginfo=chunks)

    if target == "encoding":
        encode = video._run_ffmpeg

        def try_to_rewrite(*args):
            attempts.append(target)
            for path in [args[1], *frames]:
                with pytest.raises(PermissionError):
                    path.write_bytes(b"changed")
            return encode(*args)

        monkeypatch.setattr(video, "_run_ffmpeg", try_to_rewrite)
        assert video.rebuild_video(folder).output_video.read_bytes() == b"rebuilt"
    else:
        with pytest.raises(video.VideoRebuildError, match="JPEG|Список кадров"):
            video.rebuild_video(folder, emit_event=substitute)
        assert not (tmp_path / "frames_sorted.mp4").exists()
    assert attempts == [target]
    assert {p: p.read_bytes() for p in frames} == before
    assert not list(tmp_path.glob("*.ffconcat"))
    assert not list(tmp_path.glob("*.building.mp4"))
    for path in frames:
        path.write_bytes(before[path])
