"""Контроль ошибок декодирования и фактических свойств временного MP4."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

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


@_REAL_TOOLS
@pytest.mark.parametrize("jpeg_container", ["PNG", "TIFF"])
@pytest.mark.parametrize("position", [0, 1])
def test_rebuild_rejects_embedded_jpeg_before_encoding(
    two_frame_video: Path, jpeg_container: str, position: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for index in range(2):
        Image.new("RGB", (96, 64), "blue").save(two_frame_video / f"{index}.jpg")
    target = two_frame_video / f"{position}.jpg"
    image = Image.new("RGB", (96, 64), "red")
    if jpeg_container == "PNG":
        chunks = PngInfo()
        chunks.add(b"prIv", target.read_bytes())
        image.save(target, format="PNG", pnginfo=chunks)
    else:
        image.save(target, format="TIFF", compression="jpeg")
    with Image.open(target) as decoded:
        assert decoded.format == jpeg_container
        decoded.load()
    assert b"\xff\xd8\xff" in target.read_bytes()
    encode = Mock(wraps=video._run_ffmpeg)
    monkeypatch.setattr(video, "_run_ffmpeg", encode)

    _assert_rejected(two_frame_video, "JPEG")

    encode.assert_not_called()


@pytest.mark.skipif(os.name != "nt", reason="Блокировка чтения файла в Windows.")
@pytest.mark.parametrize("obstacle", ["lock", "directory", "symlink"])
@pytest.mark.parametrize("position", [1, 2, 3], ids=["first", "next", "repeat"])
def test_frame_must_be_readable_while_writing_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, obstacle: str, position: int,
) -> None:
    import _winapi

    folder = _images(tmp_path, 2)
    (tmp_path / "frames.mp4").write_bytes(b"source")
    (tmp_path / ".frame-sort-other.ffconcat").write_bytes(b"other")
    media = _probe_payload(["0", "0.04"], duration="0.08", audio=False)
    calls = _stub_media_tools(monkeypatch, media, media)
    line = video._concat_file_line
    attempts = 0

    def obstruct(path: Path) -> str:
        nonlocal attempts
        attempts += 1
        if attempts != position:
            return line(path)
        assert len(list(tmp_path.glob("*.ffconcat"))) == 2
        if obstacle == "lock":
            handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
            try:
                with pytest.raises(PermissionError):
                    path.read_bytes()
                return line(path)
            finally:
                _winapi.CloseHandle(handle)
        saved = path.rename(path.with_suffix(".saved"))
        try:
            if obstacle == "symlink":
                try:
                    path.symlink_to(saved)
                except OSError as exc:
                    pytest.skip(f"Нет разрешения на создание ссылки: {exc}")
            else:
                path.mkdir()
            return line(path)
        finally:
            if obstacle == "symlink":
                path.unlink(missing_ok=True)
            else:
                path.rmdir()
            saved.rename(path)

    monkeypatch.setattr(video, "_concat_file_line", obstruct)
    _assert_rejected(folder, "JPEG")

    assert attempts == position
    assert len(calls) == 1 and "-show_frames" in calls[0]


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
    output = deepcopy(data)
    output["streams"][0]["time_base"] = "1/90000"
    for payload, ticks in ((data, 1001), (output, 3003)):
        for n, frame in enumerate(payload["frames"]):
            frame.update(pts=str(n * ticks), duration=ticks)
    _stub_media_tools(monkeypatch, data, output)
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
@pytest.mark.parametrize("with_locks", [True, False])
def test_real_ffmpeg_cannot_replace_invalid_first_jpeg_with_last_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_locks: bool,
) -> None:
    from contextlib import nullcontext

    if not with_locks:
        # Проверяем и отказ самого кодировщика, если запись всё-таки дошла до файла.
        monkeypatch.setattr(video, "_protected_inputs", lambda _: nullcontext())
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
    first = folder / "0.jpg"
    expected = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    protected = with_locks and os.name == "nt"
    if not protected:
        expected[first] = b"not-a-jpeg"

    run_ffmpeg = video._run_ffmpeg

    def corrupt_at_encoder_start(*args, **kwargs) -> None:
        first.write_bytes(b"not-a-jpeg")
        run_ffmpeg(*args, **kwargs)

    monkeypatch.setattr(video, "_run_ffmpeg", corrupt_at_encoder_start)
    with pytest.raises(video.VideoRebuildError, match="JPEG" if protected else "ffmpeg"):
        video.rebuild_video(folder)

    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == expected


def test_jpeg_header_without_full_image_does_not_start_encoder(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = single_frame / "0.jpg"
    path.write_bytes(path.read_bytes()[:-24])
    with Image.open(path) as image:
        assert image.format == "JPEG"
    media = _probe_payload(["0"], duration="0.04", audio=False)
    calls = _stub_media_tools(monkeypatch, media, media)

    _assert_rejected(single_frame, "JPEG")
    assert len(calls) == 1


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


@pytest.mark.parametrize(
    ("rate", "count", "last_pts", "rounded_video_duration", "repair"),
    [
        (24000, 3, 4448, None, False),
        (24000, 3, 4449, None, True),
        (24000, 3, 4449, "0.128042", True),
        (44100, 12, 15674, "0.278639", False),
        (44100, 12, 15675, "0.278639", True),
    ],
)
def test_aac_repair_uses_exact_longest_stream_when_durations_missing(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch, rate: int, count: int,
    last_pts: int, rounded_video_duration: str | None, repair: bool,
) -> None:
    duration = f"{count * 1024 / rate:.6f}"
    source = _probe_payload(["0"], duration=duration, audio=True, last_duration=duration)
    video_stream, audio_stream = source["streams"]
    del source["format"]["duration"], audio_stream["duration"]
    video_stream.update(duration_ts=count * 1024, time_base=f"1/{rate}")
    if rounded_video_duration is None:
        del video_stream["duration"]
    else:
        video_stream["duration"] = rounded_video_duration
    audio_stream.update(sample_rate=rate, time_base=f"1/{rate}")
    source["streams"].append({"index": 2, "codec_type": "subtitle", "duration": "0.01"})
    source["frames"].extend(
        {"media_type": "audio", "stream_index": 1, "nb_samples": 1024, "pts": i * 1024, "duration": 1024}
        for i in range(count)
    )
    output = deepcopy(source)
    output["streams"][0]["time_base"] = "1/90000"
    del output["streams"][0]["duration_ts"]
    output["format"]["duration"] = duration
    source["frames"][-1]["pts"] = last_pts
    if not repair:
        output["frames"][-1]["pts"] = last_pts
    packets = {
        "streams": [{"time_base": f"1/{rate}"}],
        "packets": [{"pts": i * 1024, "dts": i * 1024, "duration": 1024} for i in range(count)],
    }
    commands = _stub_media_tools(monkeypatch, source, output, packet_probe=packets)

    result = video.rebuild_video(single_frame)

    assert result.audio_timestamps_repaired is repair
    assert any("-bsf:a" in command for command in commands) is repair
    assert any(
        "-show_packets" in command and "-show_data_hash" not in command for command in commands
    ) is repair
    assert result.source_duration_seconds == count * 1024 / rate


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


@_REAL_TOOLS
@pytest.mark.parametrize(
    ("delay_ms", "source_start", "expected_duration", "audio_pts"),
    [
        (120, 0, 0.192, ["0.000000", "0.064000", "0.128000"]),
        (520, 0, 0.192, ["0.000000", "0.064000", "0.128000"]),
        (0, 10, 0.506, ["0.250000", "0.314000", "0.378000", "0.442000"]),
    ],
)
def test_real_ffmpeg_zeroes_video_delay_and_preserves_audio_start(
    tmp_path: Path, delay_ms: int, source_start: int, expected_duration: float, audio_pts: list[str],
) -> None:
    folder = _images(tmp_path, 4)
    original = tmp_path / "frames.mp4"
    # В контрольном файле звуковая дорожка начинается на 250 мс позже видео.
    # При частоте 16 кГц кодировщик добавляет перед ней пакет AAC длительностью 64 мс.
    audio_options = ["-output_ts_offset", str(source_start), "-af", "asetpts=PTS+0.314/TB"] if source_start else []
    _run_real([
        video._resolve_tool("ffmpeg"), "-nostdin", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=s=96x64:r=25:d=0.16",
        "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=0.192",
        *audio_options, "-vf", f"setpts=PTS+{delay_ms // 40}", "-fps_mode", "passthrough",
        "-c:v", "libx264", "-bf", "0", "-c:a", "aac", str(original),
    ])
    before = original.read_bytes()

    result = video.rebuild_video(folder)

    assert result.source_duration_seconds == max((delay_ms + 160) / 1000, expected_duration)
    assert result.output_duration_seconds == expected_duration
    assert result.audio_copied and not result.audio_timestamps_repaired
    output = subprocess.run([
        video._resolve_tool("ffprobe"), "-v", "error", "-of", "json",
        "-show_entries", "frame=media_type,pts_time", str(result.output_video),
    ], capture_output=True, check=True, encoding="utf-8", timeout=15)
    frames = json.loads(output.stdout)["frames"]
    assert [f["pts_time"] for f in frames if f["media_type"] == "video"] == [
        "0.000000", "0.040000", "0.080000", "0.120000",
    ]
    assert [f["pts_time"] for f in frames if f["media_type"] == "audio"] == audio_pts
    assert original.read_bytes() == before


def _video_with_audio(start: int, *, delay: str = "0", offset: str = "0") -> dict[str, Any]:
    data = _aac_with_longer_video(distorted=False)
    data["format"].update(start_time=str(start), duration=str(1 + video.Decimal(delay)))
    data["frames"][0]["pts_time"] = str(start + video.Decimal(delay))
    audio_start = start + video.Decimal(offset)
    data["streams"][1]["start_time"] = str(audio_start)
    for frame in data["frames"][1:]:
        frame["pts_time"] = str(audio_start + video.Decimal(frame["pts_time"]))
    return data


@pytest.mark.parametrize("ticks", [-91, -90, 0, 90, 91, 10800])
def test_output_cannot_keep_video_delay_even_with_matching_intervals(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch, ticks: int,
) -> None:
    source = _video_with_audio(10, delay="0.120")
    output = _video_with_audio(2)
    output["frames"][0]["pts"] = 180_000 + ticks
    _stub_media_tools(monkeypatch, source, output)

    if abs(ticks) <= 90:
        assert video.rebuild_video(single_frame).output_duration_seconds == 1
    else:
        _assert_rejected(single_frame, "первого видеокадра")


@pytest.mark.parametrize("use_last_packet", [True, False])
def test_output_cannot_retain_old_container_duration_after_delay_removal(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch, use_last_packet: bool,
) -> None:
    source = _video_with_audio(10, delay="0.520")
    if use_last_packet:
        del source["streams"][1]["duration"]
    output = _video_with_audio(0)
    output["format"]["duration"] = source["format"]["duration"]
    _stub_media_tools(monkeypatch, source, output)

    message = _assert_rejected(single_frame, "длительность контейнера")

    assert "получено 1.520 с, ожидалось 1 с" in message


@pytest.mark.parametrize("offset", ["0", "0.250"])
def test_audio_offset_and_container_origin_do_not_change_normalized_video(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch, offset: str,
) -> None:
    source = _video_with_audio(10, offset=offset)
    output = _video_with_audio(0, offset=offset)
    _stub_media_tools(monkeypatch, source, output)

    result = video.rebuild_video(single_frame)

    assert result.audio_copied and result.output_duration_seconds == 1


_MUX_ERROR = (
    "[mp4 @ 1234] Could not find tag for codec pcm_mulaw in stream #0, "
    "codec not currently supported in container\n"
    "[out#0/mp4 @ 5678] Could not write header (incorrect codec parameters ?): Invalid argument\n"
    "Error opening output file C:\\input\\audio.mp4.\n"
    "Error opening output files: Invalid argument"
)


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        ("", video._FailureReason.UNSUPPORTED_FORMAT),
        (" Failed to open input", video._FailureReason.READ_ERROR),
        (" Unknown failure", video._FailureReason.OTHER),
    ],
)
def test_secondary_error_on_header_line_is_not_a_mux_diagnostic(
    suffix: str, expected: video._FailureReason,
) -> None:
    diagnostic = "in MP4 support is experimental\rCould not write header: Invalid argument"
    assert video._failure_reason(diagnostic + suffix) is expected


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize(
    ("detail", "rejection"),
    [
        ("Failed to open input", "ошибка чтения"),
        ("File ended prematurely", "ошибка чтения"),
        ("File ended unexpectedly", "ошибка чтения"),
        ("[in#0] Stream ends prematurely", "ошибка чтения"),
        ("[mov @ 123] Stream unexpectedly ended", "ошибка чтения"),
        ("File ends unexpectedly", "ошибка чтения"),
        ("Stream terminated prematurely", "ошибка чтения"),
        ("Unexpected stream termination", "ошибка чтения"),
        ("Premature file end", "ошибка чтения"),
        ("Stream cut short", "ошибка чтения"),
        ("Stream stopped early", "ошибка чтения"),
        ("Stream ended too early", "ошибка чтения"),
        ("Stream ended 120 ms early", "ошибка чтения"),
        ("Stream ended 120 ms before its declared duration", "ошибка чтения"),
        ("Stream terminated 0.3 s before the advertised end", "ошибка чтения"),
        ("End of stream reached unexpectedly", "ошибка чтения"),
        ("End of stream was reached abruptly", "ошибка чтения"),
        ("End of stream reached normally", None),
        ("End of stream was unexpected", "ошибка чтения"),
        ("End of the audio track was abrupt", "ошибка чтения"),
        ("Stream ended at 3s unexpectedly", "ошибка чтения"),
        ("[aac @ 00ab] Stream #0:1 ended at 880 ms\n[aac @ 00ab] (expected duration 1 s)", "ошибка чтения"),
        ("[aac @ 00ab] Stream ended at 880 ms\r\n [aac @ 00ab] (expected duration 880 ms)", None),
        ("[aac @ 00ab] Stream ended at 880 ms\n[aac @ 00cd] (expected duration 1 s)", None),
        ("[in#0] Expected stream duration 1 s,\r[in#0] stream ended at 990 ms", "ошибка чтения"),
        ("Stream #0:1 ended at 0.880 s. Expected stream duration: 1.000 s", "ошибка чтения"),
        ("Stream #0:1 ended at 0.880 s. Expected stream duration: 880 ms", None),
        ("Track stopped at 0.8 s\n(declared track length 1.0 s)", "ошибка чтения"),
        ("[in#0] 3 packets (3 KiB read errors: 0 decoding errors: 0) were read", None),
        ("[in#0] 3 packets (3 KiB read errors: 0 decoding errors: 1) were read", "ошибка чтения"),
        ("Read 3 packets successfully. 0 read errors, 0 decoding errors.", None),
        ("Read 3 packets successfully (read errors: 0 decoding errors: 0)", None),
        ("Read 3 packets successfully (0 read errors 0 decoding errors)", None),
        ("Read 3 packets successfully (0 read errors 3072 bytes decoding errors: 00)", None),
        ("Read 3 packets successfully. 0 read errors, 1 decoding error.", "ошибка чтения"),
        ("Read 3 packets successfully (read errors: 01 decoding errors: 0)", "ошибка чтения"),
        ("Read 3 packets successfully (read errors: 0 decoding errors: 10)", "ошибка чтения"),
        ("Read 3 packets successfully. 0 read errors. Error reading input", "ошибка чтения"),
        ("Read 3 packets successfully. 0 read errors.\nUnknown failure", "ffmpeg завершился"),
        ("Stream ended at 880ms; expected 1s", "ошибка чтения"),
        ("Stream ended at 880ms (expected\nduration 1s)", "ошибка чтения"),
        ("Expected duration: 2 s,\n stream closed after 1999 ms", "ошибка чтения"),
        ("Stream ended at 0.880 s\n(expected duration 1.000 s)", "ошибка чтения"),
        ("Stream ended at 0.880 s\r\n  (expected duration 880 ms)", None),
        ("Stream #0:1 ended at 880 ms\r\n declared duration: 1 s", "ошибка чтения"),
        ("Stream #0:1 ended at 880 ms (expected 880 ms); Stream #0:2 ended at 880 ms (expected 1s)", "ошибка чтения"),
        ("Stream #0:2 ended at 880 ms (expected 1s); Stream #0:1 ended at 880 ms (expected 880 ms)", "ошибка чтения"),
        ("Stream #0:2 ended at 1s (expected 1s); Stream #0:1 ended at 880 ms (expected 880 ms)", None),
        ("Stream #0:1 ended at 880 ms (expected 880 ms); Stream #0:2 ended at 1s (expected 1s)", None),
        ("Stream #0:1 ended at 1s (expected 1s) Stream #0:2 ended at 0.9s\n(expected 900ms)", None),
        ("Stream #0:2 ended at 1s; Stream #0:1 ended at 3s (expected 3s)", None),
        ("Expected end at 2s, stream closed after 2s; declared length 1s, track ended at 1s", None),
        ("Read 3 packets successfully (3072 bytes, read errors: 0, decoding errors: 0)", None),
        ("Read 3 packets successfully (decoding errors=00, reading errors:0, 3072 bytes)", None),
        ("Read 3 packets successfully, read errors: 0 and 0 decoding errors", None),
        ("Read 3 packets successfully (3072 bytes, read errors: 01, decoding errors: 0)", "ошибка чтения"),
        ("Read 3 packets successfully (read errors: 0, decoding errors: 1)", "ошибка чтения"),
        ("Error reading input\nRead 3 packets (read errors: 0, decoding errors: 0)", "ошибка чтения"),
        ("Read 3 packets (read errors: 0, decoding errors: 0)\nError reading input", "ошибка чтения"),
        ("Stream ended at 0.880 s (expected duration 1.000 s)", "ошибка чтения"),
        ("Stream ended at 0.880 s (expected duration 880 ms)", None),
        ("End of stream at 1000ms (expected 0.9 seconds)", None),
        ("Track #0:1 stopped at 00:00:00.999, expected end at 1 s", "ошибка чтения"),
        ("Expected duration: 2 s, stream closed after 1999 ms", "ошибка чтения"),
        ("Stream ended at 3.3s (declared duration: 3300001 us)", "ошибка чтения"),
        ("Stream ended at 3.3s (declared duration: 3300000 us)", None),
        ("Stream ended at 3.3 s as expected", None),
        ("File ended 1 second early", "ошибка чтения"),
        ("Stream ended 512 bytes short", "ошибка чтения"),
        ("Track #1 stopped 1.25s EARLY", "ошибка чтения"),
        ("Stream #0:1 fell 3 frames short", "ошибка чтения"),
        ("Stream terminated 00:00:00.120 early", "ошибка чтения"),
        ("File ended 1 KiB short", "ошибка чтения"),
        ("Stream ended normally after 3 seconds", None),
        ("File ended before expected length", "ошибка чтения"),
        ("Stream terminated before expected end", "ошибка чтения"),
        ("[mov @ 123] Stream #0:1 closed too soon", "ошибка чтения"),
        ("Stream ended sooner than expected", "ошибка чтения"),
        ("File ends earlier than expected", "ошибка чтения"),
        ("File ended before reaching the expected size", "ошибка чтения"),
        ("Stream has ended well before the expected duration", "ошибка чтения"),
        ("End of stream before expected length", "ошибка чтения"),
        ("End of stream reached too early", "ошибка чтения"),
        ("Audio stream is shorter than expected", "ошибка чтения"),
        ("Stream was truncated", "ошибка чтения"),
        ("File fell short of its expected size", "ошибка чтения"),
        ("3 packets were read successfully", None),
        ("3 packets have been read successfully", None),
        ("Read 3 packets successfully from input file", None),
        ("Read 3 packets, 3072 bytes total", None),
        ("Read a total of 3 packets from input stream #0:1", None),
        ("1 packet (128 bytes) has been successfully read", None),
        ("Read 3072 bytes successfully, 3 packets", None),
        ("3 packets have not been read successfully", "ошибка чтения"),
        ("Read 3 packets unsuccessfully from input file", "ошибка чтения"),
        ("Read 3 packets, 3072 bytes total; 1 error", "ошибка чтения"),
        ("End of stream reached too early; 3 packets read", "ошибка чтения"),
        ("1 packet was successfully read", None),
        ("Read 3 packets successfully, 3072 bytes", None),
        ("Read 3 packets successfully (3 KiB)", None),
        ("Successfully read 3 packets from stream #0:1", None),
        ("Statistics: 12892 bytes read, 0 seeks", None),
        ("[AVIOContext @ 000001b2] Statistics: 100 bytes read, 1 seek", None),
        ("[AVIOContext @ 0x123] Statistics: 1024 bytes read, 2 seeks; 0 errors", None),
        ("Statistics: 12892 bytes read, 0 seeks; 1 error", "ошибка чтения"),
        ("3 packets were read successfully, 1 byte, stream closed too soon", "ошибка чтения"),
        ("Read 3 packets successfully, 3072 bytes; error reading audio", "ошибка чтения"),
        ("3 packets were read successfully, stream ended before expected length", "ошибка чтения"),
        ("Statistics: 1 byte read, 0 seeks, failed to seek", "ошибка чтения"),
        ("Input stream #0:1 (audio): 3 packets read (600 bytes); 3 frames decoded (3072 samples);", None),
        ("Input stream #0:1 (audio): 3 packets read (600 bytes); 3 frames decoded; 1 error", "ошибка чтения"),
        ("Input stream #0:1 (audio): 3 packets read (600 bytes); Error reading", "ошибка чтения"),
        ("3 packets read (3072 bytes), 0 errors", None),
        ("Read 3 packets successfully, 0 read errors", None),
        ("Read 3 packets successfully (0 read errors)", None),
        ("Read 3 packets successfully (3072 bytes, 0 read errors)", None),
        ("Read 3 packets successfully, (3072 bytes, 0 read errors)", None),
        ("Read 3 packets successfully with (3072 bytes, 0 read errors)", None),
        ("(0 read errors, 0 decoding errors)", None),
        ("(3072 bytes, 0 read errors)", None),
        ("Read 3 packets successfully, (3072 bytes, 1 read error)", "ошибка чтения"),
        ("(0 read errors, 1 decoding error)", "ошибка чтения"),
        ("(0 read errors, 0 decoding errors)\nFailure reading a chunk", "ошибка чтения"),
        ("Read 3 packets successfully (0 read errors, 0 decoding errors)", None),
        ("Read 3 packets successfully (3072 bytes; 0 read errors and 00 decoding errors)", None),
        ("[in#0] 3 packets (3 KiB, 0 read errors) were read", None),
        ("Read 3 packets successfully (0 decoding errors, 0 read errors, 3072 bytes)", None),
        ("Read 3 packets successfully (3072 bytes, 1 read error)", "ошибка чтения"),
        ("Read 3 packets successfully (0 read errors, 1 decoding error)", "ошибка чтения"),
        ("Read 3 packets (3072 bytes, 0 read errors); error reading input", "ошибка чтения"),
        ("Read 3 packets (3072 bytes, 0 read errors)\nError reading input", "ошибка чтения"),
        ("Read 3 packets (3072 bytes, 0 read errors)\nUnknown failure", "ffmpeg завершился"),
        ("Read 3 packets successfully with 0 read errors", None),
        ("Read 3 packets successfully (1 read error)", "ошибка чтения"),
        ("Read 3 packets successfully with 02 read errors", "ошибка чтения"),
        ("Read 3 packets successfully (0 read errors); error reading input", "ошибка чтения"),
        ("Read 3 packets with 0 read errors\nEnd of stream reached unexpectedly", "ошибка чтения"),
        ("3 packets successfully read (3072 bytes) with 0 read errors and 0 decoding errors", None),
        ("3 packets read (0 read errors) and 1 decoding error", "ошибка чтения"),
        ("Read 3 packets successfully (3072 bytes in total)", None),
        ("[in#0] 3 packets read (3 KiB total); 00 reading errors", None),
        ("Statistics: 3072 bytes read, 0 seeks, 0 read errors", None),
        ("0 read errors; 3 frames decoded (3072 samples)", None),
        ("0 read errors; 3 frames decoded (3072 samples); 1 read error", "ошибка чтения"),
        ("Read 3 packets successfully, 01 read error", "ошибка чтения"),
        ("Read 3 packets successfully, 0 read errors, 2 decoding errors", "ошибка чтения"),
        ("Read 3 packets, 0 read errors; stream ended 10ms early", "ошибка чтения"),
        ("Read 3 packets, 0 read errors\nStream ended 10ms early", "ошибка чтения"),
        ("Read 3 packets, 0 read errors\n1 read error", "ошибка чтения"),
        ("Read 3 packets, 0 read errors\nUnknown failure", "ffmpeg завершился"),
        ("3 packets read (3072 bytes), 1 error", "ошибка чтения"),
        ("3 packets read (3072 bytes), 0 errors, incomplete input", "ошибка чтения"),
        ("3 packets read (3072 bytes), 0 errors, 2 errors", "ошибка чтения"),
        ("Total: 3 packets (3072 bytes) demuxed", None),
        ("Input file #0 (<path>):\n3 packets read\n3 frames successfully decoded, 0 decoding errors", None),
        ("[in#0/mov @ 0x123] 3 packets read; 0 decoding errors", None),
        ("[error reading input] 3 packets read", "ошибка чтения"),
        ("[in#0] 3 packets read; 1 decoding error", "ошибка чтения"),
        ("Unexpected termination of stream", "ошибка чтения"),
        ("Audio stream was unexpectedly terminated", "ошибка чтения"),
        ("Premature termination of file", "ошибка чтения"),
        ("Stream #0:2 stopped unexpectedly", "ошибка чтения"),
        ("Read 3 packets successfully (3072 bytes)", None),
        ("[in#0] 1 packet read successfully (1 byte).", None),
        ("Read 3 packets successfully (3072 bytes)\nStream terminated prematurely", "ошибка чтения"),
        ("Read 3 packets successfully\rFile ended unexpectedly", "ошибка чтения"),
        ("File ended unexpectedly\nRead 3 packets successfully", "ошибка чтения"),
        ("Read 3 packets successfully. Failure reading a chunk", "ошибка чтения"),
        ("Read 3 packets successfully\nUnknown failure", "ffmpeg завершился"),
        ("Read 3 packets successfully", None),
        ("Read 1 packet.", None),
        ("[in#0] READ 3 PACKETS SUCCESSFULLY.", None),
        ("[in#0/mov @ 0x123] Successfully read 3 packets", None),
        ("[in#0] 3 packets read (3072 bytes)", None),
        ("3 packets (3072 bytes) read", None),
        ("Read 3 packets from input file successfully", None),
        ("Input file is truncated", "ошибка чтения"),
        ("Truncated input while reading audio packet", "ошибка чтения"),
        ("Input file read timed out", "ошибка чтения"),
        ("EOF while reading input packet", "ошибка чтения"),
        ("Read timeout", "ошибка чтения"),
        ("Incomplete input packet", "ошибка чтения"),
        ("Input stream ended unexpectedly", "ошибка чтения"),
        ("Input packet too short", "ошибка чтения"),
        ("Connection reset by peer while reading input", "ошибка чтения"),
        ("Read 3 packets from input file. Input packet damaged", "ошибка чтения"),
        ("[in#0] Input stream 0: packet missing", "ошибка чтения"),
        ("Read 1 packet from input file.", None),
        ("[in#0] Read 12 packets from input file", None),
        ("Read １２ packets from input file", "ошибка чтения"),
        ("Input buffer underrun: unexpected end of file", "ошибка чтения"),
        ("Error opening input", "ошибка чтения"),
        ("Unexpected end of stream", "ошибка чтения"),
        ("Could not open input", "ошибка чтения"),
        ("Input buffer underrun", "ошибка чтения"),
        ("End of file", "ошибка чтения"),
        ("Unknown failure", "ffmpeg завершился"),
        ("Failure obtaining the next chunk", "ffmpeg завершился"),
        ("Read 3 packets from input file", None),
        ("Conversion failed!", None),
    ],
)
def test_mixed_audio_diagnostics_control_attempts_and_publication(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch, detail: str, rejection: str | None, first: bool,
) -> None:
    source = _aac_with_longer_video(distorted=False)
    output = deepcopy(source)
    source["streams"][1]["index"] = 2
    for frame in source["frames"][1:]:
        frame["stream_index"] = 2
    source["streams"].insert(1, {"index": 1, "codec_type": "audio", "codec_name": "pcm_mulaw"})
    _stub_media_tools(monkeypatch, source, output)
    run = video.subprocess.run
    attempts = []
    stderr = ("\n" + "x" * 8200 + "\n").join((detail, _MUX_ERROR) if first else (_MUX_ERROR, detail))

    def probe(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "-frames:a" in command:
            attempts.append(command[command.index("-map") + 1])
            if attempts[-1] == "0:1":
                return subprocess.CompletedProcess(command, 1, stdout="", stderr=stderr)
        return run(command, **kwargs)

    monkeypatch.setattr(video.subprocess, "run", probe)
    if rejection is None:
        assert video.rebuild_video(single_frame).output_video.is_file()
        assert attempts == ["0:1", "0:2"]
    else:
        _assert_rejected(single_frame, rejection)
        assert attempts == ["0:1"]
        stderr = _MUX_ERROR
        assert video.rebuild_video(single_frame).output_video.is_file()
        assert attempts == ["0:1", "0:1", "0:2"]


@pytest.mark.parametrize(
    ("base", "ticks"),
    [("1/20", 1), ("1/25", 1), ("1/30", 1), ("1/1000", 40), ("2/180000", 3600)],
)
def test_output_requires_fixed_time_base(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch, base: str, ticks: int,
) -> None:
    source = _probe_payload(["0"], duration="0.040", audio=False)
    output = deepcopy(source)
    duration = str(float(ticks * Fraction(base)))
    output["streams"][0].update(time_base=base, duration=duration, duration_ts=ticks)
    output["frames"][0].update(duration=ticks, duration_time=duration)
    output["format"]["duration"] = duration
    commands = _stub_media_tools(monkeypatch, source, output)
    if ticks == 3600:
        assert video.rebuild_video(single_frame).output_video.is_file()
        command = next(item for item in commands if "-bsf:v" in item)
        assert command[command.index("-video_track_timescale") + 1] == "90000"
    else:
        _assert_rejected(single_frame, "временную базу")


@_REAL_TOOLS
@pytest.mark.parametrize("stereo", [False, True])
def test_real_audio_substitution_rejected_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stereo: bool,
) -> None:
    folder = _images(tmp_path, 4)
    other = (
        "anullsrc=r=16000:cl=stereo:d=0.192" if stereo
        else r"aevalsrc=if(eq(n\,1000)\,0.05\,0):s=16000:d=0.192"
    )
    _run_real([
        video._resolve_tool("ffmpeg"), "-nostdin", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=s=96x64:r=25:d=0.16",
        "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=0.192",
        "-f", "lavfi", "-i", other,
        "-map", "0:v", "-map", "1:a", "-map", "2:a",
        "-c:v", "libx264", "-bf", "0", "-c:a", "aac", str(tmp_path / "frames.mp4"),
    ])
    run = video._run_command

    def replace_audio(command, **kwargs):
        if "-bsf:v" in command:
            command[command.index("1:1")] = "1:2"
        return run(command, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(video, "_run_command", replace_audio)
        _assert_rejected(folder, "канал" if stereo else "звуковых пакетов")
    assert video.rebuild_video(folder).audio_copied


@pytest.mark.parametrize("repair", [False, True])
@pytest.mark.parametrize(
    "defect", ["reversed", "missing", "invalid", "count", "wrong_stream", "channels", "empty", "index"],
)
def test_unconfirmed_audio_packets_stop_publication(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch, repair: bool, defect: str,
) -> None:
    source = _aac_with_longer_video(distorted=repair)
    output = _aac_with_longer_video(distorted=False)
    _stub_media_tools(monkeypatch, source, output, packet_probe=_aac_packets())
    run = video.subprocess.run

    def alter(command, **kwargs):
        result = run(command, **kwargs)
        if "-show_data_hash" not in command or not command[-1].endswith(".building.mp4"):
            return result
        data = json.loads(result.stdout)
        packets = data["packets"]
        stream = data["streams"][0]
        if defect == "reversed":
            packets.reverse()
        elif defect == "missing":
            del packets[1]["data_hash"]
        elif defect == "invalid":
            packets[1]["data_hash"] = "SHA256:abc"
        elif defect == "count":
            stream["nb_read_packets"] = "4"
        elif defect == "wrong_stream":
            packets[1]["stream_index"] = 3
        elif defect == "channels":
            del stream["channels"]
        elif defect == "index":
            stream["index"] = True
        else:
            packets.clear()
            stream["nb_read_packets"] = "0"
        result.stdout = json.dumps(data)
        return result

    monkeypatch.setattr(video.subprocess, "run", alter)
    _assert_rejected(single_frame, "звуковых")


@pytest.mark.parametrize("phase", ["probing", "rebuilding"])
@pytest.mark.parametrize("change", ["new", "time", "case"])
def test_direct_rebuild_rechecks_snapshot_before_encoding(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch, phase: str, change: str,
) -> None:
    payload = _probe_payload(["0"], duration="1", last_duration="1", audio=False)
    commands = _stub_media_tools(monkeypatch, payload, payload)
    frame = single_frame / "0.jpg"
    info = frame.stat()
    extra = single_frame / "1.jpeg"
    renamed = single_frame / "0.JPG"

    def change_during_build(event):
        if event.get("phase") != phase or event.get("processed"):
            return
        if change == "new":
            extra.write_bytes(frame.read_bytes())
        elif change == "time":
            os.utime(frame, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        else:
            frame.rename(renamed)

    with pytest.raises(video.VideoRebuildError, match="JPEG"):
        video.rebuild_video(single_frame, emit_event=change_during_build)
    assert not any("-bsf:v" in cmd for cmd in commands)
    assert {p.name for p in single_frame.parent.iterdir()} == {"frames", "frames.mp4"}
    extra.unlink(missing_ok=True)
    if renamed.name in {p.name for p in single_frame.iterdir()}:
        renamed.rename(frame)
    os.utime(frame, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert video.rebuild_video(single_frame).frame_count == 1


@pytest.mark.parametrize("boundary", ["logging", "launch", "restored"])
@pytest.mark.parametrize("change", ["new", "time"])
@pytest.mark.parametrize("cli_entry", [False, True])
def test_changed_snapshot_at_encoder_start(
    single_frame: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, change: str, cli_entry: bool,
) -> None:
    from frame_sorter import cli, service

    folder = single_frame
    frame = folder / "0.jpg"
    extra = folder / "added.jpeg"
    stamp = frame.stat().st_mtime_ns
    payload = _probe_payload(["0"], duration="1", last_duration="1", audio=False)
    commands = _stub_media_tools(monkeypatch, payload, payload)
    run = subprocess.run
    changes = []

    def alter():
        changes.append(change)
        if change == "new":
            extra.write_bytes(frame.read_bytes())
        else:
            os.utime(frame, ns=(stamp, stamp + 1_000_000_000))

    def log(template, *values, **kwargs):
        if " -f concat " in template % values:
            alter()

    def launch(command, **kwargs):
        encoding = "-bsf:v" in command
        if encoding:
            alter()
        response = run(command, **kwargs)
        if encoding and boundary == "restored":
            extra.unlink(missing_ok=True)
            os.utime(frame, ns=(stamp, stamp))
        return response

    with monkeypatch.context() as patch:
        if boundary == "logging":
            patch.setattr(video.logger, "info", log)
        else:
            patch.setattr(subprocess, "run", launch)
        if cli_entry:
            patch.setattr(cli, "setup_logging", lambda: video.logger)
            assert cli.main(["rebuild", "--folder", str(folder)]) == 1
        else:
            with pytest.raises(video.VideoRebuildError, match="JPEG"):
                service.rebuild_video(folder)

    assert changes == [change]
    assert sum("-bsf:v" in cmd for cmd in commands) == int(boundary != "logging")
    assert {p.name for p in folder.parent.iterdir()} == {"frames", "frames.mp4"}
    assert folder.with_suffix(".mp4").read_bytes() == b"source"
    extra.unlink(missing_ok=True)
    os.utime(frame, ns=(stamp, stamp))
    destination = folder / "проверенный.mp4"
    assert service.rebuild_video(folder, output_video=destination).output_video == destination
    assert destination.is_file()
