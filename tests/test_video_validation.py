"""Контроль ошибок декодирования и фактических свойств временного MP4."""

from __future__ import annotations

import json
import shutil
import subprocess
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from frame_sorter import video
from tests.test_video import (
    _aac_packets,
    _aac_with_longer_video,
    _probe_payload,
    _run_real,
    _stub_media_tools,
)

_REAL_TOOLS = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="Для проверки декодирования нужны FFmpeg и ffprobe.",
)


def _images(root: Path, count: int) -> Path:
    folder = root / "frames"
    folder.mkdir()
    for index in range(count):
        Image.new("RGB", (96, 64), (index * 50, 0, 0)).save(folder / f"{index}.jpg")
    return folder


@pytest.fixture
def single_frame(tmp_path: Path) -> Path:
    (tmp_path / "frames.mp4").write_bytes(b"source")
    return _images(tmp_path, 1)


def _assert_rejected(folder: Path, reason: str) -> str:
    root = folder.parent
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    with pytest.raises(video.VideoRebuildError, match=reason) as caught:
        video.rebuild_video(folder)
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before
    return str(caught.value)


@pytest.fixture
def two_frame_video(tmp_path: Path) -> Path:
    _run_real([
        video._resolve_tool("ffmpeg"), "-nostdin", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc2=s=96x64:r=25:d=0.08", "-an", "-c:v", "libx264", "-bf", "0",
        str(tmp_path / "frames.mp4"),
    ])
    folder = tmp_path / "frames"
    folder.mkdir()
    return folder


@_REAL_TOOLS
def test_real_ffmpeg_reads_literal_percent_names(two_frame_video: Path) -> None:
    Image.new("RGB", (96, 64), "blue").save(two_frame_video / "cam_0.jpg")
    Image.new("RGB", (96, 64), "red").save(two_frame_video / "cam_%d.jpg")

    result = video.rebuild_video(two_frame_video)

    # Счётчик и метки не обнаруживают повтор первого изображения вместо второго.
    decoded = subprocess.run(
        [
            video._resolve_tool("ffmpeg"), "-v", "error", "-nostdin", "-i", str(result.output_video),
            "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ],
        capture_output=True, check=True, timeout=15,
    ).stdout
    frame_size = 96 * 64 * 3
    assert len(decoded) == 2 * frame_size
    assert decoded[2] > 200 and decoded[0] < 40
    assert decoded[frame_size] > 200 and decoded[frame_size + 2] < 40


@_REAL_TOOLS
@pytest.mark.parametrize("formats", [("PNG", "PNG"), ("PNG", "JPEG"), ("JPEG", "PNG")])
def test_real_ffmpeg_rejects_png_under_jpeg_extension(
    two_frame_video: Path, formats: tuple[str, str],
) -> None:
    for pos, image_format in enumerate(formats):
        Image.new("RGB", (96, 64), "red").save(two_frame_video / f"{pos}.jpg", format=image_format)

    _assert_rejected(two_frame_video, "ffmpeg|JPEG")


@pytest.mark.parametrize(
    ("source_delta", "output_delta", "allowed"),
    [(40_011, 3691, False), (40_000, 3690, True), (40_012, 3691, True)],
)
def test_video_pts_in_ticks_across_time_bases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_delta: int, output_delta: int, allowed: bool,
) -> None:
    folder = _images(tmp_path, 2)
    (tmp_path / "frames.mp4").write_bytes(b"source")

    def probe(start: int, ticks: int, scale: int) -> dict[str, Any]:
        pts = [start, start + ticks]
        data = _probe_payload([f"{n / scale:.6f}" for n in pts], duration="0.081", audio=False)
        data["streams"][0]["time_base"] = f"1/{scale}"
        for frame, value in zip(data["frames"], pts, strict=True):
            frame["pts"] = value
        return data

    commands = _stub_media_tools(
        monkeypatch, probe(1_000_000, source_delta, 1_000_000), probe(-90_000, output_delta, 90_000),
    )
    if allowed:
        assert video.rebuild_video(folder).frame_count == 2
    else:
        _assert_rejected(folder, "метка времени кадра 1")
    for command in commands:
        if "-show_frames" in command:
            fields = command[command.index("-show_entries") + 1].split("frame=")[1].split(":")[0]
            assert "pts" in fields.split(",")


def test_long_variable_timeline_preserves_boundary_after_twelve_thousand_intervals() -> None:
    durations = (Fraction(1001, 30000), Fraction(1, 25)) * 6000
    assert sum(video._manifest_durations(durations)) == video.Decimal("440.200000")


def test_concat_rounding_does_not_accumulate_per_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = _images(tmp_path, 7)
    (tmp_path / "frames.mp4").write_bytes(b"source")
    data = _probe_payload(
        [f"{n * 1001 / 30000:.6f}" for n in range(7)], duration="0.233567", audio=False,
    )
    data["streams"][0]["time_base"] = "1/30000"
    for n, frame in enumerate(data["frames"]):
        frame.update(pts=str(n * 1001), duration=1001)
    _stub_media_tools(monkeypatch, data, data)
    durations = []

    def capture(event: dict[str, Any]) -> None:
        if event["phase"] == "rebuilding":
            manifest, = tmp_path.glob("*.ffconcat")
            durations.extend(
                video.Decimal(line.split()[1])
                for line in manifest.read_text(encoding="utf-8").splitlines()
                if line.startswith("duration ")
            )

    video.rebuild_video(folder, emit_event=capture)

    # Шесть интервалов по 1001/30000 с дают 0,200200 с. Округление каждого добавит 2 мкс.
    assert len(durations) == 7
    assert sum(durations[:6]) == video.Decimal("0.200200")


@_REAL_TOOLS
def test_real_ffprobe_partial_decode_cannot_match_fewer_jpegs(tmp_path: Path) -> None:
    original = tmp_path / "frames.mp4"
    _run_real([
        video._resolve_tool("ffmpeg"), "-nostdin", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc2=s=96x64:r=25:d=0.16", "-an", "-c:v", "libx264", "-bf", "0",
        "-g", "1", "-movflags", "+faststart", str(original),
    ])
    probe = [video._resolve_tool("ffprobe"), "-v", "error", "-of", "json", "-show_entries"]
    table = subprocess.run(
        [*probe, "packet=pos,size", str(original)],
        capture_output=True, check=True, encoding="utf-8", timeout=15,
    )
    packets = json.loads(table.stdout)["packets"]
    assert len(packets) == 4
    # Повреждаем только второй независимый кадр, не меняя таблицу пакетов.
    with original.open("r+b") as stream:
        stream.seek(int(packets[1]["pos"]))
        stream.write(bytes(int(packets[1]["size"])))
    decoded = subprocess.run(
        [*probe, "frame=pts_time", str(original)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=15,
    )
    assert decoded.stderr.strip()
    if decoded.returncode == 0:
        assert len(json.loads(decoded.stdout)["frames"]) == 3
    _assert_rejected(_images(tmp_path, 3), "ffprobe")


@_REAL_TOOLS
def test_real_ffmpeg_cannot_replace_invalid_first_jpeg_with_last_copy(tmp_path: Path) -> None:
    # Субтитр продлевает контейнер до 0,5 с при четырёх кадрах общей длительностью 0,16 с.
    captions = tmp_path / "captions.srt"
    captions.write_text("1\n00:00:00,000 --> 00:00:00,500\nDemo\n", encoding="utf-8")
    _run_real([
        video._resolve_tool("ffmpeg"), "-nostdin", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc2=s=96x64:r=25:d=0.16", "-i", str(captions),
        "-map", "0:v:0", "-map", "1:s:0", "-an", "-c:v", "libx264", "-bf", "0",
        "-c:s", "mov_text", str(tmp_path / "frames.mp4"),
    ])
    folder = _images(tmp_path, 4)
    (folder / "0.jpg").write_bytes(b"not-a-jpeg")
    _assert_rejected(folder, "ffmpeg")


@pytest.mark.parametrize("side", ["source", "output"])
def test_video_pts_override_estimate_on_both_sides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str,
) -> None:
    folder = _images(tmp_path, 2)
    (tmp_path / "frames.mp4").write_bytes(b"source")
    source = _probe_payload(["0", "0.040000"], duration="0.080", audio=False)
    output = deepcopy(source)
    changed = source if side == "source" else output
    changed["frames"][1]["pts_time"] = "0.041001"
    _stub_media_tools(monkeypatch, source, output)

    _assert_rejected(folder, "метка времени кадра 1")


def test_video_pts_at_limit_and_absent_pts_use_the_correct_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = _images(tmp_path, 2)
    (tmp_path / "frames.mp4").write_bytes(b"source")
    source = _probe_payload(["0", "0.040"], duration="0.080", audio=False)
    output = deepcopy(source)
    del source["frames"][1]["pts_time"]
    output["frames"][1].update(pts_time="0.041", best_effort_timestamp_time="0.090")
    _stub_media_tools(monkeypatch, source, output)

    assert video.rebuild_video(folder).frame_count == 2


@pytest.mark.parametrize("broken_packet", [False, True])
def test_aac_estimates_cannot_hide_pts_repair_or_packet_validation(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch, broken_packet: bool,
) -> None:
    source = _aac_with_longer_video(distorted=True)
    output = _aac_with_longer_video(distorted=False)
    for frame, correct in zip(source["frames"][1:], output["frames"][1:], strict=True):
        frame["best_effort_timestamp_time"] = correct["pts_time"]
    packets = _aac_packets()
    if broken_packet:
        packets["packets"][2].update(pts=13277, dts=13277)
        output = source
    commands = _stub_media_tools(monkeypatch, source, output, packet_probe=packets)

    if broken_packet:
        _assert_rejected(single_frame, "PTS.*AAC")
    else:
        assert video.rebuild_video(single_frame).audio_timestamps_repaired
    assert any("-bsf:a" in command for command in commands)
    assert any("-show_packets" in command for command in commands)


@pytest.mark.parametrize(
    ("section", "field", "value", "message"),
    [
        ("format", "format_name", "matroska,webm", "MP4/MOV"),
        ("format", "format_name", None, "MP4/MOV"),
        ("stream", "codec_name", "mpeg4", "H.264"),
        ("stream", "codec_name", None, "H.264"),
        ("stream", "has_b_frames", 2, "B-кадр"),
        ("stream", "has_b_frames", None, "B-кадр"),
        ("frame", "pict_type", "B", "B-кадр"),
    ],
)
def test_output_must_confirm_h264_without_b_frames(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch,
    section: str, field: str, value: Any, message: str,
) -> None:
    source = _probe_payload(["0"], duration="1", last_duration="1", audio=False)
    output = deepcopy(source)
    sections = {"format": output["format"], "stream": output["streams"][0], "frame": output["frames"][0]}
    sections[section][field] = value
    _stub_media_tools(monkeypatch, source, output)

    _assert_rejected(single_frame, message)


def test_second_output_video_stream_blocks_publication(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _probe_payload(["0"], duration="1", last_duration="1", audio=False)
    output = deepcopy(source)
    output["streams"].append(dict(output["streams"][0], index=1))
    output["frames"].append(dict(output["frames"][0], stream_index=1))
    _stub_media_tools(monkeypatch, source, output)

    _assert_rejected(single_frame, "видеопоток")


@pytest.mark.parametrize("duration", ["0.000000", 0])
def test_explicit_zero_container_duration_is_not_replaced_by_video_duration(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch, duration: str | int,
) -> None:
    source = _probe_payload(["0"], duration="1", last_duration="1", audio=False)
    output = deepcopy(source)
    output["format"]["duration"] = duration
    _stub_media_tools(monkeypatch, source, output)

    message = _assert_rejected(single_frame, "длительность контейнера")
    assert f"получено {duration} с" in message
    assert "ожидалось 1 с" in message
    assert "разница 1" in message and "допуск 0.100 с" in message


def test_missing_container_duration_and_source_b_frames_still_allow_rebuild(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _probe_payload(["0"], duration="1", last_duration="1", audio=False)
    output = deepcopy(source)
    source["streams"][0].update(codec_name="hevc", has_b_frames=2)
    del output["format"]["duration"]
    _stub_media_tools(monkeypatch, source, output)

    assert video.rebuild_video(single_frame).output_duration_seconds == 1
