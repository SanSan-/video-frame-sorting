"""Перенос метаданных и глав исходного MP4 до публикации результата."""

from __future__ import annotations

import json
import shutil
import subprocess
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from frame_sorter import video
from tests.test_video import _option, _probe_payload, _run_real, _stub_media_tools, _write_jpeg

_CONTAINER_TAGS = {
    "title": "Проверка глав",
    "camera_id": "camera-491",
    "com.apple.quicktime.make": "Тестовая камера",
}
_VIDEO_TAGS = {"language": "fra", "handler_name": "Camera01"}
_AUDIO_TAGS = {"language": "rus", "handler_name": "Microphone02"}
_CHAPTERS = [(0, 400, "Первая"), (400, 1000, "Вторая")]


def _read_metadata(path: Path) -> tuple[dict, dict, list]:
    data = subprocess.run(
        [
            video._resolve_tool("ffprobe"), "-v", "error", "-of", "json",
            "-show_format", "-show_streams", "-show_chapters", str(path),
        ],
        check=True, capture_output=True, encoding="utf-8", timeout=30,
    )
    result = json.loads(data.stdout)
    assert not any(s["codec_type"] == "audio" for s in result["streams"])
    stream = next(s for s in result["streams"] if s["codec_type"] == "video")
    chapters = []
    for chapter in result["chapters"]:
        scale = Fraction(chapter["time_base"]) * 1000
        chapters.append((chapter["start"] * scale, chapter["end"] * scale, chapter["tags"]["title"]))
    return (
        {key: result["format"]["tags"].get(key) for key in _CONTAINER_TAGS},
        {key: stream["tags"].get(key) for key in _VIDEO_TAGS},
        chapters,
    )


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="FFmpeg или ffprobe не установлен",
)
def test_real_ffmpeg_preserves_silent_mp4_metadata_and_chapters(
    frame_directory: Path, tmp_path: Path
) -> None:
    original = tmp_path / "original.mp4"
    output = tmp_path / "rebuilt.mp4"
    metadata = tmp_path / "chapters.ffmeta"
    metadata.write_text(
        ";FFMETADATA1\n"
        + "".join(f"{key}={value}\n" for key, value in _CONTAINER_TAGS.items())
        + "".join(
            f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={start}\nEND={end}\ntitle={name}\n"
            for start, end, name in _CHAPTERS
        ),
        encoding="utf-8", newline="\n",
    )
    _run_real([
        video._resolve_tool("ffmpeg"), "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=12:duration=1",
        "-f", "ffmetadata", "-i", str(metadata), "-map", "0:v:0",
        "-map_metadata", "1", "-map_chapters", "1", "-c:v", "libx264", "-bf", "0",
        "-metadata:s:v:0", "language=fra", "-metadata:s:v:0", "handler_name=Camera01",
        "-movflags", "+use_metadata_tags", str(original),
    ])
    expected = (_CONTAINER_TAGS, _VIDEO_TAGS, _CHAPTERS)
    assert _read_metadata(original) == expected
    before = original.read_bytes()

    result = video.rebuild_video(frame_directory, original, output)

    assert not result.audio_copied
    assert _read_metadata(output) == expected
    assert original.read_bytes() == before


def _metadata_payload(audio_index: int) -> dict[str, Any]:
    payload = _probe_payload(["0"], duration="1", last_duration="1", audio=True)
    payload["format"]["tags"] = {**_CONTAINER_TAGS, "encoder": "source"}
    payload["streams"][0]["tags"] = _VIDEO_TAGS.copy()
    payload["streams"][1].update(index=audio_index, tags=_AUDIO_TAGS.copy())
    payload["frames"].append({
        "media_type": "audio", "stream_index": audio_index, "pts_time": "0", "nb_samples": 1024,
    })
    payload["chapters"] = [
        {"time_base": "1/1000", "start": start, "end": end, "tags": {"title": name}}
        for start, end, name in _CHAPTERS
    ]
    return payload


@pytest.fixture
def metadata_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "frame.jpg")
    (tmp_path / "frames.mp4").write_bytes(b"original")
    return folder


@pytest.mark.parametrize(
    "damage, diagnostic",
    [
        ("field", "camera_id"), ("language", "language"), ("handler", "handler_name"),
        ("count", "глав"), ("order", "глав"), ("title", "глав"), ("end", "глав"),
        ("start", "глав"), ("time_base", "глав"), ("bad_chapter", "глав"),
        ("bad_tags", "метаданные"),
    ],
)
def test_metadata_loss_blocks_publication(
    metadata_folder: Path, monkeypatch: pytest.MonkeyPatch, damage: str, diagnostic: str
) -> None:
    payload = _metadata_payload(1)
    output = deepcopy(payload)
    chapters = output["chapters"]
    if damage == "field":
        del output["format"]["tags"]["camera_id"]
    elif damage == "language":
        output["streams"][0]["tags"]["language"] = "eng"
    elif damage == "handler":
        del output["streams"][1]["tags"]["handler_name"]
    elif damage == "count":
        chapters.pop()
    elif damage == "order":
        chapters.reverse()
    elif damage == "title":
        chapters[1]["tags"]["title"] = "Другая"
    elif damage in {"start", "end"}:
        chapters[1][damage] += 1
    elif damage == "bad_chapter":
        chapters[0] = None
    elif damage == "bad_tags":
        output["format"]["tags"] = ["title"]
    else:
        chapters[0]["time_base"] = "1/0"
    _stub_media_tools(monkeypatch, payload, output)
    root = metadata_folder.parent
    originals = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    with pytest.raises(video.VideoRebuildError, match=diagnostic) as caught:
        video.rebuild_video(metadata_folder)

    assert "camera-491" not in str(caught.value)
    assert "Microphone02" not in str(caught.value)
    assert "Вторая" not in str(caught.value)
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == originals


def test_metadata_maps_selected_audio_and_accepts_equivalent_chapter_scale(
    metadata_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _metadata_payload(3)
    output = _metadata_payload(1)
    system_tags = ("major_brand", "minor_version", "compatible_brands", "encoder")
    source["format"]["tags"].update(dict.fromkeys(system_tags, "source"))
    output["format"]["tags"].update(dict.fromkeys(system_tags, "output"))
    for chapter in output["chapters"]:
        chapter["time_base"] = "1/90000"
        chapter["start"] *= 90
        chapter["end"] *= 90
    commands = _stub_media_tools(monkeypatch, source, output)

    video.rebuild_video(metadata_folder)

    build = next(command for command in commands if "-bsf:v" in command)
    assert _option(build, "-map_metadata:s:v:0") == "1:s:v:0"
    assert _option(build, "-map_metadata:s:a:0") == "1:s:3"
    assert _option(build, "-map_chapters") == "1"
    assert _option(build, "-map_metadata") == "1"
    probes = [command for command in commands if "-show_format" in command]
    assert len(probes) == 2 and all("-show_chapters" in command for command in probes)


@pytest.mark.parametrize("stream", [0, 1])
@pytest.mark.parametrize("field,value", [
    ("creation_time", "2021-10-23T12:34:56.000000Z"),
    ("timecode", "01:21:00:00"),
])
def test_loss_of_selected_track_field_blocks_publication(
    metadata_folder: Path, monkeypatch: pytest.MonkeyPatch, stream: int, field: str, value: str
) -> None:
    payload = _metadata_payload(1)
    if field == "creation_time":
        payload["format"]["tags"][field] = value
    output = deepcopy(payload)
    payload["streams"][stream]["tags"][field] = value
    _stub_media_tools(monkeypatch, payload, output)

    with pytest.raises(video.VideoRebuildError, match=field) as error:
        video.rebuild_video(metadata_folder)

    assert value not in str(error.value)
    assert list(metadata_folder.parent.glob("*.mp4")) == [metadata_folder.parent / "frames.mp4"]


def _track_fields(path: Path) -> dict[str, dict[str, str]]:
    result = subprocess.run([
        video._resolve_tool("ffprobe"), "-v", "error", "-of", "json", "-show_entries",
        "stream=codec_type:stream_tags=creation_time,timecode:format_tags=creation_time", str(path),
    ], check=True, capture_output=True, timeout=30)
    payload = json.loads(result.stdout)
    return {
        "container": payload["format"].get("tags", {}),
        **{s["codec_type"]: s.get("tags", {}) for s in payload["streams"]},
    }


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="FFmpeg или ffprobe не установлен",
)
@pytest.mark.parametrize("with_timecode", [False, True])
def test_real_track_dates_and_timecode(
    frame_directory: Path, tmp_path: Path, with_timecode: bool
) -> None:
    original = tmp_path / "camera.mp4"
    output = tmp_path / "rebuilt.mp4"
    command = [
        video._resolve_tool("ffmpeg"), "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=12:duration=1",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1",
        "-c:v", "libx264", "-bf", "0", "-c:a", "aac",
        "-metadata", "creation_time=2021-10-23T12:34:56Z",
    ]
    if with_timecode:
        command.extend(["-metadata:s:v:0", "timecode=01:21:00:00"])
    _run_real([*command, str(original)])
    if not with_timecode:
        # В короткой записи FFmpeg создаёт ровно два набора заголовков версии 0.
        payload = bytearray(original.read_bytes())
        for marker in (b"tkhd", b"mdhd"):
            assert payload.count(marker) == 2
            start = 0
            for days in (1, 2):
                start = payload.index(marker, start) + 8
                seconds = int.from_bytes(payload[start:start + 4], "big")
                payload[start:start + 4] = (seconds + days * 86400).to_bytes(4, "big")
        original.write_bytes(payload)
    before = original.read_bytes()
    tags = _track_fields(original)
    if with_timecode:
        assert tags["video"]["timecode"] == "01:21:00:00"
    else:
        assert tags == {
            kind: {"creation_time": f"2021-10-{day}T12:34:56.000000Z"}
            for day, kind in enumerate(("container", "video", "audio"), 23)
        }
    try:
        video.rebuild_video(frame_directory, original, output)
    except video.VideoRebuildError as exc:
        assert with_timecode and "timecode" in str(exc), str(exc)
        assert not output.exists()
    else:
        after = _track_fields(output)
        for kind in ("container", "video", "audio"):
            assert after[kind] == tags[kind]
    assert original.read_bytes() == before


def test_bad_track_header_prevents_publication(
    metadata_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _metadata_payload(1)
    source["streams"][0]["tags"]["creation_time"] = "2021-10-24T12:34:56Z"
    _stub_media_tools(monkeypatch, source, source)
    before = set(metadata_folder.parent.iterdir())
    with pytest.raises(video.VideoRebuildError, match="creation_time"):
        video.rebuild_video(metadata_folder)
    assert set(metadata_folder.parent.iterdir()) == before
