from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from frame_sorter import video
from frame_sorter.exceptions import ValidationError
from frame_sorter.video import VideoRebuildError, rebuild_video


def _write_jpeg(path: Path, color: str = "blue") -> bytes:
    Image.new("RGB", (96, 64), color).save(path, format="JPEG")
    return path.read_bytes()


def _probe_payload(
    timestamps: list[str],
    *,
    duration: str,
    audio: bool,
    last_duration: str = "0.040",
) -> dict[str, Any]:
    streams: list[dict[str, Any]] = [
        {
            "index": 0,
            "codec_type": "video",
            "codec_name": "h264",
            "has_b_frames": 0,
            "duration": duration,
            "avg_frame_rate": "25/1",
            "r_frame_rate": "25/1",
            "time_base": "1/90000",
        }
    ]
    if audio:
        streams.append(
            {
                "index": 1,
                "codec_type": "audio",
                "duration": duration,
                "codec_name": "aac",
                "sample_rate": "48000",
            }
        )
    frames = [
        {
            "media_type": "video",
            "stream_index": 0,
            "pts_time": timestamp,
            "best_effort_timestamp_time": timestamp,
            **({"duration_time": last_duration} if index == len(timestamps) - 1 else {}),
        }
        for index, timestamp in enumerate(timestamps)
    ]
    return {
        "streams": streams,
        "frames": frames,
        "format": {"duration": duration, "format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
    }


def _install_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(video.shutil, "which", lambda name: f"C:/tools/{name}.exe")


def _packet_data(command: list[str]) -> dict[str, Any]:
    selector = _option(command, "-select_streams")
    index = 1 if selector == "a:0" else int(selector)
    return {
        "streams": [{"index": index, "channels": 2, "nb_read_packets": "3"}],
        "packets": [
            {"stream_index": index, "data_hash": "SHA256:" + value * 64} for value in "abc"
        ],
    }


def _stub_media_tools(
    monkeypatch: pytest.MonkeyPatch,
    source: dict[str, Any],
    output: dict[str, Any],
    *,
    packet_probe: dict[str, Any] | None = None,
) -> list[list[str]]:
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if Path(command[0]).stem.casefold() == "ffprobe":
            payload = output if command[-1].endswith(".building.mp4") else source
            if "-show_data_hash" in command:
                payload = _packet_data(command)
            elif "-show_packets" in command:
                if packet_probe is None:
                    return subprocess.CompletedProcess(command, 1, stdout="", stderr="Ошибка чтения пакетов")
                payload = packet_probe
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        Path(command[-1]).write_bytes(b"rebuilt")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    _install_tools(monkeypatch)
    monkeypatch.setattr(video.subprocess, "run", fake_run)
    return commands


@pytest.mark.parametrize("format_name", ["matroska,webm", "notmp4", "", None])
def test_rejects_unconfirmed_mp4_before_audio_selection(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, format_name: str | None
) -> None:
    source = frame_directory.parent / "source.mp4"
    source.write_bytes(b"source")
    output = source.with_name("output.mp4")
    payload = _probe_payload(["0"] * 12, duration="1", audio=True)
    if format_name is None:
        del payload["format"]["format_name"]
    else:
        payload["format"]["format_name"] = format_name
    commands = _stub_media_tools(monkeypatch, payload, payload)

    with pytest.raises(video.VideoRebuildError, match="MP4/MOV"):
        video.rebuild_video(frame_directory, source, output)

    assert len(commands) == 1 and "-show_format" in commands[0]
    assert not output.exists()


@pytest.mark.skipif(os.name != "nt", reason="Защита записи Windows")
@pytest.mark.parametrize("abort", [False, True])
def test_original_locked_through_rebuild_and_released_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, abort: bool,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "one.jpg")
    source = tmp_path / "frames.mp4"
    source.write_bytes(b"source")
    other = tmp_path / "other.mp4"
    other.write_bytes(b"other")
    payload = _probe_payload(["0.000"], duration="0.040", audio=True)
    payload["frames"].append(
        {"media_type": "audio", "stream_index": 1, "nb_samples": 1920, "pts_time": "0"},
    )
    _stub_media_tools(monkeypatch, payload, payload)
    phases = []

    def attempt_change(event: dict[str, Any]) -> None:
        if event["phase"] not in ("probing", "rebuilding"):
            return
        phases.append(event["phase"])
        with pytest.raises(PermissionError):
            other.replace(source)
        with pytest.raises(PermissionError):
            source.write_bytes(b"changed")
        if abort and event["phase"] == "rebuilding":
            raise VideoRebuildError("Отказ при сборке")

    if abort:
        with pytest.raises(VideoRebuildError, match="Отказ при сборке"):
            rebuild_video(folder, emit_event=attempt_change)
    else:
        assert rebuild_video(folder, emit_event=attempt_change).audio_copied
    assert "probing" in phases and "rebuilding" in phases
    assert source.read_bytes() == b"source"
    assert (tmp_path / "frames_sorted.mp4").exists() is not abort
    other.replace(source)
    assert source.read_bytes() == b"other"


@pytest.mark.parametrize("directory", ["error", "partial file"])
@pytest.mark.parametrize("read_failure", [False, True])
@pytest.mark.parametrize("alias", ["exact", "slash", "case", "mixed"])
def test_audio_selection_distinguishes_file_names_from_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str, read_failure: bool, alias: str,
) -> None:
    path = tmp_path / directory
    path.mkdir()
    monkeypatch.setattr(video.tempfile, "tempdir", str(path))
    attempts = []

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        attempts.append(_option(command, "-map"))
        if len(attempts) > 1:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        reported = command[-1]
        if alias in {"case", "mixed"}:
            reported = reported.swapcase()
        if alias in {"slash", "mixed"}:
            reported = Path(reported).as_posix()
        assert Path(reported).parent.samefile(Path(command[-1]).parent)
        message = (
            "codec not currently supported in container\n"
            f"Error opening output file {reported}.\n"
        )
        if read_failure:
            message += f"Failed to open input {command[command.index('-i') + 1]}."
        return subprocess.CompletedProcess(command, 1, stdout="", stderr=message)

    monkeypatch.setattr(video.subprocess, "run", fake_run)
    streams = ({"index": 1}, {"index": 2})
    source = path / "input.mp4"
    if read_failure:
        with pytest.raises(VideoRebuildError, match="Failed to open input"):
            video._select_audio_stream(source, streams, "ffmpeg")
        assert attempts == ["0:1"]
    else:
        assert video._select_audio_stream(source, streams, "ffmpeg") == streams[1]
        assert attempts == ["0:1", "0:2"]


def test_rebuild_uses_natural_order_and_publishes_verified_mp4(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "Кадры O'Brien"
    folder.mkdir()
    for name in ("frame10.jpg", "frame2.jpeg", "frame1.jpg"):
        _write_jpeg(folder / name)
    original = tmp_path / f"{folder.name}.mp4"
    original.write_bytes(b"original")
    source_payload = _probe_payload(
        ["10.000", "10.033", "10.082"],
        duration="0.120",
        audio=True,
        last_duration="0.038",
    )
    output_payload = _probe_payload(
        ["0.000", "0.033", "0.082"],
        duration="0.120",
        audio=True,
        last_duration="0.038",
    )
    source_payload["format"]["start_time"] = "10"
    for payload, pts in ((source_payload, "10"), (output_payload, "0")):
        payload["frames"].append(
            {"media_type": "audio", "stream_index": 1, "pts_time": pts, "nb_samples": 1024}
        )
    calls: list[tuple[list[str], dict[str, Any]]] = []
    manifest_bytes = b""
    manifest_path: Path | None = None
    temporary_output: Path | None = None

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal manifest_bytes, manifest_path, temporary_output
        calls.append((list(command), dict(kwargs)))
        executable = Path(command[0]).stem.casefold()
        if executable == "ffprobe":
            payload = output_payload if command[-1].endswith(".building.mp4") else source_payload
            if "-show_data_hash" in command:
                payload = _packet_data(command)
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(payload, ensure_ascii=False),
                stderr="",
            )
        assert executable == "ffmpeg"
        if "-frames:a" in command:
            Path(command[-1]).write_bytes(b"audio-header")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        first_input = command.index("-i") + 1
        manifest_path = Path(command[first_input])
        manifest_bytes = manifest_path.read_bytes()
        temporary_output = Path(command[-1])
        temporary_output.write_bytes(b"rebuilt")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    _install_tools(monkeypatch)
    monkeypatch.setattr(video.subprocess, "run", fake_run)
    events: list[dict[str, Any]] = []

    result = rebuild_video(folder, emit_event=events.append)

    output = tmp_path / f"{folder.name}_sorted.mp4"
    assert result.output_video == output.resolve()
    assert result.frame_count == 3
    assert result.audio_copied is True
    assert result.audio_timestamps_repaired is False
    assert result.output_duration_seconds == pytest.approx(0.120)
    assert result.to_dict()["output_video"] == str(output.resolve())
    assert output.read_bytes() == b"rebuilt"
    assert original.read_bytes() == b"original"
    assert manifest_bytes[:3] != b"\xef\xbb\xbf"
    manifest = manifest_bytes.decode("utf-8")
    assert manifest.index("frame1.jpg") < manifest.index("frame2.jpeg")
    assert manifest.index("frame2.jpeg") < manifest.index("frame10.jpg")
    assert manifest.count("frame10.jpg") == 2
    assert "O'\\''Brien" in manifest
    assert "duration 0.033" in manifest
    assert "duration 0.049" in manifest
    assert "duration 0.038" in manifest
    assert manifest.count("option framerate 90000") == 4
    assert manifest.count("option pattern_type none") == 4
    assert manifest_path is not None and not manifest_path.exists()
    assert temporary_output is not None and not temporary_output.exists()
    ffmpeg_command = next(command for command, _kwargs in calls if "-bsf:v" in command)
    assert "-xerror" in ffmpeg_command
    assert _option(ffmpeg_command, "-map", occurrence=1) == "0:v:0"
    assert _option(ffmpeg_command, "-map", occurrence=2) == "1:1"
    assert _option(ffmpeg_command, "-map_metadata") == "1"
    assert _option(ffmpeg_command, "-c:v") == "libx264"
    assert _option(ffmpeg_command, "-bf") == "0"
    assert _option(ffmpeg_command, "-crf") == "18"
    assert _option(ffmpeg_command, "-pix_fmt") == "yuv420p"
    assert _option(ffmpeg_command, "-fps_mode:v") == "passthrough"
    assert _option(ffmpeg_command, "-enc_time_base:v") == "1:90000"
    assert _option(ffmpeg_command, "-bsf:v") == (
        "setts=duration=if(eq(N\\,2)\\,3420\\,DURATION)"
    )
    assert _option(ffmpeg_command, "-vf") == "trim=end_frame=3"
    assert "-frames:v" not in ffmpeg_command
    assert _option(ffmpeg_command, "-c:a") == "copy"
    assert _option(ffmpeg_command, "-t") == "0.120"
    assert _option(ffmpeg_command, "-movflags") == "+faststart+use_metadata_tags"
    assert "-shortest" not in ffmpeg_command
    assert all(kwargs["shell"] is False for _command, kwargs in calls)
    assert events[0]["phase"] == "probing"
    assert any(
        event.get("type") == "media_probe"
        and event.get("role") == "source"
        and event.get("container_duration_seconds") == "0.120"
        for event in events
    )
    assert any(
        event.get("type") == "media_probe"
        and event.get("role") == "output"
        and event.get("video_timeline_duration_seconds") == "0.120"
        for event in events
    )
    assert events[-1]["phase"] == "completed"


def test_ffmpeg_output_limit_cannot_precede_video_timeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []

    def fake_run_command(
        command: list[str],
        *,
        timeout: int,
        operation: str,
        before_start=None,
    ) -> subprocess.CompletedProcess[str]:
        assert before_start is None
        assert timeout == video.FFMPEG_TIMEOUT_SECONDS
        assert operation == "ffmpeg"
        commands.append(list(command))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(video, "_run_command", fake_run_command)

    video._run_ffmpeg(
        "ffmpeg",
        tmp_path / "frames.ffconcat",
        tmp_path / "source.mp4",
        tmp_path / "output.mp4",
        video._FrameTiming(
            normalized_pts=(video.Decimal("0"), video.Decimal("0.04"), video.Decimal("0.08")),
            durations=(video.Decimal("0.04"), video.Decimal("0.04"), video.Decimal("0.200000")),
        ),
        video.Decimal("0.060000"),
        None,
    )

    command = commands[0]
    assert _option(command, "-t") == "0.280000"
    assert _option(command, "-bsf:v") == (
        "setts=duration=if(eq(N\\,2)\\,18000\\,DURATION)"
    )


def test_silent_rebuild_uses_container_limit_but_verifies_video_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "one.jpg")
    (tmp_path / "frames.mp4").write_bytes(b"original")
    source = _probe_payload(["0"], duration="2", audio=False, last_duration="2")
    source["format"]["duration"] = "3"
    output = _probe_payload(["0"], duration="2", audio=False, last_duration="2")
    commands = _stub_media_tools(monkeypatch, source, output)

    result = rebuild_video(folder)

    command = next(item for item in commands if "-bsf:v" in item)
    assert _option(command, "-t") == "3"
    assert _option(command, "-vf") == "trim=end_frame=1"
    assert result.audio_copied is False
    assert result.source_duration_seconds == 3
    assert result.output_duration_seconds == 2
    assert result.output_video.read_bytes() == b"rebuilt"


@pytest.mark.parametrize("unsupported_first", [False, True], ids=["first-aac", "later-aac"])
def test_inconsistent_aac_timestamps_trigger_sample_preserving_normalization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unsupported_first: bool,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "one.jpg")
    original = tmp_path / "frames.mp4"
    original.write_bytes(b"source")
    source_payload = _probe_payload(["0.000"], duration="52.416000", audio=True)
    source_payload["streams"][1].update(
        {"sample_rate": "16000", "nb_frames": "3", "duration": "0.192000"}
    )
    source_payload["format"]["duration"] = "0.192000"
    source_payload["frames"].extend(
        {
            "media_type": "audio",
            "stream_index": 1,
            "pts_time": timestamp,
            "best_effort_timestamp_time": timestamp,
            "duration_time": frame_duration,
            "nb_samples": 1024,
        }
        for timestamp, frame_duration in (
            ("0.000000", "0.701813"),
            ("0.701813", "0.064000"),
            ("0.829813", "0.064000"),
        )
    )
    output_payload = _probe_payload(["0.000"], duration="0.192000", audio=True)
    output_payload["streams"][1].update(
        {"sample_rate": "16000", "nb_frames": "3", "duration": "0.192000"}
    )
    output_payload["frames"].extend(
        {
            "media_type": "audio",
            "stream_index": 1,
            "pts_time": f"{index * 0.064:.6f}",
            "best_effort_timestamp_time": f"{index * 0.064:.6f}",
            "duration_time": "0.064000",
            "nb_samples": 1024,
        }
        for index in range(3)
    )
    selected_index = 3 if unsupported_first else 1
    if unsupported_first:
        source_payload["format"]["duration"] = "60.000000"
        source_payload["streams"][1]["index"] = selected_index
        source_payload["streams"][1]["start_time"] = "12.000000"
        for frame in source_payload["frames"]:
            if frame["media_type"] == "audio":
                frame["stream_index"] = selected_index
        source_payload["streams"].insert(
            1, {"index": 1, "codec_type": "audio", "codec_name": "pcm_mulaw"}
        )
        source_payload["frames"].append(
            {"media_type": "audio", "stream_index": 1, "nb_samples": 9000}
        )
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(list(command))
        if Path(command[0]).stem.casefold() == "ffmpeg":
            if unsupported_first and any(value in command for value in ("0:1", "1:a:0?")):
                return subprocess.CompletedProcess(
                    command, 1, stdout="",
                    stderr="codec not currently supported in container",
                )
            Path(command[-1]).write_bytes(b"rebuilt")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        payload = output_payload if command[-1].endswith(".building.mp4") else source_payload
        if "-show_data_hash" in command:
            payload = _packet_data(command)
        elif "-show_packets" in command:
            payload = _aac_packets()
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    _install_tools(monkeypatch)
    monkeypatch.setattr(video.subprocess, "run", fake_run)

    result = rebuild_video(folder)

    command = next(item for item in commands if "-bsf:v" in item)
    assert _option(command, "-map", occurrence=2) == f"1:{selected_index}"
    assert _option(command, "-c:a") == "copy"
    assert _option(command, "-bsf:v") == (
        "setts=duration=if(eq(N\\,0)\\,3600\\,DURATION)"
    )
    assert _option(command, "-bsf:a") == (
        "setts=pts=N*1024:dts=N*1024:duration=1024:time_base=1/16000"
    )
    assert "-t" not in command
    assert result.audio_timestamps_repaired is True
    assert result.source_duration_seconds == (60.0 if unsupported_first else 0.192)
    assert result.output_duration_seconds == 0.192
    digest_commands = [item for item in commands if "-show_data_hash" in item]
    assert [_option(item, "-select_streams") for item in digest_commands] == [str(selected_index), "a:0"]
    packet_commands = [
        item for item in commands if "-show_packets" in item and "-show_data_hash" not in item
    ]
    assert len(packet_commands) == 1
    assert _option(packet_commands[0], "-select_streams") == "a:0"
    assert packet_commands[0][-1] == command[-1]


def test_duration_errors_include_actual_expected_delta_and_tolerance() -> None:
    probe = video._MediaProbe(
        video_stream={"index": 0, "time_base": "1/90000"},
        video_frames=({}, {}), audio_stream_count=0, audio_stream=None,
        audio_frames=(), reported_duration=video.Decimal("0.080000"),
    )
    source_timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"), video.Decimal("0.040000")),
        durations=(video.Decimal("0.040000"), video.Decimal("0.040000")),
    )
    output_timing = video._FrameTiming(
        normalized_pts=source_timing.normalized_pts,
        durations=(video.Decimal("0.040000"), video.Decimal("0.000011")),
    )
    container_duration = video.Decimal("0.080000")
    with pytest.raises(VideoRebuildError) as caught:
        video._verify_rebuilt_video(
            source_probe=probe, source_timing=source_timing,
            source_duration=container_duration, source_has_audio=False,
            output_probe=probe, output_timing=output_timing,
            output_duration=container_duration,
        )
    message = str(caught.value)
    assert "последнего кадра" in message
    assert "получено 0.000011 с" in message
    assert "ожидалось 0.04 с" in message
    assert "разница 0.039989 с" in message
    assert "допуск 0.000006555555555555555555555555555 с" in message


def test_video_timeline_duration_diagnostic() -> None:
    # Такую разницу теперь отсекают проверки меток и последнего кадра.
    actual = video.Decimal("0.240000")
    expected = video.Decimal("0.080000")
    tolerance = video.Decimal("0.050")
    with pytest.raises(VideoRebuildError) as caught:
        video._verify_duration("видеоряда", actual, expected, tolerance)
    message = str(caught.value)
    assert "видеоряда" in message
    assert "получено 0.240000 с" in message
    assert "ожидалось 0.080000 с" in message
    assert "разница 0.160000 с" in message
    assert "допуск 0.050 с" in message


@pytest.mark.parametrize(
    ("codecs", "rejected", "selected_index", "extra_output"),
    [
        ([], [], None, 0),
        (["alac", "aac"], [], 1, 0),
        (["pcm_mulaw", "aac"], [1], 2, 0),
        (["pcm_mulaw", "aac"], [1], 2, 8200),
        (["pcm_mulaw", "pcm_alaw"], [1, 2], None, 0),
    ],
    ids=["no-audio", "first-compatible", "later-compatible", "long-stderr", "all-unsupported"],
)
def test_audio_selection_preserves_first_compatible_stream_or_rejects_all(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    codecs: list[str],
    rejected: list[int],
    selected_index: int | None,
    extra_output: int,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "one.jpg")
    original = tmp_path / "frames.mp4"
    original.write_bytes(b"source")
    payload = _probe_payload(["0.000"], duration="0.040", audio=False)
    payload["streams"].extend(
        {
            "index": index, "codec_type": "audio", "codec_name": codec,
            "sample_rate": "16000" if codec == "alac" else "48000", "duration": "0.040",
        }
        for index, codec in enumerate(codecs, start=1)
    )
    if len(codecs) > 1:
        payload["format"]["duration"] = "60.000000"
    output_payload = _probe_payload(["0.000"], duration="0.040", audio=bool(codecs))
    if selected_index is not None:
        selected = payload["streams"][selected_index]
        output_payload["streams"][1].update(
            codec_name=selected["codec_name"], sample_rate=selected["sample_rate"],
        )
        payload["frames"].extend(
            {"media_type": "audio", "stream_index": index, "nb_samples": 1024 * index, "pts_time": "0"}
            for index in range(1, len(codecs) + 1)
        )
        output_payload["frames"].append(
            {
                "media_type": "audio", "stream_index": 1,
                "nb_samples": 1024 * selected_index, "pts_time": "0",
            }
        )
    commands: list[list[str]] = []
    temporary_paths: list[Path] = []

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(list(command))
        if Path(command[0]).stem.casefold() == "ffprobe":
            data = output_payload if command[-1].endswith(".building.mp4") else payload
            if "-show_data_hash" in command:
                data = _packet_data(command)
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(data), stderr="")
        path = Path(command[-1])
        temporary_paths.append(path)
        if "-frames:a" in command and int(_option(command, "-map").split(":")[1]) in rejected:
            return subprocess.CompletedProcess(
                command, 1, stdout="",
                stderr="codec not currently supported in container\n" + "x" * extra_output,
            )
        path.write_bytes(b"rebuilt")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    _install_tools(monkeypatch)
    monkeypatch.setattr(video.subprocess, "run", fake_run)
    if codecs and selected_index is None:
        with pytest.raises(VideoRebuildError, match="Ни один аудиопоток"):
            rebuild_video(folder)
        assert not (tmp_path / "frames_sorted.mp4").exists()
        assert all("-bsf:v" not in command for command in commands)
    else:
        result = rebuild_video(folder)
        assert result.audio_copied is bool(codecs)
        rebuild = next(command for command in commands if "-bsf:v" in command)
        assert _option(rebuild, "-t") == ("60.000000" if len(codecs) > 1 else "0.040")
        maps = [rebuild[index + 1] for index, value in enumerate(rebuild) if value == "-map"]
        assert maps == (["0:v:0", f"1:{selected_index}"] if codecs else ["0:v:0"])
        assert _option(rebuild, "-map_metadata") == "1"
        assert _option(rebuild, "-map_chapters") == "1"
        if codecs:
            assert _option(rebuild, "-c:a") == "copy"
    assert all(_option(command, "-c:a") == "copy" for command in commands if "-frames:a" in command)
    attempts = [_option(command, "-map") for command in commands if "-frames:a" in command]
    assert attempts == [f"0:{index}" for index in rejected + ([selected_index] if selected_index else [])]
    assert all(not path.exists() for path in temporary_paths)
    assert original.read_bytes() == b"source"


def test_unsupported_output_error_does_not_turn_a_separate_read_count_into_failure() -> None:
    message = (
        "Read 3 packets from input file\n"
        "codec not currently supported in container\n"
        "Error opening output file"
    )
    assert video._failure_reason(message) is video._FailureReason.UNSUPPORTED_FORMAT


def _mixed_audio_failures() -> list:
    unsupported = "codec not currently supported in container"
    padding = "\n" + "x" * 8200 + "\n"
    return [
        pytest.param(
            padding.join((issue, unsupported) if issue_first else (unsupported, issue)),
            "ошибка чтения",
            id=f"{label}-{'first' if issue_first else 'last'}",
        )
        for label, issue in (
            ("input", "Cannot read input file"),
            ("demuxer", "Error retrieving a packet from demuxer: Permission denied"),
            ("packet", "Error retrieving a packet from demuxer: Unspecified failure"),
            ("open", "Could not open input file"),
            ("read", "Unable to read frame"),
            ("buffer", "Reading input buffer failed."),
            ("avformat", "Failed to avformat_open_input 'original.mp4'"),
            ("packet-read", "Read data packet failed!"),
            ("packet-error", "Read packet error!"),
            ("demux", "Error during demuxing: Unknown error"),
            ("corrupt", "Corrupt input packet in stream 2"),
            ("parse", "Error parsing input file original.mp4"),
            ("processing", "Failed processing input: Unknown error"),
            ("seek", "Unable to seek to the next packet"),
            ("truncated", "Truncated packet or corrupt tile size"),
            ("invalid", "Discarding invalid packet"),
            ("retrieving", "Error retrieving a packet"),
            ("opening", "Error while opening input: Unknown error"),
        )
        for issue_first in (False, True)
    ]


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        pytest.param("Invalid data found when processing input", "Invalid data", id="corrupt-data"),
        pytest.param("unknown failure", "unknown failure", id="unknown"),
        pytest.param("timeout", "ffmpeg не завершился за отведённое время", id="timeout"),
        pytest.param("launch", "Не удалось запустить ffmpeg", id="launch"),
        pytest.param(
            "codec not currently supported in container\nError reading input file",
            "ошибка чтения", id="read-error",
        ),
        pytest.param(
            "Invalid data found when processing input\n" + "x" * 8200
            + "\ncodec not currently supported in container",
            "ошибка чтения", id="long-read-error",
        ),
        pytest.param("Input/output error\ncodec not currently supported in container", "ошибка чтения", id="io-error"),
        *_mixed_audio_failures(),
    ],
)
def test_audio_probe_failure_does_not_skip_to_another_track(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, message: str,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "one.jpg")
    source = tmp_path / "frames.mp4"
    source.write_bytes(b"source")
    payload = _probe_payload(["0.000"], duration="0.040", audio=True)
    payload["streams"].append(
        {"index": 2, "codec_type": "audio", "codec_name": "aac", "duration": "0.040"}
    )
    attempts: list[str] = []

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if Path(command[0]).stem.casefold() == "ffprobe":
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        attempts.append(_option(command, "-map"))
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 1)
        if failure == "launch":
            raise OSError("запуск недоступен")
        return subprocess.CompletedProcess(command, 1, stdout="", stderr=failure)

    _install_tools(monkeypatch)
    monkeypatch.setattr(video.subprocess, "run", fake_run)
    with pytest.raises(VideoRebuildError) as caught:
        rebuild_video(folder)
    assert attempts == ["0:1"]
    assert message in str(caught.value)
    assert source.read_bytes() == b"source"
    assert not (tmp_path / "frames_sorted.mp4").exists()


@pytest.mark.parametrize(
    ("stream", "frames", "expected"),
    [
        ({"start_time": "11", "duration": "3"}, (), "4"),
        ({"duration": "3"}, (), "3"),
        ({}, ({"pts_time": "13", "duration_time": "0.5"},), "3.5"),
        ({}, ({"pts_time": "13", "pkt_duration_time": "0.5"},), "3.5"),
        ({"sample_rate": "10"}, ({"pts_time": "13", "nb_samples": 1},), "3.1"),
        ({}, (), None),
        ({}, ({"pts_time": "13"},), None),
    ],
    ids=["stream-offset", "container-offset", "frame-duration", "packet-duration", "samples", "no-duration", "incomplete-frame"],
)
def test_selected_audio_duration_excludes_discarded_track(
    stream: dict[str, Any], frames: tuple[dict[str, Any], ...], expected: str | None,
) -> None:
    probe = video._MediaProbe(
        video_stream={"index": 0}, video_frames=({},), audio_stream_count=2,
        audio_stream={"index": 2, **stream}, audio_frames=frames,
        reported_duration=video.Decimal("60"), start_time=video.Decimal("10"),
    )
    timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"),), durations=(video.Decimal("2"),),
    )
    if expected is None:
        with pytest.raises(VideoRebuildError, match="длительность выбранного аудиопотока"):
            video._selected_output_duration(probe, timing)
    else:
        assert video._selected_output_duration(probe, timing) == video.Decimal(expected)


def test_consistent_aac_timestamps_keep_plain_stream_copy() -> None:
    frames = tuple(
        {
            "media_type": "audio",
            "stream_index": 1,
            "pts_time": f"{index * 0.064:.6f}",
            "duration_time": "0.064000",
            "nb_samples": 1024,
        }
        for index in range(3)
    )
    probe = video._MediaProbe(
        video_stream={"index": 0},
        video_frames=({},),
        audio_stream_count=1,
        audio_stream={
            "index": 1,
            "codec_type": "audio",
            "codec_name": "aac",
            "sample_rate": "16000",
            "duration": "0.192000",
        },
        audio_frames=frames,
        reported_duration=video.Decimal("0.192000"),
    )

    assert video._audio_timestamp_repair(probe) is None


@pytest.mark.parametrize(
    ("side", "replacement", "error"),
    [
        pytest.param("source", {}, "исходного аудиопотока", id="source-missing"),
        pytest.param("output", {}, "итогового аудиопотока", id="output-missing"),
        pytest.param("source", {"nb_samples": "N/A"}, "исходного аудиопотока", id="source-invalid"),
        pytest.param("output", {"nb_samples": -1}, "итогового аудиопотока", id="output-negative"),
        pytest.param("source", {"nb_samples": 0}, "исходного аудиопотока", id="source-zero"),
        pytest.param("output", {"nb_samples": 1024.5}, "итогового аудиопотока", id="output-fraction"),
        pytest.param("source", {"nb_samples": True}, "исходного аудиопотока", id="source-boolean"),
        pytest.param("output", {"nb_samples": 1023}, "3071 вместо 3072", id="lost-one"),
    ],
)
def test_rebuild_rejects_unverified_audio_samples_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    side: str, replacement: dict[str, Any], error: str,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "one.jpg")
    original = tmp_path / "frames.mp4"
    original.write_bytes(b"original")
    source = _aac_with_longer_video(distorted=False)
    output = _aac_with_longer_video(distorted=False)
    modified = source if side == "source" else output
    modified["frames"][2].pop("nb_samples")
    modified["frames"][2].update(replacement)
    _stub_media_tools(monkeypatch, source, output)

    with pytest.raises(VideoRebuildError, match=error):
        rebuild_video(folder)

    assert original.read_bytes() == b"original"
    assert not (tmp_path / "frames_sorted.mp4").exists()
    assert not list(tmp_path.glob("*.building.mp4"))
    assert not list(tmp_path.glob("*.ffconcat"))


def test_output_verification_rejects_lost_audio_frames() -> None:
    audio_stream = {"index": 1, "codec_name": "aac", "sample_rate": "16000"}
    frames = tuple(_aac_with_longer_video(distorted=False)["frames"][1:])
    source_probe = video._MediaProbe(
        video_stream={"index": 0},
        video_frames=({},),
        audio_stream_count=1,
        audio_stream=audio_stream,
        audio_frames=frames,
        reported_duration=video.Decimal("0.192"),
    )
    output_probe = video._MediaProbe(
        video_stream={"index": 0, "time_base": "1/90000"},
        video_frames=({},),
        audio_stream_count=1,
        audio_stream=audio_stream,
        audio_frames=frames[:2],
        reported_duration=video.Decimal("0.192"),
    )
    timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"),),
        durations=(video.Decimal("0.040"),),
    )
    expected_duration = video.Decimal("0.192")

    with pytest.raises(VideoRebuildError, match="2 вместо 3"):
        video._verify_rebuilt_video(
            source_probe=source_probe,
            source_timing=timing,
            source_duration=expected_duration,
            source_has_audio=True,
            output_probe=output_probe,
            output_timing=timing,
            output_duration=expected_duration,
        )


@pytest.mark.parametrize("known", [True, False])
def test_single_frame_requires_measured_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    _write_jpeg(tmp_path / "one.jpg")
    original = tmp_path / "source.mp4"
    original.write_bytes(b"source")
    output = tmp_path / "new.mp4"
    source = _probe_payload(["0"], duration="2", audio=False)
    source["frames"][0].pop("duration_time")
    stream = source["streams"][0]
    stream.update(avg_frame_rate="0/0", r_frame_rate="90000/1")
    if not known:
        stream.pop("duration")
    commands = _stub_media_tools(monkeypatch, source, source)
    if known:
        rebuild_video(tmp_path, original_video=original, output_video=output)
        assert "180000" in " ".join(commands[1])
        assert output.is_file()
    else:
        with pytest.raises(VideoRebuildError, match="единственного видеокадра"):
            rebuild_video(tmp_path, original_video=original, output_video=output)
        assert len(commands) == 1
        assert not output.exists()


@pytest.mark.parametrize("end", ["0.040", None])
def test_missing_or_zero_last_interval_blocks_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str | None
) -> None:
    for index in (1, 2):
        _write_jpeg(tmp_path / f"frame{index}.jpg")
    original = tmp_path / "source.mp4"
    original.write_bytes(b"source")
    output = tmp_path / "new.mp4"
    timestamps = ["0", "0.040"]
    source = _probe_payload(timestamps, duration="0.080", audio=False)
    result = _probe_payload(timestamps, duration=end or "0.080", audio=False, last_duration="0")
    if end is None:
        result["frames"][-1].pop("duration_time")
        result["streams"][0].pop("duration")
    _stub_media_tools(monkeypatch, source, result)

    with pytest.raises(VideoRebuildError, match="последнего кадра") as caught:
        rebuild_video(tmp_path, original_video=original, output_video=output)

    if end:
        for fragment in ("получено 0", "ожидалось 0.04", "разница 0.04", "допуск"):
            assert fragment in str(caught.value)
    assert not output.exists()
    assert original.read_bytes() == b"source"
    assert not list(tmp_path.glob("*.building.mp4"))
    assert not list(tmp_path.glob("*.ffconcat"))


def test_final_interval_from_video_stream_end(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _probe_payload(["0", "0.36"], duration="0.48", audio=False)
    payload["frames"][-1].pop("duration_time")
    _stub_media_tools(monkeypatch, payload, payload)
    probe = video._probe_media(Path("video.mp4"), "ffprobe")
    timing = video._frame_timing(probe, expected_count=2, output=True)
    assert timing.durations[-1] == video.Decimal("0.12")
    assert video._last_video_duration_ticks(timing.durations[-1]) == 10800


@pytest.mark.parametrize("failure", [1, 2, 4])
def test_manifest_cleanup_on_inaccessible_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: int
) -> None:
    original = tmp_path / "source.mp4"
    output = tmp_path / "new.mp4"
    original.write_bytes(b"source")
    (tmp_path / ".frame-sort-other.ffconcat").write_bytes(b"other")
    for index in range(3):
        _write_jpeg(tmp_path / f"frame{index}.jpg")
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    media = _probe_payload(["0", "0.04", "0.08"], duration="0.12", audio=False)
    commands = _stub_media_tools(monkeypatch, media, media)
    make_line = video._concat_file_line
    calls = 0

    def fail_on_frame(path: Path) -> str:
        nonlocal calls
        calls += 1
        if calls == failure:
            raise FileNotFoundError(path)
        return make_line(path)

    monkeypatch.setattr(video, "_concat_file_line", fail_on_frame)
    with pytest.raises(FileNotFoundError):
        rebuild_video(tmp_path, original_video=original, output_video=output)
    assert calls == failure
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert len(commands) == 1


def test_output_verification_rejects_collapsed_last_frame_duration() -> None:
    source_probe = video._MediaProbe(
        video_stream={"index": 0},
        video_frames=({}, {}),
        audio_stream_count=0,
        audio_stream=None,
        audio_frames=(),
        reported_duration=video.Decimal("0.080000"),
    )
    output_probe = video._MediaProbe(
        video_stream={"index": 0, "time_base": "1/90000"},
        video_frames=({}, {}),
        audio_stream_count=0,
        audio_stream=None,
        audio_frames=(),
        reported_duration=video.Decimal("0.080000"),
    )
    source_timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"), video.Decimal("0.040000")),
        durations=(video.Decimal("0.040000"), video.Decimal("0.040000")),
    )
    collapsed_timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"), video.Decimal("0.040000")),
        durations=(video.Decimal("0.040000"), video.Decimal("0.000011")),
    )
    source_duration = video.Decimal("0.080000")
    output_duration = video.Decimal("0.080000")

    with pytest.raises(VideoRebuildError, match="длительность последнего кадра"):
        video._verify_rebuilt_video(
            source_probe=source_probe,
            source_timing=source_timing,
            source_duration=source_duration,
            source_has_audio=False,
            output_probe=output_probe,
            output_timing=collapsed_timing,
            output_duration=output_duration,
        )


def test_output_verification_rejects_video_timestamp_shift() -> None:
    source_timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"), video.Decimal("0.040000")),
        durations=(video.Decimal("0.040000"), video.Decimal("0.040000")),
    )
    shifted_timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"), video.Decimal("0.041001")),
        durations=(video.Decimal("0.041001"), video.Decimal("0.040000")),
    )

    with pytest.raises(VideoRebuildError, match="кадра 1"):
        video._verify_video_timestamps(source_timing, shifted_timing)


def test_output_verification_accepts_last_frame_duration_within_output_tick() -> None:
    probe = video._MediaProbe(
        video_stream={"index": 0, "time_base": "1/90000"},
        video_frames=({}, {}),
        audio_stream_count=0,
        audio_stream=None,
        audio_frames=(),
        reported_duration=video.Decimal("0.080000"),
    )
    source_timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"), video.Decimal("0.040000")),
        durations=(video.Decimal("0.040000"), video.Decimal("0.040000")),
    )
    rounded_timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"), video.Decimal("0.040000")),
        durations=(video.Decimal("0.040000"), video.Decimal("0.039994")),
    )

    video._verify_rebuilt_video(
        source_probe=probe,
        source_timing=source_timing,
        source_duration=video.Decimal("0.080000"),
        source_has_audio=False,
        output_probe=probe,
        output_timing=rounded_timing,
        output_duration=video.Decimal("0.080000"),
    )


def test_output_verification_rejects_missing_video_time_base() -> None:
    probe = video._MediaProbe(
        video_stream={"index": 0},
        video_frames=({},),
        audio_stream_count=0,
        audio_stream=None,
        audio_frames=(),
        reported_duration=video.Decimal("0.040000"),
    )
    timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"),),
        durations=(video.Decimal("0.040000"),),
    )
    duration = video.Decimal("0.040000")

    with pytest.raises(VideoRebuildError, match="временную базу"):
        video._verify_rebuilt_video(
            source_probe=probe,
            source_timing=timing,
            source_duration=duration,
            source_has_audio=False,
            output_probe=probe,
            output_timing=timing,
            output_duration=duration,
        )


def test_container_duration_error_contains_diagnostics() -> None:
    audio_stream = {"index": 1, "codec_type": "audio", "codec_name": "aac", "sample_rate": "16000"}
    audio_frames = ({"pts_time": "0", "nb_samples": 1024},)
    source_probe = video._MediaProbe(
        video_stream={"index": 0},
        video_frames=({"media_type": "video", "stream_index": 0},),
        audio_stream_count=1,
        audio_stream=audio_stream,
        audio_frames=audio_frames,
        reported_duration=video.Decimal("52.416000"),
    )
    source_timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"),),
        durations=(video.Decimal("52.373333"),),
    )
    output_timing = video._FrameTiming(
        normalized_pts=(video.Decimal("0"),),
        durations=(video.Decimal("52.373333"),),
    )
    output_probe = video._MediaProbe(
        video_stream={"index": 0, "time_base": "1/90000"},
        video_frames=({"media_type": "video", "stream_index": 0},),
        audio_stream_count=1,
        audio_stream=audio_stream,
        audio_frames=audio_frames,
        reported_duration=video.Decimal("53.053813"),
    )
    source_duration = video.Decimal("52.416000")
    output_duration = video.Decimal("53.053813")

    with pytest.raises(VideoRebuildError) as caught:
        video._verify_rebuilt_video(
            source_probe=source_probe,
            source_timing=source_timing,
            source_duration=source_duration,
            source_has_audio=True,
            output_probe=output_probe,
            output_timing=output_timing,
            output_duration=output_duration,
        )

    message = str(caught.value)
    assert "получено 53.053813 с" in message
    assert "ожидалось 52.416000 с" in message
    assert "разница 0.637813 с" in message
    assert "допуск 0.52416000 с" in message


@pytest.mark.parametrize(("operation", "code"), [("ffmpeg", 9), ("ffmpeg", 0), ("ffprobe", 0)])
def test_failed_command_keeps_bounded_stderr_tail(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    operation: str,
    code: int,
) -> None:
    detail = " начало" + "x" * 8200 + "КОНЕЦ\n "
    monkeypatch.setattr(
        video.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [operation],
            code,
            stdout="",
            stderr=detail,
        ),
    )

    with pytest.raises(VideoRebuildError) as caught:
        video._run_command(
            [operation, "-loglevel", "error", "input with spaces.mp4"],
            timeout=1,
            operation=operation,
        )

    message = str(caught.value)
    assert operation in message and f"кодом {code}" in message
    tail = "…" + detail.strip()[-8192:]
    assert message.endswith(tail)
    assert caplog.messages[-1].endswith(tail)
    assert "начало" not in caplog.text
    assert "начало" not in message
    assert len(message) < video._STDERR_TAIL_LIMIT + 100


def test_source_frame_count_must_equal_jpeg_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "b.jpg")
    _write_jpeg(folder / "a.jpeg")
    (tmp_path / "frames.mp4").write_bytes(b"source")
    payload = _probe_payload(["0.000"], duration="0.040", audio=False)
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(list(command))
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(payload),
            stderr="",
        )

    _install_tools(monkeypatch)
    monkeypatch.setattr(video.subprocess, "run", fake_run)

    with pytest.raises(ValidationError, match="не совпадает с числом JPEG"):
        rebuild_video(folder)

    assert len(commands) == 1
    assert Path(commands[0][0]).stem == "ffprobe"
    assert not (tmp_path / "frames_sorted.mp4").exists()


def test_failed_output_verification_removes_all_temporary_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "one.jpg")
    _write_jpeg(folder / "two.jpg")
    original = tmp_path / "frames.mp4"
    original.write_bytes(b"source")
    source_payload = _probe_payload(
        ["0.000", "0.040"],
        duration="0.080",
        audio=False,
    )
    invalid_output_payload = _probe_payload(
        ["0.000"],
        duration="0.040",
        audio=False,
    )
    created: list[Path] = []

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if Path(command[0]).stem == "ffmpeg":
            temporary = Path(command[-1])
            created.append(temporary)
            temporary.write_bytes(b"invalid")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        payload = invalid_output_payload if command[-1].endswith(".building.mp4") else source_payload
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(payload),
            stderr="",
        )

    _install_tools(monkeypatch)
    monkeypatch.setattr(video.subprocess, "run", fake_run)

    with pytest.raises(VideoRebuildError, match="ожидалось кадров 2"):
        rebuild_video(folder)

    assert not (tmp_path / "frames_sorted.mp4").exists()
    assert created and all(not path.exists() for path in created)
    assert not list(tmp_path.glob(".frame-sort-*.ffconcat"))


@pytest.mark.parametrize("same_as_source", [False, True])
def test_existing_or_source_output_is_never_overwritten(
    tmp_path: Path,
    same_as_source: bool,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "one.jpg")
    original = tmp_path / "frames.mp4"
    original.write_bytes(b"source")
    output = original if same_as_source else tmp_path / "already.mp4"
    if not same_as_source:
        output.write_bytes(b"keep")

    with pytest.raises(ValidationError, match="совпадать|уже существует"):
        rebuild_video(folder, output_video=output)

    assert output.read_bytes() == (b"source" if same_as_source else b"keep")


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="FFmpeg не установлен",
)
def test_real_ffmpeg_rebuilds_small_video(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    folder = tmp_path / "real frames"
    folder.mkdir()
    original = tmp_path / "real frames.mp4"
    output = tmp_path / "другой результат.mp4"
    _run_real(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=96x64:rate=25:duration=0.16",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=0.48",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-vf",
            "setpts=N*N/(25*TB)",
            "-fps_mode:v",
            "vfr",
            "-c:v",
            "libx264",
            "-bf",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-enc_time_base:v",
            "1:90000",
            "-bsf:v",
            "setts=duration=if(eq(N\\,3)\\,10800\\,DURATION)",
            "-c:a",
            "aac",
            "-shortest",
            "-y",
            str(original),
        ]
    )
    _run_real(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(original),
            "-map",
            "0:v:0",
            "-fps_mode:v",
            "passthrough",
            str(folder / "arbitrary-%03d.jpg"),
        ]
    )
    expected_count = len(list(folder.glob("*.jpg")))
    assert expected_count == 4

    result = rebuild_video(folder, original_video=original, output_video=output)
    output_probe = video._probe_media(output, video._resolve_tool("ffprobe"))
    output_timing = video._frame_timing(
        output_probe,
        expected_count=expected_count,
        output=True,
    )

    assert result.frame_count == expected_count
    assert result.audio_copied is True
    assert output_timing.durations[-1] == video.Decimal("0.120000")
    assert output_timing.total_duration == video.Decimal("0.480000")
    assert output.is_file()
    assert output.stat().st_size > 0


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="FFmpeg не установлен",
)
def test_real_ffmpeg_selects_later_aac_from_mov_named_mp4(tmp_path: Path) -> None:
    """MOV с расширением .mp4 содержит неподдерживаемый в MP4 μ-law перед AAC."""
    ffmpeg = video._resolve_tool("ffmpeg")
    ffprobe = video._resolve_tool("ffprobe")
    folder = tmp_path / "frames"
    folder.mkdir()
    original = tmp_path / "mov-source.mp4"
    output = tmp_path / "selected-audio.mp4"
    _run_real([
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=25:duration=0.16",
        "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=8000:duration=0.80",
        "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=0.16",
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0",
        "-c:v", "libx264", "-bf", "0", "-pix_fmt", "yuv420p",
        "-c:a:0", "pcm_mulaw", "-c:a:1", "aac", "-f", "mov", "-y", str(original),
    ])
    _run_real([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(original),
        "-map", "0:v:0", "-fps_mode:v", "passthrough", str(folder / "%03d.jpg"),
    ])
    original_bytes = original.read_bytes()
    unselected_probe = video._probe_media(original, ffprobe)
    assert unselected_probe.audio_stream is not None
    assert unselected_probe.audio_stream["codec_name"] == "pcm_mulaw"
    assert unselected_probe.reported_duration == video.Decimal("0.800000")

    result = rebuild_video(folder, original_video=original, output_video=output)

    selected_probe = video._probe_media(original, ffprobe, ffmpeg=ffmpeg)
    output_probe = video._probe_media(output, ffprobe)
    assert selected_probe.audio_stream is not None
    assert selected_probe.audio_stream["index"] == 2
    assert selected_probe.audio_stream["codec_name"] == "aac"
    assert output_probe.audio_stream is not None
    assert output_probe.audio_stream["codec_name"] == "aac"
    assert len(output_probe.audio_frames) == len(selected_probe.audio_frames)
    assert video._audio_sample_count(output_probe.audio_frames) == video._audio_sample_count(selected_probe.audio_frames)
    assert result.frame_count == 4
    assert result.audio_copied is True
    assert result.source_duration_seconds == 0.8
    assert result.output_duration_seconds == pytest.approx(0.16, abs=0.025)
    assert original.read_bytes() == original_bytes
    assert output.is_file()


def _option(command: list[str], name: str, *, occurrence: int = 1) -> str:
    positions = [index for index, value in enumerate(command) if value == name]
    return command[positions[occurrence - 1] + 1]


def _run_real(command: list[str]) -> None:
    completed = subprocess.run(
        command,
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def _aac_packets(**middle: Any) -> dict[str, Any]:
    packets = [{"pts": pts, "dts": pts, "duration": 1024} for pts in (0, 1024, 2048)]
    packets[1].update(middle)
    return {"streams": [{"time_base": "1/16000"}], "packets": packets}


def _aac_with_longer_video(*, distorted: bool) -> dict[str, Any]:
    payload = _probe_payload(["0"], duration="1", audio=True, last_duration="1")
    payload["streams"][1].update(sample_rate="16000", duration="0.192")
    timestamps = ("0", "0.701813", "0.829813") if distorted else ("0", "0.064", "0.128")
    payload["frames"].extend(
        {
            "media_type": "audio", "stream_index": 1, "pts_time": pts,
            "duration_time": "0.064", "nb_samples": 1024,
        }
        for pts in timestamps
    )
    return payload


def _copied_audio_payload(
    start: str = "0", time_base: str = "1/16000",
    times: tuple[str, str, str] = ("0", "0.064", "0.128"),
) -> dict[str, Any]:
    payload = _aac_with_longer_video(distorted=False)
    payload["format"]["start_time"] = start
    payload["frames"][0].update(pts_time=start, best_effort_timestamp_time=start)
    payload["streams"][1].update(codec_name="alac", start_time=times[0], time_base=time_base)
    for frame, pts in zip(payload["frames"][1:], times, strict=True):
        frame["pts_time"] = pts
    return payload


def _assert_copied_audio_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    source: dict[str, Any], output: dict[str, Any], error: str,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    image = folder / "one.jpg"
    before = _write_jpeg(image)
    original = tmp_path / "frames.mp4"
    original.write_bytes(b"source")
    unrelated = tmp_path / "other.mp4"
    unrelated.write_bytes(b"other")
    commands = _stub_media_tools(monkeypatch, source, output)

    with pytest.raises(VideoRebuildError, match=error):
        rebuild_video(folder)

    assert all("-show_packets" not in command for command in commands)
    assert original.read_bytes() == b"source" and image.read_bytes() == before
    assert unrelated.read_bytes() == b"other"
    assert set(tmp_path.iterdir()) == {folder, original, unrelated}


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        pytest.param("codec_name", "aac", "кодек", id="codec"),
        pytest.param("sample_rate", "32000", "частот", id="sample-rate"),
        pytest.param("codec_name", None, "кодек", id="missing-codec"),
        pytest.param("sample_rate", None, "частот", id="missing-rate"),
        pytest.param("sample_rate", 16000.5, "частот", id="fractional-rate"),
    ],
)
def test_copied_audio_requires_selected_codec_and_sample_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: Any, error: str,
) -> None:
    source = _copied_audio_payload()
    output = _copied_audio_payload()
    output["streams"][1][field] = value
    _assert_copied_audio_rejected(tmp_path, monkeypatch, source, output, error)


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [("codec_name", "", "кодек"), ("sample_rate", "0", "частот")],
)
def test_copied_audio_rejects_matching_invalid_parameters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: str, error: str,
) -> None:
    payload = _copied_audio_payload()
    payload["streams"][1][field] = value
    _assert_copied_audio_rejected(tmp_path, monkeypatch, payload, payload, error)


def test_copied_audio_rejects_extra_track(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _copied_audio_payload()
    output = _copied_audio_payload()
    output["streams"].append({**output["streams"][1], "index": 2})
    _assert_copied_audio_rejected(tmp_path, monkeypatch, source, output, "аудиопоток")


def test_copied_audio_requires_frames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = _probe_payload(["0"], duration="1", audio=True, last_duration="1")
    _assert_copied_audio_rejected(tmp_path, monkeypatch, empty, empty, "аудиокадр")


@pytest.mark.parametrize(
    ("frame", "pts"),
    [
        pytest.param(1, "0.016", id="first"),
        pytest.param(2, "0.080", id="middle"),
        pytest.param(3, "0.680", id="last"),
        pytest.param(3, "0.129001", id="over-tolerance"),
        pytest.param(2, None, id="missing"),
    ],
)
def test_copied_audio_checks_each_presentation_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frame: int, pts: str | None,
) -> None:
    source = _copied_audio_payload()
    output = _copied_audio_payload()
    output["frames"][frame]["pts_time"] = pts
    _assert_copied_audio_rejected(tmp_path, monkeypatch, source, output, "аудиокадр")


def test_copied_audio_rejects_shift_hidden_by_rounded_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _copied_audio_payload(time_base="1/1000000")
    output = _copied_audio_payload(time_base="1/90000")
    source["frames"][2].update(pts=64_011, pts_time="0.064011")
    output["frames"][2].update(pts=5851, pts_time="0.065011")
    _assert_copied_audio_rejected(tmp_path, monkeypatch, source, output, "аудиокадра 1")


def test_copied_audio_preserves_initial_offset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _copied_audio_payload("10", "1/16000", ("10.250", "10.314", "10.378"))
    output = _copied_audio_payload()
    _assert_copied_audio_rejected(tmp_path, monkeypatch, source, output, "аудиокадр")


def test_copied_audio_compares_seconds_from_container_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "one.jpg")
    (tmp_path / "frames.mp4").write_bytes(b"source")
    source = _copied_audio_payload("10", "1/16000", ("10.250", "10.314", "10.378"))
    output = _copied_audio_payload("2", "1/32000", ("2.250", "2.315", "2.377"))
    commands = _stub_media_tools(monkeypatch, source, output)

    result = rebuild_video(folder)

    assert result.audio_copied and not result.audio_timestamps_repaired
    assert result.output_video.read_bytes() == b"rebuilt"
    _assert_copy_probes(commands)


def _assert_copy_probes(commands: list[list[str]]) -> None:
    probes = [cmd for cmd in commands if "-show_packets" in cmd]
    assert [_option(cmd, "-select_streams") for cmd in probes] == ["1", "a:0"]
    assert all(_option(cmd, "-show_data_hash") == "sha256" for cmd in probes)


def test_plain_aac_copy_checks_packet_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "one.jpg")
    (tmp_path / "frames.mp4").write_bytes(b"source")
    payload = _aac_with_longer_video(distorted=False)
    commands = _stub_media_tools(monkeypatch, payload, payload)

    result = rebuild_video(folder)

    assert result.audio_copied and not result.audio_timestamps_repaired
    _assert_copy_probes(commands)
    assert _option(next(command for command in commands if "-bsf:v" in command), "-c:a") == "copy"


@pytest.mark.parametrize(
    ("packet_probe", "error"),
    [
        pytest.param(_aac_packets(pts=1280), "PTS", id="middle-pts"),
        pytest.param(_aac_packets(dts=1280), "DTS", id="middle-dts"),
        pytest.param(_aac_packets(duration=768), "длительность пакета AAC", id="middle-duration"),
        pytest.param(_aac_packets(pts=None), "PTS", id="missing-pts"),
        pytest.param(_aac_packets(dts="N/A"), "DTS", id="invalid-dts"),
        pytest.param(_aac_packets(duration=1024.5), "длительность", id="invalid-duration"),
        pytest.param(_aac_packets() | {"streams": []}, "временную базу", id="missing-stream"),
        pytest.param(_aac_packets() | {"packets": None}, "список пакетов", id="missing-packets"),
        pytest.param(_aac_packets() | {"streams": [{}]}, "временную базу", id="missing-base"),
        pytest.param(
            _aac_packets() | {"streams": [{"time_base": "1/0"}]}, "временную базу", id="invalid-base",
        ),
        pytest.param(
            _aac_packets() | {"packets": _aac_packets()["packets"][:2]}, "2 вместо 3", id="lost-packet",
        ),
        pytest.param(_aac_packets() | {"packets": []}, "0 вместо 3", id="empty-packets"),
        pytest.param(None, "Ошибка чтения пакетов", id="probe-failed"),
    ],
)
def test_rebuild_rejects_unverified_aac_packets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    packet_probe: dict[str, Any] | None, error: str,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    image = folder / "one.jpg"
    before = _write_jpeg(image)
    original = tmp_path / "frames.mp4"
    original.write_bytes(b"source")
    source = _aac_with_longer_video(distorted=True)
    output = _aac_with_longer_video(distorted=False)
    commands = _stub_media_tools(monkeypatch, source, output, packet_probe=packet_probe)

    with pytest.raises(VideoRebuildError, match=error) as caught:
        rebuild_video(folder)

    if error == "длительность пакета AAC":
        assert "получено 0.048 с, ожидалось 0.064 с, разница 0.016 с, допуск 0 с" in str(caught.value)
    assert any("-bsf:a" in command for command in commands)
    assert original.read_bytes() == b"source" and image.read_bytes() == before
    assert set(tmp_path.iterdir()) == {folder, original}


def test_longer_video_cannot_hide_unrepaired_aac_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    before = _write_jpeg(folder / "one.jpg")
    original = tmp_path / "frames.mp4"
    original.write_bytes(b"source")
    payload = _aac_with_longer_video(distorted=True)
    packet_probe = _aac_packets()
    # Последний пакет заканчивается на отметке (13277 + 1024) / 16000 ≈ 0,893813 с.
    packet_probe["packets"][-1].update(pts=13277, dts=13277)
    _stub_media_tools(monkeypatch, payload, payload, packet_probe=packet_probe)

    with pytest.raises(VideoRebuildError, match="PTS.*AAC"):
        rebuild_video(folder)

    assert original.read_bytes() == b"source"
    assert (folder / "one.jpg").read_bytes() == before
    assert set(tmp_path.iterdir()) == {folder, original}


def _real_aac_packets(path: Path) -> list[dict[str, Any]]:
    probe = subprocess.run(
        [
            video._resolve_tool("ffprobe"), "-v", "error", "-select_streams", "a:0",
            "-show_entries", "packet=pts,dts,duration,data_hash:stream=time_base",
            "-show_data_hash", "sha256", "-of", "json", str(path),
        ],
        check=True, timeout=30, capture_output=True, encoding="utf-8",
    )
    data = json.loads(probe.stdout)
    assert data["streams"][0]["time_base"] == "1/16000"
    return data["packets"]


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="FFmpeg не установлен",
)
def test_real_ffmpeg_repairs_aac_without_reencoding(tmp_path: Path) -> None:
    ffmpeg = video._resolve_tool("ffmpeg")
    folder = tmp_path / "frames"
    folder.mkdir()
    template = tmp_path / "template.mp4"
    _run_real([
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=2:duration=1",
        "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=0.128",
        "-c:v", "libx264", "-bf", "0", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-bsf:a", "setts=pts=N*1024:dts=N*1024:duration=1024:time_base=1/16000",
        "-use_editlist", "0", str(template),
    ])
    # В таблице интервалов stts растягиваем шаг трёх пакетов тишины.
    # Длительность дорожки в заголовке и сами пакеты оставляем без изменений.
    data = template.read_bytes()
    entry = b"stts" + struct.pack(">IIII", 0, 1, 3, 1024)
    assert data.count(entry) == 1
    original = tmp_path / "frames.mp4"
    distorted = data.replace(entry, entry[:-4] + struct.pack(">I", 4096))
    original.write_bytes(distorted)
    _run_real([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(original),
        "-map", "0:v:0", "-fps_mode:v", "passthrough", str(folder / "%03d.jpg"),
    ])
    before = _real_aac_packets(original)
    assert [packet["pts"] for packet in before] == [0, 4096, 8192]

    result = rebuild_video(folder)

    assert result.audio_copied and result.audio_timestamps_repaired
    after = _real_aac_packets(result.output_video)
    assert [(p["pts"], p["dts"], p["duration"]) for p in after] == [
        (0, 0, 1024), (1024, 1024, 1024), (2048, 2048, 1024),
    ]
    assert [p["data_hash"] for p in after] == [p["data_hash"] for p in before]
    assert original.read_bytes() == distorted


def test_repaired_aac_uses_output_time_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    _write_jpeg(folder / "one.jpg")
    (tmp_path / "frames.mp4").write_bytes(b"source")
    packet_probe = {
        "streams": [{"time_base": "1/8000"}],
        "packets": [{"pts": pts, "dts": pts, "duration": 512} for pts in (0, 512, 1024)],
    }
    _stub_media_tools(
        monkeypatch, _aac_with_longer_video(distorted=True), _aac_with_longer_video(distorted=False),
        packet_probe=packet_probe,
    )

    result = rebuild_video(folder)

    assert result.audio_timestamps_repaired and result.output_duration_seconds == 1
    assert result.output_video.read_bytes() == b"rebuilt"


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="FFmpeg не установлен",
)
def test_real_ffmpeg_rejects_matroska_named_mp4(tmp_path: Path) -> None:
    original = tmp_path / "source.mp4"
    output = tmp_path / "result.mp4"
    Image.new("RGB", (96, 64)).save(tmp_path / "one.jpg")
    _run_real([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=96x64:r=25",
        "-frames:v", "1", "-an", "-c:v", "libx264", "-f", "matroska", str(original),
    ])

    with pytest.raises(VideoRebuildError, match="MP4/MOV"):
        rebuild_video(tmp_path, original, output)

    assert not output.exists()
    assert not list(tmp_path.glob("*.building.mp4"))
