from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
from contextlib import contextmanager
from multiprocessing.connection import Connection
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from frame_sorter import video
from tests.test_video import _install_tools, _probe_payload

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
    frames = {"1.jpg": b"jpeg-1", "2.jpg": b"jpeg-2"}
    for name, data in frames.items():
        (folder / name).write_bytes(data)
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


@pytest.mark.parametrize("occupied", [False, True])
def test_publish_by_hard_link_respects_late_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, occupied: bool
) -> None:
    temporary = tmp_path / "result.building.mp4"
    temporary.write_bytes(b"verified")
    output = tmp_path / "result.mp4"

    def link(source: Path, target: Path) -> None:
        if occupied:
            target.write_bytes(b"external")
        os.link(source, target)
        assert source.samefile(target)

    monkeypatch.setattr(video, "os", SimpleNamespace(name="posix", link=link))
    if occupied:
        with pytest.raises(video.VideoRebuildError, match="не будет перезаписан") as exc:
            video._publish_video(temporary, output)
        assert isinstance(exc.value.__cause__, FileExistsError)
        assert output.read_bytes() == b"external"
    else:
        video._publish_video(temporary, output)
        assert output.read_bytes() == b"verified"
        assert not temporary.exists()


@pytest.mark.parametrize("occupied", [False, True])
def test_unsupported_hard_links_never_trigger_unsafe_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, occupied: bool
) -> None:
    temporary = tmp_path / "result.building.mp4"
    temporary.write_bytes(b"verified")
    output = tmp_path / "result.mp4"
    failure = OSError("Файловая система не поддерживает жёсткие ссылки.")

    def unsupported_link(_source: Path, target: Path) -> None:
        if occupied:
            target.write_bytes(b"external")
        raise failure

    monkeypatch.setattr(video, "os", SimpleNamespace(name="posix", link=unsupported_link))
    with pytest.raises(video.VideoRebuildError, match="Не удалось опубликовать") as exc:
        video._publish_video(temporary, output)
    assert exc.value.__cause__ is failure
    assert str(output) in str(exc.value)
    if occupied:
        assert output.read_bytes() == b"external"
    else:
        assert not output.exists()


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
